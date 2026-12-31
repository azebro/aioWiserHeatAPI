import logging
from collections.abc import Mapping
from inspect import isawaitable
from math import isfinite

from ..exceptions import (
    WiserHubAuthenticationError,
    WiserHubConnectionError,
    WiserHubRESTError,
    WiserHubResponseError,
)
from ..heating import _WiserHeatingChannelCollection
from ..hot_water import _WiserHotwater
from ..passive_contract import (
    PassiveFact,
    PassiveOutcome,
    PassiveWriteOutcome,
    _PassivePolicyChannels,
    _limiter_room_ids,
    _room_evidence,
    _write_attempts,
    _room_ids,
    build_passive_snapshot,
    normalize_decision,
    opted_in_channels,
    passive_room_evidence,
    passive_write_outcome,
    set_passive_room_evidence,
)
from ..rest_controller import _WiserHubInvalidResponse, _WiserRestController

_LOGGER = logging.getLogger(__name__)


class _WiserHotWaterAutomations:
    def __init__(self, rest_controller: _WiserRestController, hotwater: _WiserHotwater):
        self._wiser_rest_controller = rest_controller
        self._hotwater = hotwater

        self._target_temperature: int = 0
        self._current_temperature: int = 0

    async def run_automations(self) -> bool:
        return await self.hotwater_control()

    @property
    def current_temperature(self) -> int:
        """Return current temperature"""
        return self._current_temperature

    @current_temperature.setter
    def current_temperature(self, temp: int):
        """Set current temperature."""
        self._current_temperature = temp

    @property
    def target_temperature(self) -> int:
        """Return target temperature"""
        return self._target_temperature

    @target_temperature.setter
    def target_temperature(self, temp: int):
        """Set target temperature."""
        self._target_temperature = temp

    async def hotwater_control(self) -> bool:
        """Control hotwater."""
        return True


class _WiserHeatingChannelAutomations:
    def __init__(
        self,
        rest_controller: _WiserRestController,
        heating_channels: _WiserHeatingChannelCollection,
    ):
        self._wiser_rest_controller = rest_controller
        self._heating_channels = heating_channels.all
        self._rooms = heating_channels._rooms.all
        self._passive_write_results = {}
        self._pending_write_results = {}
        self._pending_limiter_targets = {}
        self._policy_members = {}
        self._snapshot_limiters = {}
        self._snapshot_lower = {}
        self._snapshot_current = {}
        self._snapshot_target = {}
        self._room_snapshot_tokens = []

    @property
    def passive_write_results(self):
        return self._passive_write_results

    async def run_automations(self) -> bool:
        return await self.passive_mode_control()

    async def passive_mode_control(self) -> bool:
        params = self._wiser_rest_controller._api_parameters
        policy = getattr(params, "passive_mode_policy", None)
        if policy is None:
            return await self._base_passive_mode_control()
        return await self._policy_passive_mode_control(policy)

    async def _base_passive_mode_control(self, channels=None, skip=None,
                                         only_limiter=False, report=False,
                                         report_limiter=False, contain_limiter=False) -> bool:
        hub_updated: bool = False
        passive_mode_increment = (
            self._wiser_rest_controller._api_parameters.passive_mode_increment
        )
        temperature_limiter_provider = (
            self._wiser_rest_controller._api_parameters.passive_mode_temperature_limiter_provider
        )
        # iterate each heating channel
        for heating_channel in self._heating_channels if channels is None else channels:
            if (skip is not None and heating_channel.room_ids is None
                    and self._policy_members.get(heating_channel.id) is None):
                continue
            passive_rooms = []
            for room in self._rooms:
                if not (self._is_passive(room) if only_limiter else room.is_passive_mode):
                    continue
                if room.id not in heating_channel.room_ids:
                    continue
                if only_limiter and not self._limiter(room):
                    continue
                try:
                    current = (self._feature_current_temperature(room, snapshot=False) if only_limiter
                               else room.current_temperature)
                    if current is None or room.passive_lower_limit_follows_schedule:
                        continue
                except Exception:
                    if not contain_limiter or not (only_limiter or self._limiter(room)):
                        raise
                    _LOGGER.warning("Unable to evaluate Passive Mode temperature limiter "
                                    "schedule for %s", room.name, exc_info=True)
                    continue
                passive_rooms.append(room)

            # If no passive mode rooms
            if not passive_rooms:
                _LOGGER.debug("No passive rooms exist")
                continue

            active_heating_rooms = [] if only_limiter else [
                room
                for room in self._rooms
                if room.id in heating_channel.room_ids
                and (not room.is_passive_mode)
                and room.percentage_demand > 0
            ]

            _LOGGER.debug(
                f"Heating Channel {heating_channel.id}, Passive Rooms {[room.name for room in passive_rooms]}, Active Rooms {[room.name for room in active_heating_rooms]}"
            )

            # If any active rooms are heating
            if active_heating_rooms:
                for room in passive_rooms:
                    # If room is boosted do not override
                    if not room.is_boosted:
                        temperature_limited = False
                        if temperature_limiter_provider is not None:
                            try:
                                temperature_limited = self._limiter(room)
                            except Exception:
                                _LOGGER.warning(
                                    "Ignoring invalid Passive Mode temperature "
                                    "limiter for %s",
                                    room.name,
                                    exc_info=True,
                                )

                        if (only_limiter and not temperature_limited) or (
                            skip is not None and skip(room, temperature_limited)
                        ):
                            continue
                        if temperature_limited:
                            # External Temperature Limiter rooms keep Wiser heat
                            # demand at the lower threshold. Their assigned valve
                            # is controlled independently by the integration.
                            if contain_limiter:
                                target_temp = self._limiter_base_lower(room)
                                if target_temp is None:
                                    continue
                            else:
                                target_temp = room.passive_mode_lower_temp
                        else:
                            # Preserve the original native Passive Mode behaviour:
                            # modulate the room valve while another room is heating.
                            target_temp = min(
                                round(
                                    (
                                        room.current_temperature
                                        + passive_mode_increment
                                    )
                                    * 2
                                )
                                / 2,
                                room.passive_mode_upper_temp,
                            )

                        if not (contain_limiter and temperature_limited) and (
                            target_temp < room.passive_mode_lower_temp
                        ):
                            target_temp = room.passive_mode_lower_temp

                        if target_temp != room.current_target_temperature:
                            _LOGGER.debug(
                                f"Setting {room.name} to {target_temp}C caused by active rooms on heating channel {heating_channel.id}"
                            )
                            if report or (report_limiter and room.id in self._pending_write_results
                                          and temperature_limited):
                                await self._write_base_room(room, target_temp, temperature_limited)
                            else:
                                await room.set_target_temperature(target_temp)
                            hub_updated = True
            else:
                # Stop any passive rooms heating by setting to min temp
                for room in passive_rooms:
                    if only_limiter:
                        if skip is not None and skip(room, True):
                            continue
                    elif skip is not None and skip(room, False):
                        if not self._limiter(room) or skip(room, True):
                            continue
                    limiter = only_limiter or (contain_limiter and self._limiter(room))
                    if limiter:
                        target_temp = self._limiter_base_lower(room)
                        if target_temp is None:
                            continue
                        if not (room.current_target_temperature != target_temp) or room.is_boosted:
                            continue
                    else:
                        target_temp = room.passive_mode_lower_temp
                        if not (room.current_target_temperature != target_temp) or room.is_boosted:
                            continue
                    _LOGGER.debug(
                        f"Setting {room.name} to {target_temp}C caused by no active rooms on heating channel {heating_channel.id}"
                    )
                    if report or (report_limiter and room.id in self._pending_write_results
                                  and self._limiter(room)):
                        await self._write_base_room(room, target_temp, limiter or report_limiter)
                    else:
                        await room.set_target_temperature(target_temp)
                    hub_updated = True

        return hub_updated

    def _limiter_base_lower(self, room):
        try:
            if room.id in self._snapshot_lower:
                fact = self._snapshot_lower[room.id]
                if fact.valid is False:
                    if not callable(getattr(type(room), "passive_mode_bounds", None)):
                        raise ValueError("Invalid Passive Mode temperature limiter lower limit")
                    evidence = passive_room_evidence(room)
                    limiter = evidence["limiter"] if evidence is not None else None
                    upper = room._passive_upper_fact(limiter, skip_provider=True)
                    if upper.valid is False:
                        raise ValueError("Invalid Passive Mode temperature limiter upper limit")
                lower = fact.value
                if fact.valid is False:
                    lower = room.passive_mode_lower_temp
            else:
                lower = room.passive_mode_lower_temp
            if not self._valid_target(lower):
                raise ValueError("Invalid Passive Mode temperature limiter lower limit")
            return lower
        except Exception:
            _LOGGER.warning("Unable to evaluate Passive Mode temperature limiter lower "
                            "limit for %s", room.name, exc_info=True)
            return None

    def _limiter(self, room) -> bool:
        if room.id in self._snapshot_limiters:
            return self._snapshot_limiters[room.id].value is True
        evidence = passive_room_evidence(room)
        if evidence is not None and evidence.get("limiter_read"):
            return evidence["limiter"].value is True
        provider = getattr(
            self._wiser_rest_controller._api_parameters,
            "passive_mode_temperature_limiter_provider", None,
        )
        if provider is not None:
            try:
                value = provider(room)
                if isinstance(value, PassiveFact):
                    value = value.value is True and value.valid is not False and value.confirmed is not False
                else:
                    value = bool(value)
                if evidence is not None:
                    evidence.update(limiter=PassiveFact(value, False), limiter_read=True)
                return value
            except Exception:
                _LOGGER.warning(
                    "Ignoring invalid Passive Mode temperature limiter for %s",
                    room.name, exc_info=True,
                )
        return False

    def _passive_rooms(self, channel):
        member_ids = self._policy_members.get(channel.id)
        if member_ids is None:
            return []
        rooms = []
        for room in self._rooms:
            try:
                if room.id in member_ids and room.is_passive_mode:
                    if (not getattr(room, "passive_lower_limit_follows_schedule", False)
                            or self._limiter(room)):
                        rooms.append(room)
            except Exception:
                _LOGGER.warning("Unable to evaluate passive room %s",
                                getattr(room, "id", None), exc_info=True)
                if self._limiter(room):
                    rooms.append(room)
        return rooms

    async def _policy_passive_mode_control(self, policy) -> bool:
        self._room_snapshot_tokens = []
        try:
            return await self._evaluate_policy(policy)
        finally:
            for token in reversed(self._room_snapshot_tokens):
                _room_evidence.reset(token)

    async def _evaluate_policy(self, policy) -> bool:
        params = self._wiser_rest_controller._api_parameters
        self._pending_write_results = {}
        self._pending_limiter_targets = {}
        self._snapshot_limiters = {}
        self._snapshot_lower = {}
        self._snapshot_current = {}
        self._snapshot_target = {}
        pre_read = getattr(self._wiser_rest_controller, "_passive_policy_channels", None)
        if isinstance(pre_read, _PassivePolicyChannels):
            if pre_read.policy is policy:
                opted = pre_read.ids
            else:
                _LOGGER.warning("Passive policy changed after the hub read")
                opted = None
        else:
            try:
                opted = opted_in_channels(policy)
            except Exception:
                _LOGGER.warning("Unable to read passive policy channels", exc_info=True)
                opted = None
        if isinstance(pre_read, _PassivePolicyChannels):
            self._wiser_rest_controller._passive_policy_channels = None

        hub_type = getattr(self._wiser_rest_controller, "_passive_hub_type", None)
        snapshot = build_passive_snapshot(
            self._heating_channels, self._rooms,
            hub_type if isinstance(hub_type, PassiveFact) else None,
            getattr(params, "passive_mode_temperature_limiter_provider", None),
            self._wiser_rest_controller,
            limiter_channels=opted if opted is not None else (),
        )
        self._policy_members = {
            channel_id: channel.room_ids.value
            for channel_id, channel in snapshot.channels.items()
        }
        members = _limiter_room_ids(snapshot.channels, opted, self._rooms) or set()
        for room in self._rooms:
            if room.id in snapshot.rooms and callable(getattr(type(room), "passive_mode_bounds", None)):
                facts = snapshot.rooms[room.id]
                evidence = {"limiter": facts.limiter, "limiter_read": room.id in members}
                if room.id in members:
                    evidence.update(lower=facts.lower, upper=facts.upper)
                self._room_snapshot_tokens.append(set_passive_room_evidence(room, evidence))
                if room.id in members:
                    self._snapshot_limiters[room.id] = facts.limiter
                    self._snapshot_lower[room.id] = facts.lower
                    self._snapshot_current[room.id] = facts.current_temperature
                    self._snapshot_target[room.id] = facts.current_target_temperature
        if opted is None and pre_read is not None and pre_read.policy is not policy:
            await self._report_results(policy)
            return False
        decisions = {}
        try:
            if opted is not None or pre_read is None or pre_read.policy is policy:
                decisions = policy.decide(snapshot)
                if isawaitable(decisions):
                    decisions = await decisions
                if not isinstance(decisions, Mapping):
                    raise ValueError("Passive policy must return channel decisions")
        except BaseException as ex:
            if not isinstance(ex, Exception):
                await self._report_results(policy)
                raise
            _LOGGER.warning("Passive policy evaluation failed", exc_info=True)
            decisions = {}
        if opted is None:
            await self._report_results(policy)
            return False
        if not opted:
            try:
                return await self._base_passive_mode_control()
            finally:
                await self._report_results(policy)

        normalized = {}
        veto = set()
        explicit_veto = set()
        room_outcomes = {}
        for channel_id in opted:
            try:
                decision = normalize_decision(decisions.get(channel_id))
            except Exception:
                _LOGGER.warning("Unable to read passive decision for channel %s",
                                channel_id, exc_info=True)
                decision = None
            if decision is None:
                _LOGGER.warning(
                    "Passive policy returned no valid decision for channel %s",
                    channel_id,
                )
            else:
                normalized[channel_id] = decision
                explicit_veto.update(decision.leave_rooms)
            if channel_id in snapshot.channels:
                for room_id in self._policy_members.get(channel_id) or ():
                    if not any(room.id == room_id and self._is_passive(room)
                               for room in self._rooms):
                        continue
                    room_outcomes.setdefault(room_id, []).append(
                        decision.outcome if decision is not None else PassiveOutcome.NO_WRITE
                    )
        for room_id, outcomes in room_outcomes.items():
            if PassiveOutcome.NO_WRITE in outcomes:
                veto.add(room_id)
        veto.update(explicit_veto)
        for room_id in veto:
            self._pending_write_results[room_id] = PassiveWriteOutcome.NOT_SENT

        for channel in self._heating_channels:
            if channel.id in opted:
                for room in self._passive_rooms(channel):
                    self._pending_write_results.setdefault(room.id, PassiveWriteOutcome.NOT_SENT)

        def skip_base(room, limiter):
            return (room.id in explicit_veto or
                    (not limiter and (room.id in veto or any(
                        outcome in (PassiveOutcome.MINIMUM_ONLY, PassiveOutcome.UPLIFT)
                        for outcome in room_outcomes.get(room.id, ())
                    ))))

        updated = False
        failed = set()
        written = set()
        try:
            # Feature drops precede every legacy/base channel.
            for channel in self._heating_channels:
                if channel.id not in normalized:
                    continue
                decision = normalized[channel.id]
                if decision.outcome == PassiveOutcome.MINIMUM_ONLY:
                    for room in self._passive_rooms(channel):
                        if room.id in veto or room.id in written:
                            continue
                        if self._limiter(room):
                            continue
                        target = self._room_target(room, "minimum")
                        if target is None:
                            written.add(room.id)
                            continue
                        updated = await self._write_policy_room(
                            room, target, failed, channel.id
                        ) or updated
                        written.add(room.id)

            # Legacy/base channels retain base's channel and room order.
            for channel in self._heating_channels:
                decision = normalized.get(channel.id)
                if channel.id not in opted or (
                    decision is not None and decision.outcome == PassiveOutcome.BASE
                ):
                    base = await self._base_passive_mode_control(
                        (channel,), skip_base, report=channel.id in opted,
                        report_limiter=channel.id not in opted and bool(opted),
                        contain_limiter=channel.id in opted,
                    )
                    updated = base or updated
                elif self._policy_members.get(channel.id) is not None:
                    base = await self._base_passive_mode_control(
                        (channel,), skip_base, only_limiter=True, report=True,
                        contain_limiter=True,
                    )
                    updated = base or updated

            # Uplifts happen after all base writes; failure blocks only their channel.
            for channel in self._heating_channels:
                decision = normalized.get(channel.id)
                if decision is None or decision.outcome != PassiveOutcome.UPLIFT:
                    continue
                if channel.id in failed:
                    continue
                for room in self._passive_rooms(channel):
                    if (room.id in veto or room.id in written or self._limiter(room)
                            or PassiveOutcome.MINIMUM_ONLY in room_outcomes.get(room.id, ())):
                        continue
                    target = self._room_target(room, "uplift")
                    if target is None:
                        continue
                    updated = await self._write_policy_room(
                        room, target, failed, channel.id
                    ) or updated
                    written.add(room.id)
                    if channel.id in failed:
                        break
        finally:
            await self._report_results(policy)
        return updated

    @staticmethod
    def _is_passive(room):
        try:
            return room.is_passive_mode
        except Exception:
            return False

    def _feature_current_temperature(self, room, snapshot=True):
        if snapshot and room.id in self._snapshot_current:
            fact = self._snapshot_current[room.id]
            return fact.value if fact.reported else None
        try:
            return room.current_temperature
        except Exception:
            _LOGGER.warning("Unable to read passive current temperature for room %s",
                            room.id, exc_info=True)
            return None

    def _uplift_target(self, room):
        current = self._feature_current_temperature(room)
        if current is not None and not self._valid_target(current):
            _LOGGER.warning("Invalid passive current temperature for room %s", room.id)
        if current is None or not self._valid_target(current):
            return room.passive_mode_lower_temp
        increment = self._wiser_rest_controller._api_parameters.passive_mode_increment
        target = min(round((current + increment) * 2) / 2,
                     room.passive_mode_upper_temp)
        return max(target, room.passive_mode_lower_temp)

    def _room_target(self, room, kind):
        try:
            if room.is_boosted:
                return None
            if room.id in self._snapshot_lower:
                lower = self._snapshot_lower[room.id]
                bounds = passive_room_evidence(room)
                upper = bounds["upper"] if bounds is not None else None
                if lower.valid is False or (upper is not None and upper.valid is False):
                    return None
            lower = room.passive_mode_lower_temp
            upper = room.passive_mode_upper_temp
            if not self._valid_target(lower) or not self._valid_target(upper):
                raise ValueError("Invalid passive temperature bounds")
            target = lower if kind == "minimum" or lower > upper else self._uplift_target(room)
            if not self._valid_target(target):
                raise ValueError("Invalid passive target")
            if room.id in self._snapshot_target:
                fact = self._snapshot_target[room.id]
                previous = fact.value if fact.reported else None
            else:
                previous = room.current_target_temperature
            if previous is not None and not self._valid_target(previous):
                raise ValueError("Invalid passive target temperature")
            return target if previous != target else None
        except Exception:
            _LOGGER.warning("Unable to evaluate passive target for room %s",
                            getattr(room, "id", None), exc_info=True)
            return None

    @staticmethod
    def _valid_target(target):
        return (isinstance(target, (int, float)) and not isinstance(target, bool)
                and isfinite(target))

    async def _write_base_room(self, room, target, limiter=False):
        attempts = []
        token = _write_attempts.set(attempts)
        try:
            result = await room.set_target_temperature(target)
            outcome = (passive_write_outcome(attempts) if attempts else
                       PassiveWriteOutcome.ACCEPTED if result else PassiveWriteOutcome.UNKNOWN)
        except BaseException as ex:
            if not isinstance(ex, Exception) or not attempts:
                attempts.append(self._exception_outcome(ex))
            outcome = passive_write_outcome(attempts)
            self._record_base_outcome(room, target, outcome, limiter)
            raise
        else:
            self._record_base_outcome(room, target, outcome, limiter)
        finally:
            _write_attempts.reset(token)

    def _record_base_outcome(self, room, target, outcome, limiter):
        if limiter:
            previous = self._pending_write_results.get(room.id)
            if (self._pending_limiter_targets.get(room.id) == target
                    and previous not in (None, PassiveWriteOutcome.NOT_SENT)):
                outcome = passive_write_outcome([previous, outcome])
            self._pending_limiter_targets[room.id] = target
        self._pending_write_results[room.id] = outcome

    @staticmethod
    def _exception_outcome(ex):
        refusal = ex
        if isinstance(refusal, WiserHubConnectionError) and refusal.args:
            refusal = refusal.args[0]
        if (isinstance(refusal, (WiserHubRESTError, WiserHubAuthenticationError))
                and not isinstance(refusal, _WiserHubInvalidResponse)
                and not getattr(refusal, "passive_uncertain", False)):
            return PassiveWriteOutcome.REFUSED
        return PassiveWriteOutcome.UNKNOWN

    async def _write_policy_room(self, room, target, failed, channel_id,
                                 cancel_uplifts=True):
        policy = getattr(self._wiser_rest_controller._api_parameters, "passive_mode_policy", None)
        sending = getattr(policy, "sending", None)
        if sending is not None:
            async with sending(room.id, target) as allowed:
                if not allowed:
                    self._pending_write_results[room.id] = PassiveWriteOutcome.NOT_SENT
                    return False
                return await self._send_policy_room(room, target, failed, channel_id, cancel_uplifts)
        return await self._send_policy_room(room, target, failed, channel_id, cancel_uplifts)

    async def _send_policy_room(self, room, target, failed, channel_id, cancel_uplifts):
        attempts = []
        token = _write_attempts.set(attempts)
        try:
            result = await room.set_target_temperature(target)
            if attempts:
                outcome = passive_write_outcome(attempts)
            else:
                outcome = PassiveWriteOutcome.ACCEPTED if result else PassiveWriteOutcome.UNKNOWN
        except BaseException as ex:
            if not attempts or not isinstance(ex, Exception):
                attempts.append(self._exception_outcome(ex))
            outcome = passive_write_outcome(attempts)
            if not isinstance(ex, Exception):
                self._pending_write_results[room.id] = outcome
                raise
            _LOGGER.warning("Passive policy write for room %s failed: %s", room.id, ex)
        finally:
            _write_attempts.reset(token)
        self._pending_write_results[room.id] = outcome
        if outcome != PassiveWriteOutcome.ACCEPTED and cancel_uplifts:
            failed.add(channel_id)
        return outcome in (PassiveWriteOutcome.ACCEPTED, PassiveWriteOutcome.UNKNOWN)

    async def _report_results(self, policy):
        self._passive_write_results = self._pending_write_results
        self._wiser_rest_controller._api_parameters._passive_mode_write_results = (
            self._passive_write_results
        )
        reporter = getattr(policy, "report_write_results", None)
        if reporter is None:
            reporter = getattr(policy, "write_results", None)
        if reporter is not None:
            try:
                result = reporter(dict(self._passive_write_results))
                if isawaitable(result):
                    await result
            except Exception:
                _LOGGER.warning("Passive policy result reporter failed", exc_info=True)
