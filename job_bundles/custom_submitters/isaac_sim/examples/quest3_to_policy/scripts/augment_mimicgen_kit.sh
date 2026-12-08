#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# augment_mimicgen_kit.sh: one Isaac Lab (Kit) command under the guard, shaped for the harness (run_step.sh).
#
#   bash augment_mimicgen_kit.sh --limit SECONDS --log FILE [--partial-ok] [--resume-into DIR] \
#     -- python SCRIPT [ARG ...]
#
# * augment_mimicgen_guard.sh (the trophy job's replay_guard.sh) runs Kit in its own process group with a
#   wall-clock limit and kills it at once on a Vulkan device loss.
# * Guard exit 75 (GPU crash) is reported as ERROR_DEVICE_LOST, so the harness retries the command in-task.
# * --resume-into DIR: on a retry (PAI_ATTEMPT > 1) the --batch-file argument is replaced by the entries not yet
#   verified in DIR, so a retry does not redo finished episodes.
# * --partial-ok: a guard time-out (124) keeps the episodes finished so far and exits 0 (the trophy job's batch
#   policy); kit_exit.json next to the log records it.
# * PAI_SIM_STUB=1 (local dry runs and tests only): the Kit script is replaced by augment_mimicgen_sim_stub.py,
#   which writes the same files from the plan without a simulator.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ID=augment_mimicgen
LIMIT="" LOG="" PARTIAL=0 RESUME=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --limit)       LIMIT="$2"; shift 2 ;;
    --log)         LOG="$2"; shift 2 ;;
    --partial-ok)  PARTIAL=1; shift ;;
    --resume-into) RESUME="$2"; shift 2 ;;
    --)            shift; break ;;
    *) echo "${ID}_kit.sh: unknown option '$1'" >&2; exit 64 ;;
  esac
done
[ -n "$LIMIT" ] && [ -n "$LOG" ] && [ "$#" -ge 2 ] || { echo "usage: ${ID}_kit.sh --limit S --log F -- python SCRIPT..." >&2; exit 64; }

ARGS=("$@")
if [ "${PAI_SIM_STUB:-0}" = 1 ]; then
  case "${ARGS[1]}" in
    *_batch_replay.py) ARGS=("${ARGS[0]}" "$HERE/${ID}_sim_stub.py" batch "${ARGS[@]:2}") ;;
    *_replay.py)       ARGS=("${ARGS[0]}" "$HERE/${ID}_sim_stub.py" single "${ARGS[@]:2}") ;;
  esac
  echo "[kit] PAI_SIM_STUB=1: no simulator, stub results (dry run only)"
fi

if [ -n "$RESUME" ] && [ "${PAI_ATTEMPT:-1}" -gt 1 ]; then
  for i in "${!ARGS[@]}"; do
    if [ "${ARGS[$i]}" = "--batch-file" ]; then
      NEW="$(mktemp "${TMPDIR:-/tmp}/batch-resume.XXXXXX")"
      "${PAI_PYTHON:-python3}" "$HERE/${ID}_tool.py" resume-batch "${ARGS[$((i + 1))]}" "$RESUME" "$NEW" || exit 1
      [ -f "$RESUME/batch_summary.json" ] && cp "$RESUME/batch_summary.json" "$RESUME/batch_summary_attempt$(( PAI_ATTEMPT - 1 )).json"
      ARGS[$((i + 1))]="$NEW"
    fi
  done
fi

bash "$HERE/${ID}_guard.sh" --limit "$LIMIT" --log "$LOG" -- "${ARGS[@]}"
RC=$?
printf '{"kit_exit": %d, "attempt": %d}\n' "$RC" "${PAI_ATTEMPT:-1}" > "${LOG%.log}.kit_exit.json" 2>/dev/null || true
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
