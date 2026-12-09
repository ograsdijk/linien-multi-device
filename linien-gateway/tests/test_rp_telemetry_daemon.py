"""End-to-end tests of the C daemon itself.

The daemon is compiled for the host (not ARM) and run against a fake IIO sysfs
tree, so the protocol, the XADC maths, and the socket behaviour are exercised
for real. Skipped when no POSIX C compiler is available (e.g. on a Windows dev
box); CI on Linux runs them.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app import rp_telemetry as rpt

SOURCE = (
    Path(__file__).resolve().parents[2] / "rp-telemetry" / "src" / "rp_telemetry.c"
)


def _compiler() -> str | None:
    if sys.platform == "win32":
        # The daemon is POSIX-only (sys/socket.h, dirent.h).
        return None
    for candidate in ("cc", "gcc", "clang"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


pytestmark = pytest.mark.skipif(
    _compiler() is None, reason="no POSIX C compiler available for the rp-telemetry daemon"
)


@pytest.fixture(scope="module")
def daemon_binary(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("rp-telemetry-build") / "rp-telemetry"
    subprocess.run(
        [
            _compiler(),
            "-O2",
            "-Wall",
            "-Wextra",
            "-std=c99",
            "-D_DEFAULT_SOURCE",
            "-pthread",
            "-o",
            str(out),
            str(SOURCE),
        ],
        check=True,
    )
    return out


# The kernel's xilinx-xadc driver: the internal supply rails are 12 bits over
# a 3 V range.
RAIL_SCALE = "0.732421875"
# The channel index vccaux happens to sit at in the driver's table. The daemon
# must not depend on it -- see test_the_rail_is_found_at_any_channel_index.
RAIL_CHANNEL = "in_voltage1"


def expected_rail(raw: int, scale: float = float(RAIL_SCALE)) -> float:
    """What the daemon should report for a rail reading, computed independently
    of the C code. The scale is mV per LSB and an internal rail is measured
    directly, so there is no divider to undo."""
    return raw * scale / 1000.0


def make_iio_root(tmp_path, *, raw="2504", offset="-2219", scale="123.040771484",
                  rail_raw=None, rail_scale=RAIL_SCALE, rail_channel=RAIL_CHANNEL):
    """Build a fake /sys/bus/iio/devices tree with a non-zero device index.

    The rail channel is only created when `rail_raw` is given, so every older
    test sees a device without it."""
    root = tmp_path / "iio"
    # Deliberately not iio:device0 -- the daemon must discover, not assume.
    device = root / "iio_device3"
    device.mkdir(parents=True)
    (root / "iio_device1").mkdir()  # a decoy without temperature channels
    if raw is not None:
        (device / "in_temp0_raw").write_text(raw)
    if offset is not None:
        (device / "in_temp0_offset").write_text(offset)
    if scale is not None:
        (device / "in_temp0_scale").write_text(scale)
    if rail_raw is not None:
        (device / f"{rail_channel}_vccaux_raw").write_text(rail_raw)
        if rail_scale is not None:
            (device / f"{rail_channel}_vccaux_scale").write_text(rail_scale)
    return root, device


def make_board_like_iio_root(tmp_path, *, ps=True, pl=True, ps_rail=None,
                             pl_rail=None):
    """Reproduce a Red Pitaya's IIO tree: two devices, both named "xadc".

        iio:device0 -> /sys/devices/soc0/axi/f8007100.adc/...      (PS, safe)
        iio:device1 -> /sys/devices/soc0/axi/83c00000.xadc_wiz/... (in the FPGA)

    Reading the second one's in_temp0_raw while the Linien bitstream is loaded
    issues an AXI access nothing answers, which hangs the bus and reboots the
    board -- so the daemon must identify the device by its resolved path, not
    by its name.
    """
    soc = tmp_path / "sys" / "devices" / "soc0" / "axi"
    root = tmp_path / "iio"
    root.mkdir(parents=True)

    def add(link_name, device_dir, raw, rail):
        device_dir.mkdir(parents=True)
        if rail is not None:
            (device_dir / f"{RAIL_CHANNEL}_vccaux_raw").write_text(rail)
            (device_dir / f"{RAIL_CHANNEL}_vccaux_scale").write_text(RAIL_SCALE)
        (device_dir / "name").write_text("xadc\n")
        (device_dir / "in_temp0_raw").write_text(raw)
        (device_dir / "in_temp0_offset").write_text("-2219")
        (device_dir / "in_temp0_scale").write_text("123.040771484")
        (root / link_name).symlink_to(device_dir, target_is_directory=True)

    if ps:
        add("iio_device0", soc / "f8007100.adc" / "iio_device0", "2504", ps_rail)
    if pl:
        # A distinct value, so a test can tell which device was read.
        add("iio_device1", soc / "83c00000.xadc_wiz" / "iio_device1", "3000",
            pl_rail)
    return root


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Daemon:
    def __init__(self, process, port):
        self.process = process
        self.port = port

    def request(self, payload: bytes, *, timeout=2.0, close_early=False) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as s:
            s.settimeout(timeout)
            if payload:
                s.sendall(payload)
            if close_early:
                return b""
            chunks = []
            while True:
                try:
                    chunk = s.recv(256)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
            return b"".join(chunks)


@pytest.fixture
def daemon(daemon_binary, tmp_path):
    def start(iio_root: Path, proc_root: Path | None = None,
              storage_probe: str = "", storage_interval: int | None = None,
              journal_dir: str = "") -> Daemon:
        port = _free_port()
        command = [
            str(daemon_binary),
            "--port",
            str(port),
            "--iio-root",
            str(iio_root),
            # Off unless a test asks for it: the default path is on the real
            # card (/var/lib/rp-telemetry), not somewhere a test should write.
            "--storage-probe",
            storage_probe,
            # Off unless asked for, likewise: the default is the host's own
            # /var/log/journal.
            "--journal-dir",
            journal_dir,
        ]
        if proc_root is not None:
            command += ["--proc-root", str(proc_root)]
        if storage_interval is not None:
            command += ["--storage-interval", str(storage_interval)]
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                if process.poll() is not None:
                    raise AssertionError("daemon exited during startup")
                time.sleep(0.05)
        else:
            raise AssertionError("daemon never started listening")
        return Daemon(process, port)

    started: list[Daemon] = []

    def factory(iio_root, proc_root=None, **kwargs):
        instance = start(iio_root, proc_root, **kwargs)
        started.append(instance)
        return instance

    yield factory

    for instance in started:
        instance.process.terminate()
        try:
            instance.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            instance.process.kill()


def test_status_returns_the_computed_temperature(daemon, tmp_path):
    root, _device = make_iio_root(tmp_path)
    server = daemon(root)

    response = server.request(b"STATUS\n")

    expected = (2504 + -2219) * 123.040771484 / 1000.0
    # The temperature is the first field and always in the same place; what
    # follows it is the optional host-metric tail, which this test does not
    # constrain (the host's own /proc decides how much of it appears).
    assert response.startswith(f"RPT1 {expected:.2f}".encode())
    assert response.endswith(b"\n")
    # ...and the gateway parses exactly what the daemon emits.
    reading = rpt.parse_status_line(response.decode())
    assert reading.state == rpt.STATE_RUNNING
    assert abs((reading.temperature_c or 0) - expected) < 0.01


def test_the_fpga_backed_xadc_is_never_read(daemon, tmp_path):
    """Both devices are named "xadc"; only the PS one is safe to touch.

    Picking whichever one readdir() returned first was a coin flip that, with
    the Linien bitstream loaded, reset the board on the first STATUS request.
    """
    root = make_board_like_iio_root(tmp_path)
    server = daemon(root)

    response = server.request(b"STATUS\n")

    ps_temperature = (2504 + -2219) * 123.040771484 / 1000.0
    assert response.startswith(f"RPT1 {ps_temperature:.2f}".encode())

    # ...and it says so, so the choice is visible in the journal.
    server.process.terminate()
    _stdout, stderr = server.process.communicate(timeout=5)
    assert "iio_device0/in_temp0_raw" in stderr.decode()


def test_a_board_with_only_the_fpga_xadc_reports_an_error(daemon, tmp_path):
    """Refusing to answer is correct here; reading it would reboot the board."""
    root = make_board_like_iio_root(tmp_path, ps=False)
    server = daemon(root)

    assert server.request(b"STATUS\n") == b"RPT1 ERR XADC\n"

    server.process.terminate()
    _stdout, stderr = server.process.communicate(timeout=5)
    text = stderr.decode()
    assert "iio_device1" in text and "FPGA-backed" in text


def test_a_refused_device_is_reported_once_not_once_per_request(daemon, tmp_path):
    """Discovery re-runs per request while it fails; the warning must not.

    A line per request is the steady background work this daemon exists to
    avoid -- and it would land on exactly the boards already in trouble.
    """
    root = make_board_like_iio_root(tmp_path, ps=False)
    server = daemon(root)

    for _ in range(5):
        assert server.request(b"STATUS\n") == b"RPT1 ERR XADC\n"

    server.process.terminate()
    _stdout, stderr = server.process.communicate(timeout=5)
    warnings = [
        line for line in stderr.decode().splitlines() if "FPGA-backed" in line
    ]
    assert len(warnings) == 1


def test_the_default_root_accepts_nothing_but_the_ps_xadc(daemon_binary):
    """Matching on "adc_wiz" only catches the wizard by the name it happens to
    have. On a real board anything unrecognised is refused as well, because the
    cost of being wrong is a reset -- while a caller that overrode --iio-root
    still gets the permissive behaviour the fixtures rely on.
    """
    process = subprocess.Popen(
        [str(daemon_binary), "--port", str(_free_port())],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        time.sleep(0.5)
    finally:
        process.terminate()
    _stdout, stderr = process.communicate(timeout=5)
    assert "restricting discovery to the PS XADC" in stderr.decode()


def test_an_overridden_root_is_not_restricted(daemon, tmp_path):
    root, _device = make_iio_root(tmp_path)
    server = daemon(root)

    assert server.request(b"STATUS\n").startswith(b"RPT1 ")

    server.process.terminate()
    _stdout, stderr = server.process.communicate(timeout=5)
    assert "restricting discovery" not in stderr.decode()


def test_an_unclassifiable_device_is_still_usable(daemon, tmp_path):
    """Other hardware (and the plain test tree) has no f8007100 in its path."""
    root, _device = make_iio_root(tmp_path)
    server = daemon(root)

    assert server.request(b"STATUS\n").startswith(b"RPT1 ")


def test_version_request(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    server = daemon(root)
    assert server.request(b"VERSION\n") == f"RPT1 VERSION {rpt.BUNDLED_VERSION}\n".encode()


def test_unknown_request_is_rejected(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    server = daemon(root)
    assert server.request(b"REBOOT\n") == b"RPT1 ERR COMMAND\n"
    assert server.request(b"\n") == b"RPT1 ERR COMMAND\n"
    assert server.request(b"status\n") == b"RPT1 ERR COMMAND\n"


def test_crlf_line_ending_is_tolerated(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    server = daemon(root)
    assert server.request(b"STATUS\r\n").startswith(b"RPT1 ")


def test_oversized_request_is_bounded(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    server = daemon(root)
    # No newline, far beyond MAX_REQUEST: the daemon must answer and close
    # rather than buffer.
    assert server.request(b"A" * 4096) == b"RPT1 ERR COMMAND\n"


def test_missing_xadc_reports_a_protocol_error(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path, raw=None, offset=None, scale=None)
    server = daemon(root)
    assert server.request(b"STATUS\n") == b"RPT1 ERR XADC\n"
    assert rpt.parse_status_line("RPT1 ERR XADC").state == rpt.STATE_ERROR


def test_malformed_sysfs_value_reports_a_protocol_error(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path, raw="not-a-number")
    server = daemon(root)
    assert server.request(b"STATUS\n") == b"RPT1 ERR XADC\n"


def test_xadc_disappearing_at_runtime_does_not_crash(daemon, tmp_path):
    root, device = make_iio_root(tmp_path)
    server = daemon(root)
    assert server.request(b"STATUS\n").startswith(b"RPT1 ")

    (device / "in_temp0_raw").unlink()
    assert server.request(b"STATUS\n") == b"RPT1 ERR XADC\n"

    # ...and it recovers when the file comes back.
    (device / "in_temp0_raw").write_text("2504")
    assert server.request(b"STATUS\n").startswith(b"RPT1 ")
    assert server.process.poll() is None


def test_silent_client_is_dropped_and_the_daemon_keeps_serving(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    server = daemon(root)

    # Connect and say nothing; the daemon's receive timeout closes it.
    started = time.monotonic()
    with socket.create_connection(("127.0.0.1", server.port), timeout=10) as s:
        s.settimeout(10)
        assert s.recv(64) == b""
    elapsed = time.monotonic() - started
    assert elapsed < 5, "the silent client must be dropped, not held forever"

    assert server.request(b"STATUS\n").startswith(b"RPT1 ")


def test_client_disconnecting_early_does_not_kill_the_daemon(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    server = daemon(root)

    for _ in range(5):
        server.request(b"STATUS", close_early=True)

    assert server.process.poll() is None
    assert server.request(b"STATUS\n").startswith(b"RPT1 ")


def test_returns_to_accept_after_every_request(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    server = daemon(root)
    for _ in range(25):
        assert server.request(b"STATUS\n").startswith(b"RPT1 ")
    assert server.process.poll() is None


@pytest.mark.skipif(
    not hasattr(os, "times") or sys.platform == "darwin",
    reason="per-process CPU accounting via /proc is Linux-specific",
)
def test_idle_daemon_does_not_busy_loop(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    server = daemon(root)
    stat_path = Path(f"/proc/{server.process.pid}/stat")
    if not stat_path.exists():
        pytest.skip("/proc not available")

    def cpu_ticks() -> int:
        fields = stat_path.read_text().rsplit(") ", 1)[1].split()
        # utime + stime, fields 14 and 15 of proc(5) (1-based, after comm).
        return int(fields[11]) + int(fields[12])

    before = cpu_ticks()
    time.sleep(1.0)
    after = cpu_ticks()

    # Blocked in accept() the whole time: a handful of ticks at most, versus
    # ~100/s for a spin loop.
    assert after - before <= 3


def test_bad_port_argument_is_rejected(daemon_binary):
    result = subprocess.run(
        [str(daemon_binary), "--port", "not-a-port"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "invalid port" in result.stderr


def test_version_flag(daemon_binary):
    result = subprocess.run(
        [str(daemon_binary), "--version"], capture_output=True, text=True
    )
    assert result.returncode == 0
    assert result.stdout.strip() == rpt.BUNDLED_VERSION


def test_daemon_is_quiet_during_normal_requests(daemon, tmp_path):
    """systemd journal traffic must not scale with request count."""
    root, _ = make_iio_root(tmp_path)
    server = daemon(root)
    for _ in range(10):
        server.request(b"STATUS\n")
    server.process.terminate()
    _stdout, stderr = server.process.communicate(timeout=5)
    # Exactly the three startup lines (the device it settled on, whether it
    # has a supply channel, and the listening port) -- nothing per request.
    assert len(stderr.decode().strip().splitlines()) == 3


# --- host metrics --------------------------------------------------------
#
# The daemon reads CPU, memory, load, uptime and free disk from /proc and
# statvfs() on the same request that reads the temperature. `--proc-root` lets
# these run against a fixture tree, so they exercise the real parsing on a
# machine that has no /proc at all (macOS) as well as on CI.

PROC_STAT = "cpu  1000 10 200 8000 50 0 5 0 0 0\ncpu0 500 5 100 4000 25 0 2 0 0 0\n"
# Same counters advanced by 900 jiffies total, 400 of them idle: 500/900 busy.
PROC_STAT_LATER = "cpu  1500 10 200 8400 50 0 5 0 0 0\n"
PROC_MEMINFO = (
    "MemTotal:         509216 kB\n"
    "MemFree:          100000 kB\n"
    "MemAvailable:     311044 kB\n"
    "Buffers:            1000 kB\n"
)


def make_proc_root(tmp_path, *, stat=PROC_STAT, meminfo=PROC_MEMINFO,
                   loadavg="0.41 0.55 0.60 1/93 1234\n", uptime="690.23 1300.11\n"):
    root = tmp_path / "proc"
    root.mkdir(parents=True, exist_ok=True)
    for name, content in (
        ("stat", stat),
        ("meminfo", meminfo),
        ("loadavg", loadavg),
        ("uptime", uptime),
    ):
        if content is not None:
            (root / name).write_text(content)
    return root


def _metrics(response: bytes) -> rpt.HostMetrics:
    """Parse a STATUS response the way the gateway does."""
    reading = rpt.parse_status_line(response.decode())
    assert reading.state == rpt.STATE_RUNNING, reading
    assert reading.metrics is not None
    return reading.metrics


def test_status_reports_host_metrics_alongside_the_temperature(daemon, tmp_path):
    root, _device = make_iio_root(tmp_path)
    server = daemon(root, make_proc_root(tmp_path))

    metrics = _metrics(server.request(b"STATUS\n"))

    assert metrics.load1 == 0.41
    assert metrics.mem_total_kb == 509216
    assert metrics.mem_available_kb == 311044
    assert metrics.uptime_s == 690.2
    # statvfs("/") is the real root filesystem in every environment this runs
    # in, so assert it was reported rather than pinning a number.
    assert metrics.root_free_kb is not None and metrics.root_free_kb > 0


def test_cpu_usage_is_measured_between_two_requests(daemon, tmp_path):
    """There is no sampling timer: the previous request is the baseline.

    That makes `cpu` the busy fraction over the caller's own polling interval,
    which is what a 30 s poll wants -- and it costs one cached counter pair
    rather than a thread.
    """
    root, _device = make_iio_root(tmp_path)
    proc = make_proc_root(tmp_path)
    server = daemon(root, proc)

    # Nothing to measure against yet, so no figure is invented.
    assert _metrics(server.request(b"STATUS\n")).cpu_percent is None

    (proc / "stat").write_text(PROC_STAT_LATER)

    assert _metrics(server.request(b"STATUS\n")).cpu_percent == pytest.approx(55.6, abs=0.1)


def test_a_request_too_soon_after_the_last_reuses_the_previous_figure(daemon, tmp_path):
    """A sliver of a window is noise; two clients must not produce it."""
    root, _device = make_iio_root(tmp_path)
    proc = make_proc_root(tmp_path)
    server = daemon(root, proc)

    server.request(b"STATUS\n")
    (proc / "stat").write_text(PROC_STAT_LATER)
    first = _metrics(server.request(b"STATUS\n")).cpu_percent

    # Counters have not moved since, so there is no new window to measure.
    second = _metrics(server.request(b"STATUS\n")).cpu_percent

    assert first == second == pytest.approx(55.6, abs=0.1)


def test_restarted_counters_do_not_produce_a_bogus_figure(daemon, tmp_path):
    """After a reboot the jiffies start over; a delta against the old baseline
    would be fiction, so the figure is withdrawn until a fresh window exists."""
    root, _device = make_iio_root(tmp_path)
    proc = make_proc_root(tmp_path)
    server = daemon(root, proc)

    server.request(b"STATUS\n")
    (proc / "stat").write_text(PROC_STAT_LATER)
    assert _metrics(server.request(b"STATUS\n")).cpu_percent is not None

    (proc / "stat").write_text("cpu  1 0 0 5 0 0 0 0 0 0\n")

    assert _metrics(server.request(b"STATUS\n")).cpu_percent is None


def test_an_absent_proc_still_reports_the_temperature(daemon, tmp_path):
    """Every metric is optional. Losing the tail must not lose the reading."""
    root, _device = make_iio_root(tmp_path)
    server = daemon(root, tmp_path / "no-such-proc")

    response = server.request(b"STATUS\n")

    expected = (2504 + -2219) * 123.040771484 / 1000.0
    assert response.startswith(f"RPT1 {expected:.2f}".encode())
    metrics = _metrics(response)
    assert metrics.cpu_percent is None
    assert metrics.load1 is None
    assert metrics.mem_total_kb is None
    assert metrics.uptime_s is None


def test_memavailable_falls_back_to_memfree(daemon, tmp_path):
    """Kernels before 3.14 have no MemAvailable, and Red Pitaya images in the
    field are old. Reporting nothing there would be a silent gap."""
    root, _device = make_iio_root(tmp_path)
    proc = make_proc_root(
        tmp_path,
        meminfo="MemTotal:         509216 kB\nMemFree:          100000 kB\n",
    )
    server = daemon(root, proc)

    metrics = _metrics(server.request(b"STATUS\n"))

    assert metrics.mem_total_kb == 509216
    assert metrics.mem_available_kb == 100000


def test_a_garbled_proc_file_drops_only_its_own_metric(daemon, tmp_path):
    root, _device = make_iio_root(tmp_path)
    proc = make_proc_root(tmp_path, stat="not a stat file at all\n", loadavg="nonsense\n")
    server = daemon(root, proc)

    metrics = _metrics(server.request(b"STATUS\n"))

    assert metrics.cpu_percent is None
    assert metrics.load1 is None
    # ...while the files that were fine still reported.
    assert metrics.mem_total_kb == 509216
    assert metrics.uptime_s == 690.2


def test_the_response_fits_the_gateways_read_limit(daemon, tmp_path):
    """The gateway caps one line at MAX_RESPONSE_BYTES and drops the peer past
    it, so a full metric tail must fit with room to spare."""
    root, _device = make_iio_root(tmp_path, rail_raw="2458")
    proc = make_proc_root(tmp_path)
    server = daemon(root, proc)

    server.request(b"STATUS\n")  # prime the CPU baseline so `cpu` is present too
    (proc / "stat").write_text(PROC_STAT_LATER)
    response = server.request(b"STATUS\n")

    assert b"cpu=" in response
    assert b" vccaux=" in response
    assert response.endswith(b"\n")
    assert len(response) <= rpt.MAX_RESPONSE_BYTES


# --- rail voltage (vccaux) -----------------------------------------------
#
# The FPGA auxiliary rail, nominally 1.8 V, read from the PS XADC. The channel
# is only ever looked up on the device already chosen for the temperature, and
# it is matched by name suffix rather than by a fixed index.


def _rail(response: bytes) -> float | None:
    return _metrics(response).vccaux_v


def test_status_reports_the_rail_voltage(daemon, tmp_path):
    root, _device = make_iio_root(tmp_path, rail_raw="2458")
    server = daemon(root, make_proc_root(tmp_path))

    response = server.request(b"STATUS\n")

    # 2458 * 0.732421875 mV = 1.800 V. No divider: the rail is measured direct.
    assert response.rstrip(b"\n").endswith(
        f" vccaux={expected_rail(2458):.3f}".encode()
    )
    assert f"{expected_rail(2458):.3f}" == "1.800"
    assert _rail(response) == round(expected_rail(2458), 3)
    # ...alongside, not instead of, everything else.
    metrics = _metrics(response)
    assert metrics.mem_total_kb == 509216
    assert metrics.uptime_s == 690.2


@pytest.mark.parametrize("raw", ["2400", "2458", "2500", "2550"])
def test_the_rail_conversion_has_no_divider(daemon, tmp_path, raw):
    """1.76 V .. 1.87 V: the range where tens of mV between boards matter."""
    root, _device = make_iio_root(tmp_path, rail_raw=raw)
    server = daemon(root)

    value = _rail(server.request(b"STATUS\n"))

    assert value is not None
    assert abs(value - expected_rail(int(raw))) <= 0.0005


def test_the_rail_scale_is_read_from_sysfs_not_assumed(daemon, tmp_path):
    """A different scale (a different driver) must change the result."""
    root, _device = make_iio_root(
        tmp_path, rail_raw="7373", rail_scale="0.244140625"
    )
    server = daemon(root)

    assert _rail(server.request(b"STATUS\n")) == round(
        expected_rail(7373, 0.244140625), 3
    )


def test_the_rail_is_found_at_any_channel_index(daemon, tmp_path):
    """Regression guard for the bug that made 1.3.0 report nothing.

    That release looked for a hardcoded `in_voltage8_vpvn_raw`. The channel is
    identified by its name suffix, so the index it happens to sit at in the
    driver's table is not allowed to matter.
    """
    root, _device = make_iio_root(
        tmp_path, rail_raw="2458", rail_channel="in_voltage11"
    )
    server = daemon(root)

    assert _rail(server.request(b"STATUS\n")) == round(expected_rail(2458), 3)


def test_a_device_without_the_rail_channel_omits_vccaux_only(daemon, tmp_path):
    root, _device = make_iio_root(tmp_path)  # no *_vccaux_*
    server = daemon(root, make_proc_root(tmp_path))

    response = server.request(b"STATUS\n")

    assert b"vccaux=" not in response
    metrics = _metrics(response)
    assert metrics.vccaux_v is None
    assert metrics.load1 == 0.41
    assert metrics.mem_total_kb == 509216

    server.process.terminate()
    _stdout, stderr = server.process.communicate(timeout=5)
    assert "vccaux will not be reported" in stderr.decode()


@pytest.mark.parametrize("scale", [None, "garbage", "0", "-0.73", "nan"])
def test_a_missing_or_bad_rail_scale_omits_vccaux(daemon, tmp_path, scale):
    root, _device = make_iio_root(tmp_path, rail_raw="2458", rail_scale=scale)
    server = daemon(root)

    response = server.request(b"STATUS\n")

    assert response.startswith(b"RPT1 ")
    assert b"ERR" not in response
    assert b"vccaux=" not in response


@pytest.mark.parametrize("raw", ["0", "99999", "-2458", "garbage", ""])
def test_an_implausible_rail_reading_omits_vccaux_only(daemon, tmp_path, raw):
    """0 V and 73 V are a broken read, not a rail to report."""
    root, _device = make_iio_root(tmp_path, rail_raw=raw)
    server = daemon(root, make_proc_root(tmp_path))

    response = server.request(b"STATUS\n")

    assert b"vccaux=" not in response
    assert _metrics(response).mem_total_kb == 509216


def test_the_rail_channel_vanishing_at_runtime_is_harmless(daemon, tmp_path):
    root, device = make_iio_root(tmp_path, rail_raw="2458")
    server = daemon(root)
    assert b"vccaux=" in server.request(b"STATUS\n")

    (device / f"{RAIL_CHANNEL}_vccaux_raw").unlink()
    response = server.request(b"STATUS\n")
    assert response.startswith(b"RPT1 ")
    assert b"ERR" not in response
    assert b"vccaux=" not in response

    (device / f"{RAIL_CHANNEL}_vccaux_raw").write_text("2458")
    assert b"vccaux=1.800" in server.request(b"STATUS\n")
    assert server.process.poll() is None


def test_the_rail_is_read_from_the_ps_xadc_only(daemon, tmp_path):
    """Both devices carry a vccaux channel; the PL one must never be read."""
    root = make_board_like_iio_root(tmp_path, ps_rail="2458", pl_rail="2000")
    server = daemon(root)

    assert _rail(server.request(b"STATUS\n")) == round(expected_rail(2458), 3)

    server.process.terminate()
    _stdout, stderr = server.process.communicate(timeout=5)
    text = stderr.decode()
    assert f"iio_device0/{RAIL_CHANNEL}_vccaux_raw" in text
    assert "iio_device1/in_voltage" not in text


def test_a_ps_xadc_without_the_rail_does_not_fall_back_to_the_pl_one(
    daemon, tmp_path
):
    """The channel is not a reason to pick a different device."""
    root = make_board_like_iio_root(tmp_path, pl_rail="2458")
    server = daemon(root)

    response = server.request(b"STATUS\n")

    ps_temperature = (2504 + -2219) * 123.040771484 / 1000.0
    assert response.startswith(f"RPT1 {ps_temperature:.2f}".encode())
    assert b"vccaux=" not in response


def test_a_pl_only_board_with_the_rail_still_reports_an_error(daemon, tmp_path):
    root = make_board_like_iio_root(tmp_path, ps=False, pl_rail="2458")
    server = daemon(root)

    assert server.request(b"STATUS\n") == b"RPT1 ERR XADC\n"


# --- storage probe and STUCK (1.5.0) ----------------------------------------
#
# When the SD card stops completing writes, the probe thread blocks in the
# kernel and the request path must keep answering. A FIFO stands in for the
# stalled card: opening one for writing blocks until a reader appears, which
# never happens here.


def _request_all(server: Daemon, payload: bytes, timeout: float = 2.0) -> bytes:
    """Read a multi-line reply to the end (the daemon closes after it)."""
    with socket.create_connection(("127.0.0.1", server.port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(payload)
        chunks = []
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)


def _wait_for_metrics(server: Daemon, predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while True:
        metrics = _metrics(server.request(b"STATUS\n"))
        if predicate(metrics) or time.monotonic() > deadline:
            return metrics
        time.sleep(0.2)


def test_the_storage_probe_writes_and_reports(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    probe = tmp_path / "card" / "storage-probe"  # parent created by the daemon
    server = daemon(root, storage_probe=str(probe), storage_interval=1)

    metrics = _wait_for_metrics(server, lambda m: m.storage_age_s is not None)

    assert metrics.storage_busy_s == 0.0
    assert metrics.storage_age_s is not None and metrics.storage_age_s <= 2.0
    assert metrics.storage_probe_ms is not None
    assert metrics.storage_errno is None
    assert metrics.storage_stalled is False
    assert probe.read_text().strip().isdigit()


def test_a_stalled_card_is_reported_while_requests_are_still_served(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    fifo = tmp_path / "stalled-card"
    os.mkfifo(fifo)
    server = daemon(root, storage_probe=str(fifo), storage_interval=1)

    time.sleep(2.2)
    started = time.monotonic()
    metrics = _metrics(server.request(b"STATUS\n"))

    # The probe has been waiting since startup and never completed...
    assert metrics.storage_busy_s is not None and metrics.storage_busy_s >= 2.0
    assert metrics.storage_age_s is None
    # ...and the request did not wait for it.
    assert time.monotonic() - started < 1.0
    # STUCK still answers too.
    assert _request_all(server, b"STUCK\n").startswith(b"RPT1 STUCK ")


def test_a_failed_write_reports_its_errno(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    not_a_dir = tmp_path / "plain-file"
    not_a_dir.write_text("")
    server = daemon(root, storage_probe=str(not_a_dir / "probe"), storage_interval=1)

    metrics = _wait_for_metrics(server, lambda m: m.storage_errno is not None)

    assert metrics.storage_errno == 20  # ENOTDIR
    assert metrics.storage_stalled is True


def test_the_probe_can_be_turned_off(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    server = daemon(root)  # the fixture passes --storage-probe ""
    response = server.request(b"STATUS\n")
    assert b"stor_" not in response


def test_a_bad_storage_interval_is_rejected(daemon_binary):
    result = subprocess.run(
        [str(daemon_binary), "--storage-interval", "0"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "invalid storage interval" in result.stderr


def test_sigterm_stops_the_daemon_with_the_probe_blocked(daemon, tmp_path):
    """The probe thread runs with SIGTERM blocked, so the signal reaches the
    thread sitting in accept() -- even while the probe is stuck in the kernel."""
    root, _ = make_iio_root(tmp_path)
    fifo = tmp_path / "stalled-card"
    os.mkfifo(fifo)
    server = daemon(root, storage_probe=str(fifo), storage_interval=1)
    time.sleep(0.5)

    server.process.terminate()
    assert server.process.wait(timeout=3) == 0


def make_task(proc: Path, pid: int, tid: int, *, state: str, comm: str,
              start: int = 5000, wchan: str | None = "io_schedule",
              process_comm: str | None = None) -> None:
    task = proc / str(pid) / "task" / str(tid)
    task.mkdir(parents=True, exist_ok=True)
    # The fields after ") " up to starttime, which is the 20th of them.
    tail = [state] + ["0"] * 18 + [str(start)] + ["0"] * 20
    (task / "stat").write_text(f"{tid} ({comm}) {' '.join(tail)}\n")
    if wchan is not None:
        (task / "wchan").write_text(wchan)
    if process_comm is not None:
        (proc / str(pid) / "comm").write_text(process_comm + "\n")


def test_stuck_lists_threads_in_state_d(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    proc = make_proc_root(tmp_path)
    make_task(proc, 412, 412, state="S", comm="python3", process_comm="python3")
    make_task(proc, 412, 415, state="D", comm="python3", start=9031,
              wchan="folio_wait_bit")
    make_task(proc, 96, 96, state="D", comm="jbd2/mmcblk0p2", start=211,
              wchan="jbd2_journal_commit_transaction",
              process_comm="jbd2/mmcblk0p2")
    # A comm with a space and a parenthesis, which stat does not escape.
    make_task(proc, 700, 700, state="D", comm="odd (name)", start=1,
              wchan=None, process_comm="odd (name)")
    server = daemon(root, proc)

    reply = _request_all(server, b"STUCK\n").decode()
    report = rpt.parse_stuck_response(reply)

    assert reply.endswith("RPT1 END\n")
    assert report is not None and report.total == 3
    by_tid = {thread.tid: thread for thread in report.threads}
    assert set(by_tid) == {415, 96, 700}
    assert by_tid[415].identity == (412, 415, 9031)
    assert by_tid[415].process == "python3"
    assert by_tid[415].wchan == "folio_wait_bit"
    assert by_tid[96].wchan == "jbd2_journal_commit_transaction"
    assert by_tid[700].comm == "odd_(name)"
    assert by_tid[700].wchan == "?"


def test_stuck_with_nothing_stuck(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    proc = make_proc_root(tmp_path)
    make_task(proc, 1, 1, state="S", comm="systemd")
    server = daemon(root, proc)
    assert _request_all(server, b"STUCK\n") == b"RPT1 STUCK 0\nRPT1 END\n"


def test_a_long_stuck_list_is_capped_but_counted(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    proc = make_proc_root(tmp_path)
    for pid in range(100, 160):
        make_task(proc, pid, pid, state="D", comm="kworker", wchan="io_schedule")
    server = daemon(root, proc)

    reply = _request_all(server, b"STUCK\n")
    report = rpt.parse_stuck_response(reply.decode())

    assert report is not None and report.total == 60
    assert len(report.threads) == 48
    assert len(reply) <= rpt.MAX_STUCK_RESPONSE_BYTES


def test_status_with_every_key_still_fits_the_read_limit(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path, rail_raw="2458")
    proc = make_proc_root(tmp_path)
    not_a_dir = tmp_path / "plain-file"
    not_a_dir.write_text("")
    journal = make_journal_dir(tmp_path, age_s=99_999)
    make_journald(proc, 4242, state="D",
                  wchan="jbd2_journal_commit_transaction_and_some_more")
    server = daemon(root, proc, storage_probe=str(not_a_dir / "p"),
                    storage_interval=1, journal_dir=str(journal))
    server.request(b"STATUS\n")
    (proc / "stat").write_text(PROC_STAT_LATER)
    time.sleep(1.2)
    response = server.request(b"STATUS\n")

    assert b"cpu=" in response and b"stor_err=" in response and b"vccaux=" in response
    assert b"jrnl_age=" in response and b"jrnl_wchan=" in response
    assert len(response) <= rpt.MAX_RESPONSE_BYTES


# --- the journal (1.6.0+) --------------------------------------------------


def make_journal_dir(tmp_path: Path, *, age_s: float) -> Path:
    """A fake /var/log/journal: an active file `age_s` old in a machine-id
    directory, an older archived one, and a newer file that is not a journal."""
    root = tmp_path / "journal"
    machine = root / "0123456789abcdef"
    machine.mkdir(parents=True)
    now = time.time()
    for name, age in (
        ("system.journal", age_s),
        ("system@0001-0002.journal", age_s + 5000),
        ("notes.txt", 0),
    ):
        path = machine / name
        path.write_text("")
        os.utime(path, (now - age, now - age))
    return root


def make_journald(proc: Path, pid: int, *, state: str = "S",
                  wchan: str = "do_epoll_wait") -> None:
    directory = proc / str(pid)
    directory.mkdir(parents=True, exist_ok=True)
    tail = [state] + ["0"] * 18 + ["421"] + ["0"] * 20
    (directory / "stat").write_text(f"{pid} (systemd-journal) {' '.join(tail)}\n")
    (directory / "comm").write_text("systemd-journal\n")
    (directory / "wchan").write_text(wchan)


def test_the_journal_age_comes_from_the_newest_journal_file(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    journal = make_journal_dir(tmp_path, age_s=1200)
    server = daemon(root, storage_interval=1, journal_dir=str(journal))

    metrics = _wait_for_metrics(server, lambda m: m.journal_age_s is not None)

    # The active file, not the archive and not the newer non-journal file.
    assert metrics.journal_age_s is not None
    assert 1195 <= metrics.journal_age_s <= 1210
    assert metrics.journal_stopped is True


def test_journald_state_and_wait_point_are_reported(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    proc = make_proc_root(tmp_path)
    make_task(proc, 12, 12, state="S", comm="bash", process_comm="bash")
    make_journald(proc, 77, state="D", wchan="jbd2_log_wait_commit")
    journal = make_journal_dir(tmp_path, age_s=10)
    server = daemon(root, proc, storage_interval=1, journal_dir=str(journal))

    metrics = _wait_for_metrics(server, lambda m: m.journal_age_s is not None)

    assert metrics.journald_state == "D"
    assert metrics.journald_wchan == "jbd2_log_wait_commit"
    assert metrics.journal_stopped is False


def test_a_restarted_journald_is_found_again(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    proc = make_proc_root(tmp_path)
    make_journald(proc, 77, state="S")
    server = daemon(root, proc, journal_dir=str(tmp_path / "no-journal"))
    assert _metrics(server.request(b"STATUS\n")).journald_state == "S"

    shutil.rmtree(proc / "77")
    make_journald(proc, 901, state="R", wchan="0")
    assert _metrics(server.request(b"STATUS\n")).journald_state == "R"

    shutil.rmtree(proc / "901")
    metrics = _metrics(server.request(b"STATUS\n"))
    assert metrics.journald_state is None
    # No journal directory: no age either, so no verdict.
    assert metrics.journal_age_s is None
    assert metrics.journal_stopped is False


def test_the_journal_age_is_reported_while_the_probe_is_stuck(daemon, tmp_path):
    """The journal is checked before the probe writes, so a stalled card does
    not leave the journal age unreported."""
    root, _ = make_iio_root(tmp_path)
    fifo = tmp_path / "stalled-card"
    os.mkfifo(fifo)
    journal = make_journal_dir(tmp_path, age_s=300)
    server = daemon(root, storage_probe=str(fifo), storage_interval=1,
                    journal_dir=str(journal))

    time.sleep(1.5)
    metrics = _metrics(server.request(b"STATUS\n"))

    assert metrics.storage_busy_s is not None and metrics.storage_busy_s >= 1.0
    assert metrics.journal_age_s is not None and metrics.journal_age_s >= 300


def test_the_journal_check_can_be_turned_off(daemon, tmp_path):
    root, _ = make_iio_root(tmp_path)
    proc = make_proc_root(tmp_path)
    make_journald(proc, 77)
    server = daemon(root, proc)  # the fixture passes --journal-dir ""
    assert b"jrnl_" not in server.request(b"STATUS\n")
