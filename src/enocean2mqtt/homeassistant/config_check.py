"""Opt-in check of the device list for entries that load fine but cannot work as intended."""

from __future__ import annotations

from enocean2mqtt.config import as_bool
from enocean2mqtt.protocol.constants import RORG

_COVER_KEYS = ("shut_time", "open_time", "tilt_time", "precise_position", "run_time_sensor")


def check_devices(sensors, cover_models) -> list[str]:
    """Findings for the configured devices (before model devices are expanded)."""
    findings = []
    for sensor in sensors:
        if as_bool(sensor.get("ignore")):
            continue
        name = sensor.get("name", "?")
        model = str(sensor.get("model") or "").lower().rpartition("/")[2]
        if model in cover_models:
            findings += [f"{name}: {text}" for text in _check_cover(sensor)]
        elif used := [key for key in _COVER_KEYS if sensor.get(key) is not None]:
            findings.append(
                f"{name}: {', '.join(used)} has no effect, only covers with position tracking "
                f"({', '.join(m.upper() for m in cover_models)}) use it"
            )
        if sensor.get("max_silence") is not None and (model or sensor.get("rorg") == RORG.RPS):
            findings.append(
                f"{name}: max_silence is meant for sensors that send regularly; switches and "
                "actuators are silent as long as nobody uses them"
            )
    return findings


def _check_cover(sensor):
    shut_time = sensor.get("shut_time")
    if not shut_time:
        yield "no shut_time set, so the position is calculated with 255 s and will be wrong"
        return
    tilt_time = sensor.get("tilt_time")
    if tilt_time is not None and tilt_time >= min(shut_time, sensor.get("open_time") or shut_time):
        yield (
            f"tilt_time ({tilt_time} s) must be much shorter than the travel time: it is only the "
            "time the slats need to turn"
        )
