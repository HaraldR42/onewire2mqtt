# Written using Claude Code (https://claude.com/claude-code), see README.md.

import json
import types
from typing import Any

import onewire2mqtt.config_reader as config_reader
from onewire2mqtt.globals import reset_daemon_opts
from onewire2mqtt.mqtt_client import MqttClient
from onewire2mqtt.onewire_objects import Device


class RecordingMqc:
    """Stands in for the paho client: records all publishes."""

    def __init__(self):
        self.published: list[tuple[str, str | None, bool]] = []

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, payload, retain))
        return types.SimpleNamespace(rc=0, wait_for_publish=lambda timeout=None: None, is_published=lambda: True)

    def is_connected(self):
        return True

    def last(self, topic):
        for t, p, _ in reversed(self.published):
            if t == topic:
                return p
        return None

    def payloads(self) -> dict[str, str]:
        """Last payload per topic ('' for an empty message)."""
        return {t: p or '' for t, p, _ in self.published}

    def topics(self):
        return [t for t, _, _ in self.published]


class RecordingMqttClient(MqttClient):
    """MqttClient with a RecordingMqc instead of the paho client."""
    mqc: RecordingMqc   # pyright: ignore[reportIncompatibleVariableOverride]


def new_mqtt_client(**kwargs) -> RecordingMqttClient:
    params: dict[str, Any] = dict(mqtt_host='localhost', mqtt_port=1883, mqtt_clientid='ow2mqtt-test', topic_base='onewire/')
    params.update(kwargs)
    client = RecordingMqttClient(**params)
    client.mqc = RecordingMqc()
    return client


def reset_all() -> None:
    reset_daemon_opts()
    config_reader.reset()
    Device.clear_registry()


def component(pubs: dict, node_id: str, comp_id: str, platform: str) -> dict:
    """A component of a published device discovery config (checks its platform)."""
    comp = json.loads(pubs[f'homeassistant/device/{node_id}/config'])['components'][comp_id]
    assert comp['platform'] == platform, (comp_id, comp['platform'], platform)
    return comp
