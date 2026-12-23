"""The board's server version, and the fast input it implies."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.linien_config import build_linien_config
from app.server_info import primary_fast_input
from app.session import DeviceSession
from app.stream import WebsocketManager


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("2.1.0", "in1"),
        ("2.1.0+2f", "in1"),
        ("2.1.0+2f.np2", "in1"),
        ("2.1.0+2f.np2.in2", "in2"),
        ("2.1.0+2f.in20", "in1"),  # whole segments only
        ("", None),
        (None, None),
    ],
)
def test_primary_fast_input(version, expected):
    assert primary_fast_input(version) == expected


class _Client:
    """linien-client as connect() uses it; the board reports `version`."""

    version: Any = "2.1.0"

    def __init__(self, _device) -> None:
        self.control = SimpleNamespace(
            exposed_get_server_version=self._read_version,
            exposed_get_logging_status=lambda: False,
        )
        self.parameters = SimpleNamespace(check_for_changed_parameters=lambda: None)

    def _read_version(self):
        if isinstance(self.version, Exception):
            raise self.version
        return self.version

    def connect(self, **_kwargs) -> None:
        pass

    def disconnect(self) -> None:
        pass


def _connected_session(monkeypatch, version) -> DeviceSession:
    monkeypatch.setattr("app.session.LinienClient", _Client)
    monkeypatch.setattr(_Client, "version", version)
    # Everything connect() does besides reading the version has its own tests.
    for name in (
        "_sanitize_parameters_on_connect",
        "_seed_or_replay_persistent_settings_locked",
        "_apply_influx_logging_params_locked",
        "_persist_last_healthy",
        "_record_healthy_boot_id",
        "_register_callbacks",
    ):
        monkeypatch.setattr(DeviceSession, name, lambda self: None)
    device = SimpleNamespace(
        key="dev-1", name="dev-1", host="127.0.0.1", port=18862, parameters={}
    )
    session = DeviceSession(device, WebsocketManager())
    session.influx_logging_state = {"enabled": False}
    session.connect()
    return session


@pytest.mark.parametrize(
    ("version", "fast_input"), [("2.1.0+2f.np2", "in1"), ("2.1.0+2f.np2.in2", "in2")]
)
def test_status_reports_version_and_input_until_disconnect(monkeypatch, version, fast_input):
    session = _connected_session(monkeypatch, version)
    status = session.status()
    assert status["connected"] is True
    assert status["server_version"] == version
    assert status["fast_input"] == fast_input

    session.disconnect()
    status = session.status()
    assert status["server_version"] is None
    assert status["fast_input"] is None


def test_an_unreadable_version_does_not_fail_the_connect(monkeypatch):
    session = _connected_session(monkeypatch, RuntimeError("no such method"))
    try:
        status = session.status()
        assert status["connected"] is True
        assert status["last_error"] is None
        assert status["server_version"] is None
        assert status["fast_input"] is None
    finally:
        session.disconnect()


def test_the_lock_record_config_names_the_server_and_input():
    def read(_name, default):
        return default

    config = build_linien_config(
        read, captured_at_stage="test", server_version="2.1.0+2f.np2.in2"
    )
    assert config["linien_server_version"] == "2.1.0+2f.np2.in2"
    assert config["fast_input"] == "in2"

    config = build_linien_config(read, captured_at_stage="test")
    assert config["linien_server_version"] is None
    assert config["fast_input"] is None
