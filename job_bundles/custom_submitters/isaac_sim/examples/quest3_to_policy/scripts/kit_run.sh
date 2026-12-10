#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# kit_run.sh: one Isaac Lab (Kit) command under the guard, shaped for the harness (run_step.sh).
#
#   bash kit_run.sh --limit SECONDS --log FILE [--partial-ok] -- python SCRIPT [ARG ...]
#
# * kit_guard.sh runs Kit in its own process group with a
#   wall-clock limit and kills it at once on a Vulkan device loss.
# * Guard exit 75 (GPU crash) is reported as ERROR_DEVICE_LOST and fails the task; a Deadline Cloud task retry
#   reruns it.
# * --partial-ok: a guard time-out (124) keeps the episodes finished so far and exits 0.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIMIT="" LOG="" PARTIAL=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --limit)      LIMIT="$2"; shift 2 ;;
    --log)        LOG="$2"; shift 2 ;;
    --partial-ok) PARTIAL=1; shift ;;
    --)           shift; break ;;
    *) echo "kit_run.sh: unknown option '$1'" >&2; exit 64 ;;
  esac
done
[ -n "$LIMIT" ] && [ -n "$LOG" ] && [ "$#" -ge 2 ] || { echo "usage: kit_run.sh --limit S --log F -- python SCRIPT..." >&2; exit 64; }

bash "$HERE/kit_guard.sh" --limit "$LIMIT" --log "$LOG" -- "$@"
RC=$?
case "$RC" in
  0) exit 0 ;;
  75) echo "ERROR_DEVICE_LOST: the guard saw a GPU crash in Kit (exit 75)"; exit 75 ;;
  124)
    if [ "$PARTIAL" = 1 ]; then
      echo "WARNING: Kit hit its ${LIMIT}s limit; the episodes finished before it are kept"
      exit 0
    fi
    echo "ERROR: Kit hit its ${LIMIT}s limit" >&2
    exit 124 ;;
  *) exit "$RC" ;;
esac
