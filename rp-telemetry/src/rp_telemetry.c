/*
 * rp-telemetry -- minimal Zynq die-temperature telemetry daemon for the
 * Red Pitaya STEMlab 125-14 (Gen 1).
 *
 * Design goal: as close to zero CPU as a network service can get. The request
 * path spends its life blocked in accept(). There is no polling loop, no HTTP,
 * no JSON, and no periodic logging; the one background job is the storage
 * probe (one small synced write a minute, see "Storage stalls"). A request costs
 * one accept(), one recv(), one open/read/close of a single sysfs file, one
 * send(), and one close() -- plus the few /proc reads and the one extra
 * sysfs read described below.
 *
 * Protocol (line oriented, one request per connection):
 *
 *     ->  "STATUS\n"     <-  "RPT1 57.34 cpu=3.2 load1=0.41 memtotal=509216
 *                             memavail=311044 uptime=690.2 rootfree=1204880
 *                             vccaux=1.802\n"
 *                             (one line; temperature in degrees Celsius,
 *                              followed by zero or more key=value host metrics)
 *                        <-  "RPT1 ERR XADC\n"    (sysfs read failed)
 *     ->  "VERSION\n"    <-  "RPT1 VERSION 1.6.0\n"
 *     ->  "STUCK\n"      <-  "RPT1 STUCK 2\n"
 *                             "D 412 415 9031 python3 python3 wait_on_page_bit\n"
 *                             "D 96 96 211 jbd2/mmcblk0p2 jbd2/mmcblk0p2 io_schedule\n"
 *                             "RPT1 END\n"
 *                             (since 1.5.0; see "Storage stalls" below)
 *     ->  anything else  <-  "RPT1 ERR COMMAND\n"
 *
 * The key=value tail is an *extension*: every key is independently optional,
 * and a reader that does not recognise one must ignore it. A client too old to
 * know about the tail parses the temperature exactly as before, which is why
 * this is not a new command -- see rp_telemetry.py's parse_status_line().
 *
 * Host metrics come from /proc and statvfs(), one small read each, on the same
 * request that reads the temperature. Nothing here samples on a timer: `cpu` is
 * the busy fraction *since the previous STATUS request*, computed from cached
 * /proc/stat counters, so a 30 s poll yields a 30 s average for free.
 *
 * Temperature source: the Zynq *processing-system* XADC exposed through Linux
 * IIO. The device directory is discovered once at startup by scanning
 * /sys/bus/iio/devices; the FPGA-backed XADC wizard, which carries the same
 * IIO name and whose registers vanish when the bitstream is reprogrammed, is
 * refused -- as is anything else that is not demonstrably the PS XADC (see
 * xadc_rank()). `in_temp0_offset` and `in_temp0_scale` are read
 * once at the same time (they are constants of the XADC transfer function).
 * Only `in_temp0_raw` is re-read per request.
 *
 *     temperature_c = (raw + offset) * scale / 1000.0
 *
 * Rail voltage (`vccaux`, since 1.4.0): the FPGA auxiliary supply, nominally
 * 1.8 V, read from the same PS XADC device already chosen for the temperature
 * -- never by scanning for it -- so it inherits the PS-only guarantee above.
 * `<channel>_vccaux_scale` is in mV per LSB and is read once at discovery;
 * `<channel>_vccaux_raw` is read per request.
 *
 *     vccaux = raw * scale / 1000.0
 *
 * The channel is found by *name suffix*, not by a fixed index: 1.3.0 tried to
 * read the +5 V input through the XADC's VP/VN pair at a hardcoded
 * `in_voltage8_vpvn_raw` and reported nothing on every board, because the
 * xilinx-xadc driver gives VP/VN no name suffix and, more to the point, this
 * board's devicetree declares no external channels at all. Only the internal
 * rails exist on the PS device. See TROUBLESHOOTING.md.
 *
 * What this is and is not: `vccaux` is a *regulated output*, not the board's
 * +5 V input, so a supply that sags a little is hidden by the regulator. It is
 * sampled once per STATUS request (every ~30 s from the gateway), so it shows
 * static or slowly varying rail levels, never millisecond droops. A missing
 * channel or an implausible value just leaves `vccaux` out.
 *
 * Storage stalls (since 1.5.0). The boards' worst failure is the SD card
 * ceasing to complete writes: the journal stops, everything that touches the
 * card piles up in state D, and the board runs on for hours before the
 * watchdog resets it -- taking every on-card record of what happened with it.
 * The network keeps working throughout, so this daemon reports it:
 *
 *   * A probe thread writes and fdatasync()s one small file on the card once a
 *     minute (`--storage-probe`). It is the daemon's only background work, and
 *     it never holds the lock the request path takes while it is inside a
 *     system call: when the card stops answering, the probe thread blocks and
 *     requests are still served. STATUS then carries
 *       stor_busy  seconds the current probe has been waiting (0 when idle)
 *       stor_age   seconds since a probe last completed
 *       stor_ms    how long the last completed probe took, in milliseconds
 *       stor_err   errno of the last probe, only when it failed (EROFS after
 *                  ext4 remounted the card read-only, for one)
 *   * STUCK lists every thread in state D with the kernel function it waits in
 *     (`wchan`): pid, tid, start time, thread comm, process comm, wchan. It
 *     reads only /proc/<pid>/task/<tid>/stat and wchan and the leader's comm --
 *     never cmdline, environ or maps, which take the memory lock a stuck
 *     process may hold. These kernels have no /proc/<tid>/stack. The gateway
 *     asks for it on every poll while a board's storage looks stalled, and
 *     every ten minutes otherwise.
 *
 * Journal (since 1.6.0). A board's journal can stop being written while the
 * card still takes other writes: Absorption's did on 2026-12-08, 30 h before a
 * watchdog reset, with the storage probe healthy throughout. So the same
 * background thread also records the newest modification time of the journal
 * files (`--journal-dir`; journald touches the active file on every write),
 * and STATUS carries
 *       jrnl_age    seconds since a journal file was last written
 *       jrnl_state  journald's process state (S, R, D, ...), when it is running
 *       jrnl_wchan  the kernel function journald waits in
 * The stat() calls happen on the background thread, never on the request path,
 * for the same reason as the probe: on a stalled card they could block. The
 * journald lookup reads only /proc, and caches the pid.
 *
 * The service answers only the fixed protocol above: there is no code path
 * that executes anything supplied by a client. It is intended for a trusted
 * lab LAN, consistent with the rest of this repo's security model.
 */

/*
 * Must precede every include. On 32-bit ARM (the Red Pitaya's target), glibc's
 * non-LFS readdir() fails with EOVERFLOW whenever a directory entry's inode
 * number does not fit in 32 bits, which would make XADC discovery fail
 * outright. Defined here rather than in the build flags so the daemon is
 * correct however it happens to be compiled.
 */
#define _FILE_OFFSET_BITS 64

#include <dirent.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <netinet/in.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/time.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#define RPT_VERSION "1.6.0"
#define RPT_PROTOCOL "RPT1"

#define DEFAULT_PORT 18864
#define DEFAULT_IIO_ROOT "/sys/bus/iio/devices"
#define DEFAULT_PROC_ROOT "/proc"
/* Filesystem whose free space is reported. On every Red Pitaya image this
 * is the SD card, and filling it is a common and otherwise silent death. */
#define ROOT_FS_PATH "/"

/* A request is at most "VERSION\r\n". Anything longer is malformed by
 * definition, so the read buffer is a hard cap on what one client can make us
 * buffer. */
#define MAX_REQUEST 64
/* A STATUS line carrying every metric is ~110 bytes. The margin is for future
 * keys; it must stay at or below MAX_RESPONSE_BYTES in rp_telemetry.py, which
 * is the gateway's read limit for one line. */
#define MAX_RESPONSE 256
/* Receive/send timeout on an accepted socket. A client that connects and then
 * says nothing is dropped after this long instead of pinning the daemon. */
#define CLIENT_TIMEOUT_S 2

#define PATH_MAX_LEN 512

/* The storage probe: one small write plus fdatasync() on the SD card per
 * interval. Once a minute keeps the wear negligible next to the journal, and a
 * stall is still seen within a poll or two of the gateway's 30 s cadence. */
#define DEFAULT_STORAGE_PROBE "/var/lib/rp-telemetry/storage-probe"
#define DEFAULT_STORAGE_INTERVAL_S 60
/* Where journald keeps its persistent files (one subdirectory per machine id),
 * and the comm name the kernel gives journald (truncated to 15 characters). */
#define DEFAULT_JOURNAL_DIR "/var/log/journal"
#define JOURNALD_COMM "systemd-journal"

/* STUCK: at most this many thread lines, in a response of at most this many
 * bytes. The header's count is always the full number of D threads, so a
 * capped list still says how many there were. */
#define MAX_STUCK_LINES 48
#define MAX_STUCK_RESPONSE 4096

/*
 * The Zynq-7000 processing-system XADC, at a fixed address on every board.
 * See xadc_rank() for why the device has to be identified by address rather
 * than by its IIO name.
 */
#define PS_XADC_MARKER "f8007100"
/* Substring of the PL XADC wizard's device path ("83c00000.xadc_wiz"). */
#define PL_XADC_MARKER "adc_wiz"

/*
 * The rail reported alongside the temperature: the FPGA auxiliary supply,
 * nominally 1.8 V. Matched by name suffix over the chosen device's channels
 * rather than by a fixed index -- the index is stable in the xilinx-xadc
 * channel table today, but this daemon has already shipped one release that
 * reported nothing because it hardcoded a channel filename.
 */
#define RAIL_KEY "vccaux"
#define RAIL_CHANNEL_PREFIX "in_voltage"
#define RAIL_SUFFIX_RAW "_" RAIL_KEY "_raw"
#define RAIL_SUFFIX_SCALE "_" RAIL_KEY "_scale"
/* Rejects garbled sysfs values only; this is not a health threshold. */
#define RAIL_MIN_PLAUSIBLE_V 0.5
#define RAIL_MAX_PLAUSIBLE_V 3.0

static volatile sig_atomic_t g_stop = 0;

static void on_signal(int sig)
{
    (void)sig;
    g_stop = 1;
}

/* --- sysfs helpers ----------------------------------------------------- */

/* Read a small text file into `buf` (NUL terminated). Returns 0 on success. */
static int read_small_file(const char *path, char *buf, size_t len)
{
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    ssize_t n;
    do {
        n = read(fd, buf, len - 1);
    } while (n < 0 && errno == EINTR);
    close(fd);
    if (n <= 0) {
        return -1;
    }
    buf[n] = '\0';
    return 0;
}

static int read_long_file(const char *path, long *out)
{
    char buf[64];
    if (read_small_file(path, buf, sizeof(buf)) != 0) {
        return -1;
    }
    char *end = NULL;
    errno = 0;
    long value = strtol(buf, &end, 10);
    if (end == buf || errno == ERANGE) {
        return -1;
    }
    *out = value;
    return 0;
}

static int read_double_file(const char *path, double *out)
{
    char buf[64];
    if (read_small_file(path, buf, sizeof(buf)) != 0) {
        return -1;
    }
    char *end = NULL;
    errno = 0;
    double value = strtod(buf, &end);
    if (end == buf || errno == ERANGE) {
        return -1;
    }
    *out = value;
    return 0;
}

struct xadc {
    int ready;
    char raw_path[PATH_MAX_LEN];
    long offset;
    double scale;
    /* Rail channel on the same device; see xadc_read_rail(). */
    int have_rail;
    char rail_raw_path[PATH_MAX_LEN];
    double rail_scale;
    /* Refuse anything but the PS XADC. Set when scanning the real
     * /sys/bus/iio/devices; see main(). */
    int strict;
    /* Refusals are latched: discovery re-runs per request while it is
     * failing, and a warning per request is exactly the kind of steady
     * background work this daemon exists to avoid. */
    int warned_pl;
    int warned_unknown;
};

static int path_exists(const char *path)
{
    return access(path, R_OK) == 0;
}

/*
 * Classify one IIO device by where it actually lives on the SoC.
 *
 * A Red Pitaya exposes *two* IIO devices, and both are named "xadc":
 *
 *     iio:device0 -> /sys/devices/soc0/axi/f8007100.adc/       (PS XADC)
 *     iio:device1 -> /sys/devices/soc0/axi/83c00000.xadc_wiz/  (PL XADC wizard)
 *
 * The first is in the processing system and is always present and always
 * safe. The second is a core inside the FPGA bitstream. linien-server
 * reprograms the FPGA, and its bitstream has nothing at 0x83c00000 -- so
 * reading in_temp0_raw from that device issues an AXI access that nothing
 * answers: the bus hangs and the watchdog reboots the board. Since the name is
 * identical, the only way to tell them apart is the resolved device path.
 *
 * Returns 0 for the PS XADC, 1 for a device that cannot be classified, and
 * -1 for anything PL-backed or unresolvable, which must never be read.
 *
 * Note that rank 1 is not by itself a licence to read: matching on the name
 * `adc_wiz` only catches the wizard as Xilinx's tooling happens to name it,
 * and a PL peripheral under any other name would rank 1 and reboot the board.
 * So on a real Red Pitaya (see `strict`) rank 1 is refused too, and the
 * fallback exists only for a caller that pointed us somewhere else on purpose.
 */
static int xadc_rank(const char *iio_root, const char *name)
{
    char dir[PATH_MAX_LEN];
    if (snprintf(dir, sizeof(dir), "%s/%s", iio_root, name) >=
        (int)sizeof(dir)) {
        return -1;
    }
    /* The entries under /sys/bus/iio/devices are symlinks into
     * /sys/devices/...; the target is what names the hardware. */
    char *resolved = realpath(dir, NULL);
    if (resolved == NULL) {
        return -1; /* cannot prove it is safe, so do not touch it */
    }
    int rank = 1;
    if (strstr(resolved, PL_XADC_MARKER) != NULL) {
        rank = -1;
    } else if (strstr(resolved, PS_XADC_MARKER) != NULL) {
        rank = 0;
    }
    free(resolved);
    return rank;
}

/*
 * True for a channel file named like "in_voltage1_vccaux_raw". Matching on the
 * suffix rather than a fixed index is deliberate; see RAIL_KEY above.
 */
static int is_rail_raw_file(const char *name)
{
    size_t prefix_len = strlen(RAIL_CHANNEL_PREFIX);
    size_t suffix_len = strlen(RAIL_SUFFIX_RAW);
    size_t len = strlen(name);
    if (len <= prefix_len + suffix_len) {
        return 0;
    }
    if (strncmp(name, RAIL_CHANNEL_PREFIX, prefix_len) != 0) {
        return 0;
    }
    return strcmp(name + len - suffix_len, RAIL_SUFFIX_RAW) == 0;
}

/*
 * Look for the rail channel in `device_dir` -- the directory of the device just
 * chosen for the temperature, and no other. Never fails the discovery: a device
 * without the channel simply reports no `vccaux`.
 */
static void xadc_discover_rail(struct xadc *x, const char *device_dir)
{
    char channel[PATH_MAX_LEN] = "";
    char raw[PATH_MAX_LEN];
    char scale_path[PATH_MAX_LEN];
    double scale = 0.0;
    x->have_rail = 0;
    if (device_dir[0] == '\0') {
        return;
    }
    DIR *dir = opendir(device_dir);
    if (dir != NULL) {
        struct dirent *entry;
        while ((entry = readdir(dir)) != NULL) {
            if (is_rail_raw_file(entry->d_name)) {
                if (snprintf(channel, sizeof(channel), "%s", entry->d_name) >=
                    (int)sizeof(channel)) {
                    channel[0] = '\0';
                }
                break;
            }
        }
        closedir(dir);
    }
    /* The scale file is the same channel with the suffix swapped. */
    size_t stem = channel[0] == '\0'
                      ? 0
                      : strlen(channel) - strlen(RAIL_SUFFIX_RAW);
    if (channel[0] == '\0' ||
        snprintf(raw, sizeof(raw), "%s/%s", device_dir, channel) >=
            (int)sizeof(raw) ||
        snprintf(scale_path, sizeof(scale_path),
                 "%s/%.*s" RAIL_SUFFIX_SCALE, device_dir, (int)stem,
                 channel) >= (int)sizeof(scale_path) ||
        !path_exists(raw) || read_double_file(scale_path, &scale) != 0 ||
        !isfinite(scale) || scale <= 0.0) {
        fprintf(stderr,
                "rp-telemetry: no usable " RAIL_KEY " channel in %s; "
                RAIL_KEY " will not be reported\n",
                device_dir);
        return;
    }
    memcpy(x->rail_raw_path, raw, strlen(raw) + 1);
    x->rail_scale = scale;
    x->have_rail = 1;
    fprintf(stderr, "rp-telemetry: reading " RAIL_KEY " from %s\n", raw);
}

/*
 * Locate the IIO device exposing in_temp0_raw and cache the raw path plus the
 * (constant) offset and scale. Prefers the PS XADC and refuses FPGA-backed
 * devices outright; see xadc_rank(). Called once at startup; retried lazily
 * only after a failed read, never on the happy path.
 */
static int xadc_discover(struct xadc *x, const char *iio_root)
{
    DIR *dir = opendir(iio_root);
    if (dir == NULL) {
        return -1;
    }
    int found = -1;
    int best_rank = 2; /* worse than any acceptable rank */
    char best_dir[PATH_MAX_LEN] = "";
    struct dirent *entry;
    while ((entry = readdir(dir)) != NULL) {
        if (entry->d_name[0] == '.') {
            continue;
        }
        char raw[PATH_MAX_LEN];
        char offset_path[PATH_MAX_LEN];
        char scale_path[PATH_MAX_LEN];
        if (snprintf(raw, sizeof(raw), "%s/%s/in_temp0_raw", iio_root,
                     entry->d_name) >= (int)sizeof(raw)) {
            continue;
        }
        if (!path_exists(raw)) {
            continue;
        }
        int rank = xadc_rank(iio_root, entry->d_name);
        if (rank < 0) {
            if (!x->warned_pl) {
                x->warned_pl = 1;
                fprintf(stderr,
                        "rp-telemetry: ignoring FPGA-backed XADC %s/%s "
                        "(reading it can hang the AXI bus)\n",
                        iio_root, entry->d_name);
            }
            continue;
        }
        if (rank > 0 && x->strict) {
            if (!x->warned_unknown) {
                x->warned_unknown = 1;
                fprintf(stderr,
                        "rp-telemetry: ignoring unrecognised XADC %s/%s "
                        "(only the PS XADC at " PS_XADC_MARKER
                        " is safe to read)\n",
                        iio_root, entry->d_name);
            }
            continue;
        }
        if (rank >= best_rank) {
            continue; /* already holding something at least as good */
        }
        if (snprintf(offset_path, sizeof(offset_path), "%s/%s/in_temp0_offset",
                     iio_root, entry->d_name) >= (int)sizeof(offset_path)) {
            continue;
        }
        if (snprintf(scale_path, sizeof(scale_path), "%s/%s/in_temp0_scale",
                     iio_root, entry->d_name) >= (int)sizeof(scale_path)) {
            continue;
        }
        long offset = 0;
        double scale = 0.0;
        if (read_long_file(offset_path, &offset) != 0) {
            continue;
        }
        if (read_double_file(scale_path, &scale) != 0) {
            continue;
        }
        /* Copy only the initialized bytes: `raw` is a 512-byte stack buffer
         * that snprintf filled to the NUL, so copying sizeof() would read
         * uninitialized stack (harmless here, but sanitizers flag it). */
        memcpy(x->raw_path, raw, strlen(raw) + 1);
        x->offset = offset;
        x->scale = scale;
        x->ready = 1;
        found = 0;
        best_rank = rank;
        /* Always fits: `raw` is this directory plus a file name. */
        if (snprintf(best_dir, sizeof(best_dir), "%s/%s", iio_root,
                     entry->d_name) >= (int)sizeof(best_dir)) {
            best_dir[0] = '\0';
        }
        if (rank == 0) {
            break; /* the PS XADC; nothing can be better */
        }
    }
    closedir(dir);
    if (found == 0) {
        fprintf(stderr, "rp-telemetry: reading temperature from %s\n",
                x->raw_path);
        xadc_discover_rail(x, best_dir);
    } else {
        x->have_rail = 0;
    }
    return found;
}

/* Read the current die temperature in degrees Celsius. Returns 0 on success. */
static int xadc_read_temperature(struct xadc *x, const char *iio_root,
                                 double *out)
{
    if (!x->ready && xadc_discover(x, iio_root) != 0) {
        return -1;
    }
    long raw = 0;
    if (read_long_file(x->raw_path, &raw) != 0) {
        /* The device may have been renumbered (e.g. a module reload).
         * Re-discover once, then give up until the next request. */
        x->ready = 0;
        if (xadc_discover(x, iio_root) != 0) {
            return -1;
        }
        if (read_long_file(x->raw_path, &raw) != 0) {
            x->ready = 0;
            return -1;
        }
    }
    *out = ((double)(raw + x->offset)) * x->scale / 1000.0;
    return 0;
}

/* Rail volts from a raw reading: the XADC scale is mV per LSB. An internal
 * rail is measured directly, so there is no divider to undo. */
static double rail_volts_from_raw(long raw, double scale_mv)
{
    return (double)raw * scale_mv / 1000.0;
}

/*
 * Read the rail in volts. Returns 0 on success. Best-effort: it never re-runs
 * discovery (the temperature read owns that) and never logs, so a board whose
 * channel vanished just stops reporting `vccaux`.
 */
static int xadc_read_rail(const struct xadc *x, double *out)
{
    if (!x->ready || !x->have_rail) {
        return -1;
    }
    long raw = 0;
    if (read_long_file(x->rail_raw_path, &raw) != 0) {
        return -1;
    }
    double volts = rail_volts_from_raw(raw, x->rail_scale);
    if (!isfinite(volts) || volts < RAIL_MIN_PLAUSIBLE_V ||
        volts > RAIL_MAX_PLAUSIBLE_V) {
        return -1;
    }
    *out = volts;
    return 0;
}

/* --- host metrics ------------------------------------------------------- */

/*
 * Everything below is best-effort and independently optional: a metric that
 * cannot be read is left out of the response rather than failing it, so a
 * board with an unexpected /proc still reports its temperature.
 */

/* Minimum /proc/stat movement before a new CPU figure is computed, in jiffies
 * summed over all cores (~50 ms on a 2-core board at HZ=100). Below this the
 * sample window is too short to mean anything, and two clients polling at once
 * would otherwise turn a 30 s average into noise. */
#define CPU_MIN_DELTA_JIFFIES 10

struct metrics {
    const char *proc_root;
    /* /proc/stat counters from the previous STATUS request. CPU usage is a
     * delta, and this daemon has no timer to take one against -- so the
     * previous request is the baseline, making `cpu` the busy fraction over
     * the caller's own polling interval. */
    int have_prev_cpu;
    unsigned long long prev_total;
    unsigned long long prev_busy;
    /* Last computed percentage, re-served when a request arrives too soon
     * after the previous one to measure a fresh window. */
    int have_cpu_pct;
    double cpu_pct;
    /* journald's pid from the last lookup, 0 when unknown. Re-checked against
     * its comm on every use, so a restarted journald is found again. */
    int journald_pid;
};

static int proc_path(const struct metrics *m, const char *name, char *out,
                     size_t len)
{
    if (snprintf(out, len, "%s/%s", m->proc_root, name) >= (int)len) {
        return -1;
    }
    return 0;
}

/*
 * Sum the aggregate "cpu" line of /proc/stat into total and busy jiffies.
 * busy is everything except idle and iowait -- a core waiting on I/O is not
 * doing work, and counting it as such makes an idle board look loaded.
 */
static int read_cpu_jiffies(const struct metrics *m, unsigned long long *total,
                            unsigned long long *busy)
{
    char path[PATH_MAX_LEN];
    char buf[512];
    if (proc_path(m, "stat", path, sizeof(path)) != 0) {
        return -1;
    }
    if (read_small_file(path, buf, sizeof(buf)) != 0) {
        return -1;
    }
    if (strncmp(buf, "cpu ", 4) != 0 && strncmp(buf, "cpu\t", 4) != 0) {
        return -1;
    }
    const char *cursor = buf + 3;
    unsigned long long sum = 0;
    unsigned long long idle = 0;
    int field = 0;
    while (*cursor != '\0' && *cursor != '\n') {
        while (*cursor == ' ' || *cursor == '\t') {
            cursor++;
        }
        if (!isdigit((unsigned char)*cursor)) {
            break;
        }
        char *end = NULL;
        errno = 0;
        unsigned long long value = strtoull(cursor, &end, 10);
        if (end == cursor || errno == ERANGE) {
            return -1;
        }
        cursor = end;
        sum += value;
        /* Fields are user, nice, system, idle, iowait, ... */
        if (field == 3 || field == 4) {
            idle += value;
        }
        field++;
    }
    if (field < 4) {
        return -1; /* not a /proc/stat we recognise */
    }
    *total = sum;
    *busy = sum - idle;
    return 0;
}

/* Busy percentage since the previous successful sample. Returns 0 on success;
 * -1 while no window has been measured yet (the first request after start). */
static int cpu_percent(struct metrics *m, double *out)
{
    unsigned long long total = 0;
    unsigned long long busy = 0;
    if (read_cpu_jiffies(m, &total, &busy) == 0) {
        if (!m->have_prev_cpu || total < m->prev_total) {
            /* First sample, or the counters restarted under us. Anything
             * computed from the old baseline would be fiction. */
            m->have_prev_cpu = 1;
            m->have_cpu_pct = 0;
            m->prev_total = total;
            m->prev_busy = busy;
        } else if (total - m->prev_total >= CPU_MIN_DELTA_JIFFIES) {
            unsigned long long delta_total = total - m->prev_total;
            unsigned long long delta_busy =
                busy >= m->prev_busy ? busy - m->prev_busy : 0;
            double pct = 100.0 * (double)delta_busy / (double)delta_total;
            if (pct < 0.0) {
                pct = 0.0;
            }
            if (pct > 100.0) {
                pct = 100.0;
            }
            m->cpu_pct = pct;
            m->have_cpu_pct = 1;
            m->prev_total = total;
            m->prev_busy = busy;
        }
        /* Otherwise the window was too short: keep the old baseline so the
         * next request measures against it rather than against a sliver. */
    }
    if (!m->have_cpu_pct) {
        return -1;
    }
    *out = m->cpu_pct;
    return 0;
}

static int read_load1(const struct metrics *m, double *out)
{
    char path[PATH_MAX_LEN];
    if (proc_path(m, "loadavg", path, sizeof(path)) != 0) {
        return -1;
    }
    double value = 0.0;
    if (read_double_file(path, &value) != 0) {
        return -1;
    }
    if (value < 0.0) {
        return -1;
    }
    *out = value;
    return 0;
}

static int read_uptime(const struct metrics *m, double *out)
{
    char path[PATH_MAX_LEN];
    if (proc_path(m, "uptime", path, sizeof(path)) != 0) {
        return -1;
    }
    double value = 0.0;
    if (read_double_file(path, &value) != 0) {
        return -1;
    }
    if (value < 0.0) {
        return -1;
    }
    *out = value;
    return 0;
}

/* Find "Key:  12345 kB" in a /proc/meminfo body. Returns 0 on success. */
static int meminfo_field(const char *body, const char *key, long *out)
{
    size_t key_len = strlen(key);
    const char *line = body;
    while (line != NULL && *line != '\0') {
        if (strncmp(line, key, key_len) == 0 && line[key_len] == ':') {
            const char *cursor = line + key_len + 1;
            char *end = NULL;
            errno = 0;
            long value = strtol(cursor, &end, 10);
            if (end == cursor || errno == ERANGE || value < 0) {
                return -1;
            }
            *out = value;
            return 0;
        }
        line = strchr(line, '\n');
        if (line != NULL) {
            line++;
        }
    }
    return -1;
}

/*
 * MemTotal and MemAvailable, in kB.
 *
 * MemAvailable is the kernel's own estimate of what a new allocation could
 * get, which is what "free memory" should mean; MemFree ignores reclaimable
 * cache and makes every healthy Linux box look nearly full. Kernels before
 * 3.14 have no MemAvailable, so fall back to MemFree there rather than
 * reporting nothing.
 */
static int read_meminfo(const struct metrics *m, long *total_kb, long *avail_kb)
{
    char path[PATH_MAX_LEN];
    char buf[1024];
    if (proc_path(m, "meminfo", path, sizeof(path)) != 0) {
        return -1;
    }
    if (read_small_file(path, buf, sizeof(buf)) != 0) {
        return -1;
    }
    if (meminfo_field(buf, "MemTotal", total_kb) != 0) {
        return -1;
    }
    if (meminfo_field(buf, "MemAvailable", avail_kb) != 0 &&
        meminfo_field(buf, "MemFree", avail_kb) != 0) {
        return -1;
    }
    return 0;
}

/* Free space on the root filesystem in kB, as seen by an unprivileged
 * writer (f_bavail, not f_bfree -- the reserved blocks are not available). */
static int read_root_free_kb(long *out)
{
    struct statvfs st;
    if (statvfs(ROOT_FS_PATH, &st) != 0) {
        return -1;
    }
    unsigned long unit = st.f_frsize != 0 ? st.f_frsize : st.f_bsize;
    if (unit == 0) {
        return -1;
    }
    double free_kb = ((double)st.f_bavail * (double)unit) / 1024.0;
    if (free_kb < 0.0) {
        return -1;
    }
    *out = (long)free_kb;
    return 0;
}

/*
 * Append " key=value" to `out` if it fits, and report whether it did.
 *
 * A metric is dropped whole rather than truncated: half a key=value pair on
 * the wire is a parse error at the other end, while a missing one is an
 * expected and handled condition.
 */
static void append_kv(char *out, size_t len, const char *fmt, ...)
{
    size_t used = strlen(out);
    if (used >= len) {
        return;
    }
    char scratch[64];
    va_list args;
    va_start(args, fmt);
    int written = vsnprintf(scratch, sizeof(scratch), fmt, args);
    va_end(args);
    if (written < 0 || (size_t)written >= sizeof(scratch)) {
        return;
    }
    if (used + (size_t)written + 1 > len - 1) {
        return; /* would not fit alongside the trailing newline */
    }
    memcpy(out + used, scratch, (size_t)written + 1);
}

/* Build the key=value tail of a STATUS response into `out` (which must
 * already hold the "RPT1 <temp>" prefix). */
static void append_metrics(char *out, size_t len, struct metrics *m)
{
    double cpu = 0.0;
    if (cpu_percent(m, &cpu) == 0) {
        append_kv(out, len, " cpu=%.1f", cpu);
    }
    double load1 = 0.0;
    if (read_load1(m, &load1) == 0) {
        append_kv(out, len, " load1=%.2f", load1);
    }
    long mem_total = 0;
    long mem_avail = 0;
    if (read_meminfo(m, &mem_total, &mem_avail) == 0) {
        append_kv(out, len, " memtotal=%ld", mem_total);
        append_kv(out, len, " memavail=%ld", mem_avail);
    }
    double uptime = 0.0;
    if (read_uptime(m, &uptime) == 0) {
        append_kv(out, len, " uptime=%.1f", uptime);
    }
    long root_free = 0;
    if (read_root_free_kb(&root_free) == 0) {
        append_kv(out, len, " rootfree=%ld", root_free);
    }
}

/* --- storage probe ----------------------------------------------------- */

struct storage_probe {
    int enabled;          /* the background thread is running */
    int write_enabled;    /* it writes the probe file (`path` set) */
    int journal_enabled;  /* it watches the journal (`journal_dir` set) */
    const char *path;
    const char *journal_dir;
    int interval_s;
    /* Everything below is guarded by `lock`. The probe thread takes it only
     * between system calls, never across one, so a probe stuck in the kernel
     * cannot hold up a STATUS request. */
    pthread_mutex_t lock;
    int in_flight;
    double started;   /* monotonic seconds the current probe began */
    int have_ok;
    double last_ok;   /* monotonic seconds a probe last completed */
    int have_ms;
    double last_ms;
    int last_errno;   /* 0 when the last probe succeeded */
    int have_journal;
    double journal_mtime; /* wall-clock seconds a journal file was last written */
};

static double monotonic_s(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0.0;
    }
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

/* Create the probe file's directory, best-effort: a failure shows up as the
 * probe's own errno in the next STATUS. */
static void make_parent_dir(const char *path)
{
    char dir[PATH_MAX_LEN];
    if (snprintf(dir, sizeof(dir), "%s", path) >= (int)sizeof(dir)) {
        return;
    }
    char *slash = strrchr(dir, '/');
    if (slash == NULL || slash == dir) {
        return;
    }
    *slash = '\0';
    mkdir(dir, 0755);
}

/* One probe: write the wall-clock time and push it to the card. Returns 0, or
 * the errno of the first call that failed. */
static int storage_probe_once(const char *path)
{
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (fd < 0) {
        return errno;
    }
    char buf[32];
    int len = snprintf(buf, sizeof(buf), "%lld\n", (long long)time(NULL));
    size_t done = 0;
    while (len > 0 && done < (size_t)len) {
        ssize_t n = write(fd, buf + done, (size_t)len - done);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            int err = errno;
            close(fd);
            return err;
        }
        done += (size_t)n;
    }
    if (fdatasync(fd) != 0) {
        int err = errno;
        close(fd);
        return err;
    }
    if (close(fd) != 0) {
        return errno;
    }
    return 0;
}

/* Raise `*best` to the newest mtime of any "*.journal" file directly in
 * `dir`. Returns whether it found one. */
static int scan_journal_files(const char *dir, double *best)
{
    DIR *d = opendir(dir);
    if (d == NULL) {
        return 0;
    }
    int found = 0;
    char path[PATH_MAX_LEN];
    struct dirent *entry;
    while ((entry = readdir(d)) != NULL) {
        size_t n = strlen(entry->d_name);
        if (n < 8 || strcmp(entry->d_name + n - 8, ".journal") != 0) {
            continue;
        }
        if (snprintf(path, sizeof(path), "%s/%s", dir, entry->d_name) >=
            (int)sizeof(path)) {
            continue;
        }
        struct stat st;
        if (stat(path, &st) != 0 || !S_ISREG(st.st_mode)) {
            continue;
        }
        double t = (double)st.st_mtim.tv_sec + (double)st.st_mtim.tv_nsec / 1e9;
        if (t > *best) {
            *best = t;
        }
        found = 1;
    }
    closedir(d);
    return found;
}

/* Newest mtime of any journal file in `root` or one directory below it
 * (journald keeps them in /var/log/journal/<machine-id>/). 0 when it found
 * one, -1 when there is none. */
static int newest_journal_mtime(const char *root, double *out)
{
    double best = 0.0;
    int found = scan_journal_files(root, &best);
    DIR *d = opendir(root);
    if (d != NULL) {
        char path[PATH_MAX_LEN];
        struct dirent *entry;
        while ((entry = readdir(d)) != NULL) {
            if (entry->d_name[0] == '.') {
                continue;
            }
            if (snprintf(path, sizeof(path), "%s/%s", root, entry->d_name) >=
                (int)sizeof(path)) {
                continue;
            }
            struct stat st;
            if (stat(path, &st) != 0 || !S_ISDIR(st.st_mode)) {
                continue;
            }
            found |= scan_journal_files(path, &best);
        }
        closedir(d);
    }
    if (!found) {
        return -1;
    }
    *out = best;
    return 0;
}

static void storage_probe_write(struct storage_probe *p)
{
    double t0 = monotonic_s();
    pthread_mutex_lock(&p->lock);
    p->in_flight = 1;
    p->started = t0;
    pthread_mutex_unlock(&p->lock);

    int err = storage_probe_once(p->path);

    double t1 = monotonic_s();
    pthread_mutex_lock(&p->lock);
    p->in_flight = 0;
    p->last_errno = err;
    if (err == 0) {
        p->have_ok = 1;
        p->last_ok = t1;
    }
    p->have_ms = 1;
    p->last_ms = (t1 - t0) * 1000.0;
    pthread_mutex_unlock(&p->lock);
}

static void journal_check(struct storage_probe *p)
{
    double mtime = 0.0;
    int ok = newest_journal_mtime(p->journal_dir, &mtime) == 0;
    pthread_mutex_lock(&p->lock);
    p->have_journal = ok;
    p->journal_mtime = mtime;
    pthread_mutex_unlock(&p->lock);
}

static void *storage_probe_thread(void *arg)
{
    struct storage_probe *p = arg;
    if (p->write_enabled) {
        make_parent_dir(p->path);
    }
    while (!g_stop) {
        /* The journal first: a probe write stuck on a stalled card would
         * otherwise keep the journal age from ever being refreshed. */
        if (p->journal_enabled) {
            journal_check(p);
        }
        if (p->write_enabled) {
            storage_probe_write(p);
        }

        /* One sleep per interval: nothing wakes in between. On shutdown
         * main() returns and the process ends, taking this thread with it. */
        struct timespec delay;
        delay.tv_sec = p->interval_s;
        delay.tv_nsec = 0;
        while (nanosleep(&delay, &delay) != 0 && errno == EINTR && !g_stop) {
        }
    }
    return NULL;
}

/* Append the stor_* keys to a STATUS line, with append_kv's rule that a pair
 * is dropped whole rather than truncated. */
static void append_storage(char *out, size_t len, struct storage_probe *p)
{
    if (!p->enabled || !p->write_enabled) {
        return;
    }
    pthread_mutex_lock(&p->lock);
    int in_flight = p->in_flight;
    double started = p->started;
    int have_ok = p->have_ok;
    double last_ok = p->last_ok;
    int have_ms = p->have_ms;
    double last_ms = p->last_ms;
    int last_errno = p->last_errno;
    pthread_mutex_unlock(&p->lock);

    double now = monotonic_s();
    double busy = in_flight ? now - started : 0.0;
    append_kv(out, len, " stor_busy=%.0f", busy < 0.0 ? 0.0 : busy);
    if (have_ok) {
        double age = now - last_ok;
        append_kv(out, len, " stor_age=%.0f", age < 0.0 ? 0.0 : age);
    }
    if (have_ms) {
        append_kv(out, len, " stor_ms=%.0f", last_ms);
    }
    if (last_errno != 0) {
        append_kv(out, len, " stor_err=%d", last_errno);
    }
}

/* --- stuck threads ----------------------------------------------------- */

static int all_digits(const char *s)
{
    if (*s == '\0') {
        return 0;
    }
    for (; *s != '\0'; s++) {
        if (!isdigit((unsigned char)*s)) {
            return 0;
        }
    }
    return 1;
}

/* Make a kernel-supplied name safe as one space-separated token; an empty one
 * becomes "?". `s` must have room for two bytes. */
static void sanitize_token(char *s)
{
    if (*s == '\0') {
        s[0] = '?';
        s[1] = '\0';
        return;
    }
    for (; *s != '\0'; s++) {
        unsigned char c = (unsigned char)*s;
        if (c <= ' ' || c >= 0x7f) {
            *s = '_';
        }
    }
}

/* Read a one-line file as a sanitized token ("?" when it cannot be read). */
static void read_token_file(const char *path, char *buf, size_t len)
{
    if (read_small_file(path, buf, len) != 0) {
        buf[0] = '\0';
    }
    char *nl = strchr(buf, '\n');
    if (nl != NULL) {
        *nl = '\0';
    }
    sanitize_token(buf);
}

/*
 * Parse one /proc/<pid>/task/<tid>/stat line into its state, comm, and start
 * time (clock ticks after boot, which tells a reused tid apart). comm may
 * contain spaces and parentheses, so it runs from the first '(' to the last
 * ')'. Returns 0 on success.
 */
static int parse_task_stat(const char *line, char *state, char *comm,
                           size_t comm_len, unsigned long long *start)
{
    const char *open_paren = strchr(line, '(');
    const char *close_paren = strrchr(line, ')');
    if (open_paren == NULL || close_paren == NULL || close_paren < open_paren ||
        comm_len < 2) {
        return -1;
    }
    size_t n = (size_t)(close_paren - open_paren - 1);
    if (n >= comm_len) {
        n = comm_len - 1;
    }
    memcpy(comm, open_paren + 1, n);
    comm[n] = '\0';
    sanitize_token(comm);

    /* After ") ": state ppid pgrp session tty_nr tpgid flags minflt cminflt
     * majflt cmajflt utime stime cutime cstime priority nice num_threads
     * itrealvalue starttime -- so starttime is the 20th token. */
    const char *cursor = close_paren + 1;
    int token = 0;
    for (;;) {
        while (*cursor == ' ') {
            cursor++;
        }
        if (*cursor == '\0' || *cursor == '\n') {
            return -1;
        }
        token++;
        if (token == 1) {
            *state = *cursor;
        } else if (token == 20) {
            char *end = NULL;
            errno = 0;
            unsigned long long value = strtoull(cursor, &end, 10);
            if (end == cursor || errno == ERANGE) {
                return -1;
            }
            *start = value;
            return 0;
        }
        while (*cursor != '\0' && *cursor != ' ' && *cursor != '\n') {
            cursor++;
        }
    }
}

struct stuck_list {
    char text[MAX_STUCK_RESPONSE];
    size_t used;
    int lines;
    int count;
};

static void stuck_add(struct stuck_list *list, const char *line)
{
    list->count++;
    if (list->lines >= MAX_STUCK_LINES) {
        return;
    }
    size_t len = strlen(line);
    /* Keep room for the "RPT1 END\n" footer, which is sent separately but
     * counted against the same budget so the whole reply stays bounded. */
    if (list->used + len + 16 >= sizeof(list->text)) {
        return;
    }
    memcpy(list->text + list->used, line, len + 1);
    list->used += len;
    list->lines++;
}

static void scan_process(struct stuck_list *list, const char *proc_root,
                         const char *pid)
{
    char path[PATH_MAX_LEN];
    if (snprintf(path, sizeof(path), "%s/%s/task", proc_root, pid) >=
        (int)sizeof(path)) {
        return;
    }
    DIR *tasks = opendir(path);
    if (tasks == NULL) {
        return;
    }
    char process_comm[64] = "";
    int have_process_comm = 0;
    struct dirent *entry;
    while ((entry = readdir(tasks)) != NULL) {
        if (!all_digits(entry->d_name)) {
            continue;
        }
        char stat_line[512];
        if (snprintf(path, sizeof(path), "%s/%s/task/%s/stat", proc_root, pid,
                     entry->d_name) >= (int)sizeof(path) ||
            read_small_file(path, stat_line, sizeof(stat_line)) != 0) {
            continue;
        }
        char state = '?';
        char comm[64];
        unsigned long long start = 0;
        if (parse_task_stat(stat_line, &state, comm, sizeof(comm), &start) != 0 ||
            state != 'D') {
            continue;
        }
        char wchan[96] = "";
        if (snprintf(path, sizeof(path), "%s/%s/task/%s/wchan", proc_root, pid,
                     entry->d_name) < (int)sizeof(path)) {
            read_token_file(path, wchan, sizeof(wchan));
        } else {
            sanitize_token(wchan);
        }
        if (!have_process_comm) {
            have_process_comm = 1;
            if (snprintf(path, sizeof(path), "%s/%s/comm", proc_root, pid) <
                (int)sizeof(path)) {
                read_token_file(path, process_comm, sizeof(process_comm));
            } else {
                sanitize_token(process_comm);
            }
        }
        char line[384];
        int n = snprintf(line, sizeof(line), "D %s %s %llu %s %s %s\n", pid,
                         entry->d_name, start, comm, process_comm, wchan);
        if (n > 0 && (size_t)n < sizeof(line)) {
            stuck_add(list, line);
        } else {
            list->count++; /* counted, though too long to list */
        }
    }
    closedir(tasks);
}

/* --- journal ----------------------------------------------------------- */

/* Whether /proc/<pid>/comm names journald. */
static int is_journald(const struct metrics *m, const char *pid)
{
    char path[PATH_MAX_LEN];
    char comm[64];
    if (snprintf(path, sizeof(path), "%s/%s/comm", m->proc_root, pid) >=
        (int)sizeof(path)) {
        return 0;
    }
    read_token_file(path, comm, sizeof(comm));
    return strcmp(comm, JOURNALD_COMM) == 0;
}

/* journald's pid, from the cache when it still names journald, else from a
 * scan of /proc. 0 when journald is not running. Reads only /proc. */
static int find_journald(struct metrics *m)
{
    char pid[24];
    if (m->journald_pid > 0) {
        snprintf(pid, sizeof(pid), "%d", m->journald_pid);
        if (is_journald(m, pid)) {
            return m->journald_pid;
        }
        m->journald_pid = 0;
    }
    DIR *proc = opendir(m->proc_root);
    if (proc == NULL) {
        return 0;
    }
    struct dirent *entry;
    while ((entry = readdir(proc)) != NULL) {
        if (all_digits(entry->d_name) && strlen(entry->d_name) < 12 &&
            is_journald(m, entry->d_name)) {
            m->journald_pid = atoi(entry->d_name);
            break;
        }
    }
    closedir(proc);
    return m->journald_pid;
}

/* Append the jrnl_* keys to a STATUS line: how long ago a journal file was
 * last written (from the background thread's last look), and journald's
 * state and wait point. */
static void append_journal(char *out, size_t len, struct storage_probe *p,
                           struct metrics *m)
{
    if (!p->enabled || !p->journal_enabled) {
        return;
    }
    pthread_mutex_lock(&p->lock);
    int have = p->have_journal;
    double mtime = p->journal_mtime;
    pthread_mutex_unlock(&p->lock);
    if (have) {
        struct timespec now;
        if (clock_gettime(CLOCK_REALTIME, &now) == 0) {
            double age = (double)now.tv_sec + (double)now.tv_nsec / 1e9 - mtime;
            append_kv(out, len, " jrnl_age=%.0f", age < 0.0 ? 0.0 : age);
        }
    }

    int pid = find_journald(m);
    if (pid <= 0) {
        return;
    }
    char path[PATH_MAX_LEN];
    char stat_line[512];
    char state = '?';
    char comm[64];
    unsigned long long start = 0;
    if (snprintf(path, sizeof(path), "%s/%d/stat", m->proc_root, pid) >=
            (int)sizeof(path) ||
        read_small_file(path, stat_line, sizeof(stat_line)) != 0 ||
        parse_task_stat(stat_line, &state, comm, sizeof(comm), &start) != 0) {
        return;
    }
    append_kv(out, len, " jrnl_state=%c", state);
    char wchan[48] = "";
    if (snprintf(path, sizeof(path), "%s/%d/wchan", m->proc_root, pid) <
        (int)sizeof(path)) {
        read_token_file(path, wchan, sizeof(wchan));
        append_kv(out, len, " jrnl_wchan=%s", wchan);
    }
}

/* --- networking -------------------------------------------------------- */

static int send_all(int fd, const char *buf, size_t len)
{
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = send(fd, buf + sent, len - sent, 0);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        if (n == 0) {
            return -1;
        }
        sent += (size_t)n;
    }
    return 0;
}

/*
 * Read one line (up to MAX_REQUEST bytes) from the client.
 * Returns the request length on success, -1 on error/EOF-without-data, and
 * -2 when the client exceeded MAX_REQUEST without sending a newline.
 */
static int recv_request(int fd, char *buf, size_t len)
{
    size_t used = 0;
    while (used < len - 1) {
        ssize_t n = recv(fd, buf + used, len - 1 - used, 0);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1; /* timeout (EAGAIN) or hard error */
        }
        if (n == 0) {
            /* Peer closed. Treat a complete-but-unterminated request as
             * valid; an empty one as a bare disconnect. */
            break;
        }
        used += (size_t)n;
        buf[used] = '\0';
        if (memchr(buf, '\n', used) != NULL) {
            return (int)used;
        }
    }
    buf[used] = '\0';
    if (used == 0) {
        return -1;
    }
    if (memchr(buf, '\n', used) == NULL && used >= len - 1) {
        return -2; /* over-long request, no newline in sight */
    }
    return (int)used;
}

static void trim_line(char *buf)
{
    char *nl = strchr(buf, '\n');
    if (nl != NULL) {
        *nl = '\0';
    }
    size_t n = strlen(buf);
    while (n > 0 && (buf[n - 1] == '\r' || buf[n - 1] == ' ' ||
                     buf[n - 1] == '\t')) {
        buf[--n] = '\0';
    }
}

/* Answer STUCK: a header with the number of D threads, one line per thread,
 * and a footer, so the reader knows the list arrived whole. */
static void handle_stuck(int fd, const struct metrics *m)
{
    static struct stuck_list list; /* 4 KB, kept off the stack */
    list.used = 0;
    list.lines = 0;
    list.count = 0;
    list.text[0] = '\0';
    DIR *proc = opendir(m->proc_root);
    if (proc != NULL) {
        struct dirent *entry;
        while ((entry = readdir(proc)) != NULL) {
            if (all_digits(entry->d_name)) {
                scan_process(&list, m->proc_root, entry->d_name);
            }
        }
        closedir(proc);
    }
    char line[64];
    snprintf(line, sizeof(line), "%s STUCK %d\n", RPT_PROTOCOL, list.count);
    if (send_all(fd, line, strlen(line)) != 0) {
        return;
    }
    if (list.used > 0 && send_all(fd, list.text, list.used) != 0) {
        return;
    }
    snprintf(line, sizeof(line), "%s END\n", RPT_PROTOCOL);
    send_all(fd, line, strlen(line));
}

static void handle_client(int fd, struct xadc *x, const char *iio_root,
                          struct metrics *m, struct storage_probe *probe)
{
    struct timeval tv;
    tv.tv_sec = CLIENT_TIMEOUT_S;
    tv.tv_usec = 0;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    char request[MAX_REQUEST];
    int len = recv_request(fd, request, sizeof(request));
    if (len == -1) {
        /* Silent or vanished client -- nothing to answer. */
        return;
    }
    char response[MAX_RESPONSE];
    if (len == -2) {
        snprintf(response, sizeof(response), "%s ERR COMMAND\n", RPT_PROTOCOL);
        send_all(fd, response, strlen(response));
        return;
    }

    trim_line(request);

    if (strcmp(request, "STATUS") == 0) {
        double temperature = 0.0;
        if (xadc_read_temperature(x, iio_root, &temperature) == 0) {
            snprintf(response, sizeof(response), "%s %.2f", RPT_PROTOCOL,
                     temperature);
            append_metrics(response, sizeof(response), m);
            append_storage(response, sizeof(response), probe);
            double rail = 0.0;
            if (xadc_read_rail(x, &rail) == 0) {
                append_kv(response, sizeof(response), " " RAIL_KEY "=%.3f",
                          rail);
            }
            append_journal(response, sizeof(response), probe, m);
            /* append_metrics never fills the buffer to the brim; it reserves
             * room for exactly this. */
            size_t used = strlen(response);
            response[used] = '\n';
            response[used + 1] = '\0';
        } else {
            snprintf(response, sizeof(response), "%s ERR XADC\n", RPT_PROTOCOL);
        }
    } else if (strcmp(request, "STUCK") == 0) {
        handle_stuck(fd, m);
        return;
    } else if (strcmp(request, "VERSION") == 0) {
        snprintf(response, sizeof(response), "%s VERSION %s\n", RPT_PROTOCOL,
                 RPT_VERSION);
    } else {
        snprintf(response, sizeof(response), "%s ERR COMMAND\n", RPT_PROTOCOL);
    }
    send_all(fd, response, strlen(response));
}

static int make_listener(int port)
{
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        perror("rp-telemetry: socket");
        return -1;
    }
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons((unsigned short)port);

    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        perror("rp-telemetry: bind");
        close(fd);
        return -1;
    }
    if (listen(fd, 8) != 0) {
        perror("rp-telemetry: listen");
        close(fd);
        return -1;
    }
    return fd;
}

static void usage(const char *argv0)
{
    fprintf(stderr,
            "usage: %s [--port N] [--iio-root DIR] [--proc-root DIR]\n"
            "          [--storage-probe FILE] [--storage-interval S]\n"
            "          [--journal-dir DIR]\n"
            "\n"
            "  --port N        TCP port to listen on (default %d)\n"
            "  --iio-root DIR  IIO sysfs root (default %s)\n"
            "  --proc-root DIR procfs root for host metrics and STUCK\n"
            "                  (default %s)\n"
            "  --storage-probe FILE\n"
            "                  file written and synced to test the SD card\n"
            "                  (default %s; \"\" turns the probe off)\n"
            "  --storage-interval S\n"
            "                  seconds between probes and journal checks\n"
            "                  (default %d)\n"
            "  --journal-dir DIR\n"
            "                  journald's persistent directory, checked for\n"
            "                  when it was last written (default %s;\n"
            "                  \"\" turns the check off)\n"
            "  --version       print version and exit\n",
            argv0, DEFAULT_PORT, DEFAULT_IIO_ROOT, DEFAULT_PROC_ROOT,
            DEFAULT_STORAGE_PROBE, DEFAULT_STORAGE_INTERVAL_S,
            DEFAULT_JOURNAL_DIR);
}

int main(int argc, char **argv)
{
    int port = DEFAULT_PORT;
    const char *iio_root = DEFAULT_IIO_ROOT;
    const char *proc_root = DEFAULT_PROC_ROOT;
    const char *storage_path = DEFAULT_STORAGE_PROBE;
    int storage_interval = DEFAULT_STORAGE_INTERVAL_S;
    const char *journal_dir = DEFAULT_JOURNAL_DIR;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--port") == 0 && i + 1 < argc) {
            char *end = NULL;
            long value = strtol(argv[++i], &end, 10);
            if (end == argv[i] || *end != '\0' || value <= 0 || value > 65535) {
                fprintf(stderr, "rp-telemetry: invalid port\n");
                return 2;
            }
            port = (int)value;
        } else if (strcmp(argv[i], "--iio-root") == 0 && i + 1 < argc) {
            iio_root = argv[++i];
        } else if (strcmp(argv[i], "--proc-root") == 0 && i + 1 < argc) {
            proc_root = argv[++i];
        } else if (strcmp(argv[i], "--storage-probe") == 0 && i + 1 < argc) {
            storage_path = argv[++i];
        } else if (strcmp(argv[i], "--storage-interval") == 0 && i + 1 < argc) {
            char *end = NULL;
            long value = strtol(argv[++i], &end, 10);
            if (end == argv[i] || *end != '\0' || value <= 0 || value > 86400) {
                fprintf(stderr, "rp-telemetry: invalid storage interval\n");
                return 2;
            }
            storage_interval = (int)value;
        } else if (strcmp(argv[i], "--journal-dir") == 0 && i + 1 < argc) {
            journal_dir = argv[++i];
        } else if (strcmp(argv[i], "--version") == 0) {
            printf("%s\n", RPT_VERSION);
            return 0;
        } else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            usage(argv[0]);
            return 0;
        } else {
            usage(argv[0]);
            return 2;
        }
    }

    /* A client that disappears mid-response must not kill the daemon. */
    signal(SIGPIPE, SIG_IGN);
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    struct xadc x;
    memset(&x, 0, sizeof(x));
    /* A caller that overrides the IIO root is a test harness or unusual
     * hardware, and takes responsibility for what it points us at. The default
     * root means a Red Pitaya, where reading the wrong peripheral resets the
     * board -- so there, nothing but the PS XADC is touched. */
    x.strict = (strcmp(iio_root, DEFAULT_IIO_ROOT) == 0);
    if (x.strict) {
        fprintf(stderr,
                "rp-telemetry: restricting discovery to the PS XADC ("
                PS_XADC_MARKER ")\n");
    }
    if (xadc_discover(&x, iio_root) != 0) {
        /* Not fatal: report once and keep serving, answering ERR XADC until
         * the sysfs entries appear. Discovery is retried per request only
         * while it is failing. */
        fprintf(stderr,
                "rp-telemetry: no in_temp0_raw found under %s; "
                "STATUS will report ERR XADC\n",
                iio_root);
    }

    struct metrics m;
    memset(&m, 0, sizeof(m));
    m.proc_root = proc_root;

    int listener = make_listener(port);
    if (listener < 0) {
        return 1;
    }

    static struct storage_probe probe;
    memset(&probe, 0, sizeof(probe));
    pthread_mutex_init(&probe.lock, NULL);
    probe.path = storage_path;
    probe.journal_dir = journal_dir;
    probe.interval_s = storage_interval;
    probe.write_enabled = storage_path[0] != '\0';
    probe.journal_enabled = journal_dir[0] != '\0';
    if (probe.write_enabled || probe.journal_enabled) {
        /* The probe thread must never take SIGTERM: delivered there, the
         * handler would set g_stop without interrupting accept(), and the
         * daemon would only stop on the next client. So the thread starts with
         * the signals blocked, inherits that mask, and main unblocks them. */
        sigset_t block;
        sigset_t previous;
        sigemptyset(&block);
        sigaddset(&block, SIGTERM);
        sigaddset(&block, SIGINT);
        pthread_sigmask(SIG_BLOCK, &block, &previous);
        pthread_attr_t attr;
        pthread_attr_init(&attr);
        pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
        /* It needs a few hundred bytes of stack, not the default 8 MB. */
        pthread_attr_setstacksize(&attr, 64 * 1024);
        pthread_t thread;
        if (pthread_create(&thread, &attr, storage_probe_thread, &probe) == 0) {
            probe.enabled = 1;
        } else {
            fprintf(stderr, "rp-telemetry: storage probe not started\n");
            probe.write_enabled = 0;
            probe.journal_enabled = 0;
        }
        pthread_attr_destroy(&attr);
        pthread_sigmask(SIG_SETMASK, &previous, NULL);
    }
    /* The only routine startup message. After this the daemon is silent. */
    fprintf(stderr, "rp-telemetry %s listening on port %d\n", RPT_VERSION, port);
    fflush(stderr);

    while (!g_stop) {
        int client = accept(listener, NULL, NULL);
        if (client < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (errno == ECONNABORTED) {
                /* Client vanished during the handshake; back to accept(). */
                continue;
            }
            if (errno == EMFILE || errno == ENFILE || errno == ENOBUFS ||
                errno == ENOMEM) {
                /* Resource exhaustion. Retrying immediately would spin the
                 * CPU, which is exactly what this daemon must never do --
                 * back off before returning to accept(). */
                sleep(1);
                continue;
            }
            /* Unexpected and unrecoverable. Exit non-zero so systemd's
             * Restart=on-failure brings the daemon back -- returning 0 here
             * would look like a clean shutdown and leave the unit dead, with
             * the board silently reporting no temperature until someone
             * noticed. */
            perror("rp-telemetry: accept");
            close(listener);
            return 1;
        }
        handle_client(client, &x, iio_root, &m, &probe);
        close(client);
    }

    close(listener);
    return 0;
}
