"""Restart Home Assistant for real: stop one instance, start another on its files."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import shutil
import sys
from types import MappingProxyType

from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
import pytest

SOURCE = "sensor.fake_battery"
SEEN = "sensor.fake_battery_last_seen"
CHANGED = "sensor.fake_battery_last_changed"
ROOT = Path(__file__).parent.parent


@pytest.fixture
def config_dir(tmp_path):
    components = tmp_path / "custom_components"
    shutil.copytree(
        ROOT / "custom_components/real_last_sensors", components / "real_last_sensors"
    )
    shutil.copytree(ROOT / "tests/fake_source", components / "fake_source")
    # A regular package, so that it wins over the repo's own folder
    (components / "__init__.py").touch()
    (tmp_path / "configuration.yaml").touch()
    path = list(sys.path)
    sys.path.insert(0, str(tmp_path))
    yield tmp_path
    sys.path[:] = path
    for name in [m for m in sys.modules if m.split(".")[0] == "custom_components"]:
        del sys.modules[name]


def _entry(domain, data, version=1, minor_version=1):
    return ConfigEntry(
        domain=domain,
        data=data,
        version=version,
        minor_version=minor_version,
        title=domain,
        source="user",
        unique_id=None,
        options={},
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )


@asynccontextmanager
async def running(
    config_dir, mode=None, setup=True, domains=("real_last_sensors", "fake_source")
):
    """Run Home Assistant on config_dir; give mode on the first run only."""
    hass = HomeAssistant(str(config_dir))
    hass.config_entries = ConfigEntries(hass, {})
    loader.async_setup(hass)
    # None in older versions, False if it failed
    assert await bootstrap.async_load_base_functionality(hass) is not False
    assert await async_setup_component(hass, "homeassistant", {})
    # MQTT depends on these, for its config flow only: no web server here
    hass.config.components.update({"http", "file_upload"})
    if mode:
        await hass.async_start()
        await hass.config_entries.async_add(_entry("fake_source", {"mode": mode}))
        await hass.async_block_till_done()
        await hass.config_entries.async_add(
            _entry(
                "real_last_sensors",
                {
                    "source_entities": [SOURCE],
                    "sensor_types": ["last_changed", "last_seen"],
                },
                version=2,
            )
        )
    elif not setup:
        await hass.async_start()
    else:
        # Worst order: our sensors listen before the source writes its state.
        for domain in domains:
            for entry in hass.config_entries.async_entries(domain):
                await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await hass.async_start()
    await hass.async_block_till_done()
    try:
        yield hass
    finally:
        await hass.async_stop(force=True)


async def report(hass, value):
    hass.data["fake_source"].report(value)
    await hass.async_block_till_done()


def value(hass, entity_id):
    return hass.states.get(entity_id).state


async def first_run(config_dir, mode):
    """Report 85 twice, and return Last Seen: the time of the second one."""
    async with running(config_dir, mode) as hass:
        await report(hass, 85)
        first = value(hass, SEEN)
        await asyncio.sleep(1.1)  # the state holds whole seconds
        await report(hass, 85)
        seen = value(hass, SEEN)
        assert seen > first
        assert value(hass, CHANGED) == first
    await asyncio.sleep(1.1)
    return seen


def end_settling(monkeypatch, seconds=0):
    sensor = sys.modules["custom_components.real_last_sensors.sensor"]
    monkeypatch.setattr(sensor, "SEEN_SETTLE_TIME", sensor.timedelta(seconds=seconds))


def test_kept_when_the_source_does_not_load(config_dir):
    """Saving and restoring work: only the source's writes can reset it."""

    async def run():
        seen = await first_run(config_dir, "restore")
        async with running(config_dir, domains=("real_last_sensors",)) as hass:
            assert value(hass, SEEN) == seen

    asyncio.run(run())


def test_first_restart_after_updating(config_dir):
    """Older versions didn't save the value that was seen."""

    async def run():
        seen = await first_run(config_dir, "restore")
        path = config_dir / ".storage/core.restore_state"
        saved = json.loads(path.read_text(encoding="utf-8"))
        for item in saved["data"]:
            if item["state"]["entity_id"] == SEEN:
                item["extra_data"] = None
        path.write_text(json.dumps(saved), encoding="utf-8")
        async with running(config_dir) as hass:
            assert value(hass, SEEN) == seen

    asyncio.run(run())


def test_source_restores_its_state(config_dir):
    async def run():
        seen = await first_run(config_dir, "restore")
        async with running(config_dir) as hass:
            assert value(hass, SOURCE) == "85"
            assert value(hass, SEEN) == seen

    asyncio.run(run())


def test_source_gets_its_old_value_again(config_dir):
    """MQTT retained message, then Zigbee2MQTT publishing its cache."""

    async def run():
        seen = await first_run(config_dir, "retained")
        async with running(config_dir) as hass:
            assert value(hass, SOURCE) == "unknown"
            await report(hass, 85)
            assert value(hass, SEEN) == seen
            await report(hass, 85)
            assert value(hass, SEEN) == seen

    asyncio.run(run())


def test_polled_source_counts_at_once(config_dir):
    """The value was fetched at startup: the device did answer."""

    async def run():
        async with running(config_dir, "polled") as hass:
            await report(hass, 85)
            seen = value(hass, SEEN)
        await asyncio.sleep(1.1)
        async with running(config_dir) as hass:
            assert value(hass, SOURCE) == "85"
            assert value(hass, SEEN) > seen

    asyncio.run(run())


def test_polled_source_that_restores(config_dir):
    """Its first value may be the old one, the next was fetched."""

    async def run():
        async with running(config_dir, "polled_restore") as hass:
            await report(hass, 85)
            seen = value(hass, SEEN)
        await asyncio.sleep(1.1)
        async with running(config_dir) as hass:
            assert value(hass, SEEN) == seen
            await report(hass, 85)
            assert value(hass, SEEN) > seen

    asyncio.run(run())


def test_new_value_counts_at_once(config_dir):
    async def run():
        seen = await first_run(config_dir, "restore")
        async with running(config_dir) as hass:
            await report(hass, 84)
            assert value(hass, SEEN) > seen

    asyncio.run(run())


def test_same_value_counts_once_settled(config_dir, monkeypatch):
    async def run():
        seen = await first_run(config_dir, "retained")
        end_settling(monkeypatch)
        async with running(config_dir) as hass:
            await report(hass, 85)
            assert value(hass, SEEN) > seen

    asyncio.run(run())


def test_kept_over_two_restarts(config_dir):
    async def run():
        seen = await first_run(config_dir, "restore")
        for _ in range(2):
            async with running(config_dir) as hass:
                assert value(hass, SEEN) == seen
            await asyncio.sleep(1.1)

    asyncio.run(run())


def test_source_integration_reloaded(config_dir):
    async def run():
        async with running(config_dir, "restore") as hass:
            await report(hass, 85)
            seen = value(hass, SEEN)
            await asyncio.sleep(1.1)
            entry = hass.config_entries.async_entries("fake_source")[0]
            await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            assert value(hass, SOURCE) in ("85", "unknown")
            await report(hass, 85)
            assert value(hass, SEEN) == seen

    asyncio.run(run())
