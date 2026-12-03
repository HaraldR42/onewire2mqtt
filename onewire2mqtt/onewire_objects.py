# Written using Claude Code (https://claude.com/claude-code), see README.md.

import asyncio
import copy
import random
import time
from collections.abc import Callable

from .data_types import DataConverter, guess_data_type, str2bool, PAYLOAD_ON, PAYLOAD_OFF
from .families import (ALARM, PRESENT, PSEUDO_PROPERTIES, SCRATCHPAD_TEMP_FAMILIES, SIMULTANEOUS_TEMP_FAMILIES,
                       SLAVE_PREFIX, celsius_to_scale, decode_temperature_scratchpad, family_info,
                       is_pseudo_property, topic_from_property)
from . import onewire_slaves
from .globals import logger, daemon_opts
from .mqtt_client import MqttClient
from .owserver_client import OwServerClient, OwConnectionError


class OwStats:
    def __init__(self, writes_total: int = 0, writes_error: int = 0, reads_total: int = 0, reads_error: int = 0,
                 timestamp: float | None = None):
        self.writes_total = writes_total
        self.writes_error = writes_error
        self.reads_total = reads_total
        self.reads_error = reads_error
        self.timestamp = timestamp if timestamp is not None else time.monotonic()

    def snapshot(self) -> 'OwStats':
        snap = copy.copy(self)
        snap.timestamp = time.monotonic()
        return snap

    def diff_stat(self, old_snap: 'OwStats') -> 'OwStats':
        return OwStats(
            writes_total=self.writes_total - old_snap.writes_total,
            writes_error=self.writes_error - old_snap.writes_error,
            reads_total=self.reads_total - old_snap.reads_total,
            reads_error=self.reads_error - old_snap.reads_error,
            timestamp=self.timestamp - old_snap.timestamp,
        )


class _StatsMixin:
    stats: OwStats
    stats_last: OwStats | None

    def get_statistics(self) -> tuple[OwStats, OwStats | None]:
        stats = self.stats.snapshot()
        stats_last = self.stats_last
        self.stats_last = stats
        return stats, stats_last


###################################################################################################################
#
# The connection to owserver
#

class OwBus(_StatsMixin):

    def __init__(self, client: OwServerClient, uncached: bool = False, check_rate: float = 10.0):
        self.client = client
        self.uncached = uncached
        self.check_rate = check_rate
        self.connected = False
        self.devices: list['Device'] = []
        self.stats = OwStats()
        self.stats_last = None
        self.runtask = None
        self._alarm_cache: tuple[float, set[str]] | None = None
        self.on_connection_change: Callable[[bool], None] | None = None   # e.g. publishing the owserver state

    ALARM_CACHE_SECONDS = 2.0   # one /alarm search serves all alarm references polled within this time

    def __str__(self) -> str:
        return str(self.client)

    def register_device(self, device: 'Device') -> None:
        self.devices.append(device)

    def is_connected(self) -> bool:
        return self.connected

    def _read_path(self, path: str) -> str:
        if self.uncached and not path.startswith('/uncached/'):
            return '/uncached' + path
        return path

    async def _call(self, is_write: bool, coro):
        try:
            result = await coro
        except OwConnectionError:
            self._count(is_write, True)
            self._set_connected(False)
            raise
        except Exception:
            self._count(is_write, True)
            raise
        self._count(is_write, False)
        return result

    def _count(self, is_write: bool, is_error: bool) -> None:
        if is_write:
            self.stats.writes_total += 1
            self.stats.writes_error += int(is_error)
        else:
            self.stats.reads_total += 1
            self.stats.reads_error += int(is_error)

    async def read(self, path: str, uncached: bool | None = None) -> str:
        if uncached and not path.startswith('/uncached/'):
            path = '/uncached' + path
        elif uncached is None:
            path = self._read_path(path)
        return (await self._call(False, self.client.read(path))).decode('latin-1')

    async def read_bytes(self, path: str, size: int, uncached: bool = False) -> bytes:
        path = '/uncached' + path if uncached and not path.startswith('/uncached/') else self._read_path(path)
        return await self._call(False, self.client.read(path, size=size))

    async def write(self, path: str, data: bytes) -> None:
        await self._call(True, self.client.write(path, data))

    async def present(self, path: str) -> bool:
        return await self._call(False, self.client.present(self._read_path(path)))

    async def dir(self, path: str = '/') -> list[str]:
        return await self._call(False, self.client.dir(path))

    async def alarm_ids(self) -> set[str]:
        """1-wire ids of all devices currently in alarm state (owserver's /alarm directory = conditional search)."""
        now = time.monotonic()
        if self._alarm_cache is None or now - self._alarm_cache[0] > self.ALARM_CACHE_SECONDS:
            entries = await self.dir('/alarm')
            self._alarm_cache = (time.monotonic(), {e.rstrip('/').split('/')[-1] for e in entries})
        return self._alarm_cache[1]

    def _set_connected(self, state: bool) -> None:
        if state == self.connected:
            return
        self.connected = state
        if state:
            logger.info(f'Connected to {self}')
            for dev in self.devices:
                dev.enable()
        else:
            logger.warning(f'Lost connection to {self}')
            for dev in self.devices:
                dev.disable()
        if self.on_connection_change is not None:
            self.on_connection_change(state)

    def run_workloop(self, task_group: asyncio.TaskGroup) -> None:
        #...........................................................................................
        async def workloop() -> None:
            try:
                while True:
                    try:
                        await self.client.ping()
                        self._set_connected(True)
                    except Exception as e:
                        if self.connected or self.stats.reads_total == 0:
                            logger.error(f'Cannot reach {self}: {e}')
                        self._set_connected(False)
                    await asyncio.sleep(self.check_rate)
            except asyncio.CancelledError:
                logger.debug(f'owserver task stopped ({self}).')
                raise
        #...........................................................................................
        self.runtask = task_group.create_task(workloop())


###################################################################################################################
#
# Handling of MQTT set requests
#

class OwWriter:

    def __init__(self, mqtt_client: MqttClient) -> None:
        self.mqtt_client = mqtt_client
        self.set_request_queue: asyncio.Queue = asyncio.Queue()
        self.runtask = None

    def add_set_request(self, topic: str, payload: bytes) -> None:
        """Must be called from within the event loop (MqttClient takes care of that)."""
        if self.set_request_queue.qsize() > 100:
            logger.warning(f'Too many pending MQTT set requests. Dropping request for {topic}.')
            return
        self.set_request_queue.put_nowait((topic, payload))

    async def handle_set_request(self, topic: str, payload: bytes) -> None:
        parsed = self.mqtt_client.parse_set_topic(topic)
        if parsed is None:
            logger.warning(f'Ignoring MQTT message on unexpected topic {topic}')
            return
        device_id, ref_topic = parsed
        the_dev = Device.all_ids.get(device_id)
        if the_dev is None:
            logger.warning(f'Tried writing to unknown device "{device_id}" by MQTT topic {topic}.')
            return
        await the_dev.write_reference(ref_topic, payload.decode('utf-8'), topic)

    def run_workloop(self, task_group: asyncio.TaskGroup) -> None:
        #...........................................................................................
        async def workloop() -> None:
            try:
                while True:
                    topic, payload = await self.set_request_queue.get()
                    try:
                        await self.handle_set_request(topic, payload)
                    except Exception as e:
                        logger.error(f'Error handling MQTT set request: {e}')
                    self.set_request_queue.task_done()
            except asyncio.CancelledError:
                logger.debug(f'Writer task stopped ({self}).')
                raise
        #...........................................................................................
        self.runtask = task_group.create_task(workloop())


###################################################################################################################
#
# A 1-wire device
#

class Device(_StatsMixin):

    #==================================================================================================================
    #
    # Class methods and attributes
    #

    all_devices: dict[str, 'Device'] = dict()   # by name
    all_ids: dict[str, 'Device'] = dict()       # by 1-wire id

    @classmethod
    def clear_registry(cls) -> None:
        cls.all_devices.clear()
        cls.all_ids.clear()
        Poller.all_poller.clear()


    #==================================================================================================================
    #
    # Instance methods
    #

    def __init__(self, config_source, mqttc: MqttClient, bus: OwBus, ow_id: str, name: str | None = None,
                 path: str | None = None, poll_rate: float | None = None, ha_properties: dict | None = None):
        self.config_source = config_source
        self.mqttc = mqttc
        self.bus = bus
        self.ow_id = ow_id
        self.family = ow_id[:2]
        self.family_info = family_info(self.family)
        self.name = str(name) if name else ow_id                          # published as payload of the name topic
        self.topic_id = MqttClient.clean_topic(ow_id, is_single_part=True)  # topic paths always use the 1-wire id
        self.path = '/' + (path or ow_id).strip('/')
        self.poll_rate = float(poll_rate if poll_rate is not None else daemon_opts['poll-rate'])
        self.ha_properties = ha_properties or dict()
        self.slave_id = onewire_slaves.parse_id(ow_id)     # 1wS sensor device (DS2433 emulation)?
        self._slave_values: tuple[float, dict | Exception] | None = None  # (time, decoded values or the read error)

        if self.poll_rate <= 0:
            raise ValueError(f'poll-rate must be positive for device "{self.name}"')
        if self.name in Device.all_devices:
            raise LookupError(f'Device name "{self.name}" from {config_source} already exists.')
        if self.ow_id in Device.all_ids:
            raise LookupError(f'Device id "{self.ow_id}" from {config_source} already defined as "{Device.all_ids[ow_id].name}".')
        if self.topic_id == mqttc.clientid:
            raise ValueError(f'Device id "{self.ow_id}" collides with the MQTT client id.')

        self.stats = OwStats()
        self.stats_last = None
        self.last_poll_success = None
        self.consec_fail_cnt = 0

        self.references: dict[str, 'Reference'] = dict()
        self.pollers: dict[float, 'Poller'] = dict()

        self.enabled = False    # Polling allowed: owserver reachable and device not in failure back-off
        self.available = False  # Published availability: only true after the device actually answered
        self._task_group: asyncio.TaskGroup | None = None
        self._reenable_task: asyncio.Task | None = None

        Device.all_devices[self.name] = self
        Device.all_ids[self.ow_id] = self
        self.bus.register_device(self)

        chip = self.family_info.chip if self.family_info else f'unknown family {self.family}'
        if self.slave_id:
            chip = f'{self.slave_id.model} V{self.slave_id.device_version}, {self.slave_id.subtype.sensor} emulating {chip}'
        logger.info(f'Added new device {self} ({chip})')


    def start(self, task_group: asyncio.TaskGroup) -> None:
        self._task_group = task_group
        if not any(ref.poller is not None for ref in self.references.values()):
            self.get_poller(self.poll_rate)     # nothing to read: poll presence only, to determine availability
        for poller in self.pollers.values():
            poller.run_workloop(task_group)


    #------------------------------------------------------------------------------------------------------------------
    # Enabling / disabling
    #

    def disable(self) -> None:
        """Stop polling (owserver lost or too many failures). The device is reported offline."""
        self.enabled = False
        self.set_available(False)

    def enable(self) -> None:
        """Allow polling again. The device is reported online only after the next successful poll."""
        if not self.enabled:
            self.consec_fail_cnt = 0
            self.invalidate_values(refresh_static=True)    # the device may have been changed while it was away
        self.enabled = True

    def set_available(self, state: bool) -> None:
        if state != self.available:
            self.available = state
            logger.info(f'{self} is {"online" if state else "offline"}')
            self.mqttc.publish_device_availability(self.topic_id, state)
            self.mqttc.publish_device_name(self.topic_id, self.name)

    def publish_availability(self) -> None:
        self.mqttc.publish_device_availability(self.topic_id, self.available and self.bus.is_connected())
        self.mqttc.publish_device_name(self.topic_id, self.name)

    def is_ready_to_comm(self) -> bool:
        return self.bus.is_connected() and self.enabled

    def invalidate_values(self, refresh_static: bool = False) -> None:
        """Force publishing all values on next poll. With refresh_static, static values are read again, too."""
        self._slave_values = None
        for ref in self.references.values():
            ref.invalidate(refresh_static)

    SLAVE_CACHE_SECONDS = 1.0   # one memory read serves all '@1ws:' references of a poll

    async def read_slave_values(self) -> dict:
        """Decoded memory of a 1wS device. A read failing the consistency checks (bit error, out of bounds) is
        retried once. The result - values or error - serves all '@1ws:' references of the same poll."""
        if self.slave_id is None:
            raise ValueError(f'{self} is not a 1wS device (id {self.ow_id} not recognized)')
        now = time.monotonic()
        if self._slave_values is None or now - self._slave_values[0] > self.SLAVE_CACHE_SECONDS:
            self._slave_values = (now, await self._read_slave_memory())
        result = self._slave_values[1]
        if isinstance(result, Exception):
            raise result
        return result

    async def _read_slave_memory(self) -> dict | Exception:
        for attempt in (1, 2):
            try:
                if self.slave_id is None:
                    raise ValueError(f'{self} is no 1wS device')
                mem = await self.bus.read_bytes(f'{self.path}/memory', onewire_slaves.MEMORY_SIZE, uncached=True)
                return onewire_slaves.decode_memory(self.slave_id.subtype, mem)
            except onewire_slaves.OneWireSlaveDataError as e:
                if attempt == 2:
                    return e
                logger.debug(f'Inconsistent memory read from {self} ({e}), retrying')
            except Exception as e:
                return e
        raise AssertionError('unreachable')

    def schedule_reenable(self) -> None:
        #...........................................................................................
        async def workloop(sleeptime) -> None:
            try:
                logger.info(f'Scheduled reenabling {self} in {sleeptime}s')
                await asyncio.sleep(sleeptime)
                if self.bus.is_connected():
                    self.enable()
            except asyncio.CancelledError:
                logger.debug(f'Reenabler task stopped ({self}).')
                raise
        #...........................................................................................
        if self._task_group is None or (self._reenable_task and not self._reenable_task.done()):
            return
        self._reenable_task = self._task_group.create_task(workloop(daemon_opts['device-reenable-seconds']))


    #------------------------------------------------------------------------------------------------------------------
    # Registering
    #

    def get_poller(self, poll_rate: float) -> 'Poller':
        poll_rate = float(poll_rate)
        if poll_rate not in self.pollers:
            self.pollers[poll_rate] = Poller(self, poll_rate)
        return self.pollers[poll_rate]

    def register_reference(self, new_ref: 'Reference') -> None:
        if new_ref.topic in self.references:
            raise LookupError(f'Topic "{new_ref.topic}" from {new_ref.config_source} already exists in device "{self.name}"')
        self.references[new_ref.topic] = new_ref


    #------------------------------------------------------------------------------------------------------------------
    # 1-wire related
    #

    def count_new_poll(self, was_successful: bool) -> None:
        self.stats.reads_total += 1
        if was_successful:
            self.consec_fail_cnt = 0
            self.set_available(True)
        else:
            self.stats.reads_error += 1
            self.consec_fail_cnt += 1
            if self.consec_fail_cnt >= daemon_opts['max-consecutive-failures']:
                logger.warning(f'Disabling {self} after {self.consec_fail_cnt} consecutive failures.')
                self.disable()
                self.schedule_reenable()
        self.last_poll_success = was_successful

    async def write_reference(self, ref_topic: str, payload: str, full_topic: str = '') -> None:
        the_ref = self.references.get(ref_topic)
        if the_ref is None:
            logger.warning(f'Tried writing to unknown reference "{ref_topic}" by MQTT topic {full_topic}.')
            return
        if not the_ref.is_writeable:
            logger.warning(f'Tried writing to read only reference "{ref_topic}" by MQTT topic {full_topic}.')
            return
        if not self.bus.is_connected():
            logger.warning(f'Cannot write "{payload}" to {the_ref}: owserver not connected.')
            return
        self.stats.writes_total += 1
        try:
            await the_ref.write(payload)
        except Exception as e:
            self.stats.writes_error += 1
            raise Exception(f'Error writing "{payload}" to {the_ref}: {e}')

    def __str__(self) -> str:
        return f'device: {self.name} [{self.ow_id}]'


###################################################################################################################
#
# Pollers: one per device and poll rate, plus an optional bus-wide one for simultaneous temperature conversion
#

class _PollerBase:

    _run_without_refs = False   # True if references may be added after start (e.g. by auto-discovery)

    def __init__(self, poll_rate: float):
        self.poll_rate = float(poll_rate)
        self.refs: list['Reference'] = []
        self.runtask = None

    def register_reference(self, new_ref: 'Reference') -> None:
        self.refs.append(new_ref)

    def is_ready_to_comm(self) -> bool:
        raise NotImplementedError

    async def poll(self) -> None:
        raise NotImplementedError

    def _sleep_time(self) -> float:
        return self.poll_rate

    def run_workloop(self, task_group: asyncio.TaskGroup) -> None:
        if self.runtask is not None or (not self.refs and not self._run_without_refs):
            return
        #...........................................................................................
        async def workloop() -> None:
            try:
                while not self.is_ready_to_comm():  # Wait with our initial delay to be ready for communication
                    await asyncio.sleep(0.5)
                await asyncio.sleep(min(self.poll_rate, 10.0) * random.uniform(0, 1))  # Distribute bus usage a bit
                while True:
                    if not self.is_ready_to_comm():
                        await asyncio.sleep(0.5)
                        continue
                    logger.debug(f'Polling... ({self}).')
                    try:
                        await self.poll()
                    except Exception as e:
                        logger.error(f'Error polling ({self}): {e}')
                    await asyncio.sleep(self._sleep_time())
            except asyncio.CancelledError:
                logger.debug(f'Poller task stopped ({self}).')
                raise
        #...........................................................................................
        self.runtask = task_group.create_task(workloop())


class Poller(_PollerBase):

    _run_without_refs = True    # a device poller without references does presence checks
    all_poller: list['Poller'] = list()

    def __init__(self, device: Device, poll_rate: float):
        super().__init__(poll_rate)
        self.device = device
        Poller.all_poller.append(self)

    def is_ready_to_comm(self) -> bool:
        return self.device.is_ready_to_comm()

    async def poll(self) -> None:
        # Whether the device is alive is decided by reading real, changing properties only. Static references
        # (address, type: cached after the first read) and @alarm (a missing device is simply not in alarm)
        # prove nothing. Without such properties, a presence check decides - or @present itself (iButtons).
        alive: bool | None = None
        present_ok: bool | None = None
        for ref in self.refs:
            ok = True
            try:
                await ref.update()
            except Exception as e:
                ok = False
                logger.warning(f'Error reading {ref}: {e}')
                if isinstance(e, OwConnectionError):
                    self.device.count_new_poll(False)
                    return
            if ref.proves_presence():
                alive = ok if alive is None else (alive and ok)
            elif ref.prop == PRESENT:
                present_ok = ok
        if alive is None:
            if present_ok is not None:
                alive = present_ok
            else:
                try:
                    alive = await self.device.bus.present(self.device.path)
                except Exception as e:
                    alive = False
                    logger.warning(f'Error checking presence of {self.device}: {e}')
                if not alive:
                    logger.debug(f'{self.device} not present on the bus')
        self.device.count_new_poll(alive)

    def __str__(self) -> str:
        return f'poller: {self.device.name} every {self.poll_rate:g}s'


class SimultaneousTemperaturePoller(_PollerBase):
    """Triggers one conversion for all temperature sensors on the bus, then reads the result of each sensor
    (decoded from its scratchpad, or 'latesttemp' for family 3B).
    For n sensors this takes ~1 s instead of ~n * 0.75 s."""

    _run_without_refs = True

    def __init__(self, bus: OwBus, poll_rate: float, conversion_time: float = 1.0):
        super().__init__(poll_rate)
        self.bus = bus
        self.conversion_time = float(conversion_time)

    def is_ready_to_comm(self) -> bool:
        return self.bus.is_connected()

    def _sleep_time(self) -> float:
        return max(0.0, self.poll_rate - self.conversion_time)

    async def poll(self) -> None:
        ready = [ref for ref in self.refs if ref.device.is_ready_to_comm()]
        if not ready:
            return
        await self.bus.write('/simultaneous/temperature', b'1')
        await asyncio.sleep(self.conversion_time)
        results: dict[Device, bool] = dict()
        for ref in ready:
            ok = True
            try:
                await ref.update()
            except Exception as e:
                ok = False
                logger.warning(f'Error reading {ref}: {e}')
            results[ref.device] = results.get(ref.device, True) and ok
        for dev, ok in results.items():
            dev.count_new_poll(ok)

    def __str__(self) -> str:
        return f'simultaneous temperature poller every {self.poll_rate:g}s'


###################################################################################################################
#
# A reference: one owfs property of a device, published to one MQTT topic
#

class Reference:

    def __init__(self, config_source, mqttc: MqttClient, device: Device, prop: str, topic: str | None = None,
                 write_prop: str | None = None, is_readable: bool = True, is_writeable: bool = False,
                 data_type: str | None = None, scaling: float | None = None, offset: float | None = None,
                 format_str: str | None = None, format_floats_only: bool = False, invalid_values: list | None = None, poll_rate: float | None = None,
                 static: bool = False, uncached: bool | None = None, hass_entity_type: str | None = None, ha_properties: dict | None = None,
                 simul_poller: SimultaneousTemperaturePoller | None = None):
        if not prop:
            raise ValueError('Option "property" is required for a reference')
        self.config_source = config_source
        self.mqttc = mqttc
        self.device = device
        self.prop = str(prop).strip('/')
        self.topic = MqttClient.clean_topic(topic or topic_from_property(self.prop), is_single_part=True)
        self.is_readable = bool(is_readable)
        self.is_writeable = bool(is_writeable)
        self.scaling = scaling
        self.offset = offset
        self.format_str = format_str
        self.format_floats_only = bool(format_floats_only)   # inherited default: leave e.g. counters alone
        self.invalid_values = list(invalid_values) if invalid_values else []
        self.static = bool(static)
        self.uncached = None if uncached is None else str2bool(uncached)   # None: bus default (ow-uncached)
        self._static_value = None
        self.hass_entity_type = hass_entity_type
        self.ha_properties = ha_properties or dict()
        self.data_converter = DataConverter(data_type or guess_data_type(self.prop))

        self.read_path = f'{device.path}/{self.prop}'
        if self.prop.startswith(SLAVE_PREFIX):
            self.read_path = f'{device.path}/memory'    # decoded (see Device.read_slave_values)
        self.write_path = f'{device.path}/{str(write_prop).strip("/") if write_prop else self.prop}'

        if not self.is_readable and not self.is_writeable:
            raise ValueError(f'Reference neither readable nor writeable: {self}')
        if self.topic in MqttClient.RESERVED_DEVICE_TOPICS:
            raise ValueError(f'Topic "{self.topic}" is reserved (values share the device level with '
                             f'{", ".join(sorted(MqttClient.RESERVED_DEVICE_TOPICS))}): {self}')
        if self.prop.startswith('@') and not is_pseudo_property(self.prop):
            raise ValueError(f'Unknown pseudo property "{self.prop}" (use one of {", ".join(PSEUDO_PROPERTIES)}, {SLAVE_PREFIX}<field>): {self}')
        if self.prop.startswith(SLAVE_PREFIX):
            if device.slave_id is None:
                raise ValueError(f'{self.prop} needs a 1wS device, but {device.ow_id} is none: {self}')
            fields = onewire_slaves.field_names(device.slave_id.subtype)
            if self.prop[len(SLAVE_PREFIX):] not in fields:
                raise ValueError(f'Unknown field "{self.prop[len(SLAVE_PREFIX):]}" of {device.slave_id.model} (use one of {", ".join(sorted(fields))}): {self}')
        if is_pseudo_property(self.prop) and self.is_writeable:
            raise ValueError(f'Pseudo property {self.prop} cannot be written: {self}')
        if poll_rate is not None and float(poll_rate) <= 0:
            raise ValueError(f'poll-rate must be positive: {self}')

        self.last_val: str | None = None
        self.last_val_time = 0.0

        device.register_reference(self)  # raises on duplicate topic

        self.read_scratchpad = False    # temperature of a simultaneous conversion, decoded from the scratchpad
        self.poller = None
        if self.is_readable:
            if (simul_poller is not None and self.prop == 'temperature' and poll_rate is None
                    and device.family in SIMULTANEOUS_TEMP_FAMILIES):
                if device.family in SCRATCHPAD_TEMP_FAMILIES:
                    self.read_path = f'{device.path}/scratchpad'
                    self.read_scratchpad = True
                else:
                    self.read_path = f'{device.path}/latesttemp'
                self.poller = simul_poller
            else:
                self.poller = device.get_poller(poll_rate if poll_rate is not None else device.poll_rate)
            self.poller.register_reference(self)


    def invalidate(self, refresh_static: bool = False) -> None:
        self.last_val = None
        self.last_val_time = 0.0
        if refresh_static:
            self._static_value = None


    def proves_presence(self) -> bool:
        """A successful read of this reference means the device answered on the bus."""
        if self.static or self.prop in PSEUDO_PROPERTIES:
            return False
        return self.prop != SLAVE_PREFIX + onewire_slaves.SUBTYPE_FIELD     # derived from the id


    async def read_temperature_scratchpad(self) -> float:
        """Last conversion result from the scratchpad (CRC checked, one retry), in the configured temperature scale."""
        try:
            celsius = decode_temperature_scratchpad(
                self.device.family, await self.device.bus.read_bytes(self.read_path, 9, uncached=True))
        except ValueError as e:
            logger.debug(f'Bad scratchpad read from {self} ({e}), retrying')
            celsius = decode_temperature_scratchpad(
                self.device.family, await self.device.bus.read_bytes(self.read_path, 9, uncached=True))
        return celsius_to_scale(celsius, daemon_opts['temperature-scale'])


    async def read_value(self):
        if self.read_scratchpad:
            return self.data_converter.ow2py(str(await self.read_temperature_scratchpad()))
        if self.prop == PRESENT:
            return self.data_converter.ow2py(await self.device.bus.present(self.device.path))
        if self.prop == ALARM:
            return self.data_converter.ow2py(self.device.ow_id in await self.device.bus.alarm_ids())
        if self.prop.startswith(SLAVE_PREFIX):
            name = self.prop[len(SLAVE_PREFIX):]
            if name == onewire_slaves.SUBTYPE_FIELD:
                if self.device.slave_id is None:
                    raise ValueError(f'{self.device} is no 1wS device')
                return self.device.slave_id.subtype.name
            value = (await self.device.read_slave_values())[name]
            return None if value is None else self.data_converter.ow2py(str(value))
        return self.data_converter.ow2py(await self.device.bus.read(self.read_path, self.uncached))


    async def update(self) -> None:
        if self.static and self._static_value is not None:
            value = self._static_value      # never changes: no bus access needed
        else:
            value = await self.read_value()
            if value is None:
                return                      # no value yet (e.g. a 1wS device that has not measured yet)
            if self.static:
                self._static_value = value
        self.publish_value(value)


    def render(self, value) -> str:
        # format-str applies to numbers only, so that e.g. "Default-format-str: %.2f" leaves booleans and text alone
        if isinstance(value, bool):
            return PAYLOAD_ON if value else PAYLOAD_OFF
        if isinstance(value, str):
            return value
        if self.format_str and (isinstance(value, float) or not self.format_floats_only):
            return self.format_str % value
        if isinstance(value, float):
            return f'{value:.6g}' if abs(value) < 1e6 else str(value)
        return str(value)


    def transform(self, value):
        if isinstance(value, bool) or isinstance(value, str):
            return value
        if self.scaling is not None:
            value = value * self.scaling
        if self.offset is not None:
            value = value + self.offset
        return value


    def publish_value(self, value) -> bool:
        if value in self.invalid_values:
            logger.info(f'Ignoring invalid value {value!r} for {self}')
            return False
        pub_val = self.render(self.transform(value))
        pub_time = time.monotonic()
        if self.last_val != pub_val or pub_time - self.last_val_time >= daemon_opts['publish-seconds']:
            self.mqttc.publish_reference_state(self.device.topic_id, self.topic, pub_val)
            self.last_val = pub_val
            self.last_val_time = pub_time
            return True
        return False


    async def write(self, payload: str) -> None:
        try:
            data = self.data_converter.mqtt2ow(payload, self.scaling, self.offset)
        except Exception as e:
            raise ValueError(f'Cannot convert "{payload}" to {self.data_converter}: {e}')
        logger.debug(f'Writing {data!r} to {self.write_path}')
        await self.device.bus.write(self.write_path, data)
        if self.is_readable:
            self.invalidate(refresh_static=True)   # read back the real state and publish it in any case
            try:
                await self.update()
            except Exception as e:
                logger.warning(f'Reading back {self} after write failed: {e}')


    def __str__(self) -> str:
        return f'device/reference: {self.device.name}/{self.topic} ({self.read_path})'
