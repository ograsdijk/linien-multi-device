export type Device = {
  key: string;
  name: string;
  host: string;
  port: number;
  username: string;
  password: string;
  parameters: Record<string, any>;
};

export type DiagnosisCategory =
  | 'recovering'
  | 'host_unreachable'
  | 'server_down_unknown'
  | 'rebooted'
  | 'server_crashed';

export type DiagnosisLockState =
  | 'locked'
  | 'unlocked'
  | 'likely_held'
  | 'lost'
  | 'unknown';

export type DeviceDiagnosis = {
  category: DiagnosisCategory;
  lock_state: DiagnosisLockState;
  message: string;
  probed_at?: number | null;
  uptime_s?: number | null;
  host_reachable?: boolean | null;
  server_running?: boolean | null;
  fpga_operating?: boolean | null;
  seconds_since_last_connected?: number | null;
  /** The board's kernel boot ID. A change between probes proves a reboot. */
  boot_id?: string | null;
};

// --- Board diagnostics ---------------------------------------------------

/**
 * One retained board/server transition. Kinds mirror the gateway's
 * once-per-transition log codes, so the timeline never fills with repeats of a
 * steady state. See linien-gateway/app/board_event_store.py.
 */
export type BoardEventKind =
  | 'disconnected'
  | 'diagnosis'
  | 'reboot_detected'
  | 'reboot_requested'
  | 'telemetry_offline'
  | 'telemetry_recovered'
  | 'persistent_log_enabled'
  | 'reset_cause_cleared'
  | 'stuck_capture_installed'
  | 'stuck_capture_removed'
  | 'storage_stalled'
  | 'storage_recovered'
  | 'stuck_threads'
  | 'journal_stopped'
  | 'journal_resumed';

export type BoardEvent = {
  ts: number;
  device_key: string;
  kind: BoardEventKind;
  detail: string;
  data?: Record<string, unknown>;
  boot_id?: string | null;
};

/** One command's worth of the diagnostics bundle. */
export type DiagnosticsSection = {
  name: string;
  title: string;
  command: string;
  output: string;
  /** Set when the command failed. `output` may still hold partial output. */
  error: string | null;
};

export type DiagnosticsBundle = {
  ok: boolean;
  error: string | null;
  collected_at: number;
  sections: DiagnosticsSection[];
  /**
   * Whether the board keeps logs across a reboot. `false` means the next crash
   * will again leave nothing behind; `null` means it could not be determined.
   */
  persistent_journal: boolean | null;
  /**
   * Decoded Zynq REBOOT_STATUS register, or null when the board could not be
   * read. The bits ACCUMULATE, so these are every cause recorded since the
   * register was last cleared -- not the last reset, and with no timestamp.
   * `power_on` is the POR bit being set; an empty register means only that
   * something cleared it, never that the board lost power.
   */
  reboot_status?: {
    value: number;
    causes: string[];
    watchdog: boolean;
    software_reboot: boolean;
    power_on: boolean;
    description: string;
  } | null;
  /**
   * The once-a-minute capture of threads stuck in the kernel. `installed` is
   * whether its timer is running; `reports` counts the reports on the board,
   * the newest of which is in the `stuck_tasks` section. Null when unread.
   * `last_run_ok` is systemd's view of the script's last run: false means it
   * is failing on this board (which also leaves no report), null that it has
   * not finished a run yet.
   */
  stuck_capture?: {
    installed: boolean;
    reports: number;
    latest: string | null;
    last_run_ok?: boolean | null;
    last_run_at?: string | null;
    last_run_result?: string | null;
  } | null;
};

export type DeviceRecovery = {
  operation_id: string;
  action: 'reboot';
  phase:
    | 'queued'
    | 'dispatching'
    | 'waiting_for_boot'
    | 'host_online'
    | 'completed'
    | 'failed'
    | 'cancelled';
  started_at: number;
  updated_at: number;
  error?: string | null;
};

// Red Pitaya (Zynq die) telemetry, served from the gateway's cache.
// 'unknown' means the gateway has not completed a poll yet; 'stale' means the
// last good sample is older than the staleness window and must not be shown
// as a live reading. See linien-gateway/app/rp_telemetry.py.
export type RpTelemetryState =
  | 'unknown'
  | 'not_installed'
  | 'running'
  | 'stopped'
  | 'offline'
  | 'stale'
  | 'error'
  | 'version_mismatch';

export type RpTelemetry = {
  state: RpTelemetryState;
  version?: string | null;
  bundled_version?: string | null;
  update_available?: boolean;
  installed?: boolean;
  port?: number | null;
  error?: string | null;
  /** The window the gateway uses to call a reading stale, in seconds. */
  stale_after_s?: number | null;
};

// Board health sampled on the same request as the temperature, so it ages by
// `rp_temperature_age_s` too. Every field is independently optional: a daemon
// older than 1.2.0 reports none of them, and one it could not read is omitted
// rather than sent as zero. See linien-gateway/app/rp_telemetry.py.
export type RpMetrics = {
  /** Busy percent over the gateway's polling interval, not an instant. */
  cpu_percent?: number | null;
  load1?: number | null;
  mem_total_kb?: number | null;
  mem_available_kb?: number | null;
  mem_used_percent?: number | null;
  uptime_s?: number | null;
  /** Free space on the board's root filesystem (the SD card). */
  root_free_kb?: number | null;
  /**
   * FPGA auxiliary rail in volts, nominally 1.8 V, from the PS XADC (daemon
   * 1.4.0+). A regulated output, not the board's +5 V input, and one sample
   * per poll: shows slow drift and board-to-board differences, not droops.
   */
  vccaux_v?: number | null;
  /**
   * The SD-card write probe (daemon 1.5.0+): one small synced write a minute.
   * `storage_busy_s` is how long the current write has waited (0 when idle);
   * `storage_stalled` is the gateway's verdict, and null for a daemon too old
   * to probe -- not a claim that the card is fine.
   */
  storage_busy_s?: number | null;
  storage_age_s?: number | null;
  storage_probe_ms?: number | null;
  storage_errno?: number | null;
  storage_stalled?: boolean | null;
  /**
   * The journal (daemon 1.6.0+): seconds since a journal file was last
   * written, the gateway's verdict (null for a daemon too old to look), and
   * journald's process state and kernel wait point.
   */
  journal_age_s?: number | null;
  journal_stopped?: boolean | null;
  journald_state?: string | null;
  journald_wchan?: string | null;
};

export type DeviceStatus = {
  // linien-server version of the board, and the fast input chain A reads: 'in2' on
  // the ADC2-only image. Null while disconnected or unreadable; older gateways omit them.
  server_version?: string | null;
  fast_input?: 'in1' | 'in2' | null;
  connected: boolean;
  connecting: boolean;
  last_error?: string | null;
  last_plot?: number | null;
  logging_active?: boolean | null;
  lock?: boolean | null;
  psd_running?: boolean | null;
  auto_relock?: AutoRelockStatus | null;
  // Seconds since the last plot frame (null if none yet), and whether the stream
  // is stale enough that auto-relock (if enabled) is effectively frozen.
  stream_age_s?: number | null;
  stalled?: boolean;
  diagnosis?: DeviceDiagnosis | null;
  recovery?: DeviceRecovery | null;
  // Red Pitaya die temperature in degrees Celsius and the epoch seconds it was
  // sampled at. The gateway sends a reading ONLY while rp_telemetry.state is
  // 'running'; every other state sends null rather than an old number.
  rp_temperature_c?: number | null;
  rp_temperature_sampled_at?: number | null;
  /** Age of the reading when the gateway sent it. Skew-proof, unlike the
   *  absolute sample time: the UI ages it locally from here. */
  rp_temperature_age_s?: number | null;
  rp_telemetry?: RpTelemetry | null;
  // Null both for a board whose daemon does not report metrics and for a state
  // that does not vouch for them -- a consumer never has to tell those apart.
  rp_metrics?: RpMetrics | null;
};

export type LockIndicatorConfig = {
  enabled: boolean;
  bad_hold_s: number;
  good_hold_s: number;
  use_control: boolean;
  control_stuck_delta_counts: number;
  control_stuck_time_s: number;
  control_rail_threshold_v: number;
  control_rail_hold_s: number;
  use_error: boolean;
  error_mean_abs_max_v: number;
  error_std_min_v: number;
  error_std_max_v: number;
  use_monitor: boolean;
  monitor_mode: 'locked_above' | 'locked_below';
  monitor_threshold_v: number;
  // What the monitor check reads: the monitor, or chain B demodulated at a
  // harmonic (2f server with chain B on FAST IN 1). Older gateways omit it.
  monitor_source?: 'monitor' | 'chain_b';
};

// Raw per-frame signal statistics (null when the source signal is absent or
// the device is unlocked). Computed independently of the lock indicator.
export type SignalStats = {
  control_mean_v?: number | null;
  control_std_v?: number | null;
  control_range_counts?: number | null;
  error_std_v?: number | null;
  error_mean_abs_v?: number | null;
  monitor_mean_v?: number | null;
  monitor_std_v?: number | null;
  chain_b_mean_v?: number | null;
  chain_b_std_v?: number | null;
};

export type LockIndicatorSnapshot = {
  state: 'unknown' | 'locked' | 'marginal' | 'lost';
  reasons: string[];
  // Indicator-owned state only. Raw signal stats live in PlotFrame.signal_stats.
  metrics: {
    control_stuck_s: number;
    control_rail_s: number;
    // Monitor check set to chain B, but no demodulated chain B in the frame.
    monitor_check_skipped?: boolean;
  };
  last_transition_at?: number | null;
};

export type PlotFrame = {
  type: 'plot_frame';
  lock: boolean;
  dual_channel: boolean;
  // Chain B's demodulation multiplier when it reads FAST IN 1 on a 2f server
  // (0 = DC, shown as the monitor); null/absent with stock routing.
  chain_b_multiplier?: number | null;
  // Series values may arrive as Array<number | null> (JSON path, with
  // nulls for missing samples) or Float32Array (binary path, with
  // NaN for missing samples). PlotPanel/OverviewPlotPanel's
  // writeSeriesInto handles both via its ArrayBuffer.isView branch.
  series: Record<string, Array<number | null> | Float32Array>;
  signal_power: { channel1?: number | null; channel2?: number | null };
  stats: { error_std?: number | null; control_std?: number | null };
  signal_stats?: SignalStats;
  lock_indicator?: LockIndicatorSnapshot;
  auto_relock?: AutoRelockStatus;
  lock_target?: number | null;
  x_label: string;
  x_unit: string;
};

export type AutoRelockConfig = {
  enabled: boolean;
  trigger_hold_s: number;
  verify_hold_s: number;
  cooldown_s: number;
  unlocked_trace_timeout_s: number;
  max_attempts: number;
};

export type AutoRelockStatus = {
  enabled: boolean;
  state: 'idle' | 'lost_pending' | 'waiting_unlocked_trace' | 'verifying' | 'cooldown';
  attempts: number;
  max_attempts: number;
  cooldown_remaining_s: number;
  last_trigger_at?: number | null;
  last_attempt_at?: number | null;
  last_success_at?: number | null;
  last_failure_at?: number | null;
  last_error?: string | null;
};

export type AutoRelockState = {
  config: AutoRelockConfig;
  status: AutoRelockStatus;
};

export type AutoLockScanSettings = {
  // Amplitude thresholds are in plot units (the fixed ADC_SCALE display scale, same as the
  // plotted traces, ~±1 full scale; NOT per-trace normalized). half_range_sweep_v is sweep
  // volts (x-axis); symmetry_min is a dimensionless ratio.
  signal_type: "pdh" | "dispersive";
  allow_single_side: boolean;
  use_monitor: boolean;
  monitor_mode: "locked_above" | "locked_below";
  half_range_sweep_v: number;
  error_min: number;
  symmetry_min: number;
  single_error_min: number;
  min_amplitude: number;
  smooth_window_pts: number;
  monitor_threshold: number;
  // Piezo hysteresis model: a feature's apparent position shifts by
  // -hysteresis_per_volt_lower * dL sweep volts after a geometry change, dL
  // being the change in the LOWER scan endpoint (centre - amplitude). A
  // tracked candidate must land within hysteresis_tolerance_per_volt * |dL| +
  // hysteresis_floor_v of the predicted position. Floor is sweep volts here
  // (the UI shows mV).
  hysteresis_per_volt_lower: number;
  hysteresis_tolerance_per_volt: number;
  hysteresis_floor_v: number;
  // Cap on the extra window a staged step/lock caller may ask for
  // (`extra_tolerance_v`) when no sideband spacing is known; sweep volts.
  hysteresis_max_extra_tolerance_v: number;
};

export type LockAcceptanceSettings = {
  // How close the refinement walk must land, and how long it waits. The
  // acceptance window is NOT a voltage here: it is capture_fraction x the
  // calibrated feature half-width (auto-lock half_range_sweep_v), because a lock
  // succeeds whenever the DC point lands between the two lobe extrema.
  capture_fraction: number;
  max_correction_span: number;
  settle_ms: number;
};

export type AutoLockScanResult = {
  target_index: number;
  target_voltage: number;
  target_slope_rising: boolean;
  score: number;
  left_excursion: number;
  right_excursion: number;
  pair_excursion: number;
  symmetry: number;
  monitor_level?: number | null;
  hz_per_v?: number | null;
  sideband_offset_v?: number | null;
  detail?: string | null;
  refinement?: {
    attempted: boolean;
    trigger?: string;
    original_center_v: number;
    original_amplitude_v: number;
    final_center_v?: number;
    final_amplitude_v?: number;
    initial_resolution_samples?: number;
    stages?: Array<{
      kind: string;
      center_v?: number;
      amplitude_v?: number;
      target_voltage?: number;
      resolution_samples?: number;
      detector?: string;
      sideband_offset_v?: number | null;
      consistent?: boolean;
      detail?: string;
      // Present on stages that narrowed or recentred: every constraint the
      // planner considered when it chose this stage's geometry.
      bounds?: {
        goal_v?: number;
        scheduled_v?: number;
        shift_capped_v?: number;
        crop_floor_v?: number;
        rail_v?: number;
      };
      rail_v?: number;
      next_amplitude_v?: number;
      width_shift_v?: number;
      center_shift_v?: number;
    }>;
    restored?: boolean;
    failure?: string;
  } | null;
};

export type AutoLockCalibrateRequest = {
  include_monitor: boolean;
  allow_single_side: boolean;
};

export type AutoLockCalibrationResult = {
  settings: AutoLockScanSettings;
  amplitude: number;
  feature_half_width_v: number;
  target_index: number;
  target_voltage: number;
  target_slope_rising: boolean;
  symmetry: number;
  monitor_level?: number | null;
  hz_per_v?: number | null;
  detail?: string | null;
};

export type DeviceGroup = {
  key: string;
  name: string;
  device_keys: string[];
  auto_include?: boolean;
};

export type ConfigUpdateName =
  | 'auto_lock_scan_settings'
  | 'lock_indicator_config'
  | 'auto_relock_config'
  | 'lock_acceptance_settings';

export type ConfigUpdateMessage = {
  type: 'config_update';
  config_name: ConfigUpdateName;
  value:
    | AutoLockScanSettings
    | LockIndicatorConfig
    | AutoRelockConfig
    | LockAcceptanceSettings;
};

export type StreamMessage =
  | { type: 'param_update'; name: string; value: any }
  // Coalesced form of many param_update messages, sent on stream handshake
  // and on device connect. See DeviceSession._publish_param_snapshot.
  | { type: 'param_snapshot'; params: Record<string, any> }
  | PlotFrame
  | ConfigUpdateMessage
  | ({ type: 'status' } & DeviceStatus);

// Mirrors the gateway's Literal["disable","allow","prefer","require",
// "verify-ca","verify-full"] (schemas.py PostgresManualLockConfig).
export type PostgresSslMode =
  | 'disable'
  | 'allow'
  | 'prefer'
  | 'require'
  | 'verify-ca'
  | 'verify-full';

export type PostgresManualLockConfig = {
  enabled: boolean;
  host: string;
  port: number;
  database: string;
  user: string;
  // Write-only: the gateway returns "" and reports password_set; saving a
  // blank password keeps the stored one.
  password: string;
  password_set?: boolean | null;
  sslmode: PostgresSslMode;
  connect_timeout_s: number;
  // PostgreSQL schema for the lock-acquisition tables (default "linien").
  db_schema?: string;
  spool_max_records?: number;
  spool_max_age_days?: number;
};

export type PostgresManualLockStatus = {
  active: boolean;
  last_test_ok?: boolean | null;
  last_test_at?: number | null;
  last_write_ok?: boolean | null;
  last_write_at?: number | null;
  last_error?: string | null;
  enqueued_count: number;
  write_ok_count: number;
  write_error_count: number;
  dropped_count: number;
  queue_size: number;
  // Local spool: awaiting send / backing off / acknowledged / rejected.
  pending_count?: number;
  retrying_count?: number;
  persisted_count?: number;
  failed_count?: number;
  schema_ok?: boolean | null;
  schema_error?: string | null;
};

export type PostgresManualLockState = {
  config: PostgresManualLockConfig;
  status: PostgresManualLockStatus;
};

export type PostgresManualLockTestResult = {
  ok: boolean;
  detail: string;
  state: PostgresManualLockState;
};

export type UiLogEntry = {
  id: string;
  ts: number;
  level: number;
  level_name: string;
  device_key?: string | null;
  source: string;
  code?: string | null;
  message: string;
  details: Record<string, any>;
};

export type LogsTailResponse = {
  entries: UiLogEntry[];
};

export type LogsStreamMessage = {
  type: 'log';
  entry: UiLogEntry;
};

// One point of a stitched PSD curve: frequency (Hz) and amplitude
// (V / Sqrt[Hz]). Both are linear values; the plot renders them on log axes.
export type PsdCurvePoint = {
  f: number;
  psd: number;
};

// One PSD measurement (partial or complete) as relayed by the gateway. The
// large raw `signals` are stripped server-side; only the ready-to-plot curve
// plus the PID gains / fitness metadata reach the browser.
export type PsdMeasurement = {
  device_key: string;
  uuid: string;
  time: number | null;
  p: number | null;
  i: number | null;
  d: number | null;
  // Band-limited integrated RMS of the error signal in Volts (sqrt(∫ASD²df)).
  rms_v: number | null;
  // Raw uncalibrated upstream sum; kept for export, not shown in the table.
  fitness: number | null;
  complete: boolean;
  curve: PsdCurvePoint[];
};

export type PsdStreamMessage = {
  type: 'psd';
  entry: PsdMeasurement;
};

export type PsdTailResponse = {
  entries: PsdMeasurement[];
};

export type ParamMeta = {
  name: string;
  restorable: boolean;
  loggable: boolean;
  log: boolean;
};

export type InfluxCredentials = {
  url: string;
  org: string;
  token: string;
  bucket: string;
  measurement: string;
};

/** One device's entry in the fleet-wide credentials response. */
export type InfluxCredentialsEntry = {
  connected: boolean;
  credentials: InfluxCredentials | null;
  error: string | null;
};

export type InfluxUpdateResult = {
  success: boolean;
  message: string;
};
