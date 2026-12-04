"""Chain B on a Linien 2f server: `secondary_demod_signal` frames (fast_b_input = 1).

Before chain_b.py the gateway dropped every unlocked frame that had neither
`monitor_signal` nor `error_signal_2`, so a 2f board with chain B on FAST IN 1 showed
no sweep and fed auto-lock nothing.
"""

from __future__ import annotations

import json
import struct

import numpy as np

from app.chain_b import CHAIN_B_QUADRATURE, CHAIN_B_SIGNAL, normalize_chain_b
from app.linien_config import build_linien_config
from app.plot_processing import SUMMARY_SERIES_KEYS, PlotState, build_plot_frame
from app.stream import encode_plot_frame_binary
from tests.test_session_plot_processing import _build_session, _Param

N = 16

PARAMS = {
    "lock": False,
    "dual_channel": False,
    "channel_mixing": 0,
    "combined_offset": 0,
    "modulation_frequency": 1_000_000,
    "pid_only_mode": False,
    "offset_a": 0,
    "offset_b": 0,
    "autolock_preparing": False,
    "sweep_amplitude": 1,
    "autolock_initial_sweep_amplitude": 1,
    "control_signal_history_length": 600,
}


def _sweep_2f() -> dict:
    x = np.arange(N, dtype=np.int64)
    return {
        "error_signal_1": 100 * x,
        "error_signal_1_quadrature": 10 * x,
        "secondary_demod_signal": 7 * x,
        "secondary_demod_signal_quadrature": 3 * x,
    }


def _locked_2f() -> dict:
    x = np.arange(N, dtype=np.int64)
    return {
        "error_signal": x,
        "control_signal": -x,
        "secondary_demod_signal": 1000 + x,
        "secondary_demod_signal_quadrature": 0 * x,
    }


# --- normalize_chain_b ---------------------------------------------------------


def test_stock_frames_pass_through_unchanged():
    to_plot = {"error_signal_1": np.zeros(N), "monitor_signal": np.ones(N)}
    out, multiplier = normalize_chain_b(to_plot, 1)
    assert out is to_plot
    assert multiplier is None


def test_demodulated_chain_b_becomes_chain_b_series():
    out, multiplier = normalize_chain_b(_sweep_2f(), 2)
    assert multiplier == 2
    assert set(out) == {
        "error_signal_1",
        "error_signal_1_quadrature",
        CHAIN_B_SIGNAL,
        CHAIN_B_QUADRATURE,
    }
    np.testing.assert_array_equal(out[CHAIN_B_SIGNAL], 7 * np.arange(N))


def test_dc_chain_b_becomes_the_monitor():
    out, multiplier = normalize_chain_b(_sweep_2f(), 0)
    assert multiplier == 0
    assert set(out) == {"error_signal_1", "error_signal_1_quadrature", "monitor_signal"}
    np.testing.assert_array_equal(out["monitor_signal"], 7 * np.arange(N))


def test_unreadable_multiplier_is_treated_as_demodulated():
    out, multiplier = normalize_chain_b(_sweep_2f(), None)
    assert multiplier == 1
    assert CHAIN_B_SIGNAL in out


# --- build_plot_frame ------------------------------------------------------------


def test_sweep_frame_with_chain_b_is_built():
    to_plot, multiplier = normalize_chain_b(_sweep_2f(), 2)
    state = PlotState()
    frame = build_plot_frame(to_plot, {**PARAMS, "chain_b_multiplier": multiplier}, state)
    assert frame is not None
    assert frame["chain_b_multiplier"] == 2
    series = frame["series"]
    np.testing.assert_array_equal(series["combined_error"], series["error_signal_1"])
    assert CHAIN_B_SIGNAL in series
    assert "monitor_signal" not in series
    # chain B's I/Q gives the channel-2 signal-strength band
    assert "signal_strength_b_upper" in series
    assert frame["signal_power"]["channel2"] is not None
    # auto-lock sees the sweep, and no monitor level
    assert state.last_plot_data is not None
    assert state.last_monitor_signal is None
    assert state.last_unlocked_frame_id == 1


def test_combined_error_ignores_chain_b():
    plain = build_plot_frame(
        {"error_signal_1": _sweep_2f()["error_signal_1"], "monitor_signal": np.zeros(N)},
        PARAMS,
        PlotState(),
    )
    to_plot, _ = normalize_chain_b(_sweep_2f(), 2)
    with_b = build_plot_frame(to_plot, PARAMS, PlotState())
    np.testing.assert_array_equal(
        with_b["series"]["combined_error"], plain["series"]["combined_error"]
    )


def test_dc_sweep_frame_has_a_monitor_for_auto_lock():
    to_plot, multiplier = normalize_chain_b(_sweep_2f(), 0)
    state = PlotState()
    frame = build_plot_frame(to_plot, {**PARAMS, "chain_b_multiplier": multiplier}, state)
    assert frame["chain_b_multiplier"] == 0
    assert "monitor_signal" in frame["series"]
    assert CHAIN_B_SIGNAL not in frame["series"]
    np.testing.assert_array_equal(state.last_monitor_signal, 7 * np.arange(N))


def test_locked_frame_carries_chain_b():
    to_plot, _ = normalize_chain_b(_locked_2f(), 2)
    frame = build_plot_frame(to_plot, {**PARAMS, "lock": True}, PlotState())
    assert frame is not None
    assert CHAIN_B_SIGNAL in frame["series"]


def test_locked_dc_frame_fills_the_monitor_history():
    to_plot, _ = normalize_chain_b(_locked_2f(), 0)
    state = PlotState()
    build_plot_frame(to_plot, {**PARAMS, "lock": True}, state)
    assert state.monitor_history["values"]
    assert state.monitor_history["values"][-1] == np.mean(1000 + np.arange(N))


def test_chain_b_survives_the_summary_filter():
    assert CHAIN_B_SIGNAL in SUMMARY_SERIES_KEYS


def test_binary_header_carries_the_chain_b_multiplier():
    to_plot, multiplier = normalize_chain_b(_sweep_2f(), 3)
    frame = build_plot_frame(to_plot, {**PARAMS, "chain_b_multiplier": multiplier}, PlotState())
    payload = encode_plot_frame_binary(frame)
    (header_len,) = struct.unpack(">I", payload[4:8])
    header = json.loads(payload[8 : 8 + header_len])
    assert header["chain_b_multiplier"] == 3
    assert CHAIN_B_SIGNAL in header["series_names"]


# --- session -------------------------------------------------------------------


def _subscribed_session():
    """A session with one full-detail subscriber, so frames carry their series."""
    from app.stream import ConnectionState

    session, manager, published = _build_session()
    manager._connections["dev-a"] = {object(): ConnectionState(max_fps=None, detail="full")}
    return session


def test_session_builds_frames_from_a_2f_server():
    session = _subscribed_session()
    session.parameters.demodulation_multiplier_b = _Param(2)
    session._on_to_plot(_sweep_2f())
    frame = session.last_plot_frame
    assert frame is not None
    assert frame["chain_b_multiplier"] == 2
    assert CHAIN_B_SIGNAL in frame["series"]


def test_session_dc_chain_b_is_the_monitor():
    session = _subscribed_session()
    session.parameters.demodulation_multiplier_b = _Param(0)
    session._on_to_plot(_sweep_2f())
    frame = session.last_plot_frame
    assert frame["chain_b_multiplier"] == 0
    assert "monitor_signal" in frame["series"]


def test_session_stock_frame_has_no_chain_b():
    session = _subscribed_session()  # stock server: no demodulation_multiplier_b
    session._on_to_plot(
        {"error_signal_1": np.zeros(N, dtype=np.int16), "monitor_signal": np.zeros(N, dtype=np.int16)}
    )
    frame = session.last_plot_frame
    assert frame is not None
    assert frame["chain_b_multiplier"] is None


# --- lock-record snapshot ---------------------------------------------------------


def test_snapshot_lists_fast_b_input_as_missing_on_stock_servers():
    values = {"dual_channel": False}

    def read(name, default):
        return values.get(name, default)

    snapshot = build_linien_config(read, captured_at_stage="test")
    assert "fast_b_input" in snapshot["missing"]

    values["fast_b_input"] = 1
    snapshot = build_linien_config(read, captured_at_stage="test")
    assert snapshot["parameters"]["fast_b_input"] == 1
