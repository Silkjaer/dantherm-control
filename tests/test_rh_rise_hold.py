"""Humidity must hold for rh_rise_hold_seconds before it may raise the level.

The spike replays are real readings from 29 Nov 2026: someone breathed on the
sensor in a bedroom (26 -> 46 and 55 % for 20-30 s), which used to give a boost
to the top step. A real shower keeps the humidity up for many minutes.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))
from controller_core import ControllerEngine, ControllerError, ControllerState, HardwareAdapter  # noqa: E402
from controller_runtime import ControllerRuntime  # noqa: E402

BEDROOM_SPIKES = (  # (seconds after the last quiet reading, RH)
    (116, 30.2), (121, 29.1), (126, 39.0), (131, 46.0), (136, 42.4), (141, 35.1),
    (146, 31.6), (151, 30.0), (161, 28.7), (191, 27.7),
    (483, 29.4), (488, 46.3), (493, 55.1), (498, 44.2), (503, 35.1), (508, 31.3),
    (513, 29.8), (518, 32.6), (528, 30.5), (534, 29.3), (544, 28.1), (579, 27.1),
)


def _runtime(tmp_path, **config):
    state = ControllerState(tmp_path / "controller.json")
    state.configure({"mode": "smart_auto", "local_normal_level": 2, "local_min_level": 2, "bathroom_rh_setpoint": 65,
                     "bathroom_rh_hysteresis": 5, "bathroom_max_level": 4, **config})
    runtime = ControllerRuntime(gateway_state={"bus_traffic": False}, hardware=HardwareAdapter(),
                                state_path=tmp_path / "runtime.json")
    runtime.config = state
    runtime.engine = ControllerEngine(state, HardwareAdapter())
    runtime._room_air_dries = lambda values: True
    return runtime


def _send(runtime, room, humidity, now, room_type="normal"):
    import controller_runtime
    real = controller_runtime.time.time
    controller_runtime.time.time = lambda: now
    try:
        runtime.room_inputs({"source": "home_assistant", "valid_for_s": 180, "rooms": {
            room: {"humidity": humidity, "priority": "auto", "control": True, "enabled": True, "room_type": room_type}}})
        return runtime._derive_smart_decision(now)
    finally:
        controller_runtime.time.time = real


def _quiet_then(runtime, room, base, readings, t, room_type="normal"):
    """Ten minutes of quiet readings once a minute, then the given readings."""
    for minute in range(11):
        _send(runtime, room, base, t + minute * 60, room_type)
    start = t + 600
    return [(_send(runtime, room, rh, start + dt, room_type), dt) for dt, rh in readings]


def test_default_hold_is_one_minute(tmp_path):
    runtime = _runtime(tmp_path)
    assert runtime.config.data["rh_rise_hold_seconds"] == 60
    for bad in (-1, 601, "x"):
        with pytest.raises(ControllerError):
            runtime.config.configure({"rh_rise_hold_seconds": bad})
    runtime.config.configure({"rh_rise_hold_seconds": 0})
    assert runtime.config.data["rh_rise_hold_seconds"] == 0


def test_a_stored_config_without_the_setting_gets_one_minute(tmp_path):
    path = tmp_path / "controller.json"
    path.write_text('{"mode": "smart_auto", "local_normal_level": 2, "bathroom_rise_percent": 7.0}', encoding="utf-8")
    assert ControllerState(path).data["rh_rise_hold_seconds"] == 60


def test_breath_on_a_bedroom_sensor_does_not_boost(tmp_path):
    runtime = _runtime(tmp_path)
    decisions = _quiet_then(runtime, "Merles værelse", 26.1, BEDROOM_SPIKES, 1_000_000.0)
    assert [d[0] for d, _ in decisions] == [2] * len(decisions)
    assert all(d[4] != "rh_rise" for d, _ in decisions)


def test_without_a_hold_the_same_breath_boosts(tmp_path):
    runtime = _runtime(tmp_path, rh_rise_hold_seconds=0)
    decisions = _quiet_then(runtime, "Merles værelse", 26.1, BEDROOM_SPIKES, 1_000_000.0)
    assert max(d[0] for d, _ in decisions) == 4
    assert any(d[4] == "rh_rise" for d, _ in decisions)


def test_a_rise_that_holds_boosts_after_the_hold(tmp_path):
    runtime = _runtime(tmp_path)
    readings = ((0, 35.0), (20, 37.0), (40, 36.5), (59, 36.0), (61, 36.2))
    decisions = _quiet_then(runtime, "Stue", 28.0, readings, 2_000_000.0)
    levels = [d[0] for d, _ in decisions]
    assert levels[:4] == [2, 2, 2, 2]          # +7..9 %-points, but not yet for a minute
    assert levels[4] == 4 and decisions[4][0][4] == "rh_rise"


def test_breath_on_a_bathroom_sensor_does_not_start_drying(tmp_path):
    runtime = _runtime(tmp_path)
    readings = ((5, 52.0), (10, 71.0), (20, 44.0), (30, 34.0))
    decisions = _quiet_then(runtime, "Badeværelse", 33.0, readings, 3_000_000.0, "bathroom")
    assert [d[0] for d, _ in decisions] == [2, 2, 2, 2]
    assert runtime._bathroom_episodes == {}


def test_a_shower_starts_drying_one_minute_after_the_rise(tmp_path):
    # 28 Nov 2026: 33 -> 42 % in 40 s, then on up to 75 % for almost an hour.
    runtime = _runtime(tmp_path)
    readings = ((9, 35.5), (19, 38.2), (24, 39.8), (49, 42.2), (65, 44.4), (70, 42.1),
                (85, 43.5), (110, 47.6), (120, 50.2))
    decisions = _quiet_then(runtime, "Badeværelse", 33.3, readings, 4_000_000.0, "bathroom")
    started = [dt for d, dt in decisions if d[0] == 4]
    assert started and started[0] == 110         # 42.2 % at 49 s has held for a minute
    assert "Badeværelse" in runtime._bathroom_episodes


def test_falling_humidity_ends_drying_at_once(tmp_path):
    runtime = _runtime(tmp_path)
    t = 5_000_000.0
    for dt in range(0, 181, 30):
        _send(runtime, "Badeværelse", 75.0, t + dt, "bathroom")
    assert "Badeværelse" in runtime._bathroom_episodes
    level = _send(runtime, "Badeværelse", 58.0, t + 200, "bathroom")[0]
    assert level == 2 and runtime._bathroom_episodes == {}
