"""Listen to the MQTT messages of a source entity.

Its state isn't enough: the MQTT integration doesn't write it again when a value
is repeated (unless force_update is set), and writes it without any new message
when the connection comes back.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import hashlib
import json
import logging

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

_NO_VALUE = ("", "None", None)


def _digest(payload) -> str:
    """Identify a payload, whatever the order of its JSON keys."""
    try:
        payload = json.dumps(json.loads(payload), sort_keys=True)
    except (TypeError, ValueError):
        payload = str(payload)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _state_topics(config: dict) -> dict[str, list]:
    """Return the topics that carry the entity's state, with their templates."""
    topics: dict[str, list] = {}
    for key, topic in config.items():
        if (
            not key.endswith("_topic")
            or key.endswith("command_topic")
            or key == "availability_topic"
            or not isinstance(topic, str)
        ):
            continue
        name = key.removesuffix("_topic")
        names = [f"{name}_template", f"{name}_value_template"]
        if name == "state":
            names.insert(0, "value_template")
        template = next((config[n] for n in names if config.get(n) is not None), None)
        topics.setdefault(topic, []).append(template)
    return topics


class MqttReports:
    """Call on_report for each message that shows the device is alive."""

    def __init__(
        self,
        hass: HomeAssistant,
        source: str,
        payloads: dict[str, str],
        on_report: Callable[[datetime], None],
        on_connected: Callable[[], None],
        is_settling: Callable[[], bool],
    ) -> None:
        self.payloads = payloads
        self._hass = hass
        self._source = source
        self._on_report = on_report
        self._on_connected = on_connected
        self._is_settling = is_settling
        self._config = None
        self._listening = False
        self._unsubs: list = []

    @callback
    def async_sync(self, entity) -> bool:
        """Follow the entity's topics; return False if it has none to listen to.

        The topics are only in the entity's private configuration. Should it
        change, the source is treated like one of any other integration.
        """
        config = None
        if entity is not None and entity.platform.platform_name == "mqtt":
            config = getattr(entity, "_config", None)
        if config is self._config:
            return self._listening
        self.async_stop()
        if not isinstance(config, dict) or not (topics := _state_topics(config)):
            return False
        self._config = config
        self._listening = True
        self._hass.async_create_task(self._async_subscribe(config, topics))
        return True

    @callback
    def async_stop(self) -> None:
        self._config = None
        self._listening = False
        unsubs, self._unsubs = self._unsubs, []
        for unsub in unsubs:
            try:
                unsub()
            except HomeAssistantError:
                pass  # the MQTT integration was reloaded meanwhile

    async def _async_subscribe(self, config: dict, topics: dict[str, list]) -> None:
        # Loaded already, as the entity is there; not a dependency otherwise
        from homeassistant.components import mqtt  # noqa: PLC0415

        @callback
        def on_connection(connected: bool) -> None:
            if connected and config is self._config:
                self._on_connected()

        unsubs = [mqtt.async_subscribe_connection_status(self._hass, on_connection)]
        try:
            for topic, templates in topics.items():

                @callback
                def on_message(msg, templates=templates) -> None:
                    if config is self._config:
                        self._on_message(msg, templates)

                unsubs.append(
                    await mqtt.async_subscribe(
                        self._hass,
                        topic,
                        on_message,
                        config.get("qos", 0),
                        config.get("encoding") or None,
                    )
                )
        except HomeAssistantError as err:
            _LOGGER.debug("Can't listen to the topics of %s: %s", self._source, err)
            if config is self._config:
                self._listening = False
        if config is self._config:
            self._unsubs = unsubs
        else:
            for unsub in unsubs:
                unsub()

    @callback
    def _on_message(self, msg, templates: list) -> None:
        if not any(self._has_value(msg.payload, template) for template in templates):
            return
        digest = _digest(msg.payload)
        previous = self.payloads.get(msg.topic, digest)
        self.payloads[msg.topic] = digest
        if msg.retain:
            return  # An old message, sent by the broker when subscribing
        # After a restart or a reconnection, Zigbee2MQTT publishes its cache.
        # A real message differs, if only by its signal strength.
        if previous == digest and self._is_settling():
            return
        self._on_report(dt_util.utcnow())

    def _has_value(self, payload, template) -> bool:
        """Tell whether a message, maybe shared by several entities, is for this one."""
        if template is None:
            return payload not in _NO_VALUE
        value = template.async_render_with_possible_json_value(
            payload,
            None,
            variables={
                "entity_id": self._source,
                "this": self._hass.states.get(self._source),
            },
        )
        return value not in _NO_VALUE
