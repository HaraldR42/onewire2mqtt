# Written using Claude Code (https://claude.com/claude-code), see README.md.
#
# Support for "1wS" (1wireSlave) devices: AVR based 1-wire slaves emulating a DS2433 4k EEPROM (family 23).
#
# They carry real sensors (SHT11, TSL2561, BMP085, HC-SR04). The firmware continuously writes the sensor
# readings into the first four 32-byte memory pages, which owfs exposes as pages/page.0 .. page.3 (or as
# the first 128 bytes of 'memory'). The layouts below mirror the memPages_t structs of the firmware
# (1wS/1wS-<sensor>/1wS-<sensor>-main.c). AVR is little endian and the structs are packed.
#
# The 1-wire id identifies the device (1wS/1wS-baseDevice/1wS-baseDevice.h):
#
#     23 . BB DD SS xx xx xx       BB = base device version (c_baseDeviceVersion, currently 0x02)
#                                  DD = device (firmware) version of the sensor specific code
#                                  SS = subtype (c_xxx_2433subtype: 1=sht11, 2=tsl2561, 3=bmp085, 4=hcsr04)
#                                  xx = serial
#
# Plain memory reads of a DS2433 are not CRC protected, and bit errors do happen. Every reading therefore
# is cross-checked against the decimal text copy the firmware keeps next to it, and the constant strings
# (descriptions, version string) must be intact. Main readings must also lie within fixed plausibility bounds
# (Field.bounds). A failed check raises OneWireSlaveDataError: the read is retried once, then the poll fails.
#

import struct
from dataclasses import dataclass, field

FAMILY = '23'
PROPERTY_PREFIX = '@1ws:'           # pseudo properties: '@1ws:humidity' etc.
SUBTYPE_FIELD = 'subtype'           # derived from the id, no bus access
MEMORY_SIZE = 128                   # pages 0..3
PAGE_SIZE = 32


class OneWireSlaveDataError(ValueError):
    """Memory content does not match the expected layout (e.g. a bit error during the read)."""


#----------------------------------------------------------------------------------------------------------------------
# Layout description
#

_STRUCT_FMT = {'u8': '<B', 'u16': '<H', 'i16': '<h', 'u32': '<I', 'i32': '<i', 'bool': '<B'}


@dataclass(frozen=True)
class Field:
    name: str               # also the default MQTT topic
    page: int
    offset: int             # within the page
    kind: str               # u8, u16, i16, u32, i32, bool, str
    length: int = 0         # str only
    scale: float = 1.0      # firmware fixed point -> physical value
    text_offset: int | None = None   # decimal text copy of the raw value (same page), used for validation
    text_length: int = 0
    bounds: tuple[float, float] | None = None   # plausible (min, max) of the physical value; outside = failed read

    def addr(self) -> int:
        return self.page * PAGE_SIZE + self.offset


@dataclass(frozen=True)
class ConstString:
    """A constant string the firmware writes once at startup: its presence proves the layout and the read."""
    page: int
    offset: int
    length: int
    expected: str
    is_prefix: bool = False


@dataclass(frozen=True)
class Subtype:
    code: int
    name: str               # published as the 'subtype' topic
    sensor: str             # human readable
    fields: tuple[Field, ...]
    checks: tuple[ConstString, ...]
    refs: tuple[dict, ...] = field(default_factory=tuple)   # default reference definitions (see families.py)
    extended: frozenset[str] = frozenset()  # topics only published with the option extended-topics


def _cstr(data: bytes) -> str:
    return data.split(b'\x00', 1)[0].decode('latin-1')


def _check_const(mem: bytes, check: ConstString) -> None:
    start = check.page * PAGE_SIZE + check.offset
    actual = _cstr(mem[start:start + check.length])
    ok = actual.startswith(check.expected) if check.is_prefix else actual == check.expected
    if not ok:
        raise OneWireSlaveDataError(f'page {check.page}: expected "{check.expected}", got {actual!r}')


def _decode_field(mem: bytes, f: Field):
    if f.kind == 'str':
        return _cstr(mem[f.addr():f.addr() + f.length]).strip()
    raw = struct.unpack_from(_STRUCT_FMT[f.kind], mem, f.addr())[0]
    if f.text_offset is not None:
        start = f.page * PAGE_SIZE + f.text_offset
        text = _cstr(mem[start:start + f.text_length]).strip()
        if text == '':
            return None             # no measurement yet (memory is zeroed on startup)
        try:
            text_val = int(text)
        except ValueError:
            raise OneWireSlaveDataError(f'{f.name}: text value {text!r} is not a number')
        if text_val != raw:
            raise OneWireSlaveDataError(f'{f.name}: binary value {raw} does not match text value {text_val}')
    if f.kind == 'bool':
        return bool(raw)
    value = round(raw * f.scale, 6) if f.scale != 1.0 else raw
    if f.bounds is not None and not f.bounds[0] <= value <= f.bounds[1]:
        raise OneWireSlaveDataError(f'{f.name}: value {value:g} outside of bounds {f.bounds[0]:g} … {f.bounds[1]:g}')
    return value


#----------------------------------------------------------------------------------------------------------------------
# Default reference builders (same dict format as families.py)
#

def _prop(name: str) -> str:
    return PROPERTY_PREFIX + name


def _measurement(name: str, label: str, data_type: str = 'float', **ha) -> dict:
    return {'topic': name, 'property': _prop(name), 'data-type': data_type, 'name': label,
            'hass_entity_type': 'sensor', 'state_class': 'measurement', **ha}


def _diag(name: str, label: str, data_type: str = 'int', static: bool = False, **ha) -> dict:
    ref = {'topic': name, 'property': _prop(name), 'data-type': data_type, 'name': label,
           'hass_entity_type': 'sensor', 'entity_category': 'diagnostic', 'enabled_by_default': False, **ha}
    if static:
        ref['static'] = True
    return ref


def _firmware() -> dict:
    return _diag('firmware', 'Firmware', 'string', static=True, icon='mdi:chip', enabled_by_default=True)


def _last_error() -> dict:
    return _diag('last-error', 'Last sensor error', icon='mdi:alert-circle-outline', enabled_by_default=True)


def _temperature(name: str = 'temperature', label: str = 'Temperature', precision: int = 1) -> dict:
    return _measurement(name, label, device_class='temperature', unit_of_measurement='°C',
                        suggested_display_precision=precision)


#----------------------------------------------------------------------------------------------------------------------
# Subtypes (from the firmware sources)
#

SUBTYPES: dict[int, Subtype] = {s.code: s for s in (

    # 1wS-sht11: humidity / temperature, c_valueTextLength=8, c_valueDescrLength=20, c_versionStrLength=15
    Subtype(1, 'sht11', 'SHT11 humidity sensor',
        fields=(
            Field('humidity', 0, 8, 'u16', scale=0.1, text_offset=0, text_length=8, bounds=(0, 100)),
            Field('temperature', 1, 8, 'i16', scale=0.01, text_offset=0, text_length=8, bounds=(-30, 60)),
            Field('dewpoint', 2, 8, 'i16', scale=0.1, text_offset=0, text_length=8, bounds=(-40, 40)),
            Field('measurement-count', 3, 0, 'u8'),         # remaining measurements, 255 = infinite
            Field('heating-count', 3, 1, 'u8'),             # remaining loops with the sensor heater on
            Field('loop-sleep', 3, 2, 'u8'),                # seconds between measurements
            Field('firmware', 3, 3, 'str', 15),
            Field('raw-temperature', 3, 18, 'u16'),
            Field('raw-temperature-count', 3, 20, 'u32'),
            Field('raw-humidity', 3, 24, 'u16'),
            Field('raw-humidity-count', 3, 26, 'u32'),
            Field('status-register', 3, 30, 'u8'),
            Field('last-error', 3, 31, 'u8'),
        ),
        checks=(
            ConstString(0, 10, 20, 'Rel.Humidity [%]'),
            ConstString(1, 10, 20, "Temperature ['C]"),
            ConstString(2, 10, 20, "Dew Point ['C]"),
            ConstString(3, 3, 15, '1wS-sht11 V', is_prefix=True),
        ),
        refs=(
            _measurement('humidity', 'Humidity', device_class='humidity', unit_of_measurement='%',
                         suggested_display_precision=1),
            _temperature(precision=1),
            _temperature('dewpoint', 'Dew point'),
            _diag('measurement-count', 'Remaining measurements'),
            _diag('heating-count', 'Remaining heating loops'),
            _diag('loop-sleep', 'Measurement interval', unit_of_measurement='s', device_class='duration'),
            _firmware(),
            _diag('raw-temperature', 'Raw temperature'),
            _diag('raw-temperature-count', 'Temperature readouts', state_class='total_increasing'),
            _diag('raw-humidity', 'Raw humidity'),
            _diag('raw-humidity-count', 'Humidity readouts', state_class='total_increasing'),
            _diag('status-register', 'Status register'),
            _last_error(),
        ),
        extended=frozenset({'measurement-count', 'heating-count', 'loop-sleep', 'raw-temperature',
                            'raw-temperature-count', 'raw-humidity', 'raw-humidity-count', 'status-register',
                            'last-error'})),

    # 1wS-tsl2561: luminosity, c_valueTextLength=11, c_valueDescrLength=17, c_versionStrLength=20
    Subtype(2, 'tsl2561', 'TSL2561 light sensor',
        fields=(
            Field('illuminance', 0, 28, 'u32', text_offset=0, text_length=11, bounds=(0, 40000)),
            Field('last-error', 3, 0, 'u8'),
            Field('i2c-address', 3, 1, 'u8'),
            Field('sensor-id', 3, 2, 'u8'),
            Field('high-gain', 3, 3, 'bool'),
            Field('integration-time', 3, 4, 'u8'),          # 0 = 13.7 ms, 1 = 101 ms, 2 = 402 ms
            Field('broadband', 3, 5, 'u16'),                # channel 0: visible + infrared
            Field('infrared', 3, 7, 'u16'),                 # channel 1: infrared
            Field('firmware', 3, 9, 'str', 20),
        ),
        checks=(
            ConstString(0, 11, 17, 'Luminos.[lux]'),
            ConstString(3, 9, 20, '1wS-tsl2561 V', is_prefix=True),
        ),
        refs=(
            _measurement('illuminance', 'Illuminance', 'int', device_class='illuminance', unit_of_measurement='lx'),
            _last_error(),
            _diag('i2c-address', 'I2C address', static=True),
            _diag('sensor-id', 'Sensor id', static=True),
            {**_diag('high-gain', 'High gain', 'bool'), 'hass_entity_type': 'binary_sensor'},
            _diag('integration-time', 'Integration time setting'),
            _diag('broadband', 'Broadband (visible + IR)'),
            _diag('infrared', 'Infrared'),
            _firmware(),
        ),
        extended=frozenset({'last-error', 'i2c-address', 'sensor-id', 'high-gain', 'integration-time',
                            'broadband', 'infrared'})),

    # 1wS-bmp085: air pressure / temperature, c_valueTextLength=11, c_valueDescrLength=17, c_versionStrLength=20
    # Page 2 holds the sensor's factory calibration coefficients (not published).
    Subtype(3, 'bmp085', 'BMP085 air pressure sensor',
        fields=(
            Field('pressure', 0, 28, 'i32', text_offset=0, text_length=11, bounds=(80000, 110000)),   # Pa
            Field('temperature', 1, 28, 'i16', scale=0.1, text_offset=0, text_length=11, bounds=(-30, 60)),
            Field('last-error', 3, 0, 'u8'),
            Field('oversampling', 3, 1, 'u8'),              # 0 = ultra low power .. 3 = ultra high resolution
            Field('raw-pressure', 3, 2, 'u32'),
            Field('raw-temperature', 3, 6, 'u16'),
            Field('firmware', 3, 8, 'str', 20),
        ),
        checks=(
            ConstString(0, 11, 17, 'Pressure[pascal]'),
            ConstString(1, 11, 17, "Temperature['C]"),
            ConstString(3, 8, 20, '1wS-bmp085 V', is_prefix=True),
        ),
        refs=(
            _measurement('pressure', 'Pressure', scaling=0.01, **{'format-str': '%.2f'},
                         device_class='atmospheric_pressure', unit_of_measurement='hPa',
                         suggested_display_precision=1),
            _temperature(),
            _last_error(),
            _diag('oversampling', 'Oversampling setting', static=True),
            _diag('raw-pressure', 'Raw pressure'),
            _diag('raw-temperature', 'Raw temperature'),
            _firmware(),
        ),
        extended=frozenset({'last-error', 'oversampling', 'raw-pressure', 'raw-temperature'})),

    # 1wS-hcsr04: ultrasonic distance, c_valueTextLength=8, c_valueDescrLength=20, c_versionStrLength=15
    Subtype(4, 'hcsr04', 'HC-SR04 ultrasonic distance sensor',
        fields=(
            Field('distance', 0, 8, 'u16', text_offset=0, text_length=8, bounds=(2, 400)),           # cm
            Field('measurement-count', 3, 0, 'u8'),         # remaining measurements, 255 = infinite
            Field('loop-sleep', 3, 1, 'u8'),                # seconds between measurements
            Field('firmware', 3, 2, 'str', 15),
        ),
        checks=(
            ConstString(0, 10, 20, 'Distance [cm]'),
            ConstString(3, 2, 15, '1wS-hcsr04 V', is_prefix=True),
        ),
        refs=(
            _measurement('distance', 'Distance', 'int', device_class='distance', unit_of_measurement='cm'),
            _diag('measurement-count', 'Remaining measurements'),
            _diag('loop-sleep', 'Measurement interval', unit_of_measurement='s', device_class='duration'),
            _firmware(),
        ),
        extended=frozenset({'measurement-count', 'loop-sleep'})),
)}

KNOWN_BASE_VERSIONS = frozenset({0x02})


#----------------------------------------------------------------------------------------------------------------------
# Public API
#

@dataclass(frozen=True)
class SlaveId:
    base_version: int
    device_version: int
    subtype: Subtype

    @property
    def model(self) -> str:
        return f'1wS-{self.subtype.name}'


def parse_id(ow_id: str) -> SlaveId | None:
    """Identify a 1wS device from its 1-wire id ('23.020301000003'). None for anything else (e.g. a real DS2433)."""
    ow_id = str(ow_id)
    if len(ow_id) < 15 or ow_id[:2] != FAMILY:
        return None
    try:
        base_version, device_version, subtype = (int(ow_id[i:i + 2], 16) for i in (3, 5, 7))
    except ValueError:
        return None
    if base_version not in KNOWN_BASE_VERSIONS or subtype not in SUBTYPES:
        return None
    return SlaveId(base_version, device_version, SUBTYPES[subtype])


def field_names(subtype: Subtype) -> set[str]:
    return {f.name for f in subtype.fields} | {SUBTYPE_FIELD}


def decode_memory(subtype: Subtype, mem: bytes) -> dict:
    """Decode the first 128 bytes of the device memory. Values are physical values (%, °C, Pa, lx, cm);
    a value is None if the device has not measured yet. Raises OneWireSlaveDataError on inconsistent data."""
    if len(mem) < MEMORY_SIZE:
        raise OneWireSlaveDataError(f'expected {MEMORY_SIZE} bytes of memory, got {len(mem)}')
    for check in subtype.checks:
        _check_const(mem, check)
    values = {f.name: _decode_field(mem, f) for f in subtype.fields}
    values[SUBTYPE_FIELD] = subtype.name
    return values


def default_references(ow_id: str, extended: bool = False) -> list[dict]:
    """Default references of a 1wS device. Without extended, the topics in Subtype.extended are left out."""
    sid = parse_id(ow_id)
    if sid is None:
        return []
    subtype_ref = {'topic': SUBTYPE_FIELD, 'property': _prop(SUBTYPE_FIELD), 'data-type': 'string',
                   'static': True, 'name': 'Subtype', 'hass_entity_type': 'sensor',
                   'entity_category': 'diagnostic', 'icon': 'mdi:tag-outline'}
    return [subtype_ref] + [dict(ref) for ref in sid.subtype.refs
                            if extended or ref['topic'] not in sid.subtype.extended]


def encode_memory(subtype: Subtype, values: dict, device_version: int = 1) -> bytes:
    """Build the memory image a device would show for the given physical values (fake owserver, tests)."""
    mem = bytearray(MEMORY_SIZE)
    for check in subtype.checks:
        text = check.expected + (str(device_version) if check.is_prefix else '')
        start = check.page * PAGE_SIZE + check.offset
        mem[start:start + len(text)] = text.encode('latin-1')[:check.length - 1]
    for f in subtype.fields:
        if f.name not in values or values[f.name] is None:
            continue
        value = values[f.name]
        if f.kind == 'str':
            data = str(value).encode('latin-1')[:f.length - 1]
            mem[f.addr():f.addr() + len(data)] = data
            continue
        raw = int(round(value / f.scale)) if f.scale != 1.0 else int(value)
        struct.pack_into(_STRUCT_FMT[f.kind], mem, f.addr(), raw)
        if f.text_offset is not None:
            start = f.page * PAGE_SIZE + f.text_offset
            # like the firmware: spaces, last byte NUL, then the number with its own NUL on top: "430\0   \0"
            text = (str(raw).encode() + b'\x00').ljust(f.text_length - 1, b' ')[:f.text_length - 1]
            mem[start:start + len(text)] = text
    return bytes(mem)
