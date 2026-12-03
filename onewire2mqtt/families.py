# Written using Claude Code (https://claude.com/claude-code), see README.md.
#
# Knowledge about 1-wire device families: chip names and sensible default references.
#
# Default references are plain dicts using the same keys as a reference in the yaml config file
# (see ref_opts in globals.py plus Home Assistant entity options).
#

import re
from dataclasses import dataclass
from typing import Callable

# Pseudo properties (not files of owfs):
PRESENT = '@present'    # whether the device answers on the bus (owserver's PRESENCE request)
ALARM = '@alarm'        # whether the device is listed in owserver's /alarm directory (conditional search)
PSEUDO_PROPERTIES = (PRESENT, ALARM)
SLAVE_PREFIX = '@1ws:'  # '@1ws:<field>': decoded memory of a 1wS sensor device (see onewire_slaves.py)


def is_pseudo_property(prop: str) -> bool:
    return prop in PSEUDO_PROPERTIES or prop.startswith(SLAVE_PREFIX)

# Families supporting owfs' /simultaneous/temperature
SIMULTANEOUS_TEMP_FAMILIES = frozenset({'10', '22', '28', '3B', '42'})
# After a simultaneous conversion, these are read via their scratchpad (decoded by us, CRC checked) instead of owfs'
# 'latesttemp', which fails with EINVAL for DS18B20 on some owfs versions. 3B is shared by DS1825 and MAX31850 (a
# different scratchpad layout) and keeps using 'latesttemp'.
SCRATCHPAD_TEMP_FAMILIES = frozenset({'10', '22', '28', '42'})

_OW_ID_RE = re.compile(r'^([0-9A-Fa-f]{2})[.\-]?([0-9A-Fa-f]{12})(?:[.\-]?[0-9A-Fa-f]{2})?$')

_TEMP_UNITS = {'C': '°C', 'F': '°F', 'K': 'K', 'R': None}
_POWER_ON_RESET = {'C': 85.0, 'F': 185.0, 'K': 358.15, 'R': 644.67}


def crc8(data: bytes) -> int:
    """Dallas/Maxim 1-wire CRC8 (polynomial x^8 + x^5 + x^4 + 1)."""
    crc = 0
    for byte in data:
        for _ in range(8):
            mix = (crc ^ byte) & 0x01
            crc >>= 1
            if mix:
                crc ^= 0x8C
            byte >>= 1
    return crc


def celsius_to_scale(celsius: float, scale: str) -> float:
    if scale == 'F':
        return celsius * 1.8 + 32.0
    if scale == 'K':
        return celsius + 273.15
    if scale == 'R':
        return (celsius + 273.15) * 1.8
    return celsius


def decode_temperature_scratchpad(family: str, sp: bytes) -> float:
    """Temperature in °C of the last conversion, from the 9 byte scratchpad of a DS18S20/DS18B20/DS1822/DS28EA00.
    Raises ValueError on a CRC error or an obviously invalid read."""
    if len(sp) < 9:
        raise ValueError(f'scratchpad too short ({len(sp)} bytes)')
    sp = sp[:9]
    if sp == bytes(9) or sp == b'\xff' * 9:
        raise ValueError(f'invalid scratchpad {sp.hex(" ")}')
    if crc8(sp[:8]) != sp[8]:
        raise ValueError(f'scratchpad CRC error ({sp.hex(" ")})')
    raw = int.from_bytes(sp[0:2], 'little', signed=True)
    if family == '10':
        # DS18S20: 0.5 °C steps, extended resolution from COUNT_REMAIN / COUNT_PER_C (datasheet formula, like owfs)
        count_remain, count_per_c = sp[6], sp[7]
        if count_per_c == 0:
            return raw / 2.0
        return (raw >> 1) - 0.25 + (count_per_c - count_remain) / count_per_c
    resolution = 9 + ((sp[4] >> 5) & 0x03)          # configuration register: R1 R0
    raw &= ~((1 << (12 - resolution)) - 1)          # bits below the resolution are undefined
    return raw / 16.0


def normalize_ow_id(ow_id: str) -> str:
    """Normalize a 1-wire id to owfs' default format, e.g. '28-ff1234567890' -> '28.FF1234567890'.
    Accepts ids with '.', '-' or no separator, with or without trailing CRC byte."""
    m = _OW_ID_RE.match(str(ow_id).strip())
    if not m:
        raise ValueError(f'Invalid 1-wire id "{ow_id}" (expected something like 28.FF1234567890)')
    return f'{m.group(1).upper()}.{m.group(2).upper()}'


def is_ow_id(name: str) -> bool:
    return re.fullmatch(r'[0-9A-F]{2}\.[0-9A-F]{12}', name) is not None


def topic_from_property(prop: str) -> str:
    """Derive an MQTT topic part from an owfs property, e.g. 'PIO.A' -> 'pio-a'."""
    if prop.startswith(SLAVE_PREFIX):
        prop = prop[len(SLAVE_PREFIX):]
    return re.sub(r'[./]+', '-', prop.lstrip('@').strip('/')).lower()


#----------------------------------------------------------------------------------------------------------------------
# Reference builders
#

# Range of the alarm limits (TH/TL registers: signed 8 bit in °C) in the configured scale
_ALARM_LIMIT_RANGE = {'C': (-55, 125), 'F': (-67, 257), 'K': (218, 398), 'R': (393, 717)}


def _temperature_alarm(scale: str) -> list[dict]:
    """Alarm state plus its two limits, stored in the sensor's EEPROM."""
    lo, hi = _ALARM_LIMIT_RANGE[scale]
    def limit(prop: str, name: str) -> dict:
        ref = {'topic': prop, 'property': prop, 'data-type': 'float', 'format-str': '%g', 'name': name,
               'writeable': True, 'static': True,   # changes only when written (by us): read once, refreshed on write
               'hass_entity_type': 'number', 'device_class': 'temperature', 'entity_category': 'config',
               'min': lo, 'max': hi, 'step': 1, 'mode': 'box'}
        if _TEMP_UNITS.get(scale):
            ref['unit_of_measurement'] = _TEMP_UNITS[scale]
        return ref
    return [
        {'topic': 'alarm', 'property': ALARM, 'data-type': 'bool', 'name': 'Temperature alarm',
         'hass_entity_type': 'binary_sensor', 'device_class': 'problem'},
        limit('temphigh', 'Alarm high limit'),
        limit('templow', 'Alarm low limit'),
    ]


def _temperature(scale: str, power_on_reset: bool = True) -> dict:
    ref = {
        'topic': 'temperature', 'property': 'temperature', 'data-type': 'float',
        'hass_entity_type': 'sensor', 'device_class': 'temperature', 'state_class': 'measurement',
        'suggested_display_precision': 1,
    }
    if _TEMP_UNITS.get(scale):
        ref['unit_of_measurement'] = _TEMP_UNITS[scale]
    if power_on_reset:
        ref['invalid-values'] = [_POWER_ON_RESET[scale]]
    return ref


def _power() -> dict:
    """Power supply mode: ON = external power (VDD), OFF = parasite power. Polled like a measurement (and uncached),
    so a lost VDD (power failure, loose wire) shows up: the sensor then silently falls back to parasite power."""
    return {'topic': 'power', 'property': 'power', 'data-type': 'bool', 'uncached': True, 'name': 'External power',
            'hass_entity_type': 'binary_sensor', 'device_class': 'power', 'entity_category': 'diagnostic'}


def _voltage(prop: str, name: str) -> dict:
    return {
        'topic': topic_from_property(prop), 'property': prop, 'data-type': 'float', 'name': name,
        'hass_entity_type': 'sensor', 'device_class': 'voltage', 'state_class': 'measurement',
        'unit_of_measurement': 'V', 'suggested_display_precision': 2,
    }


def _sensed(prop: str, name: str) -> dict:
    return {'topic': topic_from_property(prop), 'property': prop, 'data-type': 'bool', 'name': name,
            'hass_entity_type': 'binary_sensor'}


def _pio(prop: str, name: str) -> dict:
    return {'topic': topic_from_property(prop), 'property': prop, 'data-type': 'bool', 'name': name,
            'writeable': True, 'hass_entity_type': 'switch'}


def _counter(prop: str, name: str) -> dict:
    return {'topic': topic_from_property(prop), 'property': prop, 'data-type': 'int', 'name': name,
            'hass_entity_type': 'sensor', 'state_class': 'total_increasing'}


def _presence() -> dict:
    return {'topic': 'present', 'property': PRESENT, 'data-type': 'bool', 'name': 'Present',
            'hass_entity_type': 'binary_sensor', 'device_class': 'presence'}


def common_references() -> list[dict]:
    """References added to every device: static information, read once."""
    return [
        {'topic': 'address', 'property': 'address', 'data-type': 'string', 'static': True, 'name': 'Address',
         'hass_entity_type': 'sensor', 'entity_category': 'diagnostic', 'icon': 'mdi:identifier'},
        {'topic': 'type', 'property': 'type', 'data-type': 'string', 'static': True, 'name': 'Type',
         'hass_entity_type': 'sensor', 'entity_category': 'diagnostic', 'icon': 'mdi:chip'},
    ]


def _channels(builder: Callable, base: str, label: str, channels) -> list[dict]:
    return [builder(f'{base}.{ch}', f'{label} {ch}') for ch in channels]


#----------------------------------------------------------------------------------------------------------------------
# Family table
#

@dataclass(frozen=True)
class Family:
    code: str
    chip: str
    description: str
    build_refs: Callable[[str], list[dict]]
    manufacturer: str = 'Maxim Integrated'


_FAMILIES = [
    Family('01', 'DS2401', 'Silicon serial number / iButton', lambda s: [_presence()]),
    Family('05', 'DS2405', 'Addressable switch', lambda s: [_sensed('sensed', 'Sensed'), _pio('PIO', 'PIO')]),
    Family('10', 'DS18S20', 'Temperature sensor', lambda s: [_temperature(s), *_temperature_alarm(s), _power()]),
    Family('12', 'DS2406', 'Dual addressable switch',
           lambda s: _channels(_sensed, 'sensed', 'Sensed', 'AB') + _channels(_pio, 'PIO', 'PIO', 'AB')),
    Family('1D', 'DS2423', 'Dual counter', lambda s: _channels(_counter, 'counter', 'Counter', 'AB')),
    Family('1F', 'DS2409', 'Microlan coupler (hub)', lambda s: []),
    Family('20', 'DS2450', 'Quad A/D converter', lambda s: _channels(_voltage, 'volt', 'Voltage', 'ABCD')),
    Family('22', 'DS1822', 'Temperature sensor', lambda s: [_temperature(s), *_temperature_alarm(s), _power()]),
    Family('23', 'DS2433', '4k EEPROM (also 1wS sensor devices)', lambda s: []),   # 1wS: see default_references
    Family('26', 'DS2438', 'Smart battery monitor',
           lambda s: [_temperature(s, power_on_reset=False), _voltage('VAD', 'VAD'), _voltage('VDD', 'VDD')]),
    Family('28', 'DS18B20', 'Temperature sensor', lambda s: [_temperature(s), *_temperature_alarm(s), _power()]),
    Family('29', 'DS2408', '8-channel addressable switch',
           lambda s: _channels(_sensed, 'sensed', 'Sensed', range(8)) + _channels(_pio, 'PIO', 'PIO', range(8))),
    Family('3A', 'DS2413', 'Dual channel addressable switch',
           lambda s: _channels(_sensed, 'sensed', 'Sensed', 'AB') + _channels(_pio, 'PIO', 'PIO', 'AB')),
    Family('3B', 'DS1825', 'Temperature sensor (also MAX31850)', lambda s: [_temperature(s), *_temperature_alarm(s), _power()]),
    Family('42', 'DS28EA00', 'Temperature sensor with sequence detect', lambda s: [_temperature(s), *_temperature_alarm(s), _power()]),
    Family('81', 'DS1420', 'Serial ID button', lambda s: [_presence()]),
]

FAMILIES: dict[str, Family] = {f.code: f for f in _FAMILIES}


def family_info(code: str) -> Family | None:
    return FAMILIES.get(code.upper())


def default_references(code: str, temp_scale: str = 'C', ow_id: str | None = None,
                       extended: bool = False) -> list[dict]:
    """Default references of a family. With the device id given, 1wS sensor devices (DS2433 emulations,
    identified by their id) get their decoded sensor readings; their diagnostic topics only with extended."""
    from . import onewire_slaves
    if ow_id and code.upper() == onewire_slaves.FAMILY and onewire_slaves.parse_id(ow_id):
        return onewire_slaves.default_references(ow_id, extended)
    fam = family_info(code)
    return fam.build_refs(temp_scale) if fam else []
