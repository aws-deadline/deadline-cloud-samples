#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# kit_guard.sh: run one Isaac Lab (Kit) command so that it can never hold the worker:
#
#   * The command runs in its own session/process group (setsid) with stdout and stderr going to a FILE.
#     This script tails that file to its own stdout. So when Kit is killed, or is stuck and cannot be
#     killed (a lost GPU can leave it in uninterruptible sleep), nothing of Kit's holds the caller's pipe
#     (run_step.sh's `| tee`), and the task still ends.
#   * A wall-clock limit kills the whole process group: TERM, then KILL after 15 s.
#   * A log watcher kills it early on a Vulkan device loss ("GPU crash is detected", ERROR_DEVICE_LOST):
#     Kit can hang for hours after one instead of exiting.
#   * A watchdog in its own session kills the group if this script dies first (the task is canceled: the
#     worker agent signals the task's process group, which Kit is not in) or the limit passes by 60 s.
#
# Exit codes: the command's own; 124 = wall-clock limit; 75 = GPU crash detected.
#
# Usage: bash kit_guard.sh --limit SECONDS --log FILE -- COMMAND [ARG ...]
set -uo pipefail

LIMIT=1200
LOG=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --limit) LIMIT="$2"; shift 2 ;;
    --log)   LOG="$2"; shift 2 ;;
    --)      shift; break ;;
    *) echo "kit_guard.sh: unknown option '$1'" >&2; exit 64 ;;
  esac
done
[ -n "$LOG" ] && [ "$#" -gt 0 ] || { echo "usage: kit_guard.sh --limit S --log FILE -- CMD..." >&2; exit 64; }

mkdir -p "$(dirname "$LOG")"
: > "$LOG"

# GPU and driver, for crash reports.
echo "[guard] limit ${LIMIT}s host=$(hostname)"
nvidia-smi --query-gpu=name,driver_version,memory.used,memory.total,temperature.gpu --format=csv,noheader \
  2>/dev/null | sed 's/^/[guard] gpu: /' || true

setsid "$@" > "$LOG" 2>&1 < /dev/null &
PID=$!
setsid bash -c '
  guard=$1 pgid=$2 deadline=$(( $(date +%s) + $3 + 60 ))
  while kill -0 -- "-$pgid" 2>/dev/null; do
    if ! kill -0 "$guard" 2>/dev/null || [ "$(date +%s)" -ge "$deadline" ]; then
      kill -TERM -- "-$pgid" 2>/dev/null; sleep 15; kill -KILL -- "-$pgid" 2>/dev/null; exit 0
    fi
    sleep 5
  done' kit_guard_watchdog "$$" "$PID" "$LIMIT" < /dev/null > /dev/null 2>&1 &
tail -n +1 -F "$LOG" 2>/dev/null &
TAIL=$!

START=$(date +%s)
RC=""
REASON=""
while :; do
  if ! kill -0 "$PID" 2>/dev/null; then
    wait "$PID"
    RC=$?
    break
  fi
  if grep -qE "GPU crash is detected|ERROR_DEVICE_LOST" "$LOG"; then
    REASON="gpu"
    break
  fi
  if [ $(( $(date +%s) - START )) -ge "$LIMIT" ]; then
    REASON="timeout"
    break
  fi
  sleep 5
done

if [ -n "$REASON" ]; then
  echo "[guard] ${REASON}: killing process group $PID after $(( $(date +%s) - START ))s"
  kill -TERM -- "-$PID" 2>/dev/null || kill -TERM "$PID" 2>/dev/null || true
  for _ in 1 2 3; do kill -0 "$PID" 2>/dev/null || break; sleep 5; done
  kill -KILL -- "-$PID" 2>/dev/null || kill -KILL "$PID" 2>/dev/null || true
  sleep 2
  kill -0 "$PID" 2>/dev/null && echo "[guard] WARNING: pid $PID survived SIGKILL (stuck in the kernel); leaving it"
  nvidia-smi --query-gpu=name,driver_version,memory.used --format=csv,noheader 2>/dev/null \
    | sed 's/^/[guard] gpu after: /' || true
  [ "$REASON" = gpu ] && RC=75 || RC=124
fi
sleep 1
kill "$TAIL" 2>/dev/null || true
echo "[guard] exit $RC"
exit "$RC"
