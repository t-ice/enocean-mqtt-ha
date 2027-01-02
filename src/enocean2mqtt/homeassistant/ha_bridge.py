"""Home Assistant overlay for the EnOcean↔MQTT daemon — by composition, not inheritance.

``HomeAssistantBridge`` *has-a* :class:`EnoceanDaemon` and registers itself as the daemon's
``overlay``. The daemon invokes four lifecycle hooks — ``before_connect``, ``after_connect``,
``intercept_inbound`` and ``before_publish`` — into which the bridge folds HA MQTT-discovery, the
LEARN/teach-in system controls, and the cover-position persistence. The bridge talks to the daemon
only through its public service surface (``publish``/``subscribe``/``sensors``/``conf``/``bus``/
``bridge_state_topic``/``base_id_ready``/``teach_in``), so there is no fragile base class and no
reaching into daemon internals.
"""

import asyncio
import contextlib
import copy
import json
import logging
from importlib.metadata import PackageNotFoundError, version

import aiomqtt

import enocean2mqtt.protocol.utils
from enocean2mqtt.adapters.store.sqlite_store import SqliteDeviceStore
from enocean2mqtt.application.daemon import _BASE_ID_TIMEOUT, EnoceanDaemon
from enocean2mqtt.config import as_bool
from enocean2mqtt.devices import append_device_to_yaml, set_auto_sender_in_yaml
from enocean2mqtt.domain import sender_pool
from enocean2mqtt.domain.config import Config
from enocean2mqtt.domain.sensor import Sensor, device_base_name, owner_topic
from enocean2mqtt.homeassistant.config_check import check_devices
from enocean2mqtt.homeassistant.cover import (
    LEGACY_POSITION_SUBTOPIC,
    LEGACY_SHUT_TIME_SUBTOPIC,
    POSITION_SUBTOPIC,
    SHUT_TIME_SUBTOPIC,
    update_cover_position,
)
from enocean2mqtt.homeassistant.cover_control import CoverControl
from enocean2mqtt.homeassistant.device_monitor import DeviceMonitor
from enocean2mqtt.homeassistant.device_topics import (
    SEEN_SUBTOPIC,
    is_newer,
    retained_device_topics,
)
from enocean2mqtt.homeassistant.discovery.mapping_lookup import EepMappingLookup, ModelMappingLookup
from enocean2mqtt.homeassistant.discovery.publisher import DiscoveryPublisher
from enocean2mqtt.homeassistant.mapping import MAPPING
from enocean2mqtt.homeassistant.sensor_expander import SensorExpander
from enocean2mqtt.homeassistant.unknown_devices import UnknownDevices

logger = logging.getLogger("enocean2mqtt.homeassistant.ha_bridge")

try:
    _SW_VERSION = version("enocean-mqtt-ha")
except PackageNotFoundError:  # running from a source checkout without install
    _SW_VERSION = "0.0.0"

# HA MQTT-discovery `origin` block, attached to every discovery payload.
_ORIGIN = {
    "name": "EnOcean MQTT for Home Assistant",
    "sw_version": _SW_VERSION,
    "support_url": "https://github.com/t-ice/enocean-mqtt-ha",
}

# Fields of the retained bridge/stats JSON, surfaced as HA diagnostic sensors on the bridge device.
# (field, name, extra discovery keys). Counters use total_increasing (they reset to 0 on restart).
_BRIDGE_STATS = (
    (
        "uptime_s",
        "Uptime",
        {"device_class": "duration", "unit_of_measurement": "s", "state_class": "measurement"},
    ),
    ("telegrams_total", "Telegrams received", {"state_class": "total_increasing"}),
    (
        "telegrams_per_min",
        "Telegram rate",
        {"unit_of_measurement": "1/min", "state_class": "measurement"},
    ),
    ("unknown_senders", "Unknown-sender telegrams", {"state_class": "total_increasing"}),
    ("mqtt_reconnects", "MQTT reconnects", {"state_class": "total_increasing"}),
    ("transceiver_reconnects", "Transceiver reconnects", {"state_class": "total_increasing"}),
    ("base_id", "Transceiver Base ID", {"icon": "mdi:identifier"}),
    ("stick_app_version", "Transceiver app version", {"icon": "mdi:chip"}),
    ("stick_api_version", "Transceiver API version", {"icon": "mdi:chip"}),
    ("chip_id", "Transceiver chip ID", {"icon": "mdi:chip"}),
    ("repeater_level", "Repeater level", {"icon": "mdi:repeat"}),
    (
        "duty_cycle_available",
        "TX duty-cycle available",
        {"unit_of_measurement": "%", "state_class": "measurement", "icon": "mdi:radio-tower"},
    ),
    ("transmit_failures", "Transmit failures", {"state_class": "total_increasing"}),
    ("processing_errors", "Processing errors", {"state_class": "total_increasing"}),
    (
        "commands_dropped",
        "Commands dropped (transceiver offline)",
        {"state_class": "total_increasing"},
    ),
    ("responses_missed", "Transceiver responses missed", {"state_class": "total_increasing"}),
)


# Entities of opt-in features on the bridge device (same shape as _BRIDGE_STATS).
_CONFIG_WARNINGS_STAT = (
    "config_warnings",
    "Configuration warnings",
    {"state_class": "measurement", "icon": "mdi:alert-circle-outline"},
)
_UNKNOWN_TOPIC = "bridge/unknown"
_UNKNOWN_DEVICES_STAT = (
    "unknown_devices",
    "Unknown devices",
    {"state_class": "measurement", "icon": "mdi:help-network-outline"},
)


class HomeAssistantBridge:
    """Composes an EnoceanDaemon and layers Home Assistant discovery / controls on top of it."""

    # Safety: teach-in auto-disables after this many seconds, so a forgotten-on learn mode does not
    # keep mass-accepting stray telegrams.
    _LEARN_TIMEOUT_S = 300

    # Eltako shutter/blind models whose telegrams only carry the relative running time of the last
    # movement; the bridge accumulates + persists an absolute position (see _update_cover_position).
    _COVER_MODELS = ("fsb14", "fsb61", "fj62")
    # How long the one-time read of retained per-RORG state topics (to seed '_ha/seen') stays
    # subscribed. Retained messages arrive right after SUBSCRIBE; this is a generous margin.
    _SEEN_MIGRATION_WINDOW = 10.0

    def __init__(self, config, sensors):
        config = Config.from_mapping(config)
        # The HA device/entity mapping is code-defined (mapping.MAPPING); deep-copied so the bridge
        # may annotate it at runtime without mutating the shared module constant.
        self._ha_mapping = copy.deepcopy(MAPPING)

        # Every configured name, before expansion: ignored and unmapped model devices are left out
        # of the expanded list, but their retained topics still belong to a configured device.
        self._configured_names = {s.get("name") for s in sensors if s.get("name")}

        # Opt-in check of the device list; None = option off (no log lines, no entity).
        self._config_warnings: int | None = None
        if config.config_check:
            findings = check_devices(sensors, self._COVER_MODELS)
            self._config_warnings = len(findings)
            for finding in findings:
                logger.warning("Configuration check: %s", finding)

        # Expand model-based sensors into per-RORG entity sensors + overlay EEP device_config.
        sensors = SensorExpander(self._ha_mapping).expand(sensors)

        self._devmgr = SqliteDeviceStore(config)
        self._dev_name_in_entity = config.ha_dev_name_in_entity
        self._mqtt_discovery_prefix = config.mqtt_discovery_prefix
        if self._mqtt_discovery_prefix[-1] != "/":
            self._mqtt_discovery_prefix += "/"

        self._first_mqtt_connect = True
        self._system_status_topic: dict = {}
        # 'sender: auto' bookkeeping: assignments still to announce over MQTT, sensors assigned
        # after discovery already ran (late Base ID), and the task waiting for that late Base ID.
        self._sender_announcements: list[dict] = []
        self._late_assigned: list[Sensor] = []
        self._late_base_id_task = None
        # LEARN switch + bridge diagnostics are keyed on the Base ID; published once it is known.
        self._system_entities_published = False
        self._sender_range_checked = False
        self._learn_timer = None
        # '_ha/seen' seeding: model device topic -> address while their old state topics are read.
        self._seen_migration: dict[str, set[str]] = {}
        self._seen_migration_task = None
        self._sleep = asyncio.sleep  # injectable for tests

        # Compose the base daemon and register this bridge as its lifecycle overlay.
        self._daemon = EnoceanDaemon(config, sensors)
        self._daemon.overlay = self
        # Opt-in cover features; holds no cover (and does nothing) unless an option asks for it.
        self._covers = CoverControl(self._daemon, self._devmgr, config, self._COVER_MODELS)
        for sensor in self._daemon.sensors:
            # Fractions of a second only count for the exact position (1.1.1 always cut them off).
            if sensor.shut_time is not None and not self._covers.options(sensor).precise:
                sensor["shut_time"] = int(sensor.shut_time)
        # Opt-in diagnostics: per-device statistics / silence warning, and unknown senders.
        self._monitor = DeviceMonitor(self._daemon, config.device_stats)
        self._unknown = UnknownDevices() if config.suggest_unknown else None
        # Disable Teach-in on startup (the LEARN button re-enables it).
        self._daemon.teach_in = False
        logger.info("Auto Teach-in is %s", "enabled" if self._daemon.teach_in else "disabled")

        # HA discovery publisher — the daemon is its message bus (publish/subscribe surface).
        self._discovery = DiscoveryPublisher(
            self._daemon,
            self._devmgr,
            self._ha_mapping,
            self._mqtt_discovery_prefix,
            self._dev_name_in_entity,
            self._decorate_discovery,
            self._customize_entities,
        )

        # Secure telegrams: persist advanced rolling codes durably, and restore them at startup so a
        # device isn't rejected (or window-scanned) after a restart.
        self._daemon.on_secure_state_change = self._persist_secure_state
        self._load_secure_rlc()

    def run(self):
        """Run the composed daemon's asyncio loop (blocking)."""
        self._daemon.run()

    # --- facade over the composed daemon (used by this bridge and its tests) ---------------------
    @property
    def sensors(self):
        return self._daemon.sensors

    @property
    def conf(self):
        return self._daemon.conf

    @property
    def enocean_sender(self):
        return self._daemon.enocean_sender

    @property
    def teach_in(self) -> bool:
        return self._daemon.teach_in

    @teach_in.setter
    def teach_in(self, value: bool) -> None:
        self._daemon.teach_in = value

    @property
    def _client(self):
        return self._daemon._client

    @_client.setter
    def _client(self, value):
        self._daemon._client = value

    @property
    def _base_id_ready(self):
        return self._daemon.base_id_ready

    # =============================================================================================
    # Daemon lifecycle hooks (invoked by EnoceanDaemon.overlay)
    # =============================================================================================
    async def before_connect(self):
        """Discovery needs the transceiver Base ID; wait for it (bounded) before announcing."""
        if not self._daemon.base_id_ready.is_set():
            try:
                await asyncio.wait_for(self._daemon.base_id_ready.wait(), timeout=_BASE_ID_TIMEOUT)
            except TimeoutError:
                logger.warning("Base ID not received within %ss; proceeding", _BASE_ID_TIMEOUT)
        if self._daemon.enocean_sender is not None:
            # Queued for _flush_sender_updates: on a reconnect discovery has already run, so a
            # device assigned only now would otherwise never be announced.
            self._late_assigned.extend(self._resolve_senders())
        elif self._late_base_id_task is None:
            # No Base ID yet (e.g. the Pi with the stick boots slower than HA): everything keyed on
            # it — 'sender: auto' devices, the LEARN switch, the bridge diagnostics — is finished as
            # soon as the transceiver identifies itself.
            if self._pending_auto_sensors():
                logger.warning(
                    "No Base ID yet — devices with 'sender: auto' stay inactive until it is known"
                )
            self._late_base_id_task = asyncio.create_task(self._finish_when_base_id_known())

    # =============================================================================================
    # SENDER IDs ('sender: auto' + range check)
    # =============================================================================================
    def _pending_auto_sensors(self):
        """Sensors of 'sender: auto' devices that have no address yet."""
        return [s for s in self._daemon.sensors if s.sender_auto and s.sender is None]

    def _resolve_senders(self):
        """With the Base ID known: warn about out-of-range senders, then assign the 'auto' ones."""
        base_id = enocean2mqtt.protocol.utils.combine_hex(self._daemon.enocean_sender)
        if not self._sender_range_checked:
            self._sender_range_checked = True
            self._warn_out_of_range_senders(base_id)
        return self._assign_auto_senders(base_id)

    def _warn_out_of_range_senders(self, base_id):
        """Log every configured sender this transceiver cannot transmit from (once per device)."""
        seen = set()
        for sensor in self._daemon.sensors:
            sender = sensor.sender
            if sender is None or sensor.ignore or sender_pool.in_range(base_id, sender):
                continue
            key = (sensor.address, sender)
            if key in seen:  # a model device expands into several sensors sharing one sender
                continue
            seen.add(key)
            if self._config_warnings is not None:
                self._config_warnings += 1
            logger.warning(
                "Sender 0x%08X of %s is outside this transceiver's range 0x%08X-0x%08X "
                "(Base ID + 0..%d) — the device will most likely not react. "
                "Was the stick replaced?",
                sender,
                sensor.name,
                base_id,
                base_id + sender_pool.MAX_OFFSET,
                sender_pool.MAX_OFFSET,
            )

    def _assign_auto_senders(self, base_id):
        """Give every pending 'sender: auto' device a fresh address and write it to devices.yaml.

        An address counts as assigned only once it is saved in devices.yaml — that file is what
        keeps it stable across restarts. If it can't be saved the device stays inactive rather
        than being taught an address that may differ on the next start. Returns the sensors that
        received an address.
        """
        sensors = self._daemon.sensors
        # Remember the senders in use right now, so a device removed later never frees its address.
        self._devmgr.set_sender_high_water(
            base_id, sender_pool.highest_offset(base_id, (s.sender for s in sensors))
        )
        # One devices.yaml entry = one address, even if it expanded into several sensors.
        groups: dict[tuple, list] = {}
        for sensor in self._pending_auto_sensors():
            groups.setdefault((sensor.sender_auto, sensor.address), []).append(sensor)
        if not groups:
            return []

        device_file = self._daemon.conf.get("device_file")
        assigned = []
        for (bare_name, address), members in groups.items():
            candidates = sender_pool.next_senders(
                base_id,
                (s.sender for s in sensors),
                self._devmgr.get_sender_high_water(base_id),
                1,
            )
            if not candidates:
                logger.error(
                    "No free sender left for %s: all %d addresses above the highest one ever used "
                    "are taken (addresses of removed devices are never re-used). Set a fixed "
                    "'sender' in devices.yaml instead.",
                    bare_name,
                    sender_pool.MAX_OFFSET,
                )
                continue
            sender = candidates[0]
            if not self._save_auto_sender(device_file, bare_name, address, sender):
                continue
            for member in members:
                member["sender"] = sender
                del member["sender_auto"]
            assigned.extend(members)
            self._devmgr.set_sender_high_water(base_id, sender - base_id)
            self._sender_announcements.append({"name": bare_name, "sender": f"0x{sender:08X}"})
            logger.warning(
                "Assigned sender 0x%08X to %s and saved it to devices.yaml — teach this address "
                "into the actuator now.",
                sender,
                bare_name,
            )
        return assigned

    @staticmethod
    def _save_auto_sender(device_file, bare_name, address, sender):
        """Write the assigned sender to devices.yaml; False (with a logged reason) if not saved."""
        if not device_file:
            logger.error(
                "Cannot assign a sender to %s: no devices.yaml path is known to save it to.",
                bare_name,
            )
            return False
        try:
            saved = set_auto_sender_in_yaml(device_file, bare_name, address, sender)
        except Exception as exc:  # unreadable/unwritable file, or YAML that no longer parses
            logger.error(
                "Cannot assign a sender to %s: saving it to %s failed (%s). The device stays "
                "inactive; fix the file or set a fixed 'sender'.",
                bare_name,
                device_file,
                exc,
            )
            return False
        if not saved:
            logger.error(
                "Cannot assign a sender to %s: its 'sender: auto' entry was not found in %s "
                "(changed while running?). The device stays inactive until the next start.",
                bare_name,
                device_file,
            )
        return saved

    async def _finish_when_base_id_known(self):
        """Late Base ID: assign 'sender: auto' devices + add the LEARN switch and diagnostics."""
        await self._daemon.base_id_ready.wait()
        # Nobody awaits this background task, so an error would vanish without a trace.
        try:
            self._late_assigned.extend(self._resolve_senders())
            await self._flush_sender_updates()
        except Exception:
            logger.exception("Assigning the 'sender: auto' devices failed")
        try:
            # Before the first connect, after_connect publishes them at its end; while the broker is
            # away a publish would be dropped silently, so the next after_connect does it instead.
            if not self._first_mqtt_connect and self._daemon.bus.connected:
                if not self._system_entities_published:
                    logger.info(
                        "Base ID arrived late — adding the LEARN switch and diagnostics now"
                    )
                await self._publish_system_entities()
        except Exception:
            logger.exception("Adding the LEARN switch and diagnostics failed")

    async def _flush_sender_updates(self):
        """Publish what a sender assignment owes MQTT: late discovery + the assignment notice.

        No-op until the first broker connect has run its discovery; ``after_connect`` calls this
        again at its end, so nothing assigned in between is lost.
        """
        if self._first_mqtt_connect:
            return
        late, self._late_assigned = self._late_assigned, []
        discovered = set()
        for sensor in late:
            dev_uid, db_name, discover = self._discovery_identity(sensor)
            if dev_uid in discovered:
                continue
            discovered.add(dev_uid)
            sensor_db = self._devmgr.db_get_device_by_field("name", db_name)
            await discover(sensor, sensor_db.get("cfgtopics", None) if sensor_db else None)
        announcements, self._sender_announcements = self._sender_announcements, []
        for announcement in announcements:
            await self._daemon.publish(
                self._daemon.conf.mqtt_prefix + "bridge/last_assigned_sender",
                json.dumps(announcement),
                retain=True,
            )

    async def after_connect(self):
        """On the first broker connect only: run discovery + publish the LEARN button and covers.

        Subscriptions need no repeating here: the daemon re-subscribes every topic on each connect.
        """
        if not self._first_mqtt_connect:
            await self._flush_sender_updates()  # senders assigned since the last connect
            await self._publish_system_entities()  # no-op once published
            # The transceiver keeps running while the broker is away, so covers may have moved
            # meanwhile: the store has their position, the broker missed it.
            await self._publish_cover_positions()
            await self._covers.republish()
            await self._monitor.republish()
            if self._unknown is not None:
                self._unknown.changed = True
            await self._publish_last_seen()
            return
        await self._covers.subscribe()
        await self._sync_sensor_discovery()
        await self._sync_extra_topics()
        if self._daemon.enocean_sender is None:
            # The transceiver hasn't reported a Base ID (see before_connect's timeout). The LEARN
            # button and bridge-stats entities are keyed on it: they follow once it arrives (see
            # _finish_when_base_id_known). If it never does, the configured 'device' usually isn't
            # the EnOcean stick (e.g. a host console UART like /dev/ttyS0) or the endpoint is wrong.
            logger.error(
                "Transceiver reported no Base ID yet — the LEARN button and bridge-stats entities "
                "are added once it does. If this persists, check the 'device' path (is it really "
                "the EnOcean stick?) or use 'tcp'."
            )
        await self._publish_cover_shut_times()
        await self._publish_cover_positions()
        await self._covers.republish()
        await self._monitor.republish()  # telegrams may have arrived before the broker did
        await self._publish_last_seen()
        self._first_mqtt_connect = False
        # Only after the flag flips: a Base ID arriving from here on is handled by the late task,
        # one arriving before is picked up right here — no window in which neither publishes.
        await self._publish_system_entities()
        await self._flush_sender_updates()

    async def _publish_system_entities(self):
        """Publish the LEARN button (+ status) and the bridge diagnostics: once, Base ID known."""
        if self._system_entities_published or self._daemon.enocean_sender is None:
            return
        self._system_entities_published = True  # set first: the late task may run concurrently
        try:
            # Add the LEARN button + publish its status (must follow the button's discovery).
            await self._mqtt_discovery_system("learn")
            await self._daemon.publish(
                self._system_status_topic["learn"],
                "ON" if self._daemon.teach_in else "OFF",
                retain=True,
            )
            await self._mqtt_discovery_stats()
        except BaseException:
            self._system_entities_published = False  # retried on the next connect
            raise

    async def intercept_inbound(self, topic, payload, retain=False) -> bool:
        """Claim system + discovery-delete topics; return True if handled (base skips dispatch)."""
        if "/__system" in topic:
            await self._handle_system_msg(topic, payload)
            return True
        if await self._covers.handle(topic, payload, retain):
            return True
        if await self._intercept_seen_seed(topic, payload):
            return True
        if topic.startswith(self._mqtt_discovery_prefix) and topic.endswith("/config"):
            # A retained discovery config was cleared (empty payload) -> a delete request.
            if len(payload) == 0:
                await self._handle_system_msg(topic, payload, delete=True)
            return True  # discovery-config traffic is ours either way
        return False

    async def before_publish(self, sensor, mqtt_json):
        """For shutter/blind models, derive + persist an absolute cover position (POS); for every
        model device, record the telegram's time + RSSI on its dedicated '_ha/seen' topic."""
        heard_again = self._monitor.record(sensor)  # first: a failing publish must not lose it
        if sensor.model in self._COVER_MODELS:
            await self._update_cover_position(sensor, mqtt_json)
            await self._covers.publish_state(sensor, mqtt_json)
        if sensor.model:
            await self._update_last_seen(sensor, mqtt_json)
        if heard_again:
            await self._monitor.publish_silent(sensor)

    # =============================================================================================
    # DISCOVERY
    # =============================================================================================
    def _discovery_identity(self, sensor):
        """Return ``(dev_uid, db_name, discover_fn)`` for a configured sensor.

        EEP-based devices are keyed by their EEP code; model-based devices by manufacturer + model.
        Both append the (hex) address and sender to form a unique id.
        """
        fmt = enocean2mqtt.protocol.utils.format_address
        try:
            sender = fmt(sensor.sender)
        except (TypeError, ValueError):
            # A senderless sensor (no 'sender' configured) has no address to format — "NONE" is the
            # intended UID component for it. Narrow catch so unexpected errors still surface.
            sender = "NONE"
        address = fmt(sensor.address)
        if not sensor.model:
            eep = format((sensor.rorg << 16) + (sensor.func << 8) + sensor.type, "06X")
            dev_uid = self._devmgr.stable_uid(f"{eep}_{address}_{sender}")
            return dev_uid, sensor.name, self._mqtt_discovery_eep
        # A device already stored under another sender keeps that unique id (see stable_uid).
        dev_uid = self._devmgr.stable_uid(
            f"{sensor.manufacturer}_{sensor.model}_{address}_{sender}"
        )
        return dev_uid, device_base_name(sensor.name), self._mqtt_discovery_model

    async def _prune_deleted_devices(self, known_uids, in_use):
        """Remove devices no longer listed in the config: their discovery and their retained state.

        *in_use* is the set of topics configured devices publish to (see :meth:`_topics_in_use`);
        nothing in it is cleared, so a name taken over by another device keeps its data.
        """
        logger.debug("List of remaining UIDS: %s", str(known_uids))
        for dev_uid in known_uids:
            sensor_db = self._devmgr.db_get_device_by_field("uid", dev_uid)
            if sensor_db:
                for cfgtopic in sensor_db.get("cfgtopics", []):
                    await self._daemon.publish(
                        f"{self._mqtt_discovery_prefix}{cfgtopic}", "", retain=True
                    )
                name = sensor_db.get("name")
                if name and await self._clear_device_topics(name, in_use):
                    logger.info(
                        "Device %s removed from the configuration — cleared its retained topics",
                        name,
                    )
            self._devmgr.db_remove_device_by_field("uid", dev_uid)

    def _topics_in_use(self):
        """Every topic a configured device publishes to or owns: its name and, for a model device,
        its base — including devices set to ``ignore`` and models missing from the mapping, which
        the expanded sensor list leaves out. A topic in here must never be cleared."""
        in_use = set(self._configured_names)
        for sensor in self._daemon.sensors:
            in_use.add(sensor.name)
            if sensor.model:
                in_use.add(device_base_name(sensor.name))
        return in_use

    async def _clear_device_topics(self, base, in_use):
        """Clear (empty retained payload) the bridge's retained topics under *base*.

        Returns False without touching anything if *base* is still in use by a configured device,
        or is not a device topic below the MQTT prefix (a corrupt row must never clear the prefix
        root or a foreign tree); individual topics that are in use are skipped too.
        """
        prefix = self._daemon.conf.mqtt_prefix
        if base in in_use or not base.startswith(prefix) or not base[len(prefix) :].strip("/"):
            return False
        for topic in retained_device_topics(base):
            if topic not in in_use:
                await self._daemon.publish(topic, "", retain=True)
        return True

    async def _sync_sensor_discovery(self):
        """Discover/update every configured sensor, then prune devices no longer in the config."""
        known_uids = self._devmgr.db_list_from_fields("uid")
        discovered_uids = set()
        in_use = self._topics_in_use()
        renamed = []  # (old name, new name) of devices whose stored name differs from the config
        for sensor in self._daemon.sensors:
            if sensor.ignore:
                continue
            # A 'sender: auto' device without its address yet: the sender is part of the unique
            # id, so announcing it now ("…_NONE") would leave orphaned entities once it is assigned.
            if sensor.sender_auto and sensor.sender is None:
                continue
            dev_uid, db_name, discover = self._discovery_identity(sensor)
            # A model device expands into one sensor per RORG (e.g. Eltako /a5 + /f6) that share one
            # dev_uid; they resolve to byte-identical discovery config, so publish it only once.
            if dev_uid in discovered_uids:
                continue
            discovered_uids.add(dev_uid)
            # Whatever happens below, this device is still configured: never prune it.
            with contextlib.suppress(ValueError):
                known_uids.remove(dev_uid)
            # Same device (unique id), new name: its retained topics under the old name are dead.
            # Read before discovery, whose upsert stores the new name.
            prev = self._devmgr.db_get_device_by_field("uid", dev_uid)
            if prev and prev.get("name") and prev["name"] != db_name:
                renamed.append((prev["name"], db_name))
            sensor_db = self._devmgr.db_get_device_by_field("name", db_name)
            cfgtopics = sensor_db.get("cfgtopics", None) if sensor_db else None
            try:
                await discover(sensor, cfgtopics)
            except aiomqtt.MqttError:
                raise  # broker gone: the reconnect loop handles it
            except Exception:
                # One device that cannot be announced must not take the other devices down.
                logger.exception(
                    "Discovery for %s failed — the device is skipped, all others continue", db_name
                )
        for old, new in renamed:
            if await self._clear_device_topics(old, in_use):
                logger.info(
                    "Device renamed from %s to %s — cleared the retained topics under the old name",
                    old,
                    new,
                )
        await self._prune_deleted_devices(known_uids, in_use)

    def _customize_entities(self, sensor, entities):
        """Let the opt-in features adapt a device's discovery entities."""
        self._covers.customize(sensor, entities)
        self._monitor.customize(sensor, entities)

    async def _sync_extra_topics(self):
        """Clear the retained topics of opt-in features a device no longer uses.

        The store remembers them per device; a device that never used one is not touched.
        """
        covers, monitor = self._covers.extra_topics(), self._monitor.extra_topics()
        for base in dict.fromkeys(owner_topic(s) for s in self._daemon.sensors):
            topics = covers.get(base, set()) | monitor.get(base, set())
            stored = self._devmgr.get_extra_topics(base)
            if topics == stored:
                continue
            for topic in sorted(stored - topics):
                await self._daemon.publish(topic, "", retain=True)
            self._devmgr.set_extra_topics(base, topics)

    # --- opt-in bridge diagnostics (daemon hooks) ---
    def extra_stats(self):
        """Fields an option adds to the bridge/stats document."""
        return {} if self._config_warnings is None else {"config_warnings": self._config_warnings}

    async def on_stats_tick(self):
        """Once a minute, and right after each broker connect."""
        await self._monitor.tick()
        if self._unknown is not None and self._unknown.changed:
            self._unknown.changed = False
            await self._daemon.publish(
                self._daemon.conf.mqtt_prefix + _UNKNOWN_TOPIC, self._unknown.payload(), retain=True
            )

    async def on_unknown_sender(self, packet):
        """Remember a telegram of a device that is not configured."""
        if self._unknown is None:
            return
        address = enocean2mqtt.protocol.utils.combine_hex(packet.sender)
        if any(s.address == address for s in self._daemon.sensors):
            return  # configured, just not for this telegram type (e.g. its own teach-in)
        base_id = self._daemon.enocean_sender
        device = self._unknown.record(
            packet, None if base_id is None else enocean2mqtt.protocol.utils.combine_hex(base_id)
        )
        if device is not None:
            logger.info(
                "Unknown device 0x%08X: %s %s. %s",
                device.address,
                "profile" if device.certain else "possible profiles (a guess):",
                ", ".join(device.candidates) or "none",
                device.hint,
            )

    async def _sync_bridge_extras(self, topics):
        """Clear what a switched-off option left behind (entity configs and its data topic)."""
        stored = self._devmgr.get_bridge_extras()
        if topics == stored:
            return
        for topic in sorted(stored - topics):
            await self._daemon.publish(topic, "", retain=True)
        self._devmgr.set_bridge_extras(topics)

    async def _publish_cover_shut_times(self):
        """Publish each cover's configured run time as a retained attribute (single source of truth
        for set_position_template), so a separate HA number entity is unnecessary.

        Sits two levels below the device base for the same reason as the position topic: the bare
        number is not a telegram, so delivering it to the cover's ``state_topic='+'`` subscription
        breaks its value template (and, up to 1.1.0, those of the ``rssi``/``last_seen`` sensors,
        which also read ``+``). The legacy single-level topic is cleared so the broker stops
        replaying it.
        """
        for sensor in self._daemon.sensors:
            if (
                sensor.model in self._COVER_MODELS
                and sensor.shut_time is not None
                and sensor.rorg == 0xA5
            ):
                device_topic = device_base_name(sensor.name)
                await self._daemon.publish(
                    device_topic + LEGACY_SHUT_TIME_SUBTOPIC, "", retain=True
                )
                await self._daemon.publish(
                    device_topic + SHUT_TIME_SUBTOPIC, sensor.shut_time, retain=True
                )

    async def _publish_cover_positions(self):
        """Re-publish each cover's last known absolute position (from the store) to its dedicated
        retained position topic on connect. Restores the authoritative position after an add-on
        restart and, once deployed, heals covers whose position topic is missing or whose old state
        topics hold a stale POS — the dedicated topic is the only one HA reads for position.

        Also clears the legacy single-level ``/pos`` topic from 1.0.4. It sits one level below the
        device base and is therefore matched by the cover's ``state_topic='+'`` subscription (and,
        up to 1.1.0, by the ``rssi``/``last_seen`` sensors'); while its retained payload survives,
        the broker replays ``{"POS": n}`` into it on every resubscribe and it logs a template error.
        """
        for sensor in self._daemon.sensors:
            if sensor.model in self._COVER_MODELS and sensor.rorg == 0xA5:
                device_topic = sensor.name.rsplit("/", 1)[0]
                await self._daemon.publish(device_topic + LEGACY_POSITION_SUBTOPIC, "", retain=True)
                pos = self._devmgr.get_position(sensor.address)
                if pos is not None:
                    await self._publish_cover_position(device_topic, pos)

    def _decorate_discovery(self, cfg):
        """Add availability (LWT) + origin to a discovery config.

        Called AFTER the per-entity topic-prefixing loop so ``availability_topic`` (which contains
        'topic') keeps the global bridge state topic instead of being prefixed.
        """
        cfg["availability_topic"] = self._daemon.bridge_state_topic
        cfg["payload_available"] = "online"
        cfg["payload_not_available"] = "offline"
        cfg["origin"] = _ORIGIN
        return cfg

    async def _mqtt_discovery_system(self, attr):
        """Publish MQTT discovery system entities configuration to Home Assistant."""
        prefix = self._daemon.conf.mqtt_prefix
        device_map = copy.deepcopy(self._ha_mapping["system"][attr])
        for entity in device_map:
            cfg = entity["config"]
            # Base ID is known here — after_connect skips these system entities when it's absent.
            sender = enocean2mqtt.protocol.utils.combine_hex(self._daemon.enocean_sender)
            sender_hex = enocean2mqtt.protocol.utils.format_address(sender)
            # Registered under the first transceiver's Base ID for good (see bridge_id).
            bridge_id = self._devmgr.bridge_id(sender_hex)
            uid = "enocean2mqtt_" + attr + "_" + bridge_id
            cfg["unique_id"] = uid
            cfg["name"] = entity["name"]
            cfg["device"] = {
                "name": "ENOCEAN2MQTT",
                "identifiers": bridge_id,
                "model": "Virtual @" + sender_hex,
                "manufacturer": "EnOcean MQTT for Home Assistant",
                "configuration_url": "https://github.com/t-ice/enocean-mqtt-ha",
            }
            cfgtopic = f"{self._mqtt_discovery_prefix}{entity['component']}/{uid}/config"
            # Append defined entity's topics to the device topic.
            for key in cfg:
                if "topic" in key:
                    if cfg[key] not in ("", None):
                        cfg[key] = prefix + "__system/" + cfg[key]
                    else:
                        cfg[key] = prefix + "__system"
            self._decorate_discovery(cfg)
            await self._daemon.publish(cfgtopic, json.dumps(cfg), retain=True)
        # listen to HA learn requests
        await self._daemon.subscribe(prefix + "__system/" + attr + "/req/#")
        self._system_status_topic[attr] = prefix + "__system/" + attr

    async def _mqtt_discovery_stats(self):
        """Publish bridge/stats fields as HA diagnostic sensors on the bridge device."""
        if self._daemon.enocean_sender is None:
            logger.debug("Base ID unknown; skipping bridge/stats diagnostic discovery")
            return
        stats_topic = self._daemon.conf.mqtt_prefix + "bridge/stats"
        sender = enocean2mqtt.protocol.utils.combine_hex(self._daemon.enocean_sender)
        sender_hex = enocean2mqtt.protocol.utils.format_address(sender)
        bridge_id = self._devmgr.bridge_id(sender_hex)
        device = {
            "name": "ENOCEAN2MQTT",
            "identifiers": bridge_id,
            "model": "Virtual @" + sender_hex,
            "manufacturer": "EnOcean MQTT for Home Assistant",
            "configuration_url": "https://github.com/t-ice/enocean-mqtt-ha",
        }
        optional = []
        extras = set()
        if self._config_warnings is not None:
            optional.append(_CONFIG_WARNINGS_STAT)
        if self._unknown is not None:
            unknown_topic = self._daemon.conf.mqtt_prefix + _UNKNOWN_TOPIC
            extras.add(unknown_topic)
            field, name, extra = _UNKNOWN_DEVICES_STAT
            optional.append(
                (
                    field,
                    name,
                    {
                        **extra,
                        "state_topic": unknown_topic,
                        "value_template": "{{ value_json.count }}",
                        "json_attributes_topic": unknown_topic,
                        "json_attributes_template": (
                            "{{ {'devices': value_json.devices} | tojson }}"
                        ),
                    },
                )
            )
        for field, name, extra in (*_BRIDGE_STATS, *optional):
            uid = f"enocean2mqtt_stat_{field}_{bridge_id}"
            cfg = {
                "unique_id": uid,
                "name": name,
                "state_topic": stats_topic,
                "value_template": "{{ value_json." + field + " }}",
                "entity_category": "diagnostic",
                "device": device,
                **extra,
            }
            self._decorate_discovery(cfg)
            cfgtopic = f"{self._mqtt_discovery_prefix}sensor/{uid}/config"
            await self._daemon.publish(cfgtopic, json.dumps(cfg), retain=True)
            if any(field == item[0] for item in optional):
                extras.add(cfgtopic)
        await self._sync_bridge_extras(extras)

    async def _mqtt_discovery_eep(self, sensor, prev_sensor_cfgtopics=None):
        """Publish EEP-based MQTT discovery (delegates to DiscoveryPublisher + EEP strategy)."""
        lookup = EepMappingLookup(sensor, self._ha_mapping, self._daemon.conf.mqtt_prefix)
        dev_uid = self._discovery_identity(sensor)[0]
        await self._discovery.publish(sensor, lookup, prev_sensor_cfgtopics, dev_uid)

    async def _mqtt_discovery_model(self, sensor, prev_sensor_cfgtopics=None):
        """Publish model-based MQTT discovery (delegates to DiscoveryPublisher + model strategy)."""
        lookup = ModelMappingLookup(sensor, self._ha_mapping, self._daemon.conf.mqtt_prefix)
        dev_uid = self._discovery_identity(sensor)[0]
        await self._discovery.publish(sensor, lookup, prev_sensor_cfgtopics, dev_uid)

    # =============================================================================================
    # SYSTEM (LEARN / teach-in)
    # =============================================================================================
    async def _handle_system_msg(self, topic, payload, delete=False):
        """Handle system-related MQTT messages."""
        if delete:
            # A delete request on an MQTT discovery configuration topic.
            cfgtopic = topic.split(self._mqtt_discovery_prefix)[1]
            self._devmgr.db_remove_device_by_field("cfgtopics", cfgtopic)
        else:
            [target_name, prop] = [topic.split("/__system")[i] for i in (0, -1)]
            # Global system request: the learn (teach-in) toggle.
            if target_name == self._daemon.conf.mqtt_prefix[:-1] and prop == "/learn/req":
                await self._set_teach_in(payload.decode("UTF-8") == "ON")

    async def _set_teach_in(self, enabled: bool):
        """Enable/disable teach-in, publish the LEARN status, and (dis)arm the auto-off timer."""
        self._daemon.teach_in = enabled
        await self._daemon.publish(
            self._system_status_topic["learn"], "ON" if enabled else "OFF", retain=True
        )
        if self._learn_timer is not None:
            self._learn_timer.cancel()
            self._learn_timer = None
        if enabled:
            logger.info("Teach-in enabled (auto-off in %ds)", self._LEARN_TIMEOUT_S)
            self._learn_timer = asyncio.create_task(self._auto_disable_learn())
        else:
            logger.info("Teach-in disabled")

    async def _auto_disable_learn(self):
        try:
            await asyncio.sleep(self._LEARN_TIMEOUT_S)
        except asyncio.CancelledError:
            return
        logger.warning("Teach-in auto-disabled after %ds", self._LEARN_TIMEOUT_S)
        await self._set_teach_in(False)

    async def on_teach_in(self, packet):
        """Auto-provision a newly taught-in device while learn mode is on (daemon hook).

        A UTE teach-in carries a full EEP (rorg/func/type); we synthesize a Sensor, add it to the
        sensor list so its telegrams decode immediately, publish HA discovery, and append it to the
        user's ``devices.yaml`` so it survives a restart. Non-EEP teach-ins (RPS/1BS carry no
        func/type) are skipped — there's no decodable profile to derive. Idempotent by address.
        """
        if not self._daemon.teach_in:
            return
        rorg = getattr(packet, "rorg_of_eep", None)
        func = getattr(packet, "rorg_func", None)
        type_ = getattr(packet, "rorg_type", None)
        if rorg is None or func is None or type_ is None:
            logger.info("Teach-in without a usable EEP; not auto-provisioning")
            return
        address = packet.sender_int
        if any(s.address == address for s in self._daemon.sensors):
            logger.debug("Teach-in from already-known device 0x%08X; ignoring", address)
            return

        name = (
            self._daemon.conf.mqtt_prefix
            + "auto_"
            + enocean2mqtt.protocol.utils.format_address(address)
        )
        entry = {"name": name, "address": address, "rorg": rorg, "func": func, "type": type_}
        # expand() applies the forced HA flags + overlays the EEP's device_config (for actuators).
        [new_sensor] = SensorExpander(self._ha_mapping).expand([Sensor.from_dict(dict(entry))])
        # add_sensor also subscribes its command topic, so HA can control it right away.
        new_sensor = await self._daemon.add_sensor(new_sensor)
        logger.info(
            "Auto-provisioned EnOcean device %s (EEP %02X-%02X-%02X)", name, rorg, func, type_
        )

        # Publish HA discovery so the device appears immediately (EEP path; no model).
        _uid, _db_name, discover = self._discovery_identity(new_sensor)
        await discover(new_sensor, None)

        # Persist so it survives a restart, and announce it.
        self._persist_auto_device(entry)
        await self._daemon.publish(
            self._daemon.conf.mqtt_prefix + "bridge/last_provisioned", name, retain=True
        )

    async def on_secure_teach_in(self, teach_in, sender):
        """Provision/annotate a secure device from a SEC_TI teach-in (daemon hook, learn mode).

        If the device is already known (configured or UTE-taught), enable security on it; else a
        PTM (switch) teach-in provisions a fresh secure F6-02-01 device. A non-PTM key with no known
        EEP is logged for the user to attach manually (the EEP isn't in the secure teach-in).
        """
        if not self._daemon.teach_in:
            return
        address = enocean2mqtt.protocol.utils.combine_hex(sender)
        key_hex = teach_in.key.hex().upper()
        existing = next((s for s in self._daemon.sensors if s.address == address), None)
        if existing is not None:
            existing["security"] = True
            existing["key"] = key_hex
            existing["rlc"] = teach_in.rlc
            existing["slf"] = teach_in.slf
            self._persist_secure_state(existing)
            logger.info(
                "Secure key learned for %s; add security:/key: to its devices.yaml entry",
                existing.name,
            )
            return
        if not teach_in.ptm:
            logger.info(
                "Secure key learned for 0x%08X but its EEP is unknown — teach it (UTE) or add it "
                "to devices.yaml with security: + key: first",
                address,
            )
            return
        addr_hex = enocean2mqtt.protocol.utils.format_address(address)
        name = self._daemon.conf.mqtt_prefix + "secure_" + addr_hex
        entry = {
            "name": name,
            "address": address,
            "rorg": 0xF6,
            "func": 0x02,
            "type": 0x01,
            "security": True,
            "key": key_hex,
            "rlc": teach_in.rlc,
            "slf": teach_in.slf,
        }
        [new_sensor] = SensorExpander(self._ha_mapping).expand([Sensor.from_dict(dict(entry))])
        new_sensor = await self._daemon.add_sensor(new_sensor)
        logger.info("Auto-provisioned secure device %s (F6-02-01)", name)
        _uid, _db_name, discover = self._discovery_identity(new_sensor)
        await discover(new_sensor, None)
        self._persist_secure_device(entry)
        await self._daemon.publish(
            self._daemon.conf.mqtt_prefix + "bridge/last_provisioned", name, retain=True
        )

    def _persist_secure_state(self, sensor):
        """Durably persist a secure device's advanced rolling code(s) to the store (RX/TX hook)."""
        try:
            self._devmgr.set_rlc(sensor.address, sensor.rlc, sensor.rlc_snd)
        except Exception as err:
            # Best-effort persist, but a failure must be visible: a silently-dropped write would
            # re-accept an already-seen rolling code after a restart (replay window).
            logger.error("Failed to persist rolling code for %s: %s", sensor.address, err)

    def _load_secure_rlc(self):
        """Restore persisted rolling codes into secure sensors at startup."""
        for sensor in self._daemon.sensors:
            if not as_bool(sensor.security):
                continue
            rlc, rlc_snd = self._devmgr.get_rlc(sensor.address)
            if rlc is not None:
                sensor["rlc"] = rlc
            if rlc_snd is not None:
                sensor["rlc_snd"] = rlc_snd

    def _persist_secure_device(self, entry):
        """Append a secure auto-provisioned device (with its key) to the user's devices.yaml."""
        device_file = self._daemon.conf.get("device_file")
        if not device_file:
            return
        prefix = self._daemon.conf.mqtt_prefix
        bare = entry["name"][len(prefix) :] if entry["name"].startswith(prefix) else entry["name"]
        try:
            append_device_to_yaml(
                device_file,
                {
                    "name": bare,
                    "address": hex(entry["address"]),
                    "eep": f"{entry['rorg']:02X}-{entry['func']:02X}-{entry['type']:02X}",
                    "security": True,
                    "key": entry["key"],
                    "rlc": entry["rlc"],
                    "slf": entry["slf"],
                },
            )
        except OSError as exc:
            logger.warning("Could not persist secure device to devices.yaml: %s", exc)

    def _persist_auto_device(self, entry):
        """Append the auto-provisioned device to the user's devices.yaml (best-effort).

        Uses ruamel round-trip so the user's comments/formatting are preserved. The stored name is
        *bare* (the loader re-adds the mqtt_prefix on the next start).
        """
        device_file = self._daemon.conf.get("device_file")
        if not device_file:
            logger.debug("No device_file path known; auto-provisioned device is runtime-only")
            return
        prefix = self._daemon.conf.mqtt_prefix
        bare_name = entry["name"]
        if bare_name.startswith(prefix):
            bare_name = bare_name[len(prefix) :]
        try:
            append_device_to_yaml(
                device_file,
                {
                    "name": bare_name,
                    "address": hex(entry["address"]),
                    "eep": f"{entry['rorg']:02X}-{entry['func']:02X}-{entry['type']:02X}",
                },
            )
        except OSError as exc:
            logger.warning("Could not persist auto-provisioned device to devices.yaml: %s", exc)

    # =============================================================================================
    # ENOCEAN TO MQTT (last seen)
    # =============================================================================================
    def _model_devices(self):
        """``{device topic: {its per-RORG state topics}}`` of every configured model device."""
        devices: dict[str, set[str]] = {}
        for sensor in self._daemon.sensors:
            if sensor.model and not sensor.ignore:
                devices.setdefault(device_base_name(sensor.name), set()).add(sensor.name)
        return devices

    async def _update_last_seen(self, sensor, mqtt_json):
        """Record a received telegram's time + RSSI: persist it and publish it to '_ha/seen'.

        The ``rssi`` and ``last_seen`` sensors of a model device read only this topic (see
        :data:`device_topics.SEEN_TOPIC` for why not the per-RORG state topics).
        """
        date = mqtt_json.get("_DATE_")
        if date is None:
            return
        await self._record_last_seen(device_base_name(sensor.name), date, mqtt_json.get("_RSSI_"))

    async def _record_last_seen(self, device_topic, date, rssi):
        """Publish to '_ha/seen' and persist. A store failure (disk full, read-only) is logged:
        it must not keep the telegram itself from being published."""
        await self._daemon.publish(
            device_topic + SEEN_SUBTOPIC,
            json.dumps({"_DATE_": date, "_RSSI_": rssi}),
            retain=True,
        )
        try:
            self._devmgr.set_last_seen(device_topic, date, rssi)
        except Exception as exc:
            logger.warning("Could not store last seen of %s: %s", device_topic, exc)

    async def _publish_last_seen(self):
        """On connect: re-publish each model device's stored last-seen to '_ha/seen'.

        On the first connect after a start, a device without a stored value (first start after the
        upgrade, or one that never sent) is seeded from its retained per-RORG state topics: they are
        subscribed briefly and the newest ``_DATE_`` among them wins (:meth:`_intercept_seen_seed`).
        Without this, every model device's ``last_seen``/``rssi`` would read "unknown" until its
        next telegram — days, for an actuator that is rarely switched. Reconnects only re-publish:
        a device with nothing to seed from would otherwise be re-read on every reconnect.
        """
        seed = self._first_mqtt_connect
        if self._seen_migration_task is not None:
            self._seen_migration_task.cancel()
            self._seen_migration_task = None
        self._seen_migration = {}
        for device_topic, state_topics in self._model_devices().items():
            stored = self._devmgr.get_last_seen(device_topic)
            if stored and stored.get("_DATE_"):
                await self._daemon.publish(
                    device_topic + SEEN_SUBTOPIC, json.dumps(stored), retain=True
                )
            elif seed:
                self._seen_migration[device_topic] = state_topics
        if not self._seen_migration:
            return
        topics = sorted(t for state_topics in self._seen_migration.values() for t in state_topics)
        for topic in topics:
            await self._daemon.subscribe_once(topic)
        self._seen_migration_task = asyncio.create_task(self._end_seen_migration(topics))

    async def _end_seen_migration(self, topics):
        """Drop the seeding subscriptions once the retained messages have had time to arrive."""
        try:
            await self._sleep(self._SEEN_MIGRATION_WINDOW)
        except asyncio.CancelledError:
            return
        for topic in topics:
            try:
                await self._daemon.unsubscribe(topic)
            except Exception as exc:  # broker gone: the session (and its subscriptions) is too
                logger.debug("unsubscribe %s failed: %s", topic, exc)
        self._seen_migration = {}
        self._seen_migration_task = None

    async def _intercept_seen_seed(self, topic, payload):
        """Claim a message on a model device's own per-RORG state topic (``<device>/a5`` …).

        These arrive only through the seeding subscription of :meth:`_publish_last_seen` (the
        bridge never subscribes them otherwise), so they are always claimed — never handed to the
        command dispatcher. Only the device's own state topics count: another device configured
        under its name (``<device>/Temp``) is not claimed and cannot seed it. While seeding, a
        ``_DATE_`` newer than the stored one is taken.
        """
        device_topic = topic.rpartition("/")[0]
        if topic not in self._model_devices().get(device_topic, ()):
            return False
        if device_topic not in self._seen_migration or not payload:
            return True
        try:
            data = json.loads(payload)
        except (ValueError, TypeError):
            return True
        if not isinstance(data, dict):
            return True
        date = data.get("_DATE_")
        stored = self._devmgr.get_last_seen(device_topic) or {}
        if is_newer(date, stored.get("_DATE_")):
            await self._record_last_seen(device_topic, date, data.get("_RSSI_"))
        return True

    # =============================================================================================
    # ENOCEAN TO MQTT (cover position)
    # =============================================================================================
    async def _update_cover_position(self, sensor, mqtt_json):
        """Maintain an absolute cover position for FSB-type actuators and persist it.

        Thin DB wrapper around the pure :func:`cover.update_cover_position`. The result is stored
        (the accumulation base for the next relative telegram) and published to the device's
        dedicated retained ``/_ha/pos`` topic — the single authoritative position HA restores from
        (see :meth:`_publish_cover_position`).
        """
        address = sensor.address
        exact_pos = self._covers.on_telegram(sensor, mqtt_json)
        if self._covers.options(sensor).precise:
            if exact_pos is not None:
                mqtt_json["POS"] = exact_pos
                await self._publish_cover_position(device_base_name(sensor.name), exact_pos)
            return
        pos = update_cover_position(
            self._devmgr.get_position(address),
            mqtt_json.get("_RAW_DATA_"),
            mqtt_json,
            sensor.shut_time,
        )
        if pos is None:
            return
        mqtt_json["POS"] = pos
        self._devmgr.set_position(address, pos)
        await self._publish_cover_position(sensor.name.rsplit("/", 1)[0], pos)

    async def _publish_cover_position(self, device_topic, pos):
        """Publish an absolute cover position to the device's dedicated retained position topic.

        HA reads ``current_position`` from this single topic (mapping
        ``position_topic='_ha/pos'``). The state ``+`` wildcard also matches ``/a5`` and ``/f6``,
        which each carry a POS from their own telegrams; a dedicated position topic makes the value
        HA restores after a restart deterministic, so a stale retained POS on one state subtopic can
        no longer override the fresh one.

        The topic deliberately sits *two* levels below the device base: MQTT's ``+`` matches exactly
        one level, so ``<device>/_ha/pos`` is invisible to the cover's ``+`` subscription. (Up to
        1.1.0 the ``rssi`` and ``last_seen`` sensors read ``+`` too; they now read ``_ha/seen``.)
        The single-level ``<device>/pos`` used in 1.0.4 was delivered to all three, and none of
        their value templates
        can read ``{"POS": n}``: the cover logged "Payload is not supported", ``rssi`` missed
        ``_RSSI_``, and ``last_seen`` crashed in ``as_local(None)`` because ``_DATE_`` was absent.
        """
        await self._daemon.publish(
            device_topic + POSITION_SUBTOPIC, json.dumps({"POS": pos}), retain=True
        )
