#!/bin/bash
# RUN-6 acceptance test: the GitHub Actions runner can update itself, unattended.
#
# Usage:
#   sudo hil/setup/test-runner-autoupdate.sh [--service-test PATH] [--service-installer PATH]
#
#   --service-test PATH       RUN-2 acceptance test (default: test-runner-service.sh next to this script)
#   --service-installer PATH  RUN-2 installer (default: install-runner-service.sh next to this script)
#
# Optional, for RUN-2's T12 inside T7: pass HIL_GH_READ_TOKEN through sudo
# (sudo --preserve-env=HIL_GH_READ_TOKEN ...). It is handed to the RUN-2 test only.
#
# Read-only, except T3.2's temporary files (created and removed as runner). Never runs anything
# in the install directory as root. Never stops or restarts the service.
#
# Output: one "PASS|FAIL|SKIP <id> <description>" line per check, then
#   RESULT: PASS (exit 0) | RESULT: FAIL (exit 1) | RESULT: INCOMPLETE (exit 2, no failures but skips)
# Exit 3 on usage errors.

export LC_ALL=C
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUSER="runner"
RDIR="/home/runner/actions-runner"
MIN_FREE=$((1024*1024*1024))   # 1 GiB
GRACE_DAYS=14
RELEASE_API="https://api.github.com/repos/actions/runner/releases/latest"
HERE="$(cd "$(dirname "$(readlink -f -- "$0")")" && pwd)"
RUN2_TEST="$HERE/test-runner-service.sh"
RUN2_INSTALLER="$HERE/install-runner-service.sh"

usage() { echo "usage: sudo $0 [--service-test PATH] [--service-installer PATH]" >&2; exit 3; }
while [ $# -gt 0 ]; do
    case "$1" in
        --service-test) [ $# -ge 2 ] || usage; RUN2_TEST="$2"; shift ;;
        --service-installer) [ $# -ge 2 ] || usage; RUN2_INSTALLER="$2"; shift ;;
        -h|--help) usage ;;
        *) echo "unknown argument: $1" >&2; usage ;;
    esac
    shift
done
[ "$(id -u)" -eq 0 ] || { echo "must run as root (sudo)" >&2; exit 3; }
id "$RUSER" >/dev/null 2>&1 || { echo "no user $RUSER" >&2; exit 3; }

# Keep the RUN-2 token out of every child except the RUN-2 test.
GH_READ_TOKEN="${HIL_GH_READ_TOKEN:-}"
unset HIL_GH_READ_TOKEN

N_PASS=0; N_FAIL=0; N_SKIP=0
pass() { echo "PASS $1 $2${3:+ -- $3}"; N_PASS=$((N_PASS+1)); }
fail() { echo "FAIL $1 $2${3:+ -- $3}"; N_FAIL=$((N_FAIL+1)); }
skip() { echo "SKIP $1 $2${3:+ -- $3}"; N_SKIP=$((N_SKIP+1)); }
DETAIL=""
check() { # check <id> <desc> <command...>; the command may set DETAIL
    local id="$1" desc="$2"; shift 2
    DETAIL=""
    if "$@"; then pass "$id" "$desc" "$DETAIL"; else fail "$id" "$desc" "$DETAIL"; fi
}

TMP="$(mktemp -d /tmp/test-runner-autoupdate.XXXXXX)"; chmod 755 "$TMP"
RUNNER_TMPS=()
cleanup() {
    local f; for f in "${RUNNER_TMPS[@]}"; do [ -n "$f" ] && sudo -u "$RUSER" rm -f -- "$f" 2>/dev/null; done
    rm -rf "$TMP"
}
trap cleanup EXIT

# Run as runner from a directory it can read (sudo keeps the caller's cwd).
runas() { ( cd "$TMP" && sudo -u "$RUSER" -H -- "$@" ); }

UNIT="$(systemctl list-units --all --plain --no-legend 'actions.runner.*.service' 2>/dev/null | awk 'NR==1{print $1}')"
prop() { systemctl show "$UNIT" -p "$1" --value 2>/dev/null; }

# Latest actions/runner release, fetched once as runner: tag, published_at, asset URL for this arch.
case "$(uname -m)" in
    aarch64|arm64) ARCH=arm64 ;;
    x86_64) ARCH=x64 ;;
    armv7l|armv6l) ARCH=arm ;;
    *) ARCH="unknown-$(uname -m)" ;;
esac
REL_JSON="$TMP/release.json"
REL_ERR=""
if ! runas curl -fsS --max-time 30 -H 'Accept: application/vnd.github+json' "$RELEASE_API" > "$REL_JSON" 2> "$TMP/release.err"; then
    REL_ERR="GitHub API: $(tail -1 "$TMP/release.err")"
fi
read -r LATEST_TAG LATEST_DATE ASSET_URL < <(python3 -I - "$REL_JSON" "$ARCH" <<'PY' 2>/dev/null
import json, re, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
arch = sys.argv[2]
url = next((a["browser_download_url"] for a in d.get("assets", [])
            if re.fullmatch(rf"actions-runner-linux-{re.escape(arch)}-[0-9.]+\.tar\.gz", a.get("name", ""))), "")
print(d.get("tag_name", ""), d.get("published_at", ""), url or "-")
PY
)
LATEST="${LATEST_TAG#v}"
[ -z "$REL_ERR" ] && [ -z "$LATEST" ] && REL_ERR="could not parse the latest release"

# ---------- T1 auto-update on ----------

t1() {
    [ -r "$RDIR/.runner" ] || { DETAIL="$RDIR/.runner missing"; return 1; }
    local out
    out="$(python3 -I - "$RDIR/.runner" <<'PY' 2>&1
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8-sig"))
def walk(o, path=""):
    if isinstance(o, dict):
        for k, v in o.items():
            p = f"{path}.{k}" if path else k
            if "disableupdate" in k.lower() and (v is True or str(v).lower() == "true"):
                print(p)
            walk(v, p)
    elif isinstance(o, list):
        for i, v in enumerate(o):
            walk(v, f"{path}[{i}]")
walk(d)
PY
)" || { DETAIL="cannot parse .runner: $(echo "$out" | tail -1)"; return 1; }
    [ -z "$out" ] || { DETAIL="auto-update disabled: $(echo $out) is true (re-registration needed; ask the human)"; return 1; }
}
check T1 "auto-update on (no *disableupdate* key true in .runner)" t1

# ---------- T2 ownership ----------

t2() {
    [ -d "$RDIR" ] || { DETAIL="$RDIR missing"; return 1; }
    local bad n
    bad="$(find "$RDIR" ! -user "$RUSER" 2>&1)"
    [ -z "$bad" ] && return 0
    n="$(printf '%s\n' "$bad" | wc -l)"
    DETAIL="$n path(s) not owned by $RUSER: $(printf '%s\n' "$bad" | head -5 | tr '\n' ' ')"
    return 1
}
check T2 "everything under $RDIR owned by $RUSER" t2

# ---------- T3 writable for the service ----------

# covers <entry> : the sandbox path entry (may start with - or +) is the install dir, an
# ancestor of it, or inside it (a read-only bin/ breaks the update just as well)
covers() {
    local e="${1#[-+]}"; e="${e#[-+]}"; e="${e%/}"; [ -n "$e" ] || e="/"
    case "$RDIR/" in "$e"/*|"$e/") return 0 ;; esac
    [ "$e" = "/" ] && return 0
    case "$e/" in "$RDIR"/*) return 0 ;; esac
    return 1
}
t3_1() {
    [ -n "$UNIT" ] || { DETAIL="no actions.runner.* unit"; return 1; }
    local ph ps rw e bad=""
    ph="$(prop ProtectHome)"; ps="$(prop ProtectSystem)"; rw="$(prop ReadWritePaths)"
    [ "$ph" = "no" ] || bad="$bad ProtectHome=$ph;"
    if [ "$ps" = "strict" ]; then
        local ok=0; for e in $rw; do e="${e#[-+]}"; case "$RDIR/" in "${e%/}"/*) ok=1 ;; esac; done
        [ $ok -eq 1 ] || bad="$bad ProtectSystem=strict without ReadWritePaths covering $RDIR;"
    fi
    for e in $(prop ReadOnlyPaths); do covers "$e" && bad="$bad ReadOnlyPaths=$e;"; done
    for e in $(prop InaccessiblePaths); do covers "$e" && bad="$bad InaccessiblePaths=$e;"; done
    [ -z "$bad" ] || { DETAIL="$bad"; return 1; }
    DETAIL="ProtectHome=$ph ProtectSystem=$ps ReadWritePaths='${rw}' ReadOnlyPaths='$(prop ReadOnlyPaths)' InaccessiblePaths='$(prop InaccessiblePaths)'"
}
check T3.1 "service sandboxing leaves $RDIR writable" t3_1

t3_2() {
    local d f bad=""
    for d in "$RDIR" "$RDIR/bin/"; do
        f="$(runas mktemp -p "$d" .autoupdate-write-test.XXXXXX 2>&1)" || { bad="$bad create in $d failed ($f);"; continue; }
        RUNNER_TMPS+=("$f")
        runas rm -f -- "$f" || bad="$bad delete $f failed;"
    done
    [ -z "$bad" ] || { DETAIL="$bad"; return 1; }
}
check T3.2 "as $RUSER, create and delete a file in $RDIR and $RDIR/bin" t3_2

# ---------- T4 disk space ----------

t4() {
    local avail old
    avail="$(df -B1 --output=avail "$RDIR" 2>/dev/null | tail -1 | tr -d ' ')"
    [[ "$avail" =~ ^[0-9]+$ ]] || { DETAIL="df failed"; return 1; }
    old="$(find "$RDIR" -maxdepth 1 \( -name 'bin.*' -o -name 'externals.*' \) -printf '%f ' 2>/dev/null)"
    DETAIL="$((avail/1024/1024)) MiB free; old version dirs: ${old:-none}"
    [ "$avail" -ge "$MIN_FREE" ]
}
check T4 "at least 1 GiB free on $RDIR's filesystem" t4

# ---------- T5 download reachable ----------

if [ -n "$REL_ERR" ]; then
    skip T5 "latest release asset for linux-$ARCH reachable as $RUSER" "$REL_ERR"
else
    t5() {
        [ "$ASSET_URL" != "-" ] || { DETAIL="release $LATEST_TAG has no actions-runner-linux-$ARCH asset"; return 1; }
        local code
        code="$(runas curl -sS -o /dev/null -w '%{http_code}' -L -I --max-time 30 "$ASSET_URL" 2>&1)"
        if [ "$code" != 200 ]; then   # some CDNs refuse HEAD: try a 1-byte ranged GET
            code="$(runas curl -sS -o /dev/null -w '%{http_code}' -L -r 0-0 --max-time 30 "$ASSET_URL" 2>&1)"
            [ "$code" = 206 ] && code=200
        fi
        DETAIL="$ASSET_URL -> HTTP $code"
        [ "$code" = 200 ]
    }
    check T5 "latest release asset for linux-$ARCH reachable as $RUSER" t5
fi

# ---------- T6 version current ----------

INSTALLED="$(runas "$RDIR/bin/Runner.Listener" --version 2>/dev/null | tail -1 | tr -d '[:space:]')"
if [ -n "$REL_ERR" ]; then
    skip T6 "installed version current" "installed ${INSTALLED:-?}; latest unknown: $REL_ERR"
else
    t6() {
        local age_days
        age_days=$(( ( $(date +%s) - $(date -d "$LATEST_DATE" +%s) ) / 86400 ))
        DETAIL="installed ${INSTALLED:-?}, latest $LATEST published $LATEST_DATE ($age_days days ago)"
        [ -n "$INSTALLED" ] || { DETAIL="$DETAIL; Runner.Listener --version failed"; return 1; }
        [ "$INSTALLED" = "$LATEST" ] && return 0
        [ "$age_days" -lt "$GRACE_DAYS" ] && { DETAIL="$DETAIL; within the ${GRACE_DAYS}-day grace"; return 0; }
        DETAIL="$DETAIL; behind for ${GRACE_DAYS}+ days: self-update is not working"
        return 1
    }
    check T6 "installed version current (or latest < $GRACE_DAYS days old)" t6
fi

# ---------- T7 RUN-2 intact ----------

if [ -x "$RUN2_TEST" ] && [ -x "$RUN2_INSTALLER" ]; then
    RUN2_LOG="$TMP/run2.log"
    if [ -n "$GH_READ_TOKEN" ]; then
        HIL_GH_READ_TOKEN="$GH_READ_TOKEN" "$RUN2_TEST" --no-disrupt "$RUN2_INSTALLER" > "$RUN2_LOG" 2>&1; RC=$?
    else
        "$RUN2_TEST" --no-disrupt "$RUN2_INSTALLER" > "$RUN2_LOG" 2>&1; RC=$?
    fi
    case "$RC" in
        0) pass T7 "RUN-2 acceptance test passes with --no-disrupt" ;;
        2) skip T7 "RUN-2 acceptance test passes with --no-disrupt" "RUN-2 result INCOMPLETE: $(grep '^SKIP' "$RUN2_LOG" | grep -v requested | cut -d' ' -f2 | tr '\n' ' ')" ;;
        *) fail T7 "RUN-2 acceptance test passes with --no-disrupt" "exit $RC: $(grep '^FAIL' "$RUN2_LOG" | cut -d' ' -f2 | tr '\n' ' ')" ;;
    esac
else
    fail T7 "RUN-2 acceptance test passes with --no-disrupt" "$RUN2_TEST or $RUN2_INSTALLER not executable"
fi

# ---------- result ----------

echo "# $N_PASS passed, $N_FAIL failed, $N_SKIP skipped"
if [ $N_FAIL -gt 0 ]; then echo "RESULT: FAIL"; exit 1
elif [ $N_SKIP -gt 0 ]; then echo "RESULT: INCOMPLETE"; exit 2
else echo "RESULT: PASS"; exit 0; fi
