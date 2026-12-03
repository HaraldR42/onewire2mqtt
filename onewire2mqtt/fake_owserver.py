# Written using Claude Code (https://claude.com/claude-code), see README.md.
#
# A minimal owserver emulation for tests and for trying onewire2mqtt without 1-wire hardware.
#
#   python -m onewire2mqtt.fake_owserver --port 4304
#
# Implements NOP, READ, WRITE, PRESENCE, DIRALL and DIRALLSLASH including persistent connections.
#

import argparse
import asyncio
import errno
import random
from typing import Callable

from .families import crc8, family_info, is_ow_id
from . import onewire_slaves
from .owserver_client import (HEADER, HEADER_SIZE, FLG_PERSISTENCE, MSG_NOP, MSG_READ, MSG_WRITE, MSG_PRESENCE,
                              MSG_DIRALL, MSG_DIRALLSLASH)

Value = str | Callable[[], str]


def _drifting(start: float, step: float = 0.1) -> Callable[[], str]:
    state = {'v': start}
    def value() -> str:
        state['v'] += random.uniform(-step, step)
        return f'{state["v"]:12.4f}'
    return value


def _counting(start: int = 0) -> Callable[[], str]:
    state = {'v': start}
    def value() -> str:
        state['v'] += random.randint(0, 3)
        return f'{state["v"]:12d}'
    return value


def _slave_memory(subtype_code: int, device_version: int, **drifting: tuple[float, float]) -> Callable[[], str]:
    """Memory of a 1wS sensor device (DS2433 emulation) with drifting readings."""
    subtype = onewire_slaves.SUBTYPES[subtype_code]
    state = {name: start for name, (start, _) in drifting.items()}
    counter = {'n': 0}
    def value() -> str:
        for name, (_, step) in drifting.items():
            state[name] += random.uniform(-step, step)
        counter['n'] += 1
        values = dict(state, **{'measurement-count': 255, 'loop-sleep': 5, 'last-error': 0,
                               'raw-temperature-count': counter['n'], 'raw-humidity-count': counter['n'],
                               'firmware': f'1wS-{subtype.name} V{device_version}'})
        return onewire_slaves.encode_memory(subtype, values, device_version).decode('latin-1')
    return value


def demo_tree() -> dict[str, Value]:
    return {
        '/28.000000000001/type': 'DS18B20',
        '/28.000000000001/temperature': _drifting(21.5),
        '/28.000000000001/latesttemp': '     21.5',
        '/28.000000000002/type': 'DS18B20',
        '/28.000000000002/temperature': _drifting(5.0),
        '/28.000000000002/latesttemp': '      5.0',
        '/28.000000000002/temphigh': '      60',
        '/28.000000000002/templow': '       5',
        '/28.000000000001/power': '1',
        '/28.000000000002/power': '0',
        '/26.000000000003/type': 'DS2438',
        '/26.000000000003/temperature': _drifting(22.0),
        '/26.000000000003/VAD': '       1.92',
        '/26.000000000003/VDD': '       5.01',
        '/26.000000000003/humidity': _drifting(45.0, 0.5),
        '/3A.000000000004/type': 'DS2413',
        '/3A.000000000004/PIO.A': '0',
        '/3A.000000000004/PIO.B': '0',
        '/3A.000000000004/sensed.A': '0',
        '/3A.000000000004/sensed.B': '1',
        '/1D.000000000005/type': 'DS2423',
        '/1D.000000000005/counter.A': _counting(1000),
        '/1D.000000000005/counter.B': _counting(0),
        '/01.000000000006/type': 'DS2401',
        '/23.020301000007/memory': _slave_memory(1, 3, humidity=(45.0, 0.5), temperature=(21.0, 0.1), dewpoint=(8.6, 0.1)),
        '/23.020103000008/memory': _slave_memory(3, 1, pressure=(96450, 5), temperature=(20.5, 0.1)),
        '/simultaneous/temperature': '0',
        '/settings/timeout/volatile': '15',
    }


def ow_address(ow_id: str) -> str:
    """owfs 'address' property: family + serial + CRC as 16 hex digits."""
    rom = bytes.fromhex(ow_id.replace('.', ''))
    return f'{rom.hex().upper()}{crc8(rom):02X}'


def temperature_scratchpad(family: str, celsius: float, th: int = 75, tl: int = 70) -> bytes:
    """Scratchpad of a DS18S20 (family 10) or DS18B20 & co (12 bit) after converting the given temperature."""
    if family == '10':
        whole = int((celsius + 0.25) // 1)     # (raw >> 1) - 0.25 + (16 - count_remain) / 16 == celsius
        count_remain = max(0, min(16, round(16 - (celsius - whole + 0.25) * 16)))
        raw = whole * 2
        data = raw.to_bytes(2, 'little', signed=True) + bytes([th & 0xFF, tl & 0xFF, 0xFF, 0xFF, count_remain, 0x10])
    else:
        raw = round(celsius * 16)
        data = raw.to_bytes(2, 'little', signed=True) + bytes([th & 0xFF, tl & 0xFF, 0x7F, 0xFF, 0x01, 0x10])
    return data + bytes([crc8(data)])


def _split_path(payload: bytes) -> tuple[str, bytes]:
    path, _, rest = payload.partition(b'\x00')
    return path.decode('utf-8'), rest


class FakeOwServer:

    def __init__(self, tree: dict[str, Value] | None = None, host: str = '127.0.0.1', port: int = 0,
                 ping_before_reply: bool = False):
        self.tree: dict[str, Value] = dict(demo_tree() if tree is None else tree)
        self.host = host
        self.port = port
        self.ping_before_reply = ping_before_reply
        self.requests: list[tuple[int, str]] = []
        self.connections = 0
        self._server: asyncio.base_events.Server | None = None

    async def start(self) -> 'FakeOwServer':
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    def value(self, path: str) -> str:
        v = self.tree[path]
        return v() if callable(v) else v

    def _device_exists(self, ow_id: str) -> bool:
        prefix = f'/{ow_id}/'
        return any(key.startswith(prefix) for key in self.tree)

    def _virtual(self, path: str) -> str | None:
        """Properties owfs provides for every device without them being in the tree."""
        dev, _, prop = path.strip('/').partition('/')
        if not is_ow_id(dev) or not self._device_exists(dev):
            return None
        if prop == 'address':
            return ow_address(dev)
        if prop == 'type':
            fam = family_info(dev[:2])
            return fam.chip if fam else 'unknown'
        if prop == 'scratchpad' and f'/{dev}/latesttemp' in self.tree:   # result of the last conversion
            try:
                celsius = float(self.value(f'/{dev}/latesttemp'))
            except ValueError:
                return None
            return temperature_scratchpad(dev[:2], celsius).decode('latin-1')
        return None

    def alarm_devices(self) -> list[str]:
        """Devices whose temperature is above temphigh or below templow."""
        result = []
        for key in list(self.tree):
            if key.endswith('/temperature') and key.count('/') == 2:
                dev = key.split('/')[1]
                try:
                    temp = float(self.value(key))
                    high = float(self.value(f'/{dev}/temphigh')) if f'/{dev}/temphigh' in self.tree else None
                    low = float(self.value(f'/{dev}/templow')) if f'/{dev}/templow' in self.tree else None
                except ValueError:
                    continue
                if (high is not None and temp > high) or (low is not None and temp < low):
                    result.append(dev)
        return result

    @staticmethod
    def _norm(path: str) -> str:
        path = '/' + path.strip('/')
        if path == '/uncached':
            return '/'
        return path.removeprefix('/uncached') or '/'

    def _children(self, path: str) -> list[str] | None:
        prefix = path.rstrip('/') + '/'
        children: dict[str, bool] = dict()
        for key in self.tree:
            if key.startswith(prefix):
                rest = key[len(prefix):]
                name, sep, _ = rest.partition('/')
                children[name] = children.get(name, False) or bool(sep)
        if not children and path != '/':
            return None
        return [f'{prefix}{name}' + ('/' if is_dir else '') for name, is_dir in children.items()]

    def _dispatch(self, msg_type: int, payload: bytes, size: int) -> tuple[int, bytes]:
        path_raw, rest = _split_path(payload)
        path = self._norm(path_raw) if path_raw else ''
        self.requests.append((msg_type, path))

        if msg_type == MSG_NOP:
            return 0, b''
        if msg_type == MSG_READ:
            if path in self.tree:
                value = self.value(path)
            elif (value := self._virtual(path)) is None:
                return -errno.ENOENT, b''
            data = value.encode('latin-1')[:size]
            return len(data), data
        if msg_type == MSG_WRITE:
            data = rest[:size].decode('latin-1')
            if path == '/simultaneous/temperature':
                for key in list(self.tree):
                    if key.endswith('/temperature') and key.rsplit('/', 1)[0] + '/latesttemp' in self.tree:
                        self.tree[key.rsplit('/', 1)[0] + '/latesttemp'] = self.value(key)
                return 0, b''
            if path not in self.tree:
                return -errno.ENOENT, b''
            self.tree[path] = data
            if '/PIO.' in path:     # loop back output to input like a real DS2413 without load
                sensed = path.replace('/PIO.', '/sensed.')
                if sensed in self.tree:
                    self.tree[sensed] = data
            return 0, b''
        if msg_type == MSG_PRESENCE:
            return (0 if self._children(path) is not None or path in self.tree else -errno.ENOENT), b''
        if msg_type in (MSG_DIRALL, MSG_DIRALLSLASH):
            if path == '/alarm':
                entries = [f'/alarm/{dev}/' for dev in self.alarm_devices()]
            else:
                entries = self._children(path or '/')
            if entries is None:
                return -errno.ENOENT, b''
            if msg_type == MSG_DIRALL:
                entries = [e.rstrip('/') for e in entries]
            return 0, ','.join(entries).encode('latin-1')
        return -errno.ENOTSUP, b''

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            while True:
                _, payload_len, msg_type, flags, size, offset = HEADER.unpack(await reader.readexactly(HEADER_SIZE))
                payload = await reader.readexactly(payload_len) if payload_len > 0 else b''
                ret, data = self._dispatch(msg_type, payload, size)
                persist = bool(flags & FLG_PERSISTENCE)
                rflags = flags if persist else (flags & ~FLG_PERSISTENCE)
                if self.ping_before_reply:
                    writer.write(HEADER.pack(0, -1, 0, rflags, 0, 0))
                writer.write(HEADER.pack(0, len(data), ret, rflags, len(data), 0) + data)
                await writer.drain()
                if not persist:
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


def main() -> None:
    parser = argparse.ArgumentParser(description='Fake owserver with some demo devices')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=4304)
    args = parser.parse_args()

    async def run():
        server = await FakeOwServer(host=args.host, port=args.port).start()
        print(f'Fake owserver listening on {args.host}:{server.port}')
        await asyncio.Event().wait()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
