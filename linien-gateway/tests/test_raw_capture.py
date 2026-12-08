"""Synchronized raw error-signal capture: orchestration, session plumbing, API."""

from __future__ import annotations

import base64
import pickle
import threading
import time
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.raw_capture import capture_synchronized
from app.session import DeviceSession
from app.stream import WebsocketManager

# --- capture_synchronized ---------------------------------------------------


class _FakeRaw:
    def __init__(self, key: str, log: list, fail_wait: bool = False) -> None:
        self.key, self.log, self.fail_wait = key, log, fail_wait
        self.block = 0

    def raw_capture_begin(self, decimation: int) -> None:
        self.log.append((self.key, "begin", decimation))

    def raw_capture_pause(self) -> None:
        self.log.append((self.key, "pause"))

    def raw_capture_continue(self) -> float:
        t = time.time()
        self.log.append((self.key, "continue", t))
        return t

    def raw_capture_wait(self, timeout_s: float):
        if self.fail_wait:
            raise RuntimeError("No raw data from the device")
        self.block += 1
        return time.time(), np.arange(8, dtype=np.int16) * self.block

    def raw_capture_end(self) -> None:
        self.log.append((self.key, "end"))


def test_capture_records_every_block_and_restores():
    log: list = []
    sessions = {"a": _FakeRaw("a", log), "b": _FakeRaw("b", log)}
    holds: list[float] = []
    out = capture_synchronized(
        sessions, decimation=12, blocks=3, hold_s=1.2, sleep=holds.append
    )
    assert holds == [1.2, 1.2, 1.2]
    assert out["dt_s"] == pytest.approx(4096 / 125e6)
    for key in ("a", "b"):
        blocks = out["devices"][key]
        assert len(blocks) == 3
        data = np.frombuffer(base64.b64decode(blocks[2]["data"]), dtype="<i2")
        assert data.tolist() == (np.arange(8) * 3).tolist()
        assert blocks[0]["n"] == 8
    steps = [entry[:2] for entry in log]
    assert steps.count(("a", "end")) == 1 and steps.count(("b", "end")) == 1
    assert steps[-2:] == [("a", "end"), ("b", "end")]
    # Each block's continue calls are released together by the barrier.
    conts = [e for e in log if e[1] == "continue"]
    for i in range(0, len(conts), 2):
        assert abs(conts[i][2] - conts[i + 1][2]) < 0.05


def test_capture_restores_devices_when_a_block_fails():
    log: list = []
    sessions = {"a": _FakeRaw("a", log), "b": _FakeRaw("b", log, fail_wait=True)}
    with pytest.raises(RuntimeError, match="No raw data"):
        capture_synchronized(sessions, decimation=12, blocks=2, sleep=lambda s: None)
    assert ("a", "end") in log and ("b", "end") in log


def test_capture_only_restores_devices_it_started():
    log: list = []

    class _Refuses(_FakeRaw):
        def raw_capture_begin(self, decimation: int) -> None:
            raise RuntimeError("Laser must be locked before a raw capture.")

    sessions = {"a": _FakeRaw("a", log), "b": _Refuses("b", log)}
    with pytest.raises(RuntimeError, match="locked"):
        capture_synchronized(sessions, decimation=12, blocks=1, sleep=lambda s: None)
    assert ("a", "end") in log and ("b", "end") not in log


# --- DeviceSession plumbing -------------------------------------------------


class _P:
    def __init__(self, value: Any) -> None:
        self.value = value


class _DummyDevice:
    key = "dev-a"
    name = "Device A"
    parameters: dict[str, Any] = {}


def _session(locked: bool = True, busy: str | None = None) -> tuple[DeviceSession, list]:
    manager = WebsocketManager(default_plot_fps=None, max_plot_fps_cap=None)
    manager.publish = lambda *a, **k: None  # type: ignore[assignment]
    session = DeviceSession(_DummyDevice(), manager)
    calls: list = []
    params = SimpleNamespace(
        lock=_P(locked),
        acquisition_raw_decimation=_P(1),
        acquisition_raw_enabled=_P(False),
        acquisition_raw_filter_enabled=_P(False),
        acquisition_raw_filter_frequency=_P(0),
        **{f: _P(f == busy) for f in DeviceSession._RAW_BUSY_FLAGS},
    )
    session.parameters = params
    session.control = SimpleNamespace(
        exposed_pause_acquisition=lambda: calls.append("pause"),
        exposed_continue_acquisition=lambda: calls.append("continue"),
        exposed_write_registers=lambda: calls.append("write"),
    )
    return session, calls


def test_session_begin_sets_raw_mode_like_the_psd_measurement():
    session, calls = _session()
    session.raw_capture_begin(12)
    p = session.parameters
    assert p.acquisition_raw_enabled.value is True
    assert p.acquisition_raw_decimation.value == 12
    assert p.acquisition_raw_filter_enabled.value is True
    assert p.acquisition_raw_filter_frequency.value == int(125e6 / 4096 / 2)
    assert calls == ["pause", "write"]

    session.raw_capture_end()
    assert p.acquisition_raw_enabled.value is False
    assert p.acquisition_raw_filter_enabled.value is False
    assert calls[-3:] == ["pause", "write", "continue"]
    assert session._raw_sink is None


@pytest.mark.parametrize("locked,busy", [(False, None), (True, "psd_acquisition_running")])
def test_session_begin_refuses_unlocked_or_busy_device(locked, busy):
    session, calls = _session(locked=locked, busy=busy)
    with pytest.raises(RuntimeError):
        session.raw_capture_begin(12)
    assert calls == []
    assert session.parameters.acquisition_raw_enabled.value is False


def test_session_hands_only_blocks_after_continue_to_the_capture():
    session, _ = _session()
    session._on_raw_data(pickle.dumps((np.ones(4, dtype=np.int16), np.zeros(4))))
    session.raw_capture_begin(12)
    session._on_raw_data(pickle.dumps((np.full(4, 7, dtype=np.int16), np.zeros(4))))
    session.raw_capture_continue()  # drops the block from before the re-arm
    threading.Timer(
        0.05,
        session._on_raw_data,
        args=(pickle.dumps((np.arange(4, dtype=np.int16) - 2, np.zeros(4))),),
    ).start()
    _, samples = session.raw_capture_wait(2.0)
    assert samples.dtype == np.int16
    assert samples.tolist() == [-2, -1, 0, 1]
    with pytest.raises(RuntimeError, match="No raw data"):
        session.raw_capture_wait(0.05)


# --- API ----------------------------------------------------------------------


def test_raw_capture_api_refuses_unconnected_device():
    client = TestClient(main.app)
    res = client.post("/api/control/raw_capture", json={"device_keys": ["ghost"]})
    assert res.status_code == 409
    assert "not connected" in res.json()["detail"]


def test_raw_capture_api_refuses_a_second_capture(monkeypatch):
    fake = SimpleNamespace(control=object())
    monkeypatch.setattr(main.session_registry, "get", lambda key: fake)
    assert main._raw_capture_lock.acquire(blocking=False)
    try:
        client = TestClient(main.app)
        res = client.post("/api/control/raw_capture", json={"device_keys": ["a"]})
        assert res.status_code == 409
        assert "already running" in res.json()["detail"]
    finally:
        main._raw_capture_lock.release()


def test_raw_capture_api_returns_blocks(monkeypatch):
    log: list = []
    fakes = {"a": _FakeRaw("a", log), "b": _FakeRaw("b", log)}
    for fake in fakes.values():
        fake.control = object()
    monkeypatch.setattr(main.session_registry, "get", lambda key: fakes.get(key))
    real = main.raw_capture_module.capture_synchronized
    monkeypatch.setattr(
        main.raw_capture_module,
        "capture_synchronized",
        lambda s, **kw: real(s, sleep=lambda _: None, **kw),
    )
    client = TestClient(main.app)
    res = client.post(
        "/api/control/raw_capture",
        json={"device_keys": ["a", "b"], "decimation": 10, "blocks": 2},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["decimation"] == 10
    assert set(body["devices"]) == {"a", "b"}
    assert len(body["devices"]["a"]) == 2
