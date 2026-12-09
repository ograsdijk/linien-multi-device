"""The stuck-thread capture: the on-board script, its installer and read-back."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app import board_diagnostics as bd
from app import stuck_capture as sc
from app.board_event_store import KIND_STUCK_CAPTURE_INSTALLED

SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(SH is None, reason="needs a POSIX sh")


# --- the script ----------------------------------------------------------


def _stat_line(tid: int, comm: str, state: str, starttime: int, ppid: int = 1) -> str:
    # pid (comm) state ppid pgrp session tty tpgid flags minflt cminflt majflt
    # cmajflt utime stime cutime cstime priority nice threads itreal starttime
    fields = [state, ppid, tid, tid, 0, -1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 20, 0, 1, 0]
    return f"{tid} ({comm}) " + " ".join(str(f) for f in fields) + f" {starttime} 0\n"


class FakeProc:
    def __init__(self, root: Path):
        self.root = root / "proc"
        (self.root / "sys/kernel/random").mkdir(parents=True)
        (self.root / "uptime").write_text("1234.5 99.0\n")
        (self.root / "loadavg").write_text("3.00 2.50 1.00 1/80 99\n")
        (self.root / "sys/kernel/random/boot_id").write_text("boot-1\n")
        self.thread(1, 1, "systemd", "S", 5)

    def thread(self, pid, tid, comm, state, starttime, wchan="", stack=None):
        task = self.root / str(pid) / "task" / str(tid)
        task.mkdir(parents=True, exist_ok=True)
        (task / "stat").write_text(_stat_line(tid, comm, state, starttime))
        (task / "comm").write_text(comm + "\n")
        (task / "wchan").write_text(wchan)
        if stack is not None:
            (task / "stack").write_text(stack)
        if pid == tid:
            (self.root / str(pid) / "comm").write_text(comm + "\n")

    def remove(self, pid):
        shutil.rmtree(self.root / str(pid))


@pytest.fixture
def board(tmp_path):
    proc = FakeProc(tmp_path)
    out = tmp_path / "reports"
    env = dict(
        os.environ,
        STUCK_PROC=proc.root.as_posix(),
        STUCK_DIR=out.as_posix(),
        STUCK_STATE=(tmp_path / "state").as_posix(),
        STUCK_SYSRQ="",
    )

    def run():
        result = subprocess.run(
            [SH, sc.SCRIPT_ASSET.as_posix()], env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    def reports():
        return sorted(out.glob("*.txt")) if out.exists() else []

    return SimpleNamespace(proc=proc, run=run, reports=reports)


@needs_sh
def test_a_thread_is_reported_once_it_has_been_stuck_for_two_runs(board):
    board.proc.thread(100, 100, "linien-server", "S", 900)
    board.proc.thread(100, 101, "linien-server", "D", 901, wchan="axi_wait",
                      stack="[<0>] foo+0x1/0x2\n")

    board.run()
    assert board.reports() == []

    output = board.run()
    [report] = board.reports()
    text = report.read_text()
    assert "stuck_threads=1" in text
    assert "== thread 101 (process 100) new" in text
    assert "wchan=axi_wait" in text
    assert "  [<0>] foo+0x1/0x2" in text
    assert "loadavg=3.00 2.50" in text
    assert "linien-server[101]@axi_wait" in output


@needs_sh
def test_a_thread_already_reported_is_not_reported_again(board):
    board.proc.thread(200, 200, "python3", "D", 1200)
    board.run()
    board.run()
    board.run()
    assert len(board.reports()) == 1


@needs_sh
def test_a_moment_in_state_d_is_not_a_stuck_thread(board):
    board.proc.thread(300, 300, "journald", "D", 50)
    board.run()
    board.proc.thread(300, 300, "journald", "S", 50)
    board.run()
    assert board.reports() == []


@needs_sh
def test_a_reused_thread_id_counts_as_a_new_thread(board):
    """starttime tells a new thread from the old one with the same id."""
    board.proc.thread(400, 400, "old", "D", 10)
    board.run()
    board.proc.thread(400, 400, "new", "D", 20)
    board.run()
    assert board.reports() == []


@needs_sh
def test_a_name_with_spaces_and_brackets_is_parsed(board):
    board.proc.thread(500, 500, "evil ) D x", "S", 70)
    board.run()
    board.run()
    assert board.reports() == []

    board.proc.thread(500, 500, "evil ) S x", "D", 70)
    board.run()
    board.run()
    [report] = board.reports()
    assert "comm=evil ) S x" in report.read_text()


@needs_sh
def test_a_thread_that_vanishes_between_runs_is_skipped(board):
    board.proc.thread(600, 600, "gone", "D", 80)
    board.run()
    board.proc.remove(600)
    board.run()
    assert board.reports() == []


def test_the_script_never_reads_what_makes_ps_hang():
    """cmdline, environ and maps take the stuck process's memory lock."""
    code = "\n".join(
        line for line in sc.script_text().splitlines() if not line.lstrip().startswith("#")
    )
    for name in ("cmdline", "environ", "maps", "ps ", "pgrep"):
        assert name not in code


def test_the_report_is_synced_to_the_card():
    assert 'sync "$report"' in sc.script_text()


# --- installer -----------------------------------------------------------


class FakeResult:
    def __init__(self, exited=0, stdout="", stderr=""):
        self.exited = exited
        self.stdout = stdout
        self.stderr = stderr


class FakeBoard:
    """Applies `printf ... | tee path` writes, answers sha256sum from them."""

    def __init__(self, timer_state="active", fail=None):
        self.files: dict[str, str] = {}
        self.commands: list[str] = []
        self.timer_state = timer_state
        self.fail = fail or {}

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def run(self, command, **_kwargs):
        self.commands.append(command)
        for needle, result in self.fail.items():
            if needle in command:
                return result
        if command.startswith("printf '%s' '") and "| " in command:
            body, _, tail = command.rpartition("' | ")
            text = body[len("printf '%s' '"):].replace("'\"'\"'", "'")
            path = tail.split("tee ", 1)[1].split(" >", 1)[0]
            self.files[path] = text
            return FakeResult()
        if command.startswith("sha256sum "):
            path = command.split()[-1]
            digest = hashlib.sha256(self.files.get(path, "").encode()).hexdigest()
            return FakeResult(stdout=f"{digest}  {path}\n")
        if "is-active" in command:
            return FakeResult(stdout=self.timer_state + "\n")
        return FakeResult()


def device(username="root"):
    return SimpleNamespace(key="dev-1", host="10.0.0.2", username=username, password="x")


def test_install_writes_the_script_unit_and_timer_and_starts_the_timer():
    conn = FakeBoard()

    result = sc.install(device(), connection_factory=lambda *a, **k: conn)

    assert result["ok"] is True
    assert conn.files[sc.SCRIPT_PATH] == sc.script_text()
    assert conn.files[sc.SERVICE_PATH] == sc.SERVICE_TEXT
    assert conn.files[sc.TIMER_PATH] == sc.TIMER_TEXT
    assert f"systemctl enable --now {sc.UNIT_NAME}.timer" in conn.commands
    # Files are on the card before anything is started from them.
    assert conn.commands.index("sync") < conn.commands.index("systemctl daemon-reload")


def test_a_timer_that_does_not_come_up_is_a_failure():
    conn = FakeBoard(timer_state="inactive")

    with pytest.raises(RuntimeError, match="inactive"):
        sc.install(device(), connection_factory=lambda *a, **k: conn)


def test_a_file_that_did_not_arrive_intact_is_a_failure():
    conn = FakeBoard(fail={"sha256sum " + sc.TIMER_PATH: FakeResult(stdout="0" * 64)})

    with pytest.raises(RuntimeError, match="does not match"):
        sc.install(device(), connection_factory=lambda *a, **k: conn)
    assert not any("enable --now" in c for c in conn.commands)


def test_a_non_root_login_writes_through_sudo():
    conn = FakeBoard()

    sc.install(device("pi"), connection_factory=lambda *a, **k: conn)

    writes = [c for c in conn.commands if c.startswith("printf")]
    assert writes and all("| sudo -n tee " in c for c in writes)


def test_uninstall_keeps_the_reports():
    conn = FakeBoard()

    sc.uninstall(device(), connection_factory=lambda *a, **k: conn)

    removal = next(c for c in conn.commands if c.startswith("rm "))
    assert sc.SCRIPT_PATH in removal and sc.TIMER_PATH in removal
    assert sc.REPORT_DIR not in removal


# --- read-back -----------------------------------------------------------


def test_the_section_reports_an_active_capture_and_its_reports():
    output = (
        "TIMER=active\n"
        "RUN_Result=success\n"
        "RUN_ExecMainStatus=0\n"
        "RUN_ExecMainExitTimestamp=Fri 2026-12-04 16:40:01 CST\n"
        "REPORTS=3\n"
        "LATEST=/var/log/linien-stuck/x.txt\n"
        "\n"
        "rest"
    )
    assert sc.parse_section(output) == {
        "installed": True,
        "reports": 3,
        "latest": "/var/log/linien-stuck/x.txt",
        "last_run_ok": True,
        "last_run_at": "Fri 2026-12-04 16:40:01 CST",
        "last_run_result": "success",
    }


def test_a_failing_script_is_not_mistaken_for_nothing_stuck():
    """Both leave no report; only systemd's view of the run tells them apart."""
    output = (
        "TIMER=active\n"
        "RUN_Result=exit-code\n"
        "RUN_ExecMainStatus=2\n"
        "RUN_ExecMainExitTimestamp=Fri 2026-12-04 16:40:01 CST\n"
        "== last run output\n"
        "sh: 12: Syntax error\n"
        "REPORTS=0\n"
    )
    summary = sc.parse_section(output)
    assert summary["last_run_ok"] is False
    assert summary["last_run_result"] == "exit-code"
    assert summary["reports"] == 0


def test_a_service_that_has_not_run_yet_is_unknown():
    output = (
        "TIMER=active\n"
        "RUN_Result=success\n"
        "RUN_ExecMainStatus=0\n"
        "RUN_ExecMainExitTimestamp=\n"
        "REPORTS=0\n"
    )
    assert sc.parse_section(output)["last_run_ok"] is None


def test_a_board_without_the_capture_reads_as_not_installed():
    summary = sc.parse_section("TIMER=\nREPORTS=0\n")
    assert summary["installed"] is False
    assert summary["reports"] == 0
    assert summary["last_run_ok"] is None


def test_report_lines_cannot_pass_for_the_markers():
    """Markers come first; later lines with the same prefix are ignored."""
    output = "TIMER=active\nREPORTS=1\nLATEST=/a.txt\nREPORTS=999\nLATEST=/b.txt\n"
    summary = sc.parse_section(output)
    assert summary["reports"] == 1
    assert summary["latest"] == "/a.txt"


def test_an_unread_section_is_unknown_not_absent():
    assert sc.parse_section("") is None


def test_the_bundle_carries_the_capture_summary():
    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def run(self, command, **_kwargs):
            if "linien-stuck" in command:
                return FakeResult(stdout="TIMER=active\nREPORTS=2\n")
            return FakeResult(stdout="ok")

    bundle = bd.collect_diagnostics(device(), connection_factory=lambda *a, **k: Conn())

    assert bundle["stuck_capture"]["installed"] is True
    assert bundle["stuck_capture"]["reports"] == 2


@needs_sh
def test_the_read_back_shows_the_thread_list_ahead_of_the_kernel_log(board, tmp_path):
    board.proc.thread(700, 700, "linien-server", "D", 90, wchan="axi_wait")
    board.run()
    board.run()
    [report] = board.reports()
    with report.open("a") as handle:
        handle.write("== kernel log after sysrq-w (last 400 lines)\n")
        handle.writelines(f"kernel line {i}\n" for i in range(400))

    command = sc.SECTION_COMMAND.replace(sc.REPORT_DIR, report.parent.as_posix())
    out = subprocess.run([SH, "-c", command], capture_output=True, text=True).stdout

    assert "wchan=axi_wait" in out
    assert "kernel line 399" in out
    assert "kernel line 100" not in out


# --- API -----------------------------------------------------------------


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(
        main.device_store,
        "get_device",
        lambda key: None if key == "missing" else device() if key == "dev-1"
        else SimpleNamespace(key=key, host="h", username="root", password="x"),
    )
    yield TestClient(main.app)
    for key in ("dev-1", "a", "b"):
        main.board_event_store.forget(key)


def test_installing_records_it_on_the_timeline(client, monkeypatch):
    monkeypatch.setattr(main.stuck_capture, "install", lambda d: {"ok": True, "installed": True})

    response = client.post("/api/devices/dev-1/diagnostics/stuck-capture/install")

    assert response.status_code == 200
    events = client.get("/api/devices/dev-1/events").json()["events"]
    assert events[0]["kind"] == KIND_STUCK_CAPTURE_INSTALLED


def test_a_failed_install_is_a_409_and_leaves_no_timeline_entry(client, monkeypatch):
    def boom(d):
        raise RuntimeError("timer is inactive")

    monkeypatch.setattr(main.stuck_capture, "install", boom)

    response = client.post("/api/devices/dev-1/diagnostics/stuck-capture/install")

    assert response.status_code == 409
    assert "timer is inactive" in response.json()["detail"]
    assert client.get("/api/devices/dev-1/events").json()["events"] == []


def test_bulk_install_reports_per_device_outcomes(client, monkeypatch):
    def install(d):
        if d.key == "b":
            raise RuntimeError("ssh timed out")
        return {"ok": True, "installed": True}

    monkeypatch.setattr(main.stuck_capture, "install", install)

    payload = client.post(
        "/api/diagnostics/stuck-capture/install",
        json={"device_keys": ["a", "b", "missing"]},
    ).json()

    assert payload["installed"] == ["a"]
    assert payload["failed"] == {"b": "ssh timed out", "missing": "Device not found"}
