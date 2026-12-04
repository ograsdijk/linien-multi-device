"""Install the stuck-thread capture on a Red Pitaya.

Boards hang without leaving a trace: their load average climbs in whole steps
while the CPU stays flat (threads stuck in the kernel, state D, that never
come back), and some freeze outright and are reset by the watchdog. The
journal cannot explain it -- nothing is logged -- and the telemetry only shows
that it happened.

`assets/linien-stuck-capture.sh` runs once a minute from a systemd timer and
writes a report naming each thread that has been stuck for two runs in a row
and the kernel function it waits in, plus the kernel's own dump of blocked
tasks (sysrq-w). Reports land in `REPORT_DIR` on the SD card and are synced at
once, so they survive the reset. The diagnostics bundle reads them back (the
`stuck_tasks` section in board_diagnostics.py).

Installing is the same careful file write the persistent-journal action uses:
`printf | tee`, a checksum read-back, `sync`. Removing takes the timer, unit
and script away again but leaves the reports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from paramiko.ssh_exception import AuthenticationException

from .ssh import privileged, run_remote, shell_single_quote

# board_diagnostics imports this module for the read-back section, so its
# helpers are imported where they are used rather than at the top.
COMMAND_TIMEOUT_S = 15.0

SCRIPT_ASSET = Path(__file__).resolve().parent / "assets" / "linien-stuck-capture.sh"
SCRIPT_PATH = "/usr/local/sbin/linien-stuck-capture"
REPORT_DIR = "/var/log/linien-stuck"
UNIT_NAME = "linien-stuck-capture"
SERVICE_PATH = f"/etc/systemd/system/{UNIT_NAME}.service"
TIMER_PATH = f"/etc/systemd/system/{UNIT_NAME}.timer"

# Nice and idle I/O: the board's CPU belongs to linien-server. TimeoutStartSec
# is a ceiling for a run that blocks; a run stuck in state D cannot be killed,
# and the timer then simply stops firing -- which the bundle shows as the
# timer no longer being active.
SERVICE_TEXT = (
    "[Unit]\n"
    "Description=Record threads stuck in uninterruptible sleep\n"
    "\n"
    "[Service]\n"
    "Type=oneshot\n"
    f"ExecStart=/bin/sh {SCRIPT_PATH}\n"
    "Nice=10\n"
    "IOSchedulingClass=idle\n"
    "TimeoutStartSec=50\n"
)

# Once a minute. A thread counts as stuck after two runs, so a report comes one
# to two minutes after it sticks -- well inside the minutes the field boards
# took between the first stuck thread and the freeze.
TIMER_TEXT = (
    "[Unit]\n"
    "Description=Run linien-stuck-capture every minute\n"
    "\n"
    "[Timer]\n"
    "OnBootSec=2min\n"
    "OnUnitActiveSec=60s\n"
    "AccuracySec=5s\n"
    "\n"
    "[Install]\n"
    "WantedBy=timers.target\n"
)


def script_text() -> str:
    try:
        return SCRIPT_ASSET.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"Could not read the bundled capture script at {SCRIPT_ASSET}: {exc}"
        ) from exc


def _write_file(run: Callable[..., Any], device: Any, path: str, text: str) -> None:
    tee = privileged(device, "tee " + path)
    exited, _out, err = run(
        "printf '%s' '" + shell_single_quote(text) + "' | " + tee + " > /dev/null",
        privileged_command=False,
    )
    if exited != 0:
        raise RuntimeError(f"Could not write {path}: {err.strip()[:300]}")


def install(
    device: Any, *, connection_factory: Callable[..., Any] | None = None
) -> dict[str, Any]:
    """Install the script, unit and timer, and start the timer. Raises RuntimeError."""
    files = (
        (SCRIPT_PATH, script_text()),
        (SERVICE_PATH, SERVICE_TEXT),
        (TIMER_PATH, TIMER_TEXT),
    )
    from .board_diagnostics import _open, _verify_remote_file

    try:
        with _open(device, connection_factory) as conn:

            def run(command: str, *, privileged_command: bool = True):
                return run_remote(
                    conn,
                    device,
                    command,
                    timeout=COMMAND_TIMEOUT_S,
                    privileged_command=privileged_command,
                )

            for path, text in files:
                _write_file(run, device, path, text)
            run("chmod 755 " + SCRIPT_PATH)
            run("sync")
            for path, text in files:
                mismatch = _verify_remote_file(run, path, text)
                if mismatch is not None:
                    raise RuntimeError(mismatch)

            for command in (
                "systemctl daemon-reload",
                f"systemctl enable --now {UNIT_NAME}.timer",
            ):
                exited, _out, err = run(command)
                if exited != 0:
                    raise RuntimeError(f"`{command}` failed: {err.strip()[:300]}")

            exited, out, _err = run(
                f"systemctl is-active {UNIT_NAME}.timer", privileged_command=False
            )
            if out.strip() != "active":
                raise RuntimeError(
                    f"The timer was enabled but is {out.strip() or 'not active'}."
                )
    except AuthenticationException as exc:
        raise RuntimeError(f"SSH authentication failed: {exc}") from exc
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced to the operator as a message
        raise RuntimeError(f"Could not install the stuck-thread capture: {exc}") from exc
    return {"ok": True, "installed": True, "report_dir": REPORT_DIR}


def uninstall(
    device: Any, *, connection_factory: Callable[..., Any] | None = None
) -> dict[str, Any]:
    """Stop and remove the timer, unit and script. Reports are kept."""
    from .board_diagnostics import _open

    try:
        with _open(device, connection_factory) as conn:

            def run(command: str):
                return run_remote(conn, device, command, timeout=COMMAND_TIMEOUT_S)

            run(f"systemctl disable --now {UNIT_NAME}.timer")
            exited, _out, err = run(f"rm -f {TIMER_PATH} {SERVICE_PATH} {SCRIPT_PATH}")
            if exited != 0:
                raise RuntimeError(f"Could not remove the files: {err.strip()[:300]}")
            run("systemctl daemon-reload")
            run("sync")
    except AuthenticationException as exc:
        raise RuntimeError(f"SSH authentication failed: {exc}") from exc
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Could not remove the stuck-thread capture: {exc}") from exc
    return {"ok": True, "installed": False, "report_dir": REPORT_DIR}


# Read back by the diagnostics bundle. Prints markers the parser below reads,
# then the newest report: the thread list in full, and only the end of the
# kernel log after it. The bundle keeps the tail of an over-long section, and
# without the split a long kernel log would push the thread list out.
SECTION_COMMAND = (
    f"echo TIMER=$(systemctl is-active {UNIT_NAME}.timer 2>/dev/null); "
    f"D={REPORT_DIR}; "
    'N=$(ls -1 $D/*.txt 2>/dev/null | wc -l); echo "REPORTS=$N"; '
    'L=$(ls -1t $D/*.txt 2>/dev/null | head -n 1); '
    'if [ -n "$L" ]; then echo "LATEST=$L"; echo; '
    'ls -1t $D/*.txt | head -n 20; echo; '
    "awk '/^== kernel log/{k=1} !k' \"$L\" | head -n 300; "
    "awk '/^== kernel log/{k=1} k' \"$L\" | tail -n 120; fi"
)


def parse_section(output: str) -> dict[str, Any] | None:
    """{installed, reports, latest} from the section output, or None if absent."""
    timer: str | None = None
    reports: int | None = None
    latest: str | None = None
    for line in (output or "").splitlines():
        line = line.strip()
        if line.startswith("TIMER="):
            timer = line[len("TIMER=") :].strip()
        elif line.startswith("REPORTS=") and reports is None:
            try:
                reports = int(line[len("REPORTS=") :].strip())
            except ValueError:
                reports = None
        elif line.startswith("LATEST=") and latest is None:
            latest = line[len("LATEST=") :].strip() or None
    if timer is None:
        return None
    return {"installed": timer == "active", "reports": reports or 0, "latest": latest}
