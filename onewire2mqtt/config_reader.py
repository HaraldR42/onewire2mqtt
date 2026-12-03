# Written using Claude Code (https://claude.com/claude-code), see README.md.

import os
import re
import yaml

from .data_types import str2bool
from .families import common_references, default_references, normalize_ow_id, topic_from_property
from .globals import logger, daemon_opts, device_opts, ref_opts
from .home_assistant import HassDevice, HassEntity
from .mqtt_client import MqttClient
from .onewire_objects import Device, OwBus, Reference, SimultaneousTemperaturePoller

#
# Global counter for errors during parsing config files
#
config_error_count = 0

# 1-wire ids of devices that are explicitly disabled in the config (excluded from auto-discovery)
disabled_ids: set[str] = set()


def _config_error(msg: str) -> None:
    global config_error_count
    logger.error(msg)
    config_error_count += 1


def reset() -> None:
    global config_error_count
    config_error_count = 0
    disabled_ids.clear()


###################################################################################################################
#
# YAML loader with support for environment variables:   mqtt-pass: !env MQTT_PASSWORD
#                                                       mqtt-host: !env MQTT_HOST:localhost   (with default)
#

class _ConfigLoader(yaml.SafeLoader):
    pass


def _env_constructor(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> str:
    spec = loader.construct_scalar(node)
    name, sep, default = spec.partition(':')
    value = os.environ.get(name, default if sep else None)
    if value is None:
        raise yaml.constructor.ConstructorError(None, None, f'Environment variable "{name}" is not set', node.start_mark)
    return value


_ConfigLoader.add_constructor('!env', _env_constructor)

# 1-wire ids consisting of digits only (e.g. 28.000000000010) would be parsed as floats by yaml, silently
# dropping leading/trailing zeros. Resolve anything that looks like a 1-wire id as string, before the float resolver.
_OW_ID_SCALAR = re.compile(r'^[0-9A-Fa-f]{2}[.\-][0-9A-Fa-f]{12}(?:[.\-][0-9A-Fa-f]{2})?$')
_ConfigLoader.yaml_implicit_resolvers = {k: list(v) for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()}
for _ch in '0123456789':
    _ConfigLoader.yaml_implicit_resolvers.setdefault(_ch, []).insert(0, ('tag:yaml.org,2002:str', _OW_ID_SCALAR))


###################################################################################################################
#
# Helper class
#

class ConfigSource:
    def __init__(self, file_name: str, section: str | None = None):
        self.file_name = file_name
        self.section = section

    def __str__(self):
        return f'file: {self.file_name}, {self.section}' if self.section else f'file: {self.file_name}'


###################################################################################################################
#
# Parsing YAML config files
#

class ConfigYaml:

    SECTIONS = ('Daemon', 'Devices', 'Discovery')

    @staticmethod
    def load(yaml_file) -> dict:
        """Load the yaml file (path or open file). Returns {} and counts an error on failure."""
        try:
            if isinstance(yaml_file, (str, os.PathLike)):
                with open(yaml_file, 'r', encoding='utf-8') as f:
                    data = yaml.load(f, Loader=_ConfigLoader)
            else:
                data = yaml.load(yaml_file, Loader=_ConfigLoader)
        except Exception as e:
            _config_error(f'Config error ({yaml_file}): {e}')
            return dict()
        if data is None:
            return dict()
        if not isinstance(data, dict):
            _config_error(f'Config error ({yaml_file}): top level must be a mapping')
            return dict()
        for key in data:
            if key not in ConfigYaml.SECTIONS:
                _config_error(f'Unknown yaml section "{key}" (valid: {", ".join(ConfigYaml.SECTIONS)})')
        return data


    @staticmethod
    def print_yaml_options() -> None:
        root = dict()
        root['Daemon'] = dict(daemon_opts)
        dev = dict(device_opts) | {k: None for k in HassDevice.get_config_options()}
        dev['References'] = [dict(ref_opts) | {k: None for k in HassEntity.get_all_config_opts()}]
        root['Devices'] = [dev]
        print(yaml.dump(root, sort_keys=False, allow_unicode=True))


    @staticmethod
    def read_daemon_config(yaml_dict: dict) -> None:
        daemon_part = yaml_dict.get('Daemon') or dict()
        for key, value in daemon_part.items():
            if key not in daemon_opts:
                _config_error(f'Unknown yaml daemon option "{key}"')
                continue
            daemon_opts[key] = value


    @staticmethod
    def get_discovery_template(yaml_dict: dict) -> tuple[dict, set[str]]:
        """Returns the device option template for auto-discovered devices and the set of excluded ids."""
        template = dict(yaml_dict.get('Discovery') or dict())
        excluded = set()
        for ow_id in template.pop('exclude', None) or []:
            try:
                excluded.add(normalize_ow_id(ow_id))
            except ValueError as e:
                _config_error(f'Config error in Discovery/exclude: {e}')
        for key in ('id', 'name', 'path', 'References'):
            if key in template:
                _config_error(f'Option "{key}" not allowed in Discovery section')
                template.pop(key)
        return template, excluded


    @staticmethod
    def read_devices(yaml_dict: dict, config_file_name: str, mqttc: MqttClient, bus: OwBus,
                     simul_poller: SimultaneousTemperaturePoller | None) -> None:
        devices_list = yaml_dict.get('Devices') or list()
        if not isinstance(devices_list, list):
            _config_error(f'"Devices" must be a list ({config_file_name})')
            return
        for idx, dev in enumerate(devices_list):
            config_source = ConfigSource(config_file_name, f'device #{idx + 1}')
            if not isinstance(dev, dict):
                _config_error(f'Device entry must be a mapping ({config_source})')
                continue
            ConfigYaml.parse_device_dict(dev, config_source, mqttc, bus, simul_poller)


    @staticmethod
    def parse_device_dict(dev_dict: dict, config_source, mqttc: MqttClient, bus: OwBus,
                          simul_poller: SimultaneousTemperaturePoller | None) -> Device | None:
        dev_dict = dict(dev_dict)  # never modify the caller's dict
        this_dev_opts = dict(device_opts)
        this_hass_dev_opts = dict(HassDevice.get_config_options())
        default_ref_opts = dict(ref_opts)
        default_hass_opts = HassEntity.get_all_config_opts()

        # pop all device options, hass-device options and defaults for references
        for dev_key in list(dev_dict):
            if dev_key in this_dev_opts:
                this_dev_opts[dev_key] = dev_dict.pop(dev_key)
            elif dev_key in this_hass_dev_opts:
                this_hass_dev_opts[dev_key] = dev_dict.pop(dev_key)
            elif dev_key.startswith('Default-') and dev_key.removeprefix('Default-') in default_ref_opts:
                default_ref_opts[dev_key.removeprefix('Default-')] = dev_dict.pop(dev_key)
            elif dev_key.startswith('Default-') and dev_key.removeprefix('Default-') in default_hass_opts:
                default_hass_opts[dev_key.removeprefix('Default-')] = dev_dict.pop(dev_key)

        dev_label = this_dev_opts['name'] or this_dev_opts['id']
        try:
            if not this_dev_opts['id']:
                raise ValueError('Option "id" is required')
            ow_id = normalize_ow_id(this_dev_opts['id'])
        except ValueError as e:
            _config_error(f'Config error parsing device {dev_label} ({config_source}): {e}')
            return None

        explicit_refs = dev_dict.pop('References', None) or []
        for dev_key in dev_dict:
            _config_error(f'Unknown yaml device option "{dev_key}" in device {dev_label} ({config_source})')

        if not this_dev_opts['enabled']:
            logger.info(f'Device {dev_label} is disabled in config.')
            disabled_ids.add(ow_id)
            return None

        # Merge family default references with explicit references (explicit ones win, matched by topic)
        use_family = this_dev_opts['use-family-defaults']
        if use_family is None:
            use_family = len(explicit_refs) == 0
        merged_refs: dict[str, dict] = {ref['topic']: ref for ref in common_references()}
        if use_family:
            extended = this_dev_opts['extended-topics']
            extended = str2bool(daemon_opts['extended-topics'] if extended is None else extended)
            for ref in default_references(ow_id[:2], daemon_opts['temperature-scale'], ow_id, extended):
                merged_refs[ref['topic']] = ref
            if len(merged_refs) == len(common_references()) and not explicit_refs:
                logger.warning(f'No family defaults known for {ow_id} and no References given. Device {dev_label} will only publish address and type.')
        for idx, ref in enumerate(explicit_refs):
            if not isinstance(ref, dict):
                _config_error(f'Reference entry #{idx + 1} of device {dev_label} must be a mapping ({config_source})')
                continue
            topic = ref.get('topic') or (topic_from_property(str(ref['property'])) if ref.get('property') else f'#{idx + 1}')
            merged_refs[topic] = (merged_refs.get(topic, dict()) | ref)

        try:
            new_device = Device(config_source, mqttc, bus, ow_id, name=this_dev_opts['name'], path=this_dev_opts['path'],
                                poll_rate=this_dev_opts['poll-rate'], ha_properties=this_hass_dev_opts)
        except Exception as e:
            _config_error(f'Config error parsing device {dev_label} ({config_source}): {e}')
            return None

        for ref in merged_refs.values():
            ConfigYaml._parse_reference_dict(ref, default_ref_opts, default_hass_opts, config_source, new_device, mqttc, simul_poller)

        if not new_device.references:
            logger.warning(f'No references defined for {new_device}')
        return new_device


    @staticmethod
    def _parse_reference_dict(reference_dict: dict, default_ref_opts: dict, all_default_hass_opts: dict, config_source,
                              curr_device: Device, mqttc: MqttClient,
                              simul_poller: SimultaneousTemperaturePoller | None) -> Reference | None:
        reference_dict = dict(reference_dict)
        this_ref_opts = dict(default_ref_opts)
        format_is_default = 'format-str' not in reference_dict    # a Default-format-str formats floats only
        for ref_key in list(reference_dict):
            if ref_key in this_ref_opts:
                this_ref_opts[ref_key] = reference_dict.pop(ref_key)

        ref_label = f'{curr_device.name}/{this_ref_opts["topic"] or this_ref_opts["property"]}'
        if not this_ref_opts['enabled']:
            logger.debug(f'Reference {ref_label} disabled in config.')
            return None

        # identify all valid hass options dependent on entity-type and copy the relevant defaults from level above
        this_hass_ref_opts = dict()
        try:
            for ref_key, config_default_val in HassEntity.get_valid_config_opts(this_ref_opts['hass_entity_type']).items():
                this_hass_ref_opts[ref_key] = all_default_hass_opts.get(ref_key, config_default_val)
        except Exception as e:
            _config_error(f'Config error parsing reference {ref_label} ({config_source}): {e}')
            return None
        for ref_key in list(reference_dict):
            if ref_key in this_hass_ref_opts:
                this_hass_ref_opts[ref_key] = reference_dict.pop(ref_key)

        for ref_key in reference_dict:
            _config_error(f'Unknown/illegal yaml reference option "{ref_key}" in reference {ref_label} ({config_source})')

        try:
            return Reference(config_source, mqttc, curr_device,
                             prop=this_ref_opts['property'],
                             topic=this_ref_opts['topic'],
                             write_prop=this_ref_opts['write-property'],
                             is_readable=this_ref_opts['readable'],
                             is_writeable=this_ref_opts['writeable'],
                             data_type=this_ref_opts['data-type'],
                             scaling=this_ref_opts['scaling'],
                             offset=this_ref_opts['offset'],
                             format_str=this_ref_opts['format-str'],
                             format_floats_only=format_is_default,
                             invalid_values=this_ref_opts['invalid-values'],
                             poll_rate=this_ref_opts['poll-rate'],
                             static=this_ref_opts['static'],
                             uncached=this_ref_opts['uncached'],
                             hass_entity_type=this_ref_opts['hass_entity_type'],
                             ha_properties=this_hass_ref_opts,
                             simul_poller=simul_poller)
        except Exception as e:
            _config_error(f'Config error parsing reference {ref_label} ({config_source}): {e}')
            return None
