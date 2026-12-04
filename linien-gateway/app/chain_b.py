"""Chain B of a Linien 2f server (linien-server 2.1.0+2f and later).

On 2f gateware, chain B can demodulate FAST IN 1 (`fast_b_input = 1`, outside
dual-channel mode). The server then sends chain B's output as
`secondary_demod_signal` (and `secondary_demod_signal_quadrature`) instead of
`monitor_signal`. Stock servers never send these keys.

`normalize_chain_b` maps that output onto the names the gateway already handles,
once, where `to_plot` is decoded:

  - DC (`demodulation_multiplier_b = 0`): chain B passes the un-demodulated FAST IN 1
    level, i.e. the photodiode level (reflection or transmission). It becomes
    `monitor_signal`, so the monitor-based lock indicator, the auto-lock level
    check, the monitor history and the monitor statistics work unchanged. The
    quadrature is dropped (zero at the DC phase of 0).
  - 1f..5f: `chain_b_signal` and `chain_b_quadrature`, a demodulated signal. It is
    plotted, kept in lock records (role `chain_b`) and signal statistics, and the
    lock indicator's monitor check can threshold its mean (monitor_source
    `chain_b`, e.g. a 2f lock indicator); the auto-lock level check never uses it.
"""
from __future__ import annotations

from typing import Any

SECONDARY = "secondary_demod_signal"
SECONDARY_QUADRATURE = "secondary_demod_signal_quadrature"
CHAIN_B_SIGNAL = "chain_b_signal"
CHAIN_B_QUADRATURE = "chain_b_quadrature"


def normalize_chain_b(
    to_plot: dict[str, Any], multiplier_b: Any
) -> tuple[dict[str, Any], int | None]:
    """`to_plot` with chain B renamed, and chain B's demodulation multiplier
    (0 = DC), or None when the frame has no chain B output."""
    if SECONDARY not in to_plot:
        return to_plot, None
    try:
        multiplier = int(multiplier_b)
    except (TypeError, ValueError):
        multiplier = 1
    out = dict(to_plot)
    signal = out.pop(SECONDARY)
    quadrature = out.pop(SECONDARY_QUADRATURE, None)
    if multiplier == 0:
        out["monitor_signal"] = signal
    else:
        out[CHAIN_B_SIGNAL] = signal
        if quadrature is not None:
            out[CHAIN_B_QUADRATURE] = quadrature
    return out, multiplier
