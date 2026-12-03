# Written using Claude Code (https://claude.com/claude-code), see README.md.

import asyncio
import io
import json
import os
import unittest

import onewire2mqtt.config_reader as config_reader
from onewire2mqtt.config_reader import ConfigYaml, ConfigSource
from onewire2mqtt.discovery import DeviceDiscoverer, scan_bus
from onewire2mqtt.fake_owserver import FakeOwServer
from onewire2mqtt.globals import daemon_opts
from onewire2mqtt.home_assistant import HassConnector
from onewire2mqtt.onewire_objects import Device, OwBus, OwWriter, SimultaneousTemperaturePoller
from onewire2mqtt.owserver_client import OwServerClient

from .helpers import component, new_mqtt_client, reset_all


CONFIG = """
Daemon:
  mqtt-topic: ow
  poll-rate: 10
  publish-seconds: 300

Devices:
  - id: 28-000000000001          # linux w1 notation is accepted
    name: living-room
    suggested_area: Living Room
    # no References -> family defaults (temperature)

  - id: 3A.000000000004
    name: garage-door
    Default-hass_entity_type: binary_sensor
    References:
      - property: sensed.A
        topic: door
        device_class: door
      - property: PIO.B
        writeable: true
        hass_entity_type: switch

  - id: 26.000000000003
    name: cellar
    use-family-defaults: true
    References:
      - topic: vad
        enabled: false
      - property: humidity
        format-str: "%.0f"
        hass_entity_type: sensor
        unit_of_measurement: "%"
      - topic: temperature
        offset: -0.5
"""


def load(text: str) -> dict:
    return ConfigYaml.load(io.StringIO(text))


class TestConfig(unittest.TestCase):

    def setUp(self):
        reset_all()
        self.mqttc = new_mqtt_client(topic_base='ow')
        self.bus = OwBus(OwServerClient('127.0.0.1', 1))

    def read(self, text: str, simul=None):
        yaml_dict = load(text)
        ConfigYaml.read_daemon_config(yaml_dict)
        ConfigYaml.read_devices(yaml_dict, 'test.yaml', self.mqttc, self.bus, simul)
        return yaml_dict

    def test_full_config(self):
        self.read(CONFIG)
        self.assertEqual(config_reader.config_error_count, 0)
        self.assertEqual(daemon_opts['poll-rate'], 10)
        self.assertEqual(set(Device.all_devices), {'living-room', 'garage-door', 'cellar'})

        living = Device.all_devices['living-room']
        self.assertEqual(living.ow_id, '28.000000000001')
        self.assertEqual(list(living.references), ['address', 'type', 'temperature', 'alarm', 'temphigh', 'templow', 'power'])
        self.assertTrue(living.references['address'].static)
        self.assertEqual(living.references['temperature'].invalid_values, [85.0])
        self.assertEqual(living.ha_properties['suggested_area'], 'Living Room')

        garage = Device.all_devices['garage-door']
        self.assertEqual(set(garage.references), {'address', 'type', 'door', 'pio-b'})   # explicit refs + common ones
        self.assertEqual(garage.references['door'].hass_entity_type, 'binary_sensor')
        self.assertEqual(garage.references['pio-b'].hass_entity_type, 'switch')
        self.assertTrue(garage.references['pio-b'].is_writeable)

        cellar = Device.all_devices['cellar']
        self.assertEqual(set(cellar.references), {'address', 'type', 'temperature', 'vdd', 'humidity'})
        self.assertEqual(cellar.references['temperature'].offset, -0.5)
        self.assertEqual(cellar.references['temperature'].ha_properties['device_class'], 'temperature')

    def test_unknown_options_are_errors(self):
        self.read("""
Devices:
  - id: 28.000000000001
    colour: blue
    References:
      - property: temperature
        flavour: vanilla
""")
        self.assertEqual(config_reader.config_error_count, 2)

    def test_missing_and_invalid_id(self):
        self.read("""
Devices:
  - name: no-id
  - id: 99.123
""")
        self.assertEqual(config_reader.config_error_count, 2)

    def test_duplicate_device(self):
        self.read("""
Devices:
  - id: 28.000000000001
  - id: 28.000000000001
    name: other
""")
        self.assertEqual(config_reader.config_error_count, 1)

    def test_unknown_section(self):
        load("Deamon:\n  x: 1\n")
        self.assertEqual(config_reader.config_error_count, 1)

    def test_env_tag(self):
        os.environ['OW2M_TEST_PASS'] = 's3cret'
        yaml_dict = load("Daemon:\n  mqtt-pass: !env OW2M_TEST_PASS\n  mqtt-host: !env OW2M_UNSET_VAR:broker\n")
        ConfigYaml.read_daemon_config(yaml_dict)
        self.assertEqual(daemon_opts['mqtt-pass'], 's3cret')
        self.assertEqual(daemon_opts['mqtt-host'], 'broker')

    def test_numeric_ids_stay_strings(self):
        yaml_dict = load("Devices:\n  - id: 28.000000000010\n  - id: 01.000000000006\n  - id: 28-000000000020\nDiscovery:\n  exclude: [10.000000000100]\n")
        self.assertEqual([d['id'] for d in yaml_dict['Devices']], ['28.000000000010', '01.000000000006', '28-000000000020'])
        self.assertEqual(ConfigYaml.get_discovery_template(yaml_dict)[1], {'10.000000000100'})
        self.assertEqual(load("Daemon:\n  poll-rate: 12.5\n")['Daemon']['poll-rate'], 12.5)

    def test_disabled_device(self):
        self.read("Devices:\n  - id: 28.000000000001\n    enabled: false\n")
        self.assertEqual(len(Device.all_devices), 0)
        self.assertIn('28.000000000001', config_reader.disabled_ids)

    def test_simultaneous_assignment(self):
        simul = SimultaneousTemperaturePoller(self.bus, 30)
        self.read("""
Devices:
  - id: 28.000000000001
  - id: 26.000000000003
""", simul)
        self.assertEqual([r.device.name for r in simul.refs], ['28.000000000001'])
        self.assertTrue(simul.refs[0].read_path.endswith('/scratchpad'))
        self.assertEqual(Device.all_devices['26.000000000003'].references['temperature'].read_path, '/26.000000000003/temperature')

    def test_home_assistant_discovery(self):
        self.read(CONFIG)
        HassConnector.publish_hass_autodiscovery(self.mqttc)
        pubs = self.mqttc.mqc.payloads()

        temp = component(pubs, '28_000000000001', 'temperature', 'sensor')
        self.assertEqual(temp['state_topic'], 'ow/28.000000000001/temperature')
        self.assertEqual(temp['unique_id'], 'ow2m-28_000000000001-temperature')
        self.assertEqual(temp['unit_of_measurement'], '°C')
        self.assertEqual(temp['default_entity_id'], 'sensor.ow_living_room_temperature')
        self.assertNotIn('invalid-values', temp)
        self.assertNotIn('device', temp)                    # device, origin, availability: on device level
        self.assertNotIn('availability', temp)
        living = json.loads(pubs['homeassistant/device/28_000000000001/config'])
        self.assertEqual(living['device']['model'], 'DS18B20')
        self.assertEqual(living['device']['serial_number'], '28.000000000001')
        self.assertEqual(living['device']['suggested_area'], 'Living Room')
        self.assertEqual(living['origin']['name'], 'onewire2mqtt')
        self.assertEqual([a['topic'] for a in living['availability']],
                         ['ow/ow2mqtt-test/connected', 'ow/28.000000000001/connected'])
        self.assertEqual(living['availability_mode'], 'all')
        self.assertEqual(sorted(living['components']),
                         ['address', 'alarm', 'power', 'temperature', 'temphigh', 'templow', 'type'])
        # one config per device, nothing in the old single component format
        self.assertEqual(sorted(t for t in pubs if t.startswith('homeassistant/')),
                         ['homeassistant/device/26_000000000003/config', 'homeassistant/device/28_000000000001/config',
                          'homeassistant/device/3A_000000000004/config',
                          'homeassistant/device/ow2m-owserver-127_0_0_1-1/config'])

        # the owserver bridge: published first, identified by the owserver endpoint, referred to by all devices
        bridge_topic = 'homeassistant/device/ow2m-owserver-127_0_0_1-1/config'
        self.assertEqual(next(t for t in self.mqttc.mqc.topics() if t.startswith('homeassistant/')), bridge_topic)
        bridge = json.loads(pubs[bridge_topic])
        self.assertEqual(bridge['device'], {'name': 'owserver on 127.0.0.1:1', 'identifiers': ['ow2m-owserver-127_0_0_1-1'],
                                            'manufacturer': 'OWFS', 'model': 'owserver'})
        self.assertEqual([a['topic'] for a in bridge['availability']], ['ow/ow2mqtt-test/connected'])
        conn = bridge['components']['connected']
        self.assertEqual((conn['platform'], conn['device_class'], conn['state_topic'], conn['payload_on']),
                         ('binary_sensor', 'connectivity', 'ow/ow2mqtt-test/owserver/connected', 'online'))
        self.assertEqual(bridge['components']['host']['state_topic'], 'ow/ow2mqtt-test/owserver/host')
        self.assertEqual(component(pubs, '26_000000000003', 'temperature', 'sensor')['default_entity_id'],
                         'sensor.ow_cellar_temperature')
        self.assertEqual(living['device']['via_device'], 'ow2m-owserver-127_0_0_1-1')

        switch = component(pubs, '3A_000000000004', 'pio-b', 'switch')
        self.assertEqual(switch['command_topic'], 'ow/3A.000000000004/set/pio-b')
        address = component(pubs, '3A_000000000004', 'address', 'sensor')
        self.assertEqual(address['entity_category'], 'diagnostic')
        self.assertEqual(address['state_topic'], 'ow/3A.000000000004/address')
        alarm = component(pubs, '28_000000000001', 'alarm', 'binary_sensor')
        self.assertEqual(alarm['device_class'], 'problem')
        high = component(pubs, '28_000000000001', 'temphigh', 'number')
        self.assertEqual(high['command_topic'], 'ow/28.000000000001/set/temphigh')
        self.assertEqual(high['state_topic'], 'ow/28.000000000001/temphigh')
        self.assertEqual((high['min'], high['max'], high['step']), (-55, 125, 1))
        self.assertEqual(high['unit_of_measurement'], '°C')
        self.assertEqual(high['entity_category'], 'config')
        door = component(pubs, '3A_000000000004', 'door', 'binary_sensor')
        self.assertEqual(door['device_class'], 'door')
        self.assertNotIn('command_topic', door)


class TestPolling(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        reset_all()
        self.server = await FakeOwServer({
            '/28.000000000001/temperature': '     21.5625',
            '/28.000000000001/power': '1',
            '/28.000000000002/power': '1',
            '/28.000000000001/latesttemp': '     20.0',
            '/28.000000000002/temperature': '     85',
            '/3A.000000000004/PIO.A': '0',
            '/3A.000000000004/sensed.A': '0',
            '/1D.000000000005/counter.A': '   1000',
            '/01.000000000006/id': '000000000006',
            '/simultaneous/temperature': '0',
        }).start()
        self.mqttc = new_mqtt_client(topic_base='ow')
        self.bus = OwBus(OwServerClient('127.0.0.1', self.server.port, timeout=2.0))
        self.bus.connected = True

    async def asyncTearDown(self):
        await self.bus.client.close()
        await self.server.stop()

    def configure(self, text: str, simul=None):
        yaml_dict = ConfigYaml.load(io.StringIO(text))
        ConfigYaml.read_daemon_config(yaml_dict)
        ConfigYaml.read_devices(yaml_dict, 'test.yaml', self.mqttc, self.bus, simul)
        self.assertEqual(config_reader.config_error_count, 0)
        for dev in Device.all_devices.values():
            dev.enable()

    async def poll_all(self):
        for dev in Device.all_devices.values():
            for poller in dev.pollers.values():
                await poller.poll()

    async def test_poll_and_publish(self):
        self.configure("""
Devices:
  - id: 28.000000000001
    name: t1
    References:
      - property: temperature
        format-str: "%.1f"
  - id: 1D.000000000005
    name: cnt
    References:
      - property: counter.A
        scaling: 0.01
  - id: 01.000000000006
    name: key
""")
        await self.poll_all()
        mqc = self.mqttc.mqc
        self.assertEqual(mqc.last('ow/28.000000000001/connected'), 'online')
        self.assertEqual(mqc.last('ow/28.000000000001/temperature'), '21.6')
        self.assertEqual(mqc.last('ow/1D.000000000005/counter-a'), '10')
        self.assertEqual(mqc.last('ow/01.000000000006/present'), 'ON')

        # unchanged values are not published again ...
        count = len(mqc.published)
        await self.poll_all()
        self.assertEqual(len(mqc.published), count)
        # ... unless they change
        self.server.tree['/28.000000000001/temperature'] = '22.04'
        await self.poll_all()
        self.assertEqual(mqc.last('ow/28.000000000001/temperature'), '22.0')

    async def test_address_type_and_alarm(self):
        self.server.tree['/28.000000000001/temphigh'] = '25'
        self.server.tree['/28.000000000001/templow'] = '10'
        self.configure("Devices:\n  - id: 28.000000000001\n    name: t1\n  - id: 1D.000000000005\n    name: cnt\n    References: []\n")
        await self.poll_all()
        mqc = self.mqttc.mqc
        address = mqc.last('ow/28.000000000001/address')
        assert address is not None
        self.assertEqual(address, '28000000000001' + address[-2:])
        self.assertEqual(mqc.last('ow/28.000000000001/type'), 'DS18B20')
        self.assertEqual(mqc.last('ow/28.000000000001/alarm'), 'OFF')
        self.assertEqual(mqc.last('ow/1D.000000000005/type'), 'DS2423')       # also with explicit (empty) References

        # a numeric default format must not break booleans and strings
        for ref in Device.all_devices['t1'].references.values():
            ref.format_str = '%.2f'
            ref.invalidate()
        self.server.tree['/28.000000000001/temperature'] = '21.5'
        await self.poll_all()
        self.assertEqual(mqc.last('ow/28.000000000001/temperature'), '21.50')
        self.assertEqual(mqc.last('ow/28.000000000001/alarm'), 'OFF')
        self.assertEqual(mqc.last('ow/28.000000000001/type'), 'DS18B20')

        self.server.tree['/28.000000000001/temperature'] = '30.0'      # above temphigh
        self.bus._alarm_cache = None
        await self.poll_all()
        self.assertEqual(mqc.last('ow/28.000000000001/alarm'), 'ON')

        # static values are read from owserver only once
        reads = [p for t, p in self.server.requests if p.endswith('/address')]
        await self.poll_all()
        self.assertEqual([p for t, p in self.server.requests if p.endswith('/address')], reads)

    async def test_write_alarm_limits(self):
        self.server.tree['/28.000000000001/temphigh'] = '      70'
        self.server.tree['/28.000000000001/templow'] = '     -10'
        self.configure("Devices:\n  - id: 28.000000000001\n    name: t1\n")
        await self.poll_all()
        mqc = self.mqttc.mqc
        self.assertEqual(mqc.last('ow/28.000000000001/temphigh'), '70')
        self.assertEqual(mqc.last('ow/28.000000000001/templow'), '-10')

        writer = OwWriter(self.mqttc)
        await writer.handle_set_request('ow/28.000000000001/set/temphigh', b'60.0')      # HA number sends floats
        self.assertEqual(self.server.tree['/28.000000000001/temphigh'], '60')
        self.assertEqual(mqc.last('ow/28.000000000001/temphigh'), '60')            # read back, not the cached 70
        await self.poll_all()
        self.assertEqual(mqc.last('ow/28.000000000001/temphigh'), '60')

    async def test_alarm_and_static_refs_do_not_make_missing_device_online(self):
        simul = SimultaneousTemperaturePoller(self.bus, 30, conversion_time=0.01)
        self.configure("Devices:\n  - id: 28.0000000000FF\n    name: gone\n", simul)
        dev = Device.all_devices['gone']
        await self.poll_all()   # device poller holds address, type, alarm only (temperature is simultaneous)
        await simul.poll()
        self.assertFalse(dev.available)
        self.assertIsNone(self.mqttc.mqc.last('ow/28.0000000000FF/connected'))

    async def test_power_on_reset_value_is_ignored(self):
        self.configure("Devices:\n  - id: 28.000000000002\n    name: t2\n")
        await self.poll_all()
        self.assertIsNone(self.mqttc.mqc.last('ow/28.000000000002/temperature'))
        self.assertEqual(Device.all_devices['t2'].consec_fail_cnt, 0)

    async def test_missing_device_is_never_online(self):
        self.configure("Devices:\n  - id: 28.0000000000FF\n    name: gone\n")
        dev = Device.all_devices['gone']
        self.assertIsNone(self.mqttc.mqc.last('ow/28.0000000000FF/connected'))    # owserver up, but not reported online yet
        for _ in range(daemon_opts['max-consecutive-failures']):
            await self.poll_all()
        self.assertFalse(dev.enabled)
        self.assertFalse(dev.available)
        dev.enable()                                                    # retry after back-off ...
        await self.poll_all()
        self.assertNotIn(('ow/28.0000000000FF/connected', 'online'), [(t, p) for t, p, _ in self.mqttc.mqc.published])
        dev.publish_availability()                                      # as done on (re)connect to the broker
        self.assertEqual(self.mqttc.mqc.last('ow/28.0000000000FF/connected'), 'offline')

    async def test_device_goes_offline_and_comes_back(self):
        self.configure("Devices:\n  - id: 28.000000000001\n    name: t1\n")
        dev = Device.all_devices['t1']
        await self.poll_all()
        self.assertEqual(self.mqttc.mqc.last('ow/28.000000000001/connected'), 'online')
        temp = self.server.tree.pop('/28.000000000001/temperature')    # unplug
        for _ in range(daemon_opts['max-consecutive-failures'] - 1):
            await self.poll_all()
        self.assertEqual(self.mqttc.mqc.last('ow/28.000000000001/connected'), 'online')    # tolerates single failures
        await self.poll_all()
        self.assertEqual(self.mqttc.mqc.last('ow/28.000000000001/connected'), 'offline')
        dev.enable()                                                    # retry: still unplugged
        self.assertEqual(self.mqttc.mqc.last('ow/28.000000000001/connected'), 'offline')
        self.server.tree['/28.000000000001/temperature'] = temp         # plug in again
        await self.poll_all()
        self.assertEqual(self.mqttc.mqc.last('ow/28.000000000001/connected'), 'online')

    async def test_topics_use_id_and_name_is_published_on_availability_change(self):
        self.configure("Devices:\n  - id: 28.000000000001\n    name: Living Room\n")
        dev = Device.all_devices['Living Room']
        mqc = self.mqttc.mqc
        names = lambda: [(p, r) for t, p, r in mqc.published if t == 'ow/28.000000000001/name']
        self.assertEqual(names(), [])                       # not yet online: nothing published
        await self.poll_all()
        self.assertEqual(mqc.last('ow/28.000000000001/connected'), 'online')
        self.assertEqual(names(), [('Living Room', True)])  # retained
        self.assertTrue(all('Living Room' not in t for t in mqc.topics()))
        await self.poll_all()
        self.assertEqual(len(names()), 1)                   # unchanged availability: not published again
        dev.disable()
        self.assertEqual(mqc.last('ow/28.000000000001/connected'), 'offline')
        self.assertEqual(len(names()), 2)                   # offline: published again
        writer = OwWriter(self.mqttc)
        self.server.tree['/28.000000000001/temphigh'] = '70'
        dev.enable()
        await writer.handle_set_request('ow/28.000000000001/set/temphigh', b'50')
        self.assertEqual(self.server.tree['/28.000000000001/temphigh'], '50')

    async def test_presence_only_device(self):
        self.configure("""
Devices:
  - id: 3A.000000000004
    name: out-only
    References:
      - property: PIO.A
        readable: false
        writeable: true
  - id: 3A.0000000000FF
    name: out-missing
    References:
      - property: PIO.A
        readable: false
        writeable: true
""")
        async with asyncio.TaskGroup() as tg:
            for dev in Device.all_devices.values():
                dev.start(tg)
                for p in dev.pollers.values():
                    if p.runtask is not None:
                        p.runtask.cancel()
        await self.poll_all()
        self.assertEqual(self.mqttc.mqc.last('ow/3A.000000000004/connected'), 'online')
        self.assertIsNone(self.mqttc.mqc.last('ow/3A.0000000000FF/connected'))

    async def test_write_via_mqtt(self):
        self.configure("""
Devices:
  - id: 3A.000000000004
    name: io
""")
        writer = OwWriter(self.mqttc)
        await writer.handle_set_request('ow/3A.000000000004/set/pio-a', b'ON')
        self.assertEqual(self.server.tree['/3A.000000000004/PIO.A'], '1')
        self.assertEqual(self.mqttc.mqc.last('ow/3A.000000000004/pio-a'), 'ON')    # read back and published
        await writer.handle_set_request('ow/3A.000000000004/set/pio-a', b'off')
        self.assertEqual(self.server.tree['/3A.000000000004/PIO.A'], '0')
        # read-only references and unknown topics are rejected without writing
        await writer.handle_set_request('ow/3A.000000000004/set/sensed-a', b'ON')
        await writer.handle_set_request('ow/nodev/set/pio-a', b'ON')
        self.assertEqual(self.server.tree['/3A.000000000004/sensed.A'], '0')

    async def test_simultaneous_conversion(self):
        simul = SimultaneousTemperaturePoller(self.bus, 30, conversion_time=0.01)
        self.configure("Devices:\n  - id: 28.000000000001\n    name: t1\n", simul)
        await simul.poll()
        # fake server copies temperature into latesttemp on conversion, the scratchpad reflects latesttemp
        self.assertEqual(self.mqttc.mqc.last('ow/28.000000000001/temperature'), '21.5625')
        paths = [p for _, p in self.server.requests]
        self.assertIn('/simultaneous/temperature', paths)
        self.assertIn('/28.000000000001/scratchpad', paths)
        self.assertNotIn('/28.000000000001/latesttemp', paths)

    async def test_discovery(self):
        found = await scan_bus(self.bus)
        self.assertEqual({i for i, _ in found},
                         {'28.000000000001', '28.000000000002', '3A.000000000004', '1D.000000000005', '01.000000000006'})

        new = []
        disco = DeviceDiscoverer(
            self.bus, 60, {'poll-rate': 5}, {'28.000000000002'},
            create_device=lambda d: ConfigYaml.parse_device_dict(d, ConfigSource('t', 'disco'), self.mqttc, self.bus, None),
            on_new_device=new.append)
        async with asyncio.TaskGroup() as tg:
            added = await disco.discover_once(tg)
            for dev in added:
                for p in dev.pollers.values():
                    if p.runtask is not None:
                        p.runtask.cancel()
        self.assertEqual(len(added), 4)
        self.assertEqual(Device.all_ids['3A.000000000004'].poll_rate, 5)
        self.assertNotIn('28.000000000002', Device.all_ids)
        # second run finds nothing new
        async with asyncio.TaskGroup() as tg:
            self.assertEqual(await disco.discover_once(tg), [])


class TestPowerTopic(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        reset_all()
        self.server = await FakeOwServer({
            '/28.000000000001/temperature': '     21.5', '/28.000000000001/power': '1',
            '/10.000000000002/temperature': '     19.0', '/10.000000000002/power': '0',
            '/22.000000000003/temperature': '     18.0', '/22.000000000003/power': '1',
            '/26.000000000004/temperature': '     18.0',
        }).start()
        self.mqttc = new_mqtt_client(topic_base='ow')
        self.bus = OwBus(OwServerClient('127.0.0.1', self.server.port, timeout=2.0))
        self.bus.connected = True

    async def asyncTearDown(self):
        await self.bus.client.close()
        await self.server.stop()

    async def test_power_topic(self):
        yaml_dict = ConfigYaml.load(io.StringIO(
            'Devices:\n  - id: 28.000000000001\n  - id: 10.000000000002\n  - id: 22.000000000003\n  - id: 26.000000000004\n'))
        ConfigYaml.read_daemon_config(yaml_dict)
        ConfigYaml.read_devices(yaml_dict, 'test.yaml', self.mqttc, self.bus, None)
        self.assertIn('power', Device.all_ids['22.000000000003'].references)
        self.assertNotIn('power', Device.all_ids['26.000000000004'].references)    # temperature sensors only
        for dev in Device.all_devices.values():
            dev.enable()
            for poller in dev.pollers.values():
                await poller.poll()
        mqc = self.mqttc.mqc
        self.assertEqual(mqc.last('ow/28.000000000001/power'), 'ON')
        self.assertEqual(mqc.last('ow/10.000000000002/power'), 'OFF')
        self.assertEqual(mqc.last('ow/22.000000000003/power'), 'ON')
        # polled like a measurement, always uncached: losing VDD shows up with the next poll
        paths = []
        orig_read = self.bus.client.read
        async def recording_read(path, *args, **kwargs):
            paths.append(path)
            return await orig_read(path, *args, **kwargs)
        self.bus.client.read = recording_read
        self.server.tree['/28.000000000001/power'] = '0'
        for poller in Device.all_ids['28.000000000001'].pollers.values():
            await poller.poll()
        self.assertIn('/uncached/28.000000000001/power', paths)
        self.assertIn('/28.000000000001/temperature', paths)        # others still use the bus default
        self.assertEqual(mqc.last('ow/28.000000000001/power'), 'OFF')

        HassConnector.publish_hass_autodiscovery(self.mqttc)
        pubs = mqc.payloads()
        power = component(pubs, '28_000000000001', 'power', 'binary_sensor')
        self.assertEqual((power['device_class'], power['entity_category']), ('power', 'diagnostic'))
        self.assertEqual(power['state_topic'], 'ow/28.000000000001/power')


class TestTemperatureScratchpad(unittest.IsolatedAsyncioTestCase):

    # scratchpads read from real DS18B20 sensors (12 bit)
    REAL = {'1f 02 4b 46 7f ff 01 10 95': 33.9375, 'bc 02 4b 46 7f ff 0c 10 e3': 43.75,
            '3a 01 23 0f 7f ff 06 10 3a': 19.625, 'da 00 19 05 7f ff 06 10 eb': 13.625}

    def test_decode(self):
        from onewire2mqtt.families import decode_temperature_scratchpad, celsius_to_scale
        from onewire2mqtt.fake_owserver import temperature_scratchpad
        for hexdata, celsius in self.REAL.items():
            self.assertEqual(decode_temperature_scratchpad('28', bytes.fromhex(hexdata)), celsius)
        self.assertEqual(decode_temperature_scratchpad('10', temperature_scratchpad('10', 27.6875)), 27.6875)
        self.assertEqual(decode_temperature_scratchpad('28', temperature_scratchpad('28', -10.125)), -10.125)
        # 9 bit resolution: undefined low bits are masked
        data = (0x015F).to_bytes(2, 'little') + bytes([0x4B, 0x46, 0x1F, 0xFF, 0x01, 0x10])
        from onewire2mqtt.families import crc8
        self.assertEqual(decode_temperature_scratchpad('28', data + bytes([crc8(data)])), 21.5)
        for bad in (bytes.fromhex('1f 02 4b 46 7f ff 01 10 96'), bytes(9), b'\xff' * 9, b'\x01\x02'):
            with self.assertRaises(ValueError):
                decode_temperature_scratchpad('28', bad)
        self.assertEqual(celsius_to_scale(100.0, 'F'), 212.0)
        self.assertAlmostEqual(celsius_to_scale(0.0, 'K'), 273.15)

    async def test_poll_with_crc_retry_and_3b_stays_on_latesttemp(self):
        reset_all()
        from onewire2mqtt.fake_owserver import temperature_scratchpad
        good = temperature_scratchpad('28', 22.5)
        reads = iter([good[:8] + bytes([good[8] ^ 1]), good])
        server = await FakeOwServer({
            '/28.000000000001/scratchpad': lambda: next(reads).decode('latin-1'),
            '/28.000000000001/power': '1',
            '/10.000000000002/latesttemp': '19.0', '/10.000000000002/power': '1',
            '/3B.000000000003/latesttemp': '17.25', '/3B.000000000003/power': '1',
            '/simultaneous/temperature': '0',
        }).start()
        mqttc = new_mqtt_client(topic_base='ow')
        bus = OwBus(OwServerClient('127.0.0.1', server.port, timeout=2.0))
        bus.connected = True
        try:
            simul = SimultaneousTemperaturePoller(bus, 30, conversion_time=0.01)
            yaml_dict = ConfigYaml.load(io.StringIO(
                'Devices:\n  - id: 28.000000000001\n  - id: 10.000000000002\n  - id: 3B.000000000003\n'))
            ConfigYaml.read_daemon_config(yaml_dict)
            ConfigYaml.read_devices(yaml_dict, 'test.yaml', mqttc, bus, simul)
            for dev in Device.all_devices.values():
                dev.enable()
            await simul.poll()
            self.assertEqual(mqttc.mqc.last('ow/28.000000000001/temperature'), '22.5')    # after one CRC retry
            self.assertEqual(mqttc.mqc.last('ow/10.000000000002/temperature'), '19')
            self.assertEqual(mqttc.mqc.last('ow/3B.000000000003/temperature'), '17.25')
            paths = [p for _, p in server.requests]
            self.assertIn('/3B.000000000003/latesttemp', paths)
            self.assertNotIn('/3B.000000000003/scratchpad', paths)
        finally:
            await bus.client.close()
            await server.stop()


class TestScanDaemonSection(unittest.IsolatedAsyncioTestCase):

    CONFIG = """# my config
Daemon:
  ow-host: owhost        # comment kept
  mqtt-pass: !env MQTT_PASSWORD

  # Polling
  poll-rate: 30

# Options applied to auto-discovered devices
Discovery:
  poll-rate: 60

Devices:
  - id: 28.000000000001
"""

    def test_extract_section(self):
        from onewire2mqtt.discovery import extract_yaml_section
        section = extract_yaml_section(self.CONFIG, 'Daemon')
        self.assertEqual(section, 'Daemon:\n  ow-host: owhost        # comment kept\n'
                                  '  mqtt-pass: !env MQTT_PASSWORD\n\n  # Polling\n  poll-rate: 30')
        self.assertEqual(extract_yaml_section(self.CONFIG, 'Discovery'), 'Discovery:\n  poll-rate: 60')
        self.assertIsNone(extract_yaml_section('Devices: []\n', 'Daemon'))

    async def test_report_uses_daemon_section(self):
        from onewire2mqtt.discovery import build_scan_report, extract_yaml_section
        server = await FakeOwServer({'/28.000000000001/temperature': '21.5'}).start()
        client = OwServerClient('127.0.0.1', server.port, timeout=2.0)
        try:
            report = await build_scan_report(client, 'C', extract_yaml_section(self.CONFIG, 'Daemon'), 'my.yaml',
                                             extract_yaml_section(self.CONFIG, 'Discovery'))
            minimal = await build_scan_report(client, 'C')
        finally:
            await client.close()
            await server.stop()
        self.assertIn('# Daemon section copied from my.yaml\nDaemon:\n  ow-host: owhost', report)
        self.assertIn('mqtt-pass: !env MQTT_PASSWORD', report)     # tag kept, nothing resolved
        self.assertNotIn('mqtt-host: localhost', report)
        self.assertIn('mqtt-host: localhost', minimal)
        os.environ['MQTT_PASSWORD'] = 'secret'
        try:
            yaml_dict = ConfigYaml.load(io.StringIO(report))
        finally:
            del os.environ['MQTT_PASSWORD']
        self.assertEqual(yaml_dict['Daemon']['poll-rate'], 30)
        self.assertEqual(yaml_dict['Discovery'], {'poll-rate': 60})
        self.assertIn('# Discovery section copied from my.yaml\nDiscovery:', report)
        self.assertNotIn('Discovery', minimal)
        self.assertEqual([d['id'] for d in yaml_dict['Devices']], ['28.000000000001'])
