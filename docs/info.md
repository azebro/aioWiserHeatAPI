# Drayton Wiser HeatHub API Python Library

This library implements the local REST API for the Drayton Wiser Heathub System.  The following services are implemented:

- Command line interface for output of hub data to files
- Hub Discovery
- Rooms
- iTRVs
- Heating Actuators (electric heating)
- Under Floor Heating Controller
- Roomstats
- Smartplugs
- Hot Water
- System
- Shutters
- Lights

## Command Line Interface

In order to help with debugging, the api adds a command line option to output the hub json data to files in your home directory.  Use this as below from a command line:

```text
wiser output [hostname/ip] [secret key] [output type]

```

Output types can be domain, network, schedule or all and will create respective json output files in your home directory in a wiser_data subdirectory.
Any sensitive data is anonomised (gps location, IPs, serial numbers etc) to allow uploading to a github issue ticket without fear of exposing sensitive information.
The cli has an option to not anonomise this sensitive data should you wish to see the raw output, by providing a -r option.

```text
wiser output -r [hostname/ip] [secret key] [output type]
```

## Hub Discovery

The library allows discovery of Wiser Heathubs on your network using zeroconf mDns browsing.  The below code is an example of how to use:

```text
from wiserHeatAPIv2.discovery import WiserDiscovery

try:
    w = WiserDiscovery()
    hubs = w.discover_hub()
    if hubs:
        for hub in hubs:
            print(f"Found hub {hub.name} with IP as {hub.ip} and Hostname as {hub.hostname}")

except Exception as ex:
    print(ex)
```

## Hub API

To create an instance of the hub and do and initial read of data form the HeatHub, see below example.

```
from wiserHeatAPIv2 import wiserhub
h = wiserhub.WiserAPI(HOST, KEY)
```

To update form the hub:

```
h.read_hub_data()
```

## Devices

The api holds a collection of all devices connected to your HeatHub.  See below for collections by device type. Collections are iterable ('all' property) and have methods to return a list of devices by criteria.  See the WiserDeviceCollection class in devices.py. They can be accessed as follows:

```
devices = h.devices.all
devices = h.devices.get_by_room_id(room_id)
devices = h.devices.get_by_parent_node_id(node_id)

device = h.devices.get_by_id(id)
device = h.devices.get_by_node_id(node_id)
device = h.devices.get_by_serial_number(serial_no)

```
## SmartValve(iTRV), RoomStat, Heating Actuator, Under Floor Heating Controller, SmartPlug, Shutter and Light Devices
The api also provides collections of each device type connected to your HeatHub.  Collections are iterable ('all' property) and have methods to return a list of devices by criteria.  See the WiserSmartValveCollection, WiserRoomStatCollection and WiserSmartPlugCollection classes in smartvalve.py, roomstat.py and smartplug.py respectively.  The collections can be accessed as follows:

```
smartvalves = h.devices.smartvalves.all
smartvalve = h.devices.smartvalves.get_by_id(id)

roomstats = h.devices.roomstats.all
roomstat = h.devices.roomstats.get_by_id(id)

actuators = h.devices.heating_actuators.all
actuator = h.devices.heating_actuators.get_by_id(id)

ufh_controllers = h.devices.ufh_controllers.all
ufh_controllers = h.devices.ufh_controllers.get_by_id(id)

smartplugs = h.devices.smartplugs.all
smartplug = h.devices.smartplugs.get_by_id(id)

shutters = h.devices.shutters.all
shutter = h.devices.shutters.get_by_id(id)

lights = h.devices.lights.all
light = h.devices.lights.get_by_id(id)
```

## Heating Channels
The api provides information on each heating channel on your HeatHub.  The varying models of HeatHub can provide 1 or 2 heating channels.  As such, this returns a collection.  See WiserHeatingCollection class in heating.py for methods to return a specific channel.  The collection can be accessed as follows:

```
heating_channels = h.heating_channels.all

heating_channel = h.heating_channels.get_by_id(id)
heating_channel = h.heating_channels.get_by_room_id(room_id)
heating_channel = h.heating_channels.get_by_room_name(room_name)
```

### Opt-in Passive Mode policy

`aioWiserHeatAPI.passive_contract` publishes `PASSIVE_CONTRACT_VERSION` (currently
`1`). Check the number before installing a policy; an older library has no
compatible contract. Set `h.api_parameters.passive_mode_policy` to an object
that exposes `opted_in_channels` (an iterable of numeric channel IDs, or a
zero-argument callable returning one) and `async decide(snapshot)`. The library
reads the opted-in IDs before the domain read, then awaits `decide` exactly once
after reading and before any passive write. The second hub read, when writes
occurred, does not call `decide` or look up opted-in IDs again. An unreadable
or invalid opt-in list is distinct from a genuine empty
list: it suppresses all passive writes for that pass and is not retried during
automation. An empty list still asks the policy once and runs base. With no
policy, legacy writes and their exceptions are unchanged.

`PassiveSnapshot` contains channel and room maps keyed by ID, `hub_type`,
`hub_passive_mode` (the API's global automation setting, not a native hub field)
and `passive_configuration_loaded`. The `passive_mode` and `passive_config_loaded`
aliases refer to the same facts. The configuration fact is `True` after a
successful load, including an ordinary sparse or newly created configuration;
it is `False` for a failed load, an existing empty file or invalid top-level
data. An existing empty file stays available for explicit repair without being
overwritten during a read. A damaged known section or room entry is not silently
repaired or treated as a confirmed room default. With no configured path it is
`False` and unreported. A never-toggled room has a default
`configured_passive=False`, unreported; an explicit disabled setting is reported
`False`. A damaged room entry (`null` or a non-object) is invalid and cannot be
updated or removed; other rooms and hot water can still save while preserving
that entry unchanged. An empty file remains available for explicit repair.
Concurrent settings updates and removals on the same hub preserve each
successful change in memory and on disk. Existing room objects see successful
settings changes immediately, including stored manual temperatures; a rejected
edit leaves the last successful settings in place.
`fresh` is `False` when a successful read lacks network data, schedules, rooms
or heating channels; old schedules and rooms are not retained, but existing
channel objects are retained where available.
An optional `sending(room_id, target)` async context manager may yield `False`
to veto a policy room write (`NOT_SENT`); base and limiter writes do not call it.

Each `PassiveFact` has `value` and `reported`: `True` means the hub or loaded
configuration supplied it; `False` means it is a library default, derived or
unavailable. `None` is not a known fact. Missing raw demand, output, relay
feedback, inhibition and temperature are `None` and unreported; explicitly
reported `0`, `Off` and `False` are distinct. An empty reported channel membership
is `()` and is distinct from absent or invalid membership. Channel data includes `room_ids`,
`relay_feedback`, `demand_inhibited` and `percentage_demand`; room data includes
configured/passive state, current and target temperatures, demand, output, boost,
mode, Away, effective bounds and raw `override_type`. The latter distinguishes
reported `"None"` (no native override) from an absent `OverrideType`; it does not
identify who set an override. Missing origin evidence leaves `away` unreported;
either `SetpointOrigin` or `SetPointOrigin` is read, with the former taking
precedence when both exist. The same origin distinguishes a reported non-boost
from absent boost evidence. Hub sensor-lost codes are missing temperatures, not
known values. The global passive flag is read from the current refresh, not
from stale connection defaults. The policy returns a mapping of opted-in channel ID to
`PassiveDecision(outcome, leave_rooms=(...))` (plain outcome strings are also
accepted):

The room's `lower` is the effective minimum from the existing room calculation.
Its `source` is `static`, `default`, `schedule`, `ha_user_range`, `away` or
`unknown`; `confirmed` says whether that source is confirmed applicable now.
`room.minimum_source` is the same source as a fact (its value is the source),
and `room.minimum_source_confirmed` is its boolean convenience property.
Static, schedule and HA user ranges require reported origin evidence to be
confirmed applicable; a default minimum also requires successfully loaded
configuration and origin evidence that Away is not active. If an upper limit
caps the minimum, it supplies the effective source, but cannot promote an
unconfirmed lower input to confirmed. An unlabelled upper provider is `unknown`
and cannot confirm a source. Invalid lower values are validated before cap
comparisons; typed invalid facts and raising providers do not become valid
defaults. Native/base paths still use their native fallback, including a native
schedule cap; a valid supplied lower below that cap is retained. A typed invalid
lower with a numeric payload falls back just like no override, without rereading
the provider. An invalid typed upper labelled `static` or `default` likewise
cannot discard a valid native lower or bypass a native schedule cap; the invalid
upper still suppresses governed writes and is never adaptive evidence. Away
Limiter refresh keeps its native Away target when the home schedule is explicitly
missing or reports a lost sensor, or when a stored home maximum is invalid. The
strict upper evidence remains invalid and is not replaced with the Away target;
the native public upper still follows the original upper calculation. Home Auto
native/base paths retain their native cap and error/no-write behavior when that
cap is unavailable; an omitted schedule key remains distinct from explicit null
and a lost sensor.
Plain `None` still means no provider override; convertible numeric
text keeps its base behavior but remains unlabelled and unconfirmed.
Lower-temperature providers may return `PassiveFact(value, reported, source,
confirmed)` to identify a schedule or HA user range and its applicability.
A plain numeric provider is still used as before, but its source is `unknown`
and unconfirmed: an API cannot infer a stored HA range is current merely because
it has a value. A typed `away` provider source is `unknown` and unconfirmed
unless the room is actually in Away; a finite value still works as an ordinary
numeric override, including when it caps the minimum. A contradictory label
cannot bypass an invalid upper or a native schedule cap, or make a Home Auto
Limiter write an override when it already follows its schedule. The native
Away minimum remains independent of a Limiter room's home upper. Bounds also
expose `valid`; a missing/invalid bound is marked
per room, and a minimum above the upper limit remains valid. The Limiter
decision and the effective bounds are reused for writes on opted-in channels,
including Home Auto follows-schedule and shared Limiter rooms; stateful
providers are not read again for those paths. The snapshot does not itself make
safe-drop or membership decisions; policies consume these facts. Fact equality
compares `value`, `reported`, `source`, `confirmed` and `valid`. Two-argument
facts remain supported and compare equal to other two-argument facts.

| `PassiveOutcome` | Meaning |
| --- | --- |
| `BASE` | Run the original Passive Mode logic for that channel. |
| `NO_WRITE` | Send no passive target on that channel this pass. |
| `MINIMUM_ONLY` | Send eligible rooms their effective minimum. |
| `UPLIFT` | Send eligible rooms the existing increment-rounded, capped target; a room without a usable current temperature gets its minimum. |

An exception or missing/invalid decision fails that opted-in channel closed; it
never falls back to base. Other channels continue as base. `leave_rooms` is a
global veto for that pass, even if another channel would write the room as base.
Known shared governed rooms also respect a restrictive opted-in decision (no
write or minimum only); an explicit room veto remains global. A nonempty
`NO_WRITE` veto does not weaken the channel-wide no-write decision. Known Limiter
rooms retain base behavior, unless explicitly vetoed: they still follow base
heating rules and write their lower limit when base would write it, even for a
non-`BASE` decision. An unreadable schedule state or invalid/unreadable lower
limit suppresses that Limiter room's write on an opted-in channel; other rooms
and channels continue. This does not suppress actual write errors or cancellation.
An absent opted-in channel or unknown/invalid membership leaves possible rooms'
Limiter status readable; a confirmed Limiter is still exempt from a policy veto
for possible rooms. A passive room omitted by every channel is also possible
when any opted-in list is present, even if a legacy list is missing; it carries
Limiter evidence without another read. A room explicitly listed on a known
disjoint legacy channel, or an empty opt-in list, does not add Limiter or
bound-provider reads, but native base still reads what it needs. A missing
legacy membership cannot produce a policy-pass base write.
When only the upper provider fails, a valid scheduled lower remains available to
native base and exempt Limiter rooms; governed facts still mark that bound
invalid. An invalid upper is never exposed as a raw numeric target to a lower
provider: that provider sees the native fallback upper. A Limiter already at
its scheduled lower remains unchanged; Away Limiter still uses its native Away
target when schedule evidence is missing.
Typed invalid upper values (including booleans) do not become numeric targets;
plain `None` still means no provider override. Unavailable configuration and
missing upper evidence cannot report a known or confirmed bound; a static
explicit `null` maximum is invalid and unreported.
Legacy writes are not reported as policy writes, except that a known Limiter room
also belonging to an opted-in channel is reported if a legacy channel writes it.
`BASE` writes on opted-in channels are reported.
Feature minimums precede base channels; feature uplifts follow them. A failed
feature write blocks remaining uplifts on that channel, not other channels.
Invalid or missing effective bounds suppress a governed room's writes; a valid
minimum above the upper limit still gives that minimum.

An optional `report_write_results(results)` method receives a mapping from room
ID to `PassiveWriteOutcome`; synchronous and asynchronous reporters are supported.
The same mapping is available as `h.api_parameters.passive_mode_write_results`
and is replaced, not partially mutated, each policy pass. `ACCEPTED` means the
hub accepted a target (including an empty successful response or JSON `null`);
`REFUSED` means every attempt got an explicit refusal; `NOT_SENT` means no target
was sent; `UNKNOWN` means no answer or a cancellation occurred unless a later
attempt was accepted. For a shared Limiter room, repeated sends of the same
target in a pass are combined: a later explicit refusal does not overwrite an
earlier acceptance or uncertainty, but a lost answer or cancellation after an
acceptance is `UNKNOWN` unless a later send succeeds. Different targets, rooms
and passes are not combined. Malformed HTTP or JSON and ambiguous server errors
are not explicit refusals. An unchanged target or an explicit veto is `NOT_SENT`; an
ordinary legacy base write is likewise `NOT_SENT` when that room also appears in
the policy results. A refusal-only pass does
not trigger the extra hub read; an unknown outcome does, because a lost reply
may still have reached the hub. A reporter may be asynchronous; it is awaited
after the pass, including when a write was cancelled.

## Hot Water
If your hub supports hot water function, the api provides access to control this function.  See WiserHotWater class in hot_water.py for a full list of properties and methods.  The hot water object can be accessed as follows:

```
hotwater = h.hotwater
```

## Moments
The api provides the ability to activate Wiser Moments (scenes) set via the Wiser App.  It holds a collection of these.  See WiserMomentCollection in moments.py for a full list of properties and methods.  They can be accessed as follows:

```
moments = h.moments.all

moment = h.moments.get_by_id(id)

```

## Rooms
The api provides a collection of rooms on your Wiser HeatHub setup.  A room has a number of properties and methods that control the room temp setting etc and also links to devices in that room and the specific schedule for that room.  The collection is iterable ('all' property) and have methods to return a specific room by criteria.  See WiserRoom class in room.py for a list of properties and methods available.

```
rooms = h.rooms.all

room = h.room.get_by_id(id)
room = h.room.get_by_name(room_name)
room = h.room.get_by_device_id(device_id)
room = h.room.get_by_schedule_id(schedule_id)

```

## System

The system property allows control over the system wide settings on the hub.  It contains many properties and methods to control the hub.  See the WiserSystem class in system.py.  It can be accessed as:

```
system = h.system
```
&nbsp;


# Code Examples
The following are code examples to help you on your way to using this api.
```
from wiserHeatAPIv2 import wiserhub
h = wiserhub.WiserAPI(HOST, KEY)
```

### Devices (see device.py, smartvalve.py, roomstat.py, smartplugs.py, ufh.py, shutter.py, light.py)
```
# Get roomstat humidity
h.devices.roomstats.get_by_id(2).current_humidity

# Get device battery info
h.devices.smartvalves.get_by_id(1).battery.percent

# Make smartvalve identify itself (flash leds)
h.devices.smartvalves.get_by_id(1).identify = true
```


### Moments (see moments.py)
```
# Activate a Wiser Moment
h.moments.get_by_id(1).activate()
```

### Rooms (see room.py)
```
# Get current room temp
h.rooms.get_by_id(1).current_temperature

# Get room heating mode
h.rooms.get_by_id(1).mode

# Set room heating mode
h.rooms.get_by_id(1).mode = "Auto"

# Boost the room heating by 3C for 60mins
h.rooms.get_by_id(1).boost(3, 60)
```

### Room Schedules (see schedule.py)
```
# Get current schedule setting
h.rooms.get_by_id(1).schedule.current_setting

# Get schedule next setting
h.rooms.get_by_id(1).schedule.next.setting

# Set schedule from yaml file
h.rooms.get_by_id(1).schedule.set_schedule_from_file("schedule.yaml")
```

### System (see system.py and helpers.py)
```
# Set away mode
h.system.away_mode_enabled = true

# Get cloud connection status
h.system.cloud.connection_status

# Get hub Wifi signal strength
h.system.network.signal_percent

# Boost all rooms heating by 2C for 60 mins
h.system.boost_all_rooms(2, 60)

```