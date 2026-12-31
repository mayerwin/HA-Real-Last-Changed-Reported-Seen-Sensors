# HA Real Last Changed/Reported/Seen Sensors

A Home Assistant custom integration that creates persistent timestamp sensors tracking when entities last **changed state** or were last **seen** (reported any valid state) — surviving restarts.

## The problem

Home Assistant's built-in `last_changed` and `last_reported` attributes reset on restart and update when entities transition through unknown/unavailable states. This has been a long-standing pain point:
[2019](https://community.home-assistant.io/t/retain-last-state-change-data-of-a-sensor-after-reboot/125148) [2020](https://community.home-assistant.io/t/what-the-heck-is-with-the-latest-state-change-not-being-kept-after-restart/219480) [2022](https://community.home-assistant.io/t/persistent-version-of-last-changed-for-the-ui/467163) [2024](https://community.home-assistant.io/t/wth-there-is-no-new-last-attribute-that-retains-restart/802413)

## Features

Choose which sensor type(s) to create per entity, or select several:

| Sensor type | What it tracks | Use case |
|---|---|---|
| **Last Changed** | When the state *value* actually changed (ignoring unknown/unavailable) | "When did the temperature last change?" |
| **Last Seen** | When the entity last *reported* any valid state, even if unchanged | "Is this sensor still alive?" |
| **Last Unavailable** | When the entity last dropped to `unavailable` (restart noise and brief blips filtered out) | "When did this outage start?" |

- Persists across Home Assistant restarts via `RestoreEntity`
- Ignores unknown/unavailable transitions (e.g. during restarts)
- Supports single entity tracking or bulk pattern matching (substring or regex)
- Shows each sensor on its source entity's device page, in the **Diagnostic** section, and follows the source if its device is recreated (e.g. after its integration fails to load)
- Option to exclude sensors from the recorder (enabled by default)

## Installation

### HACS (Custom Repository)
1. Install [HACS](https://hacs.xyz/) if you haven't already.
2. In HACS, go to **Integrations** > three-dot menu > **Custom repositories**.
3. Add `https://github.com/mayerwin/HA-Real-Last-Changed-Reported-Seen-Sensors` and select **Integration** as the category.
4. Search for **"Real Last"** and click **Download**.
5. Restart Home Assistant.
6. *(Optional — required for [recorder exclusion](#recorder-exclusion))* Add to your `configuration.yaml`:
   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```
   > The `patternWarning` shown by Studio Code Server on the `packages` key is a false positive — the feature works correctly.

### Manual
1. Download this repository.
2. Copy `custom_components/real_last_sensors/` to your Home Assistant `config/custom_components/` directory.
3. Restart Home Assistant.
4. *(Optional — required for [recorder exclusion](#recorder-exclusion))* See step 6 above.

## Configuration

1. Go to **Settings > Devices & Services > Add Integration**.
2. Search for **"Real Last Changed/Reported/Seen Sensors"**.
3. Choose **Single entity** or **Pattern matching**.
4. Select which sensor type(s) to create: **Last Changed**, **Last Seen**, or both.

### Viewing and managing sensors

All entries are visible at **Settings > Devices & Services > Real Last Sensors**. From there you can:
- Click an entry to see its sensors (each one also appears on its source device's page, under **Diagnostic**)
- Click **Configure** to change options (e.g. recorder exclusion)
- Click the three-dot menu to **Delete** an entry and all its sensors

### Recorder exclusion

By default, the integration excludes its sensors from the recorder so they don't fill up your database. It does this by writing a YAML package file to `config/packages/` — picked up automatically by HA on every restart once [packages support is enabled](#hacs-custom-repository).

To disable recorder exclusion for a specific entry, go to **Settings > Devices & Services > Real Last Sensors**, click **Configure** on the entry, and uncheck **Exclude from recorder**.

> **Note:** HA's recorder filter is applied at startup and cannot be changed at runtime. A restart is required after toggling this option. Existing history for the affected sensors is purged immediately when the option is enabled.

### Timing options

For entries that create **Last Unavailable** sensors, **Configure** also exposes the two timing knobs, in seconds:

| Option | Default | What it does |
|---|---|---|
| Ignore outages shorter than | 60 | Debounce. Raise it for a flaky device you don't want logging every dropout; set it to 0 to record every drop instantly. |
| Ignore outages starting within this long after a restart | 300 | Startup grace. Raise it if your slowest integration takes more than five minutes to come up; set it to 0 if you would rather catch every drop and tolerate restart noise. An entity still unavailable when the grace ends is recorded either way. |

Changes apply as soon as you save, without a restart. These options do not appear on entries that only create Last Changed or Last Seen sensors.

## How it works

### Last Changed
Listens to `EVENT_STATE_CHANGED` and records the timestamp whenever the state value actually changes to a new valid value (not unknown/unavailable). Tracks the `previous_valid_state` as an attribute.

### Last Seen
Listens to both `EVENT_STATE_CHANGED` and `EVENT_STATE_REPORTED` — these are mutually exclusive events in Home Assistant's state machine. Together they catch every report from an entity, whether the value changed or not. Only valid states (not unknown/unavailable) are considered.

The source's old value is also written when nothing was heard from the device: restored by its integration after a restart, or sent again by the MQTT broker. A different value always counts. An unchanged one is judged by where it comes from:

- **MQTT:** the sensor listens to the source's messages. Each new one counts, even with the same value and without `force_update`. Retained messages don't, so neither a restart nor a reconnection to the broker resets Last Seen. For one minute after either, a message identical to the previous one is ignored as well, because Zigbee2MQTT publishes its cache then; a real message differs, if only by its signal strength.
- **Polled integrations:** it counts, even at startup, because the value was just fetched. The first value of an entity that can restore its state is the exception.
- **Anything else:** Home Assistant gives no way to tell, so it is ignored until one minute after startup, or after the source's integration is reloaded.

### Last Unavailable
Listens to `EVENT_STATE_CHANGED` and records when the entity dropped to `unavailable`. Two filters keep it from becoming a restart clock:

- **Startup grace (default 5 min).** Integrations mark their entities `unavailable` until they have finished loading, so drops are ignored until Home Assistant has been running for this long. If the entity is *still* unavailable when the grace ends (for example, an integration that failed to load at boot), that is recorded as an outage, timestamped from when the entity went unavailable, and `outage_since_startup` is set to `true`. A device that was already offline before the restart keeps its restored timestamp, so it is not re-stamped on every restart.
- **Debounce (default 60 s).** A drop is only committed if the entity is *still* unavailable once this elapses, so momentary dropouts are ignored. The timestamp recorded is the moment of the drop, not the moment the debounce elapsed.

Both are adjustable per entry under **Configure** (see [Timing options](#timing-options)).

The sensor's state is when the last outage **started**. It does not change when the entity comes back; the recovery time is in `last_available`.

| Attribute | Meaning |
|---|---|
| `currently_unavailable` | The source is `unavailable` right now. Live, so it is also `true` during the debounce and the startup grace, before an outage is recorded. |
| `outage_ongoing` | An outage has been recorded and the source has not come back yet. Turns `true` once the debounce (or the startup grace) has passed, and `false` as soon as the source recovers. |
| `outage_since_startup` | The ongoing outage began at startup: the entity never came back after the restart. Always `false` once the source recovers. |
| `last_available` | When the source came back from the last completed outage. |
| `last_outage_duration_seconds` | How long the last completed outage lasted. |

For example, to reload an integration that sometimes fails to come back after a restart, trigger an automation on `outage_ongoing` turning `true` and call `homeassistant.reload_config_entry` on the source entity.

> Not enabled by default. Existing entries are untouched when you update, and the option is unticked for new ones.

## Credits

This integration is based on [Real Last Changed](https://github.com/HamletDuFromage/ha_real-last-changed) by [@HamletDuFromage](https://github.com/HamletDuFromage), which provided the original "Last Changed" functionality and the config flow with pattern matching support.
