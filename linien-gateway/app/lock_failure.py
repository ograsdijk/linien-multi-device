"""A short, stable code for why a lock-acquisition attempt failed.

``failure_reason`` keeps the full message, with its numbers, for a person to
read. ``failure_kind`` is the category to count and filter on. The messages
come from many places (auto_lock_scan, lock_refinement, the staged walk in
session.py), so they are mapped here, in one table, rather than at each raise:
a new message that matches nothing comes out as ``"other"``, which the tests
and the records make visible.

The same function classifies a live failure (with its exception) and a stored
row (with only its text), so old records can be filled in on a schema upgrade.
"""

from __future__ import annotations

from typing import Any, Mapping

from .lock_refinement import _TrackingIdentityChanged

# Every kind this module can return, for documentation and tests.
FAILURE_KINDS = (
    "no_trace",  # no usable sweep to analyse (none arrived, too short, missing)
    "no_signal",  # a sweep, but nothing above the noise / min_amplitude
    "no_crossing",  # a signal, but no crossing passed the detector's thresholds
    "wrong_slope",  # crossings exist, none with the configured target slope
    "monitor_rejected",  # the monitor level ruled the candidates out
    "identity_changed",  # refinement ended on a different feature than it started on
    "drifting",  # the feature would not hold still long enough to lock on
    "geometry_not_applied",  # the board did not take the commanded sweep geometry
    "refinement_refused",  # the refinement planner could not find a safe next step
    "lock_rejected",  # the lock command itself was refused
    "disconnected",  # the device went away during the attempt
    "other",
)

# (substring of the message, kind), first match wins. Order matters where one
# message contains another's text: the more specific entries come first.
_MESSAGE_KINDS: tuple[tuple[str, str], ...] = (
    ("device not connected", "disconnected"),
    ("connection closed", "disconnected"),
    ("connection reset", "disconnected"),
    ("connection lost", "disconnected"),
    ("lost connection", "disconnected"),
    ("for the current target slope", "wrong_slope"),
    ("monitor level did not meet", "monitor_rejected"),
    ("rejected by the monitor", "monitor_rejected"),
    ("monitor contrast", "monitor_rejected"),
    ("no lockable signal", "no_signal"),
    ("no signal detected", "no_signal"),
    ("no valid crossing", "no_crossing"),
    ("no valid zero-crossing", "no_crossing"),
    ("no zero-crossing", "no_crossing"),
    ("no usable dispersive crossing", "no_crossing"),
    ("no plausible coarse candidate", "no_crossing"),
    ("no extrema pair", "no_crossing"),
    ("no trackable extrema pair", "no_crossing"),
    ("no lockable scan after", "no_crossing"),
    ("not the same crossing", "identity_changed"),
    ("identity", "identity_changed"),
    ("is drifting at", "drifting"),
    ("final detections were", "drifting"),
    ("scan width did not change", "geometry_not_applied"),
    ("moved between the two final detections", "geometry_not_applied"),
    ("acquisition pause was not acknowledged", "geometry_not_applied"),
    ("another sweep-center move", "geometry_not_applied"),
    ("no fresh sweep", "no_trace"),
    ("no unlocked trace", "no_trace"),
    ("no error trace", "no_trace"),
    ("trace is too short", "no_trace"),
)


def _exception_chain(exc: BaseException | None) -> list[BaseException]:
    chain: list[BaseException] = []
    while exc is not None and exc not in chain and len(chain) < 8:
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    return chain


def classify_failure(
    *,
    stage: str | None,
    reason: str | None,
    exc: BaseException | None = None,
    refinement: Mapping[str, Any] | None = None,
    lock_command_status: str | None = None,
) -> str | None:
    """The ``failure_kind`` of one attempt, or None when it did not fail."""
    if reason is None and exc is None and lock_command_status != "rejected":
        return None
    # The refinement walk's own verdict on a changed feature is authoritative.
    if any(isinstance(item, _TrackingIdentityChanged) for item in _exception_chain(exc)):
        return "identity_changed"
    if isinstance(refinement, Mapping) and refinement.get("failure_kind") == "identity":
        return "identity_changed"

    text = " ".join(
        str(item) for item in [reason, *_exception_chain(exc)] if item is not None
    ).lower()
    for needle, kind in _MESSAGE_KINDS:
        if needle in text:
            return kind
    if stage == "lock_command" or lock_command_status == "rejected":
        return "lock_rejected"
    if stage == "trace_capture":
        return "no_trace"
    if stage == "refinement":
        return "refinement_refused"
    return "other"
