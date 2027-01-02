"""The opt-in cover features end to end: devices.yaml -> discovery, commands, telegrams, store."""

import json
import logging
from types import SimpleNamespace
from unittest import mock

import aiomqtt
import pytest
from tests.regression.scenario import CONF, P, telegram

from enocean2mqtt.devices import load_devices_yaml
from enocean2mqtt.homeassistant.ha_bridge import HomeAssistantBridge

ADDRESS = 0xFF000001
COVER = "homeassistant/cover/enocean_eltako_fsb14_FF000001_FF800001_cover/config"
RUN_TIME = "homeassistant/sensor/enocean_eltako_fsb14_FF000001_FF800001_run_time/config"


class Rig:
    def __init__(self, tmp_path, extra="", model="FSB14", **conf):
        devices = tmp_path / "devices.yaml"
        devices.write_text(
            f"devices:\n  - {{name: Blind, address: 0xFF000001, model: eltako/{model}, "
            f"sender: 0xFF800001, shut_time: 64{', ' + extra if extra else ''}}}\n"
        )
        self.bridge = HomeAssistantBridge(
            {**CONF, "db_file": str(tmp_path / "db.json"), **conf},
            load_devices_yaml(str(devices), P),
        )
        self.daemon = self.bridge._daemon
        self.published, self.subscribed, self.sent = [], [], []
        self.retained = {}
        self.daemon._client = mock.Mock(
            publish=self._publish, subscribe=self._subscribe, unsubscribe=mock.AsyncMock()
        )
        self.daemon._transport.send = self._send
        self.daemon.enocean_sender = [0xFF, 0x80, 0, 0]
        self.daemon.base_id_ready.set()
        self.bridge._SEEN_MIGRATION_WINDOW = 0

    async def _publish(self, topic, payload=None, retain=False, **_):
        self.published.append((topic, payload))
        self.retained[topic] = payload

    async def _subscribe(self, topic, **_):
        self.subscribed.append(topic)

    async def _send(self, packet):
        self.sent.append(list(packet.data[1:5]))

    async def connect(self):
        await self.daemon._on_broker_connected()
        return self

    async def command(self, sub, payload, retain=False):
        self.sent.clear()
        await self.daemon._handle_mqtt(f"{P}Blind/{sub}", payload, retain=retain)
        return list(self.sent)

    async def receive(self, rorg, payload):
        status = 0x30 if rorg == 0xF6 else 0
        await self.daemon._process_transceiver_packet(telegram(rorg, payload, ADDRESS, status))

    async def go(self, sub, payload):
        """Command + the actuator's report of the finished movement."""
        for db3, db2, db1, db0 in await self.command(sub, payload):
            if db0 == 0x0A:
                await self.receive(0xA5, [db3, db2, db1, db0])
            elif db1:
                await self.receive(0xF6, [0x70 if db1 == 1 else 0x50])

    def state(self, sub):
        value = self.retained.get(f"{P}Blind/_ha/{sub}")
        return json.loads(value) if isinstance(value, str) and value else value


def _config(rig, topic):
    return json.loads(rig.retained[topic])


@pytest.mark.parametrize("model", ["FSB14", "FSB61", "FJ62"])
async def test_precise_position_moves_the_calculation_into_the_addon(tmp_path, model):
    rig = await Rig(tmp_path, "precise_position: true", model=model).connect()
    config = _config(rig, COVER.replace("fsb14", model.lower()))
    assert config["set_position_topic"] == f"{P}Blind/_ha/pos/set"
    assert "set_position_template" not in config
    assert config["command_topic"] == f"{P}Blind/a5/req"  # open/close/stop unchanged
    assert config["position_topic"] == f"{P}Blind/_ha/pos"
    assert not any("tilt" in key for key in config)
    assert f"{P}Blind/_ha/pos/set" in rig.subscribed
    assert not any("tilt" in topic or "run" in topic for topic in rig.retained)


async def test_same_target_is_reached_exactly_and_never_creeps(tmp_path):
    rig = await Rig(tmp_path, precise_position="true").connect()  # add-on option
    await rig.receive(0xF6, [0x50])
    await rig.go("_ha/pos/set", b"81")
    assert rig.state("pos") == {"POS": 81}  # up to 1.1.1: 80, and every repeat drove on
    for _ in range(5):
        assert await rig.command("_ha/pos/set", b"81") == [[0, 0, 0, 8]]


async def test_exact_position_survives_a_restart(tmp_path):
    rig = await Rig(tmp_path, "precise_position: true").connect()
    await rig.receive(0xF6, [0x50])
    await rig.go("_ha/pos/set", b"33")
    exact = rig.bridge._devmgr.get_cover_state(ADDRESS)
    rig = await Rig(tmp_path, "precise_position: true").connect()
    assert rig.bridge._devmgr.get_cover_state(ADDRESS) == exact
    assert rig.state("pos") == {"POS": 33}


async def test_whole_percent_position_of_another_version_wins_if_newer(tmp_path):
    rig = await Rig(tmp_path, "precise_position: true, tilt_time: 1.5").connect()
    await rig.receive(0xF6, [0x50])
    await rig.go("_ha/pos/set", b"33")
    # 1.1.1 only knows (and only updates) 'position' in the stored document.
    store = rig.bridge._devmgr
    row = store.db_get_device_by_address(ADDRESS)
    store._write({**row, "position": 70})
    state = rig.bridge._covers._state(ADDRESS)
    assert (state.position, state.tilt) == (70.0, None)


async def test_option_can_be_switched_off_again(tmp_path):
    rig = await Rig(tmp_path, "tilt_time: 1.5, run_time_sensor: true").connect()
    await rig.receive(0xF6, [0x50])
    await rig.go("_ha/pos/set", b"40")
    assert RUN_TIME in rig.retained

    rig = await Rig(tmp_path).connect()
    assert rig.retained[RUN_TIME] == ""  # entity removed
    assert rig.retained[f"{P}Blind/_ha/run"] == ""
    assert rig.retained[f"{P}Blind/_ha/tilt"] == ""
    assert "set_position_template" in _config(rig, COVER)
    assert rig.state("pos") == {"POS": 40}  # no new calibration needed
    await rig.receive(0xA5, [0x00, 0x40, 0x01, 0x0A])
    row = rig.bridge._devmgr.db_get_device_by_address(ADDRESS)
    assert row["position"] == 50
    assert not {"position_exact", "tilt", "extra_topics"} & set(row)

    rig = await Rig(tmp_path).connect()
    assert not any(t.endswith(("_ha/run", "_ha/tilt")) for t in rig.retained)  # cleared only once


async def test_retained_and_malformed_commands_do_not_move_the_cover(tmp_path, caplog):
    rig = await Rig(tmp_path, "tilt_time: 1.5").connect()
    await rig.receive(0xF6, [0x50])
    with caplog.at_level(logging.WARNING):
        assert await rig.command("_ha/pos/set", b"50", retain=True) == []
        assert await rig.command("_ha/tilt/set", b"50", retain=True) == []
        for payload in (b"", b"abc", b"101", b"-1", b"nan", b"inf", b"\xff"):
            assert await rig.command("_ha/pos/set", payload) == []
            assert await rig.command("_ha/tilt/set", payload) == []
    assert "retained command" in caplog.text


async def test_mqtt_task_passes_the_retain_flag_on(tmp_path):
    rig = Rig(tmp_path, "precise_position: true")

    async def messages():
        topic = SimpleNamespace(value=f"{P}Blind/_ha/pos/set")
        yield SimpleNamespace(topic=topic, payload=b"50", retain=True)

    rig.daemon._client.messages = messages()
    await rig.daemon._mqtt_task()
    assert rig.sent == []


async def test_end_position_targets_are_full_runs(tmp_path):
    rig = await Rig(tmp_path, "precise_position: true").connect()
    await rig.receive(0xF6, [0x50])
    assert await rig.command("_ha/pos/set", b"100") == [[0, 0, 1, 8]]
    assert await rig.command("_ha/pos/set", b"0") == [[0, 0, 2, 8]]


@pytest.mark.parametrize("extra", ["", "tilt_time: 1.5"])
async def test_a_run_is_stored_although_the_broker_goes_away(tmp_path, extra):
    options = ", ".join(filter(None, ["run_time_sensor: true", extra]))
    rig = await Rig(tmp_path, options).connect()
    await rig.receive(0xF6, [0x50])
    rig.daemon._client.publish = mock.AsyncMock(side_effect=aiomqtt.MqttError("gone"))
    await rig.receive(0xA5, [0x01, 0x40, 0x01, 0x0A])  # 32 s of 64 s up
    rig.daemon._client.publish = rig._publish
    await rig.daemon._on_broker_connected()
    assert rig.state("pos") == {"POS": 50}
    assert rig.state("run") == {"TIME": 32.0, "DIR": "up"}


async def test_separate_times_and_decimals(tmp_path):
    rig = await Rig(tmp_path, "open_time: 70.5").connect()
    await rig.receive(0xF6, [0x50])
    assert await rig.command("_ha/pos/set", b"10") == [[0, 70, 1, 10]]  # 7.05 s -> 7.0 s
    await rig.receive(0xF6, [0x70])
    assert await rig.command("_ha/pos/set", b"90") == [[0, 64, 2, 10]]


async def test_tilt(tmp_path):
    rig = await Rig(tmp_path, "tilt_time: 1.5").connect()
    config = _config(rig, COVER)
    assert config["tilt_command_topic"] == f"{P}Blind/_ha/tilt/set"
    assert config["tilt_status_topic"] == f"{P}Blind/_ha/tilt"
    assert not {"tilt_opened_value", "tilt_closed_value"} & set(config)  # deprecated in HA
    await rig.receive(0xF6, [0x50])
    assert rig.state("tilt") == 0
    await rig.go("_ha/tilt/set", b"40")
    assert rig.state("tilt") == 40
    assert rig.state("pos") == {"POS": 1}  # the slat turn counts for the height, as before
    assert await rig.command("_ha/tilt/set", b"40") == []
    assert await rig.command("_ha/tilt/set", b"STOP") == [[0, 0, 0, 8]]
    # A broker that lost its data gets the angle back.
    rig.retained.clear()
    await rig.daemon._on_broker_connected()
    assert rig.state("tilt") == 40


async def test_run_time_sensor_works_without_precise_position(tmp_path):
    rig = await Rig(tmp_path, run_time_sensor="true").connect()
    config = _config(rig, RUN_TIME)
    assert config["state_topic"] == config["json_attributes_topic"] == f"{P}Blind/_ha/run"
    assert "set_position_template" in _config(rig, COVER)
    await rig.receive(0xA5, [0x02, 0x06, 0x02, 0x0A])
    assert rig.state("run") == {"TIME": 51.8, "DIR": "down"}
    rig.retained.clear()
    await rig.daemon._on_broker_connected()
    assert rig.state("run") == {"TIME": 51.8, "DIR": "down"}


async def test_explicit_false_keeps_the_cover_unchanged(tmp_path, caplog):
    rig = await Rig(
        tmp_path, "precise_position: false, open_time: 70, tilt_time: 1", precise_position="true"
    ).connect()
    assert "set_position_template" in _config(rig, COVER)
    assert not any("/set" in topic for topic in rig.subscribed)
    assert "ignoring 'open_time' and 'tilt_time'" in caplog.text


@pytest.mark.parametrize(
    "extra",
    ["open_time: 0", "open_time: abc", "tilt_time: 11", "tilt_time: -1", "tilt_time: .nan",
     "open_time: ", "tilt_time: true", "precise_position: maybe"],
)  # fmt: skip
async def test_unusable_option_values_are_ignored(tmp_path, caplog, extra):
    rig = await Rig(tmp_path, extra).connect()
    assert "set_position_template" in _config(rig, COVER)
    assert "ignoring" in caplog.text


def test_decimal_shut_time(tmp_path):
    devices = tmp_path / "devices.yaml"
    template = (
        "devices:\n  - {{name: B, address: 1, model: eltako/FSB14, sender: 2, shut_time: {}}}"
    )

    def shut_time(value, **conf):
        devices.write_text(template.format(value))
        bridge = HomeAssistantBridge(
            {**CONF, "db_file": str(tmp_path / "db.json"), **conf}, load_devices_yaml(str(devices))
        )
        return bridge.sensors[0].shut_time

    assert shut_time("23.5") == 23  # without the option as in 1.1.1
    assert shut_time("23.5", precise_position="true") == 23.5
    assert shut_time('"0x40"') == 64
    assert shut_time("24.0") == 24
