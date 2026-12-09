from __future__ import annotations

from typing import Any, Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DeviceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: Optional[str] = None
    name: str = ""
    host: str = ""
    port: int = 18862
    username: str = ""
    password: str = ""
    parameters: Dict[str, Any] = Field(default_factory=dict)


class DeviceOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str
    name: str
    host: str
    port: int
    username: str
    password: str
    parameters: Dict[str, Any]


class DevicePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    password: Optional[str] = None
    parameters: Optional[Dict[str, Any]] = None


class RestoreSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Only these parameters (default: every restorable one that differs).
    names: Optional[list[str]] = None


class ParamUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: Any
    write_registers: bool = True


class RangeSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x0: int = Field(ge=0, le=2047)
    x1: int = Field(ge=0, le=2047)


class SimultaneousSweepIn(BaseModel):
    """Start a sweep on an explicit set of devices at roughly the same time.

    Unconnected device keys are silently skipped (reported in the response).
    """

    model_config = ConfigDict(extra="forbid")
    device_keys: list[str] = Field(min_length=1)
    # 0..15; applied to ALL selected devices before starting. None = leave each as-is.
    sweep_speed: Optional[int] = Field(default=None, ge=0, le=15)
    # Force a logic_sweep_run 0->1 edge so every device restarts its ramp from center.
    restart_from_center: bool = True


class SimultaneousAcquireIn(BaseModel):
    """Acquire one sweep trace from each of an explicit set of devices.

    Non-intrusive: captures the next complete trace from devices that are
    already sweeping. Unconnected/locked/timed-out devices are reported under
    `skipped` rather than failing the whole batch.
    """

    model_config = ConfigDict(extra="forbid")
    device_keys: list[str] = Field(min_length=1)
    # Per-device wait for one complete sweep. None = auto from each sweep_speed.
    timeout_s: Optional[float] = Field(default=None, gt=0, le=60)


class DeviceKeysIn(BaseModel):
    """A bare set of device keys for batch control actions."""

    model_config = ConfigDict(extra="forbid")
    device_keys: list[str] = Field(min_length=1)


class StartPsdAcquisition(BaseModel):
    """Start a server-side broadband PSD measurement on a single device.

    The device must already be locked. None leaves the device's current value.
    `algorithm`: 0 = Welch, 1 = LPSD. `max_decimation` trades run time for the
    lowest resolvable frequency (higher = slower, reaches lower frequencies).
    """

    model_config = ConfigDict(extra="forbid")
    algorithm: Optional[int] = Field(default=None, ge=0, le=1)
    max_decimation: Optional[int] = Field(default=None, ge=1, le=32)


class SimultaneousStartPsd(StartPsdAcquisition):
    """Start a PSD measurement on an explicit set of devices in parallel.

    Each device runs the acquisition on its own CPU, so the batch starts them
    concurrently. Unconnected/unlocked devices are reported under `skipped`
    rather than failing the whole batch.
    """

    device_keys: list[str] = Field(min_length=1)


class RawCaptureIn(BaseModel):
    """Record simultaneous raw error-signal blocks on a few locked devices.

    Each block is 16384 samples at 125 MHz / 2**decimation (12 = 32.8 us,
    0.54 s per block). Meant for cross-device coherence; see raw_capture.py.
    """

    model_config = ConfigDict(extra="forbid")
    device_keys: list[str] = Field(min_length=1, max_length=4)
    decimation: int = Field(default=12, ge=0, le=20)
    blocks: int = Field(default=20, ge=1, le=60)


class AutoLockScanSettings(BaseModel):
    # Amplitude thresholds are in PLOT units (the fixed ADC_SCALE/V display scale, same as
    # the plotted traces, ~±1 full scale); half_range_sweep_v is sweep volts (x-axis).
    # Defaults are reasonable starting points — calibration sets real values. Field
    # names/defaults must match the engine dataclass (auto_lock_scan.py); the parity test
    # enforces this.
    model_config = ConfigDict(extra="forbid")
    signal_type: Literal["pdh", "dispersive"] = "pdh"
    allow_single_side: bool = False
    use_monitor: bool = False
    monitor_mode: Literal["locked_above", "locked_below"] = "locked_above"
    half_range_sweep_v: float = Field(
        default=0.08, ge=0.0, le=2.0,
        description="Lobe-measurement window half-width, sweep volts (x-axis).",
    )
    error_min: float = Field(
        default=0.08, ge=0.0, le=4.0,
        description="Min feature peak-to-peak (plot units).",
    )
    symmetry_min: float = Field(
        default=0.2, ge=0.0, le=1.0,
        description="Min weaker/stronger lobe ratio (dimensionless).",
    )
    min_signal_scan_fraction: float = Field(
        default=1.0 / 6.0, ge=0.0, le=1.0,
        description=(
            "Smallest share of the scan span the whole PDH error signal "
            "(sideband to sideband) may occupy before the scan is treated as "
            "too wide to lock from and is narrowed around the target first. "
            "Its reciprocal over two is the longest centre move this allows, in "
            "signal widths: 1/6 means three. 0 disables the test."
        ),
    )
    max_center_step_signal_widths: float = Field(
        default=1.0, ge=0.0, le=20.0,
        description=(
            "Largest centre step a refinement stage may take, in whole "
            "error-signal widths (sideband to sideband). Bounds the step by the "
            "distance to the next feature rather than by the scan width. "
            "Ignored when no sideband spacing was measured."
        ),
    )
    hysteresis_per_volt_lower: float = Field(
        default=0.085, ge=0.0, le=0.5,
        description=(
            "Piezo hysteresis: after a scan-geometry change a feature's apparent "
            "position shifts by -h * dL sweep volts, dL being the change in the "
            "LOWER scan endpoint (centre - amplitude). Used to pre-compensate "
            "refinement centre moves and to identity-check the tracked candidate. "
            "0 disables the compensation."
        ),
    )
    hysteresis_tolerance_per_volt: float = Field(
        default=0.015, ge=0.0, le=1.0,
        description=(
            "Prediction tolerance per volt of lower-endpoint change; the accepted "
            "window around the predicted position is this * |dL| + hysteresis_floor_v."
        ),
    )
    hysteresis_floor_v: float = Field(
        default=0.015, ge=0.0, le=1.0,
        description="Constant part of the hysteresis prediction tolerance, sweep volts.",
    )
    hysteresis_max_extra_tolerance_v: float = Field(
        default=0.03, ge=0.0, le=1.0,
        description=(
            "Ceiling on the extra window a staged step/lock caller may add via "
            "`selected.extra_tolerance_v`, sweep volts, used only when no "
            "sideband spacing is known at the frame (with one, the window is "
            "capped at 0.8 * spacing instead)."
        ),
    )
    single_error_min: float = Field(
        default=0.1, ge=0.0, le=4.0,
        description="Min stronger single lobe when single-side allowed (plot units).",
    )
    min_amplitude: float = Field(
        default=0.01, ge=0.0, le=4.0,
        description="Whole-trace dead-signal floor (plot units).",
    )
    smooth_window_pts: int = Field(default=5, ge=1, le=301)
    monitor_threshold: float = Field(
        default=0.1, ge=0.0, le=4.0,
        description="Monitor (PD) level at the lock point (plot units, positive).",
    )


class AutoLockScanResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_index: int
    target_voltage: float
    target_slope_rising: bool
    score: float
    left_excursion: float
    right_excursion: float
    pair_excursion: float
    symmetry: float
    monitor_level: Optional[float] = None
    hz_per_v: Optional[float] = None
    sideband_offset_v: Optional[float] = None
    # PDH discriminator slope at the carrier crossing, plot units per MHz.
    # AutoLockScanResult.to_dict() always emits this key, and the model forbids
    # extras, so leaving it undeclared made every successful auto_lock_scan fail
    # response validation with a 500 -- after the lock had already started.
    discriminator_slope_v_per_mhz: Optional[float] = None
    # Optional so payloads from before these fields existed stay valid. See
    # AutoLockScanResult in auto_lock_scan.py for the exact definitions
    # (feature_amplitude in particular: PDH lobe peak-to-peak on the
    # unsmoothed trace, independent of `score`).
    feature_amplitude: Optional[float] = None
    sideband_offset_samples: Optional[float] = None
    monitor_contrast: Optional[float] = None
    crossing_index: Optional[float] = None
    # How discriminator_slope_v_per_mhz was measured ("dispersion_fit" or the
    # "linear_fit" fallback) and the fitted carrier width in samples. Declared
    # for the same extra="forbid" reason as discriminator_slope_v_per_mhz.
    discriminator_slope_method: Optional[str] = None
    carrier_width_samples: Optional[float] = None
    detail: Optional[str] = None
    # A trajectory-aware run records every temporary geometry and detection so
    # operators can see when scan-history motion, rather than a bad lock point,
    # drove the refinement.
    refinement: Optional[dict[str, Any]] = None
    # Host-side duration of the final register write/start-lock RPC calls.
    # This does not claim to measure physical lock engagement.
    handover_command_timing: Optional[dict[str, Any]] = None
    # Identifies this attempt's lock-acquisition record (one per attempt).
    # Optional so clients and payloads that predate it stay valid.
    lock_acquisition_id: Optional[str] = None


class StagedAutolockSelected(BaseModel):
    """Locates a candidate on a specific, previously-returned frame.

    The staged API never re-detects to find `target_index` -- the run keeps
    the candidate list of the frame it belongs to (see `StagedAutolockRun` in
    session.py) -- so `frame_id` must be the run's current latest frame or the
    request is refused (409, stale).
    """

    model_config = ConfigDict(extra="forbid")
    frame_id: int
    target_index: int
    # Extra hysteresis-window allowance the caller wants on top of the base
    # `tolerance_v` (e.g. laser drift between frames). Capped server-side, see
    # StagedAutolockHysteresis. 0 (default) enforces the base window exactly.
    extra_tolerance_v: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)


class StagedAutolockGeometry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    center_v: float
    amplitude_v: float


class AutoLockCandidatesHysteresisSettings(BaseModel):
    """The read-only `hysteresis_settings` block on every `auto_lock_candidates`
    response: the device's effective auto-lock hysteresis model (the active
    staged run's settings, else stored settings merged with the request body),
    so a caller can predict ``-h_per_volt * delta_lower_v`` for a geometry change
    made outside a staged run. Field for field ``hysteresis_per_volt_lower``,
    ``hysteresis_tolerance_per_volt``, ``hysteresis_floor_v`` and
    ``hysteresis_max_extra_tolerance_v`` of `AutoLockScanSettings`. Documentation
    and contract test only: the endpoint returns a plain dict of this shape.
    """

    model_config = ConfigDict(extra="forbid")
    h_per_volt: float
    tolerance_per_volt: float
    floor_v: float
    max_extra_tolerance_v: float


class StagedAutolockHysteresis(BaseModel):
    """The `hysteresis` block on every staged `begin`/`step` response.

    The signed piezo-hysteresis prediction for THIS step's geometry change: a
    feature's apparent position shifts by ``predicted_shift_v = -h_per_volt *
    delta_lower_v``, ``delta_lower_v`` being the change in the LOWER scan
    endpoint ``(center_v - amplitude_v)`` from ``old_geometry`` to
    ``new_geometry``. The caller's next selection must lie within
    ``tolerance_v = hysteresis_tolerance_per_volt * |delta_lower_v| +
    hysteresis_floor_v`` of ``previous target + predicted_shift_v`` or the
    next `step`/`lock` refuses it (422). ``begin`` and a ``done`` step moved
    nothing: ``delta_lower_v`` and ``predicted_shift_v`` are 0.0 and
    ``tolerance_v`` is just the floor. Documentation and contract test only:
    the staged endpoints return plain dicts of this shape.

    ``tolerance_v`` is the BASE tolerance, and is what the per-candidate
    ``identity_ok`` annotation uses (it cannot know the caller's extra). The
    window actually enforced on a selection is ``tolerance_v +
    selected.extra_tolerance_v``, capped for slip safety: at ``0.8 *
    sideband_offset_v`` (total window) when a spacing is known at the frame,
    else at ``tolerance_v + hysteresis_max_extra_tolerance_v``. It never drops
    below ``tolerance_v``. The response of the step that judged a selection
    reports it as ``applied_window_v`` (null when that call judged nothing:
    the first step of a run) and in full as ``selection_window``.
    """

    model_config = ConfigDict(extra="forbid")
    h_per_volt: float
    delta_lower_v: float
    predicted_shift_v: float
    tolerance_v: float
    old_geometry: StagedAutolockGeometry
    new_geometry: StagedAutolockGeometry
    # Only on `step` responses: the window enforced on the selection that
    # call consumed (see the class docstring), and its breakdown.
    applied_window_v: Optional[float] = None
    selection_window: Optional[dict[str, Any]] = None


class StagedAutolockBeginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: Optional[AutoLockScanSettings] = None
    ttl_s: float = Field(default=60.0, gt=0.0, le=3600.0)


class StagedAutolockRenewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ttl_s: float = Field(default=60.0, gt=0.0, le=3600.0)


class StagedAutolockStepRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selected: StagedAutolockSelected


class StagedAutolockLockRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selected: StagedAutolockSelected


class AutoLockCalibrateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_monitor: bool = False
    allow_single_side: bool = False


class AutoLockCalibrationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: AutoLockScanSettings
    amplitude: float
    feature_half_width_v: float
    target_index: int
    target_voltage: float
    target_slope_rising: bool
    symmetry: float
    monitor_level: Optional[float] = None
    hz_per_v: Optional[float] = None
    detail: Optional[str] = None


class AutoRelockConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    trigger_hold_s: float = Field(default=0.8, ge=0.05, le=120.0)
    verify_hold_s: float = Field(default=1.2, ge=0.05, le=120.0)
    cooldown_s: float = Field(default=8.0, ge=0.0, le=600.0)
    unlocked_trace_timeout_s: float = Field(default=2.0, ge=0.1, le=120.0)
    max_attempts: int = Field(default=2, ge=1, le=50)


class AutoRelockStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    state: Literal["idle", "lost_pending", "waiting_unlocked_trace", "verifying", "cooldown"] = "idle"
    attempts: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=2, ge=1)
    cooldown_remaining_s: float = Field(default=0.0, ge=0.0)
    last_trigger_at: Optional[float] = None
    last_attempt_at: Optional[float] = None
    last_success_at: Optional[float] = None
    last_failure_at: Optional[float] = None
    last_lock_acquisition_id: Optional[str] = None
    last_error: Optional[str] = None


class AutoRelockState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: AutoRelockConfig
    status: AutoRelockStatus


class AutoRelockEnabledUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class LockAcceptanceSettings(BaseModel):
    """How close the refinement walk must land, and how long it waits.

    Voltages are derived, not configured: the acceptance window comes from the
    calibrated feature width, because a lock succeeds whenever the DC point
    lands between the two lobe extrema. Field names/defaults must match the
    engine dataclass (lock_acceptance.py); the parity test enforces this.
    """

    model_config = ConfigDict(extra="forbid")
    capture_fraction: float = Field(
        default=0.5, ge=0.0, le=4.0,
        description=(
            "Acceptance window as a fraction of the calibrated feature half-width "
            "(auto-lock half_range_sweep_v)."
        ),
    )
    max_correction_span: float = Field(
        default=4.0, ge=0.0, le=64.0,
        description=(
            "Reject a re-detection further than this many feature half-widths out "
            "as a neighbouring crossing. Used when no sideband offset is known. "
            "0 disables the guard entirely rather than rejecting everything."
        ),
    )
    settle_ms: int = Field(
        default=300, ge=0, le=60000,
        description=(
            "Dwell after a sweep-geometry write before the trace is believed, and "
            "the configured duration used by one-shot drift projection. Physical "
            "lock-engagement duration is not measured by the gateway."
        ),
    )


class LockIndicatorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    bad_hold_s: float = Field(default=1.0, ge=0.05, le=120.0)
    good_hold_s: float = Field(default=2.0, ge=0.05, le=120.0)
    use_control: bool = True
    control_stuck_delta_counts: int = Field(default=0, ge=0)
    control_stuck_time_s: float = Field(default=1.5, ge=0.05, le=120.0)
    control_rail_threshold_v: float = Field(default=0.9, ge=0.0, le=2.0)
    control_rail_hold_s: float = Field(default=1.0, ge=0.05, le=120.0)
    use_error: bool = True
    error_mean_abs_max_v: float = Field(default=0.2, ge=0.0, le=5.0)
    error_std_min_v: float = Field(default=0.001, ge=0.0, le=5.0)
    error_std_max_v: float = Field(default=0.8, ge=0.0, le=5.0)
    use_monitor: bool = False
    monitor_mode: Literal["locked_above", "locked_below"] = "locked_above"
    monitor_threshold_v: float = 0.0
    # monitor: the monitor signal; chain_b: chain B demodulated at a harmonic
    # (2f server with chain B on FAST IN 1).
    monitor_source: Literal["monitor", "chain_b"] = "monitor"

    @model_validator(mode="after")
    def _validate_error_std_bounds(self):
        if self.error_std_max_v < self.error_std_min_v:
            raise ValueError("error_std_max_v must be >= error_std_min_v")
        return self


class LoggingStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    interval: float = Field(ge=0.1, le=3600.0)


class LoggingParamUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class LoggingParamsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    names: list[str] = Field(default_factory=list)


class InfluxCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    org: str
    token: str
    bucket: str
    measurement: str


class StopTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    use_new_parameters: bool = False


class GroupIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    device_keys: list[str] = Field(default_factory=list)
    auto_include: bool = False


class GroupOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str
    name: str
    device_keys: list[str]
    auto_include: bool = False


class GroupPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = None
    device_keys: Optional[list[str]] = None
    auto_include: Optional[bool] = None


class GroupOrderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keys: list[str] = Field(default_factory=list)


class PostgresManualLockConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=5432, ge=1, le=65535)
    database: str = "experiment_db"
    user: str = "admin"
    # Write-only. Responses carry "" plus password_set; a blank password in a
    # PUT keeps the stored one.
    password: str = ""
    password_set: Optional[bool] = None
    sslmode: Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"] = "prefer"
    connect_timeout_s: float = Field(default=3.0, ge=0.1, le=120.0)
    # PostgreSQL schema holding the lock-acquisition tables.
    db_schema: str = Field(default="linien", pattern=r"^[a-z_][a-z0-9_]{0,62}$")
    # Local spool retention (records awaiting or already sent to PostgreSQL).
    spool_max_records: int = Field(default=10_000, ge=100, le=1_000_000)
    spool_max_age_days: float = Field(default=30.0, ge=1.0, le=3650.0)


class PostgresManualLockStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool = False
    last_test_ok: Optional[bool] = None
    last_test_at: Optional[float] = None
    last_write_ok: Optional[bool] = None
    last_write_at: Optional[float] = None
    last_error: Optional[str] = None
    enqueued_count: int = 0
    write_ok_count: int = 0
    write_error_count: int = 0
    dropped_count: int = 0
    queue_size: int = 0
    # Local spool: awaiting first send / backing off after a temporary
    # failure / acknowledged by PostgreSQL / rejected permanently.
    pending_count: int = 0
    retrying_count: int = 0
    persisted_count: int = 0
    failed_count: int = 0
    schema_ok: Optional[bool] = None
    schema_error: Optional[str] = None


class PostgresManualLockState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: PostgresManualLockConfig
    status: PostgresManualLockStatus


class LogEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    ts: float
    level: int = Field(ge=0)
    level_name: str
    device_key: Optional[str] = None
    source: str
    code: Optional[str] = None
    message: str
    details: Dict[str, Any] = Field(default_factory=dict)


class LogTailResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[LogEntry]
