#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# evaluate_gr00t: one Evaluate task = one (scenario shard, policy seed) pair. Runs under run_step.sh (the
# harness: runtime layer, preflight, timeout, device-lost retry, EMF), so $PAI_PYTHON is the Isaac-side venv.
#
#   bash evaluate_gr00t_task.sh --shard N --scenario S --seed K --out DIR --checkpoint DIR --weights DIR
#     --backbone DIR --code DIR --scene DIR --instruction-file FILE --poses-file FILE --sim-file FILE
#     --diag-file FILE --extra-file FILE --mode MODE --parity POLICY --aa AA --episodes E --max-steps M
#     --action-steps A --ensemble-decay D --video-episodes V --pos-noise P --yaw-noise Y --base-seed B
#     --limit SECONDS
#
# The *-file arguments are embedded data files holding a path (or free text): never interpolated into a shell.
#   1. Sim-settings parity with the training dataset (evaluate_gr00t_parity.py): refuse / warn / off.
#   2. The closed-loop eval (evaluate_gr00t_eval.py) under evaluate_gr00t_guard.sh: Kit in its own process group,
#      killed on a wall-clock limit or a Vulkan device loss (the guard tails Kit's log, so the harness sees
#      ERROR_DEVICE_LOST and retries in-task).
#   3. The shard's seat rate, lift and closest approach into the harness's EMF record.
#
# EVALUATE_GR00T_FAKE_SHARDS=1 (tests only) replaces step 2 with evaluate_gr00t_fake_shard.py, so a local
# `openjd run` exercises everything else without Isaac Sim or a GPU.
# The A_* variables are assigned with printf -v from the options below.
# shellcheck disable=SC2154
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# bash 3.2 compatible (macOS dry runs): one variable per option, A_<name with - as _>.
REQUIRED="shard scenario seed out checkpoint weights backbone code scene instruction-file poses-file sim-file
  diag-file extra-file mode parity aa episodes max-steps action-steps ensemble-decay video-episodes pos-noise
  yaw-noise base-seed limit"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --*) [ "$#" -ge 2 ] || { echo "evaluate_gr00t_task.sh: $1 needs a value" >&2; exit 64; }
         key="${1#--}"
         case " $(echo $REQUIRED) " in *" $key "*) ;; *) echo "evaluate_gr00t_task.sh: unknown option $1" >&2; exit 64 ;; esac
         printf -v "A_${key//-/_}" '%s' "$2"; shift 2 ;;
    *) echo "evaluate_gr00t_task.sh: unexpected argument '$1'" >&2; exit 64 ;;
  esac
done
for key in $REQUIRED; do
  var="A_${key//-/_}"
  [ -n "${!var+x}" ] || { echo "evaluate_gr00t_task.sh: --$key is required" >&2; exit 64; }
done
PY="${PAI_PYTHON:?run evaluate_gr00t_task.sh under run_step.sh}"
OUT="${A_out}"
TAG="$(printf 'shard_%02d' "${A_shard}")"
POSES="$(cat "${A_poses_file}")"
SIMREF="$(cat "${A_sim_file}")"
DIAG="$(cat "${A_diag_file}")"
read -r -a XSA <<< "$(cat "${A_extra_file}")" || true
mkdir -p "$OUT/eval"
echo "[evaluate_gr00t] $TAG = scenario shard ${A_scenario} x policy seed ${A_seed}; mode ${A_mode}"

# -- 1. parity -----------------------------------------------------------------------------------------------
PHYS=base
"$PY" "$HERE/evaluate_gr00t_parity.py" --checkpoint "${A_checkpoint}" --reference "$SIMREF" --aa "${A_aa}" \
  --physics "$PHYS" --extra-args-file "${A_extra_file}" --policy "${A_parity}" --out "$OUT/eval/${TAG}_parity.json"

# The checkpoint's manifest, for the summary's policy.checkpoint label: the Summarize step does not read the
# checkpoint itself, so it does not depend on (and download) the training step's outputs.
cp "${A_checkpoint}/checkpoint.json" "$OUT/eval/${TAG}_checkpoint.json" 2>/dev/null || true

# -- 2. eval -------------------------------------------------------------------------------------------------
ARGS=(--shard "${A_shard}" --plan-shard "${A_scenario}" --policy-seed "${A_seed}"
      --episodes "${A_episodes}" --base-seed "${A_base_seed}" --scene-dir "${A_scene}"
      --checkpoint "${A_checkpoint}" --base-model "${A_weights}" --code-dir "${A_code}"
      --instruction-file "${A_instruction_file}" --output-dir "$OUT"
      --pos-noise-mm "${A_pos_noise}" --yaw-noise-deg "${A_yaw_noise}" --max-steps "${A_max_steps}"
      --action-steps "${A_action_steps}" --ensemble-decay "${A_ensemble_decay}"
      --video-episodes "${A_video_episodes}" --aa "${A_aa}" --physics "$PHYS" --seat-videos true --diag true)
[ -n "$POSES" ] && ARGS+=(--start-poses "$POSES")
need_diag() {
  [ -n "$DIAG" ] && [ -d "$DIAG" ] || { echo "ERROR: Mode=${A_mode} needs DiagnosticDir (teacher clips)" >&2; exit 64; }
}
case "${A_mode}" in
  policy) ;;
  teacher_forced)    # no policy: each clip's own targets through this eval's action path
    need_diag; ARGS+=(--teacher-dir "$DIAG" --warmup-steps 1 --clamp-limits false) ;;
  overfit)           # the policy from the training clips' exact cube starts
    need_diag; ARGS+=(--teacher-dir "$DIAG" --teacher-policy true) ;;
  observation_swap)  # the policy fed one training episode's recorded frames (DiagnosticDir/obs.npz)
    need_diag
    [ -f "$DIAG/obs.npz" ] || { echo "ERROR: Mode=observation_swap needs DiagnosticDir/obs.npz" >&2; exit 64; }
    ARGS+=(--teacher-dir "$DIAG" --teacher-policy true --obs-npz "$DIAG/obs.npz" --obs-image recorded
           --ensemble-decay -1 --action-steps 8) ;;
  *) echo "ERROR: unknown Mode '${A_mode}'" >&2; exit 64 ;;
esac
[ "${#XSA[@]}" -gt 0 ] && echo "[evaluate_gr00t] extra eval arguments: ${XSA[*]}"

if [ "${EVALUATE_GR00T_FAKE_SHARDS:-}" = 1 ]; then
  echo "[evaluate_gr00t] EVALUATE_GR00T_FAKE_SHARDS=1: synthetic shard (tests only)"
  "$PY" "$HERE/evaluate_gr00t_fake_shard.py" "${ARGS[@]}" ${XSA[@]+"${XSA[@]}"}
else
  export HF_HUB_OFFLINE=1   # weights and backbone config were downloaded by gr00t_fetch.py
  export GR00T_BACKBONE_DIR="${A_backbone}"
  nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader 2>/dev/null | sed 's/^/[gpu] start: /' || true
  bash "$HERE/evaluate_gr00t_guard.sh" --limit "${A_limit}" --log "$OUT/logs/${TAG}_kit.log" \
    -- "$PY" "$HERE/evaluate_gr00t_eval.py" "${ARGS[@]}" ${XSA[@]+"${XSA[@]}"}
fi
test -f "$OUT/eval/$TAG.json" || { echo "ERROR: $TAG wrote no JSON" >&2; exit 1; }

# -- 3. metrics ----------------------------------------------------------------------------------------------
"$PY" "$HERE/evaluate_gr00t_results.py" shard-metrics "$OUT/eval/$TAG.json"
