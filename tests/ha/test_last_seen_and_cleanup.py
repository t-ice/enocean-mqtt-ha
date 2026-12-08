"""Model devices read ``last_seen``/``rssi`` from one dedicated retained topic; removed and renamed
devices get their retained topics cleared.

Regression (1.1.0 and older): the ``rssi``/``last_seen`` sensors of a model device subscribed to
``<device>/+``, which matches every per-RORG state topic (``/a5``, ``/f6``) — each retained with its
own ``_DATE_``. On every resubscribe (HA restart, broker restart) the broker replayed both, and the
last one to arrive won: an FSB14's ``last_seen`` jumped from 09:01 back to 06:43 after a broker
restart. They now read ``<device>/_ha/seen``, written from every received telegram, persisted, and
re-published on connect; on the first start it is seeded from the newest retained state topic.

Cleanup: the bridge cleared only a removed device's discovery config; its retained state stayed in
the broker forever, and a later device under the same name received the stale values at once.
"""

import json
import os
import tempfile
from unittest import mock

import pytest

from enocean2mqtt.homeassistant.device_topics import (
    SEEN_TOPIC,
    is_newer,
    parse_date,
    retained_device_topics,
)

CONF = {
    "mqtt_host": "x",
    "mqtt_port": "1883",
    "mqtt_prefix": "enocean2mqtt/",
    "mqtt_discovery_prefix": "homeassistant/",
    "enocean_port": "socket://127.0.0.1:3000",
}

ROLLO = "enocean2mqtt/Rollo"
LICHT = "enocean2mqtt/Licht"
TASTER = "enocean2mqtt/Taster"
ROLLO_SEEN = f"{ROLLO}/{SEEN_TOPIC}"
LICHT_SEEN = f"{LICHT}/{SEEN_TOPIC}"
ROLLO_ADDR = 0xFF94CE9C
LICHT_ADDR = 0xFF94CEA0

OLD_NAIVE = "2026-12-07T06:43:07.123456"  # 1.0.x style: naive local time
NEW_AWARE = "2026-12-07T09:01:33.654321+01:00"  # 1.1.0 style: with UTC offset


@pytest.fixture
def ha():
    from enocean2mqtt.homeassistant.ha_bridge import HomeAssistantBridge

    conf = {**CONF, "db_file": os.path.join(tempfile.mkdtemp(), "db.json")}
    com = HomeAssistantBridge(
        conf,
        [
            {
                "name": ROLLO,
                "address": ROLLO_ADDR,
                "model": "eltako/FSB14",
                "sender": 0xFFAE7C81,
                "shut_time": 64,
            },
            {"name": LICHT, "address": LICHT_ADDR, "model": "eltako/FSR14", "sender": 0xFFAE7C90},
            {"name": TASTER, "address": 0xFEE25DBA, "rorg": 0xF6, "func": 0x02, "type": 0x01},
        ],
    )
    com._client = mock.Mock()
    com._client.publish = mock.AsyncMock()
    com._client.subscribe = mock.AsyncMock()
    com._client.unsubscribe = mock.AsyncMock()
    com._daemon.enocean_sender = [0xFF, 0xAE, 0x7C, 0x80]
    com._base_id_ready.set()
    # Device rows as discovery creates them (uid = manufacturer_model_ADDRESS_SENDER).
    com._devmgr.db_upsert_device(_sensor(com, ROLLO, 0xA5), "eltako_fsb14_FF94CE9C_FFAE7C81")
    com._devmgr.db_upsert_device(_sensor(com, LICHT, 0xF6), "eltako_fsr14_FF94CEA0_FFAE7C90")
    com._sleep = mock.AsyncMock()  # the seeding window elapses at once when awaited
    return com


def _sensor(ha, base, rorg):
    return next(s for s in ha._daemon.sensors if s.name.startswith(base + "/") and s.rorg == rorg)


def _published(ha):
    return {c.args[0]: c.args[1] for c in ha._client.publish.await_args_list}


def _subscribed(ha):
    return [c.args[0] for c in ha._client.subscribe.await_args_list]


# --- '_ha/seen' from live telegrams ------------------------------------------------------------


@pytest.mark.parametrize(("base", "rorg"), [(ROLLO, 0xA5), (ROLLO, 0xF6), (LICHT, 0xF6)])
async def test_model_telegram_publishes_seen_and_persists_it(ha, base, rorg):
    mqtt_json = {"_RSSI_": -61, "_DATE_": NEW_AWARE, "_RAW_DATA_": "01:30"}
    await ha.before_publish(_sensor(ha, base, rorg), mqtt_json)

    assert json.loads(_published(ha)[f"{base}/{SEEN_TOPIC}"]) == {
        "_DATE_": NEW_AWARE,
        "_RSSI_": -61,
    }
    assert ha._devmgr.get_last_seen(base) == {"_DATE_": NEW_AWARE, "_RSSI_": -61}
    seen_call = next(c for c in ha._client.publish.await_args_list if c.args[0].endswith("seen"))
    assert seen_call.kwargs["retain"] is True


async def test_eep_device_gets_no_seen_topic(ha):
    """EEP devices have a single state topic; their sensors read it directly, unchanged."""
    taster = next(s for s in ha._daemon.sensors if s.name == TASTER)
    await ha.before_publish(taster, {"_RSSI_": -70, "_DATE_": NEW_AWARE, "R1": 1})

    assert not any(t.endswith(SEEN_TOPIC) for t in _published(ha))


async def test_live_telegram_wins_over_an_earlier_stored_value(ha):
    ha._devmgr.set_last_seen(ROLLO, NEW_AWARE, -50)
    later = "2026-12-07T10:00:00.000001+01:00"
    await ha.before_publish(_sensor(ha, ROLLO, 0xF6), {"_RSSI_": -55, "_DATE_": later})

    assert ha._devmgr.get_last_seen(ROLLO)["_DATE_"] == later


async def test_a_failing_store_write_still_publishes_seen(ha, caplog):
    """Disk full / read-only DB: the telegram's '_ha/seen' still goes out, with a warning."""
    ha._devmgr.set_last_seen = mock.Mock(side_effect=OSError("database or disk is full"))
    await ha.before_publish(_sensor(ha, LICHT, 0xF6), {"_RSSI_": -61, "_DATE_": NEW_AWARE})

    assert LICHT_SEEN in _published(ha)
    assert "Could not store last seen" in caplog.text


async def test_a_failing_overlay_step_never_drops_the_telegram(ha, caplog):
    """Daemon guard: whatever the overlay's extras do, the decoded state is still published."""
    ha.before_publish = mock.AsyncMock(side_effect=RuntimeError("boom"))
    ha._daemon._publisher.publish = mock.AsyncMock()
    sensor = _sensor(ha, LICHT, 0xF6)
    await ha._daemon._publish_mqtt(sensor, {"_DATE_": NEW_AWARE})

    ha._daemon._publisher.publish.assert_awaited_once()
    assert ha._daemon._processing_errors == 1
    assert "publishing the telegram anyway" in caplog.text


# --- on connect: re-publish, or seed from the retained state topics ----------------------------


async def test_connect_republishes_stored_seen_without_seeding(ha):
    ha._devmgr.set_last_seen(ROLLO, NEW_AWARE, -61)
    ha._devmgr.set_last_seen(LICHT, NEW_AWARE, -70)
    await ha._publish_last_seen()

    assert json.loads(_published(ha)[ROLLO_SEEN]) == {"_DATE_": NEW_AWARE, "_RSSI_": -61}
    assert json.loads(_published(ha)[LICHT_SEEN]) == {"_DATE_": NEW_AWARE, "_RSSI_": -70}
    assert _subscribed(ha) == []
    assert ha._seen_migration_task is None


async def test_seeding_subscribes_only_the_devices_own_state_topics(ha):
    await ha._publish_last_seen()
    assert sorted(_subscribed(ha)) == [f"{LICHT}/a5", f"{LICHT}/f6", f"{ROLLO}/a5", f"{ROLLO}/f6"]


@pytest.mark.parametrize("newest_first", [True, False])
async def test_seeding_takes_the_newest_retained_state_topic(ha, newest_first):
    """The bug itself: /a5 and /f6 replay in arbitrary order — the newest _DATE_ must win."""
    await ha._publish_last_seen()
    old = (f"{ROLLO}/a5", json.dumps({"_RSSI_": -80, "_DATE_": OLD_NAIVE, "POS": 10}).encode())
    new = (f"{ROLLO}/f6", json.dumps({"_RSSI_": -57, "_DATE_": NEW_AWARE}).encode())
    for topic, payload in [new, old] if newest_first else [old, new]:
        assert await ha.intercept_inbound(topic, payload) is True  # claimed, never dispatched

    assert ha._devmgr.get_last_seen(ROLLO) == {"_DATE_": NEW_AWARE, "_RSSI_": -57}
    seen = [c.args[1] for c in ha._client.publish.await_args_list if c.args[0] == ROLLO_SEEN]
    assert json.loads(seen[-1]) == {"_DATE_": NEW_AWARE, "_RSSI_": -57}


async def test_another_device_under_the_models_name_cannot_seed_it(ha):
    """An EEP device 'Rollo/Temp' next to the model 'Rollo' is not the model's state topic."""
    await ha._publish_last_seen()
    temp = json.dumps({"_RSSI_": -40, "_DATE_": NEW_AWARE, "TMP": 21.5}).encode()

    assert await ha.intercept_inbound(f"{ROLLO}/Temp", temp) is False  # not claimed
    assert ha._devmgr.get_last_seen(ROLLO) is None


async def test_seeding_ignores_payloads_without_a_date(ha):
    await ha._publish_last_seen()
    for payload in (b"", b"not json", b"[1, 2]", json.dumps({"POS": 40}).encode()):
        assert await ha.intercept_inbound(f"{ROLLO}/a5", payload) is True

    assert ha._devmgr.get_last_seen(ROLLO) is None
    assert ROLLO_SEEN not in _published(ha)


async def test_seeding_ends_by_unsubscribing(ha):
    await ha._publish_last_seen()
    await ha._seen_migration_task

    unsubscribed = [c.args[0] for c in ha._client.unsubscribe.await_args_list]
    assert sorted(unsubscribed) == [f"{LICHT}/a5", f"{LICHT}/f6", f"{ROLLO}/a5", f"{ROLLO}/f6"]
    assert ha._seen_migration == {}
    # A late (queued) state message is still claimed, but no longer seeds anything.
    assert await ha.intercept_inbound(f"{ROLLO}/a5", json.dumps({"_DATE_": NEW_AWARE}).encode())
    assert ha._devmgr.get_last_seen(ROLLO) is None


async def test_seeding_subscription_is_not_repeated_after_a_reconnect(ha):
    """subscribe_once: the daemon re-subscribes its permanent topics on every connect — the
    seeding read must not become one of them."""
    await ha._publish_last_seen()
    assert f"{ROLLO}/a5" not in ha._daemon._subscriptions


async def test_a_reconnect_republishes_but_does_not_seed_again(ha):
    """A device with nothing to seed from (never sent) is read once per start, not on every
    broker reconnect."""
    ha._first_mqtt_connect = False
    ha._devmgr.set_last_seen(ROLLO, NEW_AWARE, -61)
    await ha._publish_last_seen()

    assert json.loads(_published(ha)[ROLLO_SEEN])["_DATE_"] == NEW_AWARE
    assert _subscribed(ha) == []  # Licht has nothing stored, but is not re-read
    assert ha._seen_migration_task is None


@pytest.mark.parametrize(
    "topic",
    [
        f"{ROLLO}/a5/req",  # a command topic: two levels below the device base
        f"{TASTER}",  # an EEP device's state topic
        "enocean2mqtt/Unbekannt/a5",  # not a configured model device
        f"{LICHT}/d2",  # not one of this model's RORGs
    ],
)
async def test_only_a_models_own_state_topics_are_claimed(ha, topic):
    await ha._publish_last_seen()
    assert await ha.intercept_inbound(topic, b"{}") is False


async def test_first_connect_publishes_seen_with_the_discovery(ha):
    ha._devmgr.set_last_seen(ROLLO, NEW_AWARE, -61)
    await ha._daemon._on_broker_connected()

    assert json.loads(_published(ha)[ROLLO_SEEN]) == {"_DATE_": NEW_AWARE, "_RSSI_": -61}
    assert f"{LICHT}/f6" in _subscribed(ha)  # Licht has nothing stored: seeded once
    ha._seen_migration_task.cancel()


def test_model_rssi_and_last_seen_read_the_seen_topic():
    from enocean2mqtt.homeassistant.discovery.mapping_lookup import ModelMappingLookup

    for name in ("rssi", "last_seen"):
        cfg = {"state_topic": ""}
        ModelMappingLookup.apply_entity_override(None, {"name": name}, cfg)
        assert cfg["state_topic"] == SEEN_TOPIC


# --- cleanup of removed and renamed devices ----------------------------------------------------


def _cleared(ha):
    return {t for t, payload in _published(ha).items() if payload == ""}


async def test_removed_device_gets_its_retained_topics_cleared(ha):
    # A model row stores the device base, derived from a per-RORG sensor name (as discovery does).
    alt = {"name": "enocean2mqtt/Alt/a5", "address": 0xFF94CE70, "model": "eltako/FSB14"}
    ha._devmgr.db_upsert_device(alt, "eltako_fsb14_FF94CE70_FFAE7C99", "cfgtopics", ["c/x/config"])
    await ha._sync_sensor_discovery()

    cleared = _cleared(ha)
    for sub in ("", "/a5", "/f6", "/_ha/pos", "/_ha/shut_time", "/_ha/seen", "/pos", "/shut_time"):
        assert "enocean2mqtt/Alt" + sub in cleared
    assert "homeassistant/c/x/config" in cleared
    assert ha._devmgr.db_get_device_by_field("uid", "eltako_fsb14_FF94CE70_FFAE7C99") is None
    # nothing of the configured devices is touched
    assert not any(t.startswith((ROLLO, LICHT, TASTER)) for t in cleared)


async def test_renamed_device_gets_the_old_names_topics_cleared(ha):
    """Same unique id, new name in devices.yaml: the topics under the old name are dead."""
    row = ha._devmgr.db_get_device_by_field("uid", "eltako_fsb14_FF94CE9C_FFAE7C81")
    row["name"] = "enocean2mqtt/Rollo_Alt"
    ha._devmgr._write(row)
    await ha._sync_sensor_discovery()

    cleared = _cleared(ha)
    assert {"enocean2mqtt/Rollo_Alt/a5", "enocean2mqtt/Rollo_Alt/_ha/pos"} <= cleared
    assert not any(t.startswith(ROLLO + "/") for t in cleared)
    renamed = ha._devmgr.db_get_device_by_field("uid", "eltako_fsb14_FF94CE9C_FFAE7C81")
    assert renamed["name"] == ROLLO  # discovery stored the new name


@pytest.mark.parametrize(
    "entry",
    [
        {"model": "eltako/FSB14", "ignore": True},  # temporarily disabled
        {"model": "eltako/GIBTESNICHT"},  # model missing from the mapping (not expanded)
    ],
)
async def test_a_configured_but_unexpanded_model_device_is_not_cleared(entry):
    """Ignored and unmapped model devices are left out of the expanded sensor list — but they are
    still configured, so their retained data (e.g. a cover position) must survive."""
    from enocean2mqtt.homeassistant.ha_bridge import HomeAssistantBridge

    conf = {**CONF, "db_file": os.path.join(tempfile.mkdtemp(), "db.json")}
    name = "enocean2mqtt/Pausiert"
    ha = HomeAssistantBridge(conf, [{"name": name, "address": 0xFF94CE71, **entry}])
    ha._client = mock.Mock()
    ha._client.publish = mock.AsyncMock()
    ha._devmgr.db_upsert_device(
        {"name": name + "/a5", "address": 0xFF94CE71, "model": "eltako/fsb14"}, "eltako_fsb14_X"
    )
    await ha._sync_sensor_discovery()

    assert not any(t.startswith(name) for t in _cleared(ha))


async def test_a_name_still_in_use_is_never_cleared(ha):
    """A removed device whose name another configured device now uses keeps that data."""
    ha._devmgr.db_upsert_device(
        {"name": TASTER, "address": 0xFEE25D00, "rorg": 0xF6, "func": 2, "type": 1}, "F60201_OLD"
    )
    await ha._sync_sensor_discovery()

    assert not any(t.startswith(TASTER) for t in _cleared(ha))


@pytest.mark.parametrize("name", ["enocean2mqtt/", "enocean2mqtt", "andere/Gerät", ""])
async def test_a_row_without_a_device_topic_below_the_prefix_clears_nothing(ha, name):
    """A corrupt or foreign row must never clear the prefix root or another tree."""
    ha._devmgr._write({"uid": "BROKEN", "address": 1, "name": name})
    await ha._sync_sensor_discovery()

    assert _cleared(ha) == set()
    assert ha._devmgr.db_get_device_by_field("uid", "BROKEN") is None  # the row itself goes


async def test_an_unchanged_device_clears_nothing(ha):
    await ha._sync_sensor_discovery()
    assert not any(t.startswith("enocean2mqtt/") for t in _cleared(ha))


# --- pure helpers ------------------------------------------------------------------------------


def test_parse_date_reads_both_formats():
    assert parse_date(NEW_AWARE).utcoffset().total_seconds() == 3600
    assert parse_date(OLD_NAIVE).tzinfo is not None  # naive = local time
    assert parse_date("garbage") is None
    assert parse_date(None) is None


def test_is_newer():
    assert is_newer(NEW_AWARE, None)
    assert is_newer(NEW_AWARE, "2026-12-07T09:01:33+01:00")
    assert not is_newer("2026-12-07T09:01:33+01:00", NEW_AWARE)
    assert not is_newer(None, NEW_AWARE)
    assert not is_newer("garbage", None)


def test_retained_device_topics_cover_state_and_bridge_topics():
    topics = retained_device_topics("e/D")
    assert topics[0] == "e/D"
    assert {"e/D/a5", "e/D/f6", "e/D/d2", "e/D/_ha/seen", "e/D/_ha/pos", "e/D/pos"} <= set(topics)
    assert len(topics) == len(set(topics))
