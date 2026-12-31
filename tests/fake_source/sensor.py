"""One battery sensor, coming back after a restart in one of two ways.

restore: its first write already holds the value it had before (RestoreSensor).
retained: it starts unknown, and the value is delivered later (MQTT).
"""

from homeassistant.components.sensor import RestoreSensor


async def async_setup_entry(hass, entry, async_add_entities):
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
