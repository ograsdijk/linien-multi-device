"""What a board's Linien server version says about its gateware.

The ADC2-only 2f image (for a board with a broken FAST IN 1) reads FAST IN 2
wherever the normal image reads FAST IN 1. Its server wheel differs from the normal
one only in the version, which carries an extra "in2" local segment, e.g.
"2.1.0+2f.np2.in2" (see `gateware/build_2f` in the `ograsdijk/linien` fork).
"""
from __future__ import annotations

FAST_IN_1 = "in1"
FAST_IN_2 = "in2"


def primary_fast_input(server_version: str | None) -> str | None:
    """The fast input chain A reads: "in1", "in2", or None if the version is unknown."""
    if not server_version:
        return None
    _, _, local = server_version.partition("+")
    return FAST_IN_2 if FAST_IN_2 in local.lower().split(".") else FAST_IN_1
