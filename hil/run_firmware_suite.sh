#!/usr/bin/env bash
# SPDX-FileCopyrightText: Brent Rubell for Adafruit Industries, 2026
#
# SPDX-License-Identifier: MIT
#
# Runs one suite of hil/firmware tests ("smoke", "api" or "system": the board
# entry's smoke_tests, api_tests or system_tests in hil-boards.json) against BOARD, for
# build-hil.yml. Expects BOARD and LOG_DIR in the environment, and runs from
# hil/. FIRMWARE_DIR, if set, overrides the board entry's firmware_dir. A
# suite the board leaves empty (pytest exit code 5, no tests collected)
# passes.
#
# Re-running only failed tests: if HIL_RUN_DIR is set (a dir that lasts
# across a workflow run's attempts, per board) pytest keeps its cache there,
# and this script records each finished attempt's result in
# $HIL_RUN_DIR/<suite>.rc. On a re-run (HIL_RUN_ATTEMPT > 1):
#   - the suite passed last attempt: run nothing
#   - it failed: run only the tests that failed (pytest --last-failed)
#   - no result (last attempt timed out or was cancelled before pytest
#     finished, so its failures were never written): run the whole suite
set -uo pipefail

suite="$1"
# hil_board_utils finds esptool on PATH; use the venv's (requirements.txt),
# since the runner user has no esptool of its own.
export PATH="$PWD/venv/bin:$PATH"
creds=~/.config/hil/creds.env
if [ -f "$creds" ]; then
  set -a; . "$creds"; set +a
else
  echo "::warning::$creds not found; tests that need credentials will fail"
fi

fw_args=()
if [ -n "${FIRMWARE_DIR:-}" ]; then
  fw_args=(--firmware-dir "$FIRMWARE_DIR")
fi

summary() { [ -n "${GITHUB_STEP_SUMMARY:-}" ] && echo "$*" >> "$GITHUB_STEP_SUMMARY"; return 0; }

# smoke's tests build on each other (bundle version, WiFi, MQTT, checkin), so
# stop at its first failure instead of spending minutes on the rest
suite_args=()
[ "$suite" = smoke ] && suite_args=(--exitfirst)

lf_args=()
rc_file=""
if [ -n "${HIL_RUN_DIR:-}" ]; then
  mkdir -p "$HIL_RUN_DIR"
  rc_file="$HIL_RUN_DIR/$suite.rc"
  lf_args=(-o "cache_dir=$HIL_RUN_DIR/pytest-cache-$suite")
  attempt="${HIL_RUN_ATTEMPT:-1}"
  if [ "$attempt" -gt 1 ]; then
    prev="$(cat "$rc_file" 2>/dev/null || true)"
    if [ "$prev" = 0 ]; then
      echo "$suite passed in an earlier attempt; nothing to re-run (attempt $attempt)"
      summary "**$suite**: passed in an earlier attempt, not re-run."
      exit 0
    elif [ -n "$prev" ]; then
      echo "Attempt $attempt: re-running only the $suite tests that failed last attempt"
      summary "**$suite**: attempt $attempt re-runs only the tests that failed last attempt."
      lf_args+=(--last-failed --last-failed-no-failures none)
    else
      echo "Attempt $attempt: no finished earlier $suite result; running the whole suite"
      summary "**$suite**: attempt $attempt runs the whole suite (no finished earlier result)."
    fi
  fi
  rm -f "$rc_file"
fi

venv/bin/pytest firmware --suite "$suite" \
  --board "$BOARD" \
  "${fw_args[@]}" \
  "${suite_args[@]}" \
  "${lf_args[@]}" \
  --serial-log-dir "$LOG_DIR" \
  --junitxml "$LOG_DIR/junit-$suite.xml" \
  --log-cli-level=INFO \
  --timeout=600
rc=$?
if [ "$rc" -eq 5 ]; then
  echo "No $suite tests selected for $BOARD"
  rc=0
fi
# Only reached when pytest finished, so a killed attempt leaves no result
if [ -n "$rc_file" ]; then
  echo "$rc" > "$rc_file.tmp" && mv "$rc_file.tmp" "$rc_file"
fi
exit "$rc"
