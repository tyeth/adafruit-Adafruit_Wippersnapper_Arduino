#!/bin/bash
# RUN-3 acceptance test: the runner user has exactly the hardware access the HIL tests need,
# derived from hil-boards.json, with no sudo.
#
# Usage:
#   sudo hil/setup/test-hw-access.sh [--no-disrupt] [--esptool PATH] \
#        [--service-test PATH] [--service-installer PATH] <hil-boards.json> <install-hw-access.sh>
#
#   --no-disrupt        skip T5 (power-cycles each DUT's hub port)
#   --esptool PATH      esptool to run as runner (default: ~runner/.local/bin/esptool, else
#                       esptool on runner's PATH)
#   --service-test PATH    RUN-2 acceptance test (default: test-runner-service.sh next to this script)
#   --service-installer P  RUN-2 installer (default: install-runner-service.sh next to this script)
#
# Every hardware action runs as the runner user (sudo -u runner), never as root. Root is only
# used to inspect state (groups, /proc, sysfs modes, udev) and to run the installers.
#
# Nothing about the hardware is typed in here: boards, hubs, ports, chips, bauds, probes and
# firmware dirs all come from hil-boards.json (one board object or a list of them). The table
# PROBE_ACCESS below is the R1 inventory: what Pi-side access each probe *type* needs.
#
# Output: one "PASS|FAIL|SKIP <id> <description>" line per check, then
#   RESULT: PASS (exit 0) | RESULT: FAIL (exit 1) | RESULT: INCOMPLETE (exit 2, no failures but skips)
# Skips requested by a flag (T5 with --no-disrupt) and probes that by design need no Pi access
# (T4.3) print SKIP but do not make the result INCOMPLETE. Skips caused by conditions (a job is
# running, so the DUT is not touched) do. Exit 3 on usage errors.

export LC_ALL=C
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUSER="runner"
HERE="$(cd "$(dirname "$(readlink -f -- "$0")")" && pwd)"
# Groups RUN-2 gives runner: its primary group, and 'users' (adduser's default extra group).
RUN2_BASE_GROUPS="runner users"
# Groups runner must never be in (RUN-2 T2.1).
PRIV_GROUPS="sudo admin wheel root"
SERIAL_LINES_MIN=1
SERIAL_READ_S=10
REAPPEAR_S=20

NO_DISRUPT=0
ESPTOOL=""
RUN2_TEST="$HERE/test-runner-service.sh"
RUN2_INSTALLER="$HERE/install-runner-service.sh"
CONFIG=""
INSTALLER=""

usage() {
    echo "usage: sudo $0 [--no-disrupt] [--esptool PATH] [--service-test PATH] [--service-installer PATH] <hil-boards.json> <install-hw-access.sh>" >&2
    exit 3
}
while [ $# -gt 0 ]; do
    case "$1" in
        --no-disrupt) NO_DISRUPT=1 ;;
        --esptool) [ $# -ge 2 ] || usage; ESPTOOL="$2"; shift ;;
        --service-test) [ $# -ge 2 ] || usage; RUN2_TEST="$2"; shift ;;
        --service-installer) [ $# -ge 2 ] || usage; RUN2_INSTALLER="$2"; shift ;;
        -h|--help) usage ;;
        -*) echo "unknown option: $1" >&2; usage ;;
        *) if [ -z "$CONFIG" ]; then CONFIG="$1"; elif [ -z "$INSTALLER" ]; then INSTALLER="$1"; else usage; fi ;;
    esac
    shift
done
[ -n "$CONFIG" ] && [ -n "$INSTALLER" ] || usage
[ "$(id -u)" -eq 0 ] || { echo "must run as root (sudo)" >&2; exit 3; }
CONFIG="$(readlink -f -- "$CONFIG")"; INSTALLER="$(readlink -f -- "$INSTALLER")"
[ -r "$CONFIG" ] || { echo "cannot read $CONFIG" >&2; exit 3; }
[ -x "$INSTALLER" ] || { echo "installer $INSTALLER is not executable" >&2; exit 3; }
id "$RUSER" >/dev/null 2>&1 || { echo "no user $RUSER (RUN-2 not done?)" >&2; exit 3; }
RHOME="$(getent passwd "$RUSER" | cut -d: -f6)"
if [ -z "$ESPTOOL" ]; then
    if [ -x "$RHOME/.local/bin/esptool" ]; then ESPTOOL="$RHOME/.local/bin/esptool"
    else ESPTOOL="$(sudo -u "$RUSER" -H bash -lc 'command -v esptool || command -v esptool.py' 2>/dev/null)"; fi
fi

N_PASS=0; N_FAIL=0; N_SKIP=0; N_SKIP_OK=0
pass() { echo "PASS $1 $2${3:+ -- $3}"; N_PASS=$((N_PASS+1)); }
fail() { echo "FAIL $1 $2${3:+ -- $3}"; N_FAIL=$((N_FAIL+1)); }
skip() { echo "SKIP $1 $2${3:+ -- $3}"; N_SKIP=$((N_SKIP+1)); }
skip_ok() { echo "SKIP $1 $2 -- $3"; N_SKIP_OK=$((N_SKIP_OK+1)); }  # requested / by design
DETAIL=""
check() { # check <id> <desc> <command...>; the command may set DETAIL
    local id="$1" desc="$2"; shift 2
    DETAIL=""
    if "$@"; then pass "$id" "$desc" "$DETAIL"; else fail "$id" "$desc" "$DETAIL"; fi
}

TMP="$(mktemp -d /tmp/test-hw-access.XXXXXX)"; chmod 755 "$TMP"
trap 'rm -rf "$TMP"' EXIT

# ---------- helpers ----------

# Run as runner from a directory it can read (sudo keeps the caller's cwd, which may be in
# /home/pi; esptool v5 reads ./esptool.cfg and fails there). A CI job runs in its own workspace.
runas() { ( cd "$TMP" && sudo -u "$RUSER" -H -- "$@" ); }

job_running() { # Runner.Worker may run from bin/ or a versioned bin.X.Y.Z/ directory
    local pid comm
    for pid in $(pgrep -u "$RUSER" -f 'bin[^/ ]*/Runner\.Worker' 2>/dev/null); do
        comm="$(cat /proc/"$pid"/comm 2>/dev/null)" || continue
        case "$comm" in Runner.Worker*) return 0 ;; esac
    done
    return 1
}
listener_pid() {
    local pid comm
    for pid in $(pgrep -u "$RUSER" -f 'bin[^/ ]*/Runner\.Listener' 2>/dev/null); do
        comm="$(cat /proc/"$pid"/comm 2>/dev/null)" || continue
        case "$comm" in Runner.Listen*) echo "$pid"; return 0 ;; esac
    done
    return 1
}
runner_unit() { systemctl list-units --all --plain --no-legend 'actions.runner.*.service' 2>/dev/null | awk 'NR==1{print $1}'; }
main_pid() { local u; u="$(runner_unit)"; [ -n "$u" ] && systemctl show "$u" -p MainPID --value; }
has_word() { case " $1 " in *" $2 "*) return 0 ;; esac; return 1; }
sorted_words() { tr ' ' '\n' | grep -v '^$' | sort -u | tr '\n' ' ' | sed 's/ $//'; }
runner_groups() { id -nG "$RUSER" | sorted_words; }
rules_files() { grep -l "Generated by .*$(basename "$INSTALLER")" /etc/udev/rules.d/*.rules 2>/dev/null; }
rules_sums() { local f; for f in /etc/udev/rules.d/*; do [ -f "$f" ] && sha256sum "$f"; done; }

# The config, flattened to tab-separated lines (python3 -I: no imports from cwd):
#   B  board chip flash_baud read_baud hub port auto_reset firmware_dir usbdev
#   P  board role type access detail     access: serial-free probe classes, see PROBE_ACCESS
#   E  message                           a config error
# PROBE_ACCESS is the R1 inventory by probe type:
#   i2c  - the Pi talks to it on its I2C bus (hil_probe.Probe, DacProbe via Blinka busio)
#   gpio - the Pi reads a GPIO line (hil_probe.PulseInProbe via gpiod/lgpio), one P line per pin
#   none - wired to the DUT only; the Pi only passes pin names / addresses to the DUT
parse_config() {
    python3 -I - "$1" <<'PY'
import json, re, sys
PROBE_ACCESS = {"mcp23017_gpio": "i2c", "mcp4728_dac": "i2c", "pi_gpio": "gpio",
                "ds18b20": "none", "pms5003": "none", "neopixel": "none",
                "dotstar": "none", "i2c_devices": "none"}
HUB_RE = re.compile(r"^\d+(-\d+(\.\d+)*)?$")
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
try:
    data = json.load(open(sys.argv[1]))
except Exception as e:
    print(f"E\tcannot parse {sys.argv[1]}: {e}"); sys.exit(0)
boards = data if isinstance(data, list) else [data]
for b in boards:
    if not isinstance(b, dict):
        print("E\tboard entry is not an object"); continue
    name = b.get("board"); loc = b.get("location") or {}
    hub, port = loc.get("hub"), loc.get("port")
    if not isinstance(name, str) or not NAME_RE.match(name):
        print(f"E\tbad board name {name!r}"); continue
    if not isinstance(hub, str) or not HUB_RE.match(hub) or isinstance(port, bool) \
            or not isinstance(port, int) or port < 1:
        print(f"E\t{name}: bad location {loc!r}"); continue
    usbdev = f"{hub}{'-' if hub.isdigit() else '.'}{port}"
    f = lambda k: str(b.get(k, ""))
    print("\t".join(["B", name, f("chip"), f("flash_baud"), f("read_baud"), hub, str(port),
                     str(b.get("auto_reset", "")).lower(), f("firmware_dir"), usbdev]))
    for role, p in (b.get("probes") or {}).items():
        t = p.get("type", "") if isinstance(p, dict) else ""
        acc = PROBE_ACCESS.get(t, "unknown")
        if acc == "gpio":
            for dut, host in (p.get("pin_map") or {}).items():
                print("\t".join(["P", name, role, t, acc, f"{dut}>{host}"]))
        elif acc == "i2c":
            print("\t".join(["P", name, role, t, acc, str(p.get("address", ""))]))
        else:
            print("\t".join(["P", name, role, t, acc, ""]))
PY
}

PARSED="$TMP/config.tsv"
parse_config "$CONFIG" > "$PARSED"
if grep -q '^E' "$PARSED" || ! grep -q '^B' "$PARSED"; then
    echo "config errors in $CONFIG:" >&2; grep '^E' "$PARSED" | cut -f2- >&2
    grep -q '^B' "$PARSED" || echo "no boards" >&2
    exit 3
fi
boards() { awk -F'\t' '$1=="B"' "$PARSED"; }
probes() { awk -F'\t' '$1=="P"' "$PARSED"; }

# Groups the inventory requires: serial (dialout) and hub power (plugdev) for any board,
# plus one group per Pi-side probe access class.
REQUIRED_GROUPS="dialout plugdev"
probes | cut -f5 | grep -qx i2c && REQUIRED_GROUPS="$REQUIRED_GROUPS i2c"
probes | cut -f5 | grep -qx gpio && REQUIRED_GROUPS="$REQUIRED_GROUPS gpio"
REQUIRED_GROUPS="$(echo "$REQUIRED_GROUPS" | sorted_words)"
EXPECTED_GROUPS="$(echo "$RUN2_BASE_GROUPS $REQUIRED_GROUPS" | sorted_words)"

# USB helpers (sysfs)
usb_dir() { echo "/sys/bus/usb/devices/$1"; }
# port_dir <hub> <port>: the sysfs dir of port <port> of hub <hub> (root hubs: usbN-portM)
port_dir() {
    local hub="$1" port="$2" d
    if [[ "$hub" =~ ^[0-9]+$ ]]; then
        for d in /sys/bus/usb/devices/"$hub"-0:*/usb"$hub"-port"$port"; do [ -d "$d" ] && { readlink -f "$d"; return 0; }; done
    else
        for d in /sys/bus/usb/devices/"$hub":*/"$hub"-port"$port"; do [ -d "$d" ] && { readlink -f "$d"; return 0; }; done
    fi
    return 1
}
# hub_dev_of_port <portdir>: the hub's USB device dir
hub_dev_of_port() { dirname "$(dirname "$1")"; }
usbfs_node() { printf '/dev/bus/usb/%03d/%03d\n' "$(cat "$1/busnum")" "$(cat "$1/devnum")"; }
# tty_usbdev <tty-path>: the USB device (e.g. 3-1.3.1) the tty belongs to
tty_usbdev() {
    local t; t="$(basename "$(readlink -f "$1")")"
    [ -e "/sys/class/tty/$t/device" ] || return 1
    basename "$(dirname "$(readlink -f "/sys/class/tty/$t/device")")"
}
link_ok() { # <board> <usbdev>: symlink exists, is a tty char device under <usbdev>
    local l="/dev/hil-$1" t
    [ -L "$l" ] && t="$(readlink -f "$l")" && [ -c "$t" ] && [ "$(tty_usbdev "$l")" = "$2" ]
}

# The Pi's header I2C bus (Blinka board.SCL/SDA): the adapter at the device-tree 'i2c' alias.
pi_i2c_bus() {
    local alias a
    [ -r /proc/device-tree/aliases/i2c ] || return 1
    alias="$(tr -d '\0' < /proc/device-tree/aliases/i2c)"
    for a in /sys/bus/i2c/devices/i2c-*; do
        [ "$(readlink -f "$a/of_node")" = "$(readlink -f "/sys/firmware/devicetree/base$alias")" ] && { basename "$a" | sed 's/^i2c-//'; return 0; }
    done
    return 1
}

esptool_cmd() { # read-mac (esptool v5+) or read_mac (v4)
    local v; v="$(runas "$ESPTOOL" version 2>/dev/null | grep -Eo '[0-9]+\.[0-9]+(\.[0-9]+)?' | tail -1)"
    case "$v" in [0-4].*) echo read_mac ;; *) echo read-mac ;; esac
}
# chip family from esptool output, normalised like the JSON (ESP32-S3 -> esp32s3)
esptool_chip() {
    sed -nE 's/.*(Detecting chip type\.\.\.|Connected to) (ESP[0-9A-Za-z-]+).*/\2/p' "$1" | head -1 | tr 'A-Z' 'a-z' | tr -d '-'
}
read_mac_ok() { # <board> <chip> <baud>; logs to $TMP/esptool.<board>.log
    local log="$TMP/esptool.$1.log" got
    if ! runas timeout 60 "$ESPTOOL" --port "/dev/hil-$1" --baud "$3" "$(esptool_cmd)" > "$log" 2>&1; then
        DETAIL="esptool failed: $(grep -v '^\s*$' "$log" | tail -2 | tr '\n' ' ')"; return 1
    fi
    got="$(esptool_chip "$log")"
    [ "$got" = "$2" ] || { DETAIL="chip '$got', JSON says '$2'"; return 1; }
    DETAIL="$(grep -Eo 'MAC: *[0-9a-f:]+' "$log" | head -1)"
}

JOB=0; job_running && JOB=1

# ---------- RUN-2 test (used by T1.2 and T9) ----------

RUN2_LOG="$TMP/run2.log"; RUN2_RC=99
if [ -x "$RUN2_TEST" ] && [ -x "$RUN2_INSTALLER" ]; then
    "$RUN2_TEST" --no-disrupt "$RUN2_INSTALLER" > "$RUN2_LOG" 2>&1; RUN2_RC=$?
fi

# ---------- T1 groups ----------

t1_1() {
    local have; have="$(runner_groups)"
    [ "$have" = "$EXPECTED_GROUPS" ] || { DETAIL="have '$have', want '$EXPECTED_GROUPS'"; return 1; }
    DETAIL="$have"
}
check T1.1 "runner's groups are exactly what the inventory needs" t1_1

t1_2() {
    local g bad=""
    for g in $PRIV_GROUPS; do has_word "$(runner_groups)" "$g" && bad="$bad $g"; done
    [ -z "$bad" ] || { DETAIL="in privileged group(s):$bad"; return 1; }
    [ "$RUN2_RC" -ne 99 ] || { DETAIL="RUN-2 test or installer not found/executable"; return 1; }
    local lines; lines="$(grep -E '^(PASS|FAIL|SKIP) T[12]\.' "$RUN2_LOG")"
    [ -n "$lines" ] || { DETAIL="no T1/T2 lines in RUN-2 output"; return 1; }
    if echo "$lines" | grep -qv '^PASS'; then DETAIL="$(echo "$lines" | grep -v '^PASS' | tr '\n' ';')"; return 1; fi
}
check T1.2 "still no root (RUN-2 T1-T2 pass, no privileged groups)" t1_2

t1_3() {
    local pid gids g gid missing=""
    pid="$(listener_pid)" || { DETAIL="no Runner.Listener running"; return 1; }
    gids=" $(awk '/^Groups:/{for(i=2;i<=NF;i++)printf "%s ",$i}' "/proc/$pid/status") "
    for g in $REQUIRED_GROUPS; do
        gid="$(getent group "$g" | cut -d: -f3)"
        has_word "$gids" "$gid" || missing="$missing $g"
    done
    [ -z "$missing" ] || { DETAIL="Runner.Listener (pid $pid) lacks:$missing (service not restarted?)"; return 1; }
    DETAIL="pid $pid"
}
check T1.3 "running Runner.Listener has every required group" t1_3

# ---------- T2 stable serial name ----------

while IFS=$'\t' read -r _ BOARD CHIP FBAUD RBAUD HUB PORT AUTORESET FWDIR USBDEV; do
    t2_1() {
        local l="/dev/hil-$BOARD" t
        [ -L "$l" ] || { DETAIL="$l missing"; return 1; }
        t="$(readlink -f "$l")"
        [ -c "$t" ] && [ -e "/sys/class/tty/$(basename "$t")" ] || { DETAIL="$l -> $t is not a tty"; return 1; }
        DETAIL="$l -> $t"
    }
    check T2.1 "[$BOARD] /dev/hil-$BOARD exists and is a tty" t2_1
    t2_2() {
        local got; got="$(tty_usbdev "/dev/hil-$BOARD")"
        [ "$got" = "$USBDEV" ] || { DETAIL="USB device '$got', JSON location gives '$USBDEV'"; return 1; }
    }
    check T2.2 "[$BOARD] tty is under USB device $USBDEV" t2_2
    if [ $JOB -eq 1 ]; then skip T2.3 "[$BOARD] runner can open it read/write" "a job is running, not touching the DUT"
    else
        t2_3() {
            DETAIL="$(runas python3 -I -c 'import os,sys; os.close(os.open(sys.argv[1], os.O_RDWR|os.O_NOCTTY|os.O_NONBLOCK))' "/dev/hil-$BOARD" 2>&1 | tail -1)"
            [ -z "$DETAIL" ]
        }
        check T2.3 "[$BOARD] runner can open it read/write" t2_3
    fi
done < <(boards)

# ---------- T3 flash and serial access ----------

while IFS=$'\t' read -r _ BOARD CHIP FBAUD RBAUD HUB PORT AUTORESET FWDIR USBDEV; do
    if [ $JOB -eq 1 ]; then
        skip T3.1 "[$BOARD] esptool read-mac as runner" "a job is running, not touching the DUT"
        skip T3.2 "[$BOARD] serial output at read_baud" "a job is running, not touching the DUT"
        continue
    fi
    if [ "$AUTORESET" != "true" ]; then
        fail T3.1 "[$BOARD] esptool read-mac as runner" "auto_reset is '$AUTORESET': no EN/IO0 pin fields in the config (R7), ask the human"
        skip T3.2 "[$BOARD] serial output at read_baud" "T3.1 not possible"
        continue
    fi
    [ -n "$ESPTOOL" ] && runas test -x "$ESPTOOL" || {
        fail T3.1 "[$BOARD] esptool read-mac as runner" "no esptool runner can run (--esptool)"
        skip T3.2 "[$BOARD] serial output at read_baud" "T3.1 not possible"; continue; }
    check T3.1 "[$BOARD] esptool --baud $FBAUD read-mac as runner reports chip $CHIP (read-only)" read_mac_ok "$BOARD" "$CHIP" "$FBAUD"
    # Reset through RTS (EN) the way esptool's hard reset does, with DTR (IO0) released so the
    # DUT boots normally, then count the lines it prints.
    t3_2() {
        local n
        n="$(runas python3 -I - "/dev/hil-$BOARD" "$RBAUD" "$SERIAL_READ_S" "$SERIAL_LINES_MIN" <<'PY' 2>&1
import sys, time, serial
port, baud, secs, want = sys.argv[1], int(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4])
s = serial.Serial()
s.port, s.baudrate, s.timeout = port, baud, 0.2
s.dtr = False; s.rts = False
s.open()
s.rts = True; time.sleep(0.1); s.rts = False     # EN low, then release: reset into the app
lines, buf, end = 0, b"", time.monotonic() + secs
while time.monotonic() < end and lines < want:
    buf += s.read(256)
    while b"\n" in buf:
        line, buf = buf.split(b"\n", 1)
        if line.strip():
            lines += 1
s.close()
print(lines)
PY
)"
        [[ "$n" =~ ^[0-9]+$ ]] || { DETAIL="$(echo "$n" | tail -1)"; return 1; }
        [ "$n" -ge "$SERIAL_LINES_MIN" ] || { DETAIL="no output in ${SERIAL_READ_S}s at $RBAUD"; return 1; }
        DETAIL="$n line(s)"
    }
    check T3.2 "[$BOARD] serial output within ${SERIAL_READ_S}s at $RBAUD baud as runner" t3_2
done < <(boards)

# ---------- T4 probes ----------

I2C_BUS="$(pi_i2c_bus)"
while IFS=$'\t' read -r _ BOARD ROLE TYPE ACCESS DETAILS; do
    case "$ACCESS" in
        gpio)
            DUTPIN="${DETAILS%%>*}"; HOSTPIN="${DETAILS#*>}"
            if [ $JOB -eq 1 ]; then skip T4.1 "[$BOARD] $ROLE: read Pi $HOSTPIN" "a job is running, the probe may hold the line"; continue; fi
            t4_1() {
                local name="GPIO${HOSTPIN#D}" out
                [[ "$HOSTPIN" =~ ^D[0-9]+$ ]] || { DETAIL="host pin '$HOSTPIN' is not a Blinka Dn name"; return 1; }
                # gpioget requests the line as an input (never an output) and reads it
                out="$(runas gpioget --numeric "$name" 2>&1)" || { DETAIL="gpioget $name: $out"; return 1; }
                DETAIL="$name ($DUTPIN) = $out"
            }
            check T4.1 "[$BOARD] $ROLE: runner reads Pi $HOSTPIN as an input" t4_1 ;;
        i2c)
            if [ $JOB -eq 1 ]; then skip T4.2 "[$BOARD] $ROLE: read $DETAILS" "a job is running, not using the I2C bus"; continue; fi
            t4_2() {
                [ -n "$I2C_BUS" ] || { DETAIL="cannot find the Pi's header I2C bus (device-tree alias 'i2c')"; return 1; }
                local out; out="$(runas i2ctransfer -y "$I2C_BUS" "r1@$DETAILS" 2>&1)" || { DETAIL="i2c-$I2C_BUS $DETAILS: $out"; return 1; }
                DETAIL="i2c-$I2C_BUS $DETAILS -> $out"
            }
            check T4.2 "[$BOARD] $ROLE ($TYPE): runner reads $DETAILS on the Pi I2C bus" t4_2 ;;
        none) skip_ok T4.3 "[$BOARD] $ROLE ($TYPE)" "no Pi access: wired to the DUT only, none granted" ;;
        *) fail T4.3 "[$BOARD] $ROLE" "probe type '$TYPE' is not in the R1 inventory" ;;
    esac
done < <(probes)

# ---------- T5 hub power cycle (disruptive) ----------

while IFS=$'\t' read -r _ BOARD CHIP FBAUD RBAUD HUB PORT AUTORESET FWDIR USBDEV; do
    if [ $NO_DISRUPT -eq 1 ]; then
        skip_ok T5.1 "[$BOARD] uhubctl cycle as runner" "--no-disrupt (requested)"
        skip_ok T5.2 "[$BOARD] board back after cycle" "--no-disrupt (requested)"; continue
    fi
    if [ $JOB -eq 1 ] || job_running; then
        skip T5.1 "[$BOARD] uhubctl cycle as runner" "a job is running"
        skip T5.2 "[$BOARD] board back after cycle" "a job is running"; continue
    fi
    t5_1() {
        local flag="$TMP/gone.$BOARD" log="$TMP/uhubctl.$BOARD.log" rc t0
        rm -f "$flag"
        # watch for the symlink to disappear while the port is off
        ( end=$(( $(date +%s) + 30 )); while [ "$(date +%s)" -lt "$end" ]; do
              [ -e "/dev/hil-$BOARD" ] || { touch "$flag"; exit 0; }; sleep 0.1; done ) &
        local watcher=$!
        runas uhubctl -l "$HUB" -p "$PORT" -a cycle > "$log" 2>&1; rc=$?
        t0=$(date +%s)
        if [ $rc -ne 0 ]; then kill $watcher 2>/dev/null; wait $watcher 2>/dev/null
            DETAIL="uhubctl exit $rc: $(tail -2 "$log" | tr '\n' ' ')"; return 1; fi
        if grep -q "Falling back to libusb" "$log"; then kill $watcher 2>/dev/null; wait $watcher 2>/dev/null
            DETAIL="sysfs disable not writable, uhubctl fell back to libusb"; return 1; fi
        while [ ! -e "$flag" ] && kill -0 $watcher 2>/dev/null; do sleep 0.2; done
        kill $watcher 2>/dev/null; wait $watcher 2>/dev/null
        [ -e "$flag" ] || { DETAIL="/dev/hil-$BOARD never disappeared"; return 1; }
        while ! link_ok "$BOARD" "$USBDEV"; do
            [ $(( $(date +%s) - t0 )) -ge $REAPPEAR_S ] && { DETAIL="/dev/hil-$BOARD not back under $USBDEV within ${REAPPEAR_S}s"; return 1; }
            sleep 0.5
        done
        DETAIL="back after $(( $(date +%s) - t0 ))s -> $(readlink -f "/dev/hil-$BOARD")"
    }
    check T5.1 "[$BOARD] uhubctl -l $HUB -p $PORT -a cycle as runner; /dev/hil-$BOARD goes and comes back" t5_1
    sleep 2  # let the DUT's USB-serial chip settle before esptool
    check T5.2 "[$BOARD] esptool read-mac as runner after the cycle" read_mac_ok "$BOARD" "$CHIP" "$FBAUD"
done < <(boards)

# ---------- T6 only the listed hub ports ----------

# Allowed: each board's port, plus its USB3 peer (the same physical port, which uhubctl switches
# with it). Their hubs' usbfs nodes are allowed too: uhubctl must open the hub read/write.
ALLOWED_PORTS=""; ALLOWED_HUBS=""; MISSING_PORTS=""
while IFS=$'\t' read -r _ BOARD CHIP FBAUD RBAUD HUB PORT AUTORESET FWDIR USBDEV; do
    pd="$(port_dir "$HUB" "$PORT")" || { MISSING_PORTS="$MISSING_PORTS $HUB-port$PORT"; continue; }
    ALLOWED_PORTS="$ALLOWED_PORTS $pd"; ALLOWED_HUBS="$ALLOWED_HUBS $(hub_dev_of_port "$pd")"
    if [ -e "$pd/peer" ]; then
        peer="$(readlink -f "$pd/peer")"
        ALLOWED_PORTS="$ALLOWED_PORTS $peer"; ALLOWED_HUBS="$ALLOWED_HUBS $(hub_dev_of_port "$peer")"
    fi
done < <(boards)

t6_1() {
    local d pd n_ports=0 n_hubs=0 bad="" exposed=""
    [ -z "$MISSING_PORTS" ] || { DETAIL="listed port(s) not in sysfs:$MISSING_PORTS"; return 1; }
    for d in /sys/bus/usb/devices/*/*-port*; do
        pd="$(readlink -f "$d")"; [ -e "$pd/disable" ] || continue
        has_word "$ALLOWED_PORTS" "$pd" && continue
        n_ports=$((n_ports+1))
        runas test -w "$pd/disable" && bad="$bad $(basename "$pd")"
    done
    for d in /sys/bus/usb/devices/*; do
        [ "$(cat "$d/bDeviceClass" 2>/dev/null)" = 09 ] || continue
        d="$(readlink -f "$d")"
        if has_word "$ALLOWED_HUBS" "$d"; then
            # uhubctl's libusb fallback can reach every port of a hub it can open
            exposed="$exposed $(basename "$d")"; continue
        fi
        n_hubs=$((n_hubs+1))
        runas test -w "$(usbfs_node "$d")" && bad="$bad $(basename "$d")(usbfs)"
    done
    [ -z "$bad" ] || { DETAIL="runner can switch:$bad"; return 1; }
    DETAIL="$n_ports other port(s), $n_hubs other hub(s) locked; listed hubs openable (all their ports reachable via libusb):$exposed"
}
check T6.1 "runner cannot switch any hub port not listed in the JSON (permissions only)" t6_1

t6_2() {
    local f m bad=""
    for f in /sys/bus/usb/devices/*/*-port*/disable /dev/bus/usb/*/* /dev/hil-*; do
        [ -e "$f" ] || continue
        m="$(stat -L -c %a "$f")"
        (( 8#$m & 2 )) && bad="$bad $f($m)"
    done
    [ -z "$bad" ] || { DETAIL="world-writable:$bad"; return 1; }
}
check T6.2 "no hub disable file, usbfs node or /dev/hil-* tty is world-writable" t6_2

# ---------- T7 rules generated from the config ----------

t7_1() {
    local files f all=""
    files="$(rules_files)"
    [ -n "$files" ] || { DETAIL="no rules file in /etc/udev/rules.d generated by $(basename "$INSTALLER")"; return 1; }
    for f in $files; do
        head -5 "$f" | grep -q "hil-boards.json" || { DETAIL="$f header does not name hil-boards.json"; return 1; }
        all="$all$(cat "$f")"
    done
    while IFS=$'\t' read -r _ BOARD CHIP FBAUD RBAUD HUB PORT AUTORESET FWDIR USBDEV; do
        for s in "$USBDEV" "$HUB-port$PORT" "hil-$BOARD"; do
            grep -qF -- "$s" <<< "$all" || { DETAIL="no '$s' in the rules"; return 1; }
        done
    done < <(boards)
    DETAIL="$(echo $files)"
}
check T7.1 "rules files name hil-boards.json and contain each board's location" t7_1

t7_2() {
    local copy="$TMP/hil-boards.moved.json" out="$TMP/dryrun.out" before after g0 p0
    python3 -I - "$CONFIG" "$copy" <<'PY' || { DETAIL="cannot make the test copy"; return 1; }
import json, sys
d = json.load(open(sys.argv[1]))
b = d[0] if isinstance(d, list) else d
b["location"] = {"hub": "9-9.9", "port": 4}
json.dump(d, open(sys.argv[2], "w"), indent=2)
PY
    chmod 644 "$copy"
    before="$(rules_sums)"; g0="$(runner_groups)"; p0="$(main_pid)"
    "$INSTALLER" --dry-run "$copy" > "$out" 2>&1 || { DETAIL="--dry-run exit $?: $(tail -1 "$out")"; return 1; }
    after="$(rules_sums)"
    [ "$before" = "$after" ] || { DETAIL="--dry-run changed /etc/udev/rules.d"; return 1; }
    [ "$g0" = "$(runner_groups)" ] || { DETAIL="--dry-run changed runner's groups"; return 1; }
    [ "$p0" = "$(main_pid)" ] || { DETAIL="--dry-run restarted the service"; return 1; }
    grep -qF "9-9.9.4" "$out" && grep -qF "9-9.9-port4" "$out" || { DETAIL="output lacks 9-9.9.4 / 9-9.9-port4"; return 1; }
    if [ "$(boards | wc -l)" -eq 1 ]; then
        local old; old="$(boards | cut -f10)"
        grep -qF "\"$old\"" "$out" && { DETAIL="output still has the old location $old"; return 1; }
    fi
    return 0
}
check T7.2 "--dry-run follows a changed location (9-9.9 port 4) and writes nothing" t7_2

t7_3() {
    local before after p0 g0 out="$TMP/rerun.out" rc
    if job_running; then DETAIL="(job running: installer must not restart)"; fi
    before="$(rules_sums)"; p0="$(main_pid)"; g0="$(runner_groups)"
    "$INSTALLER" "$CONFIG" > "$out" 2>&1; rc=$?
    [ $rc -eq 0 ] || { DETAIL="installer exit $rc: $(tail -1 "$out")"; return 1; }
    after="$(rules_sums)"
    [ "$before" = "$after" ] || { DETAIL="a rules file changed: $(diff <(echo "$before") <(echo "$after") | grep '^>' | awk '{print $3}' | tr '\n' ' ')"; return 1; }
    [ "$g0" = "$(runner_groups)" ] || { DETAIL="groups changed"; return 1; }
    [ "$p0" = "$(main_pid)" ] || { DETAIL="service restarted (MainPID $p0 -> $(main_pid))"; return 1; }
}
check T7.3 "re-running the installer changes nothing and does not restart the service" t7_3

# ---------- T8 firmware readable ----------

while IFS=$'\t' read -r _ BOARD CHIP FBAUD RBAUD HUB PORT AUTORESET FWDIR USBDEV; do
    t8() {
        [ -n "$FWDIR" ] || { DETAIL="no firmware_dir"; return 1; }
        runas test -d "$FWDIR" -a -r "$FWDIR" -a -x "$FWDIR" || { DETAIL="runner cannot read $FWDIR"; return 1; }
        local unreadable
        unreadable="$(runas find "$FWDIR" -maxdepth 1 -type f ! -readable 2>&1 | head -3 | tr '\n' ' ')"
        [ -z "$unreadable" ] || { DETAIL="runner cannot read: $unreadable"; return 1; }
        DETAIL="$FWDIR"
    }
    check T8 "[$BOARD] runner can read firmware_dir" t8
done < <(boards)

# ---------- T9 RUN-2 intact ----------

case "$RUN2_RC" in
    0) pass T9 "RUN-2 acceptance test passes with --no-disrupt" ;;
    2) skip T9 "RUN-2 acceptance test passes with --no-disrupt" "RUN-2 result INCOMPLETE: $(grep '^SKIP' "$RUN2_LOG" | grep -v requested | cut -d' ' -f2 | tr '\n' ' ')" ;;
    99) fail T9 "RUN-2 acceptance test passes with --no-disrupt" "$RUN2_TEST or $RUN2_INSTALLER not executable" ;;
    *) fail T9 "RUN-2 acceptance test passes with --no-disrupt" "exit $RUN2_RC: $(grep '^FAIL' "$RUN2_LOG" | cut -d' ' -f2 | tr '\n' ' ')" ;;
esac

# ---------- result ----------

echo "# $N_PASS passed, $N_FAIL failed, $N_SKIP skipped, $N_SKIP_OK skipped by request/design"
if [ $N_FAIL -gt 0 ]; then echo "RESULT: FAIL"; exit 1
elif [ $N_SKIP -gt 0 ]; then echo "RESULT: INCOMPLETE"; exit 2
else echo "RESULT: PASS"; exit 0; fi
