#!/bin/bash
# RUN-2 installer: GitHub Actions self-hosted runner as a persistent systemd service,
# running as the unprivileged user "runner" (no sudo), restarted on any crash.
#
# First install (token from repo Settings > Actions > Runners > New self-hosted runner):
#   read -rs RUNNER_REG_TOKEN && export RUNNER_REG_TOKEN
#   sudo --preserve-env=RUNNER_REG_TOKEN hil/setup/install-runner-service.sh
#   unset RUNNER_REG_TOKEN
# (The token may also be given as the first argument, but then it is visible in `ps`.)
#
# Re-running on a configured Pi needs no token, exits 0, does not restart the service
# and does not re-register the runner. The token is never written anywhere: it reaches
# config.sh (run as "runner") through a pipe and the ACTIONS_RUNNER_INPUT_TOKEN variable.
#
# Environment:
#   RUNNER_REG_TOKEN  registration token (only needed until the runner is registered)
#   HIL_RUNNER_REPO   owner/name of the repository (default brentru/Adafruit_Wippersnapper_Arduino)
#   HIL_CREDS_SRC     creds.env to give the runner (default: ~/.config/hil/creds.env of the
#                     user who ran sudo)
#
# Also sets up what the HIL jobs need in the runner's own home (jobs run with ~ = /home/runner):
#   - ~/.config/hil/creds.env: copied from HIL_CREDS_SRC, re-copied whenever the source changes
#   - ~/ProtoMQ: adafruit/ProtoMQ on hil-work, npm installed, protos imported, web built.
#     Only created if missing; build-hil.yml resets it to hil-work and re-imports the protos
#     before every run.
#
# Out of scope (RUN-3): dialout/gpio/plugdev groups, udev rules.

set -euo pipefail
export LC_ALL=C
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
umask 022

REPO="${HIL_RUNNER_REPO:-brentru/Adafruit_Wippersnapper_Arduino}"
REPO_URL="https://github.com/$REPO"
RUNNER_NAME="ws-hil-01"
RUNNER_LABEL="ws-hil-01"
RUSER="runner"
RHOME="/home/runner"
RDIR="$RHOME/actions-runner"
WORK="_work"
DEPS_MARKER="$RHOME/.run2-deps-installed"
NEEDRESTART_CONF="/etc/needrestart/conf.d/actions_runner_services.conf"
LISTEN_RE="Listening for Jobs"
CREDS_DST="$RHOME/.config/hil/creds.env"
PMQ_DIR="$RHOME/ProtoMQ"
PMQ_URL="https://github.com/adafruit/ProtoMQ.git"
PMQ_BRANCH="hil-work"
PROTO_DIR="$RHOME/Wippersnapper_Protobuf"
PROTO_URL="https://github.com/adafruit/Wippersnapper_Protobuf.git"
PROTO_BRANCH="api-v2"

# Take the token, then remove it from the environment and the positional parameters.
TOKEN="${1:-${RUNNER_REG_TOKEN:-}}"
unset RUNNER_REG_TOKEN ACTIONS_RUNNER_INPUT_TOKEN RUNNER_ALLOW_RUNASROOT
set --

log()  { echo "[run2] $*"; }
die()  { echo "[run2] ERROR: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "must run as root (sudo)"

job_running() {
    local pid comm
    for pid in $(pgrep -f 'bin[^/ ]*/Runner\.Worker' 2>/dev/null || true); do
        comm="$(cat /proc/"$pid"/comm 2>/dev/null)" || continue
        case "$comm" in Runner.Worker*) return 0 ;; esac
    done
    return 1
}

runner_field() {
    python3 -I - "$RDIR/.runner" "$1" <<'PY'
import json, sys
v = json.load(open(sys.argv[1], encoding="utf-8-sig")).get(sys.argv[2])
print("" if v is None else v)
PY
}

# ---------- 0. Refuse to coexist with another runner (R8) ----------
for u in $(systemctl list-unit-files 'actions.runner.*' --no-legend 2>/dev/null | awk '{print $1}'); do
    frag="$(systemctl show -p FragmentPath --value "$u")"
    grep -qx "ExecStart=$RDIR/runsvc.sh" "$frag" 2>/dev/null ||
        die "another runner unit exists: $u ($frag). Uninstall it first (ask the bench owner)."
done

# ---------- 1. User (R1, R2) ----------
if ! id "$RUSER" >/dev/null 2>&1; then
    log "creating user $RUSER"
    adduser --disabled-password --comment "GitHub Actions runner" --home "$RHOME" "$RUSER" </dev/null
fi
[ "$(getent passwd "$RUSER" | cut -d: -f6)" = "$RHOME" ] || die "$RUSER home is not $RHOME"
[ "$(id -u "$RUSER")" != 0 ] || die "$RUSER has UID 0"
if [ "$(passwd -S "$RUSER" | awk '{print $2}')" != L ]; then
    log "locking password of $RUSER"; passwd -l "$RUSER" >/dev/null
fi
for g in sudo admin wheel root; do
    case " $(id -nG "$RUSER") " in *" $g "*) die "$RUSER is in group $g; remove it by hand" ;; esac
done
sudo -l -U "$RUSER" 2>&1 | grep -q "is not allowed to run sudo" || die "$RUSER has sudo rights; remove them by hand"

# ---------- 2. Download and unpack the latest runner (R3) ----------
case "$(uname -m)" in
    aarch64|arm64) ARCH=arm64 ;;
    armv7l|armv6l) ARCH=arm ;;
    x86_64) ARCH=x64 ;;
    *) die "unsupported architecture $(uname -m)" ;;
esac

if [ -x "$RDIR/bin/Runner.Listener" ] && [ -f "$RDIR/config.sh" ]; then
    log "runner already installed in $RDIR (auto-update keeps it current)"
else
    [ -e "$RDIR" ] && die "$RDIR exists but is incomplete; inspect and remove it by hand"
    log "finding latest actions/runner release"
    REL="$(curl -fsSL --max-time 30 https://api.github.com/repos/actions/runner/releases/latest)"
    read -r VER SHA < <(printf '%s' "$REL" | python3 -I -c '
import json, re, sys
d = json.load(sys.stdin); arch = sys.argv[1]
ver = d["tag_name"].lstrip("v")
m = re.search(r"<!-- BEGIN SHA linux-%s -->([0-9a-f]{64})<!-- END SHA linux-%s -->" % (arch, arch), d.get("body", ""))
print(ver, m.group(1) if m else "")' "$ARCH")
    [ -n "$VER" ] && [ -n "$SHA" ] || die "could not read version/checksum from release metadata"
    TARBALL="actions-runner-linux-$ARCH-$VER.tar.gz"
    DL="$(mktemp -d /tmp/run2-download.XXXXXX)"
    trap 'rm -rf "$DL"' EXIT
    log "downloading $TARBALL"
    curl -fsSL --max-time 600 -o "$DL/$TARBALL" \
        "https://github.com/actions/runner/releases/download/v$VER/$TARBALL"
    echo "$SHA  $DL/$TARBALL" | sha256sum -c --quiet - || die "checksum mismatch for $TARBALL"
    STAGE="$RHOME/.actions-runner.staging"
    rm -rf "$STAGE"
    runuser -u "$RUSER" -- mkdir "$STAGE"
    runuser -u "$RUSER" -- tar -xzf - -C "$STAGE" < "$DL/$TARBALL"
    mv "$STAGE" "$RDIR"
    rm -rf "$DL"; trap - EXIT
    rm -f "$DEPS_MARKER"
    log "installed runner $VER"
fi

if [ ! -f "$DEPS_MARKER" ]; then
    log "installing runner dependencies (bin/installdependencies.sh)"
    (cd "$RDIR" && ./bin/installdependencies.sh)
    runuser -u "$RUSER" -- touch "$DEPS_MARKER"
fi

# ---------- 3. Register as runner, never as root (R4, R10) ----------
if [ -f "$RDIR/.runner" ]; then
    CUR_NAME="$(runner_field agentName)"; CUR_URL="$(runner_field gitHubUrl)"
    [ "$CUR_NAME" = "$RUNNER_NAME" ] && [ "${CUR_URL%/}" = "$REPO_URL" ] ||
        die "runner is registered as '$CUR_NAME' to '$CUR_URL', expected '$RUNNER_NAME' to '$REPO_URL'. Refusing to re-register; remove the registration by hand."
    log "already registered as $RUNNER_NAME to $REPO_URL"
    [ -z "$TOKEN" ] || log "token not needed; ignored"
else
    [ -n "$TOKEN" ] || die "runner not registered and no token given (RUNNER_REG_TOKEN or first argument)"
    log "registering $RUNNER_NAME to $REPO_URL as $RUSER"
    # The token travels through a pipe into config.sh's environment: not in argv, not on disk.
    printf '%s\n' "$TOKEN" | (cd "$RDIR" && runuser -u "$RUSER" -- env -i \
        HOME="$RHOME" USER="$RUSER" LOGNAME="$RUSER" SHELL=/bin/bash LANG=C.UTF-8 \
        PATH=/usr/local/bin:/usr/bin:/bin \
        bash -c 'IFS= read -r ACTIONS_RUNNER_INPUT_TOKEN; export ACTIONS_RUNNER_INPUT_TOKEN
                 exec ./config.sh --unattended --url "$1" --name "$2" --labels "$3" --work "$4" --replace' \
        _ "$REPO_URL" "$RUNNER_NAME" "$RUNNER_LABEL" "$WORK")
    [ -f "$RDIR/.runner" ] || die "config.sh did not create .runner"
fi
TOKEN=""

# ---------- 3b. HIL job prerequisites in the runner's home ----------
# Run a command as runner, in its home, with a clean environment.
as_runner() {
    (cd "$RHOME" && runuser -u "$RUSER" -- env -i \
        HOME="$RHOME" USER="$RUSER" LOGNAME="$RUSER" SHELL=/bin/bash LANG=C.UTF-8 \
        PATH=/usr/local/bin:/usr/bin:/bin "$@")
}

PREREQ_WARN=0
if [ -n "${HIL_CREDS_SRC:-}" ]; then
    CREDS_SRC="$HIL_CREDS_SRC"
elif [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then
    CREDS_SRC="$(getent passwd "$SUDO_USER" | cut -d: -f6)/.config/hil/creds.env"
else
    CREDS_SRC=""
fi
install -d -m 700 -o "$RUSER" -g "$RUSER" "$RHOME/.config" "$RHOME/.config/hil"
if [ -n "$CREDS_SRC" ] && [ -f "$CREDS_SRC" ]; then
    if ! cmp -s "$CREDS_SRC" "$CREDS_DST"; then
        log "copying $CREDS_SRC to $CREDS_DST"
        install -m 600 -o "$RUSER" -g "$RUSER" "$CREDS_SRC" "$CREDS_DST"
    else
        log "$CREDS_DST is up to date"
    fi
elif [ -f "$CREDS_DST" ]; then
    log "WARNING: no creds source (${CREDS_SRC:-set HIL_CREDS_SRC}); keeping existing $CREDS_DST"
else
    log "WARNING: no creds source (${CREDS_SRC:-set HIL_CREDS_SRC}) and no $CREDS_DST; HIL tests that need credentials will fail"
    PREREQ_WARN=1
fi
[ ! -f "$CREDS_DST" ] || { chown "$RUSER:$RUSER" "$CREDS_DST"; chmod 600 "$CREDS_DST"; }

if [ -d "$PMQ_DIR/.git" ]; then
    log "ProtoMQ already in $PMQ_DIR (build-hil.yml keeps it on $PMQ_BRANCH)"
elif ! command -v npm >/dev/null 2>&1; then
    log "WARNING: npm not found; install Node.js 18+ (hil/INSTALL.md step 1) and re-run to set up ProtoMQ"
    PREREQ_WARN=1
else
    [ -e "$PMQ_DIR" ] && die "$PMQ_DIR exists but is not a git checkout; inspect and remove it by hand"
    if [ ! -d "$PROTO_DIR/.git" ]; then
        log "cloning Wippersnapper_Protobuf ($PROTO_BRANCH) for ProtoMQ's first proto import"
        as_runner git clone --quiet --depth 1 --branch "$PROTO_BRANCH" "$PROTO_URL" "$PROTO_DIR"
    fi
    log "setting up ProtoMQ ($PMQ_BRANCH) in $PMQ_DIR"
    STAGE="$RHOME/.ProtoMQ.staging"
    rm -rf "$STAGE"
    as_runner git clone --quiet --branch "$PMQ_BRANCH" "$PMQ_URL" "$STAGE"
    printf '%s\n' '{ "protobufSource": "../Wippersnapper_Protobuf/proto" }' |
        as_runner tee "$STAGE/.env.json" >/dev/null
    # .env.json's path is relative to the checkout, so import from the final location.
    mv "$STAGE" "$PMQ_DIR"
    as_runner bash -c 'cd ~/ProtoMQ && npm install --no-audit --no-fund --loglevel=error &&
                       npm run --silent import-protos && npm run --silent build-web' ||
        { rm -rf "$PMQ_DIR"; die "ProtoMQ setup failed; removed $PMQ_DIR so a re-run starts clean"; }
    log "ProtoMQ ready: $(as_runner git -C "$PMQ_DIR" log -1 --format='%h %s')"
fi

# ---------- 4. systemd service (R5) ----------
UNIT="$(cat "$RDIR/.service" 2>/dev/null || true)"
if [ -z "$UNIT" ] || [ ! -f "/etc/systemd/system/$UNIT" ]; then
    log "installing service with svc.sh install $RUSER"
    (cd "$RDIR" && ./svc.sh install "$RUSER")
    UNIT="$(cat "$RDIR/.service")"
fi
[[ "$UNIT" =~ ^actions\.runner\..+\.service$ ]] || die "unexpected unit name '$UNIT'"
[ "$(systemctl show "$UNIT" -p User --value)" = "$RUSER" ] || die "$UNIT does not run as $RUSER"

# Everything in the install dir belongs to runner, so auto-update can replace it (R3).
find "$RDIR" ! -user "$RUSER" -exec chown -h "$RUSER:$RUSER" {} +

# ---------- 5. Drop-in (R6, R11) ----------
UNIT_CHANGED=0
DROPIN_DIR="/etc/systemd/system/$UNIT.d"
DROPIN_WANT="# Managed by hil/setup/install-runner-service.sh (RUN-2). Do not edit the generated unit.
[Unit]
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
Restart=always
RestartSec=10
NoNewPrivileges=yes
# The generated unit uses KillMode=process: if the main process dies, the old
# listener survives and the restart starts a second one. Kill the whole cgroup.
KillMode=control-group"
if [ "$(cat "$DROPIN_DIR/hil.conf" 2>/dev/null || true)" != "$DROPIN_WANT" ]; then
    log "writing $DROPIN_DIR/hil.conf"
    install -d -m 755 "$DROPIN_DIR"
    printf '%s\n' "$DROPIN_WANT" > "$DROPIN_DIR/hil.conf.tmp"
    mv "$DROPIN_DIR/hil.conf.tmp" "$DROPIN_DIR/hil.conf"
    UNIT_CHANGED=1
fi

if systemctl is-active --quiet NetworkManager.service; then WAIT_SVC=NetworkManager-wait-online.service
elif systemctl is-active --quiet systemd-networkd.service; then WAIT_SVC=systemd-networkd-wait-online.service
else die "neither NetworkManager nor systemd-networkd is active; cannot pick a wait-online service"; fi
if [ "$(systemctl is-enabled "$WAIT_SVC" 2>/dev/null || true)" != enabled ]; then
    log "enabling $WAIT_SVC"; systemctl enable "$WAIT_SVC"
fi

# ---------- 6. needrestart (R7) ----------
if [ -d /etc/needrestart ]; then
    NR_WANT='$nrconf{override_rc}{qr(^actions\.runner\..+\.service$)} = 0;'
    if [ "$(cat "$NEEDRESTART_CONF" 2>/dev/null || true)" != "$NR_WANT" ]; then
        log "writing $NEEDRESTART_CONF"
        install -d -m 755 /etc/needrestart/conf.d
        printf '%s\n' "$NR_WANT" > "$NEEDRESTART_CONF"
    fi
fi

# ---------- 7. Enable and start ----------
[ $UNIT_CHANGED -eq 1 ] && systemctl daemon-reload
if [ "$(systemctl is-enabled "$UNIT" 2>/dev/null || true)" != enabled ]; then
    log "enabling $UNIT"; systemctl enable "$UNIT"
fi

STARTED=0
if ! systemctl is-active --quiet "$UNIT"; then
    log "starting $UNIT"; systemctl start "$UNIT"; STARTED=1
elif [ $UNIT_CHANGED -eq 1 ]; then
    if job_running; then
        log "WARNING: drop-in changed but a job is running; restart $UNIT after it finishes"
    else
        log "drop-in changed; restarting $UNIT"; systemctl restart "$UNIT"; STARTED=1
    fi
fi

if [ $STARTED -eq 1 ]; then
    INV="$(systemctl show "$UNIT" -p InvocationID --value)"
    for _ in $(seq 30); do
        journalctl -q "_SYSTEMD_INVOCATION_ID=$INV" -o cat --no-pager | grep -q "$LISTEN_RE" && break
        sleep 2
    done
    journalctl -q "_SYSTEMD_INVOCATION_ID=$INV" -o cat --no-pager | grep -q "$LISTEN_RE" ||
        die "$UNIT started but did not report '$LISTEN_RE' within 60 s (see journalctl -u $UNIT)"
    log "$UNIT is listening for jobs"
fi
[ $PREREQ_WARN -eq 0 ] || log "WARNING: HIL job prerequisites incomplete (see warnings above)"
log "done: $UNIT"
