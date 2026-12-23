"""The version each simulated board reports; the gateway reads its input from it."""

from __future__ import annotations

import pytest
from linien_sim.service import VirtualLinienControlService


@pytest.mark.parametrize(
    ("options", "version", "chain_b_switch"),
    [
        ({}, "2.1.0", False),
        ({"fast_b_mux": True}, "2.1.0+2f", True),
        ({"in2_only": True}, "2.1.0+2f.np2.in2", True),
    ],
)
def test_server_version(options, version, chain_b_switch):
    service = VirtualLinienControlService(username="u", password="p", no_auth=True, **options)
    assert service.exposed_get_server_version() == version
    assert hasattr(service.parameters, "fast_b_input") is chain_b_switch
