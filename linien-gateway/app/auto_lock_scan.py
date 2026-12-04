"""Auto-lock target detection and calibration.

Units
-----
Amplitude thresholds and measured excursions are in **plot units** — the same fixed
display scale the plot uses (the caller divides the error/monitor traces by ADC_SCALE,
= ``plot_processing.V``, before calling in), so a threshold reads the same as the plotted
y-axis (≈ ±1 full scale). This is a fixed scale, NOT per-trace normalization. Only sweep-axis
quantities use sweep volts: ``half_range_sweep_v`` is a window width on the sweep voltage (x)
axis, and ``target_voltage`` / ``sweep_*_v`` / ``sideband_offset_v`` are sweep volts.
``symmetry_min`` is a dimensionless ratio; ``hz_per_v`` is Hz per sweep volt.

Defaults for the amplitude thresholds are reasonable starting points; per-device
**calibration** (``calibrate_auto_lock_settings``) measures a known-good trace and sets the
real values.

The error signal is a (possibly PDH) dispersive signal: a central carrier zero-crossing with
two lobes, and — in PDH mode — two opposite-slope sideband crossings at ±Ω (the modulation
frequency). The monitor, when present, is a photodiode level (transmission peak or reflection
dip) that confirms the lock sits on the right feature.
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np

# Weight of the monitor level in the candidate score (a strong tie-breaker among
# crossings that already pass the gates). Internal; not a user setting.
_MONITOR_SCORE_WEIGHT = 0.5

# A real +/-Omega pair straddles the carrier symmetrically: both offsets are the
# same physical modulation frequency seen through the same tuning coefficient.
# Anything measurably lopsided is not a sideband pair -- it is the carrier paired
# with a neighbouring feature's crossing, which reports a spacing that is simply
# wrong rather than absent. Internal; not a user setting.
_SIDEBAND_SYMMETRY_TOLERANCE = 0.35


def _symmetric_sideband_offset(
    left_offset: float | None, right_offset: float | None
) -> float | None:
    """Mean of a candidate +/-Omega pair, or None if it is not a pair.

    Both detectors measure the same physical quantity and must apply the same
    test: a spacing asserted from one side alone cannot be checked, and a
    lopsided pair means one of the two crossings belongs to something else.
    Returning None is safe everywhere -- every consumer of `sideband_offset_v`
    already handles an unresolved spacing, and an unresolved spacing is far
    less damaging than a confident wrong one, which silently rescales the scan
    width test, the centre-step allowance and the tracking identity.
    """
    if left_offset is None or right_offset is None:
        return None
    if left_offset <= 0.0 or right_offset <= 0.0:
        return None
    widest = max(left_offset, right_offset)
    if abs(left_offset - right_offset) > _SIDEBAND_SYMMETRY_TOLERANCE * widest:
        return None
    return (left_offset + right_offset) / 2.0



@dataclass
class AutoLockScanSettings:
    # Qualitative — set by the user per device:
    signal_type: str = "pdh"  # "pdh" (carrier + ±Ω sidebands) | "dispersive"
    allow_single_side: bool = False
    use_monitor: bool = False
    monitor_mode: str = "locked_above"  # "locked_above" (PD peak) | "locked_below" (PD dip)
    # Quantitative — calibration learns these (defaults are rough placeholders):
    half_range_sweep_v: float = 0.08  # lobe-measurement window half-width, sweep volts (x)
    error_min: float = 0.08  # min feature peak-to-peak, plot units (fraction of full scale)
    symmetry_min: float = 0.2  # min weaker/stronger lobe ratio (dimensionless)
    single_error_min: float = 0.1  # min stronger single lobe, plot units
    min_amplitude: float = 0.01  # whole-trace dead-signal floor, plot units
    smooth_window_pts: int = 5
    monitor_threshold: float = 0.1  # monitor (PD) level at the lock point, plot units (+)
    # Smallest share of the scan span the whole error signal (sideband to
    # sideband, 2x sideband_offset_v) may occupy before the scan counts as too
    # wide to lock from. NOT about resolving the feature: on a hysteretic
    # actuator the centre move that puts the laser on the target is one large
    # jump, and its error grows with its length, so a feature that is a speck
    # on a wide scan is reached by a leap that lands on the wrong one. Narrowing
    # around it first turns that leap into a staircase. 0 disables the test.
    #
    # The value is the reciprocal of twice the worst-case move: the target can
    # sit a half-span from the centre, so a signal occupying fraction f of the
    # span is at most 1/(2f) signal widths away. 1/6 therefore means "never
    # command a move longer than three signal widths", and each individual step
    # is separately bounded to max_center_step_signal_widths, so that distance is
    # covered in at least three bounded steps rather than one leap. The earlier
    # 1/4 (two widths) made a laser with a 68 mV error signal narrow to +/-0.136 V
    # before it would lock, well past the +/-0.2 V an operator locks it by hand.
    min_signal_scan_fraction: float = 1.0 / 6.0
    # Largest centre step a refinement stage may take, in whole error-signal
    # widths (sideband to sideband). The scan width is an operator setting and
    # says nothing about whether a step is safe; what matters is the distance to
    # the NEXT feature, which for PDH is the sideband spacing. One signal width
    # is two sideband spacings, so the default keeps a step from vaulting over a
    # neighbour while still crossing a wide scan in a handful of stages. Ignored
    # when no sideband spacing has been measured.
    max_center_step_signal_widths: float = 1.0
    # Signed piezo-hysteresis model, per device. After a scan-geometry change a
    # feature's apparent position in sweep volts shifts by
    #
    #     -hysteresis_per_volt_lower * dL,   dL = change in the LOWER scan
    #                                             endpoint (centre - amplitude)
    #
    # Measured on two DFB seed lasers at 0.083-0.086 (residual sigma 3-6 mV),
    # symmetric for narrowing and widening, ~98% present in the first frame;
    # upper-endpoint changes barely matter. The refinement planner pre-compensates
    # the centre it commands with it and the identity check refuses a candidate
    # that is not within tolerance of the predicted position. 0 disables the
    # compensation (the tolerance window still applies around "no shift").
    hysteresis_per_volt_lower: float = 0.085
    # Prediction tolerance is `tolerance_per_volt * |dL| + floor_v`: the model
    # error grows with how far the lower endpoint moved, on top of a constant
    # detector/noise floor. Must stay well under the sideband spacing (20-60 mV
    # on these devices), because a slip onto an adjacent crossing is the failure
    # this window exists to refuse.
    # The 15 mV floor is sized from recorded autolock walks (multi-second stages on a
    # drifting laser: ~7 mV rms of non-slip residual), where 5 mV refused 25 of 65
    # genuine stages; it still refuses every recorded slip (>= 21.7 mV). A quiet
    # laser can run lower.
    hysteresis_tolerance_per_volt: float = 0.015
    hysteresis_floor_v: float = 0.015
    # Ceiling on the EXTRA window a staged step/lock caller may ask for
    # (`selected.extra_tolerance_v`: e.g. laser drift between frames) when no
    # sideband spacing is known to cap it by instead. With a known spacing the
    # window is capped at 0.8 * spacing, so this does not apply.
    hysteresis_max_extra_tolerance_v: float = 0.03

    def __post_init__(self) -> None:
        # Same bounds as the pydantic schema, so a mapping that bypasses the HTTP
        # boundary cannot feed the planner a nonsensical model. 0.5 is a sanity
        # bound, an order of magnitude above anything measured.
        for name, upper in (
            ("hysteresis_per_volt_lower", 0.5),
            ("hysteresis_tolerance_per_volt", None),
            ("hysteresis_floor_v", None),
            ("hysteresis_max_extra_tolerance_v", None),
        ):
            value = float(getattr(self, name))
            if not math.isfinite(value) or value < 0.0 or (
                upper is not None and value > upper
            ):
                bound = f"between 0 and {upper}" if upper is not None else ">= 0"
                raise ValueError(f"{name} must be finite and {bound}, got {value!r}.")

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any] | None) -> "AutoLockScanSettings":
        if payload is None:
            return cls()
        defaults = cls()
        values: dict[str, Any] = {}
        for name in defaults.__dataclass_fields__.keys():
            values[name] = payload[name] if name in payload else getattr(defaults, name)
        return cls(**values)



def _spacing_is_measurable(
    settings: "AutoLockScanSettings", n_points: int, sweep_amplitude_v: float
) -> bool:
    """Can a sideband spacing be measured on a scan this coarse at all?

    Both detectors smooth with a boxcar `smooth_window_pts` wide before looking
    for crossings. A feature narrower than that window does not survive it, and
    the crossings whose separation is the spacing are then placed by the
    smoother rather than by the signal. On a field scan at +/-0.8 V the
    calibrated feature was 2.3 samples per half-width -- 4.5 samples end to end,
    against a 5-sample window -- and the two detectors duly returned spacings a
    factor of two apart, one having paired carrier-to-sideband and the other
    sideband-to-sideband. Neither was a measurement.

    Reporting None is the honest answer and a safe one: the spacing gates only
    the scan-width test, the refinement centre-step allowance and the tracking
    identity, and every one of them already handles an unresolved spacing. The
    refinement goal is driven by feature resolution, so the walk still narrows
    -- and once it has narrowed enough to resolve the feature, the spacing
    becomes measurable on its own merits.
    """
    if float(settings.half_range_sweep_v) <= 0.0:
        # Uncalibrated: there is no feature width to compare a scan against, so
        # this test has no opinion. `_half_range_to_points` would floor to two
        # samples and make every scan look unresolvable, which would send an
        # uncalibrated device into the refinement walk instead of to the
        # explicit "calibrate first" refusal that exists for it.
        return True
    feature_pts = 2.0 * _half_range_to_points(
        settings.half_range_sweep_v, n_points, sweep_amplitude_v
    )
    return feature_pts >= max(1, int(settings.smooth_window_pts))


def feature_resolution_samples(
    settings: AutoLockScanSettings, n_points: int, sweep_amplitude_v: float
) -> float:
    """Calibrated feature half-width expressed in samples of this sweep.

    This is deliberately based on the calibrated physical width, rather than a
    magic sweep-voltage threshold: a broad discriminator can be safely found on
    a wide sweep while a narrow one cannot.
    """
    span_v = 2.0 * abs(float(sweep_amplitude_v))
    if n_points < 2 or span_v <= 1e-12:
        return 0.0
    return float(settings.half_range_sweep_v) * (n_points - 1) / span_v


def scan_too_wide_to_lock(
    settings: AutoLockScanSettings,
    sweep_amplitude_v: float,
    sideband_offset_v: float | None,
    *,
    trace_points: int | None = None,
) -> bool:
    """Is the scan so wide that the centre move to the target is a leap?

    Measured sideband to sideband -- the full width of the PDH error signal as
    it appears on the plot, ``2 x sideband_offset_v`` -- against the scan span.
    That ratio, not a sample count, is what bounds the commanded centre move:
    the target can sit up to a half-span away, so a signal occupying a quarter
    of the scan means a move of at most about two signal widths.

    The test needs a measured sideband spacing and does not apply without one --
    a dispersive signal has no sidebands, and a PDH scan that did not resolve
    ±Ω has not measured the width this rule is about. Treating an unmeasured
    spacing as "too wide" would narrow every such scan, including ones that lock
    perfectly well.
    """
    fraction = float(settings.min_signal_scan_fraction)
    if fraction <= 0.0:
        return False
    if str(settings.signal_type) != "pdh":
        return False
    span_v = 2.0 * abs(float(sweep_amplitude_v))
    if span_v <= 1e-12:
        return False
    if sideband_offset_v is None:
        # Two different silences. A scan that simply resolved no sideband may
        # still lock perfectly well, and narrowing every such scan would be
        # wrong. But a scan too coarse to resolve the feature at all could not
        # have measured a spacing whatever the signal did -- that silence is
        # itself the answer, and the widest scans in a 119-scan run are exactly
        # where a spacing is withheld while the strict detector still succeeds.
        # Without this the walk would stop there and try to lock from a scan
        # carrying five samples of feature.
        return trace_points is not None and not _spacing_is_measurable(
            settings, int(trace_points), sweep_amplitude_v
        )
    signal_width_v = 2.0 * abs(float(sideband_offset_v))
    return signal_width_v < fraction * span_v


def max_lockable_amplitude_v(
    settings: AutoLockScanSettings, sideband_offset_v: float | None
) -> float | None:
    """Widest half-span satisfying :func:`scan_too_wide_to_lock`, or None."""
    fraction = float(settings.min_signal_scan_fraction)
    if fraction <= 0.0 or sideband_offset_v is None:
        return None
    return abs(float(sideband_offset_v)) / fraction


@dataclass
class AutoLockScanResult:
    target_index: int
    target_voltage: float
    target_slope_rising: bool
    score: float
    left_excursion: float
    right_excursion: float
    pair_excursion: float
    symmetry: float
    monitor_level: float | None
    hz_per_v: float | None
    sideband_offset_v: float | None
    # PDH discriminator slope at the carrier zero-crossing, in error plot-units
    # (ADC-full-scale, 8192 cts = 1) per MHz. Combines the error-curve steepness
    # on the sweep axis with the sideband-derived hz_per_v. None unless PDH with a
    # known modulation frequency and a resolvable slope. An in-loop frequency
    # error is then error_std_v / discriminator_slope_v_per_mhz [MHz].
    discriminator_slope_v_per_mhz: float | None = None
    # Deterministic feature-strength metric for comparing optical-order content
    # across candidates: PDH lobe peak-to-peak -- the sum of the two
    # opposite-sign lobe excursions around the crossing (same +/-half_range_pts
    # window the crossing/threshold logic uses), measured on the UNSMOOTHED
    # trace, in plot units. Deliberately independent of `score`: score also
    # folds in the weaker-lobe bonus and (when enabled) the monitor-contrast
    # tie-breaker, so two candidates of identical physical strength but
    # different monitor contrast score differently while reporting the same
    # feature_amplitude. See `_finalize_candidate`.
    feature_amplitude: float = 0.0
    # Carrier -> sideband spacing in samples (N_SB), independent of whether a
    # modulation frequency is known (unlike sideband_offset_v/hz_per_v, which
    # need it to convert to volts/Hz). None when unresolved -- see
    # `_sideband_offset_pts`.
    sideband_offset_samples: float | None = None
    # Monitor dip/peak depth vs the robust off-resonance baseline at this
    # crossing, in plot units. None when no monitor trace exists. Reported
    # whether or not `use_monitor` gating is enabled, so a diagnostic caller
    # sees the raw monitor behaviour at every candidate.
    monitor_contrast: float | None = None
    # Sub-sample (linearly interpolated) crossing position, in samples --
    # `target_index` rounded to the nearest sample.
    crossing_index: float = 0.0
    # How discriminator_slope_v_per_mhz was measured: "dispersion_fit"
    # (dispersive-Lorentzian fit to the raw carrier) or "linear_fit" (the
    # straight-line fallback, biased low); None when there is no slope.
    discriminator_slope_method: str | None = None
    # Fitted lobe-peak separation of the carrier in samples (dispersion_fit
    # only): how well the scan resolved it. A few samples is marginal.
    carrier_width_samples: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_index": self.target_index,
            "target_voltage": self.target_voltage,
            "target_slope_rising": self.target_slope_rising,
            "score": self.score,
            "left_excursion": self.left_excursion,
            "right_excursion": self.right_excursion,
            "pair_excursion": self.pair_excursion,
            "symmetry": self.symmetry,
            "monitor_level": self.monitor_level,
            "hz_per_v": self.hz_per_v,
            "sideband_offset_v": self.sideband_offset_v,
            "discriminator_slope_v_per_mhz": self.discriminator_slope_v_per_mhz,
            "feature_amplitude": self.feature_amplitude,
            "sideband_offset_samples": self.sideband_offset_samples,
            "monitor_contrast": self.monitor_contrast,
            "crossing_index": self.crossing_index,
            "discriminator_slope_method": self.discriminator_slope_method,
            "carrier_width_samples": self.carrier_width_samples,
        }


@dataclass
class CoarseAutoLockCandidate:
    """Tracking-only candidate; never sufficient to start a lock."""

    result: AutoLockScanResult
    metrics: dict[str, Any]


def _robust_noise(values: np.ndarray) -> float:
    """Robust point-to-point noise floor, insensitive to the PDH lobes."""
    diff = np.diff(values)
    if len(diff) < 2:
        return 1e-9
    mad = 1.4826 * float(np.median(np.abs(diff - np.median(diff))))
    # Quantised ADC traces often have a zero MAD because most adjacent values
    # repeat. Use the typical non-zero code step as the resolution floor rather
    # than reporting an artificial multi-million SNR.
    nonzero = np.abs(diff[np.abs(diff) > 0.0])
    quantization = float(np.median(nonzero)) if len(nonzero) else 1e-9
    return max(1e-9, mad, quantization)


def _gather_coarse_auto_lock_options(
    *,
    error_trace_v: np.ndarray,
    monitor_trace_v: np.ndarray | None,
    sweep_amplitude_v: float,
    settings: AutoLockScanSettings,
    preferred_slope_rising: bool | None,
) -> tuple[
    list[tuple[float, int, float, float, float, int, float | None, float | None]],
    np.ndarray,
    int,
    float,
]:
    """Shared candidate-gathering core of the coarse ("tracking-only") detector.

    Returns every accepted ``(score, crossing, left, right, pair, width,
    sideband_pts, monitor_level)`` option -- unsorted, and possibly containing
    the same physical crossing more than once (found at more than one
    smoothing scale) -- plus the raw (unsmoothed) trace, its length, and the
    robust noise floor, which both `find_coarse_auto_lock_target` and
    `find_coarse_auto_lock_candidates` need to finish building an
    `AutoLockScanResult`. Raises the same ``ValueError`` as
    `find_coarse_auto_lock_target` has always raised when nothing is accepted.
    """
    raw = _sanitize_trace(np.asarray(error_trace_v, dtype=float))
    n = len(raw)
    if n < 16:
        raise ValueError("Trace is too short for coarse auto-lock tracking.")
    noise = _robust_noise(raw)
    # The monitor discriminates crossings the error signal alone cannot tell
    # apart, so tracking has to honour it too: a walk that steers onto the wrong
    # crossing spends its whole stage budget before the strict detector at the
    # end rejects it. Same baseline/contrast test the strict detector applies,
    # and gated on the same calibrated use_monitor.
    monitor = (
        _sanitize_trace(np.asarray(monitor_trace_v, dtype=float))
        if monitor_trace_v is not None
        else None
    )
    if monitor is not None and len(monitor) != n:
        monitor = None
    use_monitor = bool(settings.use_monitor) and monitor is not None
    monitor_baseline = _monitor_baseline(monitor) if monitor is not None else None
    locked_above = str(settings.monitor_mode) != "locked_below"
    half_pts = _half_range_to_points(settings.half_range_sweep_v, n, sweep_amplitude_v)
    max_gap = max(3, min(n // 4, half_pts * 6))
    slope = bool(preferred_slope_rising) if preferred_slope_rising is not None else True
    options: list[tuple[float, int, float, float, float, int, float | None, float | None]] = []
    # (score, crossing index, left, right, pair, smoothing width, sideband pts,
    #  monitor level)
    monitor_rejects = 0

    exclusion = max(3, half_pts)

    def _opposite_slope_crossings(signal: np.ndarray) -> np.ndarray:
        """Sorted sideband crossing indices usable by `_two_sided_sidebands`.

        Whether a crossing qualifies (in bounds, slope opposite the carrier's)
        does not depend on which carrier it is paired with, so it is decided
        once per smoothing width rather than once per candidate pair.
        """
        if str(settings.signal_type) != "pdh":
            return np.empty(0, dtype=int)
        kept = []
        for idx in _extract_crossing_candidates(signal):
            if idx <= 3 or idx >= n - 4:
                continue
            # _extract_crossing_candidates returns whichever endpoint is nearer
            # zero, so its index is not guaranteed to be the right endpoint of
            # the sign-change bracket. A local central slope is orientation-safe.
            rising = float(signal[idx + 1] - signal[idx - 1]) > 0.0
            if rising != slope:
                kept.append(int(idx))
        return np.unique(np.asarray(kept, dtype=int))

    def _two_sided_sidebands(opposite: np.ndarray, crossing: int) -> float | None:
        # Nearest qualifying crossing on each side, at least `exclusion` away.
        left_pos = int(np.searchsorted(opposite, crossing - exclusion, side="right")) - 1
        right_pos = int(np.searchsorted(opposite, crossing + exclusion, side="left"))
        if left_pos < 0 or right_pos >= len(opposite):
            return None
        return _symmetric_sideband_offset(
            float(crossing - int(opposite[left_pos])),
            float(int(opposite[right_pos]) - crossing),
        )

    for width in (1, 3, 5):
        signal = _moving_average(raw, width)
        mins = [i for i in range(1, n - 1) if signal[i] <= signal[i - 1] and signal[i] < signal[i + 1]]
        maxs = [i for i in range(1, n - 1) if signal[i] >= signal[i - 1] and signal[i] > signal[i + 1]]
        lefts, rights = (mins, maxs) if slope else (maxs, mins)
        rights_arr = np.asarray(rights, dtype=int)
        opposite = _opposite_slope_crossings(signal)
        abs_signal = np.abs(signal)
        positions = np.arange(max_gap + 1)
        for left in lefts:
            # Every right extremum within max_gap after this left one.
            lo = int(np.searchsorted(rights_arr, left, side="right"))
            hi = int(np.searchsorted(rights_arr, left + max_gap, side="right"))
            if lo >= hi:
                continue
            pair_rights = rights_arr[lo:hi]
            # The crossing of [left, right] is the first minimum of |signal|
            # over that segment -- np.argmin's tie rule -- so one running
            # first-argmin from `left` serves every right at once.
            window = abs_signal[left : int(pair_rights[-1]) + 1]
            running_min = np.minimum.accumulate(window)
            improved = np.empty(len(window), dtype=bool)
            improved[0] = True
            improved[1:] = window[1:] < running_min[:-1]
            first_argmin = np.maximum.accumulate(
                np.where(improved, positions[: len(window)], 0)
            )
            crosses = left + first_argmin[pair_rights - left]
            left_exc = np.abs(signal[left] - signal[crosses])
            right_exc = np.abs(signal[pair_rights] - signal[crosses])
            pair = left_exc + right_exc
            symmetry = np.minimum(left_exc, right_exc) / np.maximum(
                np.maximum(left_exc, right_exc), 1e-12
            )
            snr = pair / noise
            # Prefer balanced high-SNR pairs; require both lobes to be real.
            # Checked before the sideband search, which is the costly part and
            # is wasted on the many pairs this rejects.
            for k in np.flatnonzero((snr >= 6.0) & (symmetry >= 0.12)):
                cross = int(crosses[k])
                contrast: float | None = None
                if monitor is not None and monitor_baseline is not None:
                    level = _monitor_on_resonance(
                        monitor, cross, half_pts, locked_above
                    )
                    if level is not None:
                        contrast = (
                            level - monitor_baseline
                            if locked_above
                            else monitor_baseline - level
                        )
                    if use_monitor:
                        # Wrong side of baseline: not this feature. The absolute
                        # monitor_threshold is deliberately NOT applied here --
                        # tracking has to survive a scan whose coarse window
                        # blurs the peak, and the strict detections that
                        # actually authorise the lock still enforce it.
                        if contrast is None or contrast <= 0.0:
                            monitor_rejects += 1
                            continue
                sidebands = (
                    _two_sided_sidebands(opposite, cross)
                    if str(settings.signal_type) == "pdh"
                    else None
                )
                # A resolvable ±Ω pair gets a preference, but wide scans can
                # genuinely under-resolve the sidebands. In that case the
                # carrier pair remains useful for tracking only; strict final
                # detection still has to establish the full PDH identity.
                sideband_bonus = 1.15 if sidebands is not None else 1.0
                pair_score = (
                    float(snr[k]) * (0.5 + 0.5 * float(symmetry[k])) * sideband_bonus
                )
                if use_monitor and contrast is not None:
                    # Same tie-breaker weight the strict detector uses, scaled
                    # by SNR because this score is in SNR units, not excursion.
                    pair_score *= 1.0 + _MONITOR_SCORE_WEIGHT * contrast
                options.append((
                    pair_score,
                    cross,
                    float(left_exc[k]),
                    float(right_exc[k]),
                    float(pair[k]),
                    width,
                    sidebands,
                    None if contrast is None else contrast + float(monitor_baseline),
                ))
    if not options:
        if monitor_rejects:
            raise ValueError(
                f"No trackable extrema pair: {monitor_rejects} candidate(s) were "
                "rejected by the monitor as being on the wrong side of its baseline."
            )
        raise ValueError("No extrema pair with robust signal-to-noise was found for tracking.")
    return options, raw, n, noise


def _coarse_candidate_from_option(
    option: tuple[float, int, float, float, float, int, float | None, float | None],
    *,
    raw: np.ndarray,
    n: int,
    noise: float,
    slope: bool,
    sweep_center_v: float,
    sweep_amplitude_v: float,
    settings: AutoLockScanSettings,
    modulation_frequency_hz: float | None,
) -> CoarseAutoLockCandidate:
    """Build one coarse `CoarseAutoLockCandidate` from a gathered option tuple.

    Shared by `find_coarse_auto_lock_target` (best-score only) and
    `find_coarse_auto_lock_candidates` (every accepted crossing), so the two
    can never disagree about a shared candidate's numbers.
    """
    (
        score, crossing, left_exc, right_exc, pair, width, sideband_pts, monitor_level
    ) = option
    sideband_offset_v: float | None = None
    hz_per_v: float | None = None
    if str(settings.signal_type) == "pdh" and _spacing_is_measurable(
        settings, n, sweep_amplitude_v
    ):
        if sideband_pts is not None:
            sideband_offset_v = float(sideband_pts) * (2.0 * abs(float(sweep_amplitude_v)) / (n - 1))
        if modulation_frequency_hz and sideband_offset_v is not None and sideband_offset_v > 1e-12:
            hz_per_v = float(modulation_frequency_hz) / sideband_offset_v
    target = AutoLockScanResult(
        target_index=int(crossing),
        target_voltage=_index_to_voltage(crossing, n, sweep_center_v, sweep_amplitude_v),
        target_slope_rising=slope,
        score=float(score),
        left_excursion=float(left_exc),
        right_excursion=float(right_exc),
        pair_excursion=float(pair),
        symmetry=float(min(left_exc, right_exc) / max(left_exc, right_exc, 1e-12)),
        monitor_level=monitor_level,
        hz_per_v=hz_per_v,
        sideband_offset_v=sideband_offset_v,
        # "Where computable" (spec C1/C2 parity): the coarse tracker already
        # measures the lobe pair excursion and an integer crossing sample, so
        # both are reported instead of left at their AutoLockScanResult
        # defaults. Not sub-sample (unlike the strict detector's
        # crossing_index): the coarse search is over discrete extrema, not an
        # interpolated zero crossing.
        feature_amplitude=float(pair),
        sideband_offset_samples=(
            float(sideband_pts) if sideband_pts is not None else None
        ),
        crossing_index=float(crossing),
    )
    return CoarseAutoLockCandidate(target, {
        "method": "multiscale_extrema_pair",
        "smooth_window_pts": width,
        "robust_noise": noise,
        "snr": pair / noise,
        "pair_excursion": pair,
        "symmetry": target.symmetry,
        "sideband_offset_v": sideband_offset_v,
        "sideband_evidence": "two_sided" if sideband_offset_v is not None else "unresolved",
    })


def find_coarse_auto_lock_candidates(
    *,
    error_trace_v: np.ndarray,
    monitor_trace_v: np.ndarray | None,
    sweep_center_v: float,
    sweep_amplitude_v: float,
    settings: AutoLockScanSettings,
    preferred_slope_rising: bool | None = None,
    modulation_frequency_hz: float | None = None,
) -> list[CoarseAutoLockCandidate]:
    """Every accepted coarse extrema-pair crossing, sorted by descending score.

    Unlike `find_coarse_auto_lock_target` (which only ever exposed the single
    best-score pair), this hands the staged auto-lock API every crossing the
    coarse tracker accepted, so a caller can choose a specific serrodyne order
    even when the strict detector currently rejects the frame. A crossing
    found at more than one smoothing scale (see the ``width in (1, 3, 5)``
    search) is de-duplicated to its single best-scoring scale -- the same
    scale `find_coarse_auto_lock_target` would have reported for it -- so the
    two detectors never disagree about a shared crossing's numbers.
    """
    options, raw, n, noise = _gather_coarse_auto_lock_options(
        error_trace_v=error_trace_v,
        monitor_trace_v=monitor_trace_v,
        sweep_amplitude_v=sweep_amplitude_v,
        settings=settings,
        preferred_slope_rising=preferred_slope_rising,
    )
    best_by_crossing: dict[int, tuple[float, int, float, float, float, int, float | None, float | None]] = {}
    for option in options:
        crossing = option[1]
        current = best_by_crossing.get(crossing)
        if current is None or option[0] > current[0]:
            best_by_crossing[crossing] = option
    # Stable sort: ties keep the order dict values were inserted in (first
    # time that crossing was seen), which is deterministic given `options`'
    # own deterministic generation order (width ascending, then position).
    ordered = sorted(best_by_crossing.values(), key=lambda item: -item[0])
    slope = bool(preferred_slope_rising) if preferred_slope_rising is not None else True
    return [
        _coarse_candidate_from_option(
            option,
            raw=raw,
            n=n,
            noise=noise,
            slope=slope,
            sweep_center_v=sweep_center_v,
            sweep_amplitude_v=sweep_amplitude_v,
            settings=settings,
            modulation_frequency_hz=modulation_frequency_hz,
        )
        for option in ordered
    ]


def suppress_duplicate_candidates(
    results: list[AutoLockScanResult], *, window_samples: float
) -> list[AutoLockScanResult]:
    """Greedy non-maximum suppression over score-sorted candidates.

    A candidate is dropped when a higher-scoring candidate of the SAME slope
    orientation lies within ``window_samples`` of it (crossing positions in
    samples): that is the same physical feature re-detected, not a second
    feature. Opposite-slope crossings (PDH sidebands) are never merged into a
    carrier. Input order is preserved for survivors, so ``results[0]`` -- the
    best-score candidate -- always survives.
    """
    kept: list[AutoLockScanResult] = []
    window = max(1.0, float(window_samples))
    for result in results:
        position = float(result.crossing_index)
        if any(
            other.target_slope_rising == result.target_slope_rising
            and abs(float(other.crossing_index) - position) < window
            for other in kept
        ):
            continue
        kept.append(result)
    return kept


def _local_slope_rising(trace: np.ndarray, index: int, half_width: int) -> bool | None:
    """Measured slope orientation of ``trace`` at ``index``: sign of the
    least-squares line over +/- ``half_width`` samples. None when flat."""
    lo = max(0, int(index) - int(half_width))
    hi = min(len(trace), int(index) + int(half_width) + 1)
    if hi - lo < 3:
        return None
    xs = np.arange(lo, hi, dtype=float)
    ys = np.asarray(trace[lo:hi], dtype=float)
    slope = float(np.polyfit(xs, ys, 1)[0])
    if slope == 0.0 or not np.isfinite(slope):
        return None
    return slope > 0.0


def find_plausible_coarse_candidates(
    *,
    error_trace_v: np.ndarray,
    monitor_trace_v: np.ndarray | None,
    sweep_center_v: float,
    sweep_amplitude_v: float,
    settings: AutoLockScanSettings,
    preferred_slope_rising: bool | None = None,
    modulation_frequency_hz: float | None = None,
    min_relative_score: float = 0.2,
    max_candidates: int = 8,
) -> list[CoarseAutoLockCandidate]:
    """Coarse candidates a caller may CHOOSE between (staged auto-lock only).

    `find_coarse_auto_lock_candidates` lists every option the permissive
    coarse tracker accepted, which is fine for picking its best but is mostly
    noise pairs and PDH sidebands when read as a menu. The coarse search does
    not measure slope orientation (it reports the preferred one for every
    option), so here each crossing's slope is MEASURED on the trace and only
    crossings matching the configured carrier slope are kept (a PDH sideband
    has the opposite slope); same-feature duplicates are suppressed within the
    lobe window; options scoring below ``min_relative_score`` of the best
    surviving one are dropped; at most ``max_candidates`` are returned, best
    first. Never used by the one-shot path, whose `find_coarse_auto_lock_target`
    is unchanged. Raises the coarse tracker's ValueError when nothing is
    accepted at all; may return an empty list when nothing is plausible.
    """
    candidates = find_coarse_auto_lock_candidates(
        error_trace_v=error_trace_v,
        monitor_trace_v=monitor_trace_v,
        sweep_center_v=sweep_center_v,
        sweep_amplitude_v=sweep_amplitude_v,
        settings=settings,
        preferred_slope_rising=preferred_slope_rising,
        modulation_frequency_hz=modulation_frequency_hz,
    )
    raw = _sanitize_trace(np.asarray(error_trace_v, dtype=float))
    n = len(raw)
    half_range_pts = _half_range_to_points(
        float(settings.half_range_sweep_v), n, float(sweep_amplitude_v)
    )
    slope_half_width = max(2, int(settings.smooth_window_pts))
    plausible: list[CoarseAutoLockCandidate] = []
    for candidate in candidates:
        measured = _local_slope_rising(
            raw, candidate.result.target_index, slope_half_width
        )
        if measured is None:
            continue
        if preferred_slope_rising is not None and measured != bool(preferred_slope_rising):
            continue
        candidate.result.target_slope_rising = measured
        plausible.append(candidate)
    kept_results = suppress_duplicate_candidates(
        [c.result for c in plausible], window_samples=float(half_range_pts)
    )
    kept_ids = {id(r) for r in kept_results}
    plausible = [c for c in plausible if id(c.result) in kept_ids]
    if plausible:
        floor = float(min_relative_score) * float(plausible[0].result.score)
        plausible = [c for c in plausible if float(c.result.score) >= floor]
    return plausible[: max(1, int(max_candidates))]


def find_coarse_auto_lock_target(
    *,
    error_trace_v: np.ndarray,
    monitor_trace_v: np.ndarray | None,
    sweep_center_v: float,
    sweep_amplitude_v: float,
    settings: AutoLockScanSettings,
    preferred_slope_rising: bool | None = None,
    modulation_frequency_hz: float | None = None,
) -> CoarseAutoLockCandidate:
    """Find a plausible PDH/dispersive lobe pair for scan *tracking* only.

    Unlike the strict crossing detector this does not rely on a five-point
    smoother swallowing a narrow lobe. It searches adjacent extrema pairs at
    three scales, scores their excursion against robust point noise, and, for
    PDH, requires an opposite-slope sideband pair. Callers must still obtain
    two strict detections before a lock can be started.

    Backward-compatible best-score wrapper around
    `find_coarse_auto_lock_candidates`: returns exactly its first (highest
    score) element, raising the same ``ValueError`` messages as before when
    nothing is accepted.
    """
    candidates = find_coarse_auto_lock_candidates(
        error_trace_v=error_trace_v,
        monitor_trace_v=monitor_trace_v,
        sweep_center_v=sweep_center_v,
        sweep_amplitude_v=sweep_amplitude_v,
        settings=settings,
        preferred_slope_rising=preferred_slope_rising,
        modulation_frequency_hz=modulation_frequency_hz,
    )
    return candidates[0]


@dataclass
class _Candidate:
    index: int
    index_float: float
    score: float
    target_slope_rising: bool
    left_excursion: float
    right_excursion: float
    pair_excursion: float
    symmetry: float
    monitor_level: float | None
    monitor_contrast: float | None = None


def _sanitize_trace(values: np.ndarray) -> np.ndarray:
    return np.nan_to_num(values.astype(float), nan=0.0, posinf=0.0, neginf=0.0)


def _moving_average(values: np.ndarray, window_pts: int) -> np.ndarray:
    width = int(round(window_pts))
    if width <= 1:
        return values
    if width % 2 == 0:
        width += 1
    kernel = np.ones(width, dtype=float) / float(width)
    return np.convolve(values, kernel, mode="same")


def _monitor_baseline(monitor: np.ndarray) -> float:
    """Off-resonance monitor level: the MEDIAN of the whole trace. Features occupy a
    minority of points, so the median is the background level — and it is immune both to
    the smoothing edge artifact (only a few end samples are biased) and to where the
    feature sits (no dependence on the trace ends)."""
    return float(np.median(monitor)) if len(monitor) else 0.0


def _monitor_on_resonance(
    monitor: np.ndarray, anchor: int, window_pts: int, locked_above: bool
) -> float | None:
    """On-resonance monitor level at the lock point: the directional EXTREMUM over a
    feature-sized window at the crossing — ``max`` for a transmission peak
    (``locked_above``), ``min`` for a reflection dip (``locked_below``). Using the
    extremum (not a mean) captures the true peak/dip depth regardless of feature width;
    the window is bounded so it can't span the whole trace."""
    n = len(monitor)
    w = max(2, min(int(window_pts), n // 8))
    lo = max(0, anchor - w)
    hi = min(n, anchor + w + 1)
    seg = monitor[lo:hi]
    if not len(seg):
        return None
    return float(np.max(seg)) if locked_above else float(np.min(seg))


def _half_range_to_points(
    half_range_sweep_v: float,
    n_points: int,
    sweep_amplitude_v: float,
) -> int:
    if n_points < 8:
        return 2
    amplitude = abs(float(sweep_amplitude_v))
    if amplitude <= 1e-9:
        return max(2, min(24, n_points // 16))
    span_v = 2.0 * amplitude
    points_per_v = float(n_points - 1) / span_v
    # No millivolt floor here either: `points` is clamped to [2, half-trace]
    # below, which is the same guard expressed in the units that matter.
    points = int(round(max(0.0, float(half_range_sweep_v)) * points_per_v))
    return max(2, min(points, (n_points // 2) - 1))


def _extract_crossing_candidates(error_trace_v: np.ndarray) -> list[int]:
    candidates: list[int] = []
    n = len(error_trace_v)
    for idx in range(n - 1):
        left = float(error_trace_v[idx])
        right = float(error_trace_v[idx + 1])
        if left == 0.0 and right == 0.0:
            continue
        if left == 0.0:
            candidates.append(idx)
            continue
        if right == 0.0:
            candidates.append(idx + 1)
            continue
        if (left < 0.0 <= right) or (left > 0.0 >= right):
            candidates.append(idx if abs(left) <= abs(right) else idx + 1)

    if not candidates:
        near_zero = np.argsort(np.abs(error_trace_v))[:64]
        candidates = [int(idx) for idx in near_zero if 1 <= int(idx) < (n - 1)]

    # preserve order while deduplicating
    seen: set[int] = set()
    unique: list[int] = []
    for idx in candidates:
        if idx in seen:
            continue
        seen.add(idx)
        unique.append(idx)
    return unique


def _index_to_voltage(index: float, n_points: int, sweep_center_v: float, sweep_amplitude_v: float) -> float:
    if n_points <= 1:
        return float(sweep_center_v)
    minimum = float(sweep_center_v) - float(sweep_amplitude_v)
    maximum = float(sweep_center_v) + float(sweep_amplitude_v)
    fraction = float(index) / float(n_points - 1)
    return minimum + fraction * (maximum - minimum)


def _estimate_crossing(
    error_trace_v: np.ndarray,
    center_idx: int,
) -> float:
    """Sub-sample position of the zero crossing nearest ``center_idx``.

    Linearly interpolates within a sign-change bracket; falls back to ``center_idx``
    when there is no bracket (degenerate near-zero candidate)."""
    n_points = len(error_trace_v)
    if center_idx < 0 or center_idx >= n_points:
        return float(center_idx)

    bracket_positions: list[float] = []
    for left_idx, right_idx in ((center_idx - 1, center_idx), (center_idx, center_idx + 1)):
        if left_idx < 0 or right_idx >= n_points:
            continue
        left = float(error_trace_v[left_idx])
        right = float(error_trace_v[right_idx])
        if left == 0.0:
            bracket_positions.append(float(left_idx))
            continue
        if right == 0.0:
            bracket_positions.append(float(right_idx))
            continue
        if left * right < 0.0:
            fraction = -left / (right - left)
            fraction = max(0.0, min(1.0, float(fraction)))
            bracket_positions.append(float(left_idx) + fraction)

    if bracket_positions:
        return min(bracket_positions, key=lambda item: abs(item - float(center_idx)))
    return float(center_idx)


def _crossing_slope_v_per_v(
    error: np.ndarray,
    crossing_idx_float: float,
    half_range_pts: int,
    sweep_amplitude_v: float,
) -> float | None:
    """Error-signal slope at the carrier zero-crossing, in error plot-units per
    sweep-volt (the PDH discriminator gain on the sweep axis).

    Fits a line over the linear region straddling the crossing (a window narrower
    than the lobe extrema at ~``half_range_pts``, which would flatten the fit).
    Returns None if the window is too small or the sweep axis is degenerate."""
    n = len(error)
    amplitude = abs(float(sweep_amplitude_v))
    if n < 4 or amplitude <= 1e-9:
        return None
    anchor = int(round(crossing_idx_float))
    # Stay inside the lobes: half the feature half-range keeps the fit on the
    # linear part of the dispersive curve.
    w = max(2, int(half_range_pts) // 2)
    lo = max(0, anchor - w)
    hi = min(n, anchor + w + 1)
    if hi - lo < 3:
        return None
    x = np.arange(lo, hi, dtype=float)
    y = error[lo:hi].astype(float)
    try:
        slope_per_sample = float(np.polyfit(x, y, 1)[0])
    except Exception:  # noqa: BLE001 - degenerate fit -> no slope
        return None
    if not np.isfinite(slope_per_sample):
        return None
    volt_per_sample = 2.0 * amplitude / (n - 1)
    if volt_per_sample <= 0.0:
        return None
    return slope_per_sample / volt_per_sample


@dataclass(frozen=True)
class CarrierDispersionFit:
    """Dispersive-Lorentzian fit to the PDH carrier, on the sample axis.

    Model: ``A * u / (1 + u**2) + c`` with ``u = 2 (k - x0) / width``, averaged
    over each one-sample bin (the scope decimation averages, so each plotted
    sample is the mean over its bin). ``width`` is the lobe-peak separation (the
    cavity linewidth on the sweep axis); the slope at the zero crossing is
    ``2 A / width``.
    """

    slope_per_sample: float
    width_samples: float
    center_samples: float
    amplitude: float
    residual_fraction: float  # rms residual / fitted peak-to-peak
    n_samples: int


# Smallest lobe separation (samples) the fit is trusted at: below this the
# carrier is a couple of samples wide and no estimator resolves its slope.
_DISPERSION_FIT_MIN_WIDTH_PTS = 3.0
# Largest rms residual, as a fraction of the fitted peak-to-peak, for the fit to
# count as describing a dispersive carrier at all. Real cavity carriers fit at
# 1-5% (2026-12-04 lab traces); a step fits at ~11%.
_DISPERSION_FIT_MAX_RESIDUAL = 0.08


def _binned_dispersion(k: np.ndarray, x0: np.ndarray, width: np.ndarray) -> np.ndarray:
    """Unit-amplitude dispersive Lorentzian averaged over [k - 1/2, k + 1/2].

    The bin average of ``u / (1 + u**2)`` is analytic:
    ``(width / 4) * (log1p(u_hi**2) - log1p(u_lo**2))`` in samples."""
    u_hi = 2.0 * (k + 0.5 - x0) / width
    u_lo = 2.0 * (k - 0.5 - x0) / width
    return (width / 4.0) * (np.log1p(u_hi * u_hi) - np.log1p(u_lo * u_lo))


def _fit_carrier_dispersion(
    error_raw: np.ndarray,
    crossing_idx_float: float,
    lobe_separation_pts: float,
    *,
    max_half_window_pts: float | None = None,
    slope_rising: bool | None = None,
) -> CarrierDispersionFit | None:
    """Fit the carrier crossing with a bin-averaged dispersive Lorentzian.

    Why not a straight line: even between its lobe peaks a dispersion curve is
    bent, so a line over that region reads ~0.7x the slope at the crossing, and
    a line over a window set in sweep volts (not by the feature) runs past the
    lobes on a narrow carrier and flattens further. The fit uses the curve's
    whole shape, so it holds down to a few samples between the lobe peaks.

    Fits the UNSMOOTHED trace over +/-3 lobe separations around the crossing
    (capped by ``max_half_window_pts``, e.g. to stay clear of the sidebands).
    A and the offset are solved linearly at each (x0, width) of a grid; the
    grid is then refined once around the best point. Returns None if the
    window is too small, the best width is unresolved, the fitted slope has
    the wrong sign, or the residual says the shape is not a dispersive carrier.
    """
    error_raw = np.asarray(error_raw, dtype=float)
    n = len(error_raw)
    sep = float(lobe_separation_pts)
    if n < 8 or not np.isfinite(sep) or sep < 1.0:
        return None
    half = 3.0 * sep
    if max_half_window_pts is not None and max_half_window_pts > 0:
        half = min(half, float(max_half_window_pts))
    half = max(half, 4.0)
    anchor = float(crossing_idx_float)
    lo = max(0, int(np.floor(anchor - half)))
    hi = min(n, int(np.ceil(anchor + half)) + 1)
    if hi - lo < 8:
        return None
    k = np.arange(lo, hi, dtype=float)
    y = error_raw[lo:hi]
    if not np.all(np.isfinite(y)):
        return None

    def _solve(x0_grid: np.ndarray, w_grid: np.ndarray):
        X0, W = np.meshgrid(x0_grid, w_grid, indexing="ij")
        f = _binned_dispersion(k[None, None, :], X0[..., None], W[..., None])
        # Linear least squares for y = A f + c at every grid point.
        m = float(len(k))
        sf = f.sum(-1)
        sff = (f * f).sum(-1)
        sy = float(y.sum())
        sfy = (f * y).sum(-1)
        det = m * sff - sf * sf
        with np.errstate(divide="ignore", invalid="ignore"):
            A = (m * sfy - sf * sy) / det
            c = (sy - A * sf) / m
        resid = y[None, None, :] - (A[..., None] * f + c[..., None])
        sse = np.where(np.isfinite(A), (resid * resid).sum(-1), np.inf)
        i, j = np.unravel_index(int(np.argmin(sse)), sse.shape)
        return X0[i, j], W[i, j], A[i, j], c[i, j], sse[i, j]

    w_min = max(0.5, 0.25 * sep)
    w_max = max(4.0 * sep, w_min * 2.0)
    x0_grid = anchor + np.linspace(-0.5, 0.5, 21) * max(sep, 2.0)
    w_grid = np.geomspace(w_min, w_max, 49)
    x0, w, A, c, _ = _solve(x0_grid, w_grid)
    # One refinement pass around the coarse optimum.
    dx = (x0_grid[1] - x0_grid[0])
    rw = float(w_grid[1] / w_grid[0])
    x0, w, A, c, sse = _solve(
        x0 + np.linspace(-dx, dx, 21), w * np.geomspace(1.0 / rw, rw, 21)
    )
    if not (np.isfinite(A) and np.isfinite(w) and np.isfinite(sse)):
        return None
    pp = abs(float(A))  # peak-to-peak of A u / (1 + u^2) is |A|
    if pp <= 0.0 or w < _DISPERSION_FIT_MIN_WIDTH_PTS or w >= 2.0 * half:
        return None
    residual_fraction = float(np.sqrt(sse / len(k)) / pp)
    if residual_fraction > _DISPERSION_FIT_MAX_RESIDUAL:
        return None
    slope = 2.0 * float(A) / float(w)
    if slope_rising is not None and (slope > 0.0) != bool(slope_rising):
        return None
    return CarrierDispersionFit(
        slope_per_sample=float(slope),
        width_samples=float(w),
        center_samples=float(x0),
        amplitude=float(A),
        residual_fraction=residual_fraction,
        n_samples=int(len(k)),
    )


def _carrier_slope_v_per_v(
    *,
    error_raw: np.ndarray,
    error_smoothed: np.ndarray,
    crossing_idx_float: float,
    slope_rising: bool,
    half_range_pts: int,
    sweep_amplitude_v: float,
    sideband_offset_pts: float | None = None,
) -> tuple[float | None, str | None, CarrierDispersionFit | None]:
    """Carrier discriminator slope on the sweep axis, best method first.

    Returns ``(slope_err_per_sweep_v, method, fit)``. ``method`` is
    ``"dispersion_fit"`` when :func:`_fit_carrier_dispersion` succeeds, else
    ``"linear_fit"`` (the older straight-line fit on the smoothed trace, kept as
    a fallback), or None when neither resolves a slope."""
    n = len(error_raw)
    amplitude = abs(float(sweep_amplitude_v))
    if n >= 4 and amplitude > 1e-9:
        vps = 2.0 * amplitude / (n - 1)
        anchor = int(round(crossing_idx_float))
        cap = max(2, n // 8)
        if sideband_offset_pts and sideband_offset_pts > 0:
            cap = max(2, min(cap, int(0.45 * float(sideband_offset_pts))))
        left_off, right_off = _peak_offsets(error_smoothed, anchor, cap, slope_rising)
        fallback = max(2, n // 8)
        if 0 < left_off < fallback and 0 < right_off < fallback:
            fit = _fit_carrier_dispersion(
                error_raw,
                crossing_idx_float,
                float(left_off + right_off),
                max_half_window_pts=(
                    0.45 * float(sideband_offset_pts)
                    if sideband_offset_pts and sideband_offset_pts > 0
                    else None
                ),
                slope_rising=slope_rising,
            )
            if fit is not None:
                return fit.slope_per_sample / vps, "dispersion_fit", fit
    linear = _crossing_slope_v_per_v(
        error_smoothed, crossing_idx_float, half_range_pts, float(sweep_amplitude_v)
    )
    return linear, ("linear_fit" if linear is not None else None), None


def _sideband_offset_pts(
    error: np.ndarray, anchor: int, carrier_rising: bool, *, exclusion_pts: int
) -> float | None:
    """Mean distance (in samples) from the carrier crossing to its ±Ω crossings.

    In PDH the ±Ω sideband error features cross zero exactly Ω from the carrier
    and with the opposite slope, so this distance is the sample-equivalent of Ω.

    Two crossings of the right slope are not on their own a sideband pair. A
    crossing within the carrier's own measurement window is part of the carrier
    (or its noise), and a pair that does not straddle the carrier symmetrically
    belongs to a neighbouring feature -- both are screened out here, by the same
    test the coarse tracker applies. Without them a scan carrying more than one
    feature yields a confident spacing well below the true one, which is worse
    than no spacing at all: it rescales the scan-width test, the centre-step
    allowance and the tracking identity, all of which then disagree with the
    coarse tracker measuring the same laser."""
    n = len(error)
    left_idx: int | None = None
    right_idx: int | None = None
    exclusion = max(1, int(exclusion_pts))
    for i in range(n - 1):
        a = float(error[i])
        b = float(error[i + 1])
        rising = (a < 0.0 <= b) or (a <= 0.0 < b)
        falling = (a > 0.0 >= b) or (a >= 0.0 > b)
        if not (rising or falling):
            continue
        if rising == carrier_rising:
            continue  # same slope as carrier -> not a sideband
        idx = i if abs(a) <= abs(b) else i + 1
        if abs(idx - anchor) < exclusion:
            continue  # inside the carrier's own window -> not a sideband
        if idx < anchor:
            if left_idx is None or idx > left_idx:
                left_idx = idx  # nearest on the left
        elif idx > anchor:
            if right_idx is None or idx < right_idx:
                right_idx = idx  # nearest on the right

    return _symmetric_sideband_offset(
        None if left_idx is None else float(anchor - left_idx),
        None if right_idx is None else float(right_idx - anchor),
    )


def _gather_auto_lock_candidates(
    *,
    error_trace_v: np.ndarray,
    monitor_trace_v: np.ndarray | None,
    sweep_amplitude_v: float,
    settings: AutoLockScanSettings,
    preferred_slope_rising: bool | None,
) -> tuple[list[_Candidate], np.ndarray, np.ndarray, int, int]:
    """Shared crossing-detection core of ``find_auto_lock_candidates``.

    Every accepted crossing (unsorted), plus the arrays/sizes the per-candidate
    post-processing in ``_finalize_candidate`` needs: the unsmoothed trace
    (``error_raw``, for ``feature_amplitude``), the smoothed trace actually
    used for threshold/crossing decisions (``error``), the trace length, and
    the lobe half-window in samples. Raises the same ``ValueError`` messages
    ``find_auto_lock_target`` has always raised when nothing is accepted --
    this is what lets it delegate to ``find_auto_lock_candidates`` unchanged.
    """
    if error_trace_v is None:
        raise ValueError("No error trace available.")

    error_raw = _sanitize_trace(np.asarray(error_trace_v, dtype=float))
    n_points = len(error_raw)
    if n_points < 16:
        raise ValueError("Trace is too short for auto-lock detection.")

    monitor_raw: np.ndarray | None = None
    if monitor_trace_v is not None:
        monitor_raw = _sanitize_trace(np.asarray(monitor_trace_v, dtype=float))
        if len(monitor_raw) != n_points:
            monitor_raw = None

    error = _moving_average(error_raw, settings.smooth_window_pts)
    monitor = (
        _moving_average(monitor_raw, settings.smooth_window_pts)
        if monitor_raw is not None
        else None
    )

    # Whole-trace dead-signal floor: is there any signal at all?
    amplitude_pp = float(np.max(error) - np.min(error))
    if amplitude_pp < float(settings.min_amplitude):
        raise ValueError(
            "No lockable signal: trace peak-to-peak is below min_amplitude "
            f"({amplitude_pp:.4f} < {float(settings.min_amplitude):.4f})."
        )

    # Monitor is optional: only used when a real monitor trace exists AND it's enabled.
    # Absent/disabled -> lock on the error signal alone (no error raised).
    use_monitor = bool(settings.use_monitor) and monitor is not None
    monitor_mode = str(settings.monitor_mode)
    locked_above = monitor_mode != "locked_below"
    # Robust off-resonance baseline (median), used to (a) reject candidates on the wrong
    # side of baseline and (b) score by how far the monitor peaks/dips at the crossing.
    monitor_baseline = _monitor_baseline(monitor) if monitor is not None else None

    half_range_pts = _half_range_to_points(
        settings.half_range_sweep_v, n_points, sweep_amplitude_v
    )
    candidates = _extract_crossing_candidates(error)
    if not candidates:
        raise ValueError("No valid zero-crossing candidates found.")

    accepted: list[_Candidate] = []
    slope_hint_rejects = 0
    monitor_rejects = 0
    for center_idx in candidates:
        crossing_idx_float = _estimate_crossing(error, center_idx)
        anchor_idx = int(round(crossing_idx_float))
        if anchor_idx <= 0 or anchor_idx >= (n_points - 1):
            continue

        left_start = max(0, anchor_idx - half_range_pts)
        right_end = min(n_points, anchor_idx + 1 + half_range_pts)
        if (anchor_idx - left_start) < 2 or (right_end - (anchor_idx + 1)) < 2:
            continue

        # Shared with calibration via _excursions_for_slope so the two paths measure
        # excursions identically and cannot drift.
        rising_left, rising_right = _excursions_for_slope(
            error, anchor_idx, half_range_pts, True
        )
        falling_left, falling_right = _excursions_for_slope(
            error, anchor_idx, half_range_pts, False
        )

        if preferred_slope_rising is None:
            target_slope_rising = (rising_left + rising_right) >= (
                falling_left + falling_right
            )
        else:
            target_slope_rising = bool(preferred_slope_rising)

        if target_slope_rising:
            left_excursion = rising_left
            right_excursion = rising_right
        else:
            left_excursion = falling_left
            right_excursion = falling_right

        stronger = max(left_excursion, right_excursion)
        weaker = min(left_excursion, right_excursion)
        pair_excursion = left_excursion + right_excursion
        symmetry = weaker / stronger if stronger > 1e-12 else 0.0

        paired_ok = (
            pair_excursion >= float(settings.error_min)
            and symmetry >= float(settings.symmetry_min)
        )
        single_ok = (
            bool(settings.allow_single_side)
            and stronger >= float(settings.single_error_min)
        )
        if not (paired_ok or single_ok):
            if preferred_slope_rising is not None:
                opp_left = falling_left if target_slope_rising else rising_left
                opp_right = falling_right if target_slope_rising else rising_right
                opp_stronger = max(opp_left, opp_right)
                opp_weaker = min(opp_left, opp_right)
                opp_pair = opp_left + opp_right
                opp_symmetry = (
                    opp_weaker / opp_stronger if opp_stronger > 1e-12 else 0.0
                )
                if (
                    opp_pair >= float(settings.error_min)
                    and opp_symmetry >= float(settings.symmetry_min)
                ) or (
                    bool(settings.allow_single_side)
                    and opp_stronger >= float(settings.single_error_min)
                ):
                    slope_hint_rejects += 1
            continue

        # On-resonance monitor level: directional extremum over a feature-sized window.
        monitor_level = (
            _monitor_on_resonance(monitor, anchor_idx, half_range_pts, locked_above)
            if monitor is not None
            else None
        )
        # Contrast vs the robust baseline, positive when the monitor deviates in the
        # mode's direction (transmission: above baseline; reflection: below).
        contrast = None
        if monitor_level is not None and monitor_baseline is not None:
            contrast = (
                monitor_level - monitor_baseline
                if locked_above
                else monitor_baseline - monitor_level
            )

        if use_monitor:
            level = monitor_level if monitor_level is not None else 0.0
            # (1) absolute level must clear the threshold ...
            absolute_ok = (
                level >= float(settings.monitor_threshold)
                if locked_above
                else level <= float(settings.monitor_threshold)
            )
            # (2) ... and the monitor must be on the correct side of baseline, so a
            # mis-set/low threshold can't admit a wrong-side crossing.
            if not (absolute_ok and (contrast is not None and contrast > 0.0)):
                monitor_rejects += 1
                continue

        score = _candidate_score(pair_excursion, weaker)
        if use_monitor and contrast is not None:
            # Rank by monitor contrast, not absolute level — a high/low background
            # must not masquerade as a feature.
            score += _MONITOR_SCORE_WEIGHT * contrast

        accepted.append(
            _Candidate(
                index=int(anchor_idx),
                index_float=float(crossing_idx_float),
                score=float(score),
                target_slope_rising=target_slope_rising,
                left_excursion=float(left_excursion),
                right_excursion=float(right_excursion),
                pair_excursion=float(pair_excursion),
                symmetry=float(symmetry),
                monitor_level=(
                    float(monitor_level) if monitor_level is not None else None
                ),
                monitor_contrast=(
                    float(contrast) if contrast is not None else None
                ),
            )
        )

    if not accepted:
        if slope_hint_rejects > 0:
            raise ValueError(
                "No valid crossing passed thresholds for the current target slope. "
                "Try toggling Target slope (rising/falling) or shifting demodulation phase by 180 degrees."
            )
        if use_monitor and monitor_rejects > 0:
            raise ValueError(
                "No valid crossing passed thresholds because the monitor level did not meet monitor_threshold."
            )
        raise ValueError("No valid crossing passed the configured thresholds.")

    return accepted, error_raw, error, n_points, half_range_pts


def _finalize_candidate(
    candidate: _Candidate,
    *,
    error_raw: np.ndarray,
    error: np.ndarray,
    n_points: int,
    sweep_center_v: float,
    sweep_amplitude_v: float,
    settings: AutoLockScanSettings,
    modulation_frequency_hz: float | None,
    half_range_pts: int,
) -> AutoLockScanResult:
    """Build the public ``AutoLockScanResult`` for one accepted crossing.

    Runs the sideband / discriminator-slope / feature-amplitude measurements
    that used to run only for the single best-score candidate, identically for
    every accepted one, so ``find_auto_lock_target`` and
    ``find_auto_lock_candidates`` can never disagree about a shared
    candidate's numbers.
    """
    sideband_offset_samples: float | None = None
    sideband_offset_v: float | None = None
    hz_per_v: float | None = None
    discriminator_slope_v_per_mhz: float | None = None

    if str(settings.signal_type) == "pdh" and _spacing_is_measurable(
        settings, n_points, sweep_amplitude_v
    ):
        off_pts = _sideband_offset_pts(
            error,
            candidate.index,
            candidate.target_slope_rising,
            exclusion_pts=max(3, half_range_pts),
        )
        # sideband_offset_samples is a pure sample-domain measurement (N_SB) and
        # does not need a known modulation frequency; sideband_offset_v/hz_per_v
        # do, so they stay gated on it exactly as before (unchanged behaviour
        # for find_auto_lock_target).
        if off_pts and off_pts > 0:
            sideband_offset_samples = float(off_pts)
            if modulation_frequency_hz and n_points > 1:
                sideband_offset_v = float(off_pts) * (
                    2.0 * abs(float(sweep_amplitude_v)) / (n_points - 1)
                )
                if sideband_offset_v > 1e-12:
                    hz_per_v = float(modulation_frequency_hz) / sideband_offset_v
                else:
                    sideband_offset_v = None

    slope_method: str | None = None
    carrier_width_samples: float | None = None
    if hz_per_v is not None and hz_per_v > 0.0:
        # Discriminator gain: error-curve steepness on the sweep axis
        # [err/sweep-V] divided by the sideband frequency calibration
        # [Hz/sweep-V] gives err/Hz; ×1e6 -> err per MHz. Magnitude only
        # (sign is the lock-slope direction, irrelevant for a noise std).
        s_err, slope_method, fit = _carrier_slope_v_per_v(
            error_raw=error_raw,
            error_smoothed=error,
            crossing_idx_float=candidate.index_float,
            slope_rising=candidate.target_slope_rising,
            half_range_pts=half_range_pts,
            sweep_amplitude_v=float(sweep_amplitude_v),
            sideband_offset_pts=sideband_offset_samples,
        )
        if fit is not None:
            carrier_width_samples = fit.width_samples
        if s_err is not None and s_err != 0.0:
            discriminator_slope_v_per_mhz = abs(s_err) / hz_per_v * 1.0e6
        else:
            slope_method = None

    # feature_amplitude: PDH lobe peak-to-peak -- the sum of the two
    # opposite-sign lobe excursions around the crossing, on the UNSMOOTHED
    # trace (error_raw, not the boxcar-smoothed `error` the crossing/threshold
    # logic uses), within the same +/-half_range_pts lobe window. See the
    # field docstring on AutoLockScanResult for why this must stay independent
    # of `score`.
    left_raw, right_raw = _excursions_for_slope(
        error_raw, candidate.index, half_range_pts, candidate.target_slope_rising
    )
    feature_amplitude = float(left_raw + right_raw)

    target_voltage = _index_to_voltage(
        candidate.index_float,
        n_points,
        float(sweep_center_v),
        float(sweep_amplitude_v),
    )
    return AutoLockScanResult(
        target_index=candidate.index,
        target_voltage=float(target_voltage),
        target_slope_rising=bool(candidate.target_slope_rising),
        score=float(candidate.score),
        left_excursion=float(candidate.left_excursion),
        right_excursion=float(candidate.right_excursion),
        pair_excursion=float(candidate.pair_excursion),
        symmetry=float(candidate.symmetry),
        monitor_level=(
            float(candidate.monitor_level) if candidate.monitor_level is not None else None
        ),
        hz_per_v=(float(hz_per_v) if hz_per_v is not None else None),
        sideband_offset_v=(
            float(sideband_offset_v) if sideband_offset_v is not None else None
        ),
        discriminator_slope_v_per_mhz=(
            float(discriminator_slope_v_per_mhz)
            if discriminator_slope_v_per_mhz is not None
            else None
        ),
        feature_amplitude=feature_amplitude,
        sideband_offset_samples=(
            float(sideband_offset_samples) if sideband_offset_samples is not None else None
        ),
        monitor_contrast=(
            float(candidate.monitor_contrast)
            if candidate.monitor_contrast is not None
            else None
        ),
        crossing_index=float(candidate.index_float),
        discriminator_slope_method=slope_method,
        carrier_width_samples=carrier_width_samples,
    )


def find_auto_lock_candidates(
    *,
    error_trace_v: np.ndarray,
    monitor_trace_v: np.ndarray | None,
    sweep_center_v: float,
    sweep_amplitude_v: float,
    settings: AutoLockScanSettings,
    preferred_slope_rising: bool | None = None,
    modulation_frequency_hz: float | None = None,
) -> list[AutoLockScanResult]:
    """THE single auto-lock target detector.

    Returns every accepted PDH/dispersive crossing on this trace (same
    acceptance criteria as ``find_auto_lock_target`` always applied), sorted
    by descending score. Raises the same ``ValueError`` as before when nothing
    is accepted (see ``_gather_auto_lock_candidates``).
    """
    accepted, error_raw, error, n_points, half_range_pts = _gather_auto_lock_candidates(
        error_trace_v=error_trace_v,
        monitor_trace_v=monitor_trace_v,
        sweep_amplitude_v=sweep_amplitude_v,
        settings=settings,
        preferred_slope_rising=preferred_slope_rising,
    )
    results = [
        _finalize_candidate(
            candidate,
            error_raw=error_raw,
            error=error,
            n_points=n_points,
            sweep_center_v=sweep_center_v,
            sweep_amplitude_v=sweep_amplitude_v,
            settings=settings,
            modulation_frequency_hz=modulation_frequency_hz,
            half_range_pts=half_range_pts,
        )
        for candidate in accepted
    ]
    results.sort(key=lambda result: result.score, reverse=True)
    # One physical feature can yield several accepted crossings (noise
    # re-crossings inside its own lobes). The best-score one is always kept,
    # so `find_auto_lock_target` is unaffected; the list a caller chooses a
    # serrodyne order from holds one entry per feature.
    return suppress_duplicate_candidates(results, window_samples=float(half_range_pts))


def find_auto_lock_target(
    *,
    error_trace_v: np.ndarray,
    monitor_trace_v: np.ndarray | None,
    sweep_center_v: float,
    sweep_amplitude_v: float,
    settings: AutoLockScanSettings,
    preferred_slope_rising: bool | None = None,
    modulation_frequency_hz: float | None = None,
) -> AutoLockScanResult:
    """Backward-compatible best-score wrapper around ``find_auto_lock_candidates``.

    Unchanged signature/behaviour: returns the best-score candidate, raising
    the same ``ValueError`` messages as before when none qualify (propagated
    from ``find_auto_lock_candidates``, which never returns an empty list --
    it raises instead).
    """
    candidates = find_auto_lock_candidates(
        error_trace_v=error_trace_v,
        monitor_trace_v=monitor_trace_v,
        sweep_center_v=sweep_center_v,
        sweep_amplitude_v=sweep_amplitude_v,
        settings=settings,
        preferred_slope_rising=preferred_slope_rising,
        modulation_frequency_hz=modulation_frequency_hz,
    )
    return candidates[0]


# ---------------------------------------------------------------------------
# Calibration: derive auto-lock settings from a known-good error trace.
#
# The user manually sweeps and centers a good error signal and sets the qualitative
# settings (signal_type, use_monitor, monitor_mode, allow_single_side); calibration
# measures the dominant dispersive crossing the same way find_auto_lock_target selects
# it, then sets the quantitative thresholds as multipliers of what the reference showed,
# and finally re-runs find_auto_lock_target with the derived settings as a self-check so
# we never persist settings that would not lock.
#
# Units: plot units (see the module docstring).
# ---------------------------------------------------------------------------


@dataclass
class AutoLockCalibrationFactors:
    error_min_factor: float = 0.5
    single_error_min_factor: float = 0.5
    half_range_margin: float = 1.3
    symmetry_margin: float = 0.7
    # min_amplitude (the live dead-trace floor) as a fraction of the feature's
    # measured peak-to-peak — a dead/noise trace won't have a feature this tall.
    min_amplitude_factor: float = 0.3
    # monitor_threshold placed this fraction of the way from the off-resonance
    # baseline to the on-resonance level (0.5 = midpoint).
    monitor_threshold_factor: float = 0.5
    # Minimum monitor on-resonance contrast (deviation from baseline) to accept the
    # monitor, as a fraction of the monitor's full peak-to-peak. Below this the monitor
    # has no usable feature at the lock point and is rejected.
    monitor_min_contrast_frac: float = 0.2


@dataclass
class AutoLockCalibration:
    settings: AutoLockScanSettings
    amplitude: float
    feature_half_width_v: float
    target_index: int
    target_voltage: float
    target_slope_rising: bool
    symmetry: float
    monitor_level: float | None
    hz_per_v: float | None
    detail: str


def _clamp(value: float, lo: float, hi: float) -> float:
    return float(min(max(float(value), lo), hi))


def _candidate_score(pair_excursion: float, weaker: float) -> float:
    """Crossing-quality score shared by detection and calibration so the two never
    rank crossings differently (the monitor term is added by the detector on top)."""
    return pair_excursion + (0.25 * weaker)


def _excursions_for_slope(
    error: np.ndarray, anchor: int, window_pts: int, slope_rising: bool
) -> tuple[float, float]:
    left_start = max(0, anchor - window_pts)
    right_end = min(len(error), anchor + 1 + window_pts)
    left = error[left_start:anchor]
    right = error[anchor + 1 : right_end]
    if slope_rising:
        left_exc = max(0.0, -float(np.min(left))) if len(left) else 0.0
        right_exc = max(0.0, float(np.max(right))) if len(right) else 0.0
    else:
        left_exc = max(0.0, float(np.max(left))) if len(left) else 0.0
        right_exc = max(0.0, -float(np.min(right))) if len(right) else 0.0
    return left_exc, right_exc


def _slope_and_excursions(
    error: np.ndarray,
    anchor: int,
    window_pts: int,
    preferred_slope_rising: bool | None,
) -> tuple[bool, float, float]:
    rising_left, rising_right = _excursions_for_slope(error, anchor, window_pts, True)
    falling_left, falling_right = _excursions_for_slope(error, anchor, window_pts, False)
    if preferred_slope_rising is None:
        rising = (rising_left + rising_right) >= (falling_left + falling_right)
    else:
        rising = bool(preferred_slope_rising)
    if rising:
        return True, rising_left, rising_right
    return False, falling_left, falling_right


def _lobe_offset(
    error: np.ndarray,
    anchor: int,
    step: int,
    max_pts: int,
    lobe_positive: bool,
    fallback: int,
) -> int:
    """Offset to the *nearest* dispersive lobe peak walking ``step`` from anchor.

    Tracks the running magnitude and stops at the first turning point (the lobe
    peak closest to the crossing) so a distant baseline/offset cannot win the
    extremum. An opposite-sign prefix right at the crossing is skipped rather
    than treated as the end of the lobe. If the walk is monotonic (e.g. a
    baseline tilt with no clear local peak), the far extremum is untrustworthy,
    so we fall back to a moderate width instead of over-reporting.
    """
    n = len(error)
    best_mag = 0.0
    best_idx = anchor
    entered = False
    found_peak = False
    idx = anchor + step
    steps = 0
    while 0 <= idx < n and steps < max_pts:
        v = float(error[idx])
        in_lobe = (v > 0.0) if lobe_positive else (v < 0.0)
        if in_lobe:
            entered = True
            mag = v if lobe_positive else -v
            if mag > best_mag:
                best_mag = mag
                best_idx = idx
            elif best_mag > 0.0 and mag < best_mag:
                found_peak = True  # magnitude fell off the lobe peak
                break
        elif entered:
            found_peak = True  # returned through zero past the lobe
            break
        idx += step
        steps += 1

    off = abs(best_idx - anchor)
    if not found_peak:
        # Monotonic walk: don't trust the far extremum.
        return min(off, fallback) if off else fallback
    return off


def _peak_offsets(
    error: np.ndarray, anchor: int, max_pts: int, slope_rising: bool
) -> tuple[int, int]:
    """Offsets from ``anchor`` to the nearest left/right dispersive lobe peaks.

    ``max_pts`` is a generous cap (so wide features aren't truncated); the real
    bound is the lobe's own turning point found by :func:`_lobe_offset`.
    """
    fallback = max(2, len(error) // 8)
    # Rising slope -> negative left lobe, positive right lobe.
    left_off = _lobe_offset(
        error, anchor, -1, max_pts, lobe_positive=not slope_rising, fallback=fallback
    )
    right_off = _lobe_offset(
        error, anchor, 1, max_pts, lobe_positive=slope_rising, fallback=fallback
    )
    return max(0, left_off), max(0, right_off)


def calibrate_auto_lock_settings(
    *,
    error_trace_v: np.ndarray,
    monitor_trace_v: np.ndarray | None,
    sweep_center_v: float,
    sweep_amplitude_v: float,
    base: AutoLockScanSettings,
    preferred_slope_rising: bool | None = None,
    include_monitor: bool = False,
    allow_single_side: bool = False,
    modulation_frequency_hz: float | None = None,
    factors: AutoLockCalibrationFactors | None = None,
) -> AutoLockCalibration:
    """Derive a full ``AutoLockScanSettings`` from a known-good error trace."""
    factors = factors or AutoLockCalibrationFactors()

    if error_trace_v is None:
        raise ValueError("No error trace available.")
    error_raw = _sanitize_trace(np.asarray(error_trace_v, dtype=float))
    n_points = len(error_raw)
    if n_points < 16:
        raise ValueError("Trace is too short for calibration.")

    monitor_raw: np.ndarray | None = None
    if monitor_trace_v is not None:
        monitor_raw = _sanitize_trace(np.asarray(monitor_trace_v, dtype=float))
        if len(monitor_raw) != n_points:
            monitor_raw = None
    if include_monitor and monitor_raw is None:
        raise ValueError("Monitor signal requested but no monitor trace available.")

    error = _moving_average(error_raw, base.smooth_window_pts)
    monitor = (
        _moving_average(monitor_raw, base.smooth_window_pts)
        if monitor_raw is not None
        else None
    )

    # Peak-to-peak amplitude of the (smoothed) trace. True min/max, not percentiles:
    # a sharp feature occupies few points, so p2/p98 would clip it to ~0.
    amplitude_pp = max(0.0, float(np.max(error) - np.min(error)))
    if amplitude_pp <= 1e-9:
        raise ValueError(
            "No signal detected on the current trace. Center a good error signal "
            "before calibrating."
        )

    candidates = _extract_crossing_candidates(error)
    if not candidates:
        raise ValueError("No zero-crossing found on the current trace.")

    coarse_pts = max(4, min(n_points // 8, (n_points // 2) - 1))

    # Make coarse anchor selection monitor-aware (same objective the detector uses) so the
    # calibrated crossing matches the one the detector will later pick — otherwise the
    # self-check can flip to a different crossing and spuriously fail to converge.
    cal_use_monitor = include_monitor and monitor is not None
    cal_locked_above = str(base.monitor_mode) != "locked_below"
    cal_baseline = _monitor_baseline(monitor) if cal_use_monitor else None

    best_score: float | None = None
    best_anchor = 0
    best_crossing_idx = 0.0
    best_slope = True
    for center_idx in candidates:
        crossing_idx_float = _estimate_crossing(error, center_idx)
        anchor = int(round(crossing_idx_float))
        if anchor <= 0 or anchor >= (n_points - 1):
            continue
        slope, left_exc, right_exc = _slope_and_excursions(
            error, anchor, coarse_pts, preferred_slope_rising
        )
        pair = left_exc + right_exc
        if pair <= 0.0:
            continue
        # Rank by the same objective find_auto_lock_target uses, so the calibrated
        # anchor matches the locked one.
        weaker = min(left_exc, right_exc)
        score = _candidate_score(pair, weaker)
        if cal_baseline is not None:
            on_res = _monitor_on_resonance(monitor, anchor, coarse_pts, cal_locked_above)
            if on_res is not None:
                contrast = (
                    on_res - cal_baseline
                    if cal_locked_above
                    else cal_baseline - on_res
                )
                score += _MONITOR_SCORE_WEIGHT * contrast
        if best_score is None or score > best_score:
            best_score = score
            best_anchor = anchor
            best_crossing_idx = crossing_idx_float
            best_slope = slope

    if best_score is None:
        raise ValueError("No usable dispersive crossing found on the current trace.")

    anchor = best_anchor
    slope_rising = best_slope

    # Feature half-width -> half_range_sweep_v. Search out to half the trace (bounded
    # by the lobe's own zero crossing) so wide features are not truncated.
    left_off, right_off = _peak_offsets(
        error, anchor, (n_points // 2) - 1, slope_rising
    )
    half_width_pts = max(left_off, right_off, 2)
    pts_to_v = (
        2.0 * abs(float(sweep_amplitude_v)) / (n_points - 1) if n_points > 1 else 0.0
    )
    feature_half_width_v = (
        half_width_pts * pts_to_v if pts_to_v > 0.0 else float(base.half_range_sweep_v)
    )
    # Bound the calibrated width by the scan that measured it, not by absolute
    # volts: the narrowest meaningful feature is the two samples `half_width_pts`
    # is already floored at, and the widest is the half-trace `_peak_offsets`
    # searched. A fixed millivolt floor would silently widen the calibration of
    # any laser whose feature is finer than it -- the characterization device calibrates to 1.5 mV.
    half_range_sweep_v = (
        _clamp(
            factors.half_range_margin * feature_half_width_v,
            2.0 * pts_to_v,
            ((n_points // 2) - 1) * pts_to_v,
        )
        if pts_to_v > 0.0
        else float(base.half_range_sweep_v)
    )

    # Re-measure excursions over the derived window so the calibrated thresholds
    # match what find_auto_lock_target will later see.
    half_range_pts = _half_range_to_points(
        half_range_sweep_v, n_points, sweep_amplitude_v
    )
    left_exc, right_exc = _excursions_for_slope(
        error, anchor, half_range_pts, slope_rising
    )
    pair = left_exc + right_exc
    stronger = max(left_exc, right_exc)
    weaker = min(left_exc, right_exc)
    symmetry = weaker / stronger if stronger > 1e-12 else 0.0

    settings = dataclasses.replace(base)
    settings.half_range_sweep_v = half_range_sweep_v
    settings.error_min = _clamp(factors.error_min_factor * pair, 0.0, 4.0)
    settings.symmetry_min = _clamp(factors.symmetry_margin * symmetry, 0.0, 0.9)
    settings.min_amplitude = _clamp(factors.min_amplitude_factor * pair, 0.0, 4.0)

    settings.allow_single_side = bool(allow_single_side)
    if allow_single_side:
        settings.single_error_min = _clamp(
            factors.single_error_min_factor * stronger, 0.0, 4.0
        )

    monitor_level: float | None = None
    settings.use_monitor = False
    if include_monitor and monitor is not None:
        mode = str(base.monitor_mode)
        locked_above = mode != "locked_below"
        # On-resonance extremum over the feature window + robust median baseline.
        on_res = _monitor_on_resonance(monitor, anchor, half_range_pts, locked_above)
        on_res = on_res if on_res is not None else 0.0
        baseline = _monitor_baseline(monitor)
        monitor_level = on_res
        # Directional contrast: positive when the monitor deviates the way monitor_mode
        # expects (peak above baseline / dip below).
        contrast = (on_res - baseline) if locked_above else (baseline - on_res)
        monitor_pp = max(0.0, float(np.max(monitor) - np.min(monitor)))
        # The monitor is a SAFETY check: the user asserts the feature's signature via
        # monitor_mode. Wrong direction or too-weak contrast -> fail loudly rather than
        # silently accepting it (don't auto-detect the direction).
        if contrast <= 0.0:
            other = "locked_below" if locked_above else "locked_above"
            verb = "peak above" if locked_above else "dip below"
            raise ValueError(
                f"monitor_mode is '{mode}' but the monitor does not {verb} the "
                f"off-resonance baseline on resonance. Set monitor_mode to '{other}', "
                "or you may be calibrating on the wrong feature."
            )
        if contrast < factors.monitor_min_contrast_frac * monitor_pp:
            raise ValueError(
                "Monitor contrast at the chosen feature is too weak "
                f"({contrast:.4f} < {factors.monitor_min_contrast_frac:.2f} * "
                f"{monitor_pp:.4f}). Disable use_monitor or pick a feature where the "
                "monitor clearly peaks/dips."
            )
        settings.use_monitor = True
        settings.monitor_mode = mode
        settings.monitor_threshold = _clamp(
            baseline + factors.monitor_threshold_factor * (on_res - baseline), 0.0, 4.0
        )

    target_voltage = _index_to_voltage(
        best_crossing_idx, n_points, float(sweep_center_v), float(sweep_amplitude_v)
    )

    # Self-check: the calibrated settings must actually lock this trace. Run the
    # detector on the original (unsmoothed) trace; it smooths internally with
    # settings.smooth_window_pts, matching what we used above.
    try:
        check = find_auto_lock_target(
            error_trace_v=error_raw,
            monitor_trace_v=monitor_raw,
            sweep_center_v=float(sweep_center_v),
            sweep_amplitude_v=float(sweep_amplitude_v),
            settings=settings,
            preferred_slope_rising=preferred_slope_rising,
            modulation_frequency_hz=modulation_frequency_hz,
        )
    except ValueError as exc:
        raise ValueError(
            "Calibration could not converge on the trace's dominant feature "
            f"({exc}). Adjust the sweep so the good crossing is the strongest one, "
            "then calibrate again."
        ) from exc
    # "Same crossing" tolerance: a zero crossing is a sharp, single-point feature,
    # so the calibrated and detected anchors should differ by at most a few points
    # (smoothing jitter). It must NOT scale with half_range_pts.
    converge_tol = max(8, 2 * int(settings.smooth_window_pts))
    if abs(check.target_index - anchor) > converge_tol:
        raise ValueError(
            "Calibration could not converge on the trace's dominant feature "
            "(the detector selected a different crossing). Adjust the sweep so the "
            "good crossing is the strongest one, then calibrate again."
        )

    detail = (
        f"Calibrated from trace (plot units): amplitude={amplitude_pp:.4f}, "
        f"feature half-width={feature_half_width_v:.4f} V, target={target_voltage:.4f} V, "
        f"smooth={settings.smooth_window_pts} pts."
    )

    return AutoLockCalibration(
        settings=settings,
        amplitude=float(amplitude_pp),
        feature_half_width_v=float(feature_half_width_v),
        target_index=int(anchor),
        target_voltage=float(target_voltage),
        target_slope_rising=bool(slope_rising),
        symmetry=float(symmetry),
        monitor_level=(float(monitor_level) if monitor_level is not None else None),
        hz_per_v=(float(check.hz_per_v) if check.hz_per_v is not None else None),
        detail=detail,
    )
