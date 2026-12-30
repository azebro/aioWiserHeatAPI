"""Offline evidence tests for the passive policy snapshot and minimum sources."""

import copy
import asyncio
import importlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aioWiserHeatAPI.const import TEXT_HEATING, WISERHUBDOMAIN
from aioWiserHeatAPI.exceptions import WiserExtraConfigError
from aioWiserHeatAPI.heating import _WiserHeatingChannel
from aioWiserHeatAPI.helpers.automations import _WiserHeatingChannelAutomations
from aioWiserHeatAPI.helpers.extra_config import _WiserExtraConfig
from aioWiserHeatAPI.passive_contract import (
    PassiveDecision, PassiveFact, PassiveOutcome, build_passive_snapshot,
)
from aioWiserHeatAPI.rest_controller import WiserAPIParams, _WiserRestController
from aioWiserHeatAPI.room import _WiserRoom
from aioWiserHeatAPI.schedule import _WiserSchedule
from aioWiserHeatAPI.wiserhub import WiserAPI


class Policy:
    opted_in_channels = (1,)

    def __init__(self, outcome=PassiveOutcome.NO_WRITE):
        self.snapshots = []
        self.outcome = outcome

    async def decide(self, snapshot):
        self.snapshots.append(snapshot)
        return {1: PassiveDecision(self.outcome)}


def config(values):
    return SimpleNamespace(config=lambda *_: values, loaded=True)


def room(controller, *, data=None, config_values=None, schedule=None):
    raw = {"id": 1, "Name": "Synthetic", "Mode": "Auto",
           "DisplayedSetPoint": 200, "CalculatedTemperature": 171}
    if data:
        raw.update(data)
    if config_values is not None:
        controller._extra_config = config(config_values)
    if schedule is None:
        schedule = SimpleNamespace(current_setting=20, _assignments=[])
    return _WiserRoom(controller, raw, schedule, [], True)


def automation(controller, rooms, channels=None):
    if channels is None:
        channels = [_WiserHeatingChannel({"id": 1, "RoomIds": [item.id for item in rooms]})]
    return _WiserHeatingChannelAutomations(
        controller, SimpleNamespace(all=channels, _rooms=SimpleNamespace(all=rooms))
    )


def real_schedule(rest, current=None):
    data = {"id": 1}
    if current is not None:
        data["CurrentSetpoint"] = current
    return _WiserSchedule(rest, TEXT_HEATING, data, {}, {})


class PassiveFactsTest(unittest.IsolatedAsyncioTestCase):
    async def test_home_invalid_upper_and_unavailable_schedule_keep_native_boundary(self):
        for mode in ("native", "base", "opentherm", "legacy_uncertain", "legacy_disjoint"):
            for source in ("static", "default"):
                for schedule in ("omitted", None, 2000, 150):
                    for lower in (12, 15, 17):
                        with self.subTest(mode=mode, source=source, schedule=schedule, lower=lower):
                            rest = _WiserRestController()
                            target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                          config_values={"passive_mode": True, "min": 13, "max": 22},
                                          schedule=real_schedule(rest))
                            if schedule != "omitted":
                                target.schedule._schedule_data["CurrentSetpoint"] = schedule
                            target._send_command = AsyncMock(return_value=True)
                            calls = []

                            def supplied(item):
                                calls.append("lower")
                                return lower if calls.count("lower") == 1 else 19

                            def upper(item):
                                calls.append("upper")
                                return PassiveFact(True, True, source, True, False)

                            rest._api_parameters.passive_mode_lower_temp_provider = supplied
                            rest._api_parameters.passive_mode_upper_temp_provider = upper
                            channels = [_WiserHeatingChannel({"id": 1, "RoomIds": [1]})]
                            if mode != "native":
                                policy = Policy(PassiveOutcome.BASE)
                                rest._api_parameters.passive_mode_policy = policy
                                if mode == "opentherm":
                                    rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                                if mode.startswith("legacy"):
                                    policy.opted_in_channels = (2,)
                                    if mode == "legacy_uncertain":
                                        channels.append(_WiserHeatingChannel({"id": 2}))
                                    else:
                                        channels.append(_WiserHeatingChannel({"id": 2, "RoomIds": [2]}))
                            with patch("aioWiserHeatAPI.room._LOGGER.warning"):
                                if schedule in (None, 2000):
                                    with self.assertRaises(TypeError):
                                        await automation(rest, [target], channels).run_automations()
                                    target._send_command.assert_not_awaited()
                                else:
                                    await automation(rest, [target], channels).run_automations()
                                    cap = 5 if schedule == "omitted" else 15
                                    target._send_command.assert_awaited_once_with(
                                        {"RequestOverride": {"Type": "Manual",
                                                            "SetPoint": int(min(lower, cap) * 10)}})
                            expected = (["lower", "upper"] if mode in ("native", "legacy_disjoint")
                                        else ["upper", "lower"])
                            self.assertEqual(calls, expected)
                            if mode in ("base", "opentherm", "legacy_uncertain"):
                                facts = policy.snapshots[-1].rooms[1]
                                self.assertFalse(facts.upper.valid)
                                self.assertFalse(facts.lower.valid)
                                self.assertIs(facts.upper.value, True)

    async def test_home_active_heating_keeps_native_cap_or_error_for_typed_invalid_upper(self):
        for mode in ("native", "base", "opentherm", "legacy_uncertain", "legacy_disjoint"):
            for schedule in (None, 150):
                with self.subTest(mode=mode, schedule=schedule):
                    rest = _WiserRestController()
                    target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                  config_values={"passive_mode": True, "min": 13, "max": 22},
                                  schedule=real_schedule(rest))
                    target.schedule._schedule_data["CurrentSetpoint"] = schedule
                    target._send_command = AsyncMock(return_value=True)
                    active = room(rest, data={"id": 2, "PercentageDemand": 50},
                                  config_values={"passive_mode": False})
                    target._extra_config = {"passive_mode": True, "min": 13, "max": 22}
                    calls = []

                    def lower(item):
                        calls.append("lower")
                        return 17

                    def upper(item):
                        calls.append("upper")
                        return PassiveFact(True, True, "static", True, False)

                    rest._api_parameters.passive_mode_lower_temp_provider = lower
                    rest._api_parameters.passive_mode_upper_temp_provider = upper
                    channels = [_WiserHeatingChannel({"id": 1, "RoomIds": [1, 2]})]
                    if mode != "native":
                        policy = Policy(PassiveOutcome.BASE)
                        rest._api_parameters.passive_mode_policy = policy
                        if mode == "opentherm":
                            rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                        if mode.startswith("legacy"):
                            policy.opted_in_channels = (2,)
                            channels.append(_WiserHeatingChannel({"id": 2, "RoomIds": [2]}
                                            if mode == "legacy_disjoint" else {"id": 2}))
                    with patch("aioWiserHeatAPI.room._LOGGER.warning"):
                        if schedule is None:
                            with self.assertRaises(TypeError):
                                await automation(rest, [target, active], channels).run_automations()
                            target._send_command.assert_not_awaited()
                        else:
                            await automation(rest, [target, active], channels).run_automations()
                            target._send_command.assert_awaited_once_with(
                                {"RequestOverride": {"Type": "Manual", "SetPoint": 150}})
                    if mode == "native":
                        if schedule is None:
                            self.assertEqual(calls, ["upper"])
                        else:
                            self.assertEqual((calls[0], calls.count("lower")), ("upper", 1))
                    elif mode == "legacy_disjoint" and schedule is None:
                        self.assertEqual(calls, ["upper"])
                    else:
                        self.assertEqual(calls, ["upper", "lower"])

    async def test_home_missing_or_failed_upper_does_not_invent_a_cap(self):
        for mode in ("native", "base", "opentherm", "legacy_uncertain"):
            for upper_kind in ("missing", "failed"):
                with self.subTest(mode=mode, upper_kind=upper_kind):
                    rest = _WiserRestController()
                    target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                  config_values={"passive_mode": True, "min": 13, "max": 22},
                                  schedule=real_schedule(rest))
                    target.schedule._schedule_data["CurrentSetpoint"] = None
                    target._send_command = AsyncMock(return_value=True)
                    calls = []

                    def lower(item):
                        calls.append("lower")
                        return 17

                    def upper(item):
                        calls.append("upper")
                        if upper_kind == "failed":
                            raise RuntimeError("upper unavailable")
                        return None

                    rest._api_parameters.passive_mode_lower_temp_provider = lower
                    rest._api_parameters.passive_mode_upper_temp_provider = upper
                    channels = [_WiserHeatingChannel({"id": 1, "RoomIds": [1]})]
                    if mode != "native":
                        policy = Policy(PassiveOutcome.BASE)
                        rest._api_parameters.passive_mode_policy = policy
                        if mode == "opentherm":
                            rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                        if mode == "legacy_uncertain":
                            policy.opted_in_channels = (2,)
                            channels.append(_WiserHeatingChannel({"id": 2}))
                    with patch("aioWiserHeatAPI.room._LOGGER.warning"):
                        with self.assertRaises(TypeError):
                            await automation(rest, [target], channels).run_automations()
                    self.assertEqual(calls, ["lower", "upper"] if mode == "native"
                                     else ["upper", "lower"])
                    target._send_command.assert_not_awaited()

    async def test_away_limiter_lower_is_independent_of_invalid_home_max(self):
        for mode in ("native", "base", "opentherm", "legacy_uncertain", "legacy_disjoint", "limiter"):
            for maximum in (None, "bad", float("nan"), float("inf"), -float("inf"), 22):
                for active in (False, True):
                    with self.subTest(mode=mode, maximum=maximum, active=active):
                        rest = _WiserRestController()
                        target = room(rest, data={"SetpointOrigin": "Away"},
                                      config_values={"passive_mode": True, "min": 13, "max": maximum})
                        target._schedule = None
                        target._send_command = AsyncMock(return_value=True)
                        calls = []

                        def limiter(item):
                            calls.append(item.id)
                            return mode == "native" or calls == [item.id]

                        rest._api_parameters.away_mode_target_temperature = 10
                        rest._api_parameters.passive_mode_temperature_limiter_provider = limiter
                        channels = [_WiserHeatingChannel({"id": 1, "RoomIds": [1]})]
                        rooms = [target]
                        if active:
                            source = room(rest, data={"id": 2, "PercentageDemand": 50},
                                          config_values={"passive_mode": False})
                            target._extra_config = {"passive_mode": True, "min": 13, "max": maximum}
                            rooms.append(source)
                            channels[0]._data["RoomIds"] = [1, 2]
                        if mode != "native":
                            policy = Policy(PassiveOutcome.NO_WRITE if mode == "limiter"
                                            else PassiveOutcome.BASE)
                            rest._api_parameters.passive_mode_policy = policy
                            if mode == "opentherm":
                                rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                            if mode.startswith("legacy"):
                                policy.opted_in_channels = (2,)
                                if mode == "legacy_uncertain":
                                    channels.append(_WiserHeatingChannel({"id": 2}))
                                else:
                                    channels.append(_WiserHeatingChannel({"id": 2, "RoomIds": [2]}))
                        with patch("aioWiserHeatAPI.helpers.automations._LOGGER.warning"):
                            await automation(rest, rooms, channels).run_automations()
                        target._send_command.assert_awaited_once_with(
                            {"RequestOverride": {"Type": "Manual", "SetPoint": 100}})
                        if mode != "native":
                            facts = policy.snapshots[-1].rooms[1]
                            if mode == "legacy_disjoint":
                                self.assertFalse(facts.upper.valid)
                                self.assertIsNone(facts.upper.value)
                            elif maximum == 22:
                                self.assertTrue(facts.upper.valid)
                                self.assertEqual(facts.upper.value, 22)
                            else:
                                self.assertFalse(facts.upper.valid)
                                self.assertFalse(facts.upper.confirmed)
                                self.assertIs(facts.upper.value, maximum)
                            if mode not in ("legacy_disjoint",):
                                self.assertEqual((facts.lower.value, facts.lower.valid,
                                                  facts.lower.confirmed), (10, True, True))
                        if mode in ("base", "opentherm", "legacy_uncertain", "limiter"):
                            self.assertEqual(calls.count(1), 1)

    async def test_away_public_upper_preserves_native_behavior_but_not_snapshot_fabrication(self):
        for schedule in ("omitted", None, 2000):
            for mode in ("native", "limiter"):
                with self.subTest(schedule=schedule, mode=mode):
                    rest = _WiserRestController()
                    target = room(rest, data={"SetpointOrigin": "Away"},
                                  config_values={"passive_mode": True, "min": 13, "max": 22},
                                  schedule=real_schedule(rest))
                    if schedule != "omitted":
                        target.schedule._schedule_data["CurrentSetpoint"] = schedule
                    target._send_command = AsyncMock(return_value=True)
                    rest._api_parameters.away_mode_target_temperature = 10
                    rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                    if schedule == "omitted":
                        self.assertEqual(target.passive_mode_upper_temp, 10)
                    else:
                        with self.assertRaises(TypeError):
                            _ = target.passive_mode_upper_temp
                    if mode == "limiter":
                        policy = Policy(PassiveOutcome.NO_WRITE)
                        rest._api_parameters.passive_mode_policy = policy
                    await automation(rest, [target]).run_automations()
                    target._send_command.assert_awaited_once_with(
                        {"RequestOverride": {"Type": "Manual", "SetPoint": 100}})
                    if mode == "limiter":
                        facts = policy.snapshots[-1].rooms[1]
                        self.assertEqual((facts.lower.value, facts.lower.valid), (10, True))
                        self.assertFalse(facts.upper.valid)
                        self.assertEqual(facts.upper.value, 5 if schedule == "omitted" else None)

        for maximum in (None, "bad", float("nan"), float("inf"), -float("inf")):
            with self.subTest(maximum=maximum):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "Away"},
                              config_values={"passive_mode": True, "min": 13, "max": maximum})
                target._schedule = None
                target._send_command = AsyncMock(return_value=True)
                rest._api_parameters.away_mode_target_temperature = 10
                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                if maximum is None or maximum == "bad":
                    with self.assertRaises(TypeError):
                        _ = target.passive_mode_upper_temp
                else:
                    self.assertEqual(target.passive_mode_upper_temp,
                                     float("inf") if maximum == float("inf") else 10)
                snapshot = await self.snapshot(rest, target)
                self.assertFalse(snapshot.rooms[1].upper.valid)
                self.assertIs(snapshot.rooms[1].upper.value, maximum)

    async def test_away_invalid_upper_is_room_local_and_does_not_block_healthy_writes(self):
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "Away"},
                      config_values={"passive_mode": True, "min": 13, "max": "bad"})
        target._schedule = None
        sibling = room(rest, data={"id": 2, "SetpointOrigin": "Away"},
                       config_values={"passive_mode": True, "min": 13, "max": 22})
        sibling._schedule = None
        target._extra_config = {"passive_mode": True, "min": 13, "max": "bad"}
        target._send_command = AsyncMock(return_value=True)
        sibling._send_command = AsyncMock(return_value=True)
        rest._api_parameters.away_mode_target_temperature = 10
        rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
        policy = Policy(PassiveOutcome.NO_WRITE)
        rest._api_parameters.passive_mode_policy = policy
        await automation(rest, [target, sibling]).run_automations()
        facts = policy.snapshots[-1].rooms
        self.assertFalse(facts[1].upper.valid)
        self.assertTrue(facts[1].lower.valid)
        self.assertTrue(facts[2].upper.valid)
        self.assertTrue(facts[2].lower.valid)
        for item in (target, sibling):
            item._send_command.assert_awaited_once_with(
                {"RequestOverride": {"Type": "Manual", "SetPoint": 100}})

    async def test_away_invalid_target_is_never_replaced_by_another_room_or_upper(self):
        for invalid in (None, "bad", True, float("nan"), float("inf")):
            with self.subTest(invalid=invalid):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "Away"},
                              config_values={"passive_mode": True, "min": 13, "max": 22})
                target._schedule = None
                sibling = room(rest, data={"id": 2, "SetpointOrigin": "Away"},
                               config_values={"passive_mode": True, "min": 13, "max": 22})
                sibling._schedule = None
                target._extra_config = {"passive_mode": True, "min": 13, "max": 22}
                target._send_command = AsyncMock(return_value=True)
                sibling._send_command = AsyncMock(return_value=True)
                rest._api_parameters.away_mode_target_temperature = invalid
                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                policy = Policy(PassiveOutcome.NO_WRITE)
                rest._api_parameters.passive_mode_policy = policy
                with patch("aioWiserHeatAPI.helpers.automations._LOGGER.warning"):
                    await automation(rest, [target, sibling]).run_automations()
                facts = policy.snapshots[-1].rooms[1]
                self.assertIs(facts.lower.value, invalid)
                self.assertFalse(facts.lower.valid)
                self.assertFalse(facts.lower.confirmed)
                self.assertFalse(facts.upper.valid)
                target._send_command.assert_not_awaited()
                sibling._send_command.assert_not_awaited()

    async def test_invalid_labelled_upper_preserves_valid_lower_and_native_schedule_cap(self):
        for mode in ("base", "opentherm", "legacy", "limiter", "governed"):
            for source in ("static", "default"):
                for payload in (True, "bad", 12, 21):
                    for lower in (12, 17):
                        with self.subTest(mode=mode, source=source, payload=payload, lower=lower):
                            rest = _WiserRestController()
                            target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                          config_values={"passive_mode": True, "min": 13, "max": 22},
                                          schedule=real_schedule(rest, 150))
                            target.set_target_temperature = AsyncMock(return_value=True)
                            reads = []

                            def supplied(item):
                                reads.append("lower")
                                return lower if reads.count("lower") == 1 else 19

                            def invalid(item):
                                reads.append("upper")
                                return PassiveFact(payload, True, source, True, False)

                            rest._api_parameters.passive_mode_lower_temp_provider = supplied
                            rest._api_parameters.passive_mode_upper_temp_provider = invalid
                            if mode == "opentherm":
                                rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                            if mode == "limiter":
                                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                            if mode != "base":
                                policy = Policy(PassiveOutcome.MINIMUM_ONLY if mode == "governed" else
                                                PassiveOutcome.BASE)
                                if mode == "legacy":
                                    policy.opted_in_channels = (2,)
                                rest._api_parameters.passive_mode_policy = policy
                            with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                                await automation(rest, [target]).run_automations()
                            self.assertEqual(reads, ["upper", "lower"] if mode != "base" else
                                             ["lower", "upper"])
                            if mode == "governed":
                                self.assertFalse(policy.snapshots[-1].rooms[1].upper.valid)
                                target.set_target_temperature.assert_not_awaited()
                            elif mode == "limiter" and lower == 17:
                                target.set_target_temperature.assert_not_awaited()
                            else:
                                target.set_target_temperature.assert_awaited_once_with(
                                    12 if lower == 12 else 15)

    async def test_typed_away_lower_in_home_auto_cannot_bypass_native_cap_or_error(self):
        for mode in ("base", "opentherm", "legacy", "limiter", "governed"):
            for upper_kind in ("static", "default", "failed", "omitted", "valid"):
                for schedule in ("omitted", None, 2000, 150):
                    if upper_kind != "omitted" and schedule != 150:
                        continue
                    if upper_kind == "omitted" and schedule == 150:
                        continue
                    with self.subTest(mode=mode, upper=upper_kind, schedule=schedule):
                        rest = _WiserRestController()
                        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                      config_values={"passive_mode": True, "min": 13, "max": 22},
                                      schedule=real_schedule(rest))
                        if schedule != "omitted":
                            target.schedule._schedule_data["CurrentSetpoint"] = schedule
                        target._send_command = AsyncMock(return_value=True)
                        reads = []

                        def lower(_):
                            reads.append("lower")
                            return PassiveFact(17, True, "away", True)

                        def upper(_):
                            reads.append("upper")
                            if upper_kind == "failed":
                                raise RuntimeError("upper unavailable")
                            if upper_kind == "omitted":
                                return None
                            if upper_kind == "valid":
                                return PassiveFact(15, True, "schedule", True)
                            return PassiveFact(True, True, upper_kind, True, False)

                        rest._api_parameters.passive_mode_lower_temp_provider = lower
                        rest._api_parameters.passive_mode_upper_temp_provider = upper
                        if mode == "opentherm":
                            rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                        if mode == "limiter":
                            rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                        channels = [_WiserHeatingChannel({"id": 1, "RoomIds": [1]})]
                        if mode != "base":
                            policy = Policy(PassiveOutcome.MINIMUM_ONLY if mode == "governed" else
                                            PassiveOutcome.NO_WRITE if mode == "limiter" else
                                            PassiveOutcome.BASE)
                            if mode == "legacy":
                                policy.opted_in_channels = (2,)
                                channels.append(_WiserHeatingChannel({"id": 2}))
                            rest._api_parameters.passive_mode_policy = policy
                        with patch("aioWiserHeatAPI.room._LOGGER.warning"):
                            if schedule in (None, 2000) and mode in ("base", "opentherm", "legacy"):
                                with self.assertRaises(TypeError):
                                    await automation(rest, [target], channels).run_automations()
                            else:
                                await automation(rest, [target], channels).run_automations()
                        if mode != "base":
                            facts = policy.snapshots[-1].rooms[1]
                            self.assertFalse(facts.away.value)
                            self.assertTrue(facts.away.reported)
                            self.assertEqual(facts.lower.source, "schedule" if upper_kind == "valid"
                                             else "unknown")
                            self.assertFalse(facts.lower.confirmed)
                            if upper_kind in ("static", "default", "failed"):
                                self.assertFalse(facts.lower.valid)
                                self.assertFalse(facts.upper.valid)
                            if upper_kind == "omitted" and schedule != "omitted":
                                self.assertFalse(facts.lower.valid)
                            if upper_kind == "valid":
                                self.assertEqual((facts.lower.value, facts.lower.valid), (15, True))
                        self.assertEqual(reads, ["lower", "upper"] if mode == "base" else
                                         ["upper", "lower"])
                        if mode == "governed" and upper_kind != "valid":
                            target._send_command.assert_not_awaited()
                        elif mode == "limiter":
                            target._send_command.assert_not_awaited()
                        elif schedule in (None, 2000):
                            target._send_command.assert_not_awaited()
                        elif upper_kind == "omitted" and schedule == "omitted":
                            target._send_command.assert_awaited_once_with(
                                {"RequestOverride": {"Type": "Manual", "SetPoint": 50}})
                        else:
                            target._send_command.assert_awaited_once_with(
                                {"RequestOverride": {"Type": "Manual", "SetPoint": 150}})

    async def test_typed_away_lower_cannot_bypass_native_cap_during_active_heat(self):
        for mode in ("base", "opentherm", "legacy", "limiter", "governed"):
            for upper_kind in ("static", "failed"):
                with self.subTest(mode=mode, upper=upper_kind):
                    rest = _WiserRestController()
                    target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                  config_values={"passive_mode": True, "min": 13, "max": 22},
                                  schedule=real_schedule(rest, 150))
                    active = room(rest, data={"id": 2, "PercentageDemand": 50},
                                  config_values={"passive_mode": False})
                    target._extra_config = {"passive_mode": True, "min": 13, "max": 22}
                    target.set_target_temperature = AsyncMock(return_value=True)
                    reads = []

                    def lower(_):
                        reads.append("lower")
                        return PassiveFact(17, True, "away", True)

                    def upper(_):
                        reads.append("upper")
                        if upper_kind == "failed":
                            raise RuntimeError("upper unavailable")
                        return PassiveFact(True, True, "static", True, False)

                    rest._api_parameters.passive_mode_lower_temp_provider = lower
                    rest._api_parameters.passive_mode_upper_temp_provider = upper
                    channels = [_WiserHeatingChannel({"id": 1, "RoomIds": [1, 2]})]
                    if mode == "opentherm":
                        rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                    if mode == "limiter":
                        rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                    if mode != "base":
                        policy = Policy(PassiveOutcome.UPLIFT if mode == "governed" else
                                        PassiveOutcome.NO_WRITE if mode == "limiter" else
                                        PassiveOutcome.BASE)
                        if mode == "legacy":
                            policy.opted_in_channels = (2,)
                            channels.append(_WiserHeatingChannel({"id": 2}))
                        rest._api_parameters.passive_mode_policy = policy
                    with patch("aioWiserHeatAPI.room._LOGGER.warning"):
                        await automation(rest, [target, active], channels).run_automations()
                    self.assertEqual(reads, ["upper", "lower", "upper"] if mode == "base" else
                                     ["upper", "lower"])
                    if mode in ("base", "opentherm", "legacy"):
                        target.set_target_temperature.assert_awaited_once_with(15)
                    else:
                        target.set_target_temperature.assert_not_awaited()
                    if mode != "base":
                        facts = policy.snapshots[-1].rooms[1]
                        self.assertEqual((facts.lower.source, facts.lower.confirmed,
                                          facts.lower.valid), ("unknown", False, False))

    async def test_typed_away_bounds_in_home_auto_are_not_confirmed_but_numeric_still_works(self):
        for mode in ("base", "governed"):
            for lower_kind in ("typed", "numeric"):
                for upper_kind in ("typed", "numeric", "none"):
                    with self.subTest(mode=mode, lower=lower_kind, upper=upper_kind):
                        rest = _WiserRestController()
                        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                      config_values={"passive_mode": True, "min": 13, "max": 22},
                                      schedule=real_schedule(rest, 190))
                        target.set_target_temperature = AsyncMock(return_value=True)
                        reads = []

                        def lower(_):
                            reads.append("lower")
                            return (PassiveFact(17, True, "away", True) if lower_kind == "typed"
                                    else 17)

                        def upper(_):
                            reads.append("upper")
                            if upper_kind == "none":
                                return None
                            return (PassiveFact(15, True, "away", True) if upper_kind == "typed"
                                    else 15)

                        rest._api_parameters.passive_mode_lower_temp_provider = lower
                        rest._api_parameters.passive_mode_upper_temp_provider = upper
                        if mode == "governed":
                            policy = Policy(PassiveOutcome.MINIMUM_ONLY)
                            rest._api_parameters.passive_mode_policy = policy
                        await automation(rest, [target]).run_automations()
                        expected = 17 if upper_kind == "none" else 15
                        target.set_target_temperature.assert_awaited_once_with(expected)
                        self.assertEqual(reads, ["upper", "lower"] if mode == "governed" else
                                         ["lower", "upper"] if upper_kind == "none" else
                                         ["lower", "upper"])
                        if mode == "governed":
                            facts = policy.snapshots[-1].rooms[1]
                            self.assertFalse(facts.away.value)
                            self.assertEqual(facts.lower.source, "unknown")
                            self.assertFalse(facts.lower.confirmed)
                            self.assertTrue(facts.lower.valid)
                            if upper_kind == "typed":
                                self.assertEqual((facts.upper.source, facts.upper.confirmed),
                                                 ("unknown", False))
                            if upper_kind == "none":
                                self.assertEqual(facts.upper.source, "schedule")

    async def test_typed_away_cap_provenance_distinguishes_home_from_actual_away(self):
        for origin in ("FromSchedule", "Away"):
            with self.subTest(origin=origin):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": origin},
                              config_values={"passive_mode": True, "min": 17, "max": 22},
                              schedule=real_schedule(rest, 190))
                target.set_target_temperature = AsyncMock(return_value=True)
                rest._api_parameters.away_mode_target_temperature = 10
                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                reads = []

                def upper(_):
                    reads.append("upper")
                    return PassiveFact(15, True, "away", True)

                rest._api_parameters.passive_mode_upper_temp_provider = upper
                snapshot = await self.snapshot(rest, target)
                facts = snapshot.rooms[1]
                self.assertEqual(reads, ["upper"])
                self.assertEqual((facts.upper.value, facts.upper.valid), (15, True))
                if origin == "FromSchedule":
                    self.assertEqual((facts.lower.value, facts.lower.source, facts.lower.confirmed),
                                     (15, "unknown", False))
                    self.assertEqual((facts.upper.source, facts.upper.confirmed), ("unknown", False))
                else:
                    self.assertEqual((facts.lower.value, facts.lower.source, facts.lower.confirmed),
                                     (10, "away", True))
                    self.assertEqual((facts.upper.source, facts.upper.confirmed), ("away", True))

    async def test_away_limiter_refresh_survives_explicit_missing_or_lost_home_schedule(self):
        for value in ("omitted", None, 2000):
            for mode in ("base", "opentherm", "legacy", "limiter"):
                with self.subTest(value=value, mode=mode):
                    rest = _WiserRestController()
                    target = room(rest, data={"SetpointOrigin": "Away"},
                                  config_values={"passive_mode": True, "min": 13, "max": 22},
                                  schedule=real_schedule(rest))
                    if value != "omitted":
                        target.schedule._schedule_data["CurrentSetpoint"] = value
                    target.set_target_temperature = AsyncMock(return_value=True)
                    rest._api_parameters.away_mode_target_temperature = 10
                    calls = []

                    def limiter(item):
                        calls.append("limiter")
                        return True

                    rest._api_parameters.passive_mode_temperature_limiter_provider = limiter
                    if mode == "opentherm":
                        rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                    if mode != "base":
                        policy = Policy(PassiveOutcome.NO_WRITE if mode == "limiter" else
                                        PassiveOutcome.BASE)
                        if mode == "legacy":
                            policy.opted_in_channels = (2,)
                        rest._api_parameters.passive_mode_policy = policy
                    await automation(rest, [target]).run_automations()
                    self.assertEqual(calls, ["limiter"])
                    target.set_target_temperature.assert_awaited_once_with(10)
                    if mode != "base":
                        facts = policy.snapshots[-1].rooms[1]
                        self.assertEqual(facts.lower.value, 10)
                        self.assertFalse(facts.upper.valid)
                        self.assertFalse(facts.upper.confirmed)

    async def test_invalid_upper_evidence_is_room_local_and_not_adaptive(self):
        rest = _WiserRestController()
        first = room(rest, data={"SetpointOrigin": "FromSchedule"},
                     config_values={"passive_mode": True, "min": 13, "max": 22},
                     schedule=real_schedule(rest, 150))
        second = room(rest, data={"id": 2, "SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True, "min": 16, "max": 22},
                      schedule=real_schedule(rest, 190))
        first._extra_config = {"passive_mode": True, "min": 13, "max": 22}
        rest._api_parameters.passive_mode_lower_temp_provider = lambda item: 17
        rest._api_parameters.passive_mode_upper_temp_provider = (
            lambda item: PassiveFact(True, True, "default", True, False) if item.id == 1 else 21)
        first.set_target_temperature = AsyncMock(return_value=True)
        second.set_target_temperature = AsyncMock(return_value=True)
        policy = Policy(PassiveOutcome.UPLIFT)
        rest._api_parameters.passive_mode_policy = policy
        with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
            await automation(rest, [first, second]).run_automations()
        facts = policy.snapshots[-1].rooms
        self.assertFalse(facts[1].upper.valid)
        self.assertFalse(facts[1].lower.valid)
        self.assertTrue(facts[2].upper.valid)
        self.assertTrue(facts[2].lower.valid)
        first.set_target_temperature.assert_not_awaited()
        second.set_target_temperature.assert_awaited_once_with(17.5)

    async def test_native_upper_caps_supplied_lower_below_equal_and_above(self):
        for mode in ("base", "opentherm", "legacy", "limiter", "governed"):
            for lower, expected in ((12, 12), (15, 15), (17, 15)):
                with self.subTest(mode=mode, lower=lower):
                    rest = _WiserRestController()
                    target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                  config_values={"passive_mode": True, "min": 13, "max": 22},
                                  schedule=real_schedule(rest, 150))
                    target.set_target_temperature = AsyncMock(return_value=True)
                    calls = []

                    def supplied(item):
                        calls.append("lower")
                        return lower if len(calls) == 1 else 19

                    rest._api_parameters.passive_mode_lower_temp_provider = supplied
                    if mode == "opentherm":
                        rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                    if mode == "limiter":
                        rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                    if mode != "base":
                        policy = Policy(PassiveOutcome.MINIMUM_ONLY if mode == "governed" else
                                        PassiveOutcome.BASE)
                        if mode == "legacy":
                            policy.opted_in_channels = (2,)
                        rest._api_parameters.passive_mode_policy = policy
                    await automation(rest, [target]).run_automations()
                    if mode == "base":
                        self.assertTrue(calls)
                    else:
                        self.assertEqual(calls, ["lower"])
                        self.assertEqual(policy.snapshots[-1].rooms[1].lower.value, expected)
                    if mode == "limiter" and lower >= 15:
                        target.set_target_temperature.assert_not_awaited()
                    else:
                        target.set_target_temperature.assert_awaited_once_with(expected)

    async def test_invalid_typed_numeric_lower_uses_native_fallback_and_cap(self):
        for mode in ("base", "opentherm", "legacy", "limiter", "governed"):
            for schedule, expected in ((15, 13), (19, 13)):
                with self.subTest(mode=mode, schedule=schedule):
                    rest = _WiserRestController()
                    target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                  config_values={"passive_mode": True, "min": 13, "max": 22},
                                  schedule=real_schedule(rest, schedule * 10))
                    target.set_target_temperature = AsyncMock(return_value=True)
                    calls = []

                    def invalid(_):
                        calls.append("lower")
                        return PassiveFact(17, True, "schedule", True, False)

                    rest._api_parameters.passive_mode_lower_temp_provider = invalid
                    if mode == "opentherm":
                        rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                    if mode == "limiter":
                        rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                    if mode != "base":
                        policy = Policy(PassiveOutcome.MINIMUM_ONLY if mode == "governed" else
                                        PassiveOutcome.BASE)
                        if mode == "legacy":
                            policy.opted_in_channels = (2,)
                        rest._api_parameters.passive_mode_policy = policy
                    with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                        await automation(rest, [target]).run_automations()
                    self.assertEqual(calls, ["lower"])
                    if mode != "base":
                        self.assertFalse(policy.snapshots[-1].rooms[1].lower.valid)
                        self.assertEqual(policy.snapshots[-1].rooms[1].lower.value, 17)
                    if mode == "governed":
                        target.set_target_temperature.assert_not_awaited()
                    else:
                        target.set_target_temperature.assert_awaited_once_with(expected)

    async def test_limiter_follows_schedule_does_not_write_an_override_when_lower_is_above_it(self):
        for schedule, expected in ((15, 15), (17, 17), (19, 17)):
            with self.subTest(schedule=schedule):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule",
                                          "DisplayedSetPoint": schedule * 10},
                              config_values={"passive_mode": True, "min": 13, "max": 22},
                              schedule=real_schedule(rest, schedule * 10))
                target.set_target_temperature = AsyncMock(return_value=True)
                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                rest._api_parameters.passive_mode_lower_temp_provider = lambda _: 17
                policy = Policy(PassiveOutcome.NO_WRITE)
                rest._api_parameters.passive_mode_policy = policy
                await automation(rest, [target]).run_automations()
                self.assertEqual(policy.snapshots[-1].rooms[1].lower.value, expected)
                if schedule == 19:
                    target.set_target_temperature.assert_awaited_once_with(17)
                else:
                    target.set_target_temperature.assert_not_awaited()

    async def test_missing_schedule_keeps_away_limiter_native_behavior(self):
        for mode in ("base", "opentherm", "legacy", "limiter"):
            with self.subTest(mode=mode):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "Away"},
                              config_values={"passive_mode": True, "min": 13, "max": 22},
                              schedule=real_schedule(rest))
                target.set_target_temperature = AsyncMock(return_value=True)
                rest._api_parameters.away_mode_target_temperature = 10
                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                if mode == "opentherm":
                    rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                if mode != "base":
                    policy = Policy(PassiveOutcome.NO_WRITE if mode == "limiter" else
                                    PassiveOutcome.BASE)
                    if mode == "legacy":
                        policy.opted_in_channels = (2,)
                    rest._api_parameters.passive_mode_policy = policy
                await automation(rest, [target]).run_automations()
                target.set_target_temperature.assert_awaited_once_with(10)
                if mode != "base":
                    self.assertEqual(policy.snapshots[-1].rooms[1].lower.value, 10)

    async def test_static_null_max_is_invalid_unreported_and_cannot_create_writes(self):
        for mode in ("base", "governed"):
            with self.subTest(mode=mode):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": 13, "max": None})
                target._schedule = None
                target.set_target_temperature = AsyncMock(return_value=True)
                if mode == "governed":
                    policy = Policy(PassiveOutcome.UPLIFT)
                    rest._api_parameters.passive_mode_policy = policy
                if mode == "base":
                    self.assertIsNone(target.passive_mode_upper_temp)
                    with self.assertRaises(TypeError):
                        await automation(rest, [target]).run_automations()
                else:
                    await automation(rest, [target]).run_automations()
                    upper = policy.snapshots[-1].rooms[1].upper
                    self.assertEqual((upper.value, upper.reported, upper.valid),
                                     (None, False, False))
                target.set_target_temperature.assert_not_awaited()

    async def test_unlisted_passive_limiter_is_evidenced_when_every_channel_omits_it(self):
        for legacy, expected in ((None, True), ([], True), ([1], False), ([2], True),
                                 (["bad"], True)):
            with self.subTest(legacy=legacy):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "Away"},
                              config_values={"passive_mode": True, "min": 13, "max": 22})
                target._schedule = None
                target.set_target_temperature = AsyncMock(return_value=True)
                calls = []

                def limiter(_):
                    calls.append("limiter")
                    return True

                rest._api_parameters.passive_mode_temperature_limiter_provider = limiter
                rest._api_parameters.away_mode_target_temperature = 10
                policy = Policy(PassiveOutcome.NO_WRITE)
                rest._api_parameters.passive_mode_policy = policy
                channels = [_WiserHeatingChannel({"id": 1, "RoomIds": []})]
                if legacy is not None:
                    channels.append(_WiserHeatingChannel({"id": 2, "RoomIds": legacy}))
                else:
                    channels.append(_WiserHeatingChannel({"id": 2}))
                if legacy == ["bad"]:
                    with self.assertLogs("aioWiserHeatAPI.passive_contract", level="WARNING"):
                        await automation(rest, [target], channels).run_automations()
                else:
                    await automation(rest, [target], channels).run_automations()
                if expected:
                    self.assertEqual(calls, ["limiter"])
                    self.assertTrue(policy.snapshots[-1].rooms[1].limiter.value)
                else:
                    self.assertEqual(calls, ["limiter"])
                    self.assertIsNone(policy.snapshots[-1].rooms[1].limiter.value)
                target.set_target_temperature.assert_awaited_once_with(10) if legacy == [1] else (
                    target.set_target_temperature.assert_not_awaited())

    async def test_real_ha_limiter_lower_provider_never_adopts_invalid_upper(self):
        if not os.environ.get("WISER_HA_TEST_ROOT"):
            self.skipTest("set WISER_HA_TEST_ROOT to run unchanged HA provider integration")
        import sys
        sys.path.insert(0, os.environ["WISER_HA_TEST_ROOT"])
        try:
            module = importlib.import_module("custom_components.wiser.external_room_control")
        finally:
            sys.path.pop(0)
        for supplied in (None, True, "bad", PassiveFact(True, True),
                        PassiveFact(17, True, valid=False)):
            for scheduled in (15, 19):
              with self.subTest(supplied=supplied, scheduled=scheduled):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule",
                                          "OverrideType": "Manual", "DisplayedSetPoint": 210},
                              config_values={"passive_mode": True, "min": 13, "max": 22},
                              schedule=real_schedule(rest, scheduled * 10))
                target.set_target_temperature = AsyncMock(return_value=True)
                provider = object.__new__(module.ExternalRoomControlController)
                provider.coordinator = SimpleNamespace(passive_mode_enabled=True,
                                                       wiserhub=SimpleNamespace(rooms=SimpleNamespace(all=[target])))
                provider._rooms = {"1": {"passive_lower_override": 18,
                                         "passive_lower_override_target": 18}}
                provider._pending_passive_lower_rooms = {}
                provider._passive_lower_changed = False
                provider._passive_control_schedules = {}
                provider.uses_temperature_limiter = lambda _: True
                rest._api_parameters.passive_mode_lower_temp_provider = provider.passive_lower_temperature
                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                if supplied is not None:
                    rest._api_parameters.passive_mode_upper_temp_provider = lambda _: supplied
                policy = Policy(PassiveOutcome.BASE)
                rest._api_parameters.passive_mode_policy = policy
                with self.assertLogs("aioWiserHeatAPI", level="WARNING") if supplied is not None else (
                        self.subTest(no_warning=True)):
                    await automation(rest, [target]).run_automations()
                self.assertEqual(provider._rooms["1"]["passive_lower_override"], scheduled)
                self.assertEqual(provider._rooms["1"]["passive_lower_override_target"], 21)
                target.set_target_temperature.assert_awaited_once_with(scheduled)

    async def test_real_api_snapshot_distinguishes_missing_raw_fields_and_explicit_values(self):
        policy = Policy()
        api = WiserAPI("offline", "secret")
        api.api_parameters.passive_mode_policy = policy
        api._wiser_rest_controller._extra_config = config(
            {"passive_mode": True, "min": 15, "max": 22}
        )
        api._wiser_rest_controller.get_extra_config_data = AsyncMock()
        domain = {
            "System": {"UnixTime": 1, "BoilerSettings": {
                "ControlType": "HeatSourceType_RelayControlled"}},
            "Tariffs": {"present": True}, "Device": [],
            "HeatingChannel": [{"id": 1}],
            "Room": [{"id": 1, "Name": "Synthetic", "Mode": "Auto"}],
        }

        async def transport(action, url, data=None, *args, **kwargs):
            if url == WISERHUBDOMAIN:
                return copy.deepcopy(domain)
            return {"Station": {"NetworkInterface": {"HostName": "offline"}}}

        api._wiser_rest_controller._execute_request = AsyncMock(side_effect=transport)
        await api.read_hub_data()
        snapshot = policy.snapshots[-1]
        self.assertEqual((snapshot.hub_type.value, snapshot.hub_type.reported),
                         ("HeatSourceType_RelayControlled", True))
        self.assertEqual((snapshot.hub_passive_mode.value, snapshot.hub_passive_mode.reported),
                         (True, True))
        self.assertEqual(snapshot.passive_configuration_loaded, PassiveFact(True, True))
        self.assertIsNone(snapshot.channels[1].room_ids.value)
        self.assertFalse(snapshot.channels[1].room_ids.reported)
        for fact in (snapshot.channels[1].percentage_demand, snapshot.channels[1].relay_feedback,
                     snapshot.channels[1].demand_inhibited, snapshot.rooms[1].percentage_demand,
                     snapshot.rooms[1].output, snapshot.rooms[1].current_temperature):
            self.assertIsNone(fact.value)
            self.assertFalse(fact.reported)
        self.assertIsNone(snapshot.rooms[1].current_target_temperature.value)
        self.assertFalse(snapshot.rooms[1].current_target_temperature.reported)
        self.assertEqual(api.rooms.get_by_id(1).current_temperature, 0.5)

        domain["HeatingChannel"][0].update(
            RoomIds=[], PercentageDemand=0, HeatingRelayState="Off",
            IsSmartValvePreventingDemand=False,
        )
        domain["Room"][0].update(PercentageDemand=0, ControlOutputState="Off",
                                 CalculatedTemperature=0, DisplayedSetPoint=0)
        await api.read_hub_data()
        snapshot = policy.snapshots[-1]
        self.assertEqual(snapshot.channels[1].room_ids, PassiveFact((), True))
        for fact, value in ((snapshot.channels[1].percentage_demand, 0),
                            (snapshot.channels[1].relay_feedback, "Off"),
                            (snapshot.channels[1].demand_inhibited, False),
                            (snapshot.rooms[1].percentage_demand, 0),
                            (snapshot.rooms[1].output, "Off"),
                            (snapshot.rooms[1].current_temperature, 0),
                            (snapshot.rooms[1].current_target_temperature, 5)):
            self.assertEqual((fact.value, fact.reported), (value, True))

    async def test_sparse_success_unconfigured_and_unreadable_config_are_distinct(self):
        with TemporaryDirectory() as directory:
            base = str(Path(directory) / "extra")
            for name, text, expected in (("sparse", "{}", True),
                                         ("absent", None, True),
                                         ("broken", "{invalid", False),
                                         ("empty", "", False)):
                with self.subTest(name=name):
                    if text is not None:
                        Path(base + "_" + name).write_text(text, encoding="utf-8")
                    rest = _WiserRestController()
                    rest._hub_name = name
                    rest._extra_config_file = base
                    if expected:
                        await rest.get_extra_config_data()
                    else:
                        with self.assertLogs("aioWiserHeatAPI", level="ERROR"):
                            await rest.get_extra_config_data()
                    target = room(rest, data={"SetpointOrigin": "FromSchedule"})
                    snapshot = await self.snapshot(rest, target)
                    self.assertEqual(snapshot.passive_configuration_loaded.value, expected)
                    self.assertTrue(snapshot.passive_configuration_loaded.reported)
                    self.assertFalse(snapshot.rooms[1].configured_passive.reported)
                    self.assertFalse(snapshot.rooms[1].configured_passive.value)
                    self.assertEqual(snapshot.rooms[1].lower.source, "default")
                    self.assertEqual(snapshot.rooms[1].lower.confirmed, expected)
            rest = _WiserRestController()
            rest._hub_name = "sparse"
            rest._extra_config_file = base
            with patch("aioWiserHeatAPI.helpers.extra_config.aiofiles.open",
                       side_effect=PermissionError("offline")):
                with self.assertLogs("aioWiserHeatAPI", level="ERROR"):
                    await rest.get_extra_config_data()
            self.assertEqual(rest._passive_configuration_loaded, PassiveFact(False, True))
            rest = _WiserRestController()
            target = room(rest)
            snapshot = await self.snapshot(rest, target)
            self.assertEqual(snapshot.passive_configuration_loaded.value, False)
            self.assertFalse(snapshot.rooms[1].lower.confirmed)

    async def test_static_default_schedule_user_range_and_away_provenance(self):
        rest = _WiserRestController()
        static = room(rest, data={"SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True, "min": 16, "max": 22})
        snapshot = await self.snapshot(rest, static)
        lower = snapshot.rooms[1].lower
        self.assertEqual((lower.value, lower.source, lower.confirmed, lower.reported),
                         (16, "static", True, True))
        self.assertEqual(snapshot.rooms[1].minimum_source.value, "static")
        self.assertTrue(snapshot.rooms[1].minimum_source_confirmed)

        static._extra_config = {"passive_mode": True, "max": 22}
        snapshot = await self.snapshot(rest, static)
        self.assertEqual((snapshot.rooms[1].lower.value, snapshot.rooms[1].lower.source),
                         (14, "default"))

        for source in ("schedule", "ha_user_range"):
            for confirmed in (False, True):
                with self.subTest(source=source, confirmed=confirmed):
                    rest._api_parameters.passive_mode_lower_temp_provider = (
                        lambda _: PassiveFact(17, True, source, confirmed)
                    )
                    snapshot = await self.snapshot(rest, static)
                    lower = snapshot.rooms[1].lower
                    self.assertEqual((lower.value, lower.source, lower.confirmed),
                                     (17, source, confirmed))
                    self.assertEqual(static.passive_mode_lower_temp, 17)
        rest._api_parameters.passive_mode_lower_temp_provider = lambda _: 17
        snapshot = await self.snapshot(rest, static)
        self.assertEqual((snapshot.rooms[1].lower.value, snapshot.rooms[1].lower.source,
                          snapshot.rooms[1].lower.confirmed), (17, "unknown", False))

        rest._api_parameters.passive_mode_lower_temp_provider = None
        static._data["SetpointOrigin"] = "Away"
        snapshot = await self.snapshot(rest, static)
        self.assertEqual((snapshot.rooms[1].lower.value, snapshot.rooms[1].lower.source,
                          snapshot.rooms[1].lower.confirmed), (5, "away", True))

    async def test_explicit_passive_switch_and_unrecognized_hub_are_not_defaults(self):
        policy = Policy()
        rest = _WiserRestController()
        rest._wiser_connection_info = SimpleNamespace(host="offline", port=80,
                                                       enable_automations=False)
        rest._api_parameters.passive_mode_policy = policy
        rest._do_hub_action = AsyncMock(return_value={
            "System": {"BoilerSettings": {"ControlType": "NewControlType"}}
        })
        await rest.get_hub_data(WISERHUBDOMAIN)
        target = room(rest, config_values={"passive_mode": "Disabled"})
        target._enable_automations = False
        await automation(rest, [target]).run_automations()
        snapshot = policy.snapshots[-1]
        self.assertEqual(snapshot.hub_type, PassiveFact("NewControlType", True))
        self.assertEqual(snapshot.hub_passive_mode, PassiveFact(False, True))
        self.assertEqual(snapshot.rooms[1].configured_passive, PassiveFact(False, True))
        rest._do_hub_action = AsyncMock(return_value={
            "System": {"BoilerSettings": {"ControlType": None}}
        })
        await rest.get_hub_data(WISERHUBDOMAIN)
        await automation(rest, [target]).run_automations()
        self.assertEqual(policy.snapshots[-1].hub_type, PassiveFact())

    async def test_limiter_reuses_evidence_and_bounds_are_marked_per_room(self):
        rest = _WiserRestController()
        first = room(rest, config_values={"passive_mode": True, "min": 16, "max": 22})
        second = room(rest)
        second._data["id"] = 2
        second._extra_config = {"passive_mode": True, "min": 16, "max": 22}
        first.set_target_temperature = AsyncMock(return_value=True)
        second.set_target_temperature = AsyncMock(return_value=True)
        readings = []

        def limiter(item):
            readings.append(item.id)
            return len(readings) == 1

        rest._api_parameters.passive_mode_temperature_limiter_provider = limiter
        rest._api_parameters.passive_mode_lower_temp_provider = lambda _: 17
        first._data["SetpointOrigin"] = "Away"
        second._data["SetpointOrigin"] = "Away"
        snapshot = await self.snapshot(rest, first, second)
        self.assertEqual(readings, [1, 2])
        self.assertTrue(snapshot.rooms[1].limiter.value)
        self.assertFalse(snapshot.rooms[2].limiter.value)
        self.assertEqual(snapshot.rooms[1].lower.value, 5)
        self.assertEqual(snapshot.rooms[2].lower.value, 5)
        self.assertEqual(snapshot.rooms[1].lower.source, "away")
        self.assertEqual(snapshot.rooms[2].lower.source, "away")

        rest._api_parameters.passive_mode_temperature_limiter_provider = None
        rest._api_parameters.passive_mode_lower_temp_provider = None
        first._data["SetpointOrigin"] = "FromSchedule"
        first._extra_config = {"passive_mode": True, "min": float("nan"), "max": 22}
        snapshot = await self.snapshot(rest, first, second)
        self.assertFalse(snapshot.rooms[1].lower.valid)
        self.assertTrue(snapshot.rooms[2].lower.valid)

        def unavailable(_):
            raise RuntimeError("limiter unavailable")

        rest._api_parameters.passive_mode_temperature_limiter_provider = unavailable
        first._data["SetpointOrigin"] = "Away"
        with self.assertLogs("aioWiserHeatAPI.passive_contract", level="WARNING"):
            snapshot = await self.snapshot(rest, first)
        self.assertFalse(snapshot.rooms[1].limiter.reported)
        self.assertFalse(snapshot.rooms[1].lower.confirmed)

    async def test_missing_schedule_bound_is_invalid_without_changing_base(self):
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True, "min": 16})
        target._schedule = SimpleNamespace(current_setting=0.5, _assignments=[],
                                           _schedule_data={})
        snapshot = await self.snapshot(rest, target)
        self.assertEqual(target.passive_mode_upper_temp, 0.5)
        self.assertFalse(snapshot.rooms[1].upper.valid)
        self.assertFalse(snapshot.rooms[1].upper.reported)

    async def test_minimum_above_upper_is_still_valid(self):
        rest = _WiserRestController()
        target = SimpleNamespace(id=1, is_passive_mode=True, passive_mode_lower_temp=20,
                                 passive_mode_upper_temp=15)
        snapshot = await self.snapshot(rest, target)
        self.assertEqual(snapshot.rooms[1].lower.value, 20)
        self.assertEqual(snapshot.rooms[1].upper.value, 15)
        self.assertTrue(snapshot.rooms[1].lower.valid)
        self.assertTrue(snapshot.rooms[1].upper.valid)

    def test_direct_snapshot_infers_controller_evidence_from_real_rooms(self):
        rest = _WiserRestController()
        rest._passive_hub_type = PassiveFact("HeatSourceType_RelayControlled", True)
        target = room(rest, config_values={"passive_mode": True, "min": 16})
        snapshot = build_passive_snapshot([_WiserHeatingChannel({"id": 1, "RoomIds": [1]})],
                                          iter([target]))
        self.assertEqual(snapshot.hub_type, rest._passive_hub_type)
        self.assertEqual(snapshot.hub_passive_mode, PassiveFact(True, True))
        self.assertEqual(snapshot.passive_configuration_loaded, PassiveFact(True, True))
        self.assertEqual(snapshot.rooms[1].minimum_source.value, "static")

    async def test_effective_minimum_uses_the_actual_cap_and_not_an_unlabelled_upper(self):
        for upper, expected in (
            (PassiveFact(12, True, "schedule", True), ("schedule", True, True)),
            (PassiveFact(12, True, "ha_user_range", False), ("ha_user_range", False, True)),
            (12, ("unknown", False, True)),
        ):
            with self.subTest(upper=upper):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": 16})
                rest._api_parameters.passive_mode_upper_temp_provider = lambda _: upper
                snapshot = await self.snapshot(rest, target)
                lower = snapshot.rooms[1].lower
                self.assertEqual((lower.value, lower.source, lower.confirmed, lower.reported),
                                 (12, *expected))
                self.assertEqual(snapshot.rooms[1].minimum_source.value, expected[0])
                self.assertEqual(snapshot.rooms[1].minimum_source_confirmed, expected[1])
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True, "min": 16},
                      schedule=real_schedule(rest, 120))
        snapshot = await self.snapshot(rest, target)
        self.assertEqual((snapshot.rooms[1].lower.value, snapshot.rooms[1].lower.source,
                          snapshot.rooms[1].lower.confirmed), (12, "schedule", True))
        target._extra_config = {"passive_mode": True}
        rest._extra_config = config({"passive_mode": True})
        target._schedule = None
        snapshot = await self.snapshot(rest, target)
        self.assertEqual(snapshot.rooms[1].lower.source, "default")

    async def test_policy_writes_reuse_snapshot_bounds_for_real_rooms(self):
        for outcome in (PassiveOutcome.MINIMUM_ONLY, PassiveOutcome.UPLIFT,
                        PassiveOutcome.BASE):
            with self.subTest(outcome=outcome):
                rest = _WiserRestController()
                target = room(rest, data={"PercentageDemand": 0, "ControlOutputState": "Off",
                                          "SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": 15, "max": 22})
                active = room(rest, data={"id": 2, "PercentageDemand": 50},
                              config_values={"passive_mode": False})
                target.set_target_temperature = AsyncMock(return_value=True)
                reads = []

                def lower(item):
                    reads.append("lower")
                    return 17 if reads.count("lower") == 1 else 19

                def upper(item):
                    reads.append("upper")
                    return 21 if len(reads) == 2 else 25

                rest._api_parameters.passive_mode_lower_temp_provider = lower
                rest._api_parameters.passive_mode_upper_temp_provider = upper
                policy = Policy(outcome)
                rest._api_parameters.passive_mode_policy = policy
                await automation(rest, [target, active]).run_automations()
                self.assertEqual(reads, ["upper", "lower"])
                self.assertEqual(policy.snapshots[-1].rooms[1].lower.value, 17)
                target.set_target_temperature.assert_awaited_once_with(
                    17 if outcome == PassiveOutcome.MINIMUM_ONLY else 17.5
                )

    async def test_stateful_limiter_reused_for_away_and_follows_schedule_writes(self):
        for mode in ("away", "schedule", "shared"):
            with self.subTest(mode=mode):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "Away" if mode == "away" else
                                          "FromSchedule"},
                              config_values={"passive_mode": True, "min": 15, "max": 22},
                              schedule=real_schedule(rest, 180 if mode == "shared" else 170))
                async def write(value):
                    target._data["DisplayedSetPoint"] = int(value * 10)
                    return True

                target.set_target_temperature = AsyncMock(side_effect=write)
                reads = []

                def limiter(item):
                    reads.append(item.id)
                    return len(reads) == 1

                def lower(item):
                    reads.append("lower")
                    return 17 if reads.count("lower") == 1 else 19

                rest._api_parameters.passive_mode_temperature_limiter_provider = limiter
                rest._api_parameters.passive_mode_lower_temp_provider = lower
                rest._api_parameters.away_mode_target_temperature = 10
                policy = Policy(PassiveOutcome.NO_WRITE)
                rest._api_parameters.passive_mode_policy = policy
                channels = [_WiserHeatingChannel({"id": 1, "RoomIds": [1]})]
                if mode == "shared":
                    channels.append(_WiserHeatingChannel({"id": 2, "RoomIds": [1]}))
                await automation(rest, [target], channels).run_automations()
                self.assertEqual(reads, [1] if mode == "away" else [1, "lower"])
                if mode == "schedule":
                    target.set_target_temperature.assert_not_awaited()
                else:
                    target.set_target_temperature.assert_awaited_once_with(
                        10 if mode == "away" else 17
                    )

    async def test_home_auto_follows_schedule_uses_snapshot_lower_not_later_provider(self):
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True, "min": 15, "max": 22},
                      schedule=real_schedule(rest, 170))
        target.set_target_temperature = AsyncMock(return_value=True)
        calls = []

        def limiter(item):
            calls.append("limiter")
            return len(calls) == 1

        def lower(item):
            calls.append("lower")
            return 17 if calls.count("lower") == 1 else 19

        rest._api_parameters.passive_mode_temperature_limiter_provider = limiter
        rest._api_parameters.passive_mode_lower_temp_provider = lower
        policy = Policy(PassiveOutcome.NO_WRITE)
        rest._api_parameters.passive_mode_policy = policy
        await automation(rest, [target]).run_automations()
        self.assertEqual(calls, ["limiter", "lower"])
        target.set_target_temperature.assert_not_awaited()

    async def test_invalid_bounds_never_create_governed_or_limiter_writes(self):
        for outcome in (PassiveOutcome.MINIMUM_ONLY, PassiveOutcome.UPLIFT,
                        PassiveOutcome.BASE):
            for limiter in (False, True):
                for invalid in (None, True, "bad", float("nan"), float("inf")):
                    with self.subTest(outcome=outcome, limiter=limiter, invalid=invalid):
                        rest = _WiserRestController()
                        target = room(rest, data={"SetpointOrigin": "FromSchedule",
                                                  "CalculatedTemperature": 171},
                                      config_values={"passive_mode": True, "min": 16})
                        target._extra_config["max"] = invalid
                        target._schedule = None
                        target.set_target_temperature = AsyncMock(return_value=True)
                        rest._api_parameters.passive_mode_temperature_limiter_provider = (
                            lambda _: limiter
                        )
                        policy = Policy(outcome)
                        rest._api_parameters.passive_mode_policy = policy
                        if outcome == PassiveOutcome.BASE and not limiter and invalid in (None, "bad"):
                            with self.assertRaises(TypeError):
                                await automation(rest, [target]).run_automations()
                            continue
                        if outcome == PassiveOutcome.BASE and not limiter:
                            await automation(rest, [target]).run_automations()
                            target.set_target_temperature.assert_awaited_once_with(
                                16
                            )
                            continue
                        await automation(rest, [target]).run_automations()
                        snapshot = policy.snapshots[-1]
                        self.assertFalse(snapshot.rooms[1].upper.valid)
                        self.assertFalse(snapshot.rooms[1].lower.valid)
                        target.set_target_temperature.assert_not_awaited()

    async def test_missing_real_schedule_and_temperature_do_not_create_numeric_writes(self):
        rest = _WiserRestController()
        target = room(rest, config_values={"passive_mode": True, "min": 16},
                      schedule=real_schedule(rest))
        target.set_target_temperature = AsyncMock(return_value=True)
        policy = Policy(PassiveOutcome.UPLIFT)
        rest._api_parameters.passive_mode_policy = policy
        await automation(rest, [target]).run_automations()
        snapshot = policy.snapshots[-1]
        self.assertFalse(snapshot.rooms[1].upper.valid)
        self.assertFalse(snapshot.rooms[1].lower.valid)
        target.set_target_temperature.assert_not_awaited()

        target = room(rest, data={"CalculatedTemperature": 2000, "DisplayedSetPoint": 2000},
                      config_values={"passive_mode": True, "min": 16, "max": 22})
        target._schedule = None
        target.set_target_temperature = AsyncMock(return_value=True)
        policy = Policy(PassiveOutcome.UPLIFT)
        rest._api_parameters.passive_mode_policy = policy
        await automation(rest, [target]).run_automations()
        snapshot = policy.snapshots[-1]
        self.assertEqual(snapshot.rooms[1].current_temperature, PassiveFact())
        self.assertEqual(snapshot.rooms[1].current_target_temperature, PassiveFact())
        target.set_target_temperature.assert_awaited_once_with(16)

        target = room(rest, config_values={"passive_mode": True, "min": 16, "max": 22})
        target._schedule = None
        del target._data["CalculatedTemperature"]
        target.set_target_temperature = AsyncMock(return_value=True)
        policy = Policy(PassiveOutcome.UPLIFT)
        rest._api_parameters.passive_mode_policy = policy
        await automation(rest, [target]).run_automations()
        self.assertEqual(policy.snapshots[-1].rooms[1].current_temperature, PassiveFact())
        target.set_target_temperature.assert_awaited_once_with(16)

    async def test_missing_current_temperature_gives_minimum_not_synthetic_uplift(self):
        for limiter in (False, True):
            with self.subTest(limiter=limiter):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": 5, "max": 22})
                target._schedule = None
                del target._data["CalculatedTemperature"]
                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: limiter
                rest._api_parameters.passive_mode_increment = 5
                target._send_command = AsyncMock(return_value=True)
                policy = Policy(PassiveOutcome.UPLIFT)
                rest._api_parameters.passive_mode_policy = policy
                await automation(rest, [target]).run_automations()
                self.assertEqual(policy.snapshots[-1].rooms[1].current_temperature, PassiveFact())
                target._send_command.assert_awaited_once_with(
                    {"RequestOverride": {"Type": "Manual", "SetPoint": 50}}
                )

    async def test_explicit_invalid_provider_facts_do_not_become_valid_defaults(self):
        for field in ("lower", "upper"):
            for invalid in (None, True, "bad", float("nan"), float("inf")):
                with self.subTest(field=field, invalid=invalid):
                    rest = _WiserRestController()
                    target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                  config_values={"passive_mode": True, "min": 16, "max": 22})
                    target.set_target_temperature = AsyncMock(return_value=True)
                    supplied = PassiveFact(invalid, True, "schedule", True)
                    setattr(rest._api_parameters, f"passive_mode_{field}_temp_provider",
                            lambda _: supplied)
                    policy = Policy(PassiveOutcome.UPLIFT)
                    rest._api_parameters.passive_mode_policy = policy
                    await automation(rest, [target]).run_automations()
                    bound = getattr(policy.snapshots[-1].rooms[1], field)
                    self.assertFalse(bound.valid)
                    self.assertFalse(bound.confirmed)
                    target.set_target_temperature.assert_not_awaited()

    async def test_away_origin_both_spellings_and_missing_evidence(self):
        for origin in (None, "Away", "FromSchedule"):
            for key in ("SetpointOrigin", "SetPointOrigin"):
                with self.subTest(origin=origin, key=key):
                    rest = _WiserRestController()
                    target = room(rest, data={key: origin}, config_values={"passive_mode": True})
                    target._schedule = None
                    if origin is None:
                        del target._data[key]
                    snapshot = await self.snapshot(rest, target)
                    fact = snapshot.rooms[1].away
                    self.assertEqual((fact.value, fact.reported),
                                     (None, False) if origin is None else
                                     (origin == "Away", True))
                    lower = snapshot.rooms[1].lower
                    self.assertEqual((lower.value, lower.source),
                                     (5, "away") if origin == "Away" else (14, "default"))
                    self.assertEqual(lower.confirmed, origin is not None)
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "Away"},
                      config_values={"passive_mode": True})
        rest._api_parameters.away_mode_target_temperature = None
        rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
        snapshot = await self.snapshot(rest, target)
        self.assertFalse(snapshot.rooms[1].lower.valid)
        self.assertFalse(snapshot.rooms[1].lower.confirmed)
        self.assertFalse(snapshot.rooms[1].upper.valid)
        self.assertFalse(snapshot.rooms[1].upper.confirmed)
        rest._api_parameters.away_mode_target_temperature = 10
        rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: (_ for _ in ()).throw(
            RuntimeError("limiter unavailable"))
        with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
            snapshot = await self.snapshot(rest, target)
        self.assertFalse(snapshot.rooms[1].lower.confirmed)
        for unavailable in (None, PassiveFact(None, False), PassiveFact(True, True, confirmed=False)):
            with self.subTest(unavailable=unavailable):
                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: unavailable
                snapshot = await self.snapshot(rest, target)
                self.assertEqual(snapshot.rooms[1].limiter, PassiveFact())
                self.assertFalse(snapshot.rooms[1].lower.confirmed)
                self.assertFalse(snapshot.rooms[1].upper.valid)

    async def test_no_config_path_is_unreported_and_api_recovers_from_permission_error(self):
        api = WiserAPI("offline", "secret", enable_automations=False)
        domain = {"System": {"UnixTime": 1}, "Tariffs": {}, "Device": [], "Room": []}

        async def transport(action, url, data=None, *args, **kwargs):
            if url == WISERHUBDOMAIN:
                return copy.deepcopy(domain)
            return {"Station": {"NetworkInterface": {"HostName": "offline"}}}

        api._wiser_rest_controller._execute_request = AsyncMock(side_effect=transport)
        await api.read_hub_data()
        self.assertEqual(api._wiser_rest_controller._passive_configuration_loaded,
                         PassiveFact(False, False))
        with TemporaryDirectory() as directory:
            base = str(Path(directory) / "extra")
            path = Path(base + "_offline")
            path.write_text("{}", encoding="utf-8")
            api = WiserAPI("offline", "secret", extra_config_file=base, enable_automations=False)
            api._wiser_rest_controller._execute_request = AsyncMock(side_effect=transport)
            with patch("aioWiserHeatAPI.helpers.extra_config.aiofiles.open",
                       side_effect=PermissionError("offline")):
                with self.assertLogs("aioWiserHeatAPI", level="ERROR"):
                    await api.read_hub_data()
            self.assertEqual(api._wiser_rest_controller._passive_configuration_loaded,
                             PassiveFact(False, True))
            self.assertEqual(path.read_text(encoding="utf-8"), "{}")

    def test_fact_equality_keeps_t101_value_and_reporting_compatibility(self):
        self.assertEqual(PassiveFact(17, True), PassiveFact(17, True))
        self.assertNotEqual(PassiveFact(17, True), PassiveFact(17, True, "schedule", True, True))
        self.assertNotEqual(PassiveFact(17, True), PassiveFact(17, False, "schedule", True, True))

    async def test_config_empty_is_repairable_and_damaged_sections_do_not_overwrite(self):
        with TemporaryDirectory() as directory:
            base = str(Path(directory) / "extra")
            rest = _WiserRestController()
            rest._hub_name = "offline"
            rest._extra_config_file = base
            path = Path(base + "_offline")
            path.write_text("", encoding="utf-8")
            await rest.get_extra_config_data()
            self.assertEqual(rest._passive_configuration_loaded, PassiveFact(False, True))
            self.assertIsNotNone(rest._extra_config)
            self.assertEqual(path.read_text(encoding="utf-8"), "")
            await rest._extra_config.async_update_config("Rooms", "1", {"passive_mode": True})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             {"Rooms": {"1": {"passive_mode": True}}})
            for damaged in ({"Rooms": []}, {"Rooms": {"1": []}}):
                with self.subTest(damaged=damaged):
                    path.write_text(json.dumps(damaged), encoding="utf-8")
                    rest = _WiserRestController()
                    rest._hub_name = "offline"
                    rest._extra_config_file = base
                    await rest.get_extra_config_data()
                    self.assertEqual(path.read_text(encoding="utf-8"), json.dumps(damaged))
                    target = room(rest, data={"SetpointOrigin": "FromSchedule"})
                    snapshot = await self.snapshot(rest, target)
                    self.assertFalse(snapshot.rooms[1].configured_passive.reported)
                    self.assertFalse(snapshot.rooms[1].lower.confirmed)

    async def test_raw_manual_override_absence_differs_from_reported_none(self):
        for raw, expected in ((None, PassiveFact()), ("None", PassiveFact("None", True)),
                              ("Manual", PassiveFact("Manual", True))):
            with self.subTest(raw=raw):
                rest = _WiserRestController()
                target = room(rest, data={"Mode": "Manual", "OverrideType": raw})
                if raw is None:
                    del target._data["OverrideType"]
                snapshot = await self.snapshot(rest, target)
                self.assertEqual(snapshot.rooms[1].override_type, expected)
                self.assertEqual(snapshot.rooms[1].mode, PassiveFact("Manual", True))

    async def test_base_open_therm_and_legacy_bad_providers_keep_native_fallbacks(self):
        for mode in ("base", "opentherm", "legacy"):
            with self.subTest(mode=mode):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": 16, "max": 22},
                              schedule=real_schedule(rest, 190))
                if mode == "opentherm":
                    rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                if mode == "legacy":
                    rest._api_parameters.passive_mode_policy = Policy(PassiveOutcome.BASE)
                    rest._api_parameters.passive_mode_policy.opted_in_channels = (2,)
                else:
                    rest._api_parameters.passive_mode_policy = Policy(PassiveOutcome.BASE)
                target.set_target_temperature = AsyncMock(return_value=True)
                calls = []

                def bad(field):
                    calls.append(field)
                    return "bad" if field == "lower" else "convertible"

                rest._api_parameters.passive_mode_lower_temp_provider = lambda _: bad("lower")
                rest._api_parameters.passive_mode_upper_temp_provider = lambda _: bad("upper")
                channel = _WiserHeatingChannel({"id": 1, "RoomIds": [1]})
                active = room(rest, data={"id": 2, "PercentageDemand": 50},
                              config_values={"passive_mode": False})
                channel._data["RoomIds"] = [1, 2]
                if mode == "legacy":
                    channel._data["RoomIds"] = [1]
                with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                    await automation(rest, [target, active], [channel]).run_automations()
                self.assertEqual(calls, ["upper", "lower"])
                target.set_target_temperature.assert_awaited_once_with(17.5 if mode != "legacy" else 16)

    async def test_base_missing_limiter_and_away_upper_keep_native_fallback(self):
        for failure in ("missing", "raising", "missing_upper"):
            with self.subTest(failure=failure):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "Away"},
                              config_values={"passive_mode": True})
                target._schedule = None
                target.set_target_temperature = AsyncMock(return_value=True)
                if failure == "missing_upper":
                    rest._api_parameters.away_mode_target_temperature = None
                elif failure == "missing":
                    rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: None
                else:
                    def limiter(_):
                        raise RuntimeError("limiter unavailable")
                    rest._api_parameters.passive_mode_temperature_limiter_provider = limiter
                policy = Policy(PassiveOutcome.BASE)
                rest._api_parameters.passive_mode_policy = policy
                with self.assertLogs("aioWiserHeatAPI", level="WARNING") if failure == "raising" else (
                        self.subTest(no_log=failure)):
                    await automation(rest, [target]).run_automations()
                target.set_target_temperature.assert_awaited_once_with(5)
                self.assertFalse(policy.snapshots[-1].rooms[1].upper.valid if failure == "missing_upper"
                                 else policy.snapshots[-1].rooms[1].limiter.reported)

    async def test_stateful_real_limiter_is_not_read_for_legacy_missing_or_empty_opt_in(self):
        for opted, other, expected in (((), None, []), ((2,), [2], []), ((2,), [1], ["read"]),
                                       ((2,), [], []), ((2,), None, ["read"]),
                                       ((1,), None, ["read"])):
            with self.subTest(opted=opted, other=other):
                rest = _WiserRestController()
                target = room(rest, config_values={"passive_mode": True, "min": 15, "max": 22})
                target._schedule = None
                async def write(value):
                    target._data["DisplayedSetPoint"] = int(value * 10)
                    return True

                target.set_target_temperature = AsyncMock(side_effect=write)
                calls = []

                def limiter(_):
                    calls.append("read")
                    return True

                rest._api_parameters.passive_mode_temperature_limiter_provider = limiter
                policy = Policy(PassiveOutcome.BASE)
                policy.opted_in_channels = opted
                rest._api_parameters.passive_mode_policy = policy
                channel = _WiserHeatingChannel({"id": 1, "RoomIds": [1]})
                channels = [channel]
                if other is not None:
                    channels.append(_WiserHeatingChannel({"id": 2, "RoomIds": other}))
                await automation(rest, [target], channels).run_automations()
                self.assertEqual(calls, expected)
                target.set_target_temperature.assert_awaited_once_with(15)

    async def test_away_legacy_and_empty_opt_in_keep_native_limiter_target_without_rereads(self):
        for opted, other, limiter, source in (
            (None, None, True, False), ((), None, True, False),
            ((2,), [], True, False), ((2,), [1], True, False),
            ((2,), None, True, False), ((2,), [], True, True),
            ((2,), [], False, False),
        ):
            with self.subTest(opted=opted, other=other, limiter=limiter, source=source):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "Away"},
                              config_values={"passive_mode": True, "min": 15, "max": 22})
                target._schedule = None
                async def write(value):
                    target._data["DisplayedSetPoint"] = int(value * 10)
                    return True

                target.set_target_temperature = AsyncMock(side_effect=write)
                calls = []

                def provider(_):
                    calls.append("limiter")
                    return limiter

                rest._api_parameters.passive_mode_temperature_limiter_provider = provider
                rest._api_parameters.away_mode_target_temperature = 10
                if opted is not None:
                    policy = Policy(PassiveOutcome.BASE)
                    policy.opted_in_channels = opted
                    rest._api_parameters.passive_mode_policy = policy
                active = room(rest, data={"id": 2, "PercentageDemand": 50 if source else 0},
                              config_values={"passive_mode": False})
                items = [target, active]
                channels = [_WiserHeatingChannel({"id": 1, "RoomIds": [1, 2]})]
                if other is not None:
                    channels.append(_WiserHeatingChannel({"id": 2, "RoomIds": other}))
                await automation(rest, items, channels).run_automations()
                self.assertEqual(calls, ["limiter"] if not source or opted is not None else
                                 ["limiter"] * 3)
                target.set_target_temperature.assert_awaited_once_with(10 if limiter else 5)

    async def test_missing_membership_preserves_real_policy_limiter_exemption(self):
        for membership in (None, [], ["bad"]):
            with self.subTest(membership=membership):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "Away"},
                              config_values={"passive_mode": True, "min": 15, "max": 22})
                target._schedule = None
                target.set_target_temperature = AsyncMock(return_value=True)
                calls = []

                def provider(_):
                    calls.append("limiter")
                    return True

                rest._api_parameters.passive_mode_temperature_limiter_provider = provider
                rest._api_parameters.away_mode_target_temperature = 10
                policy = Policy(PassiveOutcome.NO_WRITE)
                rest._api_parameters.passive_mode_policy = policy
                data = {"id": 1}
                if membership is not None:
                    data["RoomIds"] = membership
                channels = [_WiserHeatingChannel(data),
                            _WiserHeatingChannel({"id": 2, "RoomIds": [1]})]
                if membership == []:
                    policy.opted_in_channels = (1,)
                with self.assertLogs("aioWiserHeatAPI.passive_contract", level="WARNING") if (
                        membership == ["bad"]) else self.subTest(no_warning=True):
                    await automation(rest, [target], channels).run_automations()
                self.assertEqual(calls, ["limiter"])
                self.assertEqual(policy.snapshots[-1].rooms[1].limiter.value,
                                 None if membership == [] else True)
                target.set_target_temperature.assert_awaited_once_with(10)

    async def test_only_upper_failure_keeps_valid_lower_on_base_and_exempt_paths(self):
        for mode in ("base", "opentherm", "legacy", "limiter", "governed"):
            for scheduled in (17, 19):
                with self.subTest(mode=mode, scheduled=scheduled):
                    rest = _WiserRestController()
                    target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                                  config_values={"passive_mode": True, "min": 15, "max": 22},
                                  schedule=real_schedule(rest, scheduled * 10))
                    target.set_target_temperature = AsyncMock(return_value=True)
                    calls = []

                    def lower(_):
                        calls.append("lower")
                        return 17

                    def upper(_):
                        calls.append("upper")
                        raise RuntimeError("upper failed")

                    rest._api_parameters.passive_mode_lower_temp_provider = lower
                    rest._api_parameters.passive_mode_upper_temp_provider = upper
                    if mode == "opentherm":
                        rest._passive_hub_type = PassiveFact("HeatSourceType_OpenTherm", True)
                    if mode == "limiter":
                        rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                    if mode != "base":
                        policy = Policy(PassiveOutcome.BASE if mode != "governed" else
                                        PassiveOutcome.MINIMUM_ONLY)
                        if mode == "legacy":
                            policy.opted_in_channels = (2,)
                        rest._api_parameters.passive_mode_policy = policy
                    if mode == "governed":
                        policy = rest._api_parameters.passive_mode_policy
                    with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                        await automation(rest, [target]).run_automations()
                    self.assertEqual(calls, ["upper", "lower"] if mode != "base" else
                                     (["lower", "upper"] if scheduled == 17 else ["lower", "upper"]))
                    if mode == "governed":
                        self.assertFalse(policy.snapshots[-1].rooms[1].lower.valid)
                        self.assertFalse(policy.snapshots[-1].rooms[1].upper.valid)
                        target.set_target_temperature.assert_not_awaited()
                    elif mode == "limiter" and scheduled == 17:
                        target.set_target_temperature.assert_not_awaited()
                    else:
                        target.set_target_temperature.assert_awaited_once_with(17)

    async def test_typed_upper_sources_and_unavailable_configuration_stay_unconfirmed(self):
        for supplied, expected in (
            (PassiveFact(17, True, "invalid", True), ("unknown", False)),
            (PassiveFact(17, False, "schedule", True), ("schedule", False)),
            (PassiveFact(None, True, "schedule", True), ("schedule", False)),
            (PassiveFact(None, False, "schedule", True), ("schedule", False)),
        ):
            with self.subTest(supplied=supplied):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": 19, "max": 22})
                rest._api_parameters.passive_mode_upper_temp_provider = lambda _: supplied
                snapshot = await self.snapshot(rest, target)
                upper = snapshot.rooms[1].upper
                self.assertEqual((upper.source, upper.confirmed), expected)
                if supplied.value is None:
                    self.assertFalse(upper.reported)
                    self.assertFalse(snapshot.rooms[1].lower.confirmed)
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True, "min": 19, "max": 17})
        target._schedule = None
        rest._passive_configuration_loaded = PassiveFact(False, True)
        snapshot = await self.snapshot(rest, target)
        self.assertFalse(snapshot.rooms[1].upper.reported)
        self.assertFalse(snapshot.rooms[1].upper.confirmed)
        self.assertFalse(snapshot.rooms[1].lower.confirmed)

    async def test_invalid_typed_upper_payloads_never_become_numeric_without_policy(self):
        for supplied in (PassiveFact(True, True), PassiveFact("bad", True),
                         PassiveFact(None, True), PassiveFact(17, True, valid=False),
                         True, False):
            with self.subTest(supplied=supplied):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": 15, "max": 22},
                              schedule=real_schedule(rest, 190))
                target.set_target_temperature = AsyncMock(return_value=True)
                rest._api_parameters.passive_mode_upper_temp_provider = lambda _: supplied
                with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                    await automation(rest, [target]).run_automations()
                target.set_target_temperature.assert_awaited_once_with(15)

    async def test_raw_lower_bool_does_not_become_a_numeric_target_without_policy(self):
        for supplied in (True, False):
            with self.subTest(supplied=supplied):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": 15, "max": 22},
                              schedule=real_schedule(rest, 190))
                target.set_target_temperature = AsyncMock(return_value=True)
                rest._api_parameters.passive_mode_lower_temp_provider = lambda _: supplied
                with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                    await automation(rest, [target]).run_automations()
                target.set_target_temperature.assert_awaited_once_with(15)

    async def test_healthy_sibling_saves_and_removals_preserve_damage_and_rejected_memory(self):
        for damaged_section in ("Info", "Rooms", "HotWater"):
            with self.subTest(section=damaged_section), TemporaryDirectory() as directory:
                base = str(Path(directory) / "extra")
                path = Path(base + "_offline")
                damaged = {"Info": {"Version": "1"}, "Rooms": {"1": {}},
                           "HotWater": {"1": {}}}
                damaged[damaged_section] = []
                path.write_text(json.dumps(damaged), encoding="utf-8")
                config = _WiserExtraConfig(base, "offline")
                await config.async_load_config()
                self.assertFalse(config.loaded)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), damaged)
                healthy = "Rooms" if damaged_section != "Rooms" else "HotWater"
                await config.async_update_config(healthy, "2", {"enabled": True})
                await config.async_remove_config(healthy, "2")
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), damaged)
                with self.assertRaises(Exception):
                    await config.async_update_config(damaged_section, "2", {"bad": True})
                self.assertEqual(config.config(), damaged)
                with self.assertRaises(Exception):
                    await config.async_remove_config(damaged_section, "2")
                self.assertEqual(config.config(), damaged)
                with patch("aioWiserHeatAPI.helpers.extra_config.aiofiles.open",
                           side_effect=PermissionError("offline")):
                    with self.assertRaises((PermissionError, Exception)):
                        await config.async_update_config(healthy, "3", {"enabled": True})
                self.assertEqual(config.config(), damaged)

    async def test_automation_bounds_are_task_local_while_independent_manual_command_runs(self):
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True, "min": 15, "max": 22})
        target._schedule = None
        target._send_command = AsyncMock(return_value=True)
        calls = []
        entered, release = asyncio.Event(), asyncio.Event()

        def limiter(_):
            calls.append("limiter")
            return True

        rest._api_parameters.passive_mode_temperature_limiter_provider = limiter
        target._extra_config = {"passive_mode": True, "min": 20, "max": 22}

        class SuspendedPolicy(Policy):
            async def decide(self, snapshot):
                entered.set()
                await release.wait()
                return await super().decide(snapshot)

        policy = SuspendedPolicy(PassiveOutcome.NO_WRITE)
        rest._api_parameters.passive_mode_policy = policy
        auto = automation(rest, [target])
        pending = asyncio.create_task(auto.run_automations())
        await entered.wait()
        try:
            self.assertEqual((target.passive_mode_lower_temp, target.passive_mode_upper_temp), (20, 22))
            target._extra_config = {"passive_mode": True, "min": 15, "max": 18}
            self.assertEqual((target.passive_mode_lower_temp, target.passive_mode_upper_temp), (15, 18))
            await target.set_target_temperature(16)
            target._send_command.assert_awaited_once_with(
                {"RequestOverride": {"Type": "Manual", "SetPoint": 160}}
            )
        finally:
            release.set()
            await pending
        self.assertEqual(calls, ["limiter"])

    async def test_invalid_and_unconfirmed_cap_inputs_never_promote_minimum(self):
        for lower, upper, expected in (
            (19, 17, (17, "static", True, True)),
            (19, PassiveFact(17, True, "unknown", True), (17, "unknown", False, True)),
            (19, PassiveFact(17, True, "schedule", False), (17, "schedule", False, True)),
            (19, PassiveFact(17, True, "schedule", True, False), (19, "static", False, False)),
            (19, "bad", (19, "static", False, False)),
        ):
            with self.subTest(lower=lower, upper=upper):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": lower, "max": 17})
                if not isinstance(upper, int):
                    rest._api_parameters.passive_mode_upper_temp_provider = lambda _: upper
                else:
                    target._schedule = None
                snapshot = await self.snapshot(rest, target)
                fact = snapshot.rooms[1].lower
                self.assertEqual((fact.value, fact.source, fact.confirmed, fact.valid), expected)

    async def test_invalid_bool_and_nonfinite_minimum_cannot_be_capped(self):
        for invalid in (True, float("nan"), float("inf"), "bad"):
            with self.subTest(invalid=invalid):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": invalid, "max": 17})
                target._schedule = None
                snapshot = await self.snapshot(rest, target)
                fact = snapshot.rooms[1].lower
                self.assertFalse(fact.valid)
                self.assertFalse(fact.confirmed)
                self.assertIs(fact.value, invalid)

    async def test_stale_lower_capped_to_known_upper_never_becomes_confirmed(self):
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True, "min": 16, "max": 17})
        target._schedule = None
        rest._api_parameters.passive_mode_lower_temp_provider = (
            lambda _: PassiveFact(19, True, "ha_user_range", False)
        )
        target._schedule = SimpleNamespace(current_setting=17, _assignments=[])
        snapshot = await self.snapshot(rest, target)
        fact = snapshot.rooms[1].lower
        self.assertEqual((fact.value, fact.source, fact.confirmed), (17, "schedule", False))

    async def test_typed_false_and_unknown_limiter_do_not_become_truthy_without_policy(self):
        for value in (PassiveFact(False, True), PassiveFact(None, False),
                      PassiveFact(True, True, confirmed=False)):
            with self.subTest(value=value):
                rest = _WiserRestController()
                target = room(rest, config_values={"passive_mode": True, "min": 15, "max": 22})
                target._schedule = None
                target.set_target_temperature = AsyncMock(return_value=True)
                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: value
                self.assertFalse(target._passive_uses_temperature_limiter)
                active = room(rest, data={"id": 2, "PercentageDemand": 50},
                              config_values={"passive_mode": False})
                await automation(rest, [target, active]).run_automations()
                target.set_target_temperature.assert_awaited_once_with(17.5)

    async def test_convertible_provider_text_keeps_base_numeric_behavior_in_one_read(self):
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True, "min": 15, "max": 22})
        active = room(rest, data={"id": 2, "PercentageDemand": 50},
                      config_values={"passive_mode": False})
        target.set_target_temperature = AsyncMock(return_value=True)
        calls = []

        def provider(name, value):
            calls.append(name)
            return value

        rest._api_parameters.passive_mode_lower_temp_provider = lambda _: provider("lower", "19")
        rest._api_parameters.passive_mode_upper_temp_provider = lambda _: provider("upper", "21")
        policy = Policy(PassiveOutcome.BASE)
        rest._api_parameters.passive_mode_policy = policy
        await automation(rest, [target, active]).run_automations()
        self.assertEqual(calls, ["upper", "lower"])
        self.assertEqual(policy.snapshots[-1].rooms[1].lower.source, "unknown")
        self.assertFalse(policy.snapshots[-1].rooms[1].lower.confirmed)
        target.set_target_temperature.assert_awaited_once_with(19)

    async def test_base_limiter_bad_provider_uses_native_lower_without_rereading(self):
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True, "min": 15, "max": 22},
                      schedule=real_schedule(rest, 190))
        target.set_target_temperature = AsyncMock(return_value=True)
        calls = []

        def lower(_):
            calls.append("lower")
            return "bad"

        rest._api_parameters.passive_mode_lower_temp_provider = lower
        rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
        policy = Policy(PassiveOutcome.BASE)
        rest._api_parameters.passive_mode_policy = policy
        with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
            await automation(rest, [target]).run_automations()
        self.assertEqual(calls, ["lower"])
        self.assertFalse(policy.snapshots[-1].rooms[1].lower.valid)
        target.set_target_temperature.assert_awaited_once_with(15)

    async def test_boost_provenance_distinguishes_origin_presence_with_both_spellings(self):
        for key in ("SetpointOrigin", "SetPointOrigin"):
            for value, expected in ((None, PassiveFact()), ("FromSchedule", PassiveFact(False, True)),
                                    ("Boost", PassiveFact(True, True))):
                with self.subTest(key=key, value=value):
                    rest = _WiserRestController()
                    target = room(rest, data={key: value})
                    if value is None:
                        del target._data[key]
                    snapshot = await self.snapshot(rest, target)
                    self.assertEqual(snapshot.rooms[1].boosted, expected)

    async def test_unreadable_config_default_and_raising_bounds_do_not_become_confirmed(self):
        rest = _WiserRestController()
        target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                      config_values={"passive_mode": True})
        target._schedule = None
        rest._passive_configuration_loaded = PassiveFact(False, True)
        snapshot = await self.snapshot(rest, target)
        self.assertEqual(snapshot.rooms[1].lower.source, "default")
        self.assertFalse(snapshot.rooms[1].lower.confirmed)
        for field in ("lower", "upper"):
            with self.subTest(field=field):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "FromSchedule"},
                              config_values={"passive_mode": True, "min": 16, "max": 22})

                def raising(_):
                    raise RuntimeError("provider unavailable")

                setattr(rest._api_parameters, f"passive_mode_{field}_temp_provider", raising)
                with self.assertLogs("aioWiserHeatAPI", level="WARNING"):
                    snapshot = await self.snapshot(rest, target)
                fact = getattr(snapshot.rooms[1], field)
                self.assertFalse(fact.valid)
                self.assertFalse(fact.confirmed)

    async def test_away_limiter_does_not_hide_unreadable_schedule_or_missing_away(self):
        for failure in ("schedule", "away"):
            with self.subTest(failure=failure):
                rest = _WiserRestController()
                target = room(rest, data={"SetpointOrigin": "Away"},
                              config_values={"passive_mode": True, "min": 16, "max": 22},
                              schedule=real_schedule(rest) if failure == "schedule" else None)
                target.set_target_temperature = AsyncMock(return_value=True)
                rest._api_parameters.passive_mode_temperature_limiter_provider = lambda _: True
                if failure == "away":
                    rest._api_parameters.away_mode_target_temperature = None
                snapshot = await self.snapshot(rest, target)
                upper = snapshot.rooms[1].upper
                self.assertFalse(upper.valid)
                self.assertFalse(upper.confirmed)
                self.assertEqual(upper.source, "schedule" if failure == "schedule" else "away")
                if failure == "schedule":
                    target.set_target_temperature.assert_awaited_once_with(5)
                else:
                    target.set_target_temperature.assert_not_awaited()

    async def test_missing_origin_cannot_confirm_static_schedule_or_user_cap(self):
        for source in ("static", "schedule", "ha_user_range"):
            with self.subTest(source=source):
                rest = _WiserRestController()
                target = room(rest, config_values={"passive_mode": True, "min": 16, "max": 22})
                if source == "static":
                    target._schedule = None
                else:
                    rest._api_parameters.passive_mode_lower_temp_provider = (
                        lambda _: PassiveFact(17, True, source, True)
                    )
                snapshot = await self.snapshot(rest, target)
                lower = snapshot.rooms[1].lower
                self.assertEqual(lower.source, source)
                self.assertFalse(lower.confirmed)

    async def test_hub_flag_tracks_current_refresh_even_when_construction_default_differs(self):
        api = WiserAPI("offline", "secret", enable_automations=False)
        api.api_parameters.passive_mode_policy = Policy()
        api._wiser_rest_controller._extra_config = config({"passive_mode": True})
        api._wiser_rest_controller.get_extra_config_data = AsyncMock()
        domain = {"System": {"UnixTime": 1}, "Tariffs": {}, "Device": [],
                  "HeatingChannel": [{"id": 1, "RoomIds": [1]}],
                  "Room": [{"id": 1, "Name": "Synthetic", "Mode": "Auto"}]}

        async def transport(action, url, data=None, *args, **kwargs):
            return copy.deepcopy(domain) if url == WISERHUBDOMAIN else {
                "Station": {"NetworkInterface": {"HostName": "offline"}}}

        api._wiser_rest_controller._execute_request = AsyncMock(side_effect=transport)
        api._enable_automations = True
        await api.read_hub_data()
        self.assertEqual(api.api_parameters.passive_mode_policy.snapshots[-1].hub_passive_mode,
                         PassiveFact(True, True))
        api._enable_automations = False
        await api.read_hub_data()
        snapshot = build_passive_snapshot(api.heating_channels.all, api.rooms.all,
                                          controller=api._wiser_rest_controller)
        self.assertEqual(snapshot.hub_passive_mode, PassiveFact(False, True))

    def test_fact_equality_includes_provenance_validity_and_confirmation(self):
        self.assertEqual(PassiveFact(17, True), PassiveFact(17, True))
        self.assertNotEqual(PassiveFact(17, True), PassiveFact(17, True, "schedule"))
        self.assertNotEqual(PassiveFact(17, True), PassiveFact(17, True, confirmed=True))
        self.assertNotEqual(PassiveFact(17, True), PassiveFact(17, True, valid=True))
        self.assertNotEqual(PassiveFact(17, True), PassiveFact(17, False))

    async def test_damaged_room_entry_is_distinct_and_healthy_saves_preserve_it(self):
        for damaged in ([], None):
            with self.subTest(damaged=damaged), TemporaryDirectory() as directory:
                base = str(Path(directory) / "extra")
                path = Path(base + "_offline")
                path.write_text(json.dumps({"Rooms": {"1": damaged, "2": {}},
                                            "HotWater": {}}), encoding="utf-8")
                rest = _WiserRestController()
                rest._hub_name = "offline"
                rest._extra_config_file = base
                await rest.get_extra_config_data()
                bad = room(rest)
                healthy = room(rest, data={"id": 2})
                snapshot = await self.snapshot(rest, bad, healthy)
                self.assertFalse(snapshot.rooms[1].configured_passive.valid)
                self.assertIsNone(snapshot.rooms[2].configured_passive.valid)
                self.assertFalse(snapshot.rooms[1].lower.confirmed)
                for action in ("async_update_config", "async_remove_config"):
                    args = ("Rooms", "1", {"passive_mode": True}) if action == "async_update_config" else (
                        "Rooms", "1")
                    with self.assertRaises(Exception):
                        await getattr(rest._extra_config, action)(*args)
                await rest._extra_config.async_update_config("Rooms", "2", {"passive_mode": True})
                await rest._extra_config.async_update_config("HotWater", "1", {"mode": True})
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(data["Rooms"]["1"], damaged)
                self.assertEqual(data["Rooms"]["2"], {"passive_mode": True})
                self.assertEqual(data["HotWater"]["1"], {"mode": True})
                self.assertEqual(rest._extra_config._config, data)

    async def snapshot(self, rest, *rooms):
        policy = Policy()
        rest._api_parameters.passive_mode_policy = policy
        await automation(rest, list(rooms)).run_automations()
        return policy.snapshots[-1]


class SettingsPersistenceTest(unittest.IsolatedAsyncioTestCase):
    async def overlap(self, config, first, second, fail_second=False):
        first_entered = asyncio.Event()
        second_started = asyncio.Event()
        second_entered = asyncio.Event()
        second_finished = asyncio.Event()
        release = asyncio.Event()
        real_write = config.async_write_config
        calls = 0

        async def write(staged):
            nonlocal calls
            calls += 1
            call = calls
            if call == 1:
                first_entered.set()
                await release.wait()
                if second_entered.is_set():
                    await second_finished.wait()
            else:
                second_entered.set()
            try:
                if call == 2 and fail_second:
                    raise OSError("offline")
                await real_write(staged)
            finally:
                if call == 2:
                    second_finished.set()

        async def start_second():
            second_started.set()
            return await second()

        with patch.object(config, "async_write_config", side_effect=write):
            first_task = asyncio.create_task(first())
            second_task = None
            try:
                await asyncio.wait_for(first_entered.wait(), 3)
                second_task = asyncio.create_task(start_second())
                await asyncio.wait_for(second_started.wait(), 3)
                await asyncio.sleep(0)
            finally:
                release.set()
                if second_task is None:
                    await asyncio.gather(first_task, return_exceptions=True)
            return await asyncio.wait_for(
                asyncio.gather(first_task, second_task, return_exceptions=True), 3)

    async def test_overlapping_room_edits_preserve_manual_temp_and_referenced_config(self):
        with TemporaryDirectory() as directory:
            base = str(Path(directory) / "extra")
            path = Path(base + "_offline")
            initial = {"Info": {"Version": "1"},
                       "Rooms": {"1": {"passive_mode": False, "min": 14, "manual_temp": 18},
                                 "2": {"max": 23}, "3": []},
                       "HotWater": {"1": {"mode": True}}}
            path.write_text(json.dumps(initial), encoding="utf-8")
            rest = _WiserRestController()
            rest._hub_name = "offline"
            rest._extra_config_file = base
            await rest.get_extra_config_data()
            config = rest._extra_config
            target = room(rest, data={"Mode": "Manual"})
            target._send_command = AsyncMock(return_value=True)
            reference = target._extra_config
            self.assertEqual(target.stored_manual_target_temperature, 18)

            results = await self.overlap(
                config, lambda: target.set_target_temperature(20),
                lambda: target.set_passive_mode_lower_temp(16))

            self.assertEqual(results, [True, None])
            expected = copy.deepcopy(initial)
            expected["Rooms"]["1"].update(manual_temp=20, min=16)
            self.assertEqual(config.config(), expected)
            self.assertIs(target._extra_config, reference)
            self.assertIs(config.config("Rooms", "1"), reference)
            self.assertEqual(target.stored_manual_target_temperature, 20)
            self.assertEqual(target.passive_mode_lower_temp, 16)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), expected)
            reloaded = _WiserExtraConfig(base, "offline")
            await reloaded.async_load_config()
            self.assertEqual(reloaded.config(), expected)

    async def test_overlapping_update_and_removal_preserve_healthy_siblings_and_damage(self):
        for removal_first in (True, False):
            with self.subTest(removal_first=removal_first), TemporaryDirectory() as directory:
                base = str(Path(directory) / "extra")
                path = Path(base + "_offline")
                initial = {"Info": {"Version": "1"},
                           "Rooms": {"1": {"manual_temp": 18}, "2": {"min": 15}, "3": None},
                           "HotWater": {"1": {"mode": True}}, "Other": {"untouched": [1, 2]}}
                path.write_text(json.dumps(initial), encoding="utf-8")
                config = _WiserExtraConfig(base, "offline")
                await config.async_load_config()
                reference = config.config("Rooms", "2")
                removed_reference = config.config("Rooms", "1")
                update = lambda: config.async_update_config("Rooms", "2", {"passive_mode": True})
                remove = lambda: config.async_remove_config("Rooms", "1")

                results = await self.overlap(config, remove if removal_first else update,
                                              update if removal_first else remove)

                self.assertEqual(results, [None, None])
                expected = copy.deepcopy(initial)
                del expected["Rooms"]["1"]
                expected["Rooms"]["2"]["passive_mode"] = True
                self.assertEqual(config.config(), expected)
                self.assertIs(config.config("Rooms", "2"), reference)
                self.assertEqual(reference, {"min": 15, "passive_mode": True})
                self.assertIsNone(config.config("Rooms", "1"))
                self.assertEqual(removed_reference, {})
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), expected)
                reloaded = _WiserExtraConfig(base, "offline")
                await reloaded.async_load_config()
                self.assertEqual(reloaded.config(), expected)

    async def test_overlapping_rejection_keeps_successful_edit_in_memory_and_on_disk(self):
        for failure in ("validation", "write"):
            with self.subTest(failure=failure), TemporaryDirectory() as directory:
                base = str(Path(directory) / "extra")
                path = Path(base + "_offline")
                initial = {"Rooms": {"1": {"min": 14}, "2": {"max": 23}, "3": []},
                           "HotWater": {"1": {"mode": True}}}
                path.write_text(json.dumps(initial), encoding="utf-8")
                config = _WiserExtraConfig(base, "offline")
                await config.async_load_config()
                reference = config.config("Rooms", "1")
                update = lambda: config.async_update_config("Rooms", "1", {"passive_mode": True})
                if failure == "validation":
                    reject = lambda: config.async_update_config("Rooms", "3", {"min": 18})
                else:
                    reject = lambda: config.async_update_config("Rooms", "2", {"min": 18})

                results = await self.overlap(config, update, reject, fail_second=failure == "write")

                self.assertIsNone(results[0])
                self.assertIsInstance(results[1], WiserExtraConfigError if failure == "validation"
                                      else OSError)
                expected = copy.deepcopy(initial)
                expected["Rooms"]["1"]["passive_mode"] = True
                self.assertEqual(config.config(), expected)
                self.assertIs(config.config("Rooms", "1"), reference)
                self.assertEqual(reference, {"min": 14, "passive_mode": True})
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), expected)
