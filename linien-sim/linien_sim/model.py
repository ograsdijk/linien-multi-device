from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np
from linien_common.common import N_POINTS

from .parameters import MHZ_UNIT, VPP_UNIT
from .serrodyne import SerrodyneConfig, serrodyne_order_weights_and_offsets

ADC_SCALE = 8192.0
OFFSET_SCALE = 8191.0


def _clip(value: float, low: float, high: float) -> float:
    return float(min(high, max(low, value)))


def _to_adc(values: np.ndarray | float) -> np.ndarray:
    arr = np.asarray(values, dtype=float)
    return np.clip(np.rint(arr * ADC_SCALE), -8191, 8191).astype(np.int32)


def _convert_channel_mixing_value(value: int) -> tuple[int, int]:
    if value <= 0:
        a_value = 128
        b_value = 128 + value
    else:
        a_value = 127 - value
        b_value = 128
    return a_value, b_value


@dataclass
class SimulatorStatus:
    lock: bool
    laser_detuning_v: float
    disturbance_offset_v: float
    control_output_v: float
    effective_detuning_v: float
    noise_sigma_v: float
    drift_v_per_s: float
    walk_sigma_v_sqrt_s: float
    monitor_mode: str
    modulation_hz: float
    modulation_amp_vpp: float
    linewidth_hz: float
    linewidth_v: float
    fsr_hz: float
    scan_hz_per_v: float
    detuning_jitter_v: float


def _chain_b_on_fast_in_1(params: Any) -> bool:
    """2f server with chain B on FAST IN 1 (never in dual-channel mode)."""
    fast_b_input = getattr(params, "fast_b_input", None)
    return (
        fast_b_input is not None
        and int(fast_b_input.value) == 1
        and not bool(params.dual_channel.value)
    )


class VirtualPdhModel:
    def __init__(self, seed: int = 0) -> None:
        self.rng = np.random.default_rng(seed)
        # Locked residual error noise is dominated by detuning jitter through the
        # steep PDH slope, not the electronics floor. These give a locked
        # error-signal std of ~1.5-2 mV (clearly quieter than the previous level,
        # yet above the lock indicator's 1 mV "dead-trace" floor).
        self.noise_sigma_v = 0.005
        self.drift_v_per_s = 0.0
        self.walk_sigma_v_sqrt_s = 0.003
        self.detuning_jitter_v = 0.00012

        self.monitor_mode = "reflection"
        self.laser_detuning_v = 0.0
        self.disturbance_offset_v = 0.0
        self.control_output_v = 0.0
        self.control_bias_v = 0.0
        self.pid_integrator = 0.0
        self.prev_error_v = 0.0
        self.last_effective_detuning_v = 0.0
        # Physical actuator bandwidth: the control command reaches the actuator
        # through a one-pole low-pass at this frequency. This sets the loop's
        # phase lag, so the closed loop develops a servo bump and finally
        # oscillates as the gains rise (a real, timestep-independent effect).
        # Far above the ~20 Hz frame rate, so the live per-frame lock behaviour
        # is unchanged; it only shapes the high-rate error spectrum / stability.
        self.actuator_pole_hz = 2500.0
        self.actuator_v = 0.0
        # White error-noise floor for the PSD, as a sample-rate-INDEPENDENT
        # amplitude spectral density (V/Sqrt[Hz]); see simulate_loop_series.
        self.psd_white_asd_v = 1.5e-4

        self.ramp_remaining_v = 0.0
        self.ramp_rate_v_per_s = 0.0

        self.linewidth_v = 0.01
        self.linewidth_hz = 200_000.0
        self.fsr_hz = 1_000_000_000.0
        self.scan_hz_per_v = 1.0
        self.input_mirror_r = 0.99
        self.end_mirror_r = 0.99
        self._recalculate_cavity_from_linewidth()
        self.mod_index_per_vpp = 0.9
        self.control_limit_v = 1.0
        self.actuator_gain = 0.9

        # Optional imperfect-serrodyne order model (spec §C3). Disabled by
        # default: `_pdh_error`/`_monitor_signal` then compute exactly the
        # single-order signal as before this feature existed.
        self.serrodyne = SerrodyneConfig()

    def _electronics_noise(
        self,
        *,
        size: int | tuple[int, ...] | None = None,
    ) -> np.ndarray | float:
        # Keep this as a comparatively small floor so detuning jitter dominates
        # error fluctuations near steep PDH slopes.
        scale = self.noise_sigma_v * 0.08
        if size is None:
            return float(scale * self.rng.normal())
        return scale * self.rng.normal(size=size)

    @property
    def _laser_with_disturbance(self) -> float:
        return self.laser_detuning_v + self.disturbance_offset_v

    def set_seed(self, seed: int) -> None:
        self.rng = np.random.default_rng(seed)

    def set_noise_sigma(self, sigma_v: float) -> None:
        self.noise_sigma_v = max(0.0, float(sigma_v))

    def set_drift(self, drift_v_per_s: float) -> None:
        self.drift_v_per_s = float(drift_v_per_s)

    def set_walk_sigma(self, sigma_v_per_sqrt_s: float) -> None:
        self.walk_sigma_v_sqrt_s = max(0.0, float(sigma_v_per_sqrt_s))

    def set_detuning_jitter(self, sigma_v: float) -> None:
        self.detuning_jitter_v = max(0.0, float(sigma_v))

    def configure_serrodyne(
        self,
        *,
        enabled: bool | None = None,
        frequency_hz: float | None = None,
        rf_power_dbm: float | None = None,
        orders: Sequence[int] | None = None,
        sweep_frequency_sign: int | None = None,
        use_power_dependence: bool | None = None,
        p_opt_dbm: float | None = None,
        weight_sigma_db: float | None = None,
        desired_peak_weight: float | None = None,
        asymmetry_ratio: float | None = None,
        carrier_floor_weight: float | None = None,
        carrier_growth_per_db2: float | None = None,
        second_order_floor_weight: float | None = None,
        second_order_growth_per_db2: float | None = None,
        fixed_base_weights: dict[int, float] | None = None,
    ) -> None:
        """Update the imperfect-serrodyne order model. Any argument left as
        ``None`` keeps its current value. See `SerrodyneConfig` for the exact
        weight formulas."""
        cfg = self.serrodyne
        if enabled is not None:
            cfg.enabled = bool(enabled)
        if frequency_hz is not None:
            cfg.frequency_hz = max(0.0, float(frequency_hz))
        if rf_power_dbm is not None:
            cfg.rf_power_dbm = float(rf_power_dbm)
        if orders is not None:
            cfg.orders = tuple(int(n) for n in orders)
        if sweep_frequency_sign is not None:
            cfg.sweep_frequency_sign = 1 if int(sweep_frequency_sign) >= 0 else -1
        if use_power_dependence is not None:
            cfg.use_power_dependence = bool(use_power_dependence)
        if p_opt_dbm is not None:
            cfg.p_opt_dbm = float(p_opt_dbm)
        if weight_sigma_db is not None:
            cfg.weight_sigma_db = max(1e-6, float(weight_sigma_db))
        if desired_peak_weight is not None:
            cfg.desired_peak_weight = max(0.0, float(desired_peak_weight))
        if asymmetry_ratio is not None:
            cfg.asymmetry_ratio = max(0.0, float(asymmetry_ratio))
        if carrier_floor_weight is not None:
            cfg.carrier_floor_weight = max(0.0, float(carrier_floor_weight))
        if carrier_growth_per_db2 is not None:
            cfg.carrier_growth_per_db2 = max(0.0, float(carrier_growth_per_db2))
        if second_order_floor_weight is not None:
            cfg.second_order_floor_weight = max(0.0, float(second_order_floor_weight))
        if second_order_growth_per_db2 is not None:
            cfg.second_order_growth_per_db2 = max(
                0.0, float(second_order_growth_per_db2)
            )
        if fixed_base_weights is not None:
            cfg.fixed_base_weights = {int(k): float(v) for k, v in fixed_base_weights.items()}

    def _recalculate_cavity_from_linewidth(self) -> None:
        self.scan_hz_per_v = self.linewidth_hz / max(self.linewidth_v, 1e-6)
        finesse = self.fsr_hz / max(self.linewidth_hz, 1.0)
        y = (-math.pi + math.sqrt((math.pi * math.pi) + (4.0 * finesse * finesse))) / (
            2.0 * finesse
        )
        self.input_mirror_r = _clip(y, 0.0, 0.99999)
        self.end_mirror_r = self.input_mirror_r

    def set_linewidth_hz(self, linewidth_hz: float) -> None:
        linewidth = float(linewidth_hz)
        if not math.isfinite(linewidth) or linewidth <= 0:
            raise ValueError("linewidth_hz must be > 0")
        self.linewidth_hz = max(100.0, linewidth)
        self._recalculate_cavity_from_linewidth()

    def set_linewidth_v(self, linewidth_v: float) -> None:
        linewidth = float(linewidth_v)
        if not math.isfinite(linewidth) or linewidth <= 0:
            raise ValueError("linewidth_v must be > 0")
        self.linewidth_v = max(1e-5, linewidth)
        self._recalculate_cavity_from_linewidth()

    def set_fsr_hz(self, fsr_hz: float) -> None:
        fsr = float(fsr_hz)
        if not math.isfinite(fsr) or fsr <= 0:
            raise ValueError("fsr_hz must be > 0")
        self.fsr_hz = max(1_000.0, fsr)
        self._recalculate_cavity_from_linewidth()

    def initialize_control_from_sweep_center(self, sweep_center_v: float) -> None:
        target_voltage = float(sweep_center_v)
        if not math.isfinite(target_voltage):
            return
        gain = max(abs(self.actuator_gain), 1e-6)
        desired_control = target_voltage / gain
        self.control_output_v = _clip(
            desired_control,
            -self.control_limit_v,
            self.control_limit_v,
        )
        # Preserve the lock handover operating point as PID feedforward bias.
        self.control_bias_v = self.control_output_v
        self.actuator_v = self.control_output_v
        self.pid_integrator = 0.0
        self.prev_error_v = 0.0
        self.last_effective_detuning_v = self._laser_with_disturbance - (
            self.control_output_v * self.actuator_gain
        )

    def set_monitor_mode(self, mode: str) -> None:
        mode = mode.strip().lower()
        if mode not in {"reflection", "transmission"}:
            raise ValueError("monitor mode must be 'reflection' or 'transmission'")
        self.monitor_mode = mode

    def step_disturbance(self, delta_v: float) -> None:
        self.disturbance_offset_v += float(delta_v)

    def kick_detuning(self, delta_v: float) -> None:
        self.laser_detuning_v = _clip(self.laser_detuning_v + float(delta_v), -1.2, 1.2)

    def schedule_ramp(self, delta_v: float, duration_s: float) -> None:
        delta = float(delta_v)
        duration = float(duration_s)
        if duration <= 0:
            self.step_disturbance(delta)
            return
        self.ramp_remaining_v = delta
        self.ramp_rate_v_per_s = delta / duration

    @staticmethod
    def _j0(x: float) -> float:
        x2 = x * x
        return (
            1.0
            - x2 / 4.0
            + (x2 * x2) / 64.0
            - (x2 * x2 * x2) / 2304.0
            + (x2 * x2 * x2 * x2) / 147456.0
        )

    @staticmethod
    def _j1(x: float) -> float:
        x2 = x * x
        return (
            x / 2.0
            - (x * x2) / 16.0
            + (x * x2 * x2) / 384.0
            - (x * x2 * x2 * x2) / 18432.0
        )

    def _cavity_reflection(self, detuning_hz: np.ndarray | float) -> np.ndarray:
        detuning_arr = np.asarray(detuning_hz, dtype=float)
        phase = 2.0 * math.pi * detuning_arr / max(self.fsr_hz, 1.0)
        exp_term = np.exp(1j * phase)
        numerator = self.input_mirror_r - (self.end_mirror_r * exp_term)
        denominator = 1.0 - (self.input_mirror_r * self.end_mirror_r * exp_term)
        return numerator / denominator

    def _cavity_transmission_power(self, detuning_hz: np.ndarray | float) -> np.ndarray:
        detuning_arr = np.asarray(detuning_hz, dtype=float)
        phase = 2.0 * math.pi * detuning_arr / max(self.fsr_hz, 1.0)
        exp_full = np.exp(1j * phase)
        exp_half = np.exp(0.5j * phase)
        transmission_prefactor = math.sqrt(max(0.0, 1.0 - (self.input_mirror_r**2))) * (
            math.sqrt(max(0.0, 1.0 - (self.end_mirror_r**2)))
        )
        denominator = 1.0 - (self.input_mirror_r * self.end_mirror_r * exp_full)
        field = transmission_prefactor * exp_half / denominator
        return np.abs(field) ** 2

    def _modulation_frequency_hz(self, raw_modulation: Any) -> float:
        value = float(raw_modulation)
        return max(0.0, (value / MHZ_UNIT) * 1_000_000.0)

    def _modulation_amplitude_vpp(self, raw_modulation_amp: Any) -> float:
        return max(0.0, float(raw_modulation_amp) / VPP_UNIT)

    def _pdh_error_single_order(
        self,
        detuning_v: np.ndarray | float,
        *,
        modulation_hz: float,
        modulation_vpp: float,
        demod_phase_deg: float,
        demod_multiplier: float,
    ) -> np.ndarray:
        detuning_hz = np.asarray(detuning_v, dtype=float) * self.scan_hz_per_v
        sideband_hz = max(1.0, modulation_hz)
        harmonic = max(1.0, float(demod_multiplier))
        harmonic_gain = 1.0 if harmonic <= 1.0 else (1.0 / (harmonic**2.2))
        beta = _clip(modulation_vpp * self.mod_index_per_vpp, 0.0, 2.8)
        j0 = self._j0(beta)
        j1 = self._j1(beta)
        r0 = self._cavity_reflection(detuning_hz)
        rp = self._cavity_reflection(detuning_hz + sideband_hz)
        rm = self._cavity_reflection(detuning_hz - sideband_hz)
        demod_complex = r0 * np.conj(rp) - np.conj(r0) * rm
        phase = math.radians(demod_phase_deg)
        mixed = (np.real(demod_complex) * math.cos(phase)) + (
            np.imag(demod_complex) * math.sin(phase)
        )
        return 2.0 * harmonic_gain * j0 * j1 * mixed

    def _monitor_signal_single_order(
        self, detuning_v: np.ndarray | float, *, modulation_hz: float, modulation_vpp: float
    ) -> np.ndarray:
        detuning_hz = np.asarray(detuning_v, dtype=float) * self.scan_hz_per_v
        sideband_hz = max(1.0, modulation_hz)
        beta = _clip(modulation_vpp * self.mod_index_per_vpp, 0.0, 2.8)
        j0 = self._j0(beta)
        j1 = self._j1(beta)

        if self.monitor_mode == "reflection":
            r0 = self._cavity_reflection(detuning_hz)
            rp = self._cavity_reflection(detuning_hz + sideband_hz)
            rm = self._cavity_reflection(detuning_hz - sideband_hz)
            power = (j0 * j0) * np.abs(r0) ** 2 + (j1 * j1) * (
                np.abs(rp) ** 2 + np.abs(rm) ** 2
            )
        else:
            t0 = self._cavity_transmission_power(detuning_hz)
            tp = self._cavity_transmission_power(detuning_hz + sideband_hz)
            tm = self._cavity_transmission_power(detuning_hz - sideband_hz)
            power = (j0 * j0) * t0 + (j1 * j1) * (tp + tm)

        return 1.6 * (power - 0.5)

    def _serrodyne_order_sum(
        self,
        single_order_fn: Any,
        detuning_v: np.ndarray | float,
        **kwargs: Any,
    ) -> np.ndarray:
        """S(detuning) = sum_n w_n(P) * single_order_fn(detuning + offset_n),
        reusing the existing single-order PDH/monitor computation for every
        order (spec §C3). `offset_n` (Hz, internal detuning coordinate) comes
        from `serrodyne_feature_offsets_hz`; converting it to the same units
        as `detuning_v` divides by `scan_hz_per_v` so the shift lands at the
        correct sweep-voltage location.
        """
        cfg = self.serrodyne
        weights, offsets_hz = serrodyne_order_weights_and_offsets(
            cfg.rf_power_dbm, cfg.frequency_hz, cfg
        )
        detuning_arr = np.asarray(detuning_v, dtype=float)
        scan_hz_per_v = max(self.scan_hz_per_v, 1e-9)
        total: np.ndarray | None = None
        for n in cfg.orders:
            weight = weights.get(n, 0.0)
            if weight == 0.0:
                continue
            # `single_order_fn`'s own crossing is at argument==0, i.e. at
            # `detuning == -shift`. To place that crossing at `offset_n` (the
            # physically-derived feature location) the shift must be the
            # NEGATIVE of the offset.
            shift_v = -offsets_hz.get(n, 0.0) / scan_hz_per_v
            contribution = weight * single_order_fn(detuning_arr + shift_v, **kwargs)
            total = contribution if total is None else total + contribution
        if total is None:
            return np.zeros_like(detuning_arr)
        return total

    def _pdh_error(
        self,
        detuning_v: np.ndarray | float,
        *,
        modulation_hz: float,
        modulation_vpp: float,
        demod_phase_deg: float,
        demod_multiplier: float,
    ) -> np.ndarray:
        kwargs = dict(
            modulation_hz=modulation_hz,
            modulation_vpp=modulation_vpp,
            demod_phase_deg=demod_phase_deg,
            demod_multiplier=demod_multiplier,
        )
        if not self.serrodyne.enabled:
            return self._pdh_error_single_order(detuning_v, **kwargs)
        return self._serrodyne_order_sum(
            self._pdh_error_single_order, detuning_v, **kwargs
        )

    def _monitor_signal(
        self, detuning_v: np.ndarray | float, *, modulation_hz: float, modulation_vpp: float
    ) -> np.ndarray:
        kwargs = dict(modulation_hz=modulation_hz, modulation_vpp=modulation_vpp)
        if not self.serrodyne.enabled:
            return self._monitor_signal_single_order(detuning_v, **kwargs)
        return self._serrodyne_order_sum(
            self._monitor_signal_single_order, detuning_v, **kwargs
        )

    @staticmethod
    def _apply_invert_and_offset(
        signal: np.ndarray,
        *,
        invert: bool,
        offset_bits: float,
    ) -> np.ndarray:
        adjusted = -signal if invert else signal
        return adjusted + (float(offset_bits) / OFFSET_SCALE)

    def _channel_error_and_quadrature(
        self,
        detuning_v: np.ndarray | float,
        *,
        modulation_hz: float,
        modulation_vpp: float,
        demod_phase_deg: float,
        demod_multiplier: float,
        invert: bool,
        offset_bits: float,
    ) -> tuple[np.ndarray, np.ndarray]:
        error = self._pdh_error(
            detuning_v,
            modulation_hz=modulation_hz,
            modulation_vpp=modulation_vpp,
            demod_phase_deg=demod_phase_deg,
            demod_multiplier=demod_multiplier,
        )
        quadrature = self._pdh_error(
            detuning_v,
            modulation_hz=modulation_hz,
            modulation_vpp=modulation_vpp,
            demod_phase_deg=demod_phase_deg + 90.0,
            demod_multiplier=demod_multiplier,
        )
        return (
            self._apply_invert_and_offset(
                error,
                invert=invert,
                offset_bits=offset_bits,
            ),
            self._apply_invert_and_offset(
                quadrature,
                invert=invert,
                offset_bits=offset_bits,
            ),
        )

    def _combine_dual_error(
        self,
        error_a: np.ndarray,
        error_b: np.ndarray,
        *,
        channel_mixing: int,
        combined_offset: float,
    ) -> np.ndarray:
        a_factor, b_factor = _convert_channel_mixing_value(int(channel_mixing))
        combined = ((a_factor * error_a) + (b_factor * error_b)) / 256.0
        return combined + (float(combined_offset) / OFFSET_SCALE)

    def _combined_error_signal(
        self,
        detuning_v: np.ndarray | float,
        params: Any,
        *,
        apply_target_slope: bool = True,
    ) -> np.ndarray:
        modulation_hz = self._modulation_frequency_hz(params.modulation_frequency.value)
        modulation_vpp = self._modulation_amplitude_vpp(params.modulation_amplitude.value)

        error_a, _ = self._channel_error_and_quadrature(
            detuning_v,
            modulation_hz=modulation_hz,
            modulation_vpp=modulation_vpp,
            demod_phase_deg=float(params.demodulation_phase_a.value),
            demod_multiplier=float(params.demodulation_multiplier_a.value),
            invert=bool(params.invert_a.value),
            offset_bits=float(params.offset_a.value),
        )
        if bool(params.dual_channel.value):
            error_b, _ = self._channel_error_and_quadrature(
                detuning_v,
                modulation_hz=modulation_hz,
                modulation_vpp=modulation_vpp,
                demod_phase_deg=float(params.demodulation_phase_b.value),
                demod_multiplier=float(params.demodulation_multiplier_b.value),
                invert=bool(params.invert_b.value),
                offset_bits=float(params.offset_b.value),
            )
            combined = self._combine_dual_error(
                error_a,
                error_b,
                channel_mixing=int(params.channel_mixing.value),
                combined_offset=float(params.combined_offset.value),
            )
        else:
            combined = error_a

        if apply_target_slope and not bool(params.target_slope_rising.value):
            combined = -combined
        return np.asarray(combined, dtype=float)

    def _apply_ramp(self, dt_s: float) -> None:
        if abs(self.ramp_remaining_v) <= 1e-12 or abs(self.ramp_rate_v_per_s) <= 1e-12:
            return
        step = self.ramp_rate_v_per_s * dt_s
        if abs(step) >= abs(self.ramp_remaining_v):
            self.disturbance_offset_v += self.ramp_remaining_v
            self.ramp_remaining_v = 0.0
            self.ramp_rate_v_per_s = 0.0
            return
        self.disturbance_offset_v += step
        self.ramp_remaining_v -= step

    def _advance_environment(self, dt_s: float) -> None:
        self._apply_ramp(dt_s)
        walk = self.walk_sigma_v_sqrt_s * math.sqrt(max(dt_s, 1e-6)) * self.rng.normal()
        self.laser_detuning_v = _clip(
            self.laser_detuning_v + (self.drift_v_per_s * dt_s) + walk, -1.2, 1.2
        )

    def _advance_pid(self, dt_s: float, params: Any) -> None:
        effective_detuning = self._laser_with_disturbance - (
            self.actuator_v * self.actuator_gain
        )
        effective_detuning_for_error = effective_detuning + (
            self.detuning_jitter_v * self.rng.normal()
        )
        error = float(
            self._combined_error_signal(effective_detuning_for_error, params)
        )
        error += float(self._electronics_noise())

        kp = float(params.p.value) / 2200.0
        ki = float(params.i.value) / 5000.0
        kd = float(params.d.value) / 10000.0

        # Keep integral authority consistent with output rails.
        # A fixed small integrator clamp creates an artificial ceiling (for example ~0.3)
        # even when control_output has not reached its true +/- control_limit_v bounds.
        if abs(ki) > 1e-9:
            integrator_limit = min(
                200.0,
                max(1.5, self.control_limit_v / abs(ki)),
            )
        else:
            integrator_limit = 1.5
        i_prev = self.pid_integrator
        i_candidate = _clip(
            self.pid_integrator + (error * dt_s),
            -integrator_limit,
            integrator_limit,
        )
        derivative = (error - self.prev_error_v) / max(dt_s, 1e-4)
        # Positive error should drive the actuator toward lower detuning.
        # The plant relation is: effective_detuning = laser - control * gain.
        # Therefore controller sign must be positive for negative feedback.
        control_candidate = (
            self.control_bias_v + kp * error + ki * i_candidate + kd * derivative
        )
        saturated_high = control_candidate > self.control_limit_v
        saturated_low = control_candidate < -self.control_limit_v
        drives_further_high = saturated_high and (error > 0)
        drives_further_low = saturated_low and (error < 0)
        if drives_further_high or drives_further_low:
            self.pid_integrator = i_prev
            control = self.control_bias_v + kp * error + ki * i_prev + kd * derivative
        else:
            self.pid_integrator = i_candidate
            control = control_candidate
        self.control_output_v = _clip(control, -self.control_limit_v, self.control_limit_v)
        # Actuator follows the control command through its one-pole bandwidth.
        # At the ~20 Hz frame rate the pole is effectively instantaneous, so this
        # leaves the live lock behaviour unchanged; it matters at the high sample
        # rates used by simulate_error_series.
        decay = math.exp(-2.0 * math.pi * max(1.0, self.actuator_pole_hz) * max(dt_s, 0.0))
        self.actuator_v = decay * self.actuator_v + (1.0 - decay) * self.control_output_v
        self.prev_error_v = error
        self.last_effective_detuning_v = effective_detuning_for_error

    def advance(self, dt_s: float, params: Any) -> None:
        self._advance_environment(dt_s)
        if bool(params.lock.value):
            self._advance_pid(dt_s, params)
        else:
            self.pid_integrator *= 0.9
            self.control_output_v *= 0.85
            self.actuator_v *= 0.85
            self.last_effective_detuning_v = self._laser_with_disturbance

    def _discriminator_slope(self, params: Any) -> float:
        """Local d(error)/d(detuning) of the PDH discriminant at the lock point."""
        d = max(self.linewidth_v * 0.05, 1e-4)
        samples = self._combined_error_signal(np.array([d, -d], dtype=float), params)
        return float((samples[0] - samples[1]) / (2.0 * d))

    def simulate_loop_series(
        self, params: Any, fs: float, n_samples: int
    ) -> tuple[np.ndarray, np.ndarray]:
        """Run the closed loop at sample rate ``fs`` for ``n_samples`` and return
        (residual_detuning, error) time series in volts.

        Uses the SAME control law and gain scaling as `_advance_pid`, plus the
        physical actuator pole, so the spectrum responds to P/I/D the way the
        live lock does: the integrator suppresses low-frequency drift, a servo
        bump grows near the loop bandwidth, and the loop oscillates once the
        gains are too aggressive. Runs on local copies of the live state (the
        live model keeps advancing independently).
        """
        n = int(n_samples)
        fs = float(fs)
        if n <= 0 or fs <= 0.0:
            empty = np.zeros(max(0, n), dtype=float)
            return empty, empty.copy()
        # Anti-alias by oversampling low-rate bands then boxcar-decimating to fs,
        # mimicking the device's per-decimation anti-alias filter. Without this,
        # the servo bump near the actuator pole folds into bands whose Nyquist is
        # below it, producing spurious steps where the stitched segments meet.
        pole = max(1.0, self.actuator_pole_hz)
        osr = 1
        while (fs * osr) / 2.0 < 2.0 * pole and osr < 16:
            osr *= 2
        fs_int = fs * osr
        n_int = n * osr
        dt = 1.0 / fs_int
        slope = self._discriminator_slope(params)
        if abs(slope) < 1e-9:
            slope = 1e-9 if slope >= 0 else -1e-9
        kp = float(params.p.value) / 2200.0
        ki = float(params.i.value) / 5000.0
        kd = float(params.d.value) / 10000.0
        gain = self.actuator_gain
        climit = self.control_limit_v
        bias = self.control_bias_v
        decay = math.exp(-2.0 * math.pi * pole * dt)
        if abs(ki) > 1e-9:
            ilim = min(200.0, max(1.5, climit / abs(ki)))
        else:
            ilim = 1.5
        laser = float(self._laser_with_disturbance)
        act = float(self.actuator_v)
        integ = float(self.pid_integrator)
        prev_e = float(self.prev_error_v)
        drift_step = self.drift_v_per_s * dt
        walk_step = self.walk_sigma_v_sqrt_s * math.sqrt(dt)
        # White error noise as a sample-rate-INDEPENDENT ASD, so every decimation
        # shares the same floor and the segments stitch smoothly (a fixed
        # per-sample std would make the floor scale as 1/sqrt(fs) -> big steps).
        white_std = self.psd_white_asd_v * math.sqrt(fs_int / 2.0)
        disc_w = max(self.linewidth_v, 1e-4)  # PDH discriminant capture half-width
        wn = self.rng.standard_normal(n_int)
        en = self.rng.standard_normal(n_int)
        detun = np.empty(n_int, dtype=float)
        err = np.empty(n_int, dtype=float)
        for k in range(n_int):
            laser += drift_step + walk_step * wn[k]
            eff = laser - act * gain
            detun[k] = eff
            # Dispersive PDH discriminant: ~linear near resonance but rolls back
            # toward zero far off it. An unstable loop therefore swings *through*
            # resonance (a large oscillating error -> big PSD), instead of pinning
            # at a DC rail (which would collapse the AC PSD). Still clipped to the
            # +/-1 V ADC range.
            disc = slope * eff / (1.0 + (eff / disc_w) ** 2)
            e = disc + white_std * en[k]
            if e > 1.0:
                e = 1.0
            elif e < -1.0:
                e = -1.0
            err[k] = e
            i_cand = integ + e * dt
            if i_cand > ilim:
                i_cand = ilim
            elif i_cand < -ilim:
                i_cand = -ilim
            deriv = (e - prev_e) / dt if kd != 0.0 else 0.0
            control_candidate = bias + kp * e + ki * i_cand + kd * deriv
            if (control_candidate > climit and e > 0.0) or (
                control_candidate < -climit and e < 0.0
            ):
                u = bias + kp * e + ki * integ + kd * deriv  # hold integrator
            else:
                integ = i_cand
                u = control_candidate
            if u > climit:
                u = climit
            elif u < -climit:
                u = -climit
            act = decay * act + (1.0 - decay) * u
            prev_e = e
        if osr > 1:
            # Boxcar anti-alias decimation down to the requested fs.
            detun = detun.reshape(n, osr).mean(axis=1)
            err = err.reshape(n, osr).mean(axis=1)
        return detun, err

    def _build_unlocked_plot(self, params: Any) -> dict[str, np.ndarray]:
        center = float(params.sweep_center.value)
        amplitude = max(0.001, float(params.sweep_amplitude.value))
        if bool(params.sweep_pause.value):
            sweep_axis = np.full(N_POINTS, center, dtype=float)
        else:
            sweep_axis = np.linspace(center - amplitude, center + amplitude, N_POINTS)
        detuning = sweep_axis - self._laser_with_disturbance
        detuning = detuning + (self.detuning_jitter_v * self.rng.normal(size=N_POINTS))

        modulation_hz = self._modulation_frequency_hz(params.modulation_frequency.value)
        modulation_vpp = self._modulation_amplitude_vpp(params.modulation_amplitude.value)

        error_a, quad_a = self._channel_error_and_quadrature(
            detuning,
            modulation_hz=modulation_hz,
            modulation_vpp=modulation_vpp,
            demod_phase_deg=float(params.demodulation_phase_a.value),
            demod_multiplier=float(params.demodulation_multiplier_a.value),
            invert=bool(params.invert_a.value),
            offset_bits=float(params.offset_a.value),
        )

        noise_a = np.asarray(self._electronics_noise(size=N_POINTS), dtype=float)
        plot_data: dict[str, np.ndarray] = {
            "error_signal_1": _to_adc(error_a + noise_a),
            "error_signal_1_quadrature": _to_adc(quad_a + noise_a),
        }

        if bool(params.dual_channel.value):
            error_b, quad_b = self._channel_error_and_quadrature(
                detuning,
                modulation_hz=modulation_hz,
                modulation_vpp=modulation_vpp,
                demod_phase_deg=float(params.demodulation_phase_b.value),
                demod_multiplier=float(params.demodulation_multiplier_b.value),
                invert=bool(params.invert_b.value),
                offset_bits=float(params.offset_b.value),
            )
            noise_b = np.asarray(self._electronics_noise(size=N_POINTS), dtype=float)
            plot_data["error_signal_2"] = _to_adc(error_b + noise_b)
            plot_data["error_signal_2_quadrature"] = _to_adc(quad_b + noise_b)
        elif _chain_b_on_fast_in_1(params):
            sig_b, quad_b = self._chain_b_fast_in_1(
                detuning, params, modulation_hz=modulation_hz, modulation_vpp=modulation_vpp
            )
            noise_b = np.asarray(self._electronics_noise(size=N_POINTS), dtype=float)
            plot_data["secondary_demod_signal"] = _to_adc(sig_b + noise_b)
            plot_data["secondary_demod_signal_quadrature"] = _to_adc(quad_b + noise_b)
        else:
            monitor = self._monitor_signal(
                detuning,
                modulation_hz=modulation_hz,
                modulation_vpp=modulation_vpp,
            )
            monitor_noise = np.asarray(
                self._electronics_noise(size=N_POINTS), dtype=float
            )
            plot_data["monitor_signal"] = _to_adc(monitor + monitor_noise)
        return plot_data

    def _build_locked_plot(self, params: Any) -> dict[str, np.ndarray | float]:
        n = N_POINTS
        control_noise = np.asarray(self._electronics_noise(size=n), dtype=float) * 0.2

        modulation_hz = self._modulation_frequency_hz(params.modulation_frequency.value)
        modulation_vpp = self._modulation_amplitude_vpp(params.modulation_amplitude.value)

        detuning_series = self.last_effective_detuning_v + (
            self.detuning_jitter_v * self.rng.normal(size=n)
        )
        error_a, _ = self._channel_error_and_quadrature(
            detuning_series,
            modulation_hz=modulation_hz,
            modulation_vpp=modulation_vpp,
            demod_phase_deg=float(params.demodulation_phase_a.value),
            demod_multiplier=float(params.demodulation_multiplier_a.value),
            invert=bool(params.invert_a.value),
            offset_bits=float(params.offset_a.value),
        )
        noise_a = np.asarray(self._electronics_noise(size=n), dtype=float)
        error_a = error_a + noise_a

        if bool(params.dual_channel.value):
            error_b, _ = self._channel_error_and_quadrature(
                detuning_series,
                modulation_hz=modulation_hz,
                modulation_vpp=modulation_vpp,
                demod_phase_deg=float(params.demodulation_phase_b.value),
                demod_multiplier=float(params.demodulation_multiplier_b.value),
                invert=bool(params.invert_b.value),
                offset_bits=float(params.offset_b.value),
            )
            noise_b = np.asarray(self._electronics_noise(size=n), dtype=float)
            error_b = error_b + noise_b
            error_series = self._combine_dual_error(
                error_a,
                error_b,
                channel_mixing=int(params.channel_mixing.value),
                combined_offset=float(params.combined_offset.value),
            )
        else:
            error_series = error_a

        if not bool(params.target_slope_rising.value):
            error_series = -error_series

        control_series = self.control_output_v + control_noise
        data: dict[str, np.ndarray | float] = {
            "error_signal": _to_adc(error_series),
            "control_signal": _to_adc(control_series),
        }
        if _chain_b_on_fast_in_1(params):
            sig_b, quad_b = self._chain_b_fast_in_1(
                detuning_series,
                params,
                modulation_hz=modulation_hz,
                modulation_vpp=modulation_vpp,
            )
            noise_b = np.asarray(self._electronics_noise(size=n), dtype=float)
            data["secondary_demod_signal"] = _to_adc(sig_b + noise_b)
            data["secondary_demod_signal_quadrature"] = _to_adc(quad_b + noise_b)
        elif not bool(params.dual_channel.value):
            monitor_series = self._monitor_signal(
                detuning_series,
                modulation_hz=modulation_hz,
                modulation_vpp=modulation_vpp,
            )
            monitor_series = monitor_series + np.asarray(
                self._electronics_noise(size=n), dtype=float
            )
            data["monitor_signal"] = _to_adc(monitor_series)
        if bool(params.pid_on_slow_enabled.value):
            data["slow_control_signal"] = float(np.mean(control_series) * ADC_SCALE)
        return data

    def _chain_b_fast_in_1(
        self,
        detuning_v: np.ndarray,
        params: Any,
        *,
        modulation_hz: float,
        modulation_vpp: float,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Chain B demodulating FAST IN 1 (2f server): the photodiode chain A sees.

        Multiplier 0 (DC) passes the photodiode level, scaled by cos/sin of the
        demodulation phase as the gateware's multiplier-0 demodulator does; the
        monitor model stands in for that level. Higher multipliers use the same
        harmonic approximation as dual-channel chain B."""
        multiplier = int(params.demodulation_multiplier_b.value)
        phase_deg = float(params.demodulation_phase_b.value)
        if multiplier == 0:
            level = self._monitor_signal(
                detuning_v, modulation_hz=modulation_hz, modulation_vpp=modulation_vpp
            )
            phase = math.radians(phase_deg)
            return (
                self._apply_invert_and_offset(
                    level * math.cos(phase),
                    invert=bool(params.invert_b.value),
                    offset_bits=float(params.offset_b.value),
                ),
                level * math.sin(phase),
            )
        return self._channel_error_and_quadrature(
            detuning_v,
            modulation_hz=modulation_hz,
            modulation_vpp=modulation_vpp,
            demod_phase_deg=phase_deg,
            demod_multiplier=float(multiplier),
            invert=bool(params.invert_b.value),
            offset_bits=float(params.offset_b.value),
        )

    def build_plot(self, params: Any) -> dict[str, np.ndarray | float]:
        if bool(params.lock.value):
            return self._build_locked_plot(params)
        return self._build_unlocked_plot(params)

    @staticmethod
    def build_signal_stats(plot_data: dict[str, np.ndarray | float]) -> dict[str, float]:
        stats: dict[str, float] = {}
        for name, value in plot_data.items():
            if isinstance(value, np.ndarray):
                arr = np.asarray(value, dtype=float)
                stats[f"{name}_mean"] = float(np.mean(arr))
                stats[f"{name}_std"] = float(np.std(arr))
                stats[f"{name}_max"] = float(np.max(arr))
                stats[f"{name}_min"] = float(np.min(arr))
        return stats

    def snapshot(self, params: Any) -> SimulatorStatus:
        return SimulatorStatus(
            lock=bool(params.lock.value),
            laser_detuning_v=self.laser_detuning_v,
            disturbance_offset_v=self.disturbance_offset_v,
            control_output_v=self.control_output_v,
            effective_detuning_v=self.last_effective_detuning_v,
            noise_sigma_v=self.noise_sigma_v,
            drift_v_per_s=self.drift_v_per_s,
            walk_sigma_v_sqrt_s=self.walk_sigma_v_sqrt_s,
            monitor_mode=self.monitor_mode,
            modulation_hz=self._modulation_frequency_hz(params.modulation_frequency.value),
            modulation_amp_vpp=self._modulation_amplitude_vpp(params.modulation_amplitude.value),
            linewidth_hz=self.linewidth_hz,
            linewidth_v=self.linewidth_v,
            fsr_hz=self.fsr_hz,
            scan_hz_per_v=self.scan_hz_per_v,
            detuning_jitter_v=self.detuning_jitter_v,
        )
