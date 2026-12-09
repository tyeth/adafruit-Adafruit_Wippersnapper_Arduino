#!/bin/bash
# RUN-2 acceptance test: GitHub Actions runner as a persistent, unprivileged systemd service.
#
# Usage:
#   sudo hil/setup/test-runner-service.sh [--no-disrupt] [--after-reboot] <installer-path>
#
#   --no-disrupt    skip T10 (crash/stop tests that kill and restart the runner)
#   --after-reboot  run T11 (runner was listening < 300 s after this boot)
#
# Optional T12 (GitHub API view): export HIL_GH_READ_TOKEN (fine-grained token with
# Administration: read on the repo) and pass it through sudo without it hitting history:
#   read -rs HIL_GH_READ_TOKEN && export HIL_GH_READ_TOKEN
#   sudo --preserve-env=HIL_GH_READ_TOKEN hil/setup/test-runner-service.sh <installer>
# The token is sent to curl on stdin, never on a command line, and never printed.
#
# Output: one "PASS|FAIL|SKIP <id> <description>" line per check, then
#   RESULT: PASS (exit 0) | RESULT: FAIL (exit 1) | RESULT: INCOMPLETE (exit 2, no failures but skips)
# Skips requested by a flag (T10 with --no-disrupt, T11 without --after-reboot) print SKIP but
# do not make the result INCOMPLETE. Skips caused by conditions (job running, no T12 token,
# no runner unit) do.
# Exit 3 on usage errors.

export LC_ALL=C
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Repository the runner serves. Override with HIL_RUNNER_REPO=owner/name (same variable as the installer).
REPO="${HIL_RUNNER_REPO:-brentru/Adafruit_Wippersnapper_Arduino}"
REPO_URL="https://github.com/$REPO"
REPO_API="repos/$REPO"
RUNNER_NAME="ws-hil-01"
RUNNER_LABEL="ws-hil-01"
RUSER="runner"
RHOME="/home/runner"
RDIR="/home/runner/actions-runner"
WORK="_work"
LISTEN_RE="Listening for Jobs"

NO_DISRUPT=0
AFTER_REBOOT=0
INSTALLER=""

usage() { echo "usage: sudo $0 [--no-disrupt] [--after-reboot] <installer-path>" >&2; exit 3; }
while [ $# -gt 0 ]; do
    case "$1" in
        --no-disrupt) NO_DISRUPT=1 ;;
        --after-reboot) AFTER_REBOOT=1 ;;
        -h|--help) usage ;;
        -*) echo "unknown option: $1" >&2; usage ;;
        *) [ -n "$INSTALLER" ] && usage; INSTALLER="$1" ;;
    esac
    shift
done
[ -n "$INSTALLER" ] || usage
[ "$(id -u)" -eq 0 ] || { echo "must run as root (sudo)" >&2; exit 3; }
INSTALLER="$(readlink -f -- "$INSTALLER")"

# Keep the T12 token in a non-exported variable and drop it from the environment,
# so no child process (the installer in T9, systemctl, ...) ever inherits it.
GH_READ_TOKEN="${HIL_GH_READ_TOKEN:-}"
unset HIL_GH_READ_TOKEN

N_PASS=0; N_FAIL=0; N_SKIP=0; N_SKIP_REQ=0
pass() { echo "PASS $1 $2"; N_PASS=$((N_PASS+1)); }
fail() { echo "FAIL $1 $2${3:+ -- $3}"; N_FAIL=$((N_FAIL+1)); }
skip() { echo "SKIP $1 $2${3:+ -- $3}"; N_SKIP=$((N_SKIP+1)); }
skip_req() { echo "SKIP $1 $2 -- $3 (requested)"; N_SKIP_REQ=$((N_SKIP_REQ+1)); }
check() { # check <id> <desc> <detail-if-fail> <command...>
    local id="$1" desc="$2" detail="$3"; shift 3
    if "$@"; then pass "$id" "$desc"; else fail "$id" "$desc" "$detail"; fi
}

# ---------- helpers ----------

# Field from .runner (JSON, may have a UTF-8 BOM). Prints value or nothing.
runner_field() {
    python3 -I - "$RDIR/.runner" "$1" <<'PY' 2>/dev/null
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8-sig"))
v = d.get(sys.argv[2])
if v is not None:
    print(v)
PY
}

# PIDs of real Runner.Listener processes (cmdline contains bin/Runner.Listener and the
# process itself is the Listener binary, so shells mentioning the string don't count).
listener_pids() {
    local pid comm
    for pid in $(pgrep -f 'bin[^/ ]*/Runner\.Listener' 2>/dev/null); do
        comm="$(cat /proc/"$pid"/comm 2>/dev/null)" || continue
        case "$comm" in Runner.Listen*) echo "$pid" ;; esac
    done
}
listener_count() { listener_pids | grep -c . ; }

job_running() { # Runner.Worker may run from bin/ or a versioned bin.X.Y.Z/ directory
    local pid comm
    for pid in $(pgrep -f 'bin[^/ ]*/Runner\.Worker' 2>/dev/null); do
        comm="$(cat /proc/"$pid"/comm 2>/dev/null)" || continue
        case "$comm" in Runner.Worker*) return 0 ;; esac
    done
    return 1
}

journal_cursor() { journalctl -q -n 1 -o export --no-pager 2>/dev/null | sed -n 's/^__CURSOR=//p' | head -1; }

# listening_since_cursor <cursor>: "Listening for Jobs" logged by the unit after the cursor
listening_since_cursor() {
    journalctl -q -u "$UNIT" --after-cursor="$1" -o cat --no-pager 2>/dev/null | grep -q "$LISTEN_RE"
}

# listening_this_invocation: "Listening for Jobs" logged since the unit last became active
listening_this_invocation() {
    local inv
    inv="$(systemctl show "$UNIT" -p InvocationID --value 2>/dev/null)"
    [ -n "$inv" ] || return 1
    journalctl -q "_SYSTEMD_INVOCATION_ID=$inv" -o cat --no-pager 2>/dev/null | grep -q "$LISTEN_RE"
}

# wait_for <seconds> <command...>: poll every 2 s until command succeeds
wait_for() {
    local deadline=$(( $(date +%s) + $1 )); shift
    while :; do
        "$@" && return 0
        [ "$(date +%s)" -ge "$deadline" ] && return 1
        sleep 2
    done
}

prop() { systemctl show "$UNIT" -p "$1" --value 2>/dev/null; }
main_pid() { prop MainPID; }
has_word() { case " $1 " in *" $2 "*) return 0 ;; esac; return 1; }

one_listener_as_runner() {
    local pids n owner
    pids="$(listener_pids)"; n="$(printf '%s\n' "$pids" | grep -c .)"
    [ "$n" -eq 1 ] || { DETAIL="found $n listener(s)"; return 1; }
    owner="$(ps -o user= -p "$pids" | tr -d ' ')"
    [ "$owner" = "$RUSER" ] || { DETAIL="listener $pids owned by '$owner'"; return 1; }
    return 0
}

in_unit_cgroup() { # pid
    local cg; cg="$(prop ControlGroup)"
    [ -n "$cg" ] && grep -qx "0::$cg" /proc/"$1"/cgroup 2>/dev/null
}

# ---------- T1 user ----------
echo "# RUN-2 acceptance test  $(date -Is)  host=$(hostname)  installer=$INSTALLER"
echo "# flags: no-disrupt=$NO_DISRUPT after-reboot=$AFTER_REBOOT"

USER_OK=0; id "$RUSER" >/dev/null 2>&1 && USER_OK=1
check T1.1 "runner user exists" "id $RUSER failed" [ $USER_OK -eq 1 ]
HOME_FIELD="$(getent passwd "$RUSER" | cut -d: -f6)"
check T1.2 "home is $RHOME" "home is '$HOME_FIELD'" [ "$HOME_FIELD" = "$RHOME" ]
RUID="$(id -u "$RUSER" 2>/dev/null)"
check T1.3 "runner UID is not 0" "uid='$RUID'" bash -c '[ -n "$1" ] && [ "$1" != 0 ]' _ "$RUID"
PWSTAT="$(passwd -S "$RUSER" 2>/dev/null | awk '{print $2}')"
check T1.4 "password login locked" "passwd -S status '$PWSTAT'" [ "$PWSTAT" = "L" ]

# ---------- T2 no root ----------
GROUPS_R="$(id -nG "$RUSER" 2>/dev/null)"
t2_1() { [ $USER_OK -eq 1 ] || return 1; local g; for g in sudo admin wheel root; do has_word "$GROUPS_R" "$g" && return 1; done; return 0; }
check T2.1 "not in sudo/admin/wheel/root" "groups: $GROUPS_R" t2_1
SUDO_L="$(sudo -l -U "$RUSER" 2>&1)"
check T2.2 "no sudo rights" "$(printf '%s' "$SUDO_L" | head -1)" \
    bash -c '[ "$1" -eq 1 ] && grep -q "is not allowed to run sudo" <<<"$2"' _ "$USER_OK" "$SUDO_L"

# ---------- T3 install ----------
check T3.1 "config.sh and bin/Runner.Listener installed" "missing in $RDIR" \
    bash -c '[ -f "$1/config.sh" ] && [ -x "$1/bin/Runner.Listener" ]' _ "$RDIR"
NOT_OWNED="$( [ -d "$RDIR" ] && find "$RDIR" ! -user "$RUSER" -print 2>/dev/null | head -5)"
check T3.2 "every file owned by runner" "${NOT_OWNED:-install dir missing}" \
    bash -c '[ -d "$1" ] && [ -z "$2" ]' _ "$RDIR" "$NOT_OWNED"

# ---------- T4 registration ----------
NAME="$(runner_field agentName)"
check T4.1 "registered name $RUNNER_NAME" "agentName='$NAME'" [ "$NAME" = "$RUNNER_NAME" ]
GHURL="$(runner_field gitHubUrl)"
check T4.2 "registered to $REPO_URL" "gitHubUrl='$GHURL'" [ "${GHURL%/}" = "$REPO_URL" ]
t4_3() {
    [ -f "$RDIR/.runner" ] || return 1
    python3 -I - "$RDIR/.runner" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8-sig"))
bad = [k for k, v in d.items() if "ephemeral" in k.lower() and (v is True or str(v).lower() == "true")]
sys.exit(1 if bad else 0)
PY
}
check T4.3 "not ephemeral" ".runner missing or an ephemeral key is true" t4_3
WF="$(runner_field workFolder)"
check T4.4 "work folder $WORK" "workFolder='$WF'" [ "$WF" = "$WORK" ]

# ---------- T5 service ----------
UNIT="$(tr -d '\r\n\357\273\277' < "$RDIR/.service" 2>/dev/null)"
UNIT_OK=0; [[ "$UNIT" =~ ^actions\.runner\..+\.service$ ]] && UNIT_OK=1
check T5.1 "unit name ($UNIT)" ".service missing or bad: '$UNIT'" [ $UNIT_OK -eq 1 ]
[ $UNIT_OK -eq 1 ] || UNIT="actions.runner.MISSING.service"
EN="$(systemctl is-enabled "$UNIT" 2>/dev/null)"
check T5.2 "unit enabled" "is-enabled: $EN" [ "$EN" = enabled ]
AC="$(systemctl is-active "$UNIT" 2>/dev/null)"
check T5.3 "unit active" "is-active: $AC" [ "$AC" = active ]
UU="$(prop User)"
check T5.4 "unit runs as User=$RUSER" "User='$UU'" [ "$UU" = "$RUSER" ]
DETAIL=""
if one_listener_as_runner; then pass T5.5 "exactly one Runner.Listener, owned by runner"
else fail T5.5 "exactly one Runner.Listener, owned by runner" "$DETAIL"; fi
check T5.6 "journal shows '$LISTEN_RE' since unit became active (<=60 s)" "not seen" \
    wait_for 60 listening_this_invocation

# ---------- T6 drop-in ----------
DROPIN="/etc/systemd/system/$UNIT.d/hil.conf"
check T6.1 "drop-in $DROPIN in use" "DropInPaths: $(prop DropInPaths)" has_word "$(prop DropInPaths)" "$DROPIN"
check T6.2 "Restart=always" "Restart=$(prop Restart)" [ "$(prop Restart)" = always ]
check T6.3 "RestartSec=10s" "RestartUSec=$(prop RestartUSec)" [ "$(prop RestartUSec)" = 10s ]
check T6.4 "no start limit" "StartLimitIntervalUSec=$(prop StartLimitIntervalUSec)" [ "$(prop StartLimitIntervalUSec)" = 0 ]
check T6.5 "After= and Wants= network-online.target" "After/Wants missing it" \
    bash -c 'case " $1 " in *" network-online.target "*) ;; *) exit 1;; esac; case " $2 " in *" network-online.target "*) ;; *) exit 1;; esac' _ "$(prop After)" "$(prop Wants)"
check T6.6 "NoNewPrivileges=yes" "NoNewPrivileges=$(prop NoNewPrivileges)" [ "$(prop NoNewPrivileges)" = yes ]
if systemctl is-active --quiet NetworkManager.service; then WAIT_SVC=NetworkManager-wait-online.service
elif systemctl is-active --quiet systemd-networkd.service; then WAIT_SVC=systemd-networkd-wait-online.service
else WAIT_SVC=""; fi
if [ -n "$WAIT_SVC" ]; then
    check T6.7 "$WAIT_SVC enabled" "is-enabled: $(systemctl is-enabled $WAIT_SVC 2>&1)" \
        bash -c '[ "$(systemctl is-enabled "$1" 2>/dev/null)" = enabled ]' _ "$WAIT_SVC"
else
    fail T6.7 "wait-online enabled" "neither NetworkManager nor systemd-networkd is active"
fi

# ---------- T7 needrestart ----------
if [ -e /etc/needrestart ]; then
    check T7 "needrestart leaves actions.runner.* alone" "no rule in /etc/needrestart/conf.d/" \
        bash -c 'grep -lsF "actions\\.runner" /etc/needrestart/conf.d/* >/dev/null'
else
    skip T7 "needrestart leaves actions.runner.* alone" "/etc/needrestart absent"
fi

# ---------- T8 one runner ----------
UNITS="$(systemctl list-unit-files 'actions.runner.*' --no-legend 2>/dev/null | awk '{print $1}')"
NU="$(printf '%s\n' "$UNITS" | grep -c .)"
check T8 "exactly one actions.runner.* unit file" "found $NU: $(echo $UNITS)" [ "$NU" -eq 1 ]

# ---------- T13 HIL job prerequisites in the runner's home ----------
CREDS="$RHOME/.config/hil/creds.env"; PMQ="$RHOME/ProtoMQ"
check T13.1 "$CREDS exists" "missing" [ -f "$CREDS" ]
CST="$(stat -c '%U %a' "$CREDS" 2>/dev/null)"
check T13.2 "creds.env owned by $RUSER, mode 600" "owner/mode '$CST'" [ "$CST" = "$RUSER 600" ]
DST="$(stat -c '%U %a' "$RHOME/.config/hil" 2>/dev/null)"
check T13.3 "~/.config/hil owned by $RUSER, mode 700" "owner/mode '$DST'" [ "$DST" = "$RUSER 700" ]
PBR="$(runuser -u "$RUSER" -- git -C "$PMQ" rev-parse --abbrev-ref HEAD 2>/dev/null)"
check T13.4 "$PMQ is a checkout on hil-work" "branch '${PBR:-no checkout}'" [ "$PBR" = hil-work ]
PMQ_BAD=""
for f in .env.json node_modules protobufs.js; do [ -e "$PMQ/$f" ] || PMQ_BAD="$PMQ_BAD $f"; done
check T13.5 "ProtoMQ has .env.json, node_modules, protobufs.js" "missing:$PMQ_BAD" [ -z "$PMQ_BAD" ]
POWN="$(find "$PMQ" -maxdepth 1 ! -user "$RUSER" 2>/dev/null | head -3)"
check T13.6 "ProtoMQ owned by $RUSER" "${POWN:-dir missing}" bash -c '[ -d "$1" ] && [ -z "$2" ]' _ "$PMQ" "$POWN"

# ---------- T9 installer idempotence ----------
if [ -f "$INSTALLER" ]; then
    PID_BEFORE="$(main_pid)"; MT_BEFORE="$(stat -c %y "$RDIR/.runner" 2>/dev/null)"
    INST_OUT="$(env -u RUNNER_REG_TOKEN -u ACTIONS_RUNNER_INPUT_TOKEN bash "$INSTALLER" </dev/null 2>&1)"; INST_RC=$?
    check T9.1 "installer re-run (no token, stdin /dev/null) exits 0" "exit $INST_RC" [ $INST_RC -eq 0 ]
    [ $INST_RC -eq 0 ] || printf '%s\n' "$INST_OUT" | tail -15 | sed 's/^/     T9.1 output: /'
    PID_AFTER="$(main_pid)"; MT_AFTER="$(stat -c %y "$RDIR/.runner" 2>/dev/null)"
    check T9.2 "re-run did not restart service" "MainPID $PID_BEFORE -> $PID_AFTER" \
        bash -c '[ "$1" != 0 ] && [ -n "$1" ] && [ "$1" = "$2" ]' _ "$PID_BEFORE" "$PID_AFTER"
    check T9.3 "re-run did not re-register" ".runner mtime '$MT_BEFORE' -> '$MT_AFTER'" \
        bash -c '[ -n "$1" ] && [ "$1" = "$2" ]' _ "$MT_BEFORE" "$MT_AFTER"
else
    fail T9.1 "installer re-run" "installer not found: $INSTALLER"
    fail T9.2 "re-run did not restart service" "installer not run"
    fail T9.3 "re-run did not re-register" "installer not run"
fi

# ---------- T10 crash recovery ----------
T10_IDS=("T10.1|listener kill -9: new listener <=60 s, listening <=240 s" \
         "T10.2|main kill -9: restarted, one new listener in cgroup <=90 s, listening <=240 s" \
         "T10.3|stop stays stopped, start listens" "T10.4|still one runner after T10")
skip_t10_from() { # index reason [skip-function]
    local i; for ((i=$1; i<${#T10_IDS[@]}; i++)); do "${3:-skip}" "${T10_IDS[i]%%|*}" "${T10_IDS[i]#*|}" "$2"; done
}

# After a kill -9 the dead listener never closes its session with GitHub, so the new
# listener is refused ("A session for this runner already exists") and retries every
# ~30 s until GitHub expires the stale session. Measured 2026-12-08: 136-174 s.
# So the local recovery (processes) keeps its 60 s / 90 s limit, and reaching
# "Listening for Jobs" gets LISTEN_LIMIT seconds from the kill (approved by the bench owner).
LISTEN_LIMIT=240

# wait_listening <cursor> <t0>: wait until LISTEN_LIMIT s after t0 for "Listening for Jobs"
# after the cursor. Sets LISTEN_AT (seconds after t0) on success. Also used after a failed
# step so the next step does not start against a stale session.
wait_listening() {
    local left=$(( $2 + LISTEN_LIMIT - $(date +%s) ))
    [ $left -lt 0 ] && left=0
    wait_for "$left" listening_since_cursor "$1" || return 1
    LISTEN_AT=$(( $(date +%s) - $2 ))
}

t10_1() {
    local old cur t0 proc_at
    old="$(listener_pids)"
    [ "$(printf '%s\n' "$old" | grep -c .)" -eq 1 ] || { DETAIL="not exactly one listener before kill"; return 1; }
    cur="$(journal_cursor)"; t0=$(date +%s)
    kill -9 "$old"
    proc_ok() { local p; p="$(listener_pids)"
                [ "$(printf '%s\n' "$p" | grep -c .)" -eq 1 ] && [ "$p" != "$old" ]; }
    if ! wait_for 60 proc_ok; then
        DETAIL="after 60 s: listeners=[$(echo $(listener_pids))] old=$old"
        wait_listening "$cur" "$t0"; return 1
    fi
    proc_at=$(( $(date +%s) - t0 ))
    wait_listening "$cur" "$t0" ||
        { DETAIL="new listener after ${proc_at} s, but no '$LISTEN_RE' within $LISTEN_LIMIT s"; return 1; }
    proc_ok || { DETAIL="listening, but listeners=[$(echo $(listener_pids))] old=$old"; return 1; }
    INFO="new listener after ${proc_at} s, listening after ${LISTEN_AT} s"
}

t10_2() {
    local oldmain oldlist cur t0 proc_at
    oldmain="$(main_pid)"; oldlist="$(listener_pids)"
    [ -n "$oldmain" ] && [ "$oldmain" != 0 ] || { DETAIL="no MainPID before kill"; return 1; }
    cur="$(journal_cursor)"; t0=$(date +%s)
    kill -9 "$oldmain"
    proc_ok() { local m p; m="$(main_pid)"; p="$(listener_pids)"
                [ "$(systemctl is-active "$UNIT")" = active ] && [ -n "$m" ] && [ "$m" != 0 ] && [ "$m" != "$oldmain" ] &&
                [ "$(printf '%s\n' "$p" | grep -c .)" -eq 1 ] && [ "$p" != "$oldlist" ] && in_unit_cgroup "$p"; }
    if ! wait_for 90 proc_ok; then
        DETAIL="after 90 s: active=$(systemctl is-active "$UNIT") MainPID $oldmain->$(main_pid) listeners=[$(echo $(listener_pids))] (old listener $oldlist)"
        wait_listening "$cur" "$t0"; return 1
    fi
    proc_at=$(( $(date +%s) - t0 ))
    wait_listening "$cur" "$t0" ||
        { DETAIL="restarted after ${proc_at} s, but no '$LISTEN_RE' within $LISTEN_LIMIT s"; return 1; }
    proc_ok || { DETAIL="listening, but MainPID=$(main_pid) listeners=[$(echo $(listener_pids))]"; return 1; }
    INFO="restarted with one new listener after ${proc_at} s, listening after ${LISTEN_AT} s"
}

t10_3() {
    local st cur
    systemctl stop "$UNIT"
    sleep 20
    st="$(systemctl is-active "$UNIT")"
    [ "$st" = inactive ] || { DETAIL="20 s after stop: is-active=$st"; systemctl start "$UNIT"; return 1; }
    [ "$(listener_count)" -eq 0 ] || { DETAIL="listener still running after stop"; systemctl start "$UNIT"; return 1; }
    cur="$(journal_cursor)"
    systemctl start "$UNIT"
    wait_for 60 listening_since_cursor "$cur" || { DETAIL="no '$LISTEN_RE' within 60 s of start"; return 1; }
}

t10_4() {
    one_listener_as_runner || return 1
    wait_for 60 listening_this_invocation || { DETAIL="T5.6 failed"; return 1; }
}

if [ $NO_DISRUPT -eq 1 ]; then
    skip_t10_from 0 "--no-disrupt" skip_req
elif [ $UNIT_OK -ne 1 ]; then
    skip_t10_from 0 "no runner unit"
else
    i=0
    for fn in t10_1 t10_2 t10_3 t10_4; do
        if job_running; then skip_t10_from $i "a job is running (Runner.Worker found)"; break; fi
        DETAIL=""; INFO=""
        if $fn; then pass "${T10_IDS[i]%%|*}" "${T10_IDS[i]#*|}${INFO:+ ($INFO)}"
        else fail "${T10_IDS[i]%%|*}" "${T10_IDS[i]#*|}" "$DETAIL"; fi
        i=$((i+1))
    done
fi

# ---------- T11 boot ----------
if [ $AFTER_REBOOT -eq 1 ]; then
    FIRST="$(journalctl -q -b -u "$UNIT" -o short-monotonic --no-pager 2>/dev/null | grep -m1 "$LISTEN_RE")"
    SECS="$(printf '%s' "$FIRST" | sed -n 's/^\[ *\([0-9]*\)\..*/\1/p')"
    check T11 "listening < 300 s after boot" "first '$LISTEN_RE' this boot: ${SECS:-never}${SECS:+ s}" \
        bash -c '[ -n "$1" ] && [ "$1" -lt 300 ]' _ "$SECS"
    [ -n "$SECS" ] && echo "     T11 detail: first listening at ${SECS} s after boot"
else
    skip_req T11 "listening < 300 s after boot" "no --after-reboot"
fi

# ---------- T12 GitHub view ----------
if [ -n "$GH_READ_TOKEN" ]; then
    T12_OUT="$(printf 'Authorization: Bearer %s\n' "$GH_READ_TOKEN" |
        curl -sS --fail-with-body --max-time 20 -H @- -H 'Accept: application/vnd.github+json' \
             -H 'X-GitHub-Api-Version: 2022-11-28' \
             "https://api.github.com/$REPO_API/actions/runners?per_page=100" 2>&1 |
        python3 -I -c '
import json, sys
name, label = sys.argv[1], sys.argv[2]
raw = sys.stdin.read()
try:
    d = json.loads(raw)
except Exception:
    print("bad API response: " + raw[:200].replace("\n", " ")); sys.exit(1)
rs = [r for r in d.get("runners", []) if r.get("name") == name]
if len(rs) != 1:
    print("found %d runners named %s" % (len(rs), name)); sys.exit(1)
r = rs[0]; labels = [l.get("name") for l in r.get("labels", [])]
problems = []
if r.get("status") != "online": problems.append("status=%s" % r.get("status"))
# ephemeral is optional in the API response; if absent, T4.3 checks it locally in .runner
if "ephemeral" not in r: eph = "ephemeral not reported by API (T4.3 checks it locally)"
elif r["ephemeral"] is not False: problems.append("ephemeral=%s" % r["ephemeral"])
else: eph = "ephemeral=false"
if label not in labels: problems.append("labels=%s" % labels)
print("; ".join(problems) if problems else "online, %s, labels=%s" % (eph, labels))
sys.exit(1 if problems else 0)' "$RUNNER_NAME" "$RUNNER_LABEL")"; T12_RC=$?
    if [ $T12_RC -eq 0 ]; then pass T12 "GitHub lists $RUNNER_NAME online, persistent, labelled ($T12_OUT)"
    else fail T12 "GitHub view of $RUNNER_NAME" "$T12_OUT"; fi
else
    skip T12 "GitHub view of $RUNNER_NAME" "HIL_GH_READ_TOKEN not set"
fi
GH_READ_TOKEN=""

# ---------- result ----------
echo "# pass=$N_PASS fail=$N_FAIL skip=$N_SKIP skip-requested=$N_SKIP_REQ"
if [ $N_FAIL -gt 0 ]; then echo "RESULT: FAIL"; exit 1
elif [ $N_SKIP -gt 0 ]; then echo "RESULT: INCOMPLETE"; exit 2
else echo "RESULT: PASS"; exit 0; fi
