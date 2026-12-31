from __future__ import annotations
import logging
from datetime import datetime, timedelta
from homeassistant.components.sensor import SensorEntity
from homeassistant.const import ATTR_RESTORED, EntityCategory
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.event import (
    async_call_later,
    async_track_entity_registry_updated_event,
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.helpers.device import async_entity_id_to_device
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util, slugify
from homeassistant.const import STATE_UNKNOWN, STATE_UNAVAILABLE, CONF_NAME
from .const import (
    CONF_SOURCE_ENTITY,
    CONF_SOURCE_ENTITIES,
    CONF_SENSOR_TYPES,
    SENSOR_TYPE_CHANGED,
    SENSOR_TYPE_SEEN,
    SENSOR_TYPE_UNAVAILABLE,
    CONF_UNAVAILABLE_DEBOUNCE,
    CONF_STARTUP_GRACE,
    DEFAULT_UNAVAILABLE_DEBOUNCE,
    DEFAULT_STARTUP_GRACE,
)
from .mqtt_reports import MqttReports

_LOGGER = logging.getLogger(__name__)

# How long after a restart (or a reload of the source) an unchanged value is
# taken for the old one being put back, not for a report from the device, when
# nothing tells which it is. Also after a connection to the MQTT broker:
# Zigbee2MQTT publishes its cached states 30 s later.
SEEN_SETTLE_TIME = timedelta(seconds=60)

TYPE_LABELS = {
    SENSOR_TYPE_CHANGED: "Last Changed",
    SENSOR_TYPE_SEEN: "Last Seen",
    SENSOR_TYPE_UNAVAILABLE: "Last Unavailable",
}
TYPE_SUFFIXES = {
    SENSOR_TYPE_CHANGED: "last_changed",
    SENSOR_TYPE_SEEN: "last_seen",
    SENSOR_TYPE_UNAVAILABLE: "last_unavailable",
}
TYPE_ICONS = {
    SENSOR_TYPE_CHANGED: "mdi:clock-check-outline",
    SENSOR_TYPE_SEEN: "mdi:eye-check-outline",
    SENSOR_TYPE_UNAVAILABLE: "mdi:lan-disconnect",
}


def _source_entity_name(hass: HomeAssistant, entity_id: str) -> str:
    """Derive the source entity's own name from its entity_id slug.

    Deliberately ignores the source's friendly-name override: the entity_id
    is the user's latest explicit choice, while the override may still hold a
    stale name from before a rename. Users who want a different label should
    use this integration's custom name option.
    """
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get(entity_id)

    device_name = None
    if entry and entry.device_id:
        device = dr.async_get(hass).async_get(entry.device_id)
        if device:
            device_name = device.name_by_user or device.name

    slug = entity_id.split(".", 1)[1]
    if device_name:
        device_slug = slugify(device_name)
        if device_slug and slug.startswith(device_slug + "_"):
            slug = slug[len(device_slug) + 1:]
    return slug.replace("_", " ").title() if slug else entity_id


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    """Set up sensors for a config entry."""
    entities = []
    custom_name = entry.data.get(CONF_NAME)
    if CONF_SOURCE_ENTITIES in entry.data:
        entities = entry.data[CONF_SOURCE_ENTITIES]
    elif CONF_SOURCE_ENTITY in entry.data:
        entities = [entry.data[CONF_SOURCE_ENTITY]]

    sensor_types = entry.data.get(CONF_SENSOR_TYPES, [SENSOR_TYPE_CHANGED])
    debounce = timedelta(
        seconds=entry.options.get(
            CONF_UNAVAILABLE_DEBOUNCE, DEFAULT_UNAVAILABLE_DEBOUNCE
        )
    )
    grace = timedelta(
        seconds=entry.options.get(CONF_STARTUP_GRACE, DEFAULT_STARTUP_GRACE)
    )
    single_custom_name = custom_name if len(entities) == 1 else None
    has_custom_name = bool(single_custom_name)

    ent_reg = er.async_get(hass)

    sensors = []
    for entity_id in entities:
        if ent_reg.async_get(entity_id) is None:
            _LOGGER.debug(
                "Skipping %s: not in entity registry (renamed or removed upstream)",
                entity_id,
            )
            continue

        source_name = single_custom_name or _source_entity_name(hass, entity_id)
        source_object_id = entity_id.split(".", 1)[1]
        for sensor_type in sensor_types:
            type_suffix = TYPE_SUFFIXES[sensor_type]
            type_label = TYPE_LABELS[sensor_type]

            if has_custom_name:
                desired_object_id = slugify(f"{source_name} {type_label}")
            else:
                desired_object_id = f"{source_object_id}_{type_suffix}"

            sensors.append(
                RealLastSensor(
                    entity_id,
                    sensor_type,
                    source_name,
                    async_entity_id_to_device(hass, entity_id),
                    has_custom_name=has_custom_name,
                    desired_object_id=desired_object_id,
                    debounce=debounce,
                    grace=grace,
                )
            )
    async_add_entities(sensors)


class RealLastSensor(RestoreEntity, SensorEntity):
    """Sensor that tracks when an entity last changed or was last seen."""

    _attr_should_poll = False
    _attr_device_class = "timestamp"
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        source_entity: str,
        sensor_type: str,
        source_name: str,
        device_entry: dr.DeviceEntry | None = None,
        has_custom_name: bool = False,
        desired_object_id: str | None = None,
        debounce: timedelta | None = None,
        grace: timedelta | None = None,
    ):
        self._source = source_entity
        self._sensor_type = sensor_type
        # Link to the source's device without claiming it. Since HA 2026.8 a
        # device belongs to a single config entry, so a device_info carrying
        # the source's identifiers would fork a duplicate device instead.
        self.device_entry = device_entry
        if has_custom_name:
            self._attr_has_entity_name = False

        type_label = TYPE_LABELS[sensor_type]
        type_suffix = TYPE_SUFFIXES[sensor_type]

        self._attr_name = f"{source_name} {type_label}"
        self._attr_unique_id = f"{source_entity.replace('.', '_')}_{type_suffix}"
        self._attr_icon = TYPE_ICONS[sensor_type]

        # suggested_object_id only applies on first registration, so any
        # later user rename via HA's UI is preserved.
        if desired_object_id:
            self._attr_suggested_object_id = desired_object_id

        self._attr_native_value = None
        self._previous_state = None
        self._unsubs: list = []

        # Last Seen bookkeeping
        self._seen_state: str | None = None
        self._ha_starting = False
        self._settling_until: datetime | None = None
        self._heard: datetime | None = None
        self._mqtt: MqttReports | None = None

        # Last Unavailable bookkeeping
        self._last_available: datetime | None = None
        self._outage_duration: float | None = None
        self._outage_ongoing = False
        self._outage_since_startup = False
        self._pending_drop: datetime | None = None
        self._cancel_debounce = None
        self._grace_until: datetime | None = None
        self._started_at: datetime | None = None
        self._debounce = (
            debounce
            if debounce is not None
            else timedelta(seconds=DEFAULT_UNAVAILABLE_DEBOUNCE)
        )
        self._grace = (
            grace if grace is not None else timedelta(seconds=DEFAULT_STARTUP_GRACE)
        )

    @property
    def extra_state_attributes(self):
        attrs = {"source_entity": self._source, "sensor_type": self._sensor_type}
        if self._sensor_type == SENSOR_TYPE_CHANGED:
            attrs["previous_valid_state"] = self._previous_state
        elif self._sensor_type == SENSOR_TYPE_UNAVAILABLE:
            source = self.hass.states.get(self._source) if self.hass else None
            attrs["currently_unavailable"] = (
                source is not None and source.state == STATE_UNAVAILABLE
            )
            attrs["outage_ongoing"] = self._outage_ongoing
            attrs["outage_since_startup"] = self._outage_since_startup
            attrs["last_available"] = (
                self._last_available.isoformat() if self._last_available else None
            )
            attrs["last_outage_duration_seconds"] = self._outage_duration
        return attrs

    @property
    def extra_restore_state_data(self):
        """Save the value last seen, to recognise it after a restart."""
        if self._sensor_type != SENSOR_TYPE_SEEN:
            return None
        return RestoredExtraData(
            {
                "seen_state": self._seen_state,
                "mqtt_payloads": self._mqtt.payloads if self._mqtt else {},
            }
        )

    async def async_added_to_hass(self):
        await super().async_added_to_hass()

        if (state := await self.async_get_last_state()) is not None:
            self._attr_native_value = dt_util.parse_datetime(state.state)
            if self._sensor_type == SENSOR_TYPE_CHANGED:
                self._previous_state = state.attributes.get("previous_valid_state")
            elif self._sensor_type == SENSOR_TYPE_UNAVAILABLE:
                self._outage_ongoing = bool(state.attributes.get("outage_ongoing"))
                self._outage_since_startup = bool(
                    state.attributes.get("outage_since_startup")
                )
                if raw := state.attributes.get("last_available"):
                    self._last_available = dt_util.parse_datetime(raw)
                self._outage_duration = state.attributes.get(
                    "last_outage_duration_seconds"
                )

        if self._sensor_type == SENSOR_TYPE_CHANGED:
            self._setup_changed_tracking()
        elif self._sensor_type == SENSOR_TYPE_UNAVAILABLE:
            self._setup_unavailable_tracking()
        else:
            extra = await self.async_get_last_extra_data()
            saved = extra.as_dict() if extra else {}
            self._seen_state = saved.get("seen_state")
            self._setup_seen_tracking(dict(saved.get("mqtt_payloads") or {}))

        self._sync_device_link()
        self.async_on_remove(
            async_track_entity_registry_updated_event(
                self.hass, self._source, self._on_source_registry_updated
            )
        )

    @callback
    def _on_source_registry_updated(self, event) -> None:
        data = event.data
        if data["action"] == "create" or (
            data["action"] == "update" and "device_id" in data["changes"]
        ):
            self._sync_device_link()

    @callback
    def _sync_device_link(self) -> None:
        """Keep this sensor on the same device as its source entity.

        The device link is only resolved once, at setup. If the source's
        integration fails to load and its device is removed, HA detaches this
        sensor from it, and nothing re-attaches it once the integration
        recreates the device. Following the source's registry entry fixes
        that without a reload.
        """
        ent_reg = er.async_get(self.hass)
        source_entry = ent_reg.async_get(self._source)
        own_entry = ent_reg.async_get(self.entity_id)
        if source_entry is None or own_entry is None:
            return
        if own_entry.device_id == source_entry.device_id:
            return
        _LOGGER.debug(
            "Relinking %s to the device of %s", self.entity_id, self._source
        )
        # The entity picks up the new device_entry from its own registry
        # update event.
        ent_reg.async_update_entity(
            self.entity_id, device_id=source_entry.device_id
        )

    def _setup_changed_tracking(self):
        """Track actual state value changes only."""

        @callback
        def on_state_change(event):
            new = event.data.get("new_state")
            if new is None or new.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                return
            if self._previous_state == new.state:
                return
            self._previous_state = new.state
            self._attr_native_value = datetime.now().astimezone()
            self.async_write_ha_state()

        self._unsubs = [
            async_track_state_change_event(self.hass, [self._source], on_state_change),
        ]

    def _setup_seen_tracking(self, mqtt_payloads: dict[str, str]):
        """Track any valid state report (changed or unchanged).

        The source's old value is also written again when nothing was heard
        from the device: restored by its integration at startup, sent by the
        MQTT broker as a retained message, or published from a bridge's cache.
        A different value always counts. An unchanged one counts if it comes
        from a real MQTT message or was just fetched; when nothing tells, it
        counts once things have settled.
        """

        @callback
        def _settle() -> None:
            self._settling_until = dt_util.utcnow() + SEEN_SETTLE_TIME

        @callback
        def _is_settling() -> bool:
            return self._ha_starting or (
                self._settling_until is not None
                and dt_util.utcnow() < self._settling_until
            )

        @callback
        def _stamp(when: datetime) -> None:
            self._heard = None
            self._attr_native_value = when
            self.async_write_ha_state()

        @callback
        def _on_mqtt_report(when: datetime) -> None:
            self._heard = when
            # Once the source has been written, if the message changes it
            self.hass.loop.call_soon(_stamp_heard)

        @callback
        def _stamp_heard() -> None:
            source = self.hass.states.get(self._source)
            # Otherwise wait for the source to become valid
            if (
                self._heard is not None
                and self._mqtt is not None
                and source is not None
                and source.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
            ):
                self._seen_state = source.state
                _stamp(self._heard)

        @callback
        def _on_valid_state(value: str, just_loaded: bool = False) -> None:
            entity = self._source_entity()
            if self._mqtt.async_sync(entity):
                counts = False
            elif self._is_polled(entity):
                # One that can restore its state may do so in its first write
                counts = not (just_loaded and isinstance(entity, RestoreEntity))
            else:
                counts = not _is_settling()
            # Saved by a version that didn't keep the value: assume it is the same
            same = self._seen_state is None or self._seen_state == value
            self._seen_state = value
            if self._heard is not None:
                _stamp(self._heard)
            elif counts or not same or self._attr_native_value is None:
                _stamp(dt_util.utcnow())

        @callback
        def on_state_change(event):
            old = event.data.get("old_state")
            new = event.data.get("new_state")
            if new is None:
                return
            just_loaded = old is None or bool(old.attributes.get(ATTR_RESTORED))
            if just_loaded:
                _settle()
            if new.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                self._mqtt.async_sync(self._source_entity())
                return
            _on_valid_state(new.state, just_loaded)

        @callback
        def on_state_report(event):
            state = self.hass.states.get(event.data["entity_id"])
            if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                return
            _on_valid_state(state.state)

        self._mqtt = MqttReports(
            self.hass,
            self._source,
            mqtt_payloads,
            _on_mqtt_report,
            _settle,
            _is_settling,
        )
        self._mqtt.async_sync(self._source_entity())

        if self.hass.state is not CoreState.running:
            self._ha_starting = True

            @callback
            def _on_started(_hass) -> None:
                self._ha_starting = False
                _settle()

            self.async_on_remove(async_at_started(self.hass, _on_started))

        self._unsubs = [
            async_track_state_change_event(self.hass, [self._source], on_state_change),
            async_track_state_report_event(self.hass, [self._source], on_state_report),
            self._mqtt.async_stop,
        ]

    def _source_entity(self):
        """Return the source's entity object, if it is loaded."""
        component = self.hass.data.get(DATA_INSTANCES, {}).get(
            self._source.split(".", 1)[0]
        )
        return component.get_entity(self._source) if component else None

    @staticmethod
    def _is_polled(entity) -> bool:
        if entity is None:
            return False
        coordinator = getattr(entity, "coordinator", None)
        return entity.should_poll or (
            isinstance(coordinator, DataUpdateCoordinator)
            and coordinator.update_interval is not None
        )

    def _setup_unavailable_tracking(self):
        """Track when the source last dropped to unavailable.

        Two filters keep this from degenerating into a restart clock:
        a startup grace period, during which drops are ignored outright
        (integrations mark their entities unavailable until they have loaded),
        and a debounce, so only a drop that is still standing when it
        elapses is recorded. The timestamp committed is the moment
        of the drop, not the moment the debounce elapsed.
        """
        @callback
        def _close_outage(recovered_at: datetime) -> None:
            self._outage_ongoing = False
            self._outage_since_startup = False
            self._last_available = recovered_at
            if self._attr_native_value is not None:
                self._outage_duration = round(
                    (recovered_at - self._attr_native_value).total_seconds()
                )

        @callback
        def _close_stale_outage() -> bool:
            """Close a restored outage whose recovery this sensor never saw.

            The source can come back while HA is down, or before this sensor
            starts listening (its integration loaded first). Left alone, the
            outage would stay "ongoing" and swallow the next real drop.
            """
            source = self.hass.states.get(self._source)
            if (
                not self._outage_ongoing
                or source is None
                or source.state == STATE_UNAVAILABLE
            ):
                return False
            _close_outage(source.last_changed)
            return True

        @callback
        def _end_of_grace(_now) -> None:
            """Commit an outage that is still standing when the grace ends.

            The grace period only exists to give integrations time to load.
            A source that is still unavailable once it is over has either
            dropped while the grace was open, or never came back after the
            restart (an integration that failed to load); both are real
            outages. An outage already ongoing before the restart keeps its
            restored timestamp, so a device that stays offline across
            restarts is not re-stamped each time.
            """
            self._grace_until = None
            if _close_stale_outage():
                self.async_write_ha_state()
                return
            source = self.hass.states.get(self._source)
            if source is None or source.state != STATE_UNAVAILABLE:
                return
            if self._outage_ongoing or self._started_at is None:
                return
            self._outage_since_startup = (
                source.last_changed <= self._started_at + self._debounce
            )
            self._attr_native_value = source.last_changed
            self._outage_ongoing = True
            self.async_write_ha_state()

        if self.hass.state is not CoreState.running:
            self._grace_until = dt_util.utcnow() + self._grace

            @callback
            def _on_started(_hass) -> None:
                self._started_at = dt_util.utcnow()
                self._grace_until = self._started_at + self._grace
                self.async_on_remove(
                    async_call_later(self.hass, self._grace, _end_of_grace)
                )

            self.async_on_remove(async_at_started(self.hass, _on_started))
        elif not _close_stale_outage() and (
            self._attr_native_value is None
            and (source := self.hass.states.get(self._source)) is not None
            and source.state == STATE_UNAVAILABLE
        ):
            # Entry added for an already-offline entity: HA has been up long
            # enough that the source's own last_changed is trustworthy, so
            # adopt it rather than starting blank.
            self._attr_native_value = source.last_changed
            self._outage_ongoing = True
            self._outage_since_startup = False

        @callback
        def _commit_drop(_now) -> None:
            self._cancel_debounce = None
            source = self.hass.states.get(self._source)
            if source is None or source.state != STATE_UNAVAILABLE:
                self._pending_drop = None
                return
            self._attr_native_value = self._pending_drop
            self._pending_drop = None
            self._outage_ongoing = True
            self._outage_since_startup = False
            self.async_write_ha_state()

        @callback
        def _cancel_pending() -> None:
            if self._cancel_debounce is not None:
                self._cancel_debounce()
                self._cancel_debounce = None
            self._pending_drop = None

        @callback
        def on_state_change(event):
            old = event.data.get("old_state")
            new = event.data.get("new_state")
            was_unavailable = old is not None and old.state == STATE_UNAVAILABLE
            is_unavailable = new is not None and new.state == STATE_UNAVAILABLE

            if new is None:
                # Source entity removed, not an outage.
                _cancel_pending()
            elif is_unavailable:
                if self._outage_ongoing or self._cancel_debounce is not None:
                    pass
                elif self._grace_until and dt_util.utcnow() < self._grace_until:
                    _LOGGER.debug(
                        "Ignoring %s going unavailable during startup grace",
                        self._source,
                    )
                else:
                    self._pending_drop = new.last_changed
                    self._cancel_debounce = async_call_later(
                        self.hass, self._debounce, _commit_drop
                    )
            else:
                # Back to any non-unavailable state: a pending drop was a blip.
                _cancel_pending()
                if self._outage_ongoing:
                    _close_outage(new.last_changed)
                    self.async_write_ha_state()
                    return

            # currently_unavailable is computed on write, so write whenever
            # the source flips, or it would lag until the next commit.
            if was_unavailable != is_unavailable:
                self.async_write_ha_state()

        self._unsubs = [
            async_track_state_change_event(self.hass, [self._source], on_state_change),
        ]

    async def async_will_remove_from_hass(self):
        self._heard = None
        if self._cancel_debounce is not None:
            self._cancel_debounce()
            self._cancel_debounce = None
        for unsub in self._unsubs:
            unsub()
