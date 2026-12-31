"""Offline tests for the opt-in passive policy contract."""

import asyncio
import copy
from contextlib import asynccontextmanager
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aioWiserHeatAPI.const import WISERHUBDOMAIN
from aioWiserHeatAPI.exceptions import (
    WiserHubAuthenticationError, WiserHubConnectionError, WiserHubResponseError,
    WiserHubRESTError,
)
from aioWiserHeatAPI.helpers.automations import _WiserHeatingChannelAutomations
from aioWiserHeatAPI.passive_contract import (
    PASSIVE_CONTRACT_VERSION,
    PassiveDecision,
    PassiveOutcome,
    PassiveWriteOutcome,
    passive_write_outcome,
)
from aioWiserHeatAPI.rest_controller import WiserAPIParams, _WiserRestController
from aioWiserHeatAPI.wiserhub import WiserAPI


def room(room_id, *, passive=True, demand=0, current=17.1, target=15,
         lower=15, upper=22, limiter=False, boosted=False):
    result = SimpleNamespace(
        id=room_id, name=f"Room {room_id}", is_passive_mode=passive,
        passive_mode_enabled=passive, is_boosted=boosted,
        percentage_demand=demand, current_temperature=current,
        current_target_temperature=target, passive_mode_lower_temp=lower,
        passive_mode_upper_temp=upper, passive_lower_limit_follows_schedule=False,
        limiter=limiter, set_target_temperature=AsyncMock(return_value=True),
    )
    return result


def channels(*members, rooms):
    return SimpleNamespace(
        all=[SimpleNamespace(id=index, room_ids=ids)
             for index, ids in enumerate(members, 1)],
        _rooms=SimpleNamespace(all=rooms),
    )


def controller(policy=None, **kwargs):
    params = WiserAPIParams(passive_mode_policy=policy, **kwargs)
    return SimpleNamespace(_api_parameters=params)


def automation(policy, channel_data, **kwargs):
    return _WiserHeatingChannelAutomations(controller(policy, **kwargs), channel_data)


class Policy:
    def __init__(self, opted=(), decisions=None):
        if not callable(getattr(type(self), "opted_in_channels", None)):
            self.opted_in_channels = opted
        self.decisions = decisions if decisions is not None else {}
        self.calls = []
        self.reports = []

    async def decide(self, snapshot):
        self.calls.append(snapshot)
        if isinstance(self.decisions, Exception):
            raise self.decisions
        return self.decisions

    def report_write_results(self, results):
        self.reports.append(dict(results))


class PassiveContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_incomplete_releases_old_schedules_and_rooms_but_keeps_freshness(self):
        from aioWiserHeatAPI.const import WISERHUBSCHEDULES, WiserScheduleTypeEnum
        api = WiserAPI("offline", "secret")
        data = {
            "System": {"UnixTime": 1}, "Tariffs": {"present": True}, "Device": [],
            "HeatingChannel": [{"id": 1, "RoomIds": [1]}],
            "Room": [{"id": 1, "Name": "Passive", "Mode": "Auto"}],
        }
        schedules = {"Heating": [{"id": 1, "Name": "Old", "Type": "Heating"}]}
        api._wiser_rest_controller._extra_config = SimpleNamespace(config=lambda *_: {})
        api._wiser_rest_controller.get_extra_config_data = AsyncMock()
        async def transport(action, url, data=None, *args, **kwargs):
            if url == WISERHUBDOMAIN:
                return copy.deepcopy(state)
            if url == WISERHUBSCHEDULES:
                return copy.deepcopy(schedules)
            return {"Station": {"NetworkInterface": {"HostName": "offline"}}}
        api._wiser_rest_controller._execute_request = AsyncMock(side_effect=transport)
        state = copy.deepcopy(data)
        await api.read_hub_data()
        self.assertIsNotNone(api.rooms.get_by_id(1))
        self.assertIsNotNone(api.schedules.get_by_id(WiserScheduleTypeEnum.heating, 1))
        schedules = {}
        state = copy.deepcopy(data)
        state.pop("Room")
        await api.read_hub_data()
        self.assertFalse(api._wiser_rest_controller._passive_snapshot_fresh)
        self.assertIsNone(api.schedules.get_by_id(WiserScheduleTypeEnum.heating, 1))
        self.assertIsNone(api.rooms.get_by_id(1))

    async def test_optional_sending_vetoes_only_policy_writes(self):
        passive = room(1)
        class SendingPolicy(Policy):
            @asynccontextmanager
            async def sending(self, room_id, target):
                self.seen = (room_id, target)
                yield False
        policy = SendingPolicy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1], rooms=[passive]))
        self.assertFalse(await auto.run_automations())
        self.assertEqual(policy.seen, (1, 17.5))
        passive.set_target_temperature.assert_not_awaited()
        self.assertEqual(auto.passive_write_results, {1: PassiveWriteOutcome.NOT_SENT})

    async def test_no_policy_preserves_base_targets_and_channel_room_order(self):
        first, second, third = room(1), room(2), room(3, target=18)
        source = room(4, passive=False, demand=20)
        writes = []
        for item in (first, second, third):
            item.set_target_temperature.side_effect = (
                lambda target, item=item: writes.append((item.id, target)) or True
            )
        channel_data = channels([1, 4], [2, 3], rooms=[first, second, third, source])
        auto = automation(None, channel_data)

        self.assertTrue(await auto.run_automations())
        self.assertEqual(writes, [(1, 17.5), (3, 15)])
        self.assertEqual(auto.passive_write_results, {})

    async def test_policy_is_called_once_after_names_and_before_any_write(self):
        events = []
        passive, source = room(1), room(2, passive=False, demand=50)
        passive.set_target_temperature.side_effect = lambda _: events.append("write") or True

        class OrderedPolicy(Policy):
            def opted_in_channels(self):
                events.append("names")
                return (1,)

            async def decide(self, snapshot):
                events.append("decide")
                return await super().decide(snapshot)

        policy = OrderedPolicy(decisions={1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1, 2], rooms=[passive, source]))
        self.assertTrue(await auto.run_automations())
        self.assertEqual(events, ["names", "decide", "write"])
        self.assertEqual(len(policy.calls), 1)
        self.assertEqual(PASSIVE_CONTRACT_VERSION, 1)
        snapshot = policy.calls[0]
        self.assertEqual(set(snapshot.channels), {1})
        self.assertEqual(snapshot.channels[1].room_ids.value, (1, 2))
        self.assertEqual(snapshot.rooms[1].current_temperature.value, 17.1)
        self.assertEqual(snapshot.rooms[1].current_target_temperature.value, 15)
        self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.ACCEPTED}])

    async def test_missing_and_raising_channels_fail_closed_but_legacy_runs_as_base(self):
        for decisions in ({}, RuntimeError("policy failed"), {1: None}):
            with self.subTest(decisions=decisions):
                opted, legacy, source = room(1), room(2, target=18), room(3, passive=False)
                policy = Policy((1,), decisions)
                auto = automation(policy, channels([1], [2, 3], rooms=[opted, legacy, source]))
                with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
                    self.assertTrue(await auto.run_automations())
                opted.set_target_temperature.assert_not_awaited()
                legacy.set_target_temperature.assert_awaited_once_with(15)
                self.assertEqual(auto.passive_write_results, {1: PassiveWriteOutcome.NOT_SENT})

    async def test_room_veto_is_global_even_when_base_channel_would_write_it(self):
        protected, other, source = room(1), room(2, target=18), room(3, passive=False)
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.NO_WRITE, leave_rooms=(1,))})
        auto = automation(policy, channels([1, 2, 3], [1, 2, 3],
                                          rooms=[protected, other, source]))
        self.assertFalse(await auto.run_automations())
        protected.set_target_temperature.assert_not_awaited()
        other.set_target_temperature.assert_not_awaited()
        self.assertEqual(auto.passive_write_results[1], PassiveWriteOutcome.NOT_SENT)

    async def test_minimums_precede_base_channels_and_uplifts_follow_them(self):
        lower, base, uplift = room(1, target=20), room(2, target=20), room(3)
        source = room(4, passive=False)
        writes = []
        for item in (lower, base, uplift):
            item.set_target_temperature.side_effect = (
                lambda target, item=item: writes.append((item.id, target)) or True
            )
        policy = Policy((1, 3), {
            1: PassiveDecision(PassiveOutcome.MINIMUM_ONLY),
            3: PassiveDecision(PassiveOutcome.UPLIFT),
        })
        auto = automation(policy, channels([1], [2, 4], [3],
                                          rooms=[lower, base, uplift, source]))
        self.assertTrue(await auto.run_automations())
        self.assertEqual(writes, [(1, 15), (2, 15), (3, 17.5)])

    async def test_uplift_uses_bounds_and_missing_temperature_gets_minimum(self):
        missing, capped = room(1, current=None, target=20), room(2, current=25, upper=21)
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1, 2], rooms=[missing, capped]))
        self.assertTrue(await auto.run_automations())
        missing.set_target_temperature.assert_awaited_once_with(15)
        capped.set_target_temperature.assert_awaited_once_with(21)

    async def test_base_decision_retains_native_base_writes(self):
        passive, source = room(1), room(2, passive=False, demand=25)
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.BASE)})
        auto = automation(policy, channels([1, 2], rooms=[passive, source]))
        self.assertTrue(await auto.run_automations())
        passive.set_target_temperature.assert_awaited_once_with(17.5)

    async def test_empty_opt_in_still_asks_once_and_keeps_base(self):
        passive = room(1, target=20)
        policy = Policy((), {})
        auto = automation(policy, channels([1], rooms=[passive]))
        self.assertTrue(await auto.run_automations())
        self.assertEqual(len(policy.calls), 1)
        passive.set_target_temperature.assert_awaited_once_with(15)

    async def test_snapshot_marks_missing_and_defaulted_inputs_unreported(self):
        source = room(2, passive=False, demand=50)
        source._data = {"id": 2, "PercentageDemand": 50}
        channel = SimpleNamespace(id=1, room_ids=[2], _data={"id": 1})
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.NO_WRITE)})
        auto = automation(policy, SimpleNamespace(
            all=[channel], _rooms=SimpleNamespace(all=[source])
        ))
        await auto.run_automations()
        snapshot = policy.calls[0]
        self.assertFalse(snapshot.channels[1].room_ids.reported)
        self.assertFalse(snapshot.channels[1].relay_feedback.reported)
        self.assertTrue(snapshot.rooms[2].percentage_demand.reported)
        self.assertEqual(snapshot.rooms[2].percentage_demand.value, 50)
        self.assertFalse(snapshot.rooms[2].output.reported)
        self.assertFalse(snapshot.hub_type.reported)

    async def test_failed_minimum_keeps_other_minimums_and_blocks_own_uplift(self):
        first, second = room(1, target=20), room(2, target=20)
        first.set_target_temperature.side_effect = WiserHubRESTError("refused")
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.MINIMUM_ONLY)})
        auto = automation(policy, channels([1, 2], rooms=[first, second]))
        with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
            self.assertTrue(await auto.run_automations())
        second.set_target_temperature.assert_awaited_once_with(15)
        self.assertEqual(auto.passive_write_results, {
            1: PassiveWriteOutcome.REFUSED, 2: PassiveWriteOutcome.ACCEPTED,
        })

    async def test_write_refusal_cancels_pending_uplifts_only_on_its_channel(self):
        first, second, other = room(1), room(2), room(3)
        first.set_target_temperature.side_effect = WiserHubRESTError("refused")
        policy = Policy((1, 2), {
            1: PassiveDecision(PassiveOutcome.UPLIFT),
            2: PassiveDecision(PassiveOutcome.UPLIFT),
        })
        auto = automation(policy, channels([1, 2], [3], rooms=[first, second, other]))
        with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
            self.assertTrue(await auto.run_automations())
        second.set_target_temperature.assert_not_awaited()
        other.set_target_temperature.assert_awaited_once_with(17.5)
        self.assertEqual(auto.passive_write_results, {
            1: PassiveWriteOutcome.REFUSED, 2: PassiveWriteOutcome.NOT_SENT,
            3: PassiveWriteOutcome.ACCEPTED,
        })

    async def test_cancellation_reports_unknown_and_does_not_swallow_cancellation(self):
        first, second = room(1), room(2)
        first.set_target_temperature.side_effect = asyncio.CancelledError()
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1, 2], rooms=[first, second]))
        with self.assertRaises(asyncio.CancelledError):
            await auto.run_automations()
        second.set_target_temperature.assert_not_awaited()
        self.assertEqual(policy.reports, [{
            1: PassiveWriteOutcome.UNKNOWN, 2: PassiveWriteOutcome.NOT_SENT,
        }])

    async def test_refusal_then_no_reply_is_unknown_but_later_acceptance_wins(self):
        async def attempt(sequence):
            rest = _WiserRestController()
            rest._wiser_connection_info = SimpleNamespace(host="offline", port=80)
            rest._execute_request = AsyncMock(
                side_effect=sequence + [sequence[-1]] * 5
            )
            return rest

        for sequence, expected in (
            ([WiserHubRESTError("refused"), WiserHubConnectionError("lost")],
             PassiveWriteOutcome.UNKNOWN),
            ([WiserHubRESTError("refused"), WiserHubRESTError("refused")],
             PassiveWriteOutcome.REFUSED),
            ([WiserHubConnectionError("lost"), {}], PassiveWriteOutcome.ACCEPTED),
        ):
            with self.subTest(expected=expected, sequence=sequence):
                rest = await attempt(sequence)
                target = room(1)

                async def send(_target):
                    return await rest._send_command("Room/1", {})

                target.set_target_temperature.side_effect = send
                policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
                auto = automation(policy, channels([1], rooms=[target]))
                with patch("aioWiserHeatAPI.rest_controller.asyncio.sleep", new_callable=AsyncMock):
                    if expected == PassiveWriteOutcome.ACCEPTED:
                        self.assertTrue(await auto.run_automations())
                    else:
                        with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
                            self.assertEqual(await auto.run_automations(),
                                             expected == PassiveWriteOutcome.UNKNOWN)
                self.assertEqual(auto.passive_write_results[1], expected)

    def test_write_attempts_preserve_answers_and_uncertainty_against_later_refusal(self):
        accepted = PassiveWriteOutcome.ACCEPTED
        refused = PassiveWriteOutcome.REFUSED
        unknown = PassiveWriteOutcome.UNKNOWN
        for attempts, expected in (
            ([accepted, refused], accepted),
            ([unknown, refused], unknown),
            ([refused, unknown, refused], unknown),
            ([refused, refused], refused),
            ([accepted, unknown], unknown),
            ([accepted, unknown, refused, accepted], accepted),
        ):
            with self.subTest(attempts=attempts):
                self.assertEqual(passive_write_outcome(attempts), expected)

    async def test_controller_names_channels_before_domain_read_and_keeps_raw_facts(self):
        events = []

        class OrderedPolicy(Policy):
            def opted_in_channels(self):
                events.append("names")
                return (1,)

        policy = OrderedPolicy()
        rest = _WiserRestController()
        rest._wiser_connection_info = SimpleNamespace(host="offline", port=80)
        rest._api_parameters.passive_mode_policy = policy

        async def read(*_, **__):
            events.append("read")
            return {"System": {"BoilerSettings": {"ControlType": "HeatSourceType_RelayControlled"}}}

        rest._do_hub_action = AsyncMock(side_effect=read)
        await rest.get_hub_data(WISERHUBDOMAIN)
        self.assertEqual(events, ["names", "read"])
        self.assertEqual(rest._passive_hub_type.value, "HeatSourceType_RelayControlled")
        self.assertTrue(rest._passive_hub_type.reported)

    async def test_invalid_or_raising_pre_read_never_retries_or_writes_as_base(self):
        for names in (RuntimeError("lookup failed"), (1, "2"), (True,), None):
            with self.subTest(names=names):
                target = room(1, target=20)
                policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
                policy.opted_in_channels = MagicMock(
                    side_effect=names if isinstance(names, Exception) else None,
                    return_value=names,
                )
                rest = _WiserRestController()
                rest._api_parameters.passive_mode_policy = policy
                auto = _WiserHeatingChannelAutomations(rest, channels([1], rooms=[target]))
                rest._wiser_connection_info = SimpleNamespace(host="offline", port=80)
                rest._do_hub_action = AsyncMock(return_value={})
                with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                    await rest.get_hub_data(WISERHUBDOMAIN)
                    self.assertFalse(await auto.run_automations())
                policy.opted_in_channels.assert_called_once_with()
                self.assertEqual(len(policy.calls), 1)
                target.set_target_temperature.assert_not_awaited()

    async def test_genuine_empty_opt_in_keeps_base_and_never_retries(self):
        target = room(1, target=20)
        policy = Policy((), {})
        policy.opted_in_channels = MagicMock(return_value=())
        rest = _WiserRestController()
        rest._api_parameters.passive_mode_policy = policy
        auto = _WiserHeatingChannelAutomations(rest, channels([1], rooms=[target]))
        rest._wiser_connection_info = SimpleNamespace(host="offline", port=80)
        rest._do_hub_action = AsyncMock(return_value={})
        await rest.get_hub_data(WISERHUBDOMAIN)
        self.assertTrue(await auto.run_automations())
        policy.opted_in_channels.assert_called_once_with()
        self.assertEqual(len(policy.calls), 1)
        target.set_target_temperature.assert_awaited_once_with(15)

    async def test_invalid_response_and_missing_reply_are_unknown_not_refusals(self):
        for first, expected in (
            (b"not json", PassiveWriteOutcome.UNKNOWN),
            (b"", PassiveWriteOutcome.ACCEPTED),
            (None, PassiveWriteOutcome.UNKNOWN),
        ):
            with self.subTest(first=first):
                rest = _WiserRestController()
                rest._wiser_connection_info = SimpleNamespace(
                    host="offline", port=80, secret="offline",
                )
                session = MagicMock()
                response = session.request.return_value.__aenter__.return_value
                response.status = 200
                response.ok = True
                if first is None:
                    response.read = AsyncMock(side_effect=ConnectionResetError("lost"))
                else:
                    response.read = AsyncMock(return_value=first)
                target = room(1)

                async def send(_):
                    return await rest._send_command("Room/1", {})

                target.set_target_temperature.side_effect = send
                policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
                auto = automation(policy, channels([1], rooms=[target]))
                with (
                    patch("aioWiserHeatAPI.rest_controller.aiohttp.ClientSession") as client,
                    patch("aioWiserHeatAPI.rest_controller.aiohttp.TCPConnector"),
                    patch("aioWiserHeatAPI.rest_controller.asyncio.sleep", new_callable=AsyncMock),
                ):
                    client.return_value.__aenter__.return_value = session
                    if expected == PassiveWriteOutcome.ACCEPTED:
                        self.assertTrue(await auto.run_automations())
                    else:
                        with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
                            self.assertTrue(await auto.run_automations())
                self.assertEqual(auto.passive_write_results[1], expected)

    async def test_http_fallback_preserves_refusal_and_unknown_classification(self):
        for first, expected in (
            (WiserHubAuthenticationError("auth"), PassiveWriteOutcome.REFUSED),
            (WiserHubRESTError("refused"), PassiveWriteOutcome.REFUSED),
            (WiserHubResponseError("malformed"), PassiveWriteOutcome.UNKNOWN),
            (WiserHubConnectionError("lost"), PassiveWriteOutcome.UNKNOWN),
        ):
            with self.subTest(first=first):
                rest = _WiserRestController()
                rest._wiser_connection_info = SimpleNamespace(host="offline", port=80)
                rest._execute_request = AsyncMock(side_effect=[first] * 5)
                target = room(1)

                async def send(_):
                    return await rest._send_command("Room/1", {})

                target.set_target_temperature.side_effect = send
                policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
                auto = automation(policy, channels([1], rooms=[target]))
                with patch("aioWiserHeatAPI.rest_controller.asyncio.sleep", new_callable=AsyncMock):
                    with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
                        self.assertEqual(await auto.run_automations(),
                                         expected == PassiveWriteOutcome.UNKNOWN)
                self.assertEqual(auto.passive_write_results[1], expected)

    async def test_absent_reply_and_malformed_fallback_are_unknown(self):
        for failure in (WiserHubConnectionError("lost"), WiserHubConnectionError(WiserHubResponseError("malformed"))):
            with self.subTest(failure=failure):
                target = room(1)
                if failure.args[0] != "lost":
                    target.set_target_temperature.side_effect = failure
                else:
                    rest = _WiserRestController()
                    rest._wiser_connection_info = SimpleNamespace(host="offline", port=80)
                    rest._execute_request = AsyncMock(side_effect=failure)

                    async def send(_):
                        return await rest._send_command("Room/1", {})

                    target.set_target_temperature.side_effect = send
                policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
                auto = automation(policy, channels([1], rooms=[target]))
                with patch("aioWiserHeatAPI.rest_controller.asyncio.sleep", new_callable=AsyncMock):
                    with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
                        self.assertTrue(await auto.run_automations())
                self.assertEqual(auto.passive_write_results[1], PassiveWriteOutcome.UNKNOWN)

    async def test_async_reporter_completes_even_after_write_cancellation(self):
        target = room(1)
        target.set_target_temperature.side_effect = asyncio.CancelledError()
        events = []

        class AsyncPolicy(Policy):
            async def report_write_results(self, results):
                await asyncio.sleep(0)
                events.append(results)

        policy = AsyncPolicy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1], rooms=[target]))
        with self.assertRaises(asyncio.CancelledError):
            await auto.run_automations()
        self.assertEqual(events, [{1: PassiveWriteOutcome.UNKNOWN}])

    async def test_refusal_followed_by_cancellation_is_unknown(self):
        rest = _WiserRestController()
        rest._wiser_connection_info = SimpleNamespace(host="offline", port=80)
        rest._execute_request = AsyncMock(side_effect=[
            WiserHubRESTError("refused"), asyncio.CancelledError(),
        ])
        target = room(1)

        async def send(_):
            return await rest._send_command("Room/1", {})

        target.set_target_temperature.side_effect = send
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1], rooms=[target]))
        with patch("aioWiserHeatAPI.rest_controller.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaises(asyncio.CancelledError):
                await auto.run_automations()
        self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.UNKNOWN}])

    async def test_snapshot_property_errors_and_bad_memberships_do_not_stop_other_channels(self):
        for membership in (None, 123, ["bad", 1], [True, 1]):
            with self.subTest(membership=membership):
                broken = room(1, target=20)
                good = room(2, target=20)
                source = room(3, passive=False)
                del broken.current_temperature

                class UnreadableRoom(SimpleNamespace):
                    @property
                    def current_temperature(self):
                        raise RuntimeError("room data unreadable")

                unreadable = UnreadableRoom(**vars(broken))
                policy = Policy((1, 2), {
                    1: PassiveDecision(PassiveOutcome.UPLIFT),
                    2: PassiveDecision(PassiveOutcome.UPLIFT),
                })
                bad_channel = SimpleNamespace(id=1, room_ids=membership,
                                              _data={"RoomIds": membership})
                channel_data = channels([2, 3], rooms=[unreadable, good, source])
                channel_data.all[0].id = 2
                channel_data.all.insert(0, bad_channel)
                auto = automation(policy, channel_data)
                with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                    self.assertTrue(await auto.run_automations())
                self.assertFalse(policy.calls[0].channels[1].room_ids.reported)
                unreadable.set_target_temperature.assert_not_awaited()
                good.set_target_temperature.assert_awaited_once_with(17.5)

    async def test_invalid_temperature_and_bounds_are_contained_per_room(self):
        bad_current = room(1, current="invalid", target=20)
        bad_bounds = room(2, lower=20, upper=15, target=18)
        bad_upper = room(3, upper=float("nan"), target=20)
        good = room(4, target=20)
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1, 2, 3, 4], rooms=[
            bad_current, bad_bounds, bad_upper, good,
        ]))
        with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
            self.assertTrue(await auto.run_automations())
        bad_current.set_target_temperature.assert_awaited_once_with(15)
        bad_bounds.set_target_temperature.assert_awaited_once_with(20)
        bad_upper.set_target_temperature.assert_not_awaited()
        good.set_target_temperature.assert_awaited_once_with(17.5)

    async def test_known_shared_room_respects_all_channel_decisions(self):
        for outcome in (None, PassiveOutcome.NO_WRITE, PassiveOutcome.MINIMUM_ONLY):
            with self.subTest(outcome=outcome):
                shared = room(1, target=20)
                source = room(2, passive=False, demand=50)
                policy = Policy((1, 2), {
                    1: PassiveDecision(outcome) if outcome else None,
                    2: PassiveDecision(PassiveOutcome.BASE),
                })
                auto = automation(policy, channels([1, 2], [1, 2], rooms=[shared, source]))
                if outcome is None:
                    with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
                        self.assertFalse(await auto.run_automations())
                else:
                    self.assertEqual(await auto.run_automations(),
                                     outcome == PassiveOutcome.MINIMUM_ONLY)
                if outcome == PassiveOutcome.MINIMUM_ONLY:
                    shared.set_target_temperature.assert_awaited_once_with(15)
                else:
                    shared.set_target_temperature.assert_not_awaited()

    async def test_known_shared_room_respects_legacy_and_base_opt_in(self):
        for opt_in in ((1,), (1, 2)):
            with self.subTest(opt_in=opt_in):
                shared = room(1, target=20)
                source = room(2, passive=False, demand=50)
                decisions = {1: PassiveDecision(PassiveOutcome.NO_WRITE)}
                if 2 in opt_in:
                    decisions[2] = PassiveDecision(PassiveOutcome.BASE)
                policy = Policy(opt_in, decisions)
                auto = automation(policy, channels([1, 2], [1, 2], rooms=[shared, source]))
                self.assertFalse(await auto.run_automations())
                shared.set_target_temperature.assert_not_awaited()

    async def test_shared_room_stays_closed_after_policy_error_and_limiter_still_uses_base(self):
        shared = room(1, target=20)
        limiter = room(2, target=20, limiter=True)
        source = room(3, passive=False, demand=50)
        policy = Policy((1,), RuntimeError("decision failed"))
        auto = automation(policy, channels([1, 2, 3], [1, 2, 3],
                                          rooms=[shared, limiter, source]),
                          passive_mode_temperature_limiter_provider=lambda room: room.limiter)
        with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
            self.assertTrue(await auto.run_automations())
        shared.set_target_temperature.assert_not_awaited()
        self.assertEqual(limiter.set_target_temperature.await_args_list,
                         [unittest.mock.call(15), unittest.mock.call(15)])
        self.assertEqual(auto.passive_write_results, {
            1: PassiveWriteOutcome.NOT_SENT, 2: PassiveWriteOutcome.ACCEPTED,
        })

    async def test_limiter_base_results_and_explicit_no_write_keeps_limiter_base(self):
        for outcome in (PassiveOutcome.BASE, PassiveOutcome.NO_WRITE):
            with self.subTest(outcome=outcome):
                limiter = room(1, target=20, limiter=True)
                ordinary = room(2, target=20)
                source = room(3, passive=False, demand=50)
                policy = Policy((1,), {1: PassiveDecision(outcome)})
                auto = automation(policy, channels([1, 2, 3], rooms=[limiter, ordinary, source]),
                                  passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                self.assertTrue(await auto.run_automations())
                limiter.set_target_temperature.assert_awaited_once_with(15)
                if outcome == PassiveOutcome.BASE:
                    ordinary.set_target_temperature.assert_awaited_once_with(17.5)
                    self.assertEqual(auto.passive_write_results, {
                        1: PassiveWriteOutcome.ACCEPTED, 2: PassiveWriteOutcome.ACCEPTED,
                    })
                else:
                    ordinary.set_target_temperature.assert_not_awaited()
                    self.assertEqual(auto.passive_write_results, {
                        1: PassiveWriteOutcome.ACCEPTED, 2: PassiveWriteOutcome.NOT_SENT,
                    })

    async def test_non_base_limiter_reports_accepted_unchanged_and_explicit_veto(self):
        for outcome in (PassiveOutcome.NO_WRITE, PassiveOutcome.MINIMUM_ONLY,
                        PassiveOutcome.UPLIFT):
            for target, veto in ((20, False), (15, False), (20, True)):
                with self.subTest(outcome=outcome, target=target, veto=veto):
                    limiter = room(1, target=target, limiter=True)
                    source = room(2, passive=False, demand=50)
                    policy = Policy((1,), {
                        1: PassiveDecision(outcome, (1,) if veto else ()),
                    })
                    auto = automation(policy, channels([1, 2], rooms=[limiter, source]),
                                      passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                    self.assertEqual(await auto.run_automations(), target != 15 and not veto)
                    if target == 15 or veto:
                        limiter.set_target_temperature.assert_not_awaited()
                        expected = PassiveWriteOutcome.NOT_SENT
                    else:
                        limiter.set_target_temperature.assert_awaited_once_with(15)
                        expected = PassiveWriteOutcome.ACCEPTED
                    self.assertEqual(auto.passive_write_results, {1: expected})
                    self.assertEqual(policy.reports, [{1: expected}])

    async def test_non_base_limiter_propagates_write_errors_and_cancellation(self):
        for outcome in (PassiveOutcome.NO_WRITE, PassiveOutcome.MINIMUM_ONLY,
                        PassiveOutcome.UPLIFT):
            for failure, expected in (
                (WiserHubRESTError("refused"), PassiveWriteOutcome.REFUSED),
                (WiserHubConnectionError("lost"), PassiveWriteOutcome.UNKNOWN),
                (asyncio.CancelledError(), PassiveWriteOutcome.UNKNOWN),
            ):
                with self.subTest(outcome=outcome, failure=failure):
                    limiter, later = room(1, target=20, limiter=True), room(2)
                    limiter.set_target_temperature.side_effect = failure
                    policy = Policy((1, 2), {
                        1: PassiveDecision(outcome),
                        2: PassiveDecision(PassiveOutcome.UPLIFT),
                    })
                    auto = automation(policy, channels([1], [2], rooms=[limiter, later]),
                                      passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                    with self.assertRaises(type(failure)):
                        await auto.run_automations()
                    limiter.set_target_temperature.assert_awaited_once_with(15)
                    later.set_target_temperature.assert_not_awaited()
                    self.assertEqual(policy.reports, [{
                        1: expected, 2: PassiveWriteOutcome.NOT_SENT,
                    }])

    async def test_non_base_limiter_false_write_reply_is_unknown(self):
        limiter = room(1, target=20, limiter=True)
        limiter.set_target_temperature.return_value = False
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.NO_WRITE)})
        auto = automation(policy, channels([1], rooms=[limiter]),
                          passive_mode_temperature_limiter_provider=lambda room: room.limiter)
        self.assertTrue(await auto.run_automations())
        self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.UNKNOWN}])

    async def test_limiter_schedule_following_is_unchanged_on_opted_channel(self):
        for outcome in (PassiveOutcome.BASE, PassiveOutcome.MINIMUM_ONLY,
                        PassiveOutcome.UPLIFT):
            with self.subTest(outcome=outcome):
                limiter = room(1, target=20, limiter=True)
                limiter.passive_lower_limit_follows_schedule = True
                policy = Policy((1,), {1: PassiveDecision(outcome)})
                auto = automation(policy, channels([1], rooms=[limiter]),
                                  passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                self.assertFalse(await auto.run_automations())
                limiter.set_target_temperature.assert_not_awaited()
                self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.NOT_SENT}])

    async def test_shared_limiter_written_via_legacy_is_not_reported_as_not_sent(self):
        for opted in ((1,), (2,)):
            with self.subTest(opted=opted):
                limiter = room(1, target=20, limiter=True)
                writes = []
                limiter.set_target_temperature.side_effect = lambda target: writes.append(target) or True
                policy = Policy(opted, {opted[0]: PassiveDecision(PassiveOutcome.NO_WRITE)})
                auto = automation(policy, channels([1], [1], rooms=[limiter]),
                                  passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                self.assertTrue(await auto.run_automations())
                self.assertEqual(writes, [15, 15])
                self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.ACCEPTED}])

    async def test_shared_limiter_keeps_acceptance_after_later_explicit_refusal(self):
        for opted in ((1,), (2,)):
            with self.subTest(opted=opted):
                limiter = room(1, target=20, limiter=True)
                failure = WiserHubRESTError("refused")
                limiter.set_target_temperature.side_effect = [True, failure]
                policy = Policy(opted, {opted[0]: PassiveDecision(PassiveOutcome.NO_WRITE)})
                auto = automation(policy, channels([1], [1], rooms=[limiter]),
                                  passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                with self.assertRaises(WiserHubRESTError) as raised:
                    await auto.run_automations()
                self.assertIs(raised.exception, failure)
                self.assertEqual(limiter.set_target_temperature.await_args_list,
                                 [unittest.mock.call(15), unittest.mock.call(15)])
                self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.ACCEPTED}])
                self.assertEqual(auto.passive_write_results, policy.reports[0])
                self.assertEqual(auto._wiser_rest_controller._api_parameters._passive_mode_write_results,
                                 policy.reports[0])

    async def test_shared_limiter_lost_reply_or_cancellation_requires_later_success(self):
        for opted in ((1,), (2,)):
            for sequence, expected in (
                ((False, True), PassiveWriteOutcome.ACCEPTED),
                ((False, False), PassiveWriteOutcome.UNKNOWN),
                ((True, False), PassiveWriteOutcome.UNKNOWN),
                ((False, WiserHubRESTError("refused")), PassiveWriteOutcome.UNKNOWN),
                ((True, WiserHubConnectionError("lost")), PassiveWriteOutcome.UNKNOWN),
                ((True, asyncio.CancelledError()), PassiveWriteOutcome.UNKNOWN),
            ):
                with self.subTest(opted=opted, sequence=sequence):
                    limiter = room(1, target=20, limiter=True)
                    limiter.set_target_temperature.side_effect = sequence
                    policy = Policy(opted, {opted[0]: PassiveDecision(PassiveOutcome.NO_WRITE)})
                    auto = automation(policy, channels([1], [1], rooms=[limiter]),
                                      passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                    last = sequence[-1]
                    if isinstance(last, BaseException):
                        with self.assertRaises(type(last)) as raised:
                            await auto.run_automations()
                        self.assertIs(raised.exception, last)
                    else:
                        self.assertTrue(await auto.run_automations())
                    self.assertEqual(limiter.set_target_temperature.await_args_list,
                                     [unittest.mock.call(15), unittest.mock.call(15)])
                    self.assertEqual(policy.reports, [{1: expected}])
                    self.assertEqual(auto.passive_write_results, policy.reports[0])
                    self.assertEqual(auto._wiser_rest_controller._api_parameters._passive_mode_write_results,
                                     policy.reports[0])

    async def test_shared_limiter_legacy_only_writes_report_without_opted_send(self):
        for opted in ((1,), (2,)):
            for reply, expected in ((True, PassiveWriteOutcome.ACCEPTED),
                                    (False, PassiveWriteOutcome.UNKNOWN),
                                    (WiserHubRESTError("refused"), PassiveWriteOutcome.REFUSED),
                                    (WiserHubConnectionError("lost"), PassiveWriteOutcome.UNKNOWN)):
                with self.subTest(opted=opted, reply=reply):
                    limiter = room(1, target=20, limiter=True)
                    if isinstance(reply, BaseException):
                        limiter.set_target_temperature.side_effect = reply
                    else:
                        limiter.set_target_temperature.return_value = reply
                    policy = Policy(opted, {opted[0]: PassiveDecision(PassiveOutcome.NO_WRITE)})
                    channel_data = channels([1], [1], rooms=[limiter])
                    opted_channel = channel_data.all[opted[0] - 1]
                    reads = []

                    class OptedChannel(SimpleNamespace):
                        @property
                        def room_ids(self):
                            reads.append("membership")
                            # The snapshot knows the shared room; the opted base channel
                            # does not write it. The legacy channel still has it.
                            return [1] if len(reads) == 1 else []

                    channel_data.all[opted[0] - 1] = OptedChannel(id=opted_channel.id)
                    auto = automation(policy, channel_data,
                                      passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                    if isinstance(reply, BaseException):
                        with self.assertRaises(type(reply)) as raised:
                            await auto.run_automations()
                        self.assertIs(raised.exception, reply)
                    else:
                        self.assertTrue(await auto.run_automations())
                    limiter.set_target_temperature.assert_awaited_once_with(15)
                    self.assertEqual(policy.reports, [{1: expected}])

    async def test_shared_limiter_reporting_does_not_cross_rooms_targets_or_passes(self):
        first = room(1, target=20, limiter=True)
        second = room(2, target=20, limiter=True)
        first.set_target_temperature.side_effect = [True, WiserHubRESTError("second target")]
        second.set_target_temperature.side_effect = (
            lambda target: setattr(second, "current_target_temperature", target) or True
        )
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.NO_WRITE)})
        auto = automation(policy, channels([1, 2], [1, 2], rooms=[second, first]),
                          passive_mode_temperature_limiter_provider=lambda room: room.limiter)

        async def send(target):
            if first.set_target_temperature.await_count == 1:
                first.passive_mode_lower_temp = 16
                return True
            raise WiserHubRESTError("second target")

        first.set_target_temperature.side_effect = send
        with self.assertRaisesRegex(WiserHubRESTError, "second target"):
            await auto.run_automations()
        self.assertEqual(first.set_target_temperature.await_args_list,
                         [unittest.mock.call(15), unittest.mock.call(16)])
        self.assertEqual(policy.reports, [{
            1: PassiveWriteOutcome.REFUSED, 2: PassiveWriteOutcome.ACCEPTED,
        }])

        first.current_target_temperature = 20
        second.current_target_temperature = 15
        first.set_target_temperature.side_effect = WiserHubRESTError("next pass")
        with self.assertRaisesRegex(WiserHubRESTError, "next pass"):
            await auto.run_automations()
        self.assertEqual(policy.reports[-1], {
            1: PassiveWriteOutcome.REFUSED, 2: PassiveWriteOutcome.NOT_SENT,
        })
        self.assertEqual(len(policy.reports), 2)

    async def test_shared_limiter_same_target_does_not_carry_results_between_passes(self):
        limiter = room(1, target=20, limiter=True)
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.NO_WRITE)})
        auto = automation(policy, channels([1], [1], rooms=[limiter]),
                          passive_mode_temperature_limiter_provider=lambda room: room.limiter)

        async def send_once(target):
            limiter.current_target_temperature = target
            return True

        limiter.set_target_temperature.side_effect = send_once
        self.assertTrue(await auto.run_automations())
        limiter.set_target_temperature.assert_awaited_once_with(15)
        self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.ACCEPTED}])

        limiter.current_target_temperature = 20
        limiter.set_target_temperature.reset_mock()
        limiter.set_target_temperature.side_effect = WiserHubRESTError("next pass")
        with self.assertRaisesRegex(WiserHubRESTError, "next pass"):
            await auto.run_automations()
        limiter.set_target_temperature.assert_awaited_once_with(15)
        self.assertEqual(policy.reports, [
            {1: PassiveWriteOutcome.ACCEPTED}, {1: PassiveWriteOutcome.REFUSED},
        ])

    async def test_ordinary_legacy_write_does_not_report_a_shared_room(self):
        shared = room(1, target=20)
        shared.set_target_temperature.side_effect = (
            lambda target: setattr(shared, "current_target_temperature", target) or True
        )
        policy = Policy((2,), {2: PassiveDecision(PassiveOutcome.BASE)})
        auto = automation(policy, channels([1], [1], rooms=[shared]))
        self.assertTrue(await auto.run_automations())
        shared.set_target_temperature.assert_awaited_once_with(15)
        self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.NOT_SENT}])

    async def test_unreadable_limiter_keeps_no_policy_and_legacy_errors(self):
        for opted in (None, (2,)):
            for attribute in ("passive_lower_limit_follows_schedule", "passive_mode_lower_temp"):
                with self.subTest(opted=opted, attribute=attribute):
                    broken = room(1, target=20, limiter=True)
                    delattr(broken, attribute)

                    class UnreadableRoom(SimpleNamespace):
                        @property
                        def passive_lower_limit_follows_schedule(self):
                            if attribute == "passive_lower_limit_follows_schedule":
                                raise RuntimeError("schedule unavailable")
                            return False

                        @property
                        def passive_mode_lower_temp(self):
                            if attribute == "passive_mode_lower_temp":
                                raise RuntimeError("lower unavailable")
                            return 15

                    broken = UnreadableRoom(**vars(broken))
                    policy = Policy(opted, {2: PassiveDecision(PassiveOutcome.NO_WRITE)}) if opted else None
                    auto = automation(policy, channels([1], [2], rooms=[broken]),
                                      passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                    if opted and attribute == "passive_mode_lower_temp":
                        with self.assertLogs("aioWiserHeatAPI.passive_contract", level="WARNING"):
                            with self.assertRaisesRegex(RuntimeError, "lower unavailable"):
                                await auto.run_automations()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "unavailable"):
                            await auto.run_automations()
                    broken.set_target_temperature.assert_not_awaited()

    async def test_unreadable_limiter_schedule_and_lower_are_contained_only_on_opted_path(self):
        for outcome in (PassiveOutcome.NO_WRITE, PassiveOutcome.MINIMUM_ONLY,
                        PassiveOutcome.UPLIFT, PassiveOutcome.BASE):
            for attribute in ("passive_lower_limit_follows_schedule", "passive_mode_lower_temp"):
                for failure in (RuntimeError("unreadable"), None, "invalid",
                                float("nan"), float("inf"), True):
                    if attribute == "passive_lower_limit_follows_schedule" and not isinstance(failure, RuntimeError):
                        continue
                    with self.subTest(outcome=outcome, attribute=attribute, failure=failure):
                        broken, good = room(1, target=20, limiter=True), room(2, target=20)
                        if isinstance(failure, Exception):
                            delattr(broken, attribute)

                            class UnreadableRoom(SimpleNamespace):
                                @property
                                def passive_lower_limit_follows_schedule(self):
                                    if attribute == "passive_lower_limit_follows_schedule":
                                        raise failure
                                    return False

                                @property
                                def passive_mode_lower_temp(self):
                                    if attribute == "passive_mode_lower_temp":
                                        raise failure
                                    return 15

                            broken = UnreadableRoom(**vars(broken))
                        else:
                            setattr(broken, attribute, failure)
                        policy = Policy((1,), {1: PassiveDecision(outcome)})
                        auto = automation(policy, channels([1], [2], rooms=[broken, good]),
                                          passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                        with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                            self.assertTrue(await auto.run_automations())
                        broken.set_target_temperature.assert_not_awaited()
                        good.set_target_temperature.assert_awaited_once_with(15)
                        self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.NOT_SENT}])

    async def test_unreadable_limiter_does_not_stop_other_opted_channels_or_same_channel_rooms(self):
        for attribute in ("passive_lower_limit_follows_schedule", "passive_mode_lower_temp"):
            with self.subTest(attribute=attribute):
                broken, same, other = room(1, target=20, limiter=True), room(2), room(3)
                delattr(broken, attribute)

                class UnreadableRoom(SimpleNamespace):
                    @property
                    def passive_lower_limit_follows_schedule(self):
                        if attribute == "passive_lower_limit_follows_schedule":
                            raise RuntimeError("schedule unavailable")
                        return False

                    @property
                    def passive_mode_lower_temp(self):
                        if attribute == "passive_mode_lower_temp":
                            raise RuntimeError("lower unavailable")
                        return 15

                broken = UnreadableRoom(**vars(broken))
                policy = Policy((1, 2), {
                    1: PassiveDecision(PassiveOutcome.UPLIFT),
                    2: PassiveDecision(PassiveOutcome.UPLIFT),
                })
                auto = automation(policy, channels([1, 2], [3], rooms=[broken, same, other]),
                                  passive_mode_temperature_limiter_provider=lambda room: room.limiter)
                with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                    self.assertTrue(await auto.run_automations())
                broken.set_target_temperature.assert_not_awaited()
                same.set_target_temperature.assert_awaited_once_with(17.5)
                other.set_target_temperature.assert_awaited_once_with(17.5)
                self.assertEqual(policy.reports, [{
                    1: PassiveWriteOutcome.NOT_SENT, 2: PassiveWriteOutcome.ACCEPTED,
                    3: PassiveWriteOutcome.ACCEPTED,
                }])

    async def test_base_limiter_invalid_lower_does_not_stop_active_room_writes(self):
        limiter, ordinary, source = room(1, target=20, limiter=True), room(2), room(3, passive=False, demand=50)
        limiter.passive_mode_lower_temp = "invalid"
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.BASE)})
        auto = automation(policy, channels([1, 2, 3], rooms=[limiter, ordinary, source]),
                          passive_mode_temperature_limiter_provider=lambda room: room.limiter)
        with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
            self.assertTrue(await auto.run_automations())
        limiter.set_target_temperature.assert_not_awaited()
        ordinary.set_target_temperature.assert_awaited_once_with(17.5)
        self.assertEqual(policy.reports, [{
            1: PassiveWriteOutcome.NOT_SENT, 2: PassiveWriteOutcome.ACCEPTED,
        }])

    async def test_real_refresh_reuses_pre_read_and_decides_once_per_fresh_pass(self):
        domain = {
            "System": {"UnixTime": 1, "BoilerSettings": {
                "ControlType": "HeatSourceType_RelayControlled"}},
            "Tariffs": {"present": True},
            "Device": [],
            "HeatingChannel": [{"id": 1, "RoomIds": [1]}],
            "Room": [{"id": 1, "Name": "Passive", "Mode": "Auto",
                      "DisplayedSetPoint": 200, "CalculatedTemperature": 171}],
        }
        events = []
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.MINIMUM_ONLY)})
        lookup = policy.opted_in_channels

        def names():
            events.append("names")
            return lookup

        policy.opted_in_channels = MagicMock(side_effect=names)
        original = policy.decide

        async def decide(snapshot):
            events.append("decide")
            return await original(snapshot)

        policy.decide = decide
        api = WiserAPI("offline", "secret")
        api.api_parameters.passive_mode_policy = policy
        api._wiser_rest_controller._extra_config = SimpleNamespace(
            config=lambda *_: {"passive_mode": True, "min": 15, "max": 22}
        )
        api._wiser_rest_controller.get_extra_config_data = AsyncMock()

        async def transport(action, url, data=None, *args, **kwargs):
            if action.value == "get":
                if url == WISERHUBDOMAIN:
                    events.append("domain")
                    return copy.deepcopy(domain)
                return {"Station": {"NetworkInterface": {"HostName": "offline"}}}
            events.append("write")
            domain["Room"][0]["DisplayedSetPoint"] = data["RequestOverride"]["SetPoint"]
            return {"accepted": True}

        api._wiser_rest_controller._execute_request = AsyncMock(side_effect=transport)
        await api.read_hub_data()
        self.assertEqual([event for event in events if event != "names"],
                         ["domain", "decide", "write", "domain"])
        self.assertEqual(events[0], "names")
        self.assertEqual(len(policy.calls), 1)
        self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.ACCEPTED}])
        events.clear()
        domain["Room"][0]["DisplayedSetPoint"] = 200
        await api.read_hub_data()
        self.assertEqual([event for event in events if event != "names"],
                         ["domain", "decide", "write", "domain"])
        self.assertEqual(events[0], "names")
        self.assertEqual(len(policy.calls), 2)
        self.assertEqual(policy.opted_in_channels.call_count, 2)

    async def test_confirming_read_does_not_reuse_old_names_after_policy_change(self):
        domain = {
            "System": {"UnixTime": 1},
            "Tariffs": {"present": True},
            "Device": [],
            "HeatingChannel": [{"id": 1, "RoomIds": [1]}],
            "Room": [{"id": 1, "Name": "Passive", "Mode": "Auto",
                      "DisplayedSetPoint": 200, "CalculatedTemperature": 171}],
        }
        first = Policy((1,), {1: PassiveDecision(PassiveOutcome.MINIMUM_ONLY)})
        second = Policy((2,), {2: PassiveDecision(PassiveOutcome.NO_WRITE)})
        api = WiserAPI("offline", "secret")
        api.api_parameters.passive_mode_policy = first
        api._wiser_rest_controller._extra_config = SimpleNamespace(
            config=lambda *_: {"passive_mode": True, "min": 15, "max": 22}
        )
        api._wiser_rest_controller.get_extra_config_data = AsyncMock()
        calls = []

        async def transport(action, url, data=None, *args, **kwargs):
            if action.value == "get":
                if url == WISERHUBDOMAIN:
                    calls.append("domain")
                    return copy.deepcopy(domain)
                return {"Station": {"NetworkInterface": {"HostName": "offline"}}}
            calls.append("write")
            api.api_parameters.passive_mode_policy = second
            domain["Room"][0]["DisplayedSetPoint"] = data["RequestOverride"]["SetPoint"]
            return {"accepted": True}

        api._wiser_rest_controller._execute_request = AsyncMock(side_effect=transport)
        await api.read_hub_data()
        self.assertEqual(calls, ["domain", "write", "domain"])
        self.assertEqual(len(first.calls), 1)
        self.assertEqual(len(second.calls), 0)
        await api.read_hub_data()
        self.assertEqual(len(second.calls), 1)
        self.assertEqual(calls, ["domain", "write", "domain", "domain"])

    async def test_no_policy_preserves_raw_base_membership_demand_and_exceptions(self):
        for policy in (None, Policy((), {})):
            with self.subTest(policy=policy):
                passive = room(1, target=20)
                source = room(2, passive=False, demand="malformed")
                channel_data = channels([1, 2, "legacy-id"], rooms=[passive, source])
                auto = automation(policy, channel_data)
                if policy is None:
                    with self.assertRaises(TypeError):
                        await auto.run_automations()
                else:
                    with self.assertLogs("aioWiserHeatAPI.passive_contract", level="WARNING"):
                        with self.assertRaises(TypeError):
                            await auto.run_automations()
                passive.set_target_temperature.assert_not_awaited()

        passive = room(1, target=20)
        channel_data = channels([1, "legacy-id"], rooms=[passive])
        auto = automation(None, channel_data)
        self.assertTrue(await auto.run_automations())
        passive.set_target_temperature.assert_awaited_once_with(15)

    async def test_legacy_base_preserves_duplicate_rooms_targets_and_order(self):
        passive = room(1, target=20)
        source = room(2, passive=False, demand=40)
        feature = room(3)
        writes = []
        passive.set_target_temperature.side_effect = (
            lambda target: writes.append((1, target)) or True
        )
        feature.set_target_temperature.side_effect = (
            lambda target: writes.append((3, target)) or True
        )
        policy = Policy((3,), {3: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1, 2, "legacy-id"], [1, 2], [3],
                                          rooms=[passive, source, feature]))
        with self.assertLogs("aioWiserHeatAPI.passive_contract", level="WARNING"):
            self.assertTrue(await auto.run_automations())
        self.assertEqual(writes, [(1, 17.5), (1, 17.5), (3, 17.5)])
        self.assertEqual(auto.passive_write_results, {3: PassiveWriteOutcome.ACCEPTED})

    async def test_named_veto_does_not_weaken_no_write_and_is_additive(self):
        for leave in ((1,), (99,)):
            with self.subTest(leave=leave):
                first, second, third = room(1), room(2), room(3)
                source = room(4, passive=False, demand=50)
                policy = Policy((1, 2), {
                    1: PassiveDecision(PassiveOutcome.NO_WRITE, leave),
                    2: PassiveDecision(PassiveOutcome.BASE),
                })
                auto = automation(policy, channels([1, 2, 4], [2, 3, 4],
                                                  rooms=[first, second, third, source]))
                self.assertTrue(await auto.run_automations())
                first.set_target_temperature.assert_not_awaited()
                second.set_target_temperature.assert_not_awaited()
                third.set_target_temperature.assert_awaited_once_with(17.5)
                self.assertEqual(auto.passive_write_results[1], PassiveWriteOutcome.NOT_SENT)
                self.assertEqual(auto.passive_write_results[2], PassiveWriteOutcome.NOT_SENT)

    async def test_invalid_and_nonfinite_feature_bounds_suppress_writes(self):
        invalid = [room(index, target=20, lower=value)
                   for index, value in enumerate((None, "bad", float("nan"), float("inf")), 1)]
        invalid += [room(5, target=20, upper=None), room(6, target=20, upper="bad"),
                    room(7, target=20, upper=float("-inf"))]
        good = room(8, target=20)
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels(list(range(1, 9)), rooms=invalid + [good]))
        with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
            self.assertTrue(await auto.run_automations())
        for item in invalid:
            item.set_target_temperature.assert_not_awaited()
        good.set_target_temperature.assert_awaited_once_with(17.5)

    async def test_unusable_feature_current_gives_safe_minimum_not_uplift(self):
        for current in (None, "invalid", float("nan"), float("inf"), True):
            with self.subTest(current=current):
                target = room(1, current=current, target=20)
                policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
                auto = automation(policy, channels([1], rooms=[target]))
                if current is None:
                    self.assertTrue(await auto.run_automations())
                else:
                    with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
                        self.assertTrue(await auto.run_automations())
                target.set_target_temperature.assert_awaited_once_with(15)

    async def test_shared_feature_room_is_not_preempted_by_legacy_base(self):
        for opted in ((1,), (1, 2)):
            with self.subTest(opted=opted):
                shared = room(1, target=20)
                source = room(2, passive=False, demand=50)
                decisions = {1: PassiveDecision(PassiveOutcome.UPLIFT)}
                if 2 in opted:
                    decisions[2] = PassiveDecision(PassiveOutcome.BASE)
                policy = Policy(opted, decisions)
                auto = automation(policy, channels([1, 2], [1, 2],
                                                  rooms=[shared, source]))
                self.assertTrue(await auto.run_automations())
                shared.set_target_temperature.assert_awaited_once_with(17.5)
                self.assertEqual(auto.passive_write_results, {1: PassiveWriteOutcome.ACCEPTED})

    async def test_opted_base_reports_truth_and_preserves_base_failures(self):
        target = room(1, target=20)
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.BASE)})
        auto = automation(policy, channels([1], rooms=[target]))
        self.assertTrue(await auto.run_automations())
        self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.ACCEPTED}])

        target = room(1, target=20)
        target.set_target_temperature.side_effect = WiserHubRESTError("refused")
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.BASE)})
        auto = automation(policy, channels([1], rooms=[target]))
        with self.assertRaisesRegex(WiserHubRESTError, "refused"):
            await auto.run_automations()
        self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.REFUSED}])

    async def test_json_null_is_successful_without_retries_for_get_and_patch(self):
        for action in ("get", "patch"):
            with self.subTest(action=action):
                rest = _WiserRestController()
                rest._wiser_connection_info = SimpleNamespace(host="offline", port=80, secret="offline")
                session = MagicMock()
                response = session.request.return_value.__aenter__.return_value
                response.status, response.ok = 200, True
                response.read = AsyncMock(return_value=b"null")
                with (
                    patch("aioWiserHeatAPI.rest_controller.aiohttp.ClientSession") as client,
                    patch("aioWiserHeatAPI.rest_controller.aiohttp.TCPConnector"),
                ):
                    client.return_value.__aenter__.return_value = session
                    method = rest.get_hub_data if action == "get" else rest._send_command
                    self.assertIsNone(await method(WISERHUBDOMAIN if action == "get" else "Room/1",
                                                   *(() if action == "get" else ({},))))
                response.read.assert_awaited_once()

    async def test_ambiguous_server_errors_are_unknown_without_changing_retries(self):
        for status, expected in ((500, PassiveWriteOutcome.UNKNOWN),
                                 (503, PassiveWriteOutcome.UNKNOWN),
                                 (400, PassiveWriteOutcome.REFUSED),
                                 (403, PassiveWriteOutcome.REFUSED)):
            with self.subTest(status=status):
                rest = _WiserRestController()
                rest._wiser_connection_info = SimpleNamespace(host="offline", port=80, secret="offline")
                session = MagicMock()
                response = session.request.return_value.__aenter__.return_value
                response.status, response.ok = status, False
                response.headers = {}
                response.read = AsyncMock(return_value=b"error")
                target = room(1)

                async def send(_):
                    return await rest._send_command("Room/1", {})

                target.set_target_temperature.side_effect = send
                policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
                auto = automation(policy, channels([1], rooms=[target]))
                with (
                    patch("aioWiserHeatAPI.rest_controller.aiohttp.ClientSession") as client,
                    patch("aioWiserHeatAPI.rest_controller.aiohttp.TCPConnector"),
                    patch("aioWiserHeatAPI.rest_controller.asyncio.sleep", new_callable=AsyncMock),
                ):
                    client.return_value.__aenter__.return_value = session
                    with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
                        await auto.run_automations()
                self.assertEqual(response.read.await_count, 5)
                self.assertEqual(auto.passive_write_results[1], expected)

    async def test_real_task_cancellation_propagates_and_reports_final_outcomes(self):
        target, later = room(1), room(2)
        entered, reported = asyncio.Event(), asyncio.Event()
        events = []

        async def send(_):
            entered.set()
            await asyncio.Event().wait()

        target.set_target_temperature.side_effect = send

        class AsyncPolicy(Policy):
            async def report_write_results(self, results):
                await asyncio.sleep(0)
                events.append(results)
                reported.set()

        policy = AsyncPolicy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1, 2], rooms=[target, later]))
        task = asyncio.create_task(auto.run_automations())
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(reported.is_set())
        self.assertEqual(events, [{1: PassiveWriteOutcome.UNKNOWN, 2: PassiveWriteOutcome.NOT_SENT}])
        later.set_target_temperature.assert_not_awaited()

    async def test_results_are_published_only_at_pass_end(self):
        target = room(1)
        entered, release = asyncio.Event(), asyncio.Event()

        async def send(_):
            entered.set()
            await release.wait()
            return True

        target.set_target_temperature.side_effect = send
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1], rooms=[target]))
        old = {99: PassiveWriteOutcome.REFUSED}
        auto._wiser_rest_controller._api_parameters._passive_mode_write_results = old
        task = asyncio.create_task(auto.run_automations())
        await entered.wait()
        self.assertIs(auto._wiser_rest_controller._api_parameters.passive_mode_write_results, old)
        self.assertEqual(old, {99: PassiveWriteOutcome.REFUSED})
        release.set()
        await task
        self.assertEqual(auto._wiser_rest_controller._api_parameters.passive_mode_write_results,
                         {1: PassiveWriteOutcome.ACCEPTED})
        self.assertEqual(old, {99: PassiveWriteOutcome.REFUSED})

    async def test_replacement_during_domain_read_never_relooks_up_or_decides_old_names(self):
        first = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        second = Policy((2,), {2: PassiveDecision(PassiveOutcome.UPLIFT)})
        first.opted_in_channels = MagicMock(return_value=(1,))
        second.opted_in_channels = MagicMock(return_value=(2,))
        rest = _WiserRestController()
        rest._api_parameters.passive_mode_policy = first
        rest._wiser_connection_info = SimpleNamespace(host="offline", port=80)

        async def transport(*_, **__):
            rest._api_parameters.passive_mode_policy = second
            return {}

        rest._do_hub_action = AsyncMock(side_effect=transport)
        await rest.get_hub_data(WISERHUBDOMAIN)
        target = room(1)
        auto = _WiserHeatingChannelAutomations(rest, channels([1], rooms=[target]))
        with self.assertLogs("aioWiserHeatAPI.helpers.automations", level="WARNING"):
            self.assertFalse(await auto.run_automations())
        first.opted_in_channels.assert_called_once_with()
        second.opted_in_channels.assert_not_called()
        self.assertEqual(first.calls, [])
        self.assertEqual(second.calls, [])
        target.set_target_temperature.assert_not_awaited()

    async def test_json_null_from_real_room_is_accepted_without_retries(self):
        api = WiserAPI("offline", "secret")
        rest = api._wiser_rest_controller
        rest._extra_config = SimpleNamespace(config=lambda *_: {"passive_mode": True})
        session = MagicMock()
        response = session.request.return_value.__aenter__.return_value
        response.status, response.ok = 200, True
        response.read = AsyncMock(return_value=b"null")
        from aioWiserHeatAPI.room import _WiserRoom
        target = _WiserRoom(rest, {"id": 1, "Name": "Passive", "Mode": "Auto",
                                   "DisplayedSetPoint": 150, "CalculatedTemperature": 171},
                             None, [], True)
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        rest._api_parameters.passive_mode_policy = policy
        auto = _WiserHeatingChannelAutomations(rest, channels([1], rooms=[target]))
        with (
            patch("aioWiserHeatAPI.rest_controller.aiohttp.ClientSession") as client,
            patch("aioWiserHeatAPI.rest_controller.aiohttp.TCPConnector"),
        ):
            client.return_value.__aenter__.return_value = session
            self.assertTrue(await auto.run_automations())
        response.read.assert_awaited_once()
        self.assertEqual(policy.reports, [{1: PassiveWriteOutcome.ACCEPTED}])

    async def test_away_without_demand_never_needs_upper_on_base_or_legacy(self):
        for opted in (None, (2,)):
            with self.subTest(opted=opted):
                target = room(1, lower=5, target=15)
                del target.passive_mode_upper_temp

                class AwayRoom(SimpleNamespace):
                    @property
                    def passive_mode_upper_temp(self):
                        raise AssertionError("upper must not be read without demand")

                away = AwayRoom(**vars(target))
                away.is_away_mode = True
                policy = Policy(opted, {2: PassiveDecision(PassiveOutcome.NO_WRITE)}) if opted else None
                auto = automation(policy, channels([1], [2], rooms=[away]))
                if opted:
                    with self.assertLogs("aioWiserHeatAPI.passive_contract", level="WARNING"):
                        self.assertTrue(await auto.run_automations())
                else:
                    self.assertTrue(await auto.run_automations())
                away.set_target_temperature.assert_awaited_once_with(5)

    async def test_unreadable_feature_current_gives_minimum_without_blocking_other_rooms(self):
        broken, good = room(1, target=20), room(2, target=20)
        del broken.current_temperature

        class UnreadableRoom(SimpleNamespace):
            @property
            def current_temperature(self):
                raise RuntimeError("current unavailable")

        broken = UnreadableRoom(**vars(broken))
        policy = Policy((1,), {1: PassiveDecision(PassiveOutcome.UPLIFT)})
        auto = automation(policy, channels([1, 2], rooms=[broken, good]))
        with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
            self.assertTrue(await auto.run_automations())
        broken.set_target_temperature.assert_awaited_once_with(15)
        good.set_target_temperature.assert_awaited_once_with(17.5)

