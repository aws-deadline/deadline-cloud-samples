#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# run_step.sh: the shared step harness. Every step runs its command through
# this, inside the conda queue environment session (isaaclab=3.0).
#
#   bash "$SCRIPT_DIR/run_step.sh" \
#     --workload ID --phase NAME --output-dir DIR --timeout SECONDS \
#     [--input TYPE=PATH ...] [--output TYPE=PATH ...] \
#     -- COMMAND [ARG ...]
#
# What it does, in order:
#   1. The runtime layer (runtime_env.sh): HOME and caches on the fleet's
#      persistent volume, and a cached venv from the workload's requirements
#      file (requirements/, mapped below) when it has one.
#   2. Preflight: every --input must exist and validate as its type
#      (pai_artifacts.py: dataset = LeRobot v3 meta/info.json, checkpoint =
#      checkpoint.json, eval_summary, files). PATH may be @FILE: one path per
#      line (a `multiple` input). Fails with exit 65 before the command runs.
#   3. The command, under `timeout --timeout` (required, from a job parameter:
#      there is no default), with unbuffered stdio, tee'd to
#      <output-dir>/logs/<phase>.log. Failures are not retried here; Deadline
#      Cloud task retries cover them.
#   4. Outputs: every --output must validate after a successful command, else
#      exit 66.
#
# The command sees PAI_PHASE.
#
# Exit codes: the command's own; 124/137 inner timeout; 64 usage; 65 preflight;
# 66 output validation; 70 runtime layer.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

TIMEOUT_S="" OUTPUT_DIR="" PHASE="" WORKLOAD=""
INPUTS=() OUTPUTS=()

die_usage() { echo "run_step.sh: $*" >&2; exit 64; }

while [ "$#" -gt 0 ]; do
  case "$1" in
    --timeout)    TIMEOUT_S="${2-}"; shift 2 ;;
    --output-dir) OUTPUT_DIR="${2-}"; shift 2 ;;
    --phase)      PHASE="${2-}"; shift 2 ;;
    --workload)   WORKLOAD="${2-}"; shift 2 ;;
    --input)      INPUTS+=("${2-}"); shift 2 ;;
    --output)     OUTPUTS+=("${2-}"); shift 2 ;;
    --)           shift; break ;;
    *) die_usage "unknown option '$1'" ;;
  esac
done

[ -n "$OUTPUT_DIR" ] || die_usage "--output-dir is required"
[ "$#" -gt 0 ]       || die_usage "no command given after --"
case "$TIMEOUT_S" in
  ''|*[!0-9]*|0) die_usage "--timeout SECONDS is required (a positive integer from a job parameter), got '${TIMEOUT_S}'" ;;
esac
PHASE="${PHASE:-run}"
case "$PHASE" in
  */*|.*) die_usage "--phase must be a plain name (it names log files), got '$PHASE'" ;;
esac

# The workload's requirements file. Workloads that share a file share one cached venv.
case "$WORKLOAD" in
  annotate_quest)                 REQ="annotate_quest.txt" ;;
  augment_mimicgen|recovery_dart) REQ="isaaclab_sim.txt" ;;
  train_gr00t|evaluate_gr00t)     REQ="gr00t_tools.txt" ;;
  report_eval|'')                 REQ="" ;;
  *) die_usage "unknown --workload '$WORKLOAD'" ;;
esac
export PAI_REQUIREMENTS_FILE="${REQ:+$HERE/requirements/$REQ}"

log() { echo "[harness] $*"; }

mkdir -p "$OUTPUT_DIR/logs" || { echo "ERROR: cannot create $OUTPUT_DIR" >&2; exit 70; }
LOG="$OUTPUT_DIR/logs/${PHASE}.log"
: > "$LOG"
START_S="$(date +%s)"

finish() {
  # finish CODE STATUS REASON
  log "$PHASE $2 after $(( $(date +%s) - START_S ))s${3:+: $3}"
  exit "$1"
}

log "workload=${WORKLOAD:-?} phase=$PHASE timeout=${TIMEOUT_S}s"

# -- 1. runtime layer ----------------------------------------------------------
# shellcheck source=runtime_env.sh
source "$HERE/runtime_env.sh"
pai_runtime_init "$HERE" || finish 70 failed "the runtime layer could not prepare the environment (see [runtime] lines)"

validate() {
  # validate TYPE PATH -> 0 valid; prints the reason otherwise.
  python "$HERE/pai_artifacts.py" validate "$1" "$2"
}

expand_paths() {
  # PATH, or the non-empty lines of FILE for @FILE.
  local spec="$1" line
  if [ "${spec#@}" != "$spec" ]; then
    [ -f "${spec#@}" ] || { echo "@${spec#@}: list file not found" >&2; return 1; }
    while IFS= read -r line || [ -n "$line" ]; do
      [ -n "$line" ] && printf '%s\n' "$line"
    done < "${spec#@}"
  else
    printf '%s\n' "$spec"
  fi
}

check_ports() {
  # check_ports input|output SPEC... -> 0 when all valid.
  local what="$1" spec type paths path bad=0 n
  shift
  for spec in "$@"; do
    case "$spec" in *=*) ;; *) echo "ERROR: --$what must be TYPE=PATH, got '$spec'" >&2; bad=1; continue ;; esac
    type="${spec%%=*}"
    paths="$(expand_paths "${spec#*=}")" || { bad=1; continue; }
    n=0
    while IFS= read -r path; do
      [ -n "$path" ] || continue
      n=$((n + 1))
      if validate "$type" "$path"; then
        log "$what ok: $type $path ($(du -sh "$path" 2>/dev/null | cut -f1))"
      else
        log "$what INVALID: $type $path"
        bad=1
      fi
    done <<< "$paths"
    if [ "$n" -eq 0 ]; then
      echo "ERROR: --$what $type: no path given" >&2
      bad=1
    fi
  done
  return "$bad"
}

# -- 2. preflight --------------------------------------------------------------
if [ "${#INPUTS[@]}" -gt 0 ]; then
  check_ports input "${INPUTS[@]}" || finish 65 failed "preflight: an input is missing or invalid; nothing was run"
fi

# -- 3. command ----------------------------------------------------------------
export PAI_PHASE="$PHASE"
nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader 2>/dev/null | sed 's/^/[harness] gpu: /' || true
log "=== $PHASE === $*"
timeout --kill-after=30 "$TIMEOUT_S" stdbuf -o0 -e0 "$@" 2>&1 | tee -a "$LOG"
RC="${PIPESTATUS[0]}"
log "$PHASE exit: $RC"

if [ "$RC" -eq 124 ] || [ "$RC" -eq 137 ]; then
  finish "$RC" failed "the inner ${TIMEOUT_S}s timeout fired; raise the step's timeout parameter or read logs/${PHASE}.log"
fi
if [ "$RC" -ne 0 ]; then
  finish "$RC" failed "the command exited $RC; see logs/${PHASE}.log"
fi

# -- 4. outputs ----------------------------------------------------------------
if [ "${#OUTPUTS[@]}" -gt 0 ]; then
  check_ports output "${OUTPUTS[@]}" || finish 66 failed "the command succeeded but an output is missing or invalid"
fi

finish 0 succeeded ""
