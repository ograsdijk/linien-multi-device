"""failure_kind: one short code per failed lock attempt."""
import pytest

from app.lock_acquisition import LockAcquisition
from app.lock_failure import FAILURE_KINDS, classify_failure
from app.lock_refinement import _TrackingIdentityChanged

# The failure messages in the lab database (2026-11-21 to 2026-12-04).
LAB_FAILURES = [
    (
        "detection",
        None,
        "No extrema pair with robust signal-to-noise was found for tracking.",
        "no_crossing",
    ),
    (
        "refinement",
        "identity",
        "Trajectory-aware auto-lock refinement failed: The two final detections were "
        "552.606 mV apart, past the 9.277 mV neighbour bound: they are not the same "
        "crossing. (scan geometry restored).",
        "identity_changed",
    ),
    (
        "refinement",
        "position",
        "Trajectory-aware auto-lock refinement failed: No lockable signal: trace "
        "peak-to-peak is below min_amplitude (0.0018 < 0.0061). (scan geometry restored).",
        "no_signal",
    ),
    (
        "refinement",
        "position",
        "Trajectory-aware auto-lock refinement failed: No valid crossing passed the "
        "configured thresholds. (scan geometry restored).",
        "no_crossing",
    ),
]


@pytest.mark.parametrize("stage, refinement_kind, reason, expected", LAB_FAILURES)
def test_the_lab_failures_get_their_kind(stage, refinement_kind, reason, expected):
    refinement = {"failure_kind": refinement_kind} if refinement_kind else None
    assert classify_failure(stage=stage, reason=reason, refinement=refinement) == expected


@pytest.mark.parametrize(
    "reason, expected",
    [
        (
            "No valid crossing passed thresholds for the current target slope. "
            "Try toggling Target slope",
            "wrong_slope",
        ),
        (
            "No valid crossing passed thresholds because the monitor level did not "
            "meet monitor_threshold.",
            "monitor_rejected",
        ),
        ("The feature is drifting at 1.20 mV/s (0.5 mV between ...)", "drifting"),
        (
            "The two final detections were 3.100 mV apart, outside the 2.000 mV "
            "acceptance window",
            "drifting",
        ),
        ("The scan width did not change: 0.1000 V was asked to narrow", "geometry_not_applied"),
        ("Sweep center moved between the two final detections: 0.1 V then 0.2 V.", "geometry_not_applied"),
        ("No fresh sweep arrived after changing scan geometry.", "no_trace"),
        ("Device not connected", "disconnected"),
        ("No lockable scan after 12 trajectory refinement stages.", "no_crossing"),
    ],
)
def test_the_other_messages_get_their_kind(reason, expected):
    assert classify_failure(stage="refinement", reason=reason) == expected


def test_the_exception_type_decides_an_identity_change():
    inner = _TrackingIdentityChanged("Tracking candidate changed discriminator slope identity.")
    try:
        try:
            raise inner
        except _TrackingIdentityChanged as exc:
            raise RuntimeError("refinement failed") from exc
    except RuntimeError as outer:
        assert classify_failure(stage="refinement", reason=str(outer), exc=outer) == (
            "identity_changed"
        )


def test_unmatched_failures_fall_back_on_their_stage():
    assert classify_failure(stage="refinement", reason="planner refused: x") == "refinement_refused"
    assert classify_failure(stage="lock_command", reason="boom") == "lock_rejected"
    assert classify_failure(stage="detection", reason="boom") == "other"
    assert classify_failure(stage=None, reason=None, lock_command_status="rejected") == (
        "lock_rejected"
    )


def test_an_attempt_that_did_not_fail_has_no_kind():
    assert classify_failure(stage=None, reason=None) is None


def test_every_kind_returned_is_documented():
    for _stage, _kind, reason, expected in LAB_FAILURES:
        assert expected in FAILURE_KINDS
    assert "other" in FAILURE_KINDS


def test_a_failed_acquisition_records_its_kind():
    acquisition = LockAcquisition(device_key="k", laser_name="L", lock_source="auto_lock_scan")
    acquisition.stage = "detection"
    acquisition.fail(ValueError("No valid crossing passed the configured thresholds."))
    assert acquisition.failure_kind == "no_crossing"
    assert acquisition.resolved_failure_kind() == "no_crossing"


def test_a_rejected_lock_command_without_an_exception_is_classified():
    acquisition = LockAcquisition(device_key="k", laser_name="L", lock_source="manual_lock")
    acquisition.mark_lock_command(False)
    assert acquisition.resolved_failure_kind() == "lock_rejected"
