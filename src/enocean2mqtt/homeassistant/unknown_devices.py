"""Opt-in help for unknown senders: what was received and which EEP profiles would fit.

Only a teach-in telegram names the profile. Everything else is a guess from the telegram's shape and
is marked as such; nothing is ever added to the device list automatically. Kept in memory only.
"""

from __future__ import annotations

import json
from collections import OrderedDict
from dataclasses import dataclass, field

from enocean2mqtt.protocol.constants import RORG
from enocean2mqtt.protocol.packet import UTETeachInPacket
from enocean2mqtt.protocol.profiles import PROFILES
from enocean2mqtt.protocol.profiles.engine import select_case
from enocean2mqtt.protocol.utils import combine_hex

MAX_DEVICES = 50
_MAX_CANDIDATES = 4

# Widespread 4BS sensor profiles, tried in this order when no teach-in telegram was seen.
_COMMON_4BS = (
    (0xA5, 0x13, 0x01),
    (0xA5, 0x04, 0x01),
    (0xA5, 0x02, 0x05),
    (0xA5, 0x10, 0x06),
    (0xA5, 0x10, 0x03),
    (0xA5, 0x07, 0x01),
    (0xA5, 0x08, 0x01),
    (0xA5, 0x06, 0x01),
    (0xA5, 0x12, 0x01),
)
_ROCKER = "F6-02-01"
_WINDOW_HANDLE = "F6-10-00"
_CONTACT = "D5-00-01"

_HINT_ACTUATOR = "An Eltako actuator sends this too: then use 'model:' instead of 'eep:'."
_HINT_LEARN = "Press the device's LRN button: a teach-in telegram names the profile."


@dataclass
class UnknownDevice:
    address: int
    rorg: int = 0
    telegrams: int = 0
    last: str = ""
    rssi: int = 0
    certain: bool = False
    candidates: list[str] = field(default_factory=list)
    hint: str = ""

    def as_dict(self) -> dict:
        hexaddr = f"0x{self.address:08X}"
        eep = self.candidates[0] if self.candidates else "?"
        return {
            "address": hexaddr,
            "rorg": f"{self.rorg:02X}",
            "telegrams": self.telegrams,
            "last": self.last,
            "rssi": self.rssi,
            "certain": self.certain,
            "candidates": self.candidates,
            "hint": self.hint,
            "yaml": f"- name: New_{self.address:08X}\n  address: {hexaddr}\n  eep: {eep}",
        }


class UnknownDevices:
    """The most recently heard unknown senders."""

    def __init__(self):
        self._devices: OrderedDict[int, UnknownDevice] = OrderedDict()
        self.changed = True  # publish the (empty) list once after a start

    def record(self, packet, base_id=None) -> UnknownDevice | None:
        """Note a telegram; returns the device if it is new or its profile just became certain."""
        address = combine_hex(packet.sender)
        if base_id is not None and base_id <= address <= base_id + 127:
            return None  # our own telegram, repeated
        device = self._devices.pop(address, None)
        is_new = device is None
        if device is None:
            device = UnknownDevice(address)
            if len(self._devices) >= MAX_DEVICES:
                self._devices.popitem(last=False)
        self._devices[address] = device  # newest last
        device.telegrams += 1
        device.last = packet.received.isoformat() if packet.received else ""
        device.rssi = packet.dBm
        self.changed = True
        was_certain = device.certain
        self._classify(device, packet)
        return device if is_new or (device.certain and not was_certain) else None

    @staticmethod
    def _classify(device, packet):
        taught = taught_profile(packet)
        if taught is not None:
            device.rorg = int(taught[:2], 16)
            device.certain, device.candidates, device.hint = True, [taught], ""
            return
        if device.certain:
            return
        candidates, hint = guess_profiles(packet)
        if device.rorg == packet.rorg:
            # A profile that did not fit an earlier telegram is out, unless nothing would be left.
            candidates = [c for c in candidates if c in device.candidates] or candidates
        device.rorg, device.candidates, device.hint = packet.rorg, candidates, hint

    def payload(self) -> str:
        devices = [d.as_dict() for d in reversed(self._devices.values())]
        return json.dumps({"count": len(devices), "devices": devices})


def taught_profile(packet) -> str | None:
    """The EEP a teach-in telegram states, or None for any other telegram."""
    if isinstance(packet, UTETeachInPacket):
        rorg = packet.rorg_of_eep
    elif packet.rorg == RORG.BS4 and packet.learn and packet.contains_eep:
        rorg = packet.rorg
    else:
        return None
    return f"{int(rorg):02X}-{packet.rorg_func:02X}-{packet.rorg_type:02X}"


def guess_profiles(packet) -> tuple[list[str], str]:
    """``(possible EEPs, hint)`` for a telegram without profile information."""
    if packet.rorg == RORG.BS1:
        return [_CONTACT], ""
    if packet.rorg == RORG.RPS:
        value, status = packet.data[1], packet.data[-1]
        if value >= 0xC0 and not status & 0x10:
            return [_WINDOW_HANDLE, _ROCKER], ""
        return [_ROCKER], _HINT_ACTUATOR if value in (0x70, 0x50) else ""
    if packet.rorg == RORG.BS4 and not packet.learn:
        fitting = [
            PROFILES[k].eep for k in _COMMON_4BS if k in PROFILES and _fits(PROFILES[k], packet)
        ]
        return fitting[:_MAX_CANDIDATES], _HINT_LEARN
    return [], _HINT_LEARN


def _fits(profile, packet) -> bool:
    """Would *profile* give the 4BS telegram a valid meaning, leaving no data byte unexplained?"""
    bits = [bool(byte >> (7 - i) & 1) for byte in packet.data[1:5] for i in range(8)]
    case = select_case(profile, bits, [False] * 8)
    if case is None or not all(
        _bits(bits, c.offset, c.size) == c.value for c in case.conditions if c.source == "data"
    ):
        return False
    explained = [False] * 32
    for f in case.fields:
        raw = _bits(bits, f.offset, f.size)
        explained[f.offset : f.offset + f.size] = [True] * f.size
        if f.kind == "value" and f.range_min is not None and f.range_max is not None:
            if not min(f.range_min, f.range_max) <= raw <= max(f.range_min, f.range_max):
                return False
        elif f.kind == "enum" and not any(
            item.value == raw
            or (item.min is not None and item.max is not None and item.min <= raw <= item.max)
            for item in f.items
        ):
            return False
    return not any(bit and not known for bit, known in zip(bits[:24], explained, strict=False))


def _bits(bits, offset, size) -> int:
    return int("".join("1" if b else "0" for b in bits[offset : offset + size]), 2)
