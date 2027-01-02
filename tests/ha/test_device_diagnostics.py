"""The opt-in diagnostics: configuration check, device statistics, silence warning."""

import json
from unittest import mock

import aiomqtt
import pytest
from tests.ha.test_cover_features import Rig
from tests.regression.scenario import P, record, telegram

from enocean2mqtt.homeassistant.config_check import check_devices

COVERS = ("fsb14", "fsb61", "fj62")
BLIND = "homeassistant/{}/enocean_eltako_fsb14_FF000001_FF800001_{}/config"


@pytest.mark.parametrize(
    "device,expected",
    [
        ({"model": "eltako/FSB14", "shut_time": 20}, None),
        ({"model": "eltako/FSB14"}, "no shut_time"),
        ({"model": "eltako/FSB14", "shut_time": 20, "tilt_time": 1.5}, None),
        ({"model": "eltako/FSB14", "shut_time": 9, "tilt_time": 9}, "tilt_time"),
        ({"model": "eltako/FSR14", "shut_time": 20}, "shut_time has no effect"),
        ({"rorg": 0xA5, "open_time": 20, "tilt_time": 1}, "open_time, tilt_time has no effect"),
        ({"model": "eltako/FSR14", "max_silence": 60}, "max_silence"),
        ({"rorg": 0xF6, "max_silence": 60}, "max_silence"),
        ({"rorg": 0xA5, "max_silence": 60}, None),
        ({"model": "eltako/FSB14", "ignore": 1}, None),
    ],
)
def test_check_devices(device, expected):
    findings = check_devices([{"name": "x", **device}], COVERS)
    if expected is None:
        assert findings == []
    else:
        assert len(findings) == 1
        assert expected in findings[0]


async def test_config_check_logs_counts_and_cleans_up(tmp_path, caplog):
    def parts(log):
        topics = {e[1]: e[2] for e in log if e[0] == "pub"}
        return topics, next(t for t in topics if "stat_config_warnings" in t)

    topics, entity = parts(await record({"config_check": "true"}, workdir=tmp_path))
    assert "NoTime: no shut_time" in caplog.text
    assert "Other: shut_time has no effect" in caplog.text
    assert topics[P + "bridge/stats"]["config_warnings"] == 2
    assert topics[entity]["value_template"] == "{{ value_json.config_warnings }}"

    caplog.clear()
    log = await record(workdir=tmp_path)
    assert ["pub", entity, "", True] in log  # switched off again: entity removed
    assert "Configuration check" not in caplog.text
    log = await record(workdir=tmp_path)
    assert not any(e[1] == entity for e in log)


async def test_sender_out_of_range_is_counted(tmp_path):
    devices = (
        "devices:\n  - {name: B, address: 1, model: eltako/FSB14, sender: 5, shut_time: 20}\n"
        "  - {name: L, address: 2, model: eltako/FSR14, sender: 0xFF800001}\n"
    )
    log = await record({"config_check": "true"}, devices, tmp_path)
    stats = [e[2] for e in log if e[1] == P + "bridge/stats"]
    assert stats[-1]["config_warnings"] == 1


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


async def _rig(tmp_path, clock, extra="", **conf):
    rig = Rig(tmp_path, extra, **conf)
    rig.bridge._monitor._clock = clock
    rig.daemon._transceiver_up_since = clock.now
    return await rig.connect()


async def test_device_stats(tmp_path, clock):
    rig = await _rig(tmp_path, clock, device_stats="true")
    for name in ("telegrams", "interval"):
        config = json.loads(rig.retained[BLIND.format("sensor", name)])
        assert config["state_topic"] == f"{P}Blind/_ha/stats"
    await rig.bridge.on_stats_tick()
    assert rig.state("stats") is None  # nothing received yet
    for _ in range(3):
        await rig.receive(0xF6, [0x50])
        clock.now += 20
    assert rig.state("stats") is None  # not per telegram …
    await rig.bridge.on_stats_tick()
    assert rig.state("stats") == {"COUNT": 3, "INTERVAL": 20.0}
    rig.published.clear()
    await rig.bridge.on_stats_tick()
    assert rig.published == []  # … and only when something changed

    rig = await _rig(tmp_path, clock)
    assert rig.retained[BLIND.format("sensor", "telegrams")] == ""
    assert rig.retained[f"{P}Blind/_ha/stats"] == ""


async def test_silence_warning(tmp_path, clock):
    rig = await _rig(tmp_path, clock, "max_silence: 60")
    config = json.loads(rig.retained[BLIND.format("binary_sensor", "silent")])
    assert config["device_class"] == "problem"
    assert "expire_after" not in config  # never makes anything unavailable

    await rig.receive(0xF6, [0x50])
    assert rig.retained[f"{P}Blind/_ha/silent"] == "OFF"
    clock.now += 59 * 60
    await rig.bridge.on_stats_tick()
    assert rig.retained[f"{P}Blind/_ha/silent"] == "OFF"
    clock.now += 60
    await rig.bridge.on_stats_tick()
    assert rig.retained[f"{P}Blind/_ha/silent"] == "ON"
    rig.retained.clear()
    await rig.daemon._on_broker_connected()
    assert rig.retained[f"{P}Blind/_ha/silent"] == "ON"
    await rig.receive(0xF6, [0x50])
    assert rig.retained[f"{P}Blind/_ha/silent"] == "OFF"


async def test_no_silence_warning_because_of_the_transceiver(tmp_path, clock):
    rig = await _rig(tmp_path, clock, "max_silence: 60")
    await rig.receive(0xF6, [0x50])
    clock.now += 7200
    rig.daemon._transceiver_up_since = None  # link down
    await rig.bridge.on_stats_tick()
    rig.daemon._transceiver_up_since = clock.now  # back: the hour starts over
    await rig.bridge.on_stats_tick()
    clock.now += 3599
    await rig.bridge.on_stats_tick()
    assert rig.retained[f"{P}Blind/_ha/silent"] == "OFF"
    clock.now += 1
    await rig.bridge.on_stats_tick()
    assert rig.retained[f"{P}Blind/_ha/silent"] == "ON"


async def test_warning_is_cleared_if_heard_before_the_first_connect(tmp_path, clock):
    rig = Rig(tmp_path, "max_silence: 60")
    client, rig.daemon._client = rig.daemon._client, None
    await rig.receive(0xF6, [0x50])
    rig.daemon._client = client
    await rig.connect()
    assert rig.retained[f"{P}Blind/_ha/silent"] == "OFF"


async def test_a_telegram_counts_although_the_broker_goes_away(tmp_path, clock):
    rig = await _rig(tmp_path, clock, "max_silence: 60")
    clock.now += 3600
    await rig.bridge.on_stats_tick()
    assert rig.retained[f"{P}Blind/_ha/silent"] == "ON"
    rig.daemon._client.publish = mock.AsyncMock(side_effect=aiomqtt.MqttError("gone"))
    await rig.receive(0xF6, [0x50])
    rig.daemon._client.publish = rig._publish
    await rig.daemon._on_broker_connected()
    assert rig.retained[f"{P}Blind/_ha/silent"] == "OFF"


async def test_a_device_never_heard_is_reported_after_the_period(tmp_path, clock):
    rig = await _rig(tmp_path, clock, "max_silence: 60")
    await rig.bridge.on_stats_tick()
    assert f"{P}Blind/_ha/silent" not in rig.retained
    clock.now += 3600
    await rig.bridge.on_stats_tick()
    assert rig.retained[f"{P}Blind/_ha/silent"] == "ON"


async def test_eep_device_gets_the_entities_too(tmp_path):
    log = await record(
        devices="devices: [{name: Room, address: 0x01000001, eep: A5-10-06, max_silence: 180}]",
        workdir=tmp_path,
    )
    topics = {e[1]: e[2] for e in log if e[0] == "pub"}
    config = next(v for k, v in topics.items() if k.endswith("_silent/config"))
    assert config["state_topic"] == f"{P}Room/_ha/silent"
    assert topics[f"{P}Room/_ha/silent"] == "OFF"


async def test_transceiver_up_since_follows_the_link(tmp_path):
    rig = Rig(tmp_path)
    seen = []

    async def connect():
        pass

    async def read_packets():
        seen.append(rig.daemon.transceiver_up_since)
        rig.daemon._shutdown.set()
        yield telegram(0xF6, [0x50], 0xFF000001, 0x30)
        raise ConnectionError("gone")

    rig.daemon._transport.connect = connect
    rig.daemon._transport.read_packets = read_packets
    rig.daemon._transport.close = connect
    await rig.daemon._enocean_task()
    assert seen[0] is not None
    assert rig.daemon.transceiver_up_since is None
