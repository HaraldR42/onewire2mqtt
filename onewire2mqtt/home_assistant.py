# Written using Claude Code (https://claude.com/claude-code), see README.md.

import asyncio
import json
import re

from .mqtt_client import MqttClient
from .onewire_objects import Device, OwBus, Reference
from .owserver_client import DEFAULT_PORT as OWSERVER_DEFAULT_PORT
from .globals import logger, __myname__, __myname_short__, __version__


###################################################################################################################
#
# Decorator definition for static initializers
#

def staticinit(cls):
    if getattr(cls, "__staticinit__", None):
        cls.__staticinit__()
    return cls


def _ha_id_from_str(val: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", val.strip().strip('/'))


ENTITY_ID_PREFIX = 'ow'     # default entity ids: e.g. sensor.ow_10_59e2aa000800_temperature


def _ha_entity_id_from_str(val: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", val.strip().lower()).strip('_')


def _to_json_obj(obj):
    """Serialize objects to plain dicts: private attributes (leading '_') and None values are dropped."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {k: _to_json_obj(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, (list, tuple, set)):
        return [_to_json_obj(v) for v in obj]
    return {k: _to_json_obj(v) for k, v in vars(obj).items() if not k.startswith('_') and v is not None}


def _to_json_obj_dict(obj) -> dict:
    """_to_json_obj for objects and dicts, which always serialize to a dict."""
    result = _to_json_obj(obj)
    assert isinstance(result, dict)
    return result


###################################################################################################################
#
# Interface class for generating autodiscovery information
#

class HassConnector:
    """Home Assistant MQTT discovery, device based: one retained message per 1-wire device to
    <prefix>/device/<node_id>/config, holding device info, origin, availability and all entities as 'components'.
    Additionally, the owserver is published as a bridge device; all 1-wire devices refer to it by 'via_device'.
    Retained discovery messages of earlier runs or other formats are not cleaned up."""

    @classmethod
    def node_id(cls, dev: Device) -> str:
        return _ha_id_from_str(dev.ow_id)

    @classmethod
    def device_rel_topic(cls, dev: Device) -> str:
        return f'device/{cls.node_id(dev)}/config'

    @classmethod
    def publish_hass_autodiscovery(cls, mqttc: MqttClient, bus: OwBus | None = None) -> None:
        devices = list(Device.all_devices.values())
        if bus is None and devices:
            bus = devices[0].bus
        if bus is not None:
            cls.publish_owserver(mqttc, bus)      # first, so the devices' via_device refers to an existing device
        for dev in devices:
            cls.publish_device(mqttc, dev)

    #------------------------------------------------------------------------------------------------------------------
    # The owserver bridge device. It is identified by the owserver endpoint (host and port), not by the host:
    # it represents the owserver on that host, not the machine itself.

    @classmethod
    def owserver_identifier(cls, bus: OwBus) -> str:
        return _ha_id_from_str(f'{__myname_short__}-owserver-{bus.client.host}-{bus.client.port}')

    @classmethod
    def owserver_name(cls, bus: OwBus) -> str:
        host, port = bus.client.host, bus.client.port
        return f'owserver on {host}' + ('' if port == OWSERVER_DEFAULT_PORT else f':{port}')

    @classmethod
    def build_owserver_config(cls, mqttc: MqttClient, bus: OwBus) -> dict:
        node = cls.owserver_identifier(bus)
        def component(topic: str, **opts) -> dict:
            return {'unique_id': f'{node}-{topic}', 'state_topic': mqttc.get_topic_owserver(topic),
                    'entity_category': 'diagnostic', **opts}
        return {
            'device': {'name': cls.owserver_name(bus), 'identifiers': [node],
                       'manufacturer': 'OWFS', 'model': 'owserver'},
            'origin': {'name': __myname__, 'sw_version': __version__},
            'availability': [_to_json_obj(_HassAvailability(mqttc.get_topic_daemon_avail(), mqttc))],
            'components': {
                'connected': component('connected', platform='binary_sensor', name='Connection',
                                       device_class='connectivity',
                                       payload_on=mqttc.get_avail_message(True),
                                       payload_off=mqttc.get_avail_message(False)),
                'host': component('host', platform='sensor', name='Host', icon='mdi:server-network'),
                'port': component('port', platform='sensor', name='Port', icon='mdi:ethernet'),
            },
        }

    @classmethod
    def publish_owserver(cls, mqttc: MqttClient, bus: OwBus) -> None:
        payload = json.dumps(cls.build_owserver_config(mqttc, bus), ensure_ascii=False, indent=2)
        mqttc.publish_hass_autodiscovery_entity(f'device/{cls.owserver_identifier(bus)}/config', payload)
        # The entities' owserver/* topics are retained and published on connecting to the broker

    @classmethod
    def build_device_config(cls, mqttc: MqttClient, dev: Device) -> dict:
        """The device discovery payload."""
        components = dict()
        for ref in dev.references.values():
            if not ref.hass_entity_type:
                logger.debug(f'Home Assistant: "{dev.name}/{ref.topic}" has no hass_entity_type, skipping autodiscovery.')
                continue
            try:
                entity = HassEntity.new_entity_for_reference(ref)
                components[entity.get_component_id()] = entity.get_autodiscovery_dict()
            except Exception as e:
                logger.warning(f'Home Assistant: Error generating autodiscovery for "{dev.name}/{ref.topic}": {e}')
        return {
            'device': _to_json_obj(HassDevice(dev)),
            'origin': {'name': __myname__, 'sw_version': __version__},
            'availability': [_to_json_obj(_HassAvailability(mqttc.get_topic_daemon_avail(), mqttc)),
                             _to_json_obj(_HassAvailability(mqttc.get_topic_device_availability(dev.topic_id), mqttc))],
            'availability_mode': 'all',
            'components': components,
        }

    @classmethod
    def publish_device(cls, mqttc: MqttClient, dev: Device) -> None:
        payload = json.dumps(cls.build_device_config(mqttc, dev), ensure_ascii=False, indent=2)
        mqttc.publish_hass_autodiscovery_entity(cls.device_rel_topic(dev), payload)
        cls._republish_values_later(dev)

    # Home Assistant subscribes to the entities' state topics only after it has processed the discovery message.
    # Values published in between are lost (they are not retained), which leaves e.g. the static ones (address,
    # type, subtype) 'unknown' until the next publish-seconds interval. So all values are published again later.
    REPUBLISH_DELAY_SECONDS = 5.0

    @classmethod
    def _republish_values_later(cls, dev: Device) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return      # not called from the event loop (e.g. tests)
        loop.call_later(cls.REPUBLISH_DELAY_SECONDS, dev.invalidate_values)


###################################################################################################################
#
# Public classes for HASS objects
#

class HassDevice:

    # remember to mark values not for serialization to json as private
    _config_options = {
        # --- User settable options by onewire2mqtt -----------------------------------------------
        '_ui_name':             None,   # Name of the device in Home Assistant. Default: device name
        # --- User settable options by HASS -------------------------------------------------------
        'configuration_url':    None,   # A link to the webpage that can manage the configuration of this device.
        'hw_version':           None,   # The hardware version of the device.
        'manufacturer':         None,   # The manufacturer of the device. Default: from 1-wire family
        'model':                None,   # The model of the device. Default: chip name from 1-wire family
        'suggested_area':       None,   # Suggest an area if the device isn't in one yet.
        'sw_version':           None,   # The firmware version of the device.
        'via_device':           None,   # Identifier of a device that routes messages between this device and Home Assistant.
        # --- NOT settable options ----------------------------------------------------------------
        # name, identifiers, serial_number:  set automatically
    }

    @classmethod
    def get_config_options(cls) -> dict:
        return HassDevice._config_options

    def __init__(self, dev: Device) -> None:
        props = dev.ha_properties or dict()
        self._ui_name = props.get('_ui_name')
        self.name: str = self._ui_name or dev.name
        self.identifiers: list = [_ha_id_from_str(f'{__myname_short__}-{dev.ow_id}')]
        self.serial_number: str = dev.ow_id
        self.via_device: str = HassConnector.owserver_identifier(dev.bus)
        if dev.family_info:
            self.manufacturer: str = dev.family_info.manufacturer
            self.model: str = dev.family_info.chip
        if dev.slave_id:   # 1wS sensor device emulating a DS2433
            self.manufacturer = '1wireSlave (1wS)'
            self.model = f'{dev.slave_id.model} ({dev.slave_id.subtype.sensor})'
            self.sw_version: str = f'V{dev.slave_id.device_version} (base V{dev.slave_id.base_version})'
        for attr, value in props.items():  # explicitly set values override automatically calculated ones
            if not attr.startswith('_') and value is not None:
                setattr(self, attr, value)


class HassEntity:

    # remember to mark values not for serialization to json as private
    _all_entity_types = dict()
    _entity_type: str | None = None
    _config_options = {
        'enabled_by_default':           None,   # Flag which defines if the entity should be enabled when first added.
        'encoding':                     None,   # The encoding of the payloads received.
        'entity_category':              None,   # The category of the entity (config, diagnostic).
        'entity_picture':               None,   # Picture URL for the entity.
        'icon':                         None,   # Icon for the entity.
        'json_attributes_template':     None,   # Template to extract the JSON dictionary from json_attributes_topic.
        'json_attributes_topic':        None,   # Topic subscribed to receive a JSON dictionary payload as attributes.
        'name':                         None,   # The name of the entity. Default: derived from topic
        'default_entity_id':            None,   # Used instead of name for automatic generation of entity_id
        'qos':                          None,   # The maximum QoS level to be used when receiving and publishing messages.
        'unique_id':                    None,   # An ID that uniquely identifies this entity. Default: from 1-wire id and topic
        'value_template':               None,   # Template to extract the entity's state from the state_topic.
        # --- NOT settable options ----------------------------------------------------------------
        # platform, state_topic:  set automatically (availability, device, origin: on device level)
    }


    #==================================================================================================================
    #
    # Class methods
    #

    @classmethod
    def __staticinit__(cls) -> None:
        pass

    @classmethod
    def _register_entity_type(cls) -> None:
        HassEntity._all_entity_types[cls._entity_type] = cls

    @classmethod
    def _get_config_opts_recursive(cls) -> dict:
        base = cls.__base__
        if base is None or not issubclass(base, HassEntity):
            return dict(cls._config_options)
        return cls._config_options | base._get_config_opts_recursive()

    @classmethod
    def get_entity_type(cls) -> str | None:
        return cls._entity_type

    @classmethod
    def get_valid_config_opts(cls, entity_type) -> dict:
        if entity_type is None:
            return dict()
        if entity_type not in HassEntity._all_entity_types:
            raise LookupError(f'Home Assistant entity type "{entity_type}" unknown (use one of {", ".join(HassEntity._all_entity_types)})')
        return HassEntity._all_entity_types[entity_type]._get_config_opts_recursive()

    @classmethod
    def get_all_config_opts(cls) -> dict:
        all_opts = dict()
        for type_class in HassEntity._all_entity_types.values():
            all_opts = all_opts | type_class._get_config_opts_recursive()
        return all_opts

    @classmethod
    def new_entity_for_reference(cls, ref: Reference) -> "HassEntity":
        if ref.hass_entity_type not in HassEntity._all_entity_types:
            raise ValueError(f'Entity type "{ref.hass_entity_type}" unknown.')
        return HassEntity._all_entity_types[ref.hass_entity_type](ref)


    #==================================================================================================================
    #
    # Instance methods
    #

    def __init__(self, ref: Reference) -> None:
        # remember to mark values not for serialization to json as private
        if not ref.hass_entity_type:
            raise ValueError(f'Reference "{ref.device.name}/{ref.topic}" has no hass_entity_type')
        entity_type: str = ref.hass_entity_type
        self._ref = ref
        self._entity_type = entity_type
        mqttc = ref.mqttc

        self.platform: str = entity_type
        pretty = ref.topic.replace('-', ' ').replace('_', ' ')
        self.name = pretty[:1].upper() + pretty[1:]
        self.unique_id: str = _ha_id_from_str(f'{__myname_short__}-{ref.device.ow_id}-{ref.topic}')
        self.default_entity_id: str = (f'{entity_type}.'
                                       + _ha_entity_id_from_str(f'{ENTITY_ID_PREFIX}_{ref.device.name}_{ref.topic}'))
        if ref.is_readable:
            self.state_topic: str = mqttc.get_topic_reference_state(ref.device.topic_id, ref.topic)

        for attr, value in ref.ha_properties.items():  # explicitly set values override automatically calculated ones
            if not attr.startswith('_') and value is not None:
                setattr(self, attr, value)

    def get_component_id(self) -> str:
        return _ha_id_from_str(self._ref.topic)

    def get_autodiscovery_dict(self) -> dict:
        return _to_json_obj_dict(self)


###################################################################################################################
#
# Internal classes of HASS, but defining publicly available yaml configuration options
#

@staticinit
class _HassBinarySensor(HassEntity):
    _entity_type = "binary_sensor"
    _config_options = {
        'device_class':                 None,   # Sets the class of the device.
        'expire_after':                 None,   # Seconds after which the state expires if not updated.
        'force_update':                 None,   # Send update events even if the state hasn't changed.
        'off_delay':                    None,   # Delay in seconds after which the state is set back to off.
        'payload_off':                  None,   # Payload representing the off state. Default: OFF
        'payload_on':                   None,   # Payload representing the on state. Default: ON
    }

    @classmethod
    def __staticinit__(cls):
        cls._register_entity_type()


@staticinit
class _HassSensor(HassEntity):
    _entity_type = "sensor"
    _config_options = {
        'device_class':                 None,   # Sets the class of the device.
        'expire_after':                 None,   # Seconds after which the state expires if not updated.
        'force_update':                 None,   # Send update events even if the state hasn't changed.
        'suggested_display_precision':  None,   # Number of decimals used in the sensor's state after rounding.
        'state_class':                  None,   # measurement, total, total_increasing
        'unit_of_measurement':          None,   # Unit of measurement of the sensor.
        'options':                      None,   # List of allowed sensor state values (device_class enum).
    }

    @classmethod
    def __staticinit__(cls):
        cls._register_entity_type()


class _HassActiveEntityBase(HassEntity):
    _config_options = {
        'command_template':     None,   # Template to generate the payload to send to command_topic.
        'optimistic':           None,   # Flag that defines if the entity works in optimistic mode.
        'retain':               None,   # If the published command message should have the retain flag on or not.
        # --- NOT settable options ----------------------------------------------------------------
        # command_topic:  set automatically
    }

    def __init__(self, ref: Reference) -> None:
        super().__init__(ref)
        if not ref.is_writeable:
            raise ValueError(f'Reference "{ref.device.name}/{ref.topic}" must be writeable to act as a {self._entity_type}')
        self.command_topic: str = ref.mqttc.get_topic_reference_set(ref.device.topic_id, ref.topic)


@staticinit
class _HassSwitch(_HassActiveEntityBase):
    _entity_type = "switch"
    _config_options = {
        'device_class':         None,   # outlet or switch
        'payload_off':          None,   # Default: OFF
        'payload_on':           None,   # Default: ON
        'state_off':            None,   # Default: payload_off
        'state_on':             None,   # Default: payload_on
    }

    @classmethod
    def __staticinit__(cls):
        cls._register_entity_type()


@staticinit
class _HassSelect(_HassActiveEntityBase):
    _entity_type = "select"
    _config_options = {
        'options':              None,   # (required) List of options that can be selected.
    }

    @classmethod
    def __staticinit__(cls):
        cls._register_entity_type()


@staticinit
class _HassNumber(_HassActiveEntityBase):
    _entity_type = "number"
    _config_options = {
        'device_class':         None,   # The type/class of the number.
        'max':                  None,   # Maximum value. Default: 100
        'min':                  None,   # Minimum value. Default: 1
        'mode':                 None,   # auto, box or slider
        'payload_reset':        None,   # Payload that resets the state to unknown.
        'step':                 None,   # Step value. Default: 1
        'unit_of_measurement':  None,   # Unit of measurement.
    }

    @classmethod
    def __staticinit__(cls):
        cls._register_entity_type()


class _HassAvailability:

    def __init__(self, topic: str, mqttc: MqttClient) -> None:
        self.topic: str = topic
        self.payload_available: str = mqttc.get_avail_message(True)
        self.payload_not_available: str = mqttc.get_avail_message(False)
