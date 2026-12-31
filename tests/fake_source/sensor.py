"""One battery sensor, coming back after a restart in one of these ways.

restore: its first write already holds the value it had before (RestoreSensor).
retained: it starts unknown, and the value is delivered later.
polled: its value is fetched from the device, at startup too.
polled_restore: polled, but its first value is the one it had before.
"""

from datetime import timedelta
import logging

from homeassistant.components.sensor import RestoreSensor, SensorEntity
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.data["mode"].startswith("polled"):

        async def fetch():
            return 85

        coordinator = DataUpdateCoordinator(
            hass,
            logging.getLogger(__name__),
            config_entry=entry,
            name="fake",
            update_method=fetch,
            update_interval=timedelta(hours=24),
        )
        await coordinator.async_config_entry_first_refresh()
        restores = entry.data["mode"] == "polled_restore"
        sensor = (PolledRestoreSensor if restores else PolledSensor)(coordinator)
    else:
        sensor = FakeSensor(entry.data["mode"])
    hass.data["fake_source"] = sensor
    async_add_entities([sensor])


class FakeSensor(RestoreSensor):
    _attr_should_poll = False
    _attr_unique_id = "fake_battery"
    _attr_name = "Fake battery"

    def __init__(self, mode):
        self._mode = mode

    async def async_added_to_hass(self):
        if self._mode == "restore" and (
            last := await self.async_get_last_sensor_data()
        ):
            self._attr_native_value = last.native_value

    def report(self, value):
        self._attr_native_value = value
        self.async_write_ha_state()


class PolledSensor(CoordinatorEntity, SensorEntity):
    _attr_unique_id = "fake_battery"
    _attr_name = "Fake battery"

    @property
    def native_value(self):
        return self.coordinator.data

    def report(self, value):
        self.coordinator.async_set_updated_data(value)


class PolledRestoreSensor(PolledSensor, RestoreSensor):
    pass
