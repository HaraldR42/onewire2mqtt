# Written using Claude Code (https://claude.com/claude-code), see README.md.

import errno
import unittest

from onewire2mqtt.fake_owserver import FakeOwServer
from onewire2mqtt.owserver_client import OwServerClient, OwError, OwConnectionError, MSG_READ


TREE = {
    '/28.000000000001/temperature': '     21.5625',
    '/28.000000000001/type': 'DS18B20',
    '/3A.000000000004/PIO.A': '0',
    '/3A.000000000004/sensed.A': '0',
}


class TestOwServerClient(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.server = await FakeOwServer(dict(TREE)).start()
        self.client = OwServerClient('127.0.0.1', self.server.port, timeout=2.0)

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.stop()

    async def test_ping(self):
        await self.client.ping()

    async def test_read(self):
        self.assertEqual(await self.client.read('/28.000000000001/temperature'), b'     21.5625')
        self.assertEqual(await self.client.read_str('/28.000000000001/type'), 'DS18B20')

    async def test_read_missing_raises_enoent(self):
        with self.assertRaises(OwError) as ctx:
            await self.client.read('/28.FFFFFFFFFFFF/temperature')
        self.assertEqual(ctx.exception.errno, errno.ENOENT)

    async def test_write(self):
        await self.client.write('/3A.000000000004/PIO.A', b'1')
        self.assertEqual(self.server.tree['/3A.000000000004/PIO.A'], '1')
        self.assertEqual(await self.client.read_str('/3A.000000000004/sensed.A'), '1')

    async def test_dir(self):
        entries = await self.client.dir('/')
        self.assertIn('/28.000000000001/', entries)
        self.assertIn('/3A.000000000004/', entries)
        self.assertEqual(sorted(await self.client.dir('/28.000000000001', slash=False)),
                         ['/28.000000000001/temperature', '/28.000000000001/type'])

    async def test_present(self):
        self.assertTrue(await self.client.present('/28.000000000001'))
        self.assertFalse(await self.client.present('/28.FFFFFFFFFFFF'))

    async def test_persistent_connection_is_reused(self):
        for _ in range(5):
            await self.client.read('/28.000000000001/temperature')
        self.assertEqual(self.server.connections, 1)

    async def test_non_persistent(self):
        client = OwServerClient('127.0.0.1', self.server.port, persistent=False)
        for _ in range(3):
            await client.read('/28.000000000001/temperature')
        self.assertEqual(self.server.connections, 3)
        await client.close()

    async def test_reconnect_after_server_closed_connection(self):
        await self.client.read('/28.000000000001/temperature')
        # simulate owserver dropping the persistent connection
        assert self.client._writer is not None
        self.client._writer.transport.abort()
        self.assertEqual(await self.client.read('/28.000000000001/type'), b'DS18B20')

    async def test_keepalive_ping_is_skipped(self):
        self.server.ping_before_reply = True
        self.assertEqual(await self.client.read('/28.000000000001/type'), b'DS18B20')

    async def test_uncached_path(self):
        self.assertEqual(await self.client.read('/uncached/28.000000000001/type'), b'DS18B20')
        self.assertEqual(self.server.requests[-1], (MSG_READ, '/28.000000000001/type'))

    async def test_connection_refused(self):
        await self.server.stop()
        client = OwServerClient('127.0.0.1', self.server.port, timeout=1.0)
        with self.assertRaises(OwConnectionError):
            await client.ping()

    def test_invalid_temp_scale(self):
        with self.assertRaises(ValueError):
            OwServerClient(temp_scale='X')
