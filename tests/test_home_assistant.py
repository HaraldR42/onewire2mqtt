# Written using Claude Code (https://claude.com/claude-code), see README.md.

import asyncio
import unittest
from unittest import mock

from onewire2mqtt.home_assistant import HassConnector
from onewire2mqtt.onewire_objects import OwBus
from onewire2mqtt.owserver_client import OwServerClient
from tests.helpers import new_mqtt_client


class TestRepublishAfterDiscovery(unittest.IsolatedAsyncioTestCase):
    """Values published before Home Assistant has processed a discovery message are lost, so they are re-sent."""

    async def test_values_invalidated_after_delay(self):
        dev = mock.Mock(ow_id='23.020301000005')
        mqttc = mock.Mock()
        with mock.patch.object(HassConnector, 'build_device_config', return_value={}), \
             mock.patch.object(HassConnector, 'REPUBLISH_DELAY_SECONDS', 0.05):
            HassConnector.publish_device(mqttc, dev)
            mqttc.publish_hass_autodiscovery_entity.assert_called_once()
            dev.invalidate_values.assert_not_called()
            await asyncio.sleep(0.1)
        dev.invalidate_values.assert_called_once_with()

    def test_without_event_loop(self):
        dev = mock.Mock(ow_id='23.020301000005')
        with mock.patch.object(HassConnector, 'build_device_config', return_value={}):
            HassConnector.publish_device(mock.Mock(), dev)     # must not fail
        dev.invalidate_values.assert_not_called()


class TestOwserverBridge(unittest.TestCase):

    def test_name_and_identifier(self):
        bus = OwBus(OwServerClient('owhost.example.com'))
        self.assertEqual(HassConnector.owserver_name(bus), 'owserver on owhost.example.com')    # default port omitted
        self.assertEqual(HassConnector.owserver_identifier(bus), 'ow2m-owserver-owhost_example_com-4304')
        self.assertEqual(HassConnector.owserver_name(OwBus(OwServerClient('owhost2', 4305))), 'owserver on owhost2:4305')

    def test_owserver_topics(self):
        mqttc = new_mqtt_client()
        mqttc.publish_owserver_info('owhost.example.com', 4304)
        mqttc.publish_owserver_state(False)
        self.assertEqual(mqttc.mqc.published, [('onewire/ow2mqtt-test/owserver/host', 'owhost.example.com', True),
                                               ('onewire/ow2mqtt-test/owserver/port', '4304', True),
                                               ('onewire/ow2mqtt-test/owserver/connected', 'offline', True)])

    def test_connection_change_callback(self):
        bus = OwBus(OwServerClient('127.0.0.1', 1))
        states = []
        bus.on_connection_change = states.append
        bus._set_connected(True)
        bus._set_connected(True)        # no change, no call
        bus._set_connected(False)
        self.assertEqual(states, [True, False])


if __name__ == '__main__':
    unittest.main()
