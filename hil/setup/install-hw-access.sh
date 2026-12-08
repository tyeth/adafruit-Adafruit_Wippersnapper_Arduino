#!/bin/bash
# RUN-3 installer: give the unprivileged runner user exactly the hardware access the HIL tests
# need, derived from hil-boards.json. Idempotent; safe to re-run after editing the config.
#
# Usage:
#   sudo hil/setup/install-hw-access.sh [--dry-run] <hil-boards.json>
#
#   --dry-run   print the rules, helper and changes it would make; write and change nothing
#               (works without root)
#
# What it does, all derived from hil-boards.json (one board object or a list of them):
#   - /etc/udev/rules.d/60-hil-serial.rules: /dev/hil-<board> -> the tty under USB device
#     <hub>.<port> (R3)
#   - /etc/udev/rules.d/60-hil-hub-power.rules + /usr/local/libexec/hil-hub-power-perms:
#     group plugdev may switch port power with uhubctl on the listed hub ports only (R4).
#     uhubctl needs read/write on the hub's usbfs node (it opens the hub with libusb) and
#     write on the port's sysfs 'disable' file (Linux 6.0+). Write on the hub node also lets
#     uhubctl's libusb fallback reach the hub's other ports, so the grant is per hub
#     (approved). The USB3 peer of each listed port (the same physical port, which uhubctl
#     switches with it) and its hub get the same grant; peers are resolved from sysfs at
#     event time, never written down.
#   - retires older hand-written udev rules that grant hub power or usbfs write broadly
#     (e.g. INSTALL.md's old 52-uhubctl.rules / 52-usb.rules), backing them up to
#     /var/backups/hil-run3/, and resets the permissions they left behind
#   - adds runner to the groups the probes need and removes hardware groups it no longer needs
#   - reloads and re-triggers udev only if a rule or the helper changed
#   - restarts the runner service only if its running listener lacks a required group and no
#     job is running (otherwise says so; re-run later)
#
# Never grants sudo, never makes anything world-writable. Exit 0 ok, 1 error, 3 usage.

set -u
export LC_ALL=C
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUSER="runner"
RULES_DIR="/etc/udev/rules.d"
SERIAL_RULES="$RULES_DIR/60-hil-serial.rules"
POWER_RULES="$RULES_DIR/60-hil-hub-power.rules"
HELPER="/usr/local/libexec/hil-hub-power-perms"
BACKUP_DIR="/var/backups/hil-run3"
POWER_GROUP="plugdev"
SERIAL_GROUP="dialout"
# Hardware groups this installer manages: runner is in exactly the ones the config needs.
MANAGED_GROUPS="dialout plugdev i2c gpio spi video"
ME="hil/setup/$(basename "$0")"

DRY=0; CONFIG=""
usage() { echo "usage: sudo $0 [--dry-run] <hil-boards.json>" >&2; exit 3; }
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY=1 ;;
        -h|--help) usage ;;
        -*) echo "unknown option: $1" >&2; usage ;;
        *) [ -n "$CONFIG" ] && usage; CONFIG="$1" ;;
    esac
    shift
done
[ -n "$CONFIG" ] || usage
CONFIG="$(readlink -f -- "$CONFIG")"
[ -r "$CONFIG" ] || { echo "cannot read $CONFIG" >&2; exit 3; }
[ $DRY -eq 1 ] || [ "$(id -u)" -eq 0 ] || { echo "must run as root (sudo), or use --dry-run" >&2; exit 3; }

say() { echo "$*"; }
die() { echo "ERROR: $*" >&2; exit 1; }
act() { if [ $DRY -eq 1 ]; then say "would: $*"; else say "do: $*"; fi; }

# ---------- config ----------
# Prints tab-separated lines:
#   B board hub port usbdev portname firmware_dir auto_reset
#   G group                 (a group the probes need)
#   E message               (a config error: stop)
#   A message               (needs the human: stop)
# Probe types and the Pi-side access they need (the R1 inventory):
#   mcp23017_gpio, mcp4728_dac -> i2c (the Pi drives them on its I2C bus)
#   pi_gpio                    -> gpio (the Pi reads a GPIO line)
#   ds18b20, pms5003, neopixel, dotstar, i2c_devices -> none (wired to the DUT only)
CFG="$(python3 -I - "$CONFIG" <<'PY'
import json, re, sys
PROBE_GROUPS = {"mcp23017_gpio": "i2c", "mcp4728_dac": "i2c", "pi_gpio": "gpio",
                "ds18b20": None, "pms5003": None, "neopixel": None, "dotstar": None,
                "i2c_devices": None}
HUB_RE = re.compile(r"^\d+(-\d+(\.\d+)*)?$")
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
try:
    data = json.load(open(sys.argv[1]))
except Exception as e:
    print(f"E\tcannot parse {sys.argv[1]}: {e}"); sys.exit(0)
boards = data if isinstance(data, list) else [data]
if not boards:
    print("E\tno boards")
groups, seen_dev, seen_name = set(), {}, set()
for b in boards:
    if not isinstance(b, dict):
        print("E\tboard entry is not an object"); continue
    name = b.get("board"); loc = b.get("location") or {}
    hub, port = loc.get("hub"), loc.get("port")
    if not isinstance(name, str) or not NAME_RE.match(name):
        print(f"E\tbad board name {name!r}"); continue
    if name in seen_name:
        print(f"E\tboard {name} listed twice"); continue
    seen_name.add(name)
    if not isinstance(hub, str) or not HUB_RE.match(hub) or isinstance(port, bool) \
            or not isinstance(port, int) or port < 1:
        print(f"E\t{name}: bad location {loc!r}"); continue
    usbdev = f"{hub}{'-' if hub.isdigit() else '.'}{port}"
    if usbdev in seen_dev:
        print(f"E\t{name} and {seen_dev[usbdev]} share USB device {usbdev}"); continue
    seen_dev[usbdev] = name
    portname = f"usb{hub}-port{port}" if hub.isdigit() else f"{hub}-port{port}"
    if b.get("auto_reset") is not True:
        print(f"A\t{name}: auto_reset is {b.get('auto_reset')!r}; the config has no EN/IO0 "
              "pin fields, so reset/bootloader GPIO access can't be derived (R7)")
    fw = b.get("firmware_dir", "")
    print("\t".join(["B", name, hub, str(port), usbdev, portname, str(fw),
                     str(b.get("auto_reset")).lower()]))
    for role, p in (b.get("probes") or {}).items():
        t = p.get("type") if isinstance(p, dict) else None
        if t not in PROBE_GROUPS:
            print(f"A\t{name}: probe {role} has type {t!r}, not in the RUN-3 inventory")
        elif PROBE_GROUPS[t]:
            groups.add(PROBE_GROUPS[t])
for g in sorted(groups):
    print(f"G\t{g}")
PY
)"
if grep -q '^E' <<< "$CFG"; then grep '^E' <<< "$CFG" | cut -f2- | sed 's/^/ERROR: /' >&2; exit 1; fi
if grep -q '^A' <<< "$CFG"; then
    grep '^A' <<< "$CFG" | cut -f2- | sed 's/^/STOP: /' >&2
    echo "STOP: ask the human before going on; nothing was changed." >&2; exit 1
fi
BOARDS="$(grep '^B' <<< "$CFG")"
REQUIRED_GROUPS="$(printf '%s\n' "$SERIAL_GROUP" "$POWER_GROUP" $(grep '^G' <<< "$CFG" | cut -f2) | sort -u | tr '\n' ' ' | sed 's/ $//')"
PORTNAMES="$(cut -f6 <<< "$BOARDS" | sort -u | tr '\n' ' ' | sed 's/ $//')"

# ---------- generated content ----------

header() {
    cat <<EOF
# Generated by $ME (RUN-3) from $CONFIG
# Do not edit: change hil-boards.json and re-run the installer.
EOF
}

gen_serial_rules() {
    header
    cat <<'EOF'
# R3: a stable name for each board's serial port, /dev/hil-<board>, for the tty under the USB
# device plugged into the board's hub port (location <hub>.<port>). Survives replugging,
# reboots and ttyUSB/ttyACM renumbering. The tty keeps its default group (dialout, 0660).
EOF
    local board hub port usbdev
    while IFS=$'\t' read -r _ board hub port usbdev _ _ _; do
        echo "# $board: hub $hub port $port"
        echo "SUBSYSTEM==\"tty\", KERNELS==\"$usbdev\", SYMLINK+=\"hil-$board\""
    done <<< "$BOARDS"
}

gen_power_rules() {
    header
    cat <<EOF
# R4: group $POWER_GROUP may switch port power with uhubctl on the hub ports listed in
# hil-boards.json, and on no others. On every hub event (device added/changed, hub driver
# bound) $HELPER gives $POWER_GROUP write on each listed port's
# sysfs 'disable' file and on its hub's usbfs node, and the same for the port's USB3 peer.
# Other hubs, including the root hubs, stay root-only.
EOF
    local board hub port
    while IFS=$'\t' read -r _ board hub port _ _ _ _; do
        echo "# $board: hub $hub port $port"
    done <<< "$BOARDS"
    echo "ACTION!=\"remove\", SUBSYSTEM==\"usb\", ENV{DEVTYPE}==\"usb_device\", ATTR{bDeviceClass}==\"09\", RUN+=\"$HELPER $PORTNAMES\""
    echo "ACTION!=\"remove\", SUBSYSTEM==\"usb\", ENV{DEVTYPE}==\"usb_interface\", DRIVER==\"hub\", RUN+=\"$HELPER $PORTNAMES\""
}

gen_helper() {
    cat <<EOF
#!/bin/sh
# Installed by $ME (RUN-3); run by udev from $(basename "$POWER_RULES").
# Not generated from the config: the listed ports come in as arguments.
#
# Usage: $(basename "$HELPER") <port>...   sysfs port names: <hub>-port<N>, or usb<bus>-port<N> on a root hub
# For each port: group $POWER_GROUP gets write on its sysfs 'disable' file and on its hub's
# usbfs node, and the same for the port's USB3 peer if it has one. Never world-writable.
GROUP=$POWER_GROUP
EOF
    cat <<'EOF'
grant() { # <file>: group write, no world write
    [ -e "$1" ] || return 0
    chgrp "$GROUP" "$1" && chmod g+w,o-w "$1" || logger -t hil-hub-power "cannot grant $1"
}
grant_hub_node() { # <hub usb device dir>
    [ -r "$1/busnum" ] && [ -r "$1/devnum" ] || return 0
    grant "$(printf '/dev/bus/usb/%03d/%03d' "$(cat "$1/busnum")" "$(cat "$1/devnum")")"
}
grant_port() { # <port dir>
    grant "$1/disable"
    grant_hub_node "$(dirname "$(dirname "$1")")"
}
for name in "$@"; do
    case "$name" in
        *-port[0-9]*) ;;
        *) logger -t hil-hub-power "bad port name '$name'"; continue ;;
    esac
    for d in /sys/bus/usb/devices/*:*/"$name"; do
        [ -d "$d" ] || continue
        pd="$(readlink -f "$d")"
        grant_port "$pd"
        [ -e "$pd/peer" ] && grant_port "$(readlink -f "$pd/peer")"
    done
done
exit 0
EOF
}

# ---------- plan ----------

CHANGED_UDEV=0

# install_file <path> <mode> <content>: write only if different
install_file() {
    local path="$1" mode="$2" content="$3"
    if [ -f "$path" ] && [ "$(cat "$path")" = "$content" ] && [ "$(stat -c %a "$path")" = "$mode" ]; then
        say "unchanged: $path"; return 0
    fi
    CHANGED_UDEV=1
    if [ $DRY -eq 1 ]; then
        say "would write: $path (mode $mode)"
        printf '%s\n' "$content" | sed 's/^/    | /'
    else
        mkdir -p "$(dirname "$path")"
        local tmp; tmp="$(mktemp "$path.XXXXXX")"
        printf '%s\n' "$content" > "$tmp" && chmod "$mode" "$tmp" && chown root:root "$tmp" && mv -f "$tmp" "$path" \
            || { rm -f "$tmp"; die "cannot write $path"; }
        say "wrote: $path"
    fi
}

say "config: $CONFIG"
say "boards: $(cut -f2 <<< "$BOARDS" | tr '\n' ' ')"
say "hub ports for $POWER_GROUP: $PORTNAMES"
say "groups runner needs: $REQUIRED_GROUPS"

# 1. helper and rules
install_file "$HELPER" 755 "$(gen_helper)"
install_file "$SERIAL_RULES" 644 "$(gen_serial_rules)"
install_file "$POWER_RULES" 644 "$(gen_power_rules)"

# 2. retire older rules that grant hub power or usbfs write broadly
for f in "$RULES_DIR"/*.rules; do
    [ -f "$f" ] || continue
    case "$f" in "$SERIAL_RULES"|"$POWER_RULES") continue ;; esac
    if grep -vE '^\s*#' "$f" | grep -qE -- '-port\*?/disable|DRIVER=="usb".*(GROUP|MODE)='; then
        CHANGED_UDEV=1
        act "retire $f (grants hub power or usbfs access beyond hil-boards.json) -> $BACKUP_DIR/"
        if [ $DRY -eq 0 ]; then
            mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR"
            mv -f "$f" "$BACKUP_DIR/$(basename "$f").$(date +%Y%m%d-%H%M%S)" || die "cannot move $f"
        fi
    fi
done

# 3. reload udev if anything changed
if [ $CHANGED_UDEV -eq 1 ]; then
    act "udevadm control --reload-rules; udevadm trigger --action=change (usb, tty); udevadm settle"
    if [ $DRY -eq 0 ]; then
        udevadm control --reload-rules || die "udevadm reload failed"
        udevadm trigger --action=change --subsystem-match=usb --subsystem-match=tty
        udevadm settle --timeout=30
    fi
else
    say "udev rules unchanged: no reload"
fi

# 4. reset leftovers of broad grants: every hub port 'disable' file and hub usbfs node outside
#    the listed ports (and their peers) back to root.
ALLOWED=" "
for name in $PORTNAMES; do
    for d in /sys/bus/usb/devices/*:*/"$name"; do
        [ -d "$d" ] || continue
        pd="$(readlink -f "$d")"; ALLOWED="$ALLOWED$pd $(dirname "$(dirname "$pd")") "
        if [ -e "$pd/peer" ]; then pp="$(readlink -f "$pd/peer")"; ALLOWED="$ALLOWED$pp $(dirname "$(dirname "$pp")") "; fi
    done
done
for d in /sys/bus/usb/devices/*:*/*-port*; do
    f="$d/disable"; [ -e "$f" ] || continue
    pd="$(readlink -f "$d")"
    case "$ALLOWED" in *" $pd "*) continue ;; esac
    if [ "$(stat -c %G "$f")" != root ] || (( 8#$(stat -c %a "$f") & 002 )); then
        act "reset $f ($(stat -c '%G %a' "$f")) to root 0644"
        [ $DRY -eq 1 ] || { chown root:root "$f" && chmod 0644 "$f"; } || die "cannot reset $f"
    fi
done
for d in /sys/bus/usb/devices/*; do
    [ "$(cat "$d/bDeviceClass" 2>/dev/null)" = 09 ] || continue
    hd="$(readlink -f "$d")"
    case "$ALLOWED" in *" $hd "*) continue ;; esac
    n="$(printf '/dev/bus/usb/%03d/%03d' "$(cat "$d/busnum")" "$(cat "$d/devnum")")"
    [ -e "$n" ] || continue
    if [ "$(stat -c %G "$n")" != root ] || (( 8#$(stat -c %a "$n") & 002 )); then
        act "reset hub node $n ($(basename "$hd"), $(stat -c '%G %a' "$n")) to root 0664"
        [ $DRY -eq 1 ] || { chown root:root "$n" && chmod 0664 "$n"; } || die "cannot reset $n"
    fi
done
# and make sure the listed ports are granted now (the helper is idempotent)
if [ $DRY -eq 0 ]; then "$HELPER" $PORTNAMES; fi

# 5. groups
id "$RUSER" >/dev/null 2>&1 || die "no user $RUSER (RUN-2 not done?)"
HAVE=" $(id -nG "$RUSER") "
for g in $REQUIRED_GROUPS; do
    getent group "$g" >/dev/null || die "group $g does not exist"
    case "$HAVE" in *" $g "*) ;; *)
        act "add $RUSER to $g"; [ $DRY -eq 1 ] || gpasswd -a "$RUSER" "$g" >/dev/null || die "cannot add $RUSER to $g" ;;
    esac
done
for g in $MANAGED_GROUPS; do
    case " $REQUIRED_GROUPS " in *" $g "*) continue ;; esac
    case "$HAVE" in *" $g "*)
        act "remove $RUSER from $g (not needed by hil-boards.json)"; [ $DRY -eq 1 ] || gpasswd -d "$RUSER" "$g" >/dev/null || die "cannot remove $RUSER from $g" ;;
    esac
done
for g in sudo admin wheel root; do
    case " $(id -nG "$RUSER") " in *" $g "*) die "$RUSER is in privileged group $g: fix RUN-2 first" ;; esac
done

# 6. firmware dirs (R8): report only
while IFS=$'\t' read -r _ board _ _ _ _ fw _; do
    if [ -z "$fw" ]; then say "WARNING: $board has no firmware_dir"
    elif ! sudo -n -u "$RUSER" test -r "$fw" -a -x "$fw" 2>/dev/null; then
        say "WARNING: $RUSER cannot read $board's firmware_dir $fw (R8)"
    fi
done <<< "$BOARDS"

# 7. restart the runner service if its listener lacks a required group, between jobs only
UNIT="$(systemctl list-units --all --plain --no-legend 'actions.runner.*.service' 2>/dev/null | awk 'NR==1{print $1}')"
listener_pid() {
    local pid comm
    for pid in $(pgrep -u "$RUSER" -f 'bin[^/ ]*/Runner\.Listener' 2>/dev/null); do
        comm="$(cat /proc/"$pid"/comm 2>/dev/null)" || continue
        case "$comm" in Runner.Listen*) echo "$pid"; return 0 ;; esac
    done
    return 1
}
job_running() {
    local pid comm
    for pid in $(pgrep -u "$RUSER" -f 'bin[^/ ]*/Runner\.Worker' 2>/dev/null); do
        comm="$(cat /proc/"$pid"/comm 2>/dev/null)" || continue
        case "$comm" in Runner.Worker*) return 0 ;; esac
    done
    return 1
}
if [ -z "$UNIT" ]; then
    say "WARNING: no actions.runner.* service; nothing to restart"
elif PID="$(listener_pid)"; then
    GIDS=" $(awk '/^Groups:/{for(i=2;i<=NF;i++)printf "%s ",$i}' "/proc/$PID/status") "
    MISSING=""
    for g in $REQUIRED_GROUPS; do
        gid="$(getent group "$g" | cut -d: -f3)"
        case "$GIDS" in *" $gid "*) ;; *) MISSING="$MISSING $g" ;; esac
    done
    if [ -z "$MISSING" ]; then
        say "service $UNIT already has the groups: no restart"
    elif job_running; then
        say "NOTE: $UNIT lacks$MISSING but a job is running: not restarting. Re-run this installer after the job."
    else
        act "restart $UNIT (listener lacks$MISSING)"
        if [ $DRY -eq 0 ]; then
            job_running && { say "NOTE: a job started; not restarting. Re-run later."; exit 0; }
            systemctl restart "$UNIT" || die "restart of $UNIT failed"
        fi
    fi
else
    say "WARNING: $UNIT has no running Runner.Listener; it will get the groups when it starts"
fi

say "done$([ $DRY -eq 1 ] && echo ' (dry run: nothing written)')"
