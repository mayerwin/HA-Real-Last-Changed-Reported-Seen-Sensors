"""Home Assistant wants a config flow to set up a config entry."""

from homeassistant.config_entries import ConfigFlow


class FakeSourceFlow(ConfigFlow, domain="fake_source"):
    VERSION = 1
