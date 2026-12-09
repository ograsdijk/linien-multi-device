"""Synchronized raw error-signal capture across several locked devices.

Each device records 16384 error-signal samples per block at 125 MHz /
2**decimation, the same raw mode the device's own PSD measurement uses. The
blocks of all devices start together, so their cross-spectrum (coherence)
can be computed afterwards:

1. pause every device and wait ``hold_s``: the board's acquisition loop
   sleeps 1 s after each read and then re-arms the scope, so after the hold
   it only spins on the pause flag and re-arms nothing;
2. continue every device at once (a barrier lines the calls up): continuing
   re-arms the scope, so each block starts at that call, give or take the
   trigger and the RPC latency;
3. take the first block each device sends after that.

Devices always go back to normal acquisition at the end, also on failure.
The lock itself is never touched; only what the scope records changes.
"""

from __future__ import annotations

import base64
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol

import numpy as np

FPGA_CLOCK_HZ = 125e6


class RawCaptureSession(Protocol):
    def raw_capture_begin(self, decimation: int) -> None: ...
    def raw_capture_pause(self) -> None: ...
    def raw_capture_continue(self) -> float: ...
    def raw_capture_wait(self, timeout_s: float) -> tuple[float, np.ndarray]: ...
    def raw_capture_end(self) -> None: ...


def capture_synchronized(
    sessions: Mapping[str, RawCaptureSession],
    *,
    decimation: int,
    blocks: int,
    hold_s: float = 1.2,
    timeout_s: float = 15.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Record ``blocks`` simultaneous raw blocks on every session."""
    keys = list(sessions)
    started: list[str] = []
    out: dict[str, list[dict[str, Any]]] = {key: [] for key in keys}
    with ThreadPoolExecutor(max_workers=len(keys)) as pool:

        def each(fn):
            return dict(zip(keys, pool.map(lambda k: fn(k, sessions[k]), keys)))

        try:
            for key in keys:
                sessions[key].raw_capture_begin(decimation)
                started.append(key)
            for _ in range(blocks):
                each(lambda _k, s: s.raw_capture_pause())
                sleep(hold_s)
                barrier = threading.Barrier(len(keys))

                def go(_k, s, barrier=barrier):
                    barrier.wait(timeout=timeout_s)
                    return s.raw_capture_continue()

                t_continue = each(go)
                got = each(lambda _k, s: s.raw_capture_wait(timeout_s))
                for key in keys:
                    received, samples = got[key]
                    out[key].append(
                        {
                            "t_continue": t_continue[key],
                            "t_received": received,
                            "n": int(samples.size),
                            "data": base64.b64encode(
                                samples.astype("<i2").tobytes()
                            ).decode("ascii"),
                        }
                    )
        finally:
            errors = []
            for key in started:
                try:
                    sessions[key].raw_capture_end()
                except Exception as exc:  # noqa: BLE001 (restore the others regardless)
                    errors.append(f"{key}: {exc}")
            if errors:
                raise RuntimeError("Restoring normal acquisition failed: " + "; ".join(errors))
    return {
        "decimation": decimation,
        "dt_s": (2**decimation) / FPGA_CLOCK_HZ,
        "dtype": "<i2",
        "units": "adc_counts",
        "devices": out,
    }
