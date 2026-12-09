#!/bin/sh
# linien-stuck-capture: record threads stuck in uninterruptible sleep.
#
# Installed on each Red Pitaya by the gateway (app/stuck_capture.py) and run
# once a minute by linien-stuck-capture.timer.
#
# Why: boards hang without leaving a trace. Their load average climbs in whole
# steps while the CPU stays flat -- threads stuck in the kernel (state D) that
# never come back -- and some boards freeze outright minutes later. This
# records which threads are stuck and the kernel function each one is waiting
# in, and writes it to the SD card at once so it survives the watchdog reset.
#
# A thread in state D for a moment is normal (a disk write). A thread is only
# reported when it is in state D on two runs in a row, and only once.
#
# Constraint: this script must not get stuck on the thing it is looking for.
# So it never reads /proc/<pid>/cmdline, environ or maps (they take the stuck
# process's memory lock, which is what makes `ps` hang on such a board). It
# reads only stat, comm, wchan and stack, and the kernel log.
#
# Environment overrides exist for the tests only:
#   STUCK_PROC  /proc to read            (default /proc)
#   STUCK_DIR   where reports are kept   (default /var/log/linien-stuck)
#   STUCK_STATE where run state is kept  (default /run/linien-stuck)
#   STUCK_SYSRQ sysrq trigger file, or "" to skip (default /proc/sysrq-trigger)

PROC=${STUCK_PROC:-/proc}
DIR=${STUCK_DIR:-/var/log/linien-stuck}
STATE=${STUCK_STATE:-/run/linien-stuck}
SYSRQ=${STUCK_SYSRQ-/proc/sysrq-trigger}
KEEP=200

mkdir -p "$DIR" "$STATE" || exit 1

# Every thread in state D, as "tid:starttime". starttime makes a reused tid a
# different entry. comm may contain spaces and parentheses, so the fields are
# taken from after the last ") ".
current=""
for f in "$PROC"/[0-9]*/task/[0-9]*/stat; do
    [ -r "$f" ] || continue
    line=""
    { read -r line < "$f"; } 2>/dev/null || [ -n "$line" ] || continue
    rest=${line##*) }
    # rest: state ppid pgrp session tty_nr tpgid flags minflt cminflt majflt
    #       cmajflt utime stime cutime cstime priority nice num_threads
    #       itrealvalue starttime ...
    set -- $rest
    [ "$1" = "D" ] || continue
    start=${20}
    tid=${f%/stat}
    tid=${tid##*/}
    current="$current $tid:$start"
done

previous=""
[ -r "$STATE/previous" ] && previous=$(cat "$STATE/previous")
reported=""
[ -r "$STATE/reported" ] && reported=$(cat "$STATE/reported")
printf '%s\n' "$current" > "$STATE/previous"

# Stuck = in D now and on the previous run. New = not reported yet.
stuck=""
new=""
for entry in $current; do
    case " $previous " in *" $entry "*) ;; *) continue ;; esac
    stuck="$stuck $entry"
    case " $reported " in *" $entry "*) ;; *) new="$new $entry" ;; esac
done

# Forget reported threads that are no longer stuck, so the state stays small.
printf '%s\n' "$stuck" > "$STATE/reported"

[ -n "$new" ] || exit 0

stamp=$(date -u +%Y%m%dT%H%M%SZ)
report="$DIR/$stamp.txt"
count=0
for entry in $stuck; do count=$((count + 1)); done

{
    echo "# linien-stuck-capture report"
    echo "time_utc=$stamp"
    echo "uptime=$(cut -d' ' -f1 "$PROC/uptime" 2>/dev/null)"
    echo "loadavg=$(cat "$PROC/loadavg" 2>/dev/null)"
    echo "boot_id=$(cat "$PROC/sys/kernel/random/boot_id" 2>/dev/null)"
    echo "stuck_threads=$count"
    echo
    for entry in $stuck; do
        tid=${entry%%:*}
        # The thread's directory, whichever process it belongs to.
        dir=""
        for d in "$PROC"/[0-9]*/task/"$tid"; do
            [ -d "$d" ] && dir=$d && break
        done
        [ -n "$dir" ] || continue
        pid=${dir#"$PROC"/}
        pid=${pid%%/*}
        case " $new " in *" $entry "*) mark="new" ;; *) mark="still stuck" ;; esac
        echo "== thread $tid (process $pid) $mark"
        echo "comm=$(cat "$dir/comm" 2>/dev/null)"
        echo "process_comm=$(cat "$PROC/$pid/comm" 2>/dev/null)"
        line=""
        { read -r line < "$dir/stat"; } 2>/dev/null
        set -- ${line##*) }
        echo "ppid=$2 starttime_ticks=${20}"
        echo "parent_comm=$(cat "$PROC/$2/comm" 2>/dev/null)"
        echo "wchan=$(cat "$dir/wchan" 2>/dev/null)"
        echo "kernel_stack:"
        sed 's/^/  /' "$dir/stack" 2>/dev/null || echo "  (unavailable)"
        echo
    done
} > "$report" 2>/dev/null

# Ask the kernel to print the stack of every blocked task into its log. Root
# writing to /proc/sysrq-trigger works regardless of the kernel.sysrq mask, and
# "w" only prints. The kernel's own view includes frames /proc/<tid>/stack
# cannot show on some kernels.
if [ -n "$SYSRQ" ] && [ -w "$SYSRQ" ]; then
    echo w > "$SYSRQ" 2>/dev/null
    sleep 1
    {
        echo "== kernel log after sysrq-w (last 400 lines)"
        dmesg 2>/dev/null | tail -n 400
    } >> "$report"
fi

# Onto the card now: a board that freezes next will not flush it for us.
sync "$report" 2>/dev/null || sync

summary=""
for entry in $new; do
    tid=${entry%%:*}
    for d in "$PROC"/[0-9]*/task/"$tid"; do
        [ -d "$d" ] || continue
        summary="$summary $(cat "$d/comm" 2>/dev/null)[$tid]@$(cat "$d/wchan" 2>/dev/null)"
        break
    done
done
echo "stuck threads: $count total; new:$summary; report $report"

# Keep the newest $KEEP reports.
ls -1t "$DIR"/*.txt 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r old; do
    rm -f "$old"
done
exit 0
