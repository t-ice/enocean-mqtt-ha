"""Opt-in profile suggestions for unknown senders."""

import datetime

import pytest
import yaml
from tests.regression.scenario import P, record, telegram

from enocean2mqtt.homeassistant.unknown_devices import MAX_DEVICES, UnknownDevices, guess_profiles

NOW = datetime.datetime(2027, 1, 2, tzinfo=datetime.UTC)


def _packet(rorg, payload, sender=0x01020304, status=0):
    packet = telegram(rorg, payload, sender, status)
    packet.parse()
    packet.received = NOW
    return packet


@pytest.mark.parametrize(
    "rorg,payload,status,first",
    [
        (0xF6, [0x30], 0x30, "F6-02-01"),
        (0xF6, [0x70], 0x30, "F6-02-01"),
        (0xF6, [0xF0], 0x20, "F6-10-00"),
        (0xD5, [0x09], 0x00, "D5-00-01"),
        (0xA5, [0x10, 0x20, 0x30, 0x18], 0, "A5-13-01"),
        (0xA5, [0x00, 0x80, 0x90, 0x0A], 0, "A5-04-01"),
        (0xA5, [0x00, 0x00, 0x90, 0x08], 0, "A5-04-01"),
    ],
)
def test_guess(rorg, payload, status, first):
    candidates, _ = guess_profiles(_packet(rorg, payload, status=status))
    assert candidates[0] == first


def test_implausible_profiles_are_left_out():
    # 0xFF is no valid A5-04-01 temperature (0..250), and DB3 is not part of A5-02-05 at all.
    assert "A5-04-01" not in guess_profiles(_packet(0xA5, [0x00, 0x80, 0xFF, 0x08]))[0]
    assert "A5-02-05" not in guess_profiles(_packet(0xA5, [0x55, 0x80, 0x80, 0x08]))[0]


def test_vld_has_no_guess_but_a_hint():
    candidates, hint = guess_profiles(_packet(0xD2, [0x04, 0x60, 0x80]))
    assert candidates == []
    assert "LRN" in hint


def test_teach_in_telegram_names_the_profile_and_stays():
    unknown = UnknownDevices()
    assert unknown.record(_packet(0xA5, [0x00, 0x80, 0x80, 0x08])) is not None  # new
    assert unknown.record(_packet(0xA5, [0x00, 0x80, 0x81, 0x08])) is None  # known already
    # FUNC 0x10, TYPE 0x03, with EEP (DB0.7) and the learn bit (DB0.3) cleared
    func, type_ = 0x10, 0x03
    taught = [func << 2 | type_ >> 5, (type_ & 0x1F) << 3, 0x00, 0x80]
    device = unknown.record(_packet(0xA5, taught))
    assert device.certain
    assert device.candidates == ["A5-10-03"]
    unknown.record(_packet(0xA5, [0x00, 0x80, 0x80, 0x08]))
    assert device.candidates == ["A5-10-03"]


def test_further_telegrams_narrow_the_guess():
    unknown = UnknownDevices()
    device = unknown.record(_packet(0xA5, [0x00, 0x80, 0x80, 0x08]))
    before = list(device.candidates)
    unknown.record(_packet(0xA5, [0x00, 0x80, 0xFF, 0x08]))
    assert set(device.candidates) < set(before)


def test_own_base_id_is_skipped_and_the_list_is_bounded():
    unknown = UnknownDevices()
    assert unknown.record(_packet(0xF6, [0x30], 0xFF800005), 0xFF800000) is None
    assert yaml.safe_load(unknown.payload())["count"] == 0
    for i in range(MAX_DEVICES + 5):
        unknown.record(_packet(0xF6, [0x30], 0x01000000 + i))
    doc = yaml.safe_load(unknown.payload())
    assert doc["count"] == MAX_DEVICES
    assert doc["devices"][0]["address"] == f"0x{0x01000000 + MAX_DEVICES + 4:08X}"  # newest first


def test_yaml_template_is_valid():
    unknown = UnknownDevices()
    unknown.record(_packet(0xD5, [0x09], 0x01020304))
    [entry] = yaml.safe_load(unknown.payload())["devices"]
    assert yaml.safe_load(entry["yaml"]) == [
        {"name": "New_01020304", "address": 0x01020304, "eep": "D5-00-01"}
    ]
    assert entry["certain"] is False


async def test_end_to_end_and_clean_up(tmp_path):
    log = await record({"suggest_unknown": "true"}, workdir=tmp_path)
    published = {e[1]: e[2] for e in log if e[0] == "pub"}
    entity = next(t for t in published if "stat_unknown_devices" in t)
    assert published[entity]["state_topic"] == P + "bridge/unknown"
    # Configured and ignored devices are not listed, the stranger is.
    assert [d["address"] for d in published[P + "bridge/unknown"]["devices"]] == ["0x0BADCAFE"]
    assert "config_warnings" not in published[P + "bridge/stats"]

    log = await record(workdir=tmp_path)
    assert ["pub", entity, "", True] in log
    assert ["pub", P + "bridge/unknown", "", True] in log


async def test_a_configured_device_is_never_listed(tmp_path):
    """Its teach-in, or a telegram of another type, is 'unknown' to the decoder only."""
    from tests.ha.test_cover_features import Rig

    rig = await Rig(tmp_path, suggest_unknown="true").connect()
    await rig.receive(0xD5, [0x09])
    assert yaml.safe_load(rig.bridge._unknown.payload())["count"] == 0
