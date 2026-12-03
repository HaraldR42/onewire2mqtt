# Configuration of onewire2mqtt

All options can be set in a YAML file. The only command line option required is `--config` pointing to that file.
Command line options can be used to override daemon options from the YAML config.

Also have a look at the example configurations provided in the [config directory](../config).

- [Command line](#command-line)
- [Basic YAML structure](#basic-yaml-structure)
- [`Daemon:` options](#yaml-daemon-options)
- [`Devices:` options](#yaml-devices-options)
- [References](#yaml-reference-options)
- [Device families and their defaults](#device-families-and-their-defaults)
- [`Discovery:` options](#yaml-discovery-options)
- [Home Assistant options](#home-assistant-options)
- [Environment variables](#environment-variables)

## Command line

    onewire2mqtt --config FILE [daemon option overrides]
    onewire2mqtt --scan [--ow-host HOST] [--ow-port PORT]     print config skeleton for all devices on the bus
    onewire2mqtt --scan --config FILE                       same, with Daemon and Discovery copied from FILE
    onewire2mqtt --print-yaml-options                       print all yaml options with defaults
    onewire2mqtt --help                                     all daemon options

With `--config`, `--scan` copies the `Daemon:` and `Discovery:` sections of that file verbatim into the generated config (comments
and `!env` tags kept, so no passwords are resolved into the output). Without it, a minimal `Daemon:` section is
generated. Write the output to a new file: redirecting onto the config file given with `--config` empties it before
it is read. Emulated 1-wire slaves (e.g. 1wS devices) occasionally drop out of a bus search; if a device is missing,
scan again.

Boolean options on the command line take `true`/`false`, `on`/`off`, `yes`/`no` or `1`/`0`.

## Basic YAML structure
The YAML config has up to three parts:

1. `Daemon:` Options for owserver and MQTT broker connection and general behaviour.
2. `Devices:` The 1-wire devices to poll, each with optional `References:` (the owfs properties published via MQTT).
3. `Discovery:` Options for devices found by `auto-discover` (optional).

```yaml
Daemon:
  daemon-option: value

Devices:
  - id: 28.FF4A1B2C3D01            # a DS18B20, using the family defaults
    name: living-room

  - id: 3A.0000001A2B3C            # a DS2413 with explicit references
    name: garage
    device-option: value
    Default-reference-option: value
    References:
      - property: sensed.A
        topic: door
        reference-option: value
      - property: PIO.B
        topic: light
        writeable: true

Discovery:
  device-option: value
```

The hierarchy corresponds to *modbus2mqtt_2*'s Device → Poller → Reference, except that there is no explicit
poller level: 1-wire properties are read one by one. References are grouped into pollers automatically by their poll rate.

## YAML `Daemon:` options
Below all daemon options and their default values.

```yaml
Daemon:
  # owserver connection
  ow-host: localhost              # Host where owserver runs
  ow-port: 4304                   # owserver TCP port
  ow-timeout: 5.0                 # Timeout in seconds for a single owserver request
  ow-persistent: true             # Ask owserver for persistent TCP connections
  ow-uncached: false              # Read all values via /uncached (bypass owserver's value cache)
  ow-check-rate: 10.0             # Seconds between owserver liveness checks
  temperature-scale: C            # C, F, K or R - conversion is done by owserver

  # MQTT broker
  mqtt-host: localhost
  mqtt-port: null                 # 8883 with TLS, 1883 without
  mqtt-clientid: ow2mqtt-<hostname>
  mqtt-user: null
  mqtt-pass: null
  mqtt-use-tls: false
  mqtt-insecure: false            # Do not verify the broker certificate
  mqtt-cacerts: null              # CA bundle. System default if not given
  mqtt-tls-version: null          # Minimum TLS version: tlsv1.2 or tlsv1.3

  # MQTT publishing
  mqtt-topic: onewire/            # Prefix of all topics
  mqtt-value-qos: 0
  publish-seconds: 300            # Re-publish unchanged values after n seconds (0 = on every poll)
  retain-values: false
  extended-topics: false          # Also publish detailed diagnostic topics (1wS devices: raw values etc.)

  # Polling
  poll-rate: 30.0                 # Default poll rate (seconds) for all devices
  simultaneous-temperature: false # One bus-wide temperature conversion instead of one per sensor
  simultaneous-rate: null         # Poll rate for simultaneous conversion, defaults to poll-rate
  conversion-time: 1.0            # Seconds to wait after triggering the conversion
  max-consecutive-failures: 3     # Device goes offline after n failed polls in a row
  device-reenable-seconds: 120    # Retry an offline device after n seconds

  # Bus discovery
  auto-discover: false            # Add devices found on the bus that are not in "Devices"
  discover-rate: 300              # Seconds between bus scans

  # Misc
  diagnostics-rate: 0             # Seconds between diagnostics publishing (0 = off)
  add-to-homeassistant: false
  hass-discovery-prefix: homeassistant
  verbosity: info                 # debug, info, warning, error, critical
```

### Notes
- **owserver caching:** owserver caches values for a few seconds (`timeout_volatile`, default 15 s). With a poll
  rate below that, set `ow-uncached: true` or lower owserver's cache timeout, otherwise you will poll cached values.
- **Simultaneous temperature conversion** applies to references with property `temperature` of the families
  10, 22, 28, 3B and 42 that do not set their own `poll-rate`. owserver is told to convert on all sensors at once
  (`/simultaneous/temperature`), then the result of each sensor is read: for families 10, 22, 28 and 42 from its
  scratchpad (uncached, CRC checked, decoded by onewire2mqtt), for 3B (DS1825 / MAX31850) from `latesttemp`. The
  scratchpad is used because owfs' `latesttemp` fails with "Invalid argument" for DS18B20 on some owfs versions.
  This only works for sensors directly on a bus master, not behind DS2409 hubs. Parasite powered sensors may need a
  longer `conversion-time`.

## YAML `Devices:` options

| Option | Default | Description |
|---|---|---|
| `id` | (required) | 1-wire id. `28.FF4A1B2C3D01`, `28-ff4a1b2c3d01` (Linux w1 notation) and ids with CRC are accepted |
| `name` | the id | Name of the device. Published to the topic `<mqtt-topic>/<id>/name` and used for the Home Assistant device name and entity ids. Topic paths always use the id |
| `path` | `/<id>` | owfs path, only needed for devices behind a DS2409 hub, e.g. `/1F.0000000A1B2C/main/28.FF4A1B2C3D01` |
| `poll-rate` | daemon `poll-rate` | Poll rate in seconds for this device's references |
| `use-family-defaults` | auto | Add the default references of the device family. If not set: only when no `References` are given |
| `enabled` | `true` | `false` ignores the device and keeps it out of auto-discovery |
| `extended-topics` | daemon `extended-topics` | Also publish the detailed diagnostic topics of the family defaults (1wS devices, see there) |
| `Default-<option>` | | Default for a reference option or Home Assistant entity option of all references of this device, e.g. `Default-format-str: "%.1f"` or `Default-hass_entity_type: binary_sensor` |
| `References` | | List of references, see below |

Additionally, all [Home Assistant device options](#home-assistant-options) can be given.

### Combining family defaults and own references
- No `References`: the family defaults are used.
- `References` given: only these are used.
- `References` given and `use-family-defaults: true`: both are merged. A reference with the same `topic` as a
  family default updates that default (only the given options change). `enabled: false` drops a default.

```yaml
  - id: 26.0000010A2B3C
    use-family-defaults: true
    References:
      - topic: temperature        # modify the default temperature reference
        offset: -0.5
      - topic: vdd                # drop the default VDD reference
        enabled: false
      - property: HIH4000/humidity
        topic: humidity
        hass_entity_type: sensor
        device_class: humidity
        unit_of_measurement: "%"
```

## YAML reference options

| Option | Default | Description |
|---|---|---|
| `property` | (required) | owfs property relative to the device, e.g. `temperature`, `PIO.A`, `sensed.B`, `counter.A`, `HIH4000/humidity`. Pseudo properties: `@present` reports whether the device answers on the bus, `@alarm` whether it is in alarm state (listed in owserver's `/alarm` directory), `@1ws:<field>` a decoded value of a 1wS sensor device (see below) |
| `topic` | derived from `property` | MQTT topic part (`PIO.A` → `pio-a`) |
| `write-property` | `property` | owfs property used for writing, if different |
| `readable` | `true` | Poll and publish this property |
| `writeable` | `false` | Subscribe to the set topic and write to owfs |
| `data-type` | guessed | `float`, `int`, `bool`, `string`. Guessed from the property name if not given |
| `scaling` | | Multiply value by this factor |
| `offset` | | Add this value after scaling (e.g. calibration) |
| `format-str` | | printf-like format string for numeric values, e.g. `"%.1f"`. Booleans (`ON`/`OFF`) and text are not affected. A format inherited from `Default-format-str` (device or `Discovery:` template) applies to float values only, so integers like counters stay as they are |
| `invalid-values` | | List of values that are never published, e.g. `[85.0]` |
| `poll-rate` | device's `poll-rate` | Poll rate for this reference only |
| `static` | `false` | The value never changes: read it once, then re-publish it from memory (used for `address` and `type`) |
| `uncached` | daemon `ow-uncached` | Read this property bypassing owserver's cache (used for `power`) |
| `enabled` | `true` | `false` drops the reference (useful to drop a family default) |
| `hass_entity_type` | | Home Assistant entity type: `sensor`, `binary_sensor`, `switch`, `number`, `select`. Without it, no discovery message is published for this reference |

Additionally, all [Home Assistant entity options](#home-assistant-options) for the given `hass_entity_type` can be used.

## Device families and their defaults

### References of every device
Every device, whether it uses family defaults or own `References`, gets these two references (static, read once).
Drop them per device with `- topic: address` / `enabled: false`.

| Topic | Property | Value | HA entity |
|---|---|---|---|
| `address` | `address` | 64-bit ROM code incl. CRC, e.g. `1013BD44000800C2` | sensor (diagnostic) |
| `type` | `type` | Chip name reported by owfs, e.g. `DS18S20` | sensor (diagnostic) |

### Family defaults

| Family | Chip | Default references (topic: property → HA entity) |
|---|---|---|
| 01 | DS2401 / iButton | `present`: @present → binary_sensor (presence) |
| 05 | DS2405 | `sensed` → binary_sensor, `pio` → switch |
| 10 | DS18S20 | `temperature` → sensor, 85 °C suppressed; `alarm`: @alarm → binary_sensor (problem); `temphigh`, `templow` → number (writeable); `power` → binary_sensor (power, diagnostic) |
| 12 | DS2406 | `sensed-a/b` → binary_sensor, `pio-a/b` → switch |
| 1D | DS2423 | `counter-a/b` → sensor (total_increasing) |
| 1F | DS2409 hub | – (devices behind it are found by auto-discovery and `--scan`) |
| 20 | DS2450 | `volt-a..d` → sensor (V) |
| 22 | DS1822 | `temperature` → sensor, 85 °C suppressed; `alarm`: @alarm → binary_sensor (problem); `temphigh`, `templow` → number (writeable); `power` → binary_sensor (power, diagnostic) |
| 23 | DS2433 | – for a real EEPROM; **1wS sensor devices** get their decoded readings, see below |
| 26 | DS2438 | `temperature`, `vad`, `vdd` → sensor |
| 28 | DS18B20 | `temperature` → sensor, 85 °C suppressed; `alarm`: @alarm → binary_sensor (problem); `temphigh`, `templow` → number (writeable); `power` → binary_sensor (power, diagnostic) |
| 29 | DS2408 | `sensed-0..7` → binary_sensor, `pio-0..7` → switch |
| 3A | DS2413 | `sensed-a/b` → binary_sensor, `pio-a/b` → switch |
| 3B | DS1825 / MAX31850 | `temperature` → sensor, 85 °C suppressed; `alarm`: @alarm → binary_sensor (problem); `temphigh`, `templow` → number (writeable); `power` → binary_sensor (power, diagnostic) |
| 42 | DS28EA00 | `temperature` → sensor, 85 °C suppressed; `alarm`: @alarm → binary_sensor (problem); `temphigh`, `templow` → number (writeable); `power` → binary_sensor (power, diagnostic) |
| 81 | DS1420 | `present`: @present → binary_sensor (presence) |

`alarm` is `ON` while the measured temperature is above `temphigh` or below `templow` of the sensor. These limits
are stored in the sensor's EEPROM and are published as the writeable topics `temphigh` and `templow`
(Home Assistant `number` entities, whole degrees, range -55…125 °C). Write a new limit to
*`mqtt-topic`* **/** *`1-wire-id`* **/ set / temphigh**. The limits are read once and re-read after each write or when
the device comes back online, so changes made with other tools (e.g. `owwrite`) show up only then. The sensor
updates its alarm flag with every temperature conversion. Alarms of sensors behind a DS2409 hub are not detected.

`power` is `ON` for an externally powered sensor (VDD connected) and `OFF` for a parasite powered one. It is polled
like a measurement and read uncached, so a sensor losing its VDD (power failure, loose wire) shows up within one
poll: the sensor keeps working on parasite power, `power` turns `OFF`.

The 85 °C power-on-reset value is converted to the configured `temperature-scale`. If your sensor can really
reach 85 °C, override with `invalid-values: []`.

### 1wS sensor devices (DS2433 emulation)

1wS ("1wireSlave") devices are AVR based 1-wire slaves with a real sensor attached. They present themselves as a
DS2433 4k EEPROM (family 23), and the firmware keeps writing the sensor readings into the first four memory
pages (owfs `pages/page.0` … `page.3`). onewire2mqtt recognizes them by their id and decodes the pages:

    23 . 02 03 01 00 00 03
         │  │  │  └──────── serial
         │  │  └─────────── subtype: 01 sht11, 02 tsl2561, 03 bmp085, 04 hcsr04
         │  └────────────── device (firmware) version
         └───────────────── base device version (02)

Other family 23 devices (real DS2433, unknown subtypes) are left alone. Values (all read-only):

| Subtype | Always published | Only with `extended-topics: true` (HA diagnostics, disabled by default except `last-error`) |
|---|---|---|
| all | `subtype` (e.g. `sht11`, from the id), `firmware` (version string, HA diagnostic) | |
| sht11 | `humidity` (%), `temperature` (°C, 0.01 resolution), `dewpoint` (°C) | `last-error`, `measurement-count` (255 = endless), `heating-count`, `loop-sleep` (s), `raw-temperature`, `raw-temperature-count`, `raw-humidity`, `raw-humidity-count`, `status-register` |
| tsl2561 | `illuminance` (lx) | `last-error`, `high-gain`, `integration-time` (0 = 13.7 ms, 1 = 101 ms, 2 = 402 ms), `broadband`, `infrared`, `i2c-address`, `sensor-id` |
| bmp085 | `pressure` (hPa: Pa from the device, `scaling: 0.01`), `temperature` (°C) | `last-error`, `oversampling`, `raw-pressure`, `raw-temperature` |
| hcsr04 | `distance` (cm) | `measurement-count` (255 = endless), `loop-sleep` (s) |

`extended-topics` is a daemon option and can be overridden per device (also in the `Discovery:` template). A
single extended value can also be added without the switch, e.g. `- property: "@1ws:last-error"` in `References`
(together with `use-family-defaults: true`).

All values of a device come from a single read of the first 128 bytes of `memory` per poll (always uncached).
Plain DS2433 memory reads have no CRC and bit errors do occur, so every read is validated: each reading must
match the decimal text copy the firmware stores next to it, and the constant description and version strings
must be intact. In addition, the main readings must lie within fixed plausibility bounds:

| Subtype | Reading | Bounds |
|---|---|---|
| sht11 | `humidity` / `temperature` / `dewpoint` | 0 … 100 % / −30 … 60 °C / −40 … 40 °C |
| tsl2561 | `illuminance` | 0 … 40 000 lx |
| bmp085 | `pressure` / `temperature` | 800 … 1100 hPa / −30 … 60 °C |
| hcsr04 | `distance` | 2 … 400 cm (0 = no echo is rejected) |

An inconsistent or out-of-bounds read is retried once; if it fails again, the poll counts as failed and nothing
of the device is published (all values come from the same read). After `max-consecutive-failures` failed polls the
device goes `offline`. A reading the device has not measured yet (right after power-up) is not published.

The usual reference options apply, e.g. to get the pressure in Pa:

```yaml
  - id: 23.020103000003
    name: barometer
    use-family-defaults: true
    References:
      - topic: pressure
        scaling: null
        format-str: "%d"
        unit_of_measurement: Pa
```

In Home Assistant the device shows up with the 1wS model (e.g. `1wS-sht11 (SHT11 humidity sensor)`) and the
device version as software version.

## YAML `Discovery:` options
Used only with `auto-discover: true`. All [device options](#yaml-devices-options) except `id`, `name`, `path` and
`References` can be given here and are applied to every auto-discovered device. Additionally:

| Option | Description |
|---|---|
| `exclude` | List of 1-wire ids never to add automatically |

```yaml
Discovery:
  poll-rate: 60
  Default-format-str: "%.2f"
  suggested_area: Unassigned
  exclude: [28.FF0000000BAD]
```

## Home Assistant options

### Device options
Set directly in a device section:

| Option | Description |
|---|---|
| `_ui_name` | Name of the device in Home Assistant (default: device `name`) |
| `manufacturer`, `model` | Default from the 1-wire family |
| `via_device` | Default: the owserver bridge device (see README, Home Assistant) |
| `suggested_area`, `configuration_url`, `hw_version`, `sw_version` | Passed to Home Assistant |

`identifiers` and `serial_number` are set from the 1-wire id automatically.

### Entity options
Set in a reference (or as `Default-...` in a device):

- All entity types: `name`, `icon`, `entity_category`, `enabled_by_default`, `entity_picture`, `unique_id`,
  `default_entity_id`, `value_template`, `json_attributes_topic`, `json_attributes_template`, `encoding`, `qos`
- `sensor`: `device_class`, `state_class`, `unit_of_measurement`, `suggested_display_precision`, `expire_after`,
  `force_update`, `options`
- `binary_sensor`: `device_class`, `payload_on`, `payload_off`, `expire_after`, `force_update`, `off_delay`
- `switch`: `device_class`, `payload_on`, `payload_off`, `state_on`, `state_off`, `command_template`, `optimistic`, `retain`
- `number`: `device_class`, `min`, `max`, `step`, `mode`, `unit_of_measurement`, `payload_reset`, `command_template`, `optimistic`, `retain`
- `select`: `options`, `command_template`, `optimistic`, `retain`

See the [Home Assistant MQTT documentation](https://www.home-assistant.io/integrations/mqtt/) for their meaning.
`state_topic`, `command_topic`, `availability` and `device` are set automatically.

## Environment variables
Any value can be taken from the environment with the `!env` tag, optionally with a default after a colon:

```yaml
Daemon:
  mqtt-pass: !env MQTT_PASSWORD
  mqtt-host: !env MQTT_HOST:localhost
```
