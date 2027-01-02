"""Pure motion model behind the opt-in cover features (exact position, separate times, slat angle).

Without any of these options a cover keeps using :mod:`cover` (whole percents, drive time computed
by the Home Assistant template). With them the add-on keeps the position as a float and computes the
drive time itself: the template only ever sees the rounded value, so its error would add up.

Facts about the actuators (Eltako A5-3F-7F) this relies on:
  * a drive command carries the time in 1/10 s; time 0 means "run until the actuator's own delay
    (RV) ends", i.e. a full run — so a computed time of 0 must never be sent;
  * when a run ends before RV the actuator reports the time it really ran, also for a wall switch;
  * only after RV it reports the end position (0x70 top / 0x50 bottom).

No DB, no MQTT: everything here is unit-testable on its own.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

UP = 1
DOWN = 2

#: Used when no ``shut_time`` is configured (same fallback as :func:`cover.update_cover_position`).
DEFAULT_TRAVEL_TIME = 255.0

#: Largest drive time a command can carry (two bytes, 1/10 s).
_MAX_TENTHS = 0xFFFF


@dataclass(frozen=True)
class CoverOptions:
    """Resolved per-cover settings; the defaults are the behaviour without any option."""

    down_time: float = DEFAULT_TRAVEL_TIME
    up_time: float = DEFAULT_TRAVEL_TIME
    tilt_time: float | None = None
    precise: bool = False
    run_time_sensor: bool = False


@dataclass(frozen=True)
class CoverState:
    """Position (0 closed .. 100 open) and slat angle (0 closed .. 100 open); None = unknown."""

    position: float | None = None
    tilt: float | None = None


@dataclass(frozen=True)
class Run:
    """A finished movement as reported by the actuator."""

    direction: int
    seconds: float


@dataclass(frozen=True)
class Move:
    """A command to the actuator: stop (direction 0), full run (tenths None) or a timed run."""

    direction: int
    tenths: int | None = None

    def fields(self) -> dict[str, str]:
        """The telegram as the JSON fields the cover's command topic takes."""
        msb, lsb = divmod(self.tenths or 0, 256)
        return {
            "DB3": str(msb),
            "DB2": str(lsb),
            "DB1": str(self.direction),
            "DB0": "8" if self.tenths is None else "10",
            "send": "clear",
        }


STOP = Move(0)


def shown(value: float) -> int:
    """The whole percent Home Assistant gets to see."""
    return int(value + 0.5)


def resolve_options(sensor, *, precise_default=False, run_time_default=False):
    """Return ``(CoverOptions, warning or None)`` for a configured cover.

    ``open_time`` and ``tilt_time`` only work with the exact position, so each switches it on for
    its cover — unless the device says ``precise_position: false``, which wins and disables both.
    """
    warning = None
    open_time, tilt_time = sensor.get("open_time"), sensor.get("tilt_time")
    precise = sensor.get("precise_position")
    if open_time is not None or tilt_time is not None:
        if precise is False:
            warning = "'precise_position: false' disables it: ignoring 'open_time' and 'tilt_time'"
            open_time = tilt_time = None
        else:
            precise = True
    if precise is None:
        precise = precise_default
    run_time = sensor.get("run_time_sensor")
    down_time = float(sensor.get("shut_time") or DEFAULT_TRAVEL_TIME)
    return CoverOptions(
        down_time=down_time,
        up_time=float(open_time or down_time),
        tilt_time=tilt_time,
        precise=bool(precise),
        run_time_sensor=bool(run_time_default if run_time is None else run_time),
    ), warning


def parse_run(raw_data, fields) -> Run | None:
    """The movement an A5 running-time telegram reports, or None for any other telegram."""
    if len(str(raw_data or "").split(":")) != 5:
        return None
    try:
        direction = int(fields["DB1"])
        tenths = int(fields["DB3"]) * 256 + int(fields["DB2"])
    except (KeyError, TypeError, ValueError):
        return None
    if direction not in (UP, DOWN) or tenths <= 0:
        return None
    return Run(direction, tenths / 10)


def _advance(value, direction, seconds, full_time):
    step = seconds * 100 / full_time
    return min(100.0, max(0.0, value + (step if direction == UP else -step)))


def after_telegram(state: CoverState, raw_data, fields, options: CoverOptions) -> CoverState | None:
    """The state after a received telegram, or None if it says nothing about the position."""
    parts = str(raw_data or "").split(":")
    if len(parts) == 2:
        end = {"70": 100.0, "50": 0.0}.get(parts[0])
        if end is None:
            return None
        return CoverState(end, end if options.tilt_time else None)
    run = parse_run(raw_data, fields)
    if run is None:
        return None
    full_time = options.up_time if run.direction == UP else options.down_time
    position = _advance(state.position or 0.0, run.direction, run.seconds, full_time)
    return CoverState(position, _tilt_after(state.tilt, run, options.tilt_time))


def _tilt_after(tilt, run, tilt_time):
    """Slats turn first in either direction, so any longer run ends with them fully turned."""
    if not tilt_time:
        return None
    if run.seconds >= tilt_time:
        return 100.0 if run.direction == UP else 0.0
    if tilt is None:
        return None
    return _advance(tilt, run.direction, run.seconds, tilt_time)


def plan_position(state: CoverState, target: float, options: CoverOptions) -> Move:
    """The command that brings the cover to *target* percent."""
    if target <= 0 or target >= 100:
        # Always a full run, even if the cover seems to be there: a calculated position is cut off
        # at 0/100, so only the actuator's end position report proves it (and clears any error).
        return Move(DOWN if target <= 0 else UP)
    position = state.position or 0.0
    if shown(position) == shown(target):
        return STOP
    step = target - position
    direction, full_time = (UP, options.up_time) if step > 0 else (DOWN, options.down_time)
    return Move(direction, _tenths(step, full_time, at_least=1))


def plan_tilt(state: CoverState, target: float, options: CoverOptions) -> Move | None:
    """The command that turns the slats to *target* percent; None = nothing to send.

    With the angle unknown only fully open/closed can be reached (by a full turn).
    """
    if not options.tilt_time:
        return None
    if state.tilt is None:
        if 0 < target < 100:
            return None
        step = 100.0 if target >= 100 else -100.0
    else:
        step = target - state.tilt
    if 0 < target < 100:
        tenths = _tenths(step, options.tilt_time)
    else:  # rounded up, so that the slats really end up fully turned
        tenths = math.ceil(abs(step) * options.tilt_time / 10 - 1e-6)
    return Move(UP if step > 0 else DOWN, tenths) if tenths else None


def _tenths(step, full_time, at_least=0) -> int:
    return min(_MAX_TENTHS, max(at_least, round(abs(step) * full_time / 10)))
