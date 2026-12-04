"""The backfill of version-1 lock records with the carrier-fit slope."""
import importlib.util
from pathlib import Path

import pytest

from test_carrier_slope import N, _pdh_trace, _true_slope_per_sample

_SPEC = importlib.util.spec_from_file_location(
    "backfill_carrier_slope",
    Path(__file__).resolve().parents[1] / "scripts" / "backfill_carrier_slope.py",
)
backfill = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backfill)


def _record(width_pts=10.0, *, version=1, status="ok", amp=0.1, sb_off_pts=300.0):
    vps = 2 * amp / (N - 1)
    hz_per_v = 15e6 / (sb_off_pts * vps)
    return {
        "lock_acquisition_id": "00000000-0000-0000-0000-000000000001",
        "attempt_started_at": 1.8e9,
        "laser_name": "test",
        "sweep_amplitude_v": amp,
        "trace_y": list(_pdh_trace(width_pts, sb_off_pts=sb_off_pts, noise=0.01)),
        "characterization": {
            "version": version,
            "status": status,
            "zero_crossing_index": 1024.3,
            "target_slope_rising": True,
            "slope_error_v_per_sweep_v": 0.5,
            "discriminator_slope_v_per_mhz": 0.001,
            "frequency_calibration": {
                "hz_per_sweep_v": hz_per_v,
                "sideband_offset_sweep_v": sb_off_pts * vps,
            },
            "notes": [],
        },
    }, vps, hz_per_v


def test_a_version_1_record_gets_the_fitted_slope_and_keeps_the_old_one():
    record, vps, hz_per_v = _record()
    new, outcome = backfill.recompute(record)
    assert outcome == "upgraded"
    true = _true_slope_per_sample(0.01, 10.0) / vps
    assert new["slope_error_v_per_sweep_v"] == pytest.approx(true, rel=0.08)
    assert new["discriminator_slope_v_per_mhz"] == pytest.approx(
        true / hz_per_v * 1e6, rel=0.08
    )
    assert new["version"] == 2 and new["slope_method"] == "dispersion_fit"
    assert new["backfill"]["previous"]["discriminator_slope_v_per_mhz"] == 0.001
    # The stored record itself is not modified.
    assert record["characterization"]["version"] == 1


def test_an_under_resolved_carrier_is_flagged():
    record, *_ = _record(width_pts=4.5)
    new, outcome = backfill.recompute(record)
    if outcome == "upgraded":
        assert "carrier_under_resolved" in new["notes"]


@pytest.mark.parametrize(
    "kwargs, outcome",
    [({"version": 2}, "version_2"), ({"status": "no_feature_detected"}, "status_no_feature_detected")],
)
def test_other_records_are_left_alone(kwargs, outcome):
    record, *_ = _record(**kwargs)
    assert backfill.recompute(record) == (None, outcome)


def test_a_record_whose_carrier_does_not_fit_is_left_alone():
    record, *_ = _record()
    record["trace_y"] = [0.01 if k > 1024 else -0.01 for k in range(N)]
    assert backfill.recompute(record) == (None, "fit_rejected")
