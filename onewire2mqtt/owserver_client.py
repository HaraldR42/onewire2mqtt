# Written using Claude Code (https://claude.com/claude-code), see README.md.
#
# Native asyncio client for the owserver network protocol (OWFS).
#
# owserver listens on TCP (default port 4304). Every request is a 24 byte header of six big-endian
# signed 32-bit integers, followed by the payload:
#
#   to server:    version, payload_len, msg_type, flags, size, offset
#   from server:  version, payload_len, ret,      flags, size, offset
#
# A negative 'ret' is an errno. A reply with payload_len == -1 is a keep-alive "ping" sent by owserver
# while it is busy (e.g. slow bus) and must be skipped. If the client sets FLG_PERSISTENCE and the server
# echoes it in its reply, the TCP connection can be reused for the next request.
#
# See: https://owfs.org/index_php_page_owserver-protocol.html
#

import asyncio
import os
import struct

# Message types
MSG_ERROR = 0
MSG_NOP = 1
MSG_READ = 2
MSG_WRITE = 3
MSG_DIR = 4
MSG_SIZE = 5
MSG_PRESENCE = 6
MSG_DIRALL = 7
MSG_GET = 8
MSG_DIRALLSLASH = 9
MSG_GETSLASH = 10

# Flags
FLG_BUS_RET = 0x00000002
FLG_PERSISTENCE = 0x00000004
FLG_ALIAS = 0x00000008
FLG_SAFEMODE = 0x00000010
FLG_UNCACHED = 0x00000020
FLG_OWNET = 0x00000100

TEMP_SCALE_FLAGS = {'C': 0x00000, 'F': 0x10000, 'K': 0x20000, 'R': 0x30000}
PRESSURE_SCALE_FLAGS = {'mbar': 0x000000, 'atm': 0x040000, 'mmHg': 0x080000,
                        'inHg': 0x0C0000, 'psi': 0x100000, 'Pa': 0x140000}

HEADER = struct.Struct('>iiiiii')
HEADER_SIZE = HEADER.size
MAX_PAYLOAD = 65536
DEFAULT_READ_SIZE = 8192


class OwError(Exception):
    """owserver answered a request with an error code (e.g. device not present)."""

    def __init__(self, errno_: int, path: str):
        self.errno = errno_
        self.path = path
        try:
            text = os.strerror(errno_)
        except ValueError:
            text = 'unknown error'
        super().__init__(f'owserver error {errno_} ({text}) for "{path}"')


class OwConnectionError(Exception):
    """Communication with owserver failed (connect, timeout, broken connection, protocol violation)."""


class OwProtocolError(OwConnectionError):
    """owserver sent something we do not understand."""


DEFAULT_PORT = 4304


def _path_bytes(path: str) -> bytes:
    return path.encode('utf-8') + b'\x00'


class OwServerClient:

    def __init__(self, host: str = 'localhost', port: int = DEFAULT_PORT, timeout: float = 5.0,
                 persistent: bool = True, temp_scale: str = 'C', pressure_scale: str = 'mbar',
                 extra_flags: int = 0):
        if temp_scale not in TEMP_SCALE_FLAGS:
            raise ValueError(f'Unknown temperature scale "{temp_scale}" (use one of {", ".join(TEMP_SCALE_FLAGS)})')
        if pressure_scale not in PRESSURE_SCALE_FLAGS:
            raise ValueError(f'Unknown pressure scale "{pressure_scale}"')
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self.persistent = persistent
        self.flags = FLG_OWNET | TEMP_SCALE_FLAGS[temp_scale] | PRESSURE_SCALE_FLAGS[pressure_scale] | extra_flags
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()

    def __str__(self) -> str:
        return f'owserver {self.host}:{self.port}'

    #------------------------------------------------------------------------------------------------------------------
    # Public API
    #

    async def ping(self) -> None:
        """Send a NOP. Raises OwConnectionError if owserver is unreachable."""
        ret, _ = await self._request(MSG_NOP, b'')
        if ret < 0:
            raise OwError(-ret, '')

    async def read(self, path: str, size: int = DEFAULT_READ_SIZE, offset: int = 0) -> bytes:
        ret, data = await self._request(MSG_READ, _path_bytes(path), size=size, offset=offset)
        if ret < 0:
            raise OwError(-ret, path)
        return data

    async def read_str(self, path: str) -> str:
        return (await self.read(path)).decode('latin-1')

    async def write(self, path: str, data: bytes | str, offset: int = 0) -> None:
        if isinstance(data, str):
            data = data.encode('latin-1')
        ret, _ = await self._request(MSG_WRITE, _path_bytes(path) + data, size=len(data), offset=offset)
        if ret < 0:
            raise OwError(-ret, path)

    async def dir(self, path: str = '/', slash: bool = True, bus: bool = False) -> list[str]:
        """List a directory. Entries are full paths; directories end with '/' if slash is True."""
        flags = (self.flags | FLG_BUS_RET) if bus else (self.flags & ~FLG_BUS_RET)
        msg = MSG_DIRALLSLASH if slash else MSG_DIRALL
        ret, data = await self._request(msg, _path_bytes(path), flags=flags)
        if ret < 0:
            raise OwError(-ret, path)
        text = data.decode('latin-1').rstrip('\x00')
        return [entry for entry in text.split(',') if entry]

    async def present(self, path: str) -> bool:
        ret, _ = await self._request(MSG_PRESENCE, _path_bytes(path))
        return ret == 0

    async def close(self) -> None:
        async with self._lock:
            await self._close_connection()

    #------------------------------------------------------------------------------------------------------------------
    # Protocol implementation
    #

    async def _request(self, msg_type: int, payload: bytes, size: int = 0, offset: int = 0,
                       flags: int | None = None) -> tuple[int, bytes]:
        if flags is None:
            flags = self.flags
        if self.persistent:
            flags |= FLG_PERSISTENCE
        else:
            flags &= ~FLG_PERSISTENCE

        async with self._lock:
            for attempt in (1, 2):
                reused = self._writer is not None
                try:
                    if self._writer is None:
                        await asyncio.wait_for(self._open_connection(), self.timeout)
                    return await asyncio.wait_for(self._transact(msg_type, payload, flags, size, offset), self.timeout)
                except (OSError, EOFError, asyncio.IncompleteReadError, TimeoutError, OwProtocolError) as e:
                    await self._close_connection()
                    if reused and attempt == 1:
                        continue  # A persistent connection might have been closed by owserver meanwhile. Retry once.
                    if isinstance(e, OwProtocolError):
                        raise
                    raise OwConnectionError(f'Communication with {self} failed: {type(e).__name__} {e}') from e
        raise OwConnectionError(f'Communication with {self} failed')  # not reached

    async def _open_connection(self) -> None:
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port)

    async def _close_connection(self) -> None:
        writer = self._writer
        self._reader = self._writer = None
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _transact(self, msg_type: int, payload: bytes, flags: int, size: int, offset: int) -> tuple[int, bytes]:
        reader, writer = self._reader, self._writer
        if reader is None or writer is None:
            raise OwConnectionError(f'Not connected to {self}')
        writer.write(HEADER.pack(0, len(payload), msg_type, flags, size, offset) + payload)
        await writer.drain()

        while True:
            _, payload_len, ret, rflags, rsize, _ = HEADER.unpack(await reader.readexactly(HEADER_SIZE))
            if payload_len == -1:
                continue    # keep-alive ping while owserver is busy
            break

        if payload_len < 0 or payload_len > MAX_PAYLOAD:
            raise OwProtocolError(f'Invalid payload length {payload_len} from {self}')
        data = await reader.readexactly(payload_len) if payload_len > 0 else b''
        if 0 <= rsize < len(data):
            data = data[:rsize]

        if not (self.persistent and (rflags & FLG_PERSISTENCE)):
            await self._close_connection()  # owserver did not grant persistence

        return ret, data
