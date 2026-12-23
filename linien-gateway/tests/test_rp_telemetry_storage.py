"""Storage stalls and stuck threads, reported over the network (daemon 1.5.0).

The boards' main failure is the SD card ceasing to complete writes while the
board runs on for hours. Everything on the card stops, so the evidence has to
come back over rp-telemetry: the `stor_*` keys on STATUS, and the STUCK list of
threads in state D. These tests cover the gateway's half: parsing both, and
turning them into exactly one timeline event per transition.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app import rp_telemetry as rpt


# --- parsing -------------------------------------------------------------


def test_status_carries_the_storage_probe():
    reading = rpt.parse_status_line(
        "RPT1 57.34 cpu=3.2 load1=0.41 uptime=690.2 "
        "stor_busy=0 stor_age=12 stor_ms=8 vccaux=1.802\n"
    )
    metrics = reading.metrics
    assert metrics.storage_busy_s == 0.0
    assert metrics.storage_age_s == 12.0
    assert metrics.storage_probe_ms == 8.0
    assert metrics.storage_errno is None
    assert metrics.storage_stalled is False


def test_a_long_wait_is_a_stall():
    metrics = rpt.parse_status_line(
        "RPT1 57.34 stor_busy=95 stor_age=150 stor_ms=9\n"
    ).metrics
    assert metrics.storage_stalled is True


def test_a_short_wait_is_not_a_stall():
    # A card busy with a journal rotation can take a few seconds.
    metrics = rpt.parse_status_line("RPT1 57.34 stor_busy=4 stor_age=64\n").metrics
    assert metrics.storage_stalled is False


def test_a_failed_write_is_a_stall_even_without_a_wait():
    metrics = rpt.parse_status_line("RPT1 57.34 stor_busy=0 stor_err=30\n").metrics
    assert metrics.storage_errno == 30
    assert metrics.storage_stalled is True


def test_an_older_daemon_is_not_reported_as_stalled():
    metrics = rpt.parse_status_line("RPT1 57.34 cpu=3.2 load1=0.41\n").metrics
    assert metrics.storage_busy_s is None
    assert metrics.storage_stalled is False


def test_garbled_storage_values_are_dropped_one_by_one():
    metrics = rpt.parse_status_line(
        "RPT1 57.34 stor_busy=-4 stor_age=nan stor_ms=12 stor_err=0 load1=0.5\n"
    ).metrics
    assert metrics.storage_busy_s is None
    assert metrics.storage_age_s is None
    assert metrics.storage_errno is None
    assert metrics.storage_probe_ms == 12.0
    assert metrics.load1 == 0.5


STUCK_REPLY = (
    "RPT1 STUCK 2\n"
    "D 412 415 9031 python3 linien-server folio_wait_bit\n"
    "D 96 96 211 jbd2/mmcblk0p2 jbd2/mmcblk0p2 jbd2_journal_commit_transaction\n"
    "RPT1 END\n"
)


def test_a_stuck_reply_is_parsed():
    report = rpt.parse_stuck_response(STUCK_REPLY)
    assert report is not None
    assert report.total == 2
    first, second = report.threads
    assert first.identity == (412, 415, 9031)
    assert first.process == "linien-server"
    assert first.wchan == "folio_wait_bit"
    assert first.describe() == "linien-server/python3 in folio_wait_bit"
    assert second.describe() == "jbd2/mmcblk0p2 in jbd2_journal_commit_transaction"


def test_an_empty_stuck_reply_is_a_report_of_nothing():
    report = rpt.parse_stuck_response("RPT1 STUCK 0\nRPT1 END\n")
    assert report is not None
    assert report.total == 0
    assert report.threads == ()


def test_a_stuck_reply_cut_short_is_discarded():
    # Half a list would make threads look unstuck.
    assert rpt.parse_stuck_response(STUCK_REPLY.replace("RPT1 END\n", "")) is None


def test_an_older_daemon_refusing_stuck_is_not_a_report():
    assert rpt.parse_stuck_response("RPT1 ERR COMMAND\n") is None


def test_a_malformed_thread_line_is_skipped_alone():
    report = rpt.parse_stuck_response(
        "RPT1 STUCK 2\nD 1 x 3 a b c\nD 5 6 7 kworker kworker io_schedule\nRPT1 END\n"
    )
    assert [thread.tid for thread in report.threads] == [6]
    # The header's count still says how many there were.
    assert report.total == 2


def test_the_listed_count_never_exceeds_the_header():
    report = rpt.parse_stuck_response(
        "RPT1 STUCK 0\nD 5 6 7 a a io_schedule\nRPT1 END\n"
    )
    assert report.total == 1


# --- the manager: one event per transition ---------------------------------


def make_device(key="dev-1"):
    return SimpleNamespace(
        key=key, host="10.0.0.1", port=18862, username="root", password="root",
        name=key, parameters={},
    )


def running(line: str) -> rpt.TelemetryReading:
    reading = rpt.parse_status_line(line)
    assert reading.state == rpt.STATE_RUNNING
    return reading


HEALTHY = "RPT1 50.0 uptime=5000 stor_busy=0 stor_age=20 stor_ms=7\n"
STALLED = "RPT1 50.0 uptime=5060 stor_busy=60 stor_age=80 stor_ms=7\n"


class Board:
    """A scripted rp-telemetry: one STATUS line and one STUCK reply per poll."""

    def __init__(self, lines, stuck=None):
        self.lines = list(lines)
        self.stuck = list(stuck or [])
        self.stuck_requests = 0

    async def read(self, host, port, **_kwargs):
        line = self.lines.pop(0) if len(self.lines) > 1 else self.lines[0]
        return running(line)

    async def read_stuck(self, host, port, **_kwargs):
        self.stuck_requests += 1
        if not self.stuck:
            return rpt.parse_stuck_response("RPT1 STUCK 0\nRPT1 END\n")
        reply = self.stuck.pop(0) if len(self.stuck) > 1 else self.stuck[0]
        return rpt.parse_stuck_response(reply)


async def _no_version(*_args, **_kwargs):
    return None


def make_manager(board, **kwargs):
    logs: list[dict] = []
    manager = rpt.RpTelemetryManager(
        device_provider=lambda: [make_device()],
        log_callback=lambda **entry: logs.append(entry),
        read_fn=board.read,
        version_fn=_no_version,
        stuck_fn=board.read_stuck,
        **kwargs,
    )
    return manager, logs


def poll(manager, times=1):
    for _ in range(times):
        asyncio.run(manager.poll_once())


def codes(logs):
    return [entry["code"] for entry in logs]


def test_a_healthy_board_logs_nothing():
    board = Board([HEALTHY])
    manager, logs = make_manager(board)
    poll(manager, 5)
    assert codes(logs) == []


def test_a_stall_is_reported_once_and_its_end_once():
    board = Board([HEALTHY, STALLED, STALLED, STALLED, HEALTHY, HEALTHY])
    manager, logs = make_manager(board)
    poll(manager, 6)

    assert codes(logs) == ["rp_storage_stalled", "rp_storage_recovered"]
    stalled, recovered = logs
    assert "waited 60 s" in stalled["message"]
    assert stalled["details"]["busy_s"] == 60.0
    assert stalled["device_key"] == "dev-1"
    assert "completing again" in recovered["message"]
    assert recovered["details"]["ended_by_reboot"] is False


def test_a_stall_ended_by_a_reset_says_so():
    board = Board([STALLED, "RPT1 50.0 uptime=40 stor_busy=0 stor_age=5 stor_ms=7\n"])
    manager, logs = make_manager(board)
    poll(manager)
    # The board was stalled for longer than its new uptime: it was reset.
    entry = manager._entry("dev-1")
    entry.storage_stalled_since -= 3600.0
    poll(manager)

    recovered = logs[-1]
    assert recovered["code"] == "rp_storage_recovered"
    assert "ended with the board restarting" in recovered["message"]
    assert recovered["details"]["ended_by_reboot"] is True


def test_a_failed_write_names_the_errno():
    board = Board(["RPT1 50.0 stor_busy=0 stor_age=200 stor_err=30\n"])
    manager, logs = make_manager(board)
    poll(manager)
    assert codes(logs) == ["rp_storage_stalled"]
    assert "EROFS" in logs[0]["message"]


def test_stuck_threads_are_asked_every_poll_while_stalled():
    board = Board([HEALTHY, STALLED, STALLED, STALLED])
    manager, _logs = make_manager(board, stuck_sweep_interval_s=3600.0)
    poll(manager, 4)
    # The first poll's sweep, then every stalled poll.
    assert board.stuck_requests == 4


def test_a_healthy_board_is_swept_rarely():
    board = Board([HEALTHY])
    manager, _logs = make_manager(board, stuck_sweep_interval_s=3600.0)
    poll(manager, 5)
    assert board.stuck_requests == 1


def test_a_thread_in_d_on_two_checks_is_reported_once():
    board = Board([STALLED], stuck=[STUCK_REPLY])
    manager, logs = make_manager(board)
    poll(manager, 4)

    stuck_logs = [entry for entry in logs if entry["code"] == "rp_stuck_threads"]
    assert len(stuck_logs) == 1
    entry = stuck_logs[0]
    assert entry["details"]["stuck_count"] == 2
    assert entry["details"]["storage_stalled"] is True
    assert {t["wchan"] for t in entry["details"]["threads"]} == {
        "folio_wait_bit",
        "jbd2_journal_commit_transaction",
    }
    assert "linien-server/python3 in folio_wait_bit" in entry["message"]


def test_a_thread_in_d_once_is_not_reported():
    brief = "RPT1 STUCK 1\nD 7 7 100 kworker kworker io_schedule\nRPT1 END\n"
    board = Board([STALLED], stuck=[brief, "RPT1 STUCK 0\nRPT1 END\n"])
    manager, logs = make_manager(board)
    poll(manager, 3)
    assert "rp_stuck_threads" not in codes(logs)


def test_a_new_stuck_thread_is_reported_on_its_own():
    one = "RPT1 STUCK 1\nD 7 7 100 a a io_schedule\nRPT1 END\n"
    two = "RPT1 STUCK 2\nD 7 7 100 a a io_schedule\nD 8 8 200 b b io_schedule\nRPT1 END\n"
    board = Board([STALLED], stuck=[one, one, two, two])
    manager, logs = make_manager(board)
    poll(manager, 4)

    stuck_logs = [entry for entry in logs if entry["code"] == "rp_stuck_threads"]
    assert len(stuck_logs) == 2
    assert stuck_logs[0]["details"]["stuck_count"] == 1
    assert stuck_logs[1]["details"]["stuck_count"] == 2


def test_a_reused_tid_is_a_different_thread():
    first = "RPT1 STUCK 1\nD 7 7 100 a a io_schedule\nRPT1 END\n"
    reused = "RPT1 STUCK 1\nD 7 7 999 a a io_schedule\nRPT1 END\n"
    board = Board([STALLED], stuck=[first, reused])
    manager, logs = make_manager(board)
    poll(manager, 2)
    assert "rp_stuck_threads" not in codes(logs)


def test_an_older_daemon_is_never_asked_for_stuck_threads():
    board = Board(["RPT1 50.0 cpu=3.0 load1=0.5\n"])
    manager, logs = make_manager(board)
    poll(manager, 3)
    assert board.stuck_requests == 0
    assert codes(logs) == []


def test_storage_fields_reach_influx_and_the_status_payload():
    sample = rpt.TelemetrySample(
        device=make_device(),
        temperature_c=50.0,
        sampled_at=0.0,
        metrics=running("RPT1 50.0 stor_busy=60 stor_age=80 stor_ms=7\n").metrics,
    )
    fields = rpt.RpTelemetryManager._influx_fields(sample)
    assert fields["rp_storage_busy_s"] == 60.0
    assert fields["rp_storage_age_s"] == 80.0
    assert fields["rp_storage_probe_ms"] == 7.0
    assert "rp_storage_errno" not in fields

    board = Board([STALLED])
    manager, _logs = make_manager(board)
    poll(manager)
    metrics = manager.status_fields("dev-1")["rp_metrics"]
    assert metrics["storage_busy_s"] == 60.0
    assert metrics["storage_stalled"] is True


def test_status_payload_does_not_claim_an_unprobed_card_is_fine():
    board = Board(["RPT1 50.0 cpu=3.0 load1=0.5\n"])
    manager, _logs = make_manager(board)
    poll(manager)
    assert manager.status_fields("dev-1")["rp_metrics"]["storage_stalled"] is None


def test_storage_events_land_on_the_board_timeline():
    from app import main

    for code, kind in (
        ("rp_storage_stalled", "storage_stalled"),
        ("rp_storage_recovered", "storage_recovered"),
        ("rp_stuck_threads", "stuck_threads"),
    ):
        assert main._BOARD_EVENT_CODES[code] == kind


# --- the journal (daemon 1.6.0+) ------------------------------------------

JOURNAL_OK = (
    "RPT1 50.0 uptime=5000 stor_busy=0 stor_age=20 stor_ms=7 "
    "jrnl_age=12 jrnl_state=S jrnl_wchan=do_epoll_wait\n"
)
JOURNAL_STOPPED = (
    "RPT1 50.0 uptime=9000 stor_busy=0 stor_age=20 stor_ms=7 "
    "jrnl_age=3600 jrnl_state=S jrnl_wchan=do_epoll_wait\n"
)


def test_status_carries_the_journal():
    metrics = running(JOURNAL_STOPPED).metrics
    assert metrics.journal_age_s == 3600.0
    assert metrics.journald_state == "S"
    assert metrics.journald_wchan == "do_epoll_wait"
    assert metrics.journal_stopped is True
    assert running(JOURNAL_OK).metrics.journal_stopped is False


def test_the_journal_stops_after_fifteen_minutes():
    def age(seconds):
        return running(f"RPT1 50.0 jrnl_age={seconds}\n").metrics.journal_stopped

    assert age(rpt.JOURNAL_STOPPED_AFTER_S - 1) is False
    assert age(rpt.JOURNAL_STOPPED_AFTER_S) is True


def test_a_journal_older_than_the_boot_is_not_a_stop():
    """Just after a reset the newest journal file is the previous boot's,
    until journald opens this boot's: hours old, but not a stop."""
    just_booted = running("RPT1 50.0 uptime=25 jrnl_age=79560 jrnl_state=S\n")
    assert just_booted.metrics.journal_stopped is False
    board = Board(["RPT1 50.0 uptime=25 stor_busy=0 stor_age=5 jrnl_age=79560\n"])
    manager, logs = make_manager(board)
    poll(manager)
    assert codes(logs) == []


def test_garbled_journal_values_are_dropped_one_by_one():
    metrics = running(
        "RPT1 50.0 jrnl_age=-5 jrnl_state=SS jrnl_wchan=a;b cpu=3.0\n"
    ).metrics
    assert metrics.journal_age_s is None
    assert metrics.journald_state is None
    assert metrics.journald_wchan is None
    assert metrics.cpu_percent == 3.0
    assert metrics.journal_stopped is False


def test_a_journal_stop_is_reported_once_and_its_end_once():
    board = Board([JOURNAL_OK, JOURNAL_STOPPED, JOURNAL_STOPPED, JOURNAL_OK])
    manager, logs = make_manager(board)
    poll(manager, 4)

    assert codes(logs) == ["rp_journal_stopped", "rp_journal_resumed"]
    stopped, resumed = logs
    assert "not been written for 60 min" in stopped["message"]
    assert "state S, waiting in do_epoll_wait" in stopped["message"]
    assert stopped["details"]["journal_age_s"] == 3600.0
    assert "written again after about 60 min" in resumed["message"]
    assert resumed["details"]["ended_by_reboot"] is False


def test_a_journal_stop_ended_by_a_reset_says_so():
    after_reset = (
        "RPT1 50.0 uptime=40 stor_busy=0 stor_age=5 stor_ms=7 jrnl_age=3 "
        "jrnl_state=S\n"
    )
    board = Board([JOURNAL_STOPPED, after_reset])
    manager, logs = make_manager(board)
    poll(manager, 2)
    assert logs[-1]["code"] == "rp_journal_resumed"
    assert "ended with the board restarting" in logs[-1]["message"]
    assert logs[-1]["details"]["ended_by_reboot"] is True


def test_a_stopped_journal_with_no_journald_says_so():
    board = Board(["RPT1 50.0 stor_busy=0 stor_age=20 stor_ms=7 jrnl_age=5000\n"])
    manager, logs = make_manager(board)
    poll(manager)
    assert "journald is not running" in logs[0]["message"]


def test_stuck_threads_are_asked_every_poll_while_the_journal_is_stopped():
    board = Board([JOURNAL_OK, JOURNAL_STOPPED, JOURNAL_STOPPED, JOURNAL_STOPPED])
    manager, _logs = make_manager(board, stuck_sweep_interval_s=3600.0)
    poll(manager, 4)
    assert board.stuck_requests == 4


def test_a_daemon_without_journal_keys_reports_no_journal_events():
    board = Board([HEALTHY])
    manager, logs = make_manager(board)
    poll(manager, 3)
    assert codes(logs) == []
    assert manager.status_fields("dev-1")["rp_metrics"]["journal_stopped"] is None


def test_journal_fields_reach_influx_and_the_status_payload():
    sample = rpt.TelemetrySample(
        device=make_device(),
        temperature_c=50.0,
        sampled_at=0.0,
        metrics=running(JOURNAL_STOPPED).metrics,
    )
    assert rpt.RpTelemetryManager._influx_fields(sample)["rp_journal_age_s"] == 3600.0

    board = Board([JOURNAL_STOPPED])
    manager, _logs = make_manager(board)
    poll(manager)
    metrics = manager.status_fields("dev-1")["rp_metrics"]
    assert metrics["journal_age_s"] == 3600.0
    assert metrics["journal_stopped"] is True
    assert metrics["journald_state"] == "S"
    assert metrics["journald_wchan"] == "do_epoll_wait"


def test_journal_events_land_on_the_board_timeline():
    from app import main

    assert main._BOARD_EVENT_CODES["rp_journal_stopped"] == "journal_stopped"
    assert main._BOARD_EVENT_CODES["rp_journal_resumed"] == "journal_resumed"
