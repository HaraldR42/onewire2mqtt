# onewire2mqtt
A 1-wire to MQTT bridge (and vice versa) based on [OWFS](https://owfs.org) **owserver**.

Written and (c) 2026 by Harald Roelle<br>
Provided under the terms of the GPL 3.0 license.

> **Note:** This software was written using [Claude Code](https://claude.com/claude-code), Anthropic's AI coding
> assistant, under the direction and review of the author. Every source file carries a corresponding note.

The architecture, configuration style and MQTT topic layout follow its sibling project
[modbus2mqtt_2](https://github.com/HaraldR42/modbus2mqtt_2).

## Overview
*onewire2mqtt* continuously polls 1-wire devices through owserver and publishes their values via MQTT.
Writeable properties (e.g. the outputs of a DS2413 or DS2408) can be set via MQTT.

It is intended as a building block in heterogeneous smart home environments where
an MQTT message broker is used as the centralized message bus.<br>
**Special support is provided for Home Assistant (HASS).**

Main features:
- Talks to owserver over its **network protocol** (native asyncio implementation, no FUSE file system,
  no extra 1-wire library needed). owserver may run on the same host or anywhere on the network.
- Completely async main loop / polling
- YAML configuration, command line options override the config file
- **Device families**: known devices (DS18B20, DS2438, DS2413, DS2408, DS2423, DS2450, iButtons, ...) work
  without any reference configuration. Defaults can be overridden or extended per device.
- **1wS sensor devices** (AVR 1-wire slaves emulating a DS2433, with SHT11, TSL2561, BMP085 or HC-SR04 sensors):
  memory pages are decoded and validated, readings published with proper Home Assistant sensor classes
- **Auto-discovery** of devices on the bus at runtime (optional), including devices behind DS2409 hubs
- **`--scan`** prints a ready-to-use config skeleton of everything found on the bus
- **Simultaneous temperature conversion**: all temperature sensors convert at once
  (n sensors in ~1 s instead of ~n × 0.75 s)
- `address` and `type` of every device, and the `alarm` state of temperature sensors with its writeable limits `temphigh` / `templow`
- Suppression of invalid values, e.g. the 85 °C power-on-reset value of the DS18B20
- Scaling, offset (calibration) and printf-like formatting of values
- **Home Assistant MQTT discovery**, re-published automatically when Home Assistant or the broker restarts
- Availability per daemon (MQTT last will) and per device
- Diagnostics (read/write rates and errors) per daemon and device
- Environment variables in the config (`mqtt-pass: !env MQTT_PASSWORD`)

## Installation
Requirements:
- A running **owserver** (Debian/Ubuntu/Raspberry Pi OS: `sudo apt install owserver`, see
  [contrib/owfs.conf.example](contrib/owfs.conf.example))
- python3, version 3.11 or newer
- [Eclipse Paho for Python](https://eclipse.dev/paho/) 2.x
- [PyYAML](https://pyyaml.org/)

Install with pip (preferably into a virtual environment):

```bash
python3 -m venv /opt/onewire2mqtt
/opt/onewire2mqtt/bin/pip install .
```

This installs the command `onewire2mqtt`. Alternatively, after `pip install -r requirements.txt`, the program can be
started directly from the source tree with `python3 onewire2mqtt.py`.

A systemd unit is provided in [contrib/onewire2mqtt.service](contrib/onewire2mqtt.service).

## Configuration and usage
1. Find out what is on your bus:<br>
   `onewire2mqtt --scan --ow-host localhost > onewire2mqtt.yaml`
   or, to reuse the `Daemon:` and `Discovery:` sections of an existing config:
   `onewire2mqtt --scan --config onewire2mqtt.yaml > onewire2mqtt-new.yaml`
2. Edit the generated file (MQTT broker, device names, ...)
3. Run:<br>
   `onewire2mqtt --config onewire2mqtt.yaml`

The shortest possible configuration just discovers everything:

```yaml
Daemon:
  mqtt-host: my.broker
  auto-discover: true
  add-to-homeassistant: true
```

Please see the [Configuration Documentation](doc/config.md) for details.<br>
Also have a look at the example configurations provided in the [config directory](config).

### Trying it without hardware
A small owserver emulation with some demo devices is included:

```bash
python3 -m onewire2mqtt.fake_owserver --port 4304
```

## Docker
*onewire2mqtt* can be run as a docker container, using the included Dockerfile. It expects its configuration at
`/app/conf/onewire2mqtt.yaml`.

To build the image:

`docker build -t onewire2mqtt .`

To run the image:

`docker run -v $(pwd)/config/minimal.yaml:/app/conf/onewire2mqtt.yaml --name onewire2mqtt --hostname docker-ow2mqtt -e TZ=Europe/Berlin onewire2mqtt`

Or use [docker-compose.yml](docker-compose.yml). owserver usually runs on the host (it needs access to the bus
master), so set `ow-host` to the host's address and let owserver listen on an address reachable from the container.

## MQTT

### Value publishing
Values are published as strings to topic:

*`mqtt-topic`* **/** *`1-wire-id`* **/** *`reference-topic`*<br>
- The prefix of all MQTT topics can be specified by option `mqtt-topic` (default `onewire`)
- The *`1-wire-id`* is the device's id in owfs format, e.g. `28.FF4A1B2C3D01`. Topic paths always use the id, also for
  devices with a configured `name`, so renaming a device never moves its topics (the name is published separately, see below)
- The *`reference-topic`* is specified by option `topic` of a reference, it defaults to a name derived
  from the owfs property (`PIO.A` → `pio-a`). Values share the device level with `connected`, `name`, `set` and
  `diagnostics`, so these cannot be used as reference topics

A value will be calculated from the owfs value by:
  1. Converting according to option `data-type` (`float`, `int`, `bool`, `string`)
  2. Dropping it, if it is listed in `invalid-values`
  3. Optionally, multiplying it by `scaling`, then adding `offset`
  4. Optionally, formatting numbers according to `format-str`, a *printf*-like format string, e.g. `"%.1f"`

Booleans are published as `ON` / `OFF` (Home Assistant's defaults); `format-str` only applies to numeric values.

A value will be published if:
  - It's formatted value has changed
  - In a configurable regular interval, no matter if data has changed (option `publish-seconds`)

The published value messages do not have the MQTT retain flag set, but it can be turned on by option `retain-values`.

### Availability / liveness publishing
To indicate if *onewire2mqtt* is alive, the following topic is maintained:<br>
*`mqtt-topic`* **/** *`mqtt-clientid`* **/ connected** (`online` / `offline`)<br>
*`mqtt-clientid`* defaults to `ow2mqtt-<hostname>`. It is also set as MQTT last-will-and-testament (LWT).
Therefore, the status shall be correct even if *onewire2mqtt* dies unexpectedly.

To indicate the liveness of a certain device, the following topic is set accordingly:<br>
*`mqtt-topic`* **/** *`1-wire-id`* **/ connected** (`online` / `offline`)<br>
A device is reported `online` only after it has actually been read successfully (devices without readable references
are checked for presence on the bus). A device that is not found is never reported `online`.
It goes `offline` when owserver is unreachable or after `max-consecutive-failures` failed polls in a row (e.g. the
sensor was unplugged). It is retried after `device-reenable-seconds` and comes back `online` with the next successful read.

The state of the connection to owserver and its endpoint are published retained to<br>
*`mqtt-topic`* **/** *`mqtt-clientid`* **/ owserver / connected** (`online` / `offline`),
**.../owserver/host** and **.../owserver/port**.

### Device name
The configured `name` of a device (or its id, if none is configured) is published retained to<br>
*`mqtt-topic`* **/** *`1-wire-id`* **/ name**<br>
whenever the device's `connected` state changes (in either direction) and when the connection to the broker is
(re-)established.

### Diagnostics
With option `diagnostics-rate` set to the number of seconds between publishing, read/write statistics
are published as JSON to<br>
*`mqtt-topic`* **/** *`mqtt-clientid`* **/ diagnostics /** ... (owserver communication in total) and<br>
*`mqtt-topic`* **/** *`1-wire-id`* **/ diagnostics /** ... (per device).

### Writing to 1-wire devices
For writeable references (option `writeable`) *onewire2mqtt* subscribes to <br>
*`mqtt-topic`* **/** *`1-wire-id`* **/ set /** *`reference-topic`* <br>
On receiving a message, the payload is converted according to `data-type` (inverse `offset`/`scaling` applied) and
written to the owfs property (or `write-property`, if given). Booleans accept `ON`/`OFF`, `true`/`false`, `1`/`0`.
After writing, the property is read back and its real state is published.

### Home Assistant
With `add-to-homeassistant: true`, one retained discovery message per 1-wire device is published to
*`hass-discovery-prefix`* **/ device /** *`1-wire-id`* **/ config** (`.` replaced by `_`, e.g. `28_FF4A1B2C3D01`).
It uses Home Assistant's device based discovery (Home Assistant 2024.11 or later): device info, origin and the
availability are given once, all entities of the device are listed under `components`.

The owserver is published as a device of its own, e.g. "owserver on ha0.example.com" (manufacturer OWFS, model
owserver), with its connection state, host and port as entities. It represents the owserver on that host, not the
host itself, and is identified by owserver's host and port. All 1-wire devices refer to it (`via_device`), so Home
Assistant shows them as "connected via" that owserver and lists them on its device page.

Retained discovery messages are not cleaned up: messages of devices or entities that are no longer configured, or
in the older single component format (*`prefix`* **/** *`component`* **/** *`1-wire-id`* **/** *`reference-topic`*
**/ config**), stay on the broker until deleted (publish an empty retained message to the topic).
Entity unique ids are derived from the 1-wire id, so renaming a device in the config does not create new entities.
*onewire2mqtt* listens to *`hass-discovery-prefix`* **/ status** and re-publishes discovery and all values when
Home Assistant comes online. A few seconds after publishing a device's discovery message, all of its values are
published again, as Home Assistant misses values sent before it has subscribed to the new entities.

Supported entity types: `sensor`, `binary_sensor`, `switch`, `number`, `select`.

## Tests
```bash
python3 -m unittest discover -s tests -t .
```

## References
Other projects in this space that might suit your needs (in no particular order, list is incomplete for sure):
- https://owfs.org (owserver, owhttpd, owfs)
- https://github.com/miccoli/pyownet (synchronous owserver client library)
- https://github.com/HaraldR42/modbus2mqtt_2 (the Modbus sibling of this project)
