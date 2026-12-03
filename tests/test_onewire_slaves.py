# Written using Claude Code (https://claude.com/claude-code), see README.md.

import io
import json
import unittest

import onewire2mqtt.config_reader as config_reader
from onewire2mqtt import onewire_slaves
from onewire2mqtt.config_reader import ConfigYaml
from onewire2mqtt.fake_owserver import FakeOwServer
from onewire2mqtt.families import default_references
from onewire2mqtt.home_assistant import HassConnector
from onewire2mqtt.onewire_objects import Device, OwBus
from onewire2mqtt.owserver_client import OwServerClient

from .helpers import component, new_mqtt_client, reset_all


# Memory dumps (pages 0..3) of real devices, read via owserver
SHT11_MEM = bytes.fromhex(
    '34 33 30 00 20 20 20 00 ae 01 52 65 6c 2e 48 75 6d 69 64 69 74 79 20 5b 25 5d 00 00 00 00 00 00'
    '31 37 36 32 00 20 20 00 e2 06 54 65 6d 70 65 72 61 74 75 72 65 20 5b 27 43 5d 00 00 00 00 00 00'
    '34 38 00 20 20 20 20 00 30 00 44 65 77 20 50 6f 69 6e 74 20 5b 27 43 5d 00 00 00 00 00 00 00 00'
    'ff 00 05 31 77 53 2d 73 68 74 31 31 20 56 33 00 00 00 8c 16 84 89 00 00 30 05 84 89 00 00 00 00')
TSL2561_MEM = bytes.fromhex(
    '30 00 20 20 20 20 20 20 20 20 00 4c 75 6d 69 6e 6f 73 2e 5b 6c 75 78 5d 00 00 00 00 00 00 00 00'
    + ' 00' * 64 +
    '00 39 50 01 01 00 00 00 00 31 77 53 2d 74 73 6c 32 35 36 31 20 56 31 00 00 00 00 00 00 00 00 00')
BMP085_MEM = bytes.fromhex(
    '39 36 34 36 33 00 20 20 20 20 00 50 72 65 73 73 75 72 65 5b 70 61 73 63 61 6c 5d 00 cf 78 01 00'
    '31 37 35 00 20 20 20 20 20 20 00 54 65 6d 70 65 72 61 74 75 72 65 5b 27 43 5d 00 00 af 00 00 00'
    'a5 1f 0b fb 4b c7 0e 87 20 62 52 58 7a 15 45 00 00 80 bd d4 80 09 ed 0a 00 00 00 00 00 00 00 00'
    '00 03 c8 26 05 00 ef 74 31 77 53 2d 62 6d 70 30 38 35 20 56 31 00 00 00 00 00 00 00 00 00 00 00')
# Page 0 of the BMP085 as once read with a bit error (bit stream shifted from byte 13 on)
BMP085_CORRUPT_PAGE0 = bytes.fromhex(
    '39 36 34 35 39 00 20 20 20 20 00 50 72 9d cd cd d5 c9 95 6d c1 85 cd 8d 85 b1 75 01 38 e3 05 00')


class TestDecoding(unittest.TestCase):

    def parse(self, ow_id: str) -> onewire_slaves.SlaveId:
        sid = onewire_slaves.parse_id(ow_id)
        assert sid is not None, ow_id
        return sid

    def test_parse_id(self):
        sid = self.parse('23.020301000003')
        self.assertEqual((sid.base_version, sid.device_version, sid.subtype.name), (2, 3, 'sht11'))
        self.assertEqual(sid.model, '1wS-sht11')
        self.assertEqual(self.parse('23.020102000003').subtype.name, 'tsl2561')
        self.assertEqual(self.parse('23.020103000003').subtype.name, 'bmp085')
        self.assertEqual(self.parse('23.020104000004').subtype.name, 'hcsr04')
        self.assertIsNone(onewire_slaves.parse_id('23.5A3F1C000000'))     # a real DS2433
        self.assertIsNone(onewire_slaves.parse_id('23.020100000003'))     # native subtype: no sensor
        self.assertIsNone(onewire_slaves.parse_id('28.020301000003'))

    def test_decode_sht11(self):
        values = onewire_slaves.decode_memory(onewire_slaves.SUBTYPES[1], SHT11_MEM)
        self.assertEqual(values['humidity'], 43.0)
        self.assertEqual(values['temperature'], 17.62)
        self.assertEqual(values['dewpoint'], 4.8)
        self.assertEqual(values['firmware'], '1wS-sht11 V3')
        self.assertEqual((values['measurement-count'], values['heating-count'], values['loop-sleep']), (255, 0, 5))
        self.assertEqual((values['raw-temperature'], values['raw-humidity']), (5772, 1328))
        self.assertEqual(values['raw-temperature-count'], 35204)
        self.assertEqual(values['subtype'], 'sht11')

    def test_decode_tsl2561(self):
        values = onewire_slaves.decode_memory(onewire_slaves.SUBTYPES[2], TSL2561_MEM)
        self.assertEqual(values['illuminance'], 0)
        self.assertEqual((values['i2c-address'], values['sensor-id']), (0x39, 0x50))
        self.assertIs(values['high-gain'], True)
        self.assertEqual(values['firmware'], '1wS-tsl2561 V1')

    def test_decode_bmp085(self):
        values = onewire_slaves.decode_memory(onewire_slaves.SUBTYPES[3], BMP085_MEM)
        self.assertEqual(values['pressure'], 96463)
        self.assertEqual(values['temperature'], 17.5)
        self.assertEqual(values['oversampling'], 3)
        self.assertEqual(values['firmware'], '1wS-bmp085 V1')

    def test_bit_errors_are_detected(self):
        with self.assertRaises(onewire_slaves.OneWireSlaveDataError):
            onewire_slaves.decode_memory(onewire_slaves.SUBTYPES[3], BMP085_CORRUPT_PAGE0 + BMP085_MEM[32:])
        # value and text copy disagree
        mem = bytearray(SHT11_MEM)
        mem[8] ^= 0x04
        with self.assertRaisesRegex(onewire_slaves.OneWireSlaveDataError, 'humidity'):
            onewire_slaves.decode_memory(onewire_slaves.SUBTYPES[1], bytes(mem))
        with self.assertRaises(onewire_slaves.OneWireSlaveDataError):   # wrong layout
            onewire_slaves.decode_memory(onewire_slaves.SUBTYPES[1], BMP085_MEM)

    def test_no_measurement_yet(self):
        subtype = onewire_slaves.SUBTYPES[4]
        values = onewire_slaves.decode_memory(subtype, onewire_slaves.encode_memory(subtype, {}))
        self.assertIsNone(values['distance'])

    def test_encode_matches_firmware(self):
        subtype = onewire_slaves.SUBTYPES[1]
        mem = onewire_slaves.encode_memory(subtype, {'humidity': 43.0, 'temperature': 17.62, 'dewpoint': 4.8}, 3)
        self.assertEqual(mem[:96], SHT11_MEM[:96])

    def test_default_references(self):
        refs = {r['topic']: r for r in default_references('23', 'C', '23.020301000003')}
        self.assertEqual(refs['subtype']['property'], '@1ws:subtype')
        self.assertEqual(refs['humidity']['device_class'], 'humidity')
        self.assertEqual(refs['temperature']['unit_of_measurement'], '°C')
        self.assertEqual(default_references('23', 'C', '23.5A3F1C000000'), [])
        self.assertEqual(default_references('23'), [])
        pressure = {r['topic']: r for r in default_references('23', 'C', '23.020103000003')}['pressure']
        self.assertEqual((pressure['scaling'], pressure['unit_of_measurement']), (0.01, 'hPa'))


class TestSlavePolling(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        reset_all()
        self.memory = {'sht': SHT11_MEM, 'bmp': BMP085_MEM}
        self.server = await FakeOwServer({
            '/23.020301000003/memory': lambda: self.memory['sht'].decode('latin-1'),
            '/23.020103000003/memory': lambda: self.memory['bmp'].decode('latin-1'),
        }).start()
        self.mqttc = new_mqtt_client(topic_base='ow')
        self.bus = OwBus(OwServerClient('127.0.0.1', self.server.port, timeout=2.0))
        self.bus.connected = True

    async def asyncTearDown(self):
        await self.bus.client.close()
        await self.server.stop()

    def configure(self, text: str):
        yaml_dict = ConfigYaml.load(io.StringIO(text))
        ConfigYaml.read_daemon_config(yaml_dict)
        ConfigYaml.read_devices(yaml_dict, 'test.yaml', self.mqttc, self.bus, None)
        self.assertEqual(config_reader.config_error_count, 0)
        for dev in Device.all_devices.values():
            dev.enable()

    async def poll_all(self):
        for dev in Device.all_devices.values():
            dev.invalidate_values()
            for poller in dev.pollers.values():
                await poller.poll()

    async def test_poll_and_publish(self):
        self.configure('Daemon:\n  mqtt-topic: ow\nDevices:\n  - id: 23.020301000003\n    name: bath\n  - id: 23.020103000003\n')
        await self.poll_all()
        mqc = self.mqttc.mqc
        self.assertEqual(mqc.last('ow/23.020301000003/connected'), 'online')
        self.assertEqual(mqc.last('ow/23.020301000003/subtype'), 'sht11')
        self.assertEqual(mqc.last('ow/23.020301000003/humidity'), '43')
        self.assertEqual(mqc.last('ow/23.020301000003/temperature'), '17.62')
        self.assertEqual(mqc.last('ow/23.020301000003/dewpoint'), '4.8')
        self.assertEqual(mqc.last('ow/23.020301000003/firmware'), '1wS-sht11 V3')
        self.assertEqual(mqc.last('ow/23.020301000003/type'), 'DS2433')
        self.assertEqual(mqc.last('ow/23.020103000003/subtype'), 'bmp085')
        self.assertEqual(mqc.last('ow/23.020103000003/pressure'), '964.63')
        # one memory read per device and poll serves all references
        reads = [p for t, p in self.server.requests if p.endswith('/memory')]
        self.assertEqual(len(reads), 2)

    async def test_corrupt_read_is_retried(self):
        self.configure('Devices:\n  - id: 23.020103000003\n')
        reads = iter([BMP085_CORRUPT_PAGE0 + BMP085_MEM[32:], BMP085_MEM])
        self.server.tree['/23.020103000003/memory'] = lambda: next(reads).decode('latin-1')
        await self.poll_all()
        self.assertEqual(self.mqttc.mqc.last('ow/23.020103000003/pressure'), '964.63')
        self.assertTrue(Device.all_ids['23.020103000003'].available)

    async def test_persistent_corruption_fails_the_poll(self):
        self.configure('Devices:\n  - id: 23.020103000003\n')
        self.memory['bmp'] = BMP085_CORRUPT_PAGE0 + BMP085_MEM[32:]
        await self.poll_all()
        self.assertIsNone(self.mqttc.mqc.last('ow/23.020103000003/pressure'))
        self.assertFalse(Device.all_ids['23.020103000003'].available)

    async def test_home_assistant_discovery(self):
        self.configure('Daemon:\n  mqtt-topic: ow\n  extended-topics: true\nDevices:\n  - id: 23.020301000003\n    name: bath\n')
        HassConnector.publish_hass_autodiscovery(self.mqttc)
        pubs = self.mqttc.mqc.payloads()
        humi = component(pubs, '23_020301000003', 'humidity', 'sensor')
        self.assertEqual(humi['state_topic'], 'ow/23.020301000003/humidity')
        self.assertEqual((humi['device_class'], humi['unit_of_measurement'], humi['state_class']),
                         ('humidity', '%', 'measurement'))
        device = json.loads(pubs['homeassistant/device/23_020301000003/config'])['device']
        self.assertEqual(device['model'], '1wS-sht11 (SHT11 humidity sensor)')
        self.assertEqual(device['sw_version'], 'V3 (base V2)')
        self.assertNotIn('hw_version', device)
        dew = component(pubs, '23_020301000003', 'dewpoint', 'sensor')
        self.assertEqual((dew['device_class'], dew['unit_of_measurement']), ('temperature', '°C'))
        raw = component(pubs, '23_020301000003', 'raw-humidity', 'sensor')
        self.assertEqual(raw['entity_category'], 'diagnostic')
        self.assertIs(raw['enabled_by_default'], False)
        subtype = component(pubs, '23_020301000003', 'subtype', 'sensor')
        self.assertEqual(subtype['state_topic'], 'ow/23.020301000003/subtype')

    def test_config_errors(self):
        for text in ('Devices:\n  - id: 23.5A3F1C000000\n    References:\n      - property: "@1ws:humidity"\n',
                     'Devices:\n  - id: 23.020301000003\n    References:\n      - property: "@1ws:nonsense"\n'):
            reset_all()
            yaml_dict = ConfigYaml.load(io.StringIO(text))
            ConfigYaml.read_daemon_config(yaml_dict)
            ConfigYaml.read_devices(yaml_dict, 'test.yaml', self.mqttc, self.bus, None)
            self.assertEqual(config_reader.config_error_count, 1, text)


class TestDefaultFormat(unittest.TestCase):

    def test_default_format_str_formats_floats_only(self):
        reset_all()
        mqttc = new_mqtt_client(topic_base='ow')
        yaml_dict = ConfigYaml.load(io.StringIO("""
Devices:
  - id: 23.020301000003
    Default-format-str: "%.2f"
    References:
      - property: "@1ws:humidity"
      - property: "@1ws:raw-humidity"
      - property: "@1ws:loop-sleep"
        format-str: "%03d"
      - property: "@1ws:raw-humidity-count"
        scaling: 0.5
"""))
        ConfigYaml.read_daemon_config(yaml_dict)
        ConfigYaml.read_devices(yaml_dict, 'test.yaml', mqttc, OwBus(OwServerClient('127.0.0.1', 1)), None)
        refs = Device.all_ids['23.020301000003'].references
        render = lambda topic, value: refs[topic].render(refs[topic].transform(value))
        self.assertEqual(render('humidity', 43.0), '43.00')
        self.assertEqual(render('raw-humidity', 1328), '1328')              # int: default format not applied
        self.assertEqual(render('loop-sleep', 5), '005')                    # explicit format: always applied
        self.assertEqual(render('raw-humidity-count', 35205), '17602.50')   # scaled to float: formatted


class TestExtendedTopics(unittest.TestCase):

    def topics(self, text: str, ow_id: str) -> set[str]:
        reset_all()
        yaml_dict = ConfigYaml.load(io.StringIO(text))
        ConfigYaml.read_daemon_config(yaml_dict)
        ConfigYaml.read_devices(yaml_dict, 'test.yaml', new_mqtt_client(), OwBus(OwServerClient('127.0.0.1', 1)), None)
        self.assertEqual(config_reader.config_error_count, 0)
        return set(Device.all_ids[ow_id].references)

    def test_default_leaves_out_extended_topics(self):
        topics = self.topics('Devices:\n  - id: 23.020301000003\n', '23.020301000003')
        self.assertEqual(topics, {'address', 'type', 'subtype', 'humidity', 'temperature', 'dewpoint', 'firmware'})
        self.assertEqual(self.topics('Devices:\n  - id: 23.020102000003\n', '23.020102000003'),
                         {'address', 'type', 'subtype', 'illuminance', 'firmware'})
        self.assertEqual(self.topics('Devices:\n  - id: 23.020103000003\n', '23.020103000003'),
                         {'address', 'type', 'subtype', 'pressure', 'temperature', 'firmware'})
        self.assertEqual(self.topics('Devices:\n  - id: 23.020104000004\n', '23.020104000004'),
                         {'address', 'type', 'subtype', 'distance', 'firmware'})
        self.assertTrue({'measurement-count', 'loop-sleep'} <= self.topics(
            'Devices:\n  - id: 23.020104000004\n    extended-topics: true\n', '23.020104000004'))

    def test_daemon_switch_and_device_override(self):
        full = self.topics('Daemon:\n  extended-topics: true\nDevices:\n  - id: 23.020301000003\n', '23.020301000003')
        self.assertTrue({'raw-humidity', 'status-register', 'last-error', 'heating-count'} <= full)
        self.assertEqual(len(full), 3 + 13)    # address, type, subtype + all sht11 fields
        off = self.topics('Daemon:\n  extended-topics: true\nDevices:\n  - id: 23.020301000003\n    extended-topics: false\n',
                          '23.020301000003')
        self.assertNotIn('raw-humidity', off)
        on = self.topics('Devices:\n  - id: 23.020103000003\n    extended-topics: true\n', '23.020103000003')
        self.assertTrue({'last-error', 'oversampling', 'raw-pressure', 'raw-temperature'} <= on)

    def test_single_extended_topic_explicitly(self):
        topics = self.topics('Devices:\n  - id: 23.020301000003\n    use-family-defaults: true\n'
                             '    References:\n      - property: "@1ws:last-error"\n', '23.020301000003')
        self.assertIn('last-error', topics)
        self.assertNotIn('raw-humidity', topics)


class TestTopicLayout(unittest.TestCase):

    def test_values_on_device_level_and_reserved_topics(self):
        mqttc = new_mqtt_client(topic_base='ow')
        self.assertEqual(mqttc.get_topic_reference_state('28.000000000001', 'temperature'), 'ow/28.000000000001/temperature')
        self.assertEqual(mqttc.get_topic_reference_set('28.000000000001', 'pio-a'), 'ow/28.000000000001/set/pio-a')
        self.assertEqual(mqttc.parse_set_topic('ow/28.000000000001/set/pio-a'), ('28.000000000001', 'pio-a'))
        self.assertIsNone(mqttc.parse_set_topic('ow/28.000000000001/pio-a'))
        for topic in ('name', 'connected', 'set', 'diagnostics'):
            reset_all()
            yaml_dict = ConfigYaml.load(io.StringIO(
                f'Devices:\n  - id: 28.000000000001\n    References:\n      - property: temperature\n        topic: {topic}\n'))
            ConfigYaml.read_daemon_config(yaml_dict)
            ConfigYaml.read_devices(yaml_dict, 'test.yaml', mqttc, OwBus(OwServerClient('127.0.0.1', 1)), None)
            self.assertEqual(config_reader.config_error_count, 1, topic)


class TestBounds(unittest.TestCase):

    def mem(self, code: int, **values) -> bytes:
        return onewire_slaves.encode_memory(onewire_slaves.SUBTYPES[code], values)

    def test_bounds(self):
        cases = {   # subtype: (field, inside values, outside values)
            1: [('humidity', (0.0, 100.0), (100.1,)), ('temperature', (-30.0, 60.0), (-30.01, 60.01)),
                ('dewpoint', (-40.0, 40.0), (-40.1, 40.1))],
            2: [('illuminance', (0, 40000), (40001,))],
            3: [('pressure', (80000, 110000), (79999, 110001)), ('temperature', (-30.0, 60.0), (-30.1, 60.1))],
            4: [('distance', (2, 400), (0, 1, 401))],
        }
        for code, fields in cases.items():
            subtype = onewire_slaves.SUBTYPES[code]
            for name, inside, outside in fields:
                for value in inside:
                    self.assertEqual(onewire_slaves.decode_memory(subtype, self.mem(code, **{name: value}))[name], value)
                for value in outside:
                    with self.assertRaisesRegex(onewire_slaves.OneWireSlaveDataError, f'{name}: value .* outside', msg=f'{subtype.name} {name}={value}'):
                        onewire_slaves.decode_memory(subtype, self.mem(code, **{name: value}))

    def test_diagnostics_and_missing_values_unbounded(self):
        values = onewire_slaves.decode_memory(onewire_slaves.SUBTYPES[1], self.mem(1, **{'raw-humidity': 65535}))
        self.assertEqual(values['raw-humidity'], 65535)
        self.assertIsNone(values['humidity'])                   # not measured yet: no bounds check


class TestBoundsPolling(unittest.IsolatedAsyncioTestCase):

    async def test_out_of_bounds_fails_the_poll_and_takes_the_device_offline(self):
        reset_all()
        subtype = onewire_slaves.SUBTYPES[4]
        memory = {'mem': onewire_slaves.encode_memory(subtype, {'distance': 123})}
        server = await FakeOwServer({'/23.020104000004/memory': lambda: memory['mem'].decode('latin-1')}).start()
        mqttc = new_mqtt_client(topic_base='ow')
        bus = OwBus(OwServerClient('127.0.0.1', server.port, timeout=2.0))
        bus.connected = True
        try:
            yaml_dict = ConfigYaml.load(io.StringIO('Devices:\n  - id: 23.020104000004\n'))
            ConfigYaml.read_daemon_config(yaml_dict)
            ConfigYaml.read_devices(yaml_dict, 'test.yaml', mqttc, bus, None)
            dev = Device.all_ids['23.020104000004']
            dev.enable()
            async def poll():
                dev.invalidate_values()                         # as if the cache window had passed
                for poller in dev.pollers.values():
                    await poller.poll()
            def memory_reads():
                return sum(1 for _, p in server.requests if p.endswith('/memory'))
            await poll()
            self.assertEqual(mqttc.mqc.last('ow/23.020104000004/distance'), '123')
            self.assertEqual(mqttc.mqc.last('ow/23.020104000004/connected'), 'online')

            memory['mem'] = onewire_slaves.encode_memory(subtype, {'distance': 0})      # 0 cm: no echo
            reads = memory_reads()
            await poll()
            self.assertEqual(memory_reads() - reads, 2)          # retried once, then shared by all references
            self.assertEqual(mqttc.mqc.last('ow/23.020104000004/connected'), 'online')  # single failures tolerated
            await poll(); await poll()
            self.assertFalse(dev.enabled)                        # max-consecutive-failures reached
            self.assertEqual(mqttc.mqc.last('ow/23.020104000004/connected'), 'offline')
            self.assertEqual(mqttc.mqc.last('ow/23.020104000004/distance'), '123')      # 0 never published

            memory['mem'] = onewire_slaves.encode_memory(subtype, {'distance': 250})
            dev.enable()
            await poll()
            self.assertEqual(mqttc.mqc.last('ow/23.020104000004/distance'), '250')
            self.assertEqual(mqttc.mqc.last('ow/23.020104000004/connected'), 'online')
        finally:
            await bus.client.close()
            await server.stop()
