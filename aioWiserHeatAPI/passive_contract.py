"""Public, opt-in contract for passive heating decisions."""

from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
import asyncio
import logging
from math import isfinite
from typing import Any, Mapping, Protocol


_LOGGER = logging.getLogger(__name__)
PASSIVE_CONTRACT_VERSION = 1
CONTRACT_VERSION = PASSIVE_CONTRACT_VERSION
PASSIVE_POLICY_CONTRACT_VERSION = PASSIVE_CONTRACT_VERSION
PASSIVE_POLICY_VERSION = PASSIVE_CONTRACT_VERSION


class PassiveOutcome(StrEnum):
    """What the policy permits on one opted-in channel."""

    BASE = "base"
    NO_WRITE = "no_write"
    MINIMUM_ONLY = "minimum_only"
    UPLIFT = "uplift"


class PassiveWriteOutcome(StrEnum):
    """What happened to one passive target."""

    ACCEPTED = "accepted"
    REFUSED = "refused"
    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"


PassivePolicyOutcome = PassiveOutcome
PassiveWriteStatus = PassiveWriteOutcome


@dataclass(frozen=True)
class PassiveFact:
    """A value, its provenance and, for bounds, validity and applicability."""

    value: Any = None
    reported: bool = False
    source: str | None = None
    confirmed: bool | None = None
    valid: bool | None = None
    _invalid_provider: bool = field(default=False, repr=False, compare=False)


@dataclass(frozen=True)
class PassiveRoomSnapshot:
    """Room inputs used by a passive policy."""

    id: int
    configured_passive: PassiveFact
    passive_mode: PassiveFact
    current_temperature: PassiveFact
    current_target_temperature: PassiveFact
    percentage_demand: PassiveFact
    output: PassiveFact
    boosted: PassiveFact
    mode: PassiveFact
    away: PassiveFact
    lower: PassiveFact
    upper: PassiveFact
    limiter: PassiveFact
    minimum_source: PassiveFact = field(default_factory=PassiveFact)
    override_type: PassiveFact = field(default_factory=PassiveFact)

    @property
    def control_output_state(self) -> PassiveFact:
        return self.output

    @property
    def minimum_source_confirmed(self) -> bool:
        return self.minimum_source.confirmed is True


@dataclass(frozen=True)
class PassiveChannelSnapshot:
    """Channel inputs used by a passive policy."""

    id: int
    room_ids: PassiveFact
    relay_feedback: PassiveFact
    demand_inhibited: PassiveFact
    percentage_demand: PassiveFact


@dataclass(frozen=True)
class PassiveSnapshot:
    """One fresh hub read; missing/defaulted values stay distinguishable."""

    channels: Mapping[int, PassiveChannelSnapshot]
    rooms: Mapping[int, PassiveRoomSnapshot]
    hub_type: PassiveFact = field(default_factory=PassiveFact)
    hub_passive_mode: PassiveFact = field(default_factory=PassiveFact)
    passive_configuration_loaded: PassiveFact = field(default_factory=PassiveFact)
    fresh: bool = True

    @property
    def passive_mode(self) -> PassiveFact:
        return self.hub_passive_mode

    @property
    def passive_config_loaded(self) -> PassiveFact:
        return self.passive_configuration_loaded


@dataclass(frozen=True)
class PassiveDecision:
    """A channel outcome and optional room IDs to leave alone everywhere."""

    outcome: PassiveOutcome
    leave_rooms: tuple[int, ...] = ()


PassivePolicyDecision = PassiveDecision
PassivePolicySnapshot = PassiveSnapshot


class PassivePolicy(Protocol):
    """Opt-in list is read before the hub read; decide is awaited once after it."""

    opted_in_channels: Any

    async def decide(self, snapshot: PassiveSnapshot) -> Mapping[int, PassiveDecision]:
        """Return one decision per opted-in channel; missing is fail closed."""
        ...

    def report_write_results(self, results: Mapping[int, PassiveWriteOutcome]) -> None:
        """Optional observer of the room-by-room results for this pass."""
        ...

    def sending(self, room_id: int, target: float):
        """Optional async context manager; false vetoes this policy write."""
        ...


def opted_in_channels(policy: PassivePolicy | None) -> tuple[int, ...]:
    """Read the policy's declared channels before the hub read."""
    if policy is None:
        return ()
    names = getattr(policy, "opted_in_channels")
    names = names() if callable(names) else names
    if names is None or isinstance(names, (str, bytes, Mapping)):
        raise ValueError("Passive policy channels must be an iterable of integer IDs")
    ids = tuple(names)
    if any(type(channel_id) is not int for channel_id in ids):
        raise ValueError("Passive policy channel IDs must be integers")
    return tuple(dict.fromkeys(ids))


@dataclass(frozen=True)
class _PassivePolicyChannels:
    policy: PassivePolicy
    ids: tuple[int, ...] | None


def _fact(owner: Any, attribute: str, keys: tuple[str, ...] = (),
          default: Any = None) -> PassiveFact:
    data = getattr(owner, "_data", None)
    if isinstance(data, Mapping) and keys:
        for key in keys:
            if key in data:
                value = data[key]
                return PassiveFact(value, value is not None)
        return PassiveFact()
    try:
        value = getattr(owner, attribute, default)
    except Exception:
        _LOGGER.warning("Unable to read passive fact %s for %s",
                        attribute, getattr(owner, "id", None), exc_info=True)
        return PassiveFact()
    return PassiveFact(value, False)


def _configured_passive(room: Any) -> PassiveFact:
    available = getattr(room, "_room_configuration_available", None)
    if callable(available) and not available():
        return PassiveFact(None, False, valid=False)
    try:
        config = getattr(room, "_extra_config", None)
    except Exception:
        _LOGGER.warning("Unable to read passive configuration for %s",
                        getattr(room, "id", None), exc_info=True)
        return PassiveFact()
    if isinstance(config, Mapping) and "passive_mode" in config:
        value = config["passive_mode"]
        if value is None:
            return PassiveFact()
        return PassiveFact(value not in (False, "Disabled"), True)
    return _fact(room, "passive_mode_enabled")


def _origin(room: Any) -> PassiveFact:
    data = getattr(room, "_data", None)
    if not isinstance(data, Mapping):
        return PassiveFact()
    for key in ("SetpointOrigin", "SetPointOrigin"):
        if key in data:
            value = data[key]
            if isinstance(value, str) and value.strip() and value.casefold() != "unknown":
                return PassiveFact(value, True)
            return PassiveFact()
    return PassiveFact()


def _away(room: Any) -> PassiveFact:
    origin = _origin(room)
    if not origin.reported:
        return origin if isinstance(getattr(room, "_data", None), Mapping) else _fact(
            room, "is_away_mode"
        )
    return PassiveFact("Away" in origin.value, True)


def _boosted(room: Any) -> PassiveFact:
    origin = _origin(room)
    if not origin.reported:
        return origin if isinstance(getattr(room, "_data", None), Mapping) else _fact(
            room, "is_boosted"
        )
    return PassiveFact("Boost" in origin.value, True)


def _temperature(room: Any, attribute: str, key: str) -> PassiveFact:
    fact = _fact(room, attribute, (key,))
    if not fact.reported:
        return fact
    if fact.value is None:
        return fact
    if isinstance(fact.value, (int, float)) and not isinstance(fact.value, bool):
        from .helpers.temp import _WiserTemperatureFunctions

        try:
            if not isfinite(fact.value):
                raise ValueError("Non-finite temperature")
            converted = _WiserTemperatureFunctions._from_wiser_temp(
                fact.value, "current" if key == "CalculatedTemperature" else "heating"
            )
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("Invalid passive temperature %s for %s",
                            key, getattr(room, "id", None), exc_info=True)
            return PassiveFact()
        return PassiveFact(converted, True) if converted is not None else PassiveFact()
    return fact


def _bound(value: Any, *, reported=False, source=None, confirmed=None) -> PassiveFact:
    try:
        valid = (isinstance(value, (int, float)) and not isinstance(value, bool)
                 and isfinite(value))
    except OverflowError:
        valid = False
    return PassiveFact(value, reported, source, confirmed, valid)


def _provider_bound(value: Any, *, snapshot=False, away=None) -> PassiveFact:
    if isinstance(value, PassiveFact):
        source = value.source
        if source == "away" and away is False:
            source = "unknown"
        if not snapshot:
            if value.value is None or value.valid is False or not _bound(value.value).valid:
                return PassiveFact(value.value, False, source, False, False)
            return (value if source == value.source else
                    PassiveFact(value.value, value.reported, source, False, value.valid))
        source = source if source in (
            "schedule", "ha_user_range", "static", "default", "away"
        ) else "unknown"
        if value.value is None or not _bound(value.value).valid or value.valid is False:
            return PassiveFact(value.value, value.reported and value.value is not None,
                               source, False, False, _invalid_provider=True)
        return _bound(value.value, reported=value.reported, source=source,
                      confirmed=value.confirmed is True and value.reported is True
                      and source != "unknown")
    if value is None:
        return PassiveFact()
    if isinstance(value, bool):
        return PassiveFact(value, True, "unknown", False, False)
    if snapshot and (not isinstance(value, (int, float, str)) or isinstance(value, bool)):
        return PassiveFact(value, True, "unknown", False, False)
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError):
        if snapshot:
            return PassiveFact(value, True, "unknown", False, False)
        raise
    if not _bound(converted).valid and snapshot:
        return PassiveFact(value, True, "unknown", False, False)
    return _bound(converted, reported=True, source="unknown", confirmed=False)


def _minimum_source(lower: PassiveFact) -> PassiveFact:
    if lower.source is None:
        return PassiveFact()
    reported = (lower.confirmed is True if lower.source == "away" else
                lower.reported if lower.source != "unknown" else False)
    return PassiveFact(lower.source, reported,
                       lower.source, lower.confirmed)


def _configuration_loaded(controller: Any) -> PassiveFact:
    state = getattr(controller, "_passive_configuration_loaded", None)
    if isinstance(state, PassiveFact) and state.reported:
        return state
    config = getattr(controller, "_extra_config", None)
    loaded = getattr(config, "loaded", None)
    if type(loaded) is bool:
        return PassiveFact(loaded, True)
    return PassiveFact(False, False)


def _hub_passive_mode(controller: Any, rooms: Any) -> PassiveFact:
    for room in rooms:
        enabled = getattr(room, "_enable_automations", None)
        if type(enabled) is bool:
            return PassiveFact(enabled, True)
    info = getattr(controller, "_wiser_connection_info", None)
    enabled = getattr(info, "enable_automations", None)
    if type(enabled) is bool:
        return PassiveFact(enabled, True)
    return PassiveFact()


def _room_ids(channel: Any) -> PassiveFact:
    fact = _fact(channel, "room_ids", ("RoomIds",))
    if fact.value is None:
        return PassiveFact()
    try:
        if isinstance(fact.value, (str, bytes, Mapping)):
            raise ValueError("RoomIds must be a sequence of integer IDs")
        ids = tuple(fact.value)
        if any(type(room_id) is not int for room_id in ids):
            raise ValueError("RoomIds must contain only integer IDs")
    except (TypeError, ValueError):
        _LOGGER.warning("Invalid passive RoomIds for channel %s",
                        getattr(channel, "id", None), exc_info=True)
        return PassiveFact()
    return PassiveFact(ids, fact.reported)


def _limiter_room_ids(channels: Any, limiter_channels: tuple[int, ...] | None,
                      rooms: Any) -> set[int] | None:
    if limiter_channels is None:
        return None
    if not limiter_channels:
        return set()
    if any(channel_id not in channels or channels[channel_id].room_ids.value is None
           for channel_id in limiter_channels):
        return {room.id for room in rooms
                if not (fact := _configured_passive(room)).reported or fact.value is not False}
    members = {room_id for channel_id in limiter_channels
               for room_id in channels[channel_id].room_ids.value}
    listed = {room_id for channel in channels.values() for room_id in channel.room_ids.value or ()}
    return members | {room.id for room in rooms if room.id not in listed
                      and (not (fact := _configured_passive(room)).reported
                           or fact.value is not False)}


def build_passive_snapshot(channels: Any, rooms: Any,
                           hub_type: PassiveFact | None = None,
                           limiter_provider=None, controller: Any = None,
                           limiter_channels: tuple[int, ...] | None = None) -> PassiveSnapshot:
    """Expose raw provenance without letting API defaults become reported facts."""
    rooms = tuple(rooms)
    if controller is None and rooms:
        controller = getattr(rooms[0], "_wiser_rest_controller", None)
    if hub_type is None:
        state = getattr(controller, "_passive_hub_type", None)
        if isinstance(state, PassiveFact):
            hub_type = state
    if limiter_provider is None:
        params = getattr(controller, "_api_parameters", None)
        limiter_provider = getattr(params, "passive_mode_temperature_limiter_provider", None)
    channel_snapshots = {}
    for channel in channels:
        channel_id = channel.id
        channel_snapshots[channel_id] = PassiveChannelSnapshot(
            channel_id, _room_ids(channel),
            _fact(channel, "heating_relay_status", ("HeatingRelayState",)),
            _fact(channel, "is_smart_valve_preventing_demand",
                  ("IsSmartValvePreventingDemand",)),
            _fact(channel, "percentage_demand", ("PercentageDemand",)),
        )
    limiter_members = _limiter_room_ids(channel_snapshots, limiter_channels, rooms)
    room_snapshots = {}
    for room in rooms:
        if limiter_provider is not None and (limiter_members is None or room.id in limiter_members):
            try:
                value = limiter_provider(room)
                if isinstance(value, PassiveFact):
                    limiter = (PassiveFact(value.value, False) if type(value.value) is bool
                               and value.valid is not False and value.confirmed is not False
                               else PassiveFact())
                else:
                    limiter = PassiveFact(bool(value), False) if value is not None else PassiveFact()
            except Exception:
                _LOGGER.warning("Unable to read passive temperature limiter for %s",
                                getattr(room, "id", None), exc_info=True)
                limiter = PassiveFact()
        else:
            limiter = _fact(room, "limiter")
        bounds = getattr(type(room), "passive_mode_bounds", None)
        if callable(bounds):
            try:
                if (limiter_members is not None and room.id not in limiter_members
                        and callable(getattr(type(room), "_passive_upper_fact", None))):
                    lower, upper = bounds(room, limiter, skip_providers=True)
                else:
                    lower, upper = bounds(room, limiter)
            except Exception:
                _LOGGER.warning("Unable to read passive bounds for %s",
                                getattr(room, "id", None), exc_info=True)
                lower, upper = PassiveFact(valid=False), PassiveFact(valid=False)
        else:
            lower = _bound_fact(room, "passive_mode_lower_temp")
            upper = _bound_fact(room, "passive_mode_upper_temp")
        room_snapshots[room.id] = PassiveRoomSnapshot(
            room.id, _configured_passive(room),
            _fact(room, "is_passive_mode"),
            _temperature(room, "current_temperature", "CalculatedTemperature"),
            _temperature(room, "current_target_temperature", "DisplayedSetPoint"),
            _fact(room, "percentage_demand", ("PercentageDemand",)),
            _fact(room, "control_output_state", ("ControlOutputState",)),
            _boosted(room),
            _fact(room, "mode", ("Mode",)),
            _away(room),
            lower, upper, limiter, _minimum_source(lower),
            _fact(room, "override_type", ("OverrideType",)),
        )
    return PassiveSnapshot(channel_snapshots, room_snapshots, hub_type or PassiveFact(),
                           _hub_passive_mode(controller, rooms),
                           _configuration_loaded(controller),
                           getattr(controller, "_passive_snapshot_fresh", True))


def _bound_fact(room: Any, attribute: str) -> PassiveFact:
    fact = _fact(room, attribute)
    return _bound(fact.value, reported=fact.reported)


def normalize_decision(decision: Any) -> PassiveDecision | None:
    """Accept the published decision type or a plain outcome value."""
    if isinstance(decision, PassiveDecision):
        outcome = decision.outcome
        rooms = decision.leave_rooms
    elif isinstance(decision, (str, PassiveOutcome)):
        outcome = decision
        rooms = ()
    elif isinstance(decision, Mapping):
        outcome = decision.get("outcome")
        rooms = decision.get("leave_rooms", decision.get("leave_room_ids",
                            decision.get("rooms_to_leave_alone", ())))
    else:
        return None
    try:
        outcome = PassiveOutcome(outcome)
        if not isinstance(rooms, (tuple, list, set, frozenset)):
            return None
        if any(type(room_id) is not int for room_id in rooms):
            return None
    except (TypeError, ValueError):
        return None
    return PassiveDecision(outcome, tuple(rooms))

_write_attempts: ContextVar[list[PassiveWriteOutcome] | None] = ContextVar(
    "wiser_passive_write_attempts", default=None
)
_room_evidence: ContextVar[dict[int, Any] | None] = ContextVar(
    "wiser_passive_room_evidence", default=None
)


def passive_room_evidence(room):
    """Only the task building a policy pass may consume its temporary room facts."""
    evidence = _room_evidence.get()
    if evidence is None:
        return None
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    entry = evidence.get(id(room))
    return entry[1] if entry is not None and entry[0] is task else None


def set_passive_room_evidence(room, evidence):
    """Replace task-local room evidence and return the previous mapping token."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    previous = _room_evidence.get()
    mapping = dict(previous) if previous is not None else {}
    mapping[id(room)] = (task, evidence)
    return _room_evidence.set(mapping)


def record_passive_write_attempt(outcome: PassiveWriteOutcome) -> None:
    """Record an attempt only while a policy-managed room write is in flight."""
    attempts = _write_attempts.get()
    if attempts is not None:
        attempts.append(outcome)


def passive_write_outcome(attempts: list[PassiveWriteOutcome]) -> PassiveWriteOutcome:
    """Refusals cannot overwrite an answer or uncertainty; the last of those wins."""
    outcome = None
    for attempt in attempts:
        if attempt in (PassiveWriteOutcome.ACCEPTED, PassiveWriteOutcome.UNKNOWN):
            outcome = attempt
        elif attempt == PassiveWriteOutcome.REFUSED and outcome is None:
            outcome = attempt
    return outcome if outcome is not None else PassiveWriteOutcome.UNKNOWN
