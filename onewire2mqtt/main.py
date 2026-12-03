#!/usr/bin/env python
# Written using Claude Code (https://claude.com/claude-code), see README.md.
#
# onewire2mqtt - Bridge between 1-wire (via OWFS owserver) and MQTT, with Home Assistant support
#
# Written in 2026 by Harald Roelle
# Provided under the terms of the GPL 3.0 License
#
# Architecture follows modbus2mqtt_2 (https://github.com/HaraldR42/modbus2mqtt_2)
#

import argparse
import asyncio
import json
import signal
import sys

import onewire2mqtt.globals as globs
import onewire2mqtt.config_reader as config_reader

from .config_reader import ConfigYaml, ConfigSource
from .data_types import str2bool
from .discovery import DeviceDiscoverer, build_scan_report, extract_yaml_section
from .globals import logger, daemon_opts
from .home_assistant import HassConnector
from .mqtt_client import MqttClient
from .onewire_objects import Device, OwBus, OwWriter, SimultaneousTemperaturePoller
from .owserver_client import OwServerClient, TEMP_SCALE_FLAGS


class ShutdownRequested(Exception):
    pass


class DiagnosticsMaster:

    def __init__(self, diag_rate: float, mqtt_client: MqttClient, bus: OwBus) -> None:
        self.diag_rate = float(diag_rate)
        self.mqtt_client = mqtt_client
        self.bus = bus
        self.runtask = None

    @staticmethod
    def _diag_values(stats, stats_old) -> dict[str, str] | None:
        if stats_old is None:
            return None
        diff = stats.diff_stat(stats_old)
        secs = diff.timestamp if diff.timestamp > 0 else 1.0
        def entry(rel: int, total: int) -> str:
            return json.dumps({'rate': round(rel / secs, 2), 'count-relative': rel, 'count-since-start': total})
        return {
            'ow-read-total':  entry(diff.reads_total, stats.reads_total),
            'ow-write-total': entry(diff.writes_total, stats.writes_total),
            'ow-read-err':    entry(diff.reads_error, stats.reads_error),
            'ow-write-err':   entry(diff.writes_error, stats.writes_error),
        }

    def publish_once(self) -> None:
        values = self._diag_values(*self.bus.get_statistics())
        for name, value in (values or {}).items():
            self.mqtt_client.publish_daemon_diagnostics(name, value)
        for dev in list(Device.all_devices.values()):
            values = self._diag_values(*dev.get_statistics())
            for name, value in (values or {}).items():
                self.mqtt_client.publish_device_diagnostics(dev.topic_id, name, value)

    def run_workloop(self, task_group: asyncio.TaskGroup) -> None:
        #...........................................................................................
        async def workloop():
            try:
                while True:
                    try:
                        self.publish_once()
                    except Exception as e:
                        logger.error(f'Publishing diagnostics: {e}')
                    await asyncio.sleep(self.diag_rate)
            except asyncio.CancelledError:
                logger.debug('Diagnostics task stopped.')
                raise
        #...........................................................................................
        if self.diag_rate > 0:
            self.runtask = task_group.create_task(workloop())


###################################################################################################################
#
# Command line
#

def _build_arg_parser() -> argparse.ArgumentParser:
    d = daemon_opts
    parser = argparse.ArgumentParser(prog=globs.__myname__, description='Bridge between 1-wire (OWFS owserver) and MQTT')
    parser.add_argument('--config', help='YAML configuration file')
    parser.add_argument('--scan', action='store_true', help='Scan the 1-wire bus, print a config skeleton and exit')
    parser.add_argument('--print-yaml-options', action='store_true', help='Print all yaml options with their defaults and exit')
    parser.add_argument('--version', action='version', version=f'{globs.__myname__} {globs.__version__}')

    g = parser.add_argument_group('owserver options')
    g.add_argument('--ow-host', help=f'Host where owserver runs. Default: "{d["ow-host"]}"')
    g.add_argument('--ow-port', type=int, help=f'owserver TCP port. Default: {d["ow-port"]}')
    g.add_argument('--ow-timeout', type=float, help=f'Timeout for owserver requests. Default: {d["ow-timeout"]}')
    g.add_argument('--ow-persistent', type=str2bool, help=f'Use persistent owserver connections. Default: {d["ow-persistent"]}')
    g.add_argument('--ow-uncached', type=str2bool, help=f'Read values uncached. Default: {d["ow-uncached"]}')
    g.add_argument('--temperature-scale', choices=list(TEMP_SCALE_FLAGS), help=f'Temperature scale. Default: {d["temperature-scale"]}')

    g = parser.add_argument_group('MQTT broker options', 'All options for connecting to an MQTT broker')
    g.add_argument('--mqtt-host', help=f'MQTT server address. Default: "{d["mqtt-host"]}"')
    g.add_argument('--mqtt-port', type=int, help='Defaults to 8883 for TLS or 1883 for non-TLS')
    g.add_argument('--mqtt-clientid', help=f'ID of our MQTT client. Default: "{d["mqtt-clientid"]}"')
    g.add_argument('--mqtt-user', help='Username for authentication (optional)')
    g.add_argument('--mqtt-pass', help='Password for authentication (optional)')
    g.add_argument('--mqtt-use-tls', type=str2bool, help=f'Use TLS. Default: {d["mqtt-use-tls"]}')
    g.add_argument('--mqtt-insecure', type=str2bool, help=f'Do not verify broker certificate. Default: {d["mqtt-insecure"]}')
    g.add_argument('--mqtt-cacerts', help='Path to CA certificates')
    g.add_argument('--mqtt-tls-version', choices=['tlsv1.2', 'tlsv1.3'], help='Minimum TLS protocol version')

    g = parser.add_argument_group('MQTT publish options', 'All options influencing the MQTT related behaviour')
    g.add_argument('--mqtt-topic', help=f'Topic prefix. Default: "{d["mqtt-topic"]}"')
    g.add_argument('--mqtt-value-qos', type=int, choices=[0, 1, 2], help=f'QoS for publishing values. Default: {d["mqtt-value-qos"]}')
    g.add_argument('--publish-seconds', type=int, help=f'Publish values after n seconds (0=always), even if unchanged. Default: {d["publish-seconds"]}')
    g.add_argument('--retain-values', type=str2bool, help=f'Set retain flag for published values. Default: {d["retain-values"]}')
    g.add_argument('--extended-topics', type=str2bool, help=f'Also publish detailed diagnostic topics. Default: {d["extended-topics"]}')

    g = parser.add_argument_group('Polling options')
    g.add_argument('--poll-rate', type=float, help=f'Default poll rate in seconds. Default: {d["poll-rate"]}')
    g.add_argument('--simultaneous-temperature', type=str2bool, help=f'Use simultaneous temperature conversion. Default: {d["simultaneous-temperature"]}')
    g.add_argument('--auto-discover', type=str2bool, help=f'Automatically add devices found on the bus. Default: {d["auto-discover"]}')

    g = parser.add_argument_group('Misc options')
    g.add_argument('--diagnostics-rate', type=float, help=f'Seconds between publishing diagnostics (0=off). Default: {d["diagnostics-rate"]}')
    g.add_argument('--add-to-homeassistant', type=str2bool, help=f'Use Home Assistant MQTT discovery. Default: {d["add-to-homeassistant"]}')
    g.add_argument('--hass-discovery-prefix', help=f'Home Assistant discovery prefix. Default: "{d["hass-discovery-prefix"]}"')
    g.add_argument('--verbosity', choices=['debug', 'info', 'warning', 'error', 'critical'], help=f'Verbosity level. Default: "{d["verbosity"]}"')
    return parser


def _apply_cmdline(args: argparse.Namespace) -> None:
    for key, value in vars(args).items():
        if key in ('scan', 'print_yaml_options'):
            continue
        opts_key = key.replace('_', '-')
        if opts_key not in daemon_opts:
            logger.critical(f'Internal error: unknown commandline option "{opts_key}"')
            sys.exit(1)
        if value is not None:
            daemon_opts[opts_key] = value


def _validate_daemon_opts() -> None:
    errors = []
    try:
        for key in ('ow-port', 'mqtt-value-qos', 'max-consecutive-failures'):
            daemon_opts[key] = int(daemon_opts[key])
        for key in ('ow-timeout', 'ow-check-rate', 'poll-rate', 'conversion-time', 'publish-seconds',
                    'device-reenable-seconds', 'discover-rate', 'diagnostics-rate'):
            daemon_opts[key] = float(daemon_opts[key])
        for key in ('ow-persistent', 'ow-uncached', 'mqtt-use-tls', 'mqtt-insecure', 'retain-values', 'extended-topics',
                    'simultaneous-temperature', 'auto-discover', 'add-to-homeassistant'):
            daemon_opts[key] = str2bool(daemon_opts[key])
        if daemon_opts['mqtt-port'] is None:
            daemon_opts['mqtt-port'] = 8883 if daemon_opts['mqtt-use-tls'] else 1883
        daemon_opts['mqtt-port'] = int(daemon_opts['mqtt-port'])
        if daemon_opts['simultaneous-rate'] is None:
            daemon_opts['simultaneous-rate'] = daemon_opts['poll-rate']
        daemon_opts['simultaneous-rate'] = float(daemon_opts['simultaneous-rate'])
    except (TypeError, ValueError) as e:
        errors.append(f'Invalid daemon option value: {e}')
    if daemon_opts['temperature-scale'] not in TEMP_SCALE_FLAGS:
        errors.append(f'temperature-scale must be one of {", ".join(TEMP_SCALE_FLAGS)}')
    if str(daemon_opts['verbosity']).lower() not in ('debug', 'info', 'warning', 'error', 'critical'):
        errors.append(f'Invalid verbosity "{daemon_opts["verbosity"]}"')
    if not errors and daemon_opts['poll-rate'] <= 0:
        errors.append('poll-rate must be positive')
    for e in errors:
        logger.critical(e)
    if errors:
        sys.exit(1)


def _new_owserver_client() -> OwServerClient:
    return OwServerClient(host=daemon_opts['ow-host'], port=daemon_opts['ow-port'], timeout=daemon_opts['ow-timeout'],
                          persistent=daemon_opts['ow-persistent'], temp_scale=daemon_opts['temperature-scale'])


def main(argv: list[str] | None = None) -> None:
    if sys.version_info < globs.__min_version__:
        logger.critical(f'{globs.__myname__} requires at least python {globs.__min_version__}. Exiting.')
        sys.exit(1)

    args = _build_arg_parser().parse_args(argv)

    if args.print_yaml_options:
        ConfigYaml.print_yaml_options()
        return

    yaml_dict = dict()
    if args.config:
        yaml_dict = ConfigYaml.load(args.config)
        ConfigYaml.read_daemon_config(yaml_dict)
    if config_reader.config_error_count > 0:
        logger.critical('Configuration error. Exiting.')
        sys.exit(1)

    # As commandline args take precedence, overwrite values with ones from commandline
    _apply_cmdline(args)
    _validate_daemon_opts()
    logger.setLevel(str(daemon_opts['verbosity']).upper())

    if args.scan:
        daemon_section = discovery_section = None
        if args.config:     # copy Daemon and Discovery verbatim (comments and !env tags kept, no secrets resolved)
            with open(args.config, encoding='utf-8') as f:
                config_text = f.read()
            daemon_section = extract_yaml_section(config_text, 'Daemon')
            discovery_section = extract_yaml_section(config_text, 'Discovery')
        async def do_scan():
            client = _new_owserver_client()
            try:
                print(await build_scan_report(client, daemon_opts['temperature-scale'], daemon_section, args.config,
                                              discovery_section), end='')
            finally:
                await client.close()
        try:
            asyncio.run(do_scan())
        except Exception as e:
            logger.critical(f'Scanning failed: {e}')
            sys.exit(1)
        return

    if not args.config:
        logger.critical('No configuration file given (--config). Exiting.')
        sys.exit(1)

    logger.info(f'Starting {globs.__myname__} V{globs.__version__}')

    mqtt_client = MqttClient(
        mqtt_host=daemon_opts['mqtt-host'],
        mqtt_port=daemon_opts['mqtt-port'],
        mqtt_clientid=daemon_opts['mqtt-clientid'],
        mqtt_user=daemon_opts['mqtt-user'],
        mqtt_pass=daemon_opts['mqtt-pass'],
        mqtt_use_tls=daemon_opts['mqtt-use-tls'],
        mqtt_cacerts=daemon_opts['mqtt-cacerts'],
        mqtt_insecure=daemon_opts['mqtt-insecure'],
        mqtt_tls_version=daemon_opts['mqtt-tls-version'],
        topic_base=daemon_opts['mqtt-topic'],
        topic_hass_autodisco_base=daemon_opts['hass-discovery-prefix'],
        retain_values=daemon_opts['retain-values'],
        mqtt_value_qos=daemon_opts['mqtt-value-qos'])

    ow_client = _new_owserver_client()
    bus = OwBus(ow_client, uncached=daemon_opts['ow-uncached'], check_rate=daemon_opts['ow-check-rate'])
    simul_poller = None
    if daemon_opts['simultaneous-temperature']:
        simul_poller = SimultaneousTemperaturePoller(bus, daemon_opts['simultaneous-rate'], daemon_opts['conversion-time'])

    ConfigYaml.read_devices(yaml_dict, args.config, mqtt_client, bus, simul_poller)
    if config_reader.config_error_count > 0:
        logger.critical('Configuration error. Exiting.')
        sys.exit(1)

    discoverer = None
    if daemon_opts['auto-discover']:
        template, excluded = ConfigYaml.get_discovery_template(yaml_dict)
        if config_reader.config_error_count > 0:
            logger.critical('Configuration error. Exiting.')
            sys.exit(1)
        excluded |= config_reader.disabled_ids
        def create_device(dev_dict: dict) -> Device | None:
            return ConfigYaml.parse_device_dict(dev_dict, ConfigSource(args.config, 'auto-discovered'), mqtt_client, bus, simul_poller)
        def on_new_device(dev: Device) -> None:
            if daemon_opts['add-to-homeassistant'] and mqtt_client.is_connected():
                HassConnector.publish_device(mqtt_client, dev)
        discoverer = DeviceDiscoverer(bus, daemon_opts['discover-rate'], template, excluded, create_device, on_new_device)
    elif len(Device.all_devices) == 0:
        logger.critical('No devices configured and auto-discover is off. Exiting.')
        sys.exit(1)

    logger.info(f'Config file {args.config} successfully read. {len(Device.all_devices)} device(s) configured.')

    diag_master = DiagnosticsMaster(daemon_opts['diagnostics-rate'], mqtt_client, bus)
    ow_writer = OwWriter(mqtt_client)

    try:
        asyncio.run(async_main(mqtt_client, ow_writer, bus, diag_master, simul_poller, discoverer))
    except KeyboardInterrupt:
        pass

    logger.info(f'{globs.__myname__} stopped.')


async def async_main(mqtt_client: MqttClient, ow_writer: OwWriter, bus: OwBus, diag_master: DiagnosticsMaster,
                     simul_poller: SimultaneousTemperaturePoller | None, discoverer: DeviceDiscoverer | None) -> None:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass    # e.g. Windows

    def on_mqtt_connected() -> None:
        # (Re-)publish everything that might have been lost, e.g. after a broker restart without persistence
        mqtt_client.publish_owserver_info(bus.client.host, bus.client.port)
        mqtt_client.publish_owserver_state(bus.is_connected())
        if daemon_opts['add-to-homeassistant']:
            try:
                HassConnector.publish_hass_autodiscovery(mqtt_client, bus)
            except Exception as e:
                logger.error(f'Error setting up Home Assistant autodiscovery: {e}')
        for dev in list(Device.all_devices.values()):
            dev.publish_availability()
            dev.invalidate_values()

    def on_hass_online() -> None:
        if daemon_opts['add-to-homeassistant']:
            HassConnector.publish_hass_autodiscovery(mqtt_client, bus)
        for dev in list(Device.all_devices.values()):
            dev.publish_availability()
            dev.invalidate_values()

    def on_owserver_connection(is_connected: bool) -> None:
        if mqtt_client.is_connected():
            mqtt_client.publish_owserver_state(is_connected)
    bus.on_connection_change = on_owserver_connection

    mqtt_client.attach_loop(loop, on_set_request=ow_writer.add_set_request,
                            on_connected=on_mqtt_connected, on_hass_online=on_hass_online)
    mqtt_client.start()

    logger.debug('Starting main loop.')
    try:
        async with asyncio.TaskGroup() as tg:
            bus.run_workloop(tg)
            ow_writer.run_workloop(tg)
            diag_master.run_workloop(tg)
            if simul_poller is not None:
                simul_poller.run_workloop(tg)
            for dev in list(Device.all_devices.values()):
                dev.start(tg)
            if discoverer is not None:
                discoverer.run_workloop(tg)
            await stop_event.wait()
            raise ShutdownRequested()
    except* ShutdownRequested:
        logger.info('Shutdown requested.')
    except* Exception as eg:
        for e in eg.exceptions:
            logger.critical(f'Fatal error in main loop: {e!r}')
    finally:
        for dev in list(Device.all_devices.values()):
            dev.disable()
        mqtt_client.stop()
        await bus.client.close()


if __name__ == '__main__':
    main()
