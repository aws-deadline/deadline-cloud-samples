#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# run_step.sh: the shared step harness. Every kind's step template runs its
# command through this, inside the session container that the admin's
# DockerContainer queue environment starts (image = the job's DockerImage).
#
#   bash "$SCRIPT_DIR/run_step.sh" \
#     --workload ID --phase NAME --output-dir DIR --timeout SECONDS \
#     [--input TYPE=PATH ...] [--output TYPE=PATH ...] \
#     [--device-lost-retries N] [--nofile N] \
#     [--farm-id F --queue-id Q --job-id J --step-id S] \
#     -- COMMAND [ARG ...]
#
# What it does, in order:
#   1. ulimit -n raised to --nofile (default from the kind, else 65536), capped
#      at the hard limit.
#   2. The runtime layer (runtime_env.sh): HOME and caches on the fleet's
#      persistent volume, Isaac Sim env when the image has it, and a cached venv
#      from requirements/<workload>.txt when the bundle declares
#      python_requirements.
#   3. Preflight: every --input must exist and validate as its type
#      (pai_artifacts.py: dataset = LeRobot v3 meta/info.json, checkpoint =
#      checkpoint.json, eval_summary, files). PATH may be @FILE: one path per
#      line (a `multiple` input). Fails with exit 65 before the command runs.
#   4. The command, under `timeout --timeout` (required, from a job parameter:
#      there is no default), with unbuffered stdio, tee'd to
#      <output-dir>/logs/<phase>.log. A failure whose output contains
#      ERROR_DEVICE_LOST is retried in-task up to --device-lost-retries times
#      while time remains.
#   5. Outputs: every --output must validate after a successful command, else
#      exit 66.
#   6. Standard outputs: <output-dir>/_harness/<phase>.json (status, exit code,
#      attempts, duration, inputs, outputs) and one CloudWatch EMF line on stdout
#      (namespace DeadlineCloud/Workloads, dimensions FarmId/QueueId/JobId/StepId
#      from the worker's DEADLINE_* env vars, else --farm-id etc., else
#      harness/job.env (farm and queue, written at submit time), else
#      "unknown"), also appended to <output-dir>/_harness/<phase>.emf.jsonl.
#      Deadline Cloud's session log group extracts the metrics. The worker's ids
#      reach the container only if the queue environment's wrap passes them
#      (the reference isaac_docker_hf.yaml does; discovery warns otherwise).
#
# The command sees PAI_OUTPUT_DIR, PAI_PHASE, PAI_ATTEMPT, PAI_SCRIPT_DIR,
# PAI_PYTHON (a python3 for helper scripts, "" if the image has none; a
# COMMAND of `@python` means "$PAI_PYTHON") and
# PAI_METRICS_FILE: append "Name Value [Unit]" lines there to publish custom
# metrics in the same EMF record (Unit defaults to None).
#
# Exit codes: the command's own; 124/137 inner timeout; 64 usage; 65 preflight;
# 66 output validation; 70 runtime layer.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAMESPACE="DeadlineCloud/Workloads"

TIMEOUT_S="" OUTPUT_DIR="" PHASE="" WORKLOAD=""
RETRIES="" NOFILE=""
ARG_FARM="" ARG_QUEUE="" ARG_JOB="" ARG_STEP=""
INPUTS=() OUTPUTS=()

die_usage() { echo "run_step.sh: $*" >&2; exit 64; }

while [ "$#" -gt 0 ]; do
  case "$1" in
    --timeout)             TIMEOUT_S="${2-}"; shift 2 ;;
    --output-dir)          OUTPUT_DIR="${2-}"; shift 2 ;;
    --phase)               PHASE="${2-}"; shift 2 ;;
    --workload)            WORKLOAD="${2-}"; shift 2 ;;
    --input)               INPUTS+=("${2-}"); shift 2 ;;
    --output)              OUTPUTS+=("${2-}"); shift 2 ;;
    --device-lost-retries) RETRIES="${2-}"; shift 2 ;;
    --nofile)              NOFILE="${2-}"; shift 2 ;;
    --farm-id)             ARG_FARM="${2-}"; shift 2 ;;
    --queue-id)            ARG_QUEUE="${2-}"; shift 2 ;;
    --job-id)              ARG_JOB="${2-}"; shift 2 ;;
    --step-id)             ARG_STEP="${2-}"; shift 2 ;;
    --)                    shift; break ;;
    *) die_usage "unknown option '$1'" ;;
  esac
done

[ -n "$OUTPUT_DIR" ] || die_usage "--output-dir is required"
[ "$#" -gt 0 ]       || die_usage "no command given after --"
case "$TIMEOUT_S" in
  ''|*[!0-9]*|0) die_usage "--timeout SECONDS is required (a positive integer from a job parameter), got '${TIMEOUT_S}'" ;;
esac
case "$WORKLOAD" in
  *[!a-z0-9_]*) die_usage "--workload must be a workload id, got '$WORKLOAD'" ;;
esac
PHASE="${PHASE:-run}"
case "$PHASE" in
  */*|.*) die_usage "--phase must be a plain name (it names log files), got '$PHASE'" ;;
esac

# The target farm and queue (PAI_FARM_ID, PAI_QUEUE_ID), written at submit time:
# the metric dimensions' fallback when the queue environment does not pass the
# worker's DEADLINE_* ids into the container.
if [ -f "$HERE/harness/job.env" ]; then
  # shellcheck disable=SC1091
  . "$HERE/harness/job.env"
fi
# Kind + bundle defaults, written at submit time. Flags win.
if [ -n "$WORKLOAD" ] && [ -f "$HERE/harness/$WORKLOAD.env" ]; then
  # shellcheck disable=SC1090
  . "$HERE/harness/$WORKLOAD.env"
fi
RETRIES="${RETRIES:-${PAI_DEVICE_LOST_RETRIES:-2}}"
NOFILE="${NOFILE:-${PAI_NOFILE:-65536}}"
case "$RETRIES" in ''|*[!0-9]*) die_usage "--device-lost-retries must be an integer" ;; esac
case "$NOFILE" in ''|*[!0-9]*) die_usage "--nofile must be an integer" ;; esac

log() { echo "[harness] $*"; }

json_str() {
  # A JSON string literal for $1 (backslash, quote and control characters).
  local s="$1"
  s="${s//\\/\\\\}"; s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"; s="${s//$'\r'/\\r}"; s="${s//$'\t'/\\t}"
  printf '"%s"' "$s"
}

mkdir -p "$OUTPUT_DIR/logs" "$OUTPUT_DIR/_harness" || { echo "ERROR: cannot create $OUTPUT_DIR" >&2; exit 70; }
LOG="$OUTPUT_DIR/logs/${PHASE}.log"
STATUS_JSON="$OUTPUT_DIR/_harness/${PHASE}.json"
EMF_FILE="$OUTPUT_DIR/_harness/${PHASE}.emf.jsonl"
METRICS_FILE="$(mktemp "${TMPDIR:-/tmp}/pai-metrics.XXXXXX")"
: > "$LOG"

START_S="$(date +%s)"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
ATTEMPT=0 DEVICE_LOST=0 TIMED_OUT=0 RC=0 STATUS="failed" REASON=""

emit() {
  # The status file and the EMF record. Always runs, whatever failed.
  local end_s dur farm queue job step extra_names="" extra_values="" name value unit
  end_s="$(date +%s)"; dur=$(( end_s - START_S ))
  farm="${DEADLINE_FARM_ID:-${ARG_FARM:-${PAI_FARM_ID:-unknown}}}"
  queue="${DEADLINE_QUEUE_ID:-${ARG_QUEUE:-${PAI_QUEUE_ID:-unknown}}}"
  job="${DEADLINE_JOB_ID:-${ARG_JOB:-unknown}}"
  step="${DEADLINE_STEP_ID:-${ARG_STEP:-unknown}}"
  if [ -s "$METRICS_FILE" ]; then
    while read -r name value unit _rest; do
      case "$name" in ''|\#*|*[!A-Za-z0-9_.-]*) continue ;; esac
      case "$value" in ''|*[!0-9.eE+-]*) continue ;; esac
      case "$name" in Duration*|ExitCode|Attempts|DeviceLostRetries|TimedOut|Succeeded) continue ;; esac
      extra_names+=",{\"Name\":$(json_str "$name"),\"Unit\":$(json_str "${unit:-None}")}"
      extra_values+=",$(json_str "$name"):$value"
    done < "$METRICS_FILE"
  fi
  local succeeded=0; [ "$STATUS" = "succeeded" ] && succeeded=1
  local emf
  emf="{\"_aws\":{\"Timestamp\":$(( end_s * 1000 )),\"CloudWatchMetrics\":[{\"Namespace\":\"$NAMESPACE\","
  emf+="\"Dimensions\":[[\"FarmId\",\"QueueId\",\"JobId\",\"StepId\"]],\"Metrics\":["
  emf+="{\"Name\":\"DurationSeconds\",\"Unit\":\"Seconds\"},{\"Name\":\"ExitCode\",\"Unit\":\"None\"},"
  emf+="{\"Name\":\"Attempts\",\"Unit\":\"Count\"},{\"Name\":\"DeviceLostRetries\",\"Unit\":\"Count\"},"
  emf+="{\"Name\":\"TimedOut\",\"Unit\":\"Count\"},{\"Name\":\"Succeeded\",\"Unit\":\"Count\"}${extra_names}]}]},"
  emf+="\"FarmId\":$(json_str "$farm"),\"QueueId\":$(json_str "$queue"),\"JobId\":$(json_str "$job"),"
  emf+="\"StepId\":$(json_str "$step"),\"TaskId\":$(json_str "${DEADLINE_TASK_ID:-}"),"
  emf+="\"SessionId\":$(json_str "${DEADLINE_SESSION_ID:-}"),\"Workload\":$(json_str "$WORKLOAD"),"
  emf+="\"Phase\":$(json_str "$PHASE"),\"Image\":$(json_str "${DEADLINE_DOCKER_IMAGE:-}"),"
  emf+="\"DurationSeconds\":$dur,\"ExitCode\":$RC,\"Attempts\":$ATTEMPT,\"DeviceLostRetries\":$DEVICE_LOST,"
  emf+="\"TimedOut\":$TIMED_OUT,\"Succeeded\":$succeeded${extra_values}}"
  echo "$emf"
  echo "$emf" >> "$EMF_FILE" 2>/dev/null || true

  local ins="" outs="" item
  for item in "${INPUTS[@]+"${INPUTS[@]}"}"; do ins+="${ins:+,}$(json_str "$item")"; done
  for item in "${OUTPUTS[@]+"${OUTPUTS[@]}"}"; do outs+="${outs:+,}$(json_str "$item")"; done
  {
    printf '{"workload":%s,"phase":%s,"status":%s,"reason":%s,' \
      "$(json_str "$WORKLOAD")" "$(json_str "$PHASE")" "$(json_str "$STATUS")" "$(json_str "$REASON")"
    printf '"exit_code":%d,"attempts":%d,"device_lost_retries":%d,"timed_out":%s,' \
      "$RC" "$ATTEMPT" "$DEVICE_LOST" "$([ "$TIMED_OUT" = 1 ] && echo true || echo false)"
    printf '"timeout_seconds":%d,"duration_seconds":%d,"started_at":%s,"ended_at":%s,' \
      "$TIMEOUT_S" "$dur" "$(json_str "$STARTED_AT")" "$(json_str "$(date -u +%Y-%m-%dT%H:%M:%SZ)")"
    printf '"image":%s,"job_id":%s,"step_id":%s,"task_id":%s,"inputs":[%s],"outputs":[%s]}\n' \
      "$(json_str "${DEADLINE_DOCKER_IMAGE:-}")" "$(json_str "$job")" "$(json_str "$step")" \
      "$(json_str "${DEADLINE_TASK_ID:-}")" "$ins" "$outs"
  } > "$STATUS_JSON" 2>/dev/null || true
  rm -f "$METRICS_FILE"
}

finish() {
  # finish CODE STATUS REASON
  RC="$1"; STATUS="$2"; REASON="$3"
  emit
  [ -n "$REASON" ] && log "$STATUS: $REASON"
  exit "$RC"
}

# -- 1. open files -----------------------------------------------------------
HARD="$(ulimit -Hn 2>/dev/null || echo 1024)"
if [ "$HARD" = "unlimited" ] || [ "$HARD" -ge "$NOFILE" ] 2>/dev/null; then
  ulimit -n "$NOFILE" 2>/dev/null || true
else
  ulimit -n "$HARD" 2>/dev/null || true
fi
log "workload=${WORKLOAD:-?} phase=$PHASE timeout=${TIMEOUT_S}s nofile=$(ulimit -n) device_lost_retries=$RETRIES"

# -- 2. runtime layer ----------------------------------------------------------
if [ -n "$WORKLOAD" ] && [ -s "$HERE/requirements/$WORKLOAD.txt" ]; then
  export PAI_REQUIREMENTS_FILE="$HERE/requirements/$WORKLOAD.txt"
fi
# On the isaaclab 3.x conda package (no Isaac Sim image), a bundle's requirements/<workload>.isaaclab3.txt replaces
# the image-era file: the 2.3.2 pins would shadow the package's newer numpy, mujoco, pin-pink and cv2.
if [ -n "$WORKLOAD" ] && [ -s "$HERE/requirements/$WORKLOAD.isaaclab3.txt" ] && [ ! -d "${ISAACSIM_ROOT_PATH:-/isaac-sim}" ] \
   && python3 -c 'import importlib.metadata as m, sys; sys.exit(0 if m.version("isaaclab").startswith("3.") else 1)' 2>/dev/null; then
  export PAI_REQUIREMENTS_FILE="$HERE/requirements/$WORKLOAD.isaaclab3.txt"
  log "isaaclab 3.x: using requirements/$WORKLOAD.isaaclab3.txt"
fi
# shellcheck source=runtime_env.sh
source "$HERE/runtime_env.sh"
pai_runtime_init "$HERE" || finish 70 failed "the runtime layer could not prepare the container (see [runtime] lines)"

PAI_PYTHON=""
for candidate in python3 python "${PAI_ISAAC_SIM:-/isaac-sim}/kit/python/bin/python3"; do
  if command -v "$candidate" >/dev/null 2>&1; then PAI_PYTHON="$(command -v "$candidate")"; break; fi
done
export PAI_PYTHON

validate() {
  # validate TYPE PATH -> 0 valid; prints the reason otherwise.
  local type="$1" path="$2"
  if [ -n "$PAI_PYTHON" ]; then
    "$PAI_PYTHON" "$HERE/pai_artifacts.py" validate "$type" "$path"
    return $?
  fi
  # No python in the image: the marker files only.
  case "$type" in
    dataset)      [ -f "$path/meta/info.json" ] || { echo "ERROR: no meta/info.json in $path" >&2; return 1; } ;;
    checkpoint)   [ -f "$path/checkpoint.json" ] || { echo "ERROR: no checkpoint.json in $path" >&2; return 1; } ;;
    eval_summary) [ -f "$path" ] || [ -f "$path/eval_summary.json" ] || { echo "ERROR: no eval_summary.json at $path" >&2; return 1; } ;;
    files)        [ -e "$path" ] || { echo "ERROR: not found: $path" >&2; return 1; } ;;
    *)            echo "ERROR: unknown artifact type '$type'" >&2; return 1 ;;
  esac
  echo "exists: $type $path (no python3 in the image: marker check only)"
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

# -- 3. preflight --------------------------------------------------------------
if [ "${#INPUTS[@]}" -gt 0 ]; then
  check_ports input "${INPUTS[@]}" || finish 65 failed "preflight: an input is missing or invalid; nothing was run"
fi

# -- 4. command ----------------------------------------------------------------
export PAI_OUTPUT_DIR="$OUTPUT_DIR" PAI_PHASE="$PHASE" PAI_SCRIPT_DIR="$HERE" PAI_METRICS_FILE="$METRICS_FILE"
STDBUF=()
command -v stdbuf >/dev/null 2>&1 && STDBUF=(stdbuf -o0 -e0)
_PY_TIMEOUT='import subprocess, sys
try:
    sys.exit(subprocess.run(sys.argv[2:], timeout=float(sys.argv[1])).returncode)
except subprocess.TimeoutExpired:
    sys.exit(124)'
bounded() {
  # bounded SECONDS CMD...: coreutils timeout, else python3 (macOS dry runs).
  local seconds="$1"; shift
  if command -v timeout >/dev/null 2>&1; then
    timeout --kill-after=30 "$seconds" "$@"
  else
    "$PAI_PYTHON" -c "$_PY_TIMEOUT" "$seconds" "$@"
  fi
}
if ! command -v timeout >/dev/null 2>&1 && [ -z "$PAI_PYTHON" ]; then
  finish 70 failed "the image has neither 'timeout' (coreutils) nor python3; the harness cannot bound the command"
fi
nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader 2>/dev/null | sed 's/^/[harness] gpu: /' || true

# `@python` as the command runs the image's python3 (Isaac images keep it off PATH).
if [ "$1" = "@python" ]; then
  [ -n "$PAI_PYTHON" ] || finish 70 failed "@python: the image has no python3"
  shift
  set -- "$PAI_PYTHON" "$@"
fi

MAX_ATTEMPTS=$(( RETRIES + 1 ))
ATTEMPT_LOG="$(mktemp "${TMPDIR:-/tmp}/pai-attempt.XXXXXX")"
while :; do
  ATTEMPT=$(( ATTEMPT + 1 ))
  export PAI_ATTEMPT="$ATTEMPT"
  REMAINING=$(( TIMEOUT_S - ( $(date +%s) - START_S ) ))
  [ "$REMAINING" -ge 1 ] || REMAINING=1
  log "=== $PHASE attempt $ATTEMPT/$MAX_ATTEMPTS (${REMAINING}s left) === $*"
  bounded "$REMAINING" "${STDBUF[@]+"${STDBUF[@]}"}" "$@" 2>&1 | tee "$ATTEMPT_LOG"
  RC="${PIPESTATUS[0]}"
  cat "$ATTEMPT_LOG" >> "$LOG"
  log "$PHASE attempt $ATTEMPT exit: $RC"
  if [ "$RC" -eq 124 ] || [ "$RC" -eq 137 ]; then
    TIMED_OUT=1
    break
  fi
  [ "$RC" -eq 0 ] && break
  if grep -q "ERROR_DEVICE_LOST" "$ATTEMPT_LOG" && [ "$ATTEMPT" -lt "$MAX_ATTEMPTS" ]; then
    LEFT=$(( TIMEOUT_S - ( $(date +%s) - START_S ) ))
    if [ "$LEFT" -lt 60 ]; then
      log "ERROR_DEVICE_LOST, but only ${LEFT}s of the ${TIMEOUT_S}s budget is left: not retrying"
      break
    fi
    DEVICE_LOST=$(( DEVICE_LOST + 1 ))
    log "ERROR_DEVICE_LOST (GPU crash): retrying in-task ($DEVICE_LOST/$RETRIES)"
    sleep 10
    continue
  fi
  break
done
rm -f "$ATTEMPT_LOG"

if [ "$TIMED_OUT" = 1 ]; then
  finish "$RC" failed "the inner ${TIMEOUT_S}s timeout fired; raise the step's timeout parameter or read logs/${PHASE}.log"
fi
if [ "$RC" -ne 0 ]; then
  finish "$RC" failed "the command exited $RC; see logs/${PHASE}.log"
fi

# -- 5. outputs ----------------------------------------------------------------
if [ "${#OUTPUTS[@]}" -gt 0 ]; then
  check_ports output "${OUTPUTS[@]}" || finish 66 failed "the command succeeded but an output is missing or invalid"
fi

# -- 6. done -------------------------------------------------------------------
finish 0 succeeded ""
