"""Carrier discriminator slope: dispersive-Lorentzian fit vs the old line fit.

The old estimate (a straight line over a window set in sweep volts, on the
5-point-smoothed trace) read 1.5-3x low on real cavity carriers that span ~6-20
samples between their lobe peaks. These traces reproduce that geometry.
"""
import numpy as np
import pytest

from app.auto_lock_scan import (
    AutoLockScanSettings,
    _binned_dispersion,
    _carrier_slope_v_per_v,
    _crossing_slope_v_per_v,
    _fit_carrier_dispersion,
    _moving_average,
    find_auto_lock_target,
)

N = 2048


def _pdh_trace(width_pts, *, A=0.01, x0=1024.3, sb_off_pts=600.0, noise=0.0, seed=0):
    """Bin-averaged PDH carrier (rising, A peak-to-peak) and half-size sidebands
    with the opposite slope at +-sb_off_pts, as the scope plots it."""
    k = np.arange(N, dtype=float)
    y = A * _binned_dispersion(k, x0, width_pts)
    for s in (-1, 1):
        y -= 0.5 * A * _binned_dispersion(k, x0 + s * sb_off_pts, width_pts)
    if noise:
        y = y + np.random.default_rng(seed).normal(0.0, noise * A, N)
    return y


def _true_slope_per_sample(A, width_pts):
    # A u / (1 + u^2), u = 2 (k - x0) / w  ->  d/dk at x0 = 2 A / w
    return 2.0 * A / width_pts


def test_binned_dispersion_is_unit_peak_to_peak_shape():
    k = np.linspace(-200, 200, 40001)
    y = _binned_dispersion(k, 0.0, 40.0)
    # Narrow bins on a wide feature reduce to u / (1 + u^2): extrema +-1/2 at +-w/2.
    assert y.max() == pytest.approx(0.5, rel=1e-3)
    assert k[np.argmax(y)] == pytest.approx(20.0, abs=0.05)


@pytest.mark.parametrize("width_pts", [6.0, 8.0, 12.0, 20.0])
def test_dispersion_fit_recovers_the_slope_at_lab_resolutions(width_pts):
    y = _pdh_trace(width_pts, noise=0.02)
    fit = _fit_carrier_dispersion(y, 1024.3, width_pts, slope_rising=True)
    assert fit is not None
    assert fit.slope_per_sample == pytest.approx(
        _true_slope_per_sample(0.01, width_pts), rel=0.08
    )
    assert fit.width_samples == pytest.approx(width_pts, rel=0.1)
    assert fit.residual_fraction < 0.05


@pytest.mark.parametrize("width_pts", [6.0, 8.0, 12.0])
def test_new_estimate_beats_the_old_line_fit(width_pts):
    """The regression this fixes: the line fit with a volts-set window reads low."""
    y = _pdh_trace(width_pts, noise=0.02)
    amp = 0.13
    vps = 2 * amp / (N - 1)
    true = _true_slope_per_sample(0.01, width_pts) / vps
    smoothed = _moving_average(y, 5)
    half_range_pts = 19  # CL1-like: half_range_sweep_v wider than the carrier
    old = _crossing_slope_v_per_v(smoothed, 1024.3, half_range_pts, amp)
    new, method, _ = _carrier_slope_v_per_v(
        error_raw=y,
        error_smoothed=smoothed,
        crossing_idx_float=1024.3,
        slope_rising=True,
        half_range_pts=half_range_pts,
        sweep_amplitude_v=amp,
        sideband_offset_pts=600.0,
    )
    assert method == "dispersion_fit"
    assert new == pytest.approx(true, rel=0.08)
    assert abs(old) < 0.75 * true


def test_wrong_slope_sign_is_not_accepted():
    y = _pdh_trace(10.0)
    assert _fit_carrier_dispersion(y, 1024.3, 10.0, slope_rising=False) is None


def test_non_dispersive_shape_falls_back_to_the_line_fit():
    # A step is not a carrier: the fit residual rejects it; the old fit is kept.
    y = np.where(np.arange(N) > 1024, 0.01, -0.01).astype(float)
    smoothed = _moving_average(y, 5)
    slope, method, fit = _carrier_slope_v_per_v(
        error_raw=y,
        error_smoothed=smoothed,
        crossing_idx_float=1024.5,
        slope_rising=True,
        half_range_pts=4,
        sweep_amplitude_v=0.1,
    )
    assert fit is None
    assert method == "linear_fit"
    assert slope is not None


def test_fit_window_stays_clear_of_close_sidebands():
    # Sidebands only 30 samples away: the window is capped at 0.45 x that.
    y = _pdh_trace(8.0, sb_off_pts=30.0)
    fit = _fit_carrier_dispersion(
        y, 1024.3, 8.0, max_half_window_pts=0.45 * 30.0, slope_rising=True
    )
    assert fit is not None
    assert fit.n_samples <= 30  # +-13.5 samples around the crossing
    assert fit.slope_per_sample == pytest.approx(_true_slope_per_sample(0.01, 8.0), rel=0.15)


def test_find_auto_lock_target_reports_fitted_slope_and_method():
    width_pts, sb_off_pts, amp = 10.0, 300.0, 0.1
    y = _pdh_trace(width_pts, sb_off_pts=sb_off_pts, noise=0.01)
    mod_hz = 15e6
    vps = 2 * amp / (N - 1)
    hz_per_v = mod_hz / (sb_off_pts * vps)
    settings = AutoLockScanSettings(
        signal_type="pdh",
        half_range_sweep_v=12 * vps,
        error_min=0.005,
        symmetry_min=0.3,
        min_amplitude=0.001,
        min_signal_scan_fraction=0.0,
    )
    result = find_auto_lock_target(
        error_trace_v=y,
        monitor_trace_v=None,
        sweep_center_v=0.0,
        sweep_amplitude_v=amp,
        settings=settings,
        preferred_slope_rising=True,
        modulation_frequency_hz=mod_hz,
    )
    true_v_per_mhz = _true_slope_per_sample(0.01, width_pts) / vps / hz_per_v * 1e6
    assert result.discriminator_slope_method == "dispersion_fit"
    assert result.carrier_width_samples == pytest.approx(width_pts, rel=0.1)
    assert result.discriminator_slope_v_per_mhz == pytest.approx(true_v_per_mhz, rel=0.08)
    d = result.to_dict()
    assert d["discriminator_slope_method"] == "dispersion_fit"

