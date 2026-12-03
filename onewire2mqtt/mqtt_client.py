# Written using Claude Code (https://claude.com/claude-code), see README.md.

import asyncio
import logging
import ssl
import time
from typing import Callable

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from .globals import logger


class MqttClient:

    AVAIL_ONLINE = 'online'
    AVAIL_OFFLINE = 'offline'
    RESERVED_DEVICE_TOPICS = frozenset({'connected', 'name', 'set', 'diagnostics'})  # not usable as reference topics

    #==================================================================================================================
    #
    # Class methods and attributes
    #

    @classmethod
    def clean_topic(cls, topic: str, is_single_part: bool = False) -> str:
        topic = str(topic)
        if is_single_part:
            topic = topic.replace('/', '')
        else:
            while '//' in topic:
                topic = topic.replace('//', '/')
        for c in '+#$':
            topic = topic.replace(c, '')
        return topic


    #==================================================================================================================
    #
    # Instance methods
    #

    def __init__(self, mqtt_host: str, mqtt_port: int, mqtt_clientid: str,
                 mqtt_user: str | None = None, mqtt_pass: str | None = None,
                 mqtt_use_tls: bool = False, mqtt_cacerts: str | None = None, mqtt_insecure: bool = False,
                 mqtt_tls_version: str | None = None,
                 topic_base: str = 'onewire', topic_hass_autodisco_base: str = 'homeassistant',
                 retain_values: bool = False, mqtt_value_qos: int = 0):
        self.mqtt_host = mqtt_host
        self.mqtt_port = int(mqtt_port)
        self.retain_values = retain_values
        self.mqtt_value_qos = int(mqtt_value_qos)
        self.topic_base = MqttClient.clean_topic(topic_base.rstrip('/'))
        self.topic_hass_autodisco_base = MqttClient.clean_topic(topic_hass_autodisco_base.rstrip('/'))
        self.clientid = MqttClient.clean_topic(mqtt_clientid, is_single_part=True)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._on_set_request: Callable[[str, bytes], None] | None = None
        self._on_connected: Callable[[], None] | None = None
        self._on_hass_online: Callable[[], None] | None = None
        self._pending: list[mqtt.MQTTMessageInfo] = []   # QoS>0 status messages to be flushed on stop()

        self.mqc = mqtt.Client(callback_api_version=CallbackAPIVersion.VERSION2, client_id=self.clientid)
        self.mqc.enable_logger(logging.getLogger('main-logger.paho'))
        self.mqc.on_connect = self._on_connect_callback
        self.mqc.on_disconnect = self._on_disconnect_callback
        self.mqc.on_message = self._on_message_callback
        self.mqc.will_set(self.get_topic_daemon_avail(), self.AVAIL_OFFLINE, qos=1, retain=True)
        self.mqc.reconnect_delay_set(min_delay=1, max_delay=60)

        if mqtt_user or mqtt_pass:
            self.mqc.username_pw_set(mqtt_user, mqtt_pass)

        if mqtt_use_tls:
            ctx = ssl.create_default_context(cafile=mqtt_cacerts)
            if mqtt_insecure:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            if mqtt_tls_version == 'tlsv1.2':
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            elif mqtt_tls_version == 'tlsv1.3':
                ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            elif mqtt_tls_version:
                raise ValueError(f'Unsupported TLS version "{mqtt_tls_version}" (use tlsv1.2 or tlsv1.3)')
            self.mqc.tls_set_context(ctx)

        logger.debug('MQTT client created')


    def attach_loop(self, loop: asyncio.AbstractEventLoop,
                    on_set_request: Callable[[str, bytes], None] | None = None,
                    on_connected: Callable[[], None] | None = None,
                    on_hass_online: Callable[[], None] | None = None) -> None:
        """All callbacks are executed within the asyncio event loop, not within paho's network thread."""
        self._loop = loop
        self._on_set_request = on_set_request
        self._on_connected = on_connected
        self._on_hass_online = on_hass_online


    def start(self) -> None:
        """Connect in background. paho's network thread handles the initial connection and all reconnects."""
        logger.info(f'Connecting to MQTT broker {self.mqtt_host}:{self.mqtt_port}')
        self.mqc.connect_async(self.mqtt_host, self.mqtt_port, keepalive=60)
        self.mqc.loop_start()


    def stop(self) -> None:
        try:
            if self.mqc.is_connected():
                self.publish_daemon_availability(False)
                deadline = time.monotonic() + 3.0
                for info in self._pending:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if not info.is_published():
                        info.wait_for_publish(timeout=remaining)
            self.mqc.disconnect()
        except Exception as e:
            logger.debug(f'Error while disconnecting from MQTT broker: {e}')
        finally:
            self.mqc.loop_stop()


    def is_connected(self) -> bool:
        return self.mqc.is_connected()


    #------------------------------------------------------------------------------------------------------------------
    # Publish methods
    #

    def get_avail_message(self, is_avail: bool) -> str:
        return self.AVAIL_ONLINE if is_avail else self.AVAIL_OFFLINE

    def _track(self, info) -> None:
        # paho's MQTTMessageInfo.is_published() raises instead of returning False when the publish
        # failed outright (e.g. called while not connected, rc != MQTT_ERR_SUCCESS) - check rc first.
        def is_pending(i) -> bool:
            return i.rc == mqtt.MQTT_ERR_SUCCESS and not i.is_published()
        self._pending = [i for i in self._pending if is_pending(i)][-500:]
        if info.rc == mqtt.MQTT_ERR_SUCCESS:
            self._pending.append(info)

    def publish_daemon_availability(self, is_available: bool) -> None:
        self._track(self.mqc.publish(self.get_topic_daemon_avail(), self.get_avail_message(is_available), qos=1, retain=True))

    def publish_daemon_diagnostics(self, topic: str, value: str) -> None:
        self.mqc.publish(self.get_topic_daemon_diagnostics(topic), value, qos=0, retain=False)

    def publish_owserver_state(self, is_connected: bool) -> None:
        self._track(self.mqc.publish(self.get_topic_owserver('connected'), self.get_avail_message(is_connected), qos=1, retain=True))

    def publish_owserver_info(self, host: str, port: int) -> None:
        self._track(self.mqc.publish(self.get_topic_owserver('host'), host, qos=1, retain=True))
        self._track(self.mqc.publish(self.get_topic_owserver('port'), str(port), qos=1, retain=True))

    def publish_device_availability(self, device_id: str, is_available: bool) -> None:
        self._track(self.mqc.publish(self.get_topic_device_availability(device_id), self.get_avail_message(is_available), qos=1, retain=True))

    def publish_device_name(self, device_id: str, name: str) -> None:
        self._track(self.mqc.publish(self.get_topic_device_name(device_id), name, qos=1, retain=True))

    def publish_device_diagnostics(self, device_id: str, topic: str, value: str) -> None:
        self.mqc.publish(self.get_topic_device_diagnostics(device_id, topic), value, qos=0, retain=False)

    def publish_reference_state(self, device_id: str, topic: str, value: str) -> None:
        full_topic = self.get_topic_reference_state(device_id, topic)
        result = self.mqc.publish(full_topic, value, qos=self.mqtt_value_qos, retain=self.retain_values)
        logger.debug(f'Published MQTT topic: {full_topic} value: {value} RC: {result.rc}')

    def publish_hass_autodiscovery_entity(self, rel_topic: str, value: str) -> None:
        full_topic = self.get_topic_hass_autoconfig(rel_topic)
        result = self.mqc.publish(full_topic, value, qos=1, retain=True)
        logger.debug(f'Published hass autodiscovery: {full_topic} RC: {result.rc}')


    #------------------------------------------------------------------------------------------------------------------
    # Topic methods
    #
    # Topic structure:
    #
    #   Daemon topics:
    #     - Availability:  <topic_base>/<clientId>/connected
    #     - Diagnostics:   <topic_base>/<clientId>/diagnostics/<name>
    #
    #   owserver (the bridge device in Home Assistant), all retained:
    #     - Connection:    <topic_base>/<clientid>/owserver/connected   (online / offline)
    #     - Endpoint:      <topic_base>/<clientid>/owserver/host, .../port
    #
    #   Device topics (<device> is always the 1-wire id, e.g. 28.FF4A1B2C3D01):
    #     - Availability:  <topic_base>/<device>/connected
    #     - Name:          <topic_base>/<device>/name             (configured name, published with availability)
    #     - Diagnostics:   <topic_base>/<device>/diagnostics/<name>
    #     - Values:        <topic_base>/<device>/<reference>          (same level as connected and name)
    #     - Commands:      <topic_base>/<device>/set/<reference>      (subscribed)
    #
    #   Home Assistant:
    #     - Discovery:     <hass_prefix>/device/<node_id>/config          (one per device, all entities)
    #                      <hass_prefix>/device/<owserver_node_id>/config (the owserver bridge device)
    #     - HA status:     <hass_prefix>/status                       (subscribed)
    #

    def get_topic_base(self) -> str:
        return self.topic_base

    def get_topic_daemon_base(self) -> str:
        return f'{self.topic_base}/{self.clientid}'

    def get_topic_daemon_avail(self) -> str:
        return f'{self.get_topic_daemon_base()}/connected'

    def get_topic_daemon_diagnostics(self, topic: str = '') -> str:
        return f'{self.get_topic_daemon_base()}/diagnostics/{topic}'

    def get_topic_owserver(self, topic: str) -> str:
        return f'{self.get_topic_daemon_base()}/owserver/{topic}'

    def get_topic_device_base(self, device_id: str) -> str:
        return f'{self.topic_base}/{device_id}'

    def get_topic_device_availability(self, device_id: str) -> str:
        return f'{self.get_topic_device_base(device_id)}/connected'

    def get_topic_device_name(self, device_id: str) -> str:
        return f'{self.get_topic_device_base(device_id)}/name'

    def get_topic_device_diagnostics(self, device_id: str, topic: str = '') -> str:
        return f'{self.get_topic_device_base(device_id)}/diagnostics/{topic}'

    def get_topic_reference_state(self, device_id: str, ref_topic: str) -> str:
        return f'{self.get_topic_device_base(device_id)}/{ref_topic}'

    def get_topic_reference_set(self, device_id: str, ref_topic: str) -> str:
        return f'{self.get_topic_device_base(device_id)}/set/{ref_topic}'

    def parse_set_topic(self, topic: str) -> tuple[str, str] | None:
        """Returns (device_id, ref_topic) for a command topic, None otherwise."""
        prefix = self.topic_base + '/'
        if not topic.startswith(prefix):
            return None
        parts = topic[len(prefix):].split('/')
        if len(parts) != 3 or parts[1] != 'set':
            return None
        return parts[0], parts[2]

    def get_topic_hass_status(self) -> str:
        return f'{self.topic_hass_autodisco_base}/status'

    def get_topic_hass_autoconfig(self, rel_topic: str) -> str:
        return MqttClient.clean_topic(f'{self.topic_hass_autodisco_base}/{rel_topic.rstrip("/")}')


    #------------------------------------------------------------------------------------------------------------------
    # Callback methods (executed in paho's network thread!)
    #

    def _call_in_loop(self, func, *args) -> None:
        if func is None or self._loop is None or self._loop.is_closed():
            return
        try:
            self._loop.call_soon_threadsafe(func, *args)
        except RuntimeError:
            pass  # loop is shutting down

    def _on_connect_callback(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            logger.error(f'MQTT connection refused: {reason_code}')
            return
        logger.info(f'MQTT broker successfully connected: {self.mqtt_host}:{self.mqtt_port}')
        self.publish_daemon_availability(True)
        set_topic = self.get_topic_reference_set('+', '+')
        client.subscribe(set_topic)
        client.subscribe(self.get_topic_hass_status())
        logger.debug(f'Subscribed to MQTT topics: {set_topic}, {self.get_topic_hass_status()}')
        self._call_in_loop(self._on_connected)

    def _on_disconnect_callback(self, client, userdata, disconnect_flags, reason_code, properties):
        if reason_code != 0:
            logger.warning(f'MQTT broker disconnected: {reason_code}. Reconnecting...')
        else:
            logger.info('MQTT broker disconnected')

    def _on_message_callback(self, client, userdata, msg):
        if msg.topic == self.get_topic_hass_status():
            if msg.payload.decode('utf-8', errors='replace').strip().lower() == 'online':
                logger.info('Home Assistant came online')
                self._call_in_loop(self._on_hass_online)
            return
        self._call_in_loop(self._on_set_request, msg.topic, bytes(msg.payload))
