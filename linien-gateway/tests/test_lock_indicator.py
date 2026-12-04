from app.lock_indicator import LockIndicatorConfig, LockIndicatorEvaluator
from app.signal_stats import SignalStats, compute_signal_stats


def test_lock_indicator_returns_unknown_when_not_locked():
    evaluator = LockIndicatorEvaluator(LockIndicatorConfig())
    snapshot = evaluator.update(lock=False, stats=SignalStats(), now=1.0)
    assert snapshot["state"] == "unknown"
    assert "not_locked" in snapshot["reasons"]


def test_lock_indicator_marks_lost_when_control_is_stuck():
    config = LockIndicatorConfig(
        use_control=True,
        use_error=False,
        use_monitor=False,
        control_stuck_delta_counts=0,
        control_stuck_time_s=0.3,
    )
    evaluator = LockIndicatorEvaluator(config)
    stats = compute_signal_stats(
        {
            "error_signal": [0, 2, -2, 1, -1],
            "control_signal": [120, 120, 120, 120, 120],
        }
    )

    first = evaluator.update(lock=True, stats=stats, now=1.0)
    second = evaluator.update(lock=True, stats=stats, now=1.2)
    third = evaluator.update(lock=True, stats=stats, now=1.5)

    assert first["state"] in {"locked", "marginal", "lost"}
    assert second["state"] in {"locked", "marginal", "lost"}
    assert third["state"] == "lost"
    assert "control_stuck" in third["reasons"]


def test_lock_indicator_reaches_locked_when_signals_are_healthy():
    config = LockIndicatorConfig(
        good_hold_s=0.2,
        bad_hold_s=0.2,
        use_control=True,
        use_error=True,
        use_monitor=False,
        control_stuck_time_s=1.0,
        error_mean_abs_max_v=0.4,
        error_std_min_v=0.001,
        error_std_max_v=1.0,
    )
    evaluator = LockIndicatorEvaluator(config)
    stats = compute_signal_stats(
        {
            "error_signal": [-2200, -900, 0, 1100, 2200],
            "control_signal": [-120, -80, -40, 0, 60],
        }
    )

    evaluator.update(lock=True, stats=stats, now=2.0)
    snapshot = evaluator.update(lock=True, stats=stats, now=2.4)

    assert snapshot["state"] == "locked"
    assert snapshot["reasons"] == []


def test_disabled_indicator_does_not_consult_stats():
    """A disabled indicator reports unknown/disabled but leaves the stats
    pipeline untouched (stats are surfaced separately, not via the indicator)."""
    evaluator = LockIndicatorEvaluator(LockIndicatorConfig(enabled=False))
    stats = compute_signal_stats({"control_signal": [100, 100, 100]})
    snapshot = evaluator.update(lock=True, stats=stats, now=1.0)
    assert snapshot["state"] == "unknown"
    assert snapshot["reasons"] == ["disabled"]
    # control voltage is still meaningful and available from the stats object.
    assert stats.control_mean_v is not None


def _chain_b_indicator(**overrides):
    config = LockIndicatorConfig(
        good_hold_s=0.2,
        bad_hold_s=0.2,
        use_control=False,
        use_error=False,
        use_monitor=True,
        monitor_source="chain_b",
        monitor_mode="locked_above",
        monitor_threshold_v=0.01,
        **overrides,
    )
    return LockIndicatorEvaluator(config)


def _locked_2f_stats(chain_b_counts: float):
    from app.chain_b import CHAIN_B_SIGNAL

    return compute_signal_stats(
        {
            "error_signal": [-10, 0, 10],
            "control_signal": [-100, 0, 100],
            CHAIN_B_SIGNAL: [chain_b_counts] * 3,
        }
    )


def test_chain_b_above_threshold_reads_locked():
    evaluator = _chain_b_indicator()
    stats = _locked_2f_stats(0.02 * 8192)
    evaluator.update(lock=True, stats=stats, now=1.0)
    assert evaluator.update(lock=True, stats=stats, now=1.3)["state"] == "locked"


def test_chain_b_below_threshold_reads_lost():
    evaluator = _chain_b_indicator()
    stats = _locked_2f_stats(0.0)
    evaluator.update(lock=True, stats=stats, now=1.0)
    snapshot = evaluator.update(lock=True, stats=stats, now=1.3)
    assert snapshot["state"] == "lost"
    assert "chain_b_below_threshold" in snapshot["reasons"]


def test_missing_chain_b_skips_the_check_instead_of_failing_the_lock():
    """Demod B at DC (chain B arrives as the monitor) or chain B off FAST IN 1:
    a locked laser must not read lost, or auto-relock would relock it."""
    evaluator = _chain_b_indicator()
    stats = compute_signal_stats(
        {"error_signal": [0], "control_signal": [0], "monitor_signal": [8192]}
    )
    evaluator.update(lock=True, stats=stats, now=1.0)
    snapshot = evaluator.update(lock=True, stats=stats, now=1.3)
    assert snapshot["state"] == "locked"
    assert snapshot["reasons"] == []
    assert snapshot["metrics"]["monitor_check_skipped"] is True


def test_present_chain_b_clears_the_skip_flag():
    evaluator = _chain_b_indicator()
    snapshot = evaluator.update(lock=True, stats=_locked_2f_stats(0.02 * 8192), now=1.0)
    assert snapshot["metrics"]["monitor_check_skipped"] is False


def test_missing_monitor_still_fails_with_the_monitor_source():
    evaluator = _chain_b_indicator()
    evaluator.set_config({**evaluator.get_config(), "monitor_source": "monitor"})
    snapshot = evaluator.update(lock=True, stats=_locked_2f_stats(0.02 * 8192), now=1.0)
    assert "missing_monitor_signal" in snapshot["reasons"]


def test_monitor_source_is_the_default_and_validated():
    assert LockIndicatorConfig().monitor_source == "monitor"
    assert LockIndicatorConfig.from_mapping({"monitor_source": "chain_b"}).monitor_source == "chain_b"
    assert LockIndicatorConfig.from_mapping({"monitor_source": "bogus"}).monitor_source == "monitor"
    assert LockIndicatorConfig.from_mapping({}).monitor_source == "monitor"


def test_api_schema_accepts_the_monitor_source():
    import pytest
    from pydantic import ValidationError

    from app.schemas import LockIndicatorConfig as LockIndicatorConfigBody

    assert LockIndicatorConfigBody(monitor_source="chain_b").monitor_source == "chain_b"
    with pytest.raises(ValidationError):
        LockIndicatorConfigBody(monitor_source="bogus")


def test_default_monitor_source_is_not_written_to_disk():
    """Older gateways forbid unknown keys in this block; only a chain B source
    (which they cannot honour anyway) is stored."""
    from app.main import _storable_config
    from app.device_config_store import CONFIG_LOCK_INDICATOR

    default = LockIndicatorConfig().to_dict()
    assert "monitor_source" not in _storable_config(CONFIG_LOCK_INDICATOR, default)
    chain_b = {**default, "monitor_source": "chain_b"}
    assert _storable_config(CONFIG_LOCK_INDICATOR, chain_b)["monitor_source"] == "chain_b"
    assert _storable_config("auto_relock_config", {"monitor_source": "monitor"}) == {
        "monitor_source": "monitor"
    }
