"""The pure motion model of the opt-in cover features."""

import pytest

from enocean2mqtt.homeassistant.cover_motion import (
    DOWN,
    STOP,
    UP,
    CoverOptions,
    CoverState,
    Move,
    after_telegram,
    parse_run,
    plan_position,
    plan_tilt,
    resolve_options,
    shown,
)


def _a5(direction, tenths):
    fields = {"DB3": tenths // 256, "DB2": tenths % 256, "DB1": direction}
    return f"{tenths // 256:02X}:{tenths % 256:02X}:{direction:02X}:0A:00", fields


def _drive(state, move, options):
    """What the actuator reports after *move*, applied to *state*."""
    if move is None or move.direction == 0:
        return state
    if move.tenths is None:
        return after_telegram(state, "70:30" if move.direction == UP else "50:30", {}, options)
    return after_telegram(state, *_a5(move.direction, move.tenths), options)


TRAVEL_TIMES = [64, 62, 25, 24, 23.5, 22, 20, 18, 16, 14, 12, 255]


@pytest.mark.parametrize("travel", TRAVEL_TIMES)
@pytest.mark.parametrize("target", range(1, 100))
def test_every_target_is_reached_and_then_held(travel, target):
    options = CoverOptions(down_time=travel, up_time=travel, precise=True)
    for start in (0.0, 100.0, 37.4):
        state = CoverState(start)
        state = _drive(state, plan_position(state, target, options), options)
        assert shown(state.position) == target
        # Re-commanding the same target must not creep.
        assert plan_position(state, target, options) == STOP


@pytest.mark.parametrize("travel", TRAVEL_TIMES)
def test_no_drift_over_many_moves_without_an_end_position(travel):
    options = CoverOptions(down_time=travel, up_time=travel, precise=True)
    state, real = CoverState(0.0), 0.0
    for target in [81, 30, 64, 12, 97, 50, 33, 78, 5, 66] * 20:
        move = plan_position(state, target, options)
        state = _drive(state, move, options)
        if move.direction:
            real += (1 if move.direction == UP else -1) * move.tenths * 10 / travel
        assert abs(real - target) <= 0.5 + 10 / travel
        assert real == pytest.approx(state.position)


def test_separate_times_for_up_and_down():
    options = CoverOptions(down_time=20, up_time=30, precise=True)
    assert plan_position(CoverState(0.0), 50, options) == Move(UP, 150)
    assert plan_position(CoverState(100.0), 50, options) == Move(DOWN, 100)
    assert after_telegram(CoverState(0.0), *_a5(UP, 150), options).position == 50
    assert after_telegram(CoverState(100.0), *_a5(DOWN, 100), options).position == 50


def test_end_positions_are_full_runs_which_recalibrate():
    options = CoverOptions(precise=True)
    assert plan_position(CoverState(99.7), 100, options) == Move(UP)
    assert plan_position(CoverState(0.3), 0, options) == Move(DOWN)
    assert plan_position(CoverState(), 0, options) == Move(DOWN)  # unknown is not "closed"
    # A calculated 0/100 is no proof: a run from an unknown position is counted from 0 and cut off.
    lowered = after_telegram(CoverState(), *_a5(DOWN, 50), options)
    assert lowered.position == 0
    assert plan_position(lowered, 0, options) == Move(DOWN)
    assert plan_position(CoverState(100.0), 100, options) == Move(UP)


def test_command_bytes():
    assert STOP.fields() == {"DB3": "0", "DB2": "0", "DB1": "0", "DB0": "8", "send": "clear"}
    assert Move(UP).fields()["DB0"] == "8"
    assert Move(DOWN, 518).fields() == {
        "DB3": "2",
        "DB2": "6",
        "DB1": "2",
        "DB0": "10",
        "send": "clear",
    }


def test_a_timed_command_never_carries_time_zero():
    """Time 0 means "full run": the smallest position step still drives 0.1 s."""
    options = CoverOptions(down_time=2, up_time=2, precise=True)
    assert plan_position(CoverState(10.4), 11, options) == Move(UP, 1)


@pytest.mark.parametrize(
    "raw,fields",
    [
        ("01:30", {}),
        ("", {}),
        (None, {}),
        ("00:10:00:0A:00", {"DB3": 0, "DB2": 16, "DB1": 0}),  # no direction
        ("00:00:01:0A:00", {"DB3": 0, "DB2": 0, "DB1": 1}),  # no time
        ("00:10:01:0A:00", {"DB3": 0}),
        ("00:10:01:0A:00", {"DB3": 0, "DB2": "x", "DB1": 1}),
    ],
)
def test_telegrams_without_position_information(raw, fields):
    assert after_telegram(CoverState(40.0), raw, fields, CoverOptions()) is None
    assert parse_run(raw, fields) is None


# --- slat angle ---------------------------------------------------------------------------------
TILT = CoverOptions(down_time=64, up_time=64, tilt_time=1.5, precise=True)


def test_long_runs_turn_the_slats_fully():
    assert after_telegram(CoverState(50.0), *_a5(UP, 20), TILT).tilt == 100
    assert after_telegram(CoverState(50.0), *_a5(DOWN, 20), TILT).tilt == 0
    assert after_telegram(CoverState(50.0), "70:30", {}, TILT) == CoverState(100.0, 100.0)
    assert after_telegram(CoverState(50.0), "50:30", {}, TILT) == CoverState(0.0, 0.0)


def test_short_runs_turn_them_partly_and_count_for_the_height():
    state = after_telegram(CoverState(50.0, 0.0), *_a5(UP, 6), TILT)
    assert state.tilt == pytest.approx(40)
    assert state.position == pytest.approx(50 + 0.6 * 100 / 64)
    assert after_telegram(CoverState(50.0), *_a5(UP, 6), TILT).tilt is None  # still unknown


@pytest.mark.parametrize("target", range(0, 101, 5))
def test_tilt_targets_are_reached(target):
    state = CoverState(50.0, 0.0)
    state = _drive(state, plan_tilt(state, target, TILT), TILT)
    assert abs(state.tilt - target) <= 100 * 0.05 / 1.5 + 1e-6


@pytest.mark.parametrize("tilt_time", [0.1, 0.33, 0.7, 1.1, 1.13, 1.25, 1.5, 2.04, 9.99])
@pytest.mark.parametrize("start", [None, 0.0, 37.0, 50.0, 100.0])
@pytest.mark.parametrize("target", [0, 100])
def test_full_tilt_is_reached_with_any_tilt_time(tilt_time, start, target):
    options = CoverOptions(down_time=64, up_time=64, tilt_time=tilt_time, precise=True)
    state = CoverState(50.0, start)
    state = _drive(state, plan_tilt(state, target, options), options)
    assert state.tilt == target


def test_tilt_never_sends_time_zero():
    assert plan_tilt(CoverState(50.0, 50.0), 50, TILT) is None
    assert plan_tilt(CoverState(50.0, 50.0), 51, TILT) is None  # 0.015 s
    for tenths in (plan_tilt(CoverState(50.0, t), 100, TILT) for t in range(0, 100)):
        assert tenths is None or tenths.tenths >= 1


def test_unknown_tilt_only_allows_the_ends():
    assert plan_tilt(CoverState(50.0), 100, TILT) == Move(UP, 15)
    assert plan_tilt(CoverState(50.0), 0, TILT) == Move(DOWN, 15)
    assert plan_tilt(CoverState(50.0), 50, TILT) is None
    assert plan_tilt(CoverState(50.0, 0.0), 50, CoverOptions()) is None


# --- options --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sensor,default,precise,up,tilt",
    [
        ({"shut_time": 20}, False, False, 20, None),
        ({"shut_time": 20}, True, True, 20, None),
        ({"shut_time": 20, "precise_position": True}, False, True, 20, None),
        ({"shut_time": 20, "precise_position": False}, True, False, 20, None),
        ({"shut_time": 20, "open_time": 25}, False, True, 25, None),
        ({"shut_time": 20, "tilt_time": 1.2}, False, True, 20, 1.2),
        ({}, True, True, 255, None),
    ],
)
def test_resolve_options(sensor, default, precise, up, tilt):
    options, warning = resolve_options(sensor, precise_default=default)
    assert (options.precise, options.up_time, options.tilt_time) == (precise, up, tilt)
    assert warning is None


def test_explicit_false_wins_over_the_times():
    sensor = {"shut_time": 20, "open_time": 25, "tilt_time": 1, "precise_position": False}
    options, warning = resolve_options(sensor, precise_default=True)
    assert options == CoverOptions(down_time=20, up_time=20)
    assert "ignoring" in warning


def test_run_time_sensor_override():
    assert resolve_options({"run_time_sensor": True})[0].run_time_sensor
    assert not resolve_options({"run_time_sensor": False}, run_time_default=True)[0].run_time_sensor
