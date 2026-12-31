"""The same with Home Assistant's MQTT integration and a real broker.

Needs amqtt (pip install amqtt), in an environment of its own if need be: give
the path of its command in AMQTT.
"""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time

import pytest
from test_restart import _entry, config_dir, end_settling, running, value  # noqa: F401

AMQTT = os.environ.get("AMQTT") or shutil.which("amqtt")
pytestmark = pytest.mark.skipif(not AMQTT, reason="no MQTT broker")
mqtt = pytest.importorskip("paho.mqtt.client")

from homeassistant.components.mqtt.const import (  # noqa: E402
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
)

TOPIC = "device/state"
BATTERY = "sensor.battery"
BATTERY_SEEN = "sensor.battery_last_seen"
MOTION = "sensor.motion"
MOTION_SEEN = "sensor.motion_last_seen"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def broker(tmp_path):
    port = free_port()
    config = tmp_path / "broker.yaml"
    config.write_text(
        "listeners:\n  default:\n    type: tcp\n"
        f"    bind: 127.0.0.1:{port}\n"
        "plugins:\n  amqtt.plugins.authentication.AnonymousAuthPlugin:\n"
        "    allow_anonymous: true\n"
    )
    process = subprocess.Popen(
        [AMQTT, "-c", str(config)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield port
    process.kill()
    process.wait()


class Proxy:
    """Between Home Assistant and the broker, to cut the connection."""

    async def start(self, target):
        self.target = target
        self.writers = []
        self.server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _accept(self, reader, writer):
        up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self.target)
        self.writers += [writer, up_writer]
        await asyncio.gather(
            self._pump(reader, up_writer), self._pump(up_reader, writer)
        )

    async def _pump(self, reader, writer):
        try:
            while data := await reader.read(65536):
                writer.write(data)
        except OSError:
            pass
        writer.close()

    def cut(self):
        for writer in self.writers:
            writer.close()
        self.writers.clear()


class Device:
    def __init__(self, port):
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.connect("127.0.0.1", port)
        self.client.loop_start()

    def discover(self):
        """Two sensors on one topic, like Zigbee2MQTT."""
        for name in ("battery", "motion"):
            config = {
                "name": name.title(),
                "unique_id": name,
                "state_topic": TOPIC,
                "value_template": "{{ value_json.%s }}" % name,
                "unit_of_measurement": "%",
                "availability_topic": "device/availability",
            }
            self.publish(f"homeassistant/sensor/{name}/config", json.dumps(config))
        self.publish("device/availability", "online")

    def publish(self, topic, payload, retain=True):
        self.client.publish(topic, payload, qos=1, retain=retain).wait_for_publish(5)

    async def report(self, hass, retain=True, topic=TOPIC, **values):
        await asyncio.sleep(1.1)  # the state holds whole seconds
        self.publish(topic, json.dumps(values), retain)
        await asyncio.sleep(0.5)
        await hass.async_block_till_done()

    def stop(self):
        self.client.disconnect()
        self.client.loop_stop()


async def wait_for(hass, entity_id, state):
    for _ in range(200):
        if (now := hass.states.get(entity_id)) and now.state == state:
            await hass.async_block_till_done()
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{entity_id} is {now}, not {state}")


def run_mqtt(test, config_dir, broker):  # noqa: F811
    """Set everything up with a first report, then run test after a restart."""

    async def run():
        proxy = Proxy()
        await proxy.start(broker)
        device = Device(broker)
        device.discover()
        async with running(config_dir, setup=False) as hass:
            await hass.config_entries.async_add(
                _entry(
                    "mqtt",
                    {"broker": "127.0.0.1", "port": proxy.port},
                    CONFIG_ENTRY_VERSION,
                    CONFIG_ENTRY_MINOR_VERSION,
                )
            )
            await wait_for(hass, BATTERY, "unknown")
            await hass.config_entries.async_add(
                _entry(
                    "real_last_sensors",
                    {"source_entities": [BATTERY, MOTION], "sensor_types": ["last_seen"]},
                    version=2,
                )
            )
            await hass.async_block_till_done()
            await device.report(hass, battery=85, motion=0, linkquality=100)
            first = value(hass, BATTERY_SEEN)
            assert first != "unknown"
            await device.report(hass, battery=85, motion=0, linkquality=100)
            seen = value(hass, BATTERY_SEEN)
            assert seen > first, "a repeated value counts"
        await asyncio.sleep(1.1)
        await test(proxy, device, seen)
        device.stop()
        proxy.server.close()

    loop = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(run(), loop_factory=loop)


ORDER = ("real_last_sensors", "mqtt")


def test_restart(config_dir, broker):  # noqa: F811
    async def test(proxy, device, seen):
        async with running(config_dir, domains=ORDER) as hass:
            await wait_for(hass, BATTERY, "85")
            await device.report(hass, battery=85, motion=0, linkquality=100)
            assert value(hass, BATTERY_SEEN) == seen, "retained, then cached message"
            await device.report(hass, linkquality=101, motion=0, battery=85)
            assert value(hass, BATTERY_SEEN) > seen, "a real message counts at once"

    run_mqtt(test, config_dir, broker)


def test_settled(config_dir, broker, monkeypatch):  # noqa: F811
    async def test(proxy, device, seen):
        end_settling(monkeypatch)
        async with running(config_dir, domains=ORDER) as hass:
            await wait_for(hass, BATTERY, "85")
            assert value(hass, BATTERY_SEEN) == seen, "retained message"
            await device.report(hass, battery=85, motion=0, linkquality=100)
            both = value(hass, BATTERY_SEEN)
            assert both > seen, "an identical message counts"
            await device.report(hass, motion=0)
            assert value(hass, BATTERY_SEEN) == both, "message without its value"
            assert value(hass, MOTION_SEEN) > both
            await device.report(hass, battery=85, motion=0, topic="device/other")
            assert value(hass, BATTERY_SEEN) == both, "another device"

    run_mqtt(test, config_dir, broker)


def test_reconnection(config_dir, broker, monkeypatch):  # noqa: F811
    async def test(proxy, device, seen):
        end_settling(monkeypatch, 5)
        async with running(config_dir, domains=ORDER) as hass:
            await wait_for(hass, BATTERY, "85")
            await asyncio.sleep(5)
            proxy.cut()
            await wait_for(hass, BATTERY, "unavailable")
            await wait_for(hass, BATTERY, "85")
            assert value(hass, BATTERY_SEEN) == seen, "reconnection"
            await device.report(hass, battery=85, motion=0, linkquality=100)
            assert value(hass, BATTERY_SEEN) == seen, "cache after the reconnection"
            await asyncio.sleep(5)
            await device.report(hass, battery=85, motion=0, linkquality=100)
            assert value(hass, BATTERY_SEEN) > seen, "settled again"

    run_mqtt(test, config_dir, broker)


def test_reload(config_dir, broker, monkeypatch):  # noqa: F811
    async def test(proxy, device, seen):
        end_settling(monkeypatch)
        async with running(config_dir, domains=ORDER) as hass:
            await wait_for(hass, BATTERY, "85")
            entry = hass.config_entries.async_entries("mqtt")[0]
            await hass.config_entries.async_reload(entry.entry_id)
            await wait_for(hass, BATTERY, "85")
            assert value(hass, BATTERY_SEEN) == seen, "reload"
            await device.report(hass, battery=85, motion=0, linkquality=100)
            assert value(hass, BATTERY_SEEN) > seen, "still listening"

    run_mqtt(test, config_dir, broker)


def test_topics_not_found(config_dir, broker, monkeypatch):  # noqa: F811
    """If Home Assistant changes inside, the minute of waiting is what remains."""

    async def test(proxy, device, seen):
        module = sys.modules["custom_components.real_last_sensors.mqtt_reports"]
        monkeypatch.setattr(module, "_state_topics", lambda config: {})
        async with running(config_dir, domains=ORDER) as hass:
            await wait_for(hass, BATTERY, "85")
            assert value(hass, BATTERY_SEEN) == seen
            await device.report(hass, battery=84, motion=0, linkquality=100)
            assert value(hass, BATTERY_SEEN) > seen

    run_mqtt(test, config_dir, broker)
