# Written using Claude Code (https://claude.com/claude-code), see README.md.
#
# Conversion between owfs values (ASCII strings, often space padded) and python / MQTT values.
#

DATA_TYPES = ('float', 'int', 'bool', 'string')

_TRUE_STRINGS = {'1', 'true', 'on', 'yes'}
_FALSE_STRINGS = {'0', 'false', 'off', 'no'}

_FLOAT_PROPS = {'temperature', 'latesttemp', 'fasttemp', 'temperature9', 'temperature10', 'temperature11',
                'temperature12', 'humidity', 'VAD', 'VDD', 'vis', 'volt', 'volt2', 'vbias', 'pressure',
                'current', 'illuminance', 'voltage'}
_INT_PROPS = {'counter', 'counters'}
_BOOL_PROPS = {'PIO', 'sensed', 'latch', 'strobe', 'power', '@present', '@alarm'}

PAYLOAD_ON = 'ON'
PAYLOAD_OFF = 'OFF'


def guess_data_type(prop: str) -> str:
    """Guess the data type from an owfs property name, e.g. 'temperature' -> float, 'PIO.A' -> bool."""
    base = prop.strip('/').split('/')[-1].split('.')[0]
    if base in _FLOAT_PROPS:
        return 'float'
    if base in _INT_PROPS:
        return 'int'
    if base in _BOOL_PROPS:
        return 'bool'
    return 'string'


def str2bool(value) -> bool:
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in _TRUE_STRINGS:
        return True
    if s in _FALSE_STRINGS:
        return False
    raise ValueError(f'Not a boolean value: "{value}"')


class DataConverter:

    def __init__(self, data_type: str):
        if data_type not in DATA_TYPES:
            raise ValueError(f'Unknown data-type "{data_type}" (use one of {", ".join(DATA_TYPES)})')
        self.data_type = data_type

    def ow2py(self, raw: str | bytes | bool):
        """Convert a value read from owserver to a python value."""
        if isinstance(raw, bool):   # e.g. result of a presence check
            return raw if self.data_type == 'bool' else str(raw)
        if isinstance(raw, bytes):
            raw = raw.decode('latin-1')
        s = raw.strip()
        if self.data_type == 'float':
            return float(s)
        if self.data_type == 'int':
            try:
                return int(s)
            except ValueError:
                return int(float(s))
        if self.data_type == 'bool':
            return str2bool(s)
        return s

    def mqtt2ow(self, payload: str, scaling: float | None = None, offset: float | None = None) -> bytes:
        """Convert an MQTT payload to the bytes written to owserver. Scaling and offset are applied inversely."""
        p = payload.strip()
        if self.data_type == 'bool':
            return b'1' if str2bool(p) else b'0'
        if self.data_type == 'string':
            return payload.encode('latin-1')

        value = float(p) if (self.data_type == 'float' or scaling or offset) else int(p, 0)
        if offset:
            value -= offset
        if scaling:
            value /= scaling
        if self.data_type == 'int':
            return str(int(round(value))).encode()
        value = float(value)
        return (str(int(value)) if value.is_integer() else repr(value)).encode()   # '60', not '60.0'

    def __str__(self) -> str:
        return self.data_type
