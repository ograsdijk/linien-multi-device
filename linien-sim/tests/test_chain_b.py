"""Simulated 2f server: chain B on FAST IN 1 (`--fast-b-mux`)."""

from __future__ import annotations

import numpy as np

from linien_sim.model import VirtualPdhModel
from linien_sim.parameters import MHZ_UNIT, VPP_UNIT, SimParameters


def _params(*, fast_b_mux: bool) -> SimParameters:
    params = SimParameters(fast_b_mux=fast_b_mux)
    params.modulation_frequency.value = int(10 * MHZ_UNIT)
    params.modulation_amplitude.value = int(1.0 * VPP_UNIT)
    params.sweep_center.value = 0.0
    params.sweep_amplitude.value = 1.0
    params.lock.value = False
    params.dual_channel.value = False
    return params


def _quiet_model() -> VirtualPdhModel:
    model = VirtualPdhModel(seed=1)
    model.set_noise_sigma(0.0)
    model.set_detuning_jitter(0.0)
    model.set_walk_sigma(0.0)
    model.set_drift(0.0)
    return model


def test_stock_server_has_no_chain_b_parameters():
    params = SimParameters()
    assert not hasattr(params, "fast_b_input")
    assert not hasattr(params, "fast_b_input_supported")
    params.demodulation_multiplier_b.value = 0
    assert params.demodulation_multiplier_b.value == 1  # DC does not exist on stock


def test_2f_server_defaults_to_stock_routing():
    params = _params(fast_b_mux=True)
    assert params.fast_b_input_supported.value is True
    plot = _quiet_model().build_plot(params)
    assert "monitor_signal" in plot
    assert "secondary_demod_signal" not in plot


def test_chain_b_demodulates_fast_in_1():
    params = _params(fast_b_mux=True)
    params.fast_b_input.value = 1
    params.demodulation_multiplier_b.value = 2
    plot = _quiet_model().build_plot(params)
    assert "monitor_signal" not in plot
    assert {"secondary_demod_signal", "secondary_demod_signal_quadrature"} <= set(plot)
    assert np.ptp(plot["secondary_demod_signal"]) > 0


def test_chain_b_at_1f_with_chain_a_settings_equals_chain_a():
    params = _params(fast_b_mux=True)
    params.fast_b_input.value = 1
    params.demodulation_multiplier_b.value = params.demodulation_multiplier_a.value
    params.demodulation_phase_b.value = params.demodulation_phase_a.value
    plot = _quiet_model().build_plot(params)
    np.testing.assert_array_equal(plot["secondary_demod_signal"], plot["error_signal_1"])


def test_dc_chain_b_is_the_photodiode_level():
    stock = _params(fast_b_mux=True)
    monitor = _quiet_model().build_plot(stock)["monitor_signal"]

    params = _params(fast_b_mux=True)
    params.fast_b_input.value = 1
    params.demodulation_multiplier_b.value = 0
    params.demodulation_phase_b.value = 0
    plot = _quiet_model().build_plot(params)
    np.testing.assert_array_equal(plot["secondary_demod_signal"], monitor)
    assert not np.any(plot["secondary_demod_signal_quadrature"])


def test_locked_frames_carry_chain_b():
    params = _params(fast_b_mux=True)
    params.fast_b_input.value = 1
    params.lock.value = True
    plot = _quiet_model().build_plot(params)
    assert "secondary_demod_signal" in plot
    assert "monitor_signal" not in plot


def test_dual_channel_ignores_fast_b_input():
    params = _params(fast_b_mux=True)
    params.fast_b_input.value = 1
    params.dual_channel.value = True
    plot = _quiet_model().build_plot(params)
    assert "error_signal_2" in plot
    assert "secondary_demod_signal" not in plot
