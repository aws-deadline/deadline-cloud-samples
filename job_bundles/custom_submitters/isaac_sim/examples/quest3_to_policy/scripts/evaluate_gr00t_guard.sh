#!/usr/bin/env bash
#
# Run one Isaac Lab (Kit) command so that it can never hold the worker:
#
#   * The command runs in its own session/process group (setsid) with stdout and stderr going to a FILE.
#     This script tails that file to its own stdout. So when Kit is killed, or is stuck and cannot be
#     killed (a lost GPU can leave it in uninterruptible sleep), nothing of Kit's holds the caller's pipe
#     (run_step.sh's `| tee`), and the task still ends.
#   * A wall-clock limit kills the whole process group: TERM, then KILL after 15 s.
#   * A log watcher kills it early on a Vulkan device loss ("GPU crash is detected", ERROR_DEVICE_LOST):
#     Kit does not exit after one (debug run 5 hung 2 h).
#
# Exit codes: the command's own; 124 = wall-clock limit; 75 = GPU crash detected.
#
# Usage: bash replay_guard.sh --limit SECONDS --log FILE -- COMMAND [ARG ...]
set -uo pipefail

LIMIT=1200
LOG=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --limit) LIMIT="$2"; shift 2 ;;
    --log)   LOG="$2"; shift 2 ;;
    --)      shift; break ;;
    *) echo "replay_guard.sh: unknown option '$1'" >&2; exit 64 ;;
  esac
done
[ -n "$LOG" ] && [ "$#" -gt 0 ] || { echo "usage: replay_guard.sh --limit S --log FILE -- CMD..." >&2; exit 64; }

mkdir -p "$(dirname "$LOG")"
: > "$LOG"

# Where we are, for crash reports: instance type (IMDSv2, read-only) and GPU / driver.
TOK="$(curl -s -m 2 -X PUT http://169.254.169.254/latest/api/token \
  -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' 2>/dev/null || true)"
ITYPE="$(curl -s -m 2 -H "X-aws-ec2-metadata-token: $TOK" \
  http://169.254.169.254/latest/meta-data/instance-type 2>/dev/null || true)"
echo "[guard] limit ${LIMIT}s instance=${ITYPE:-unknown} host=$(hostname)"
nvidia-smi --query-gpu=name,driver_version,memory.used,memory.total,temperature.gpu --format=csv,noheader \
  2>/dev/null | sed 's/^/[guard] gpu: /' || true

if command -v setsid >/dev/null 2>&1; then
  setsid "$@" > "$LOG" 2>&1 < /dev/null &
else   # macOS dry runs: no setsid (the group kill then falls back to the pid)
  "$@" > "$LOG" 2>&1 < /dev/null &
fi
PID=$!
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
