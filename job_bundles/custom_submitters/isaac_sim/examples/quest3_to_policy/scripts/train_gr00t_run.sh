#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# train_gr00t: run one command in the GR00T N1.7 Python 3.12 environment, inside the session container.
#
#   bash train_gr00t_run.sh --code-dir ISAAC_GR00T_DIR [--online] -- python script.py [ARGS...]
#
# Runs under run_step.sh (after the runtime layer, pai_runtime_init): it needs the Isaac-side environment
# ($PAI_ENV_DIR, built from the bundle's python_requirements), whose opt/ holds the python-build-standalone
# CPython 3.12 and the FFmpeg 7.1 shared libraries. 
#
# What it does:
#   1. Builds (once per fleet volume) or reuses the GR00T venv: runtime_setup.py `ensure` on CPython 3.12 with
#      train_gr00t_venv_requirements.txt, keyed and locked like the Isaac-side environment.
#   2. Runs the command in a SANITIZED environment (env -i plus an allowlist). The Isaac runtime layer exports
#      Isaac Sim's PYTHONPATH (3.11 site-packages), LD_LIBRARY_PATH (Kit libraries) and Kit variables; any of them
#      leaking into a 3.12 torch 2.9 process breaks imports or loads the wrong shared libraries.
#   3. Offline by default: HF_HUB_OFFLINE=1 (plus TRANSFORMERS_OFFLINE / HF_DATASETS_OFFLINE), and HF_TOKEN is
#      dropped. --online is only for gr00t_fetch.py model, which downloads the weights and the backbone
#      config (with the job's HF_TOKEN when HuggingFaceTokenSecret is set) before training runs offline.
#
# Local dry runs (no Linux container): PAI_GR00T_PYTHON=/path/to/python skips step 1 and runs the command with
# that interpreter's directory first on PATH.
set -euo pipefail

CODE_DIR="" ONLINE=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --code-dir) CODE_DIR="$2"; shift 2 ;;
    --online) ONLINE=1; shift ;;
    --) shift; break ;;
    *) echo "train_gr00t_run.sh: unknown option '$1'" >&2; exit 64 ;;
  esac
done
[ "$#" -gt 0 ] || { echo "train_gr00t_run.sh: no command after --" >&2; exit 64; }
[ -n "$CODE_DIR" ] && [ -f "$CODE_DIR/gr00t/__init__.py" ] \
  || { echo "train_gr00t_run.sh: --code-dir must hold the Isaac-GR00T source (gr00t/__init__.py), got '$CODE_DIR'" >&2; exit 64; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -n "${PAI_GR00T_PYTHON:-}" ]; then
  BIN_PATH="$(dirname "$PAI_GR00T_PYTHON")"
  LIBS="${LD_LIBRARY_PATH:-}"
  VENV="$(dirname "$BIN_PATH")"
  echo "[gr00t] PAI_GR00T_PYTHON=$PAI_GR00T_PYTHON (local dry run: no venv build)"
else
  ISAAC_ENV="${PAI_ENV_DIR:?train_gr00t_run.sh must run under run_step.sh (PAI_ENV_DIR unset)}"
  PY312="$ISAAC_ENV/opt/bin/python3.12"
  [ -x "$PY312" ] || { echo "ERROR: no CPython 3.12 at $PY312 (python_requirements tarball missing?)" >&2; exit 70; }
  capture="$(mktemp "${TMPDIR:-/tmp}/gr00t-setup.XXXXXX")"
  set +e
  env -u PYTHONPATH -u PYTHONHOME -u LD_PRELOAD LD_LIBRARY_PATH="$ISAAC_ENV/opt/lib" \
    "$PY312" -I "$HERE/runtime_setup.py" ensure --root "$PAI_ROOT/envs" \
      --image "${DEADLINE_DOCKER_IMAGE:-}" --image-id "${DEADLINE_DOCKER_IMAGE_ID:-}" \
      --python "$PY312" --requirements "$HERE/train_gr00t_venv_requirements.txt" 2>&1 | tee "$capture"
  rc="${PIPESTATUS[0]}"
  set -e
  out="$(tail -1 "$capture")"
  rm -f "$capture"
  if [ "$rc" -ne 0 ] || [ "${out#PAI_ENV_DIR=}" = "$out" ]; then
    echo "ERROR: could not build the GR00T Python environment (see [runtime] lines above)." >&2
    exit 70
  fi
  GENV="${out#PAI_ENV_DIR=}"
  echo "[gr00t] environment: $GENV"
  VENV="$GENV/venv"
  BIN_PATH="$GENV/venv/bin:$ISAAC_ENV/opt/bin"
  LIBS="$ISAAC_ENV/opt/lib"
fi

# Allowlist: everything else from the Isaac layer is dropped. PAI_* carry the harness's metrics file and phase;
# DEADLINE_* the job identity (checkpoint.json created_by_job).
keep=(HOME USER LOGNAME TMPDIR TERM LANG LC_ALL XDG_CACHE_HOME TORCH_HOME PIP_CACHE_DIR HF_HOME
      NVIDIA_VISIBLE_DEVICES NVIDIA_DRIVER_CAPABILITIES CUDA_VISIBLE_DEVICES PYTORCH_CUDA_ALLOC_CONF
      DEADLINE_DOCKER_IMAGE DEADLINE_DOCKER_IMAGE_ID DEADLINE_PERSISTENT_MOUNT PAI_ROOT
      DEADLINE_FARM_ID DEADLINE_QUEUE_ID DEADLINE_JOB_ID DEADLINE_STEP_ID DEADLINE_TASK_ID
      PAI_OUTPUT_DIR PAI_PHASE PAI_ATTEMPT PAI_SCRIPT_DIR PAI_METRICS_FILE
      GR00T_BACKBONE_DIR GR00T_WEIGHTS_DIR OMP_NUM_THREADS PAI_ACCEPT_NVIDIA_GR00T_LICENSE)
hub=(HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_DATASETS_OFFLINE=1)
if [ "$ONLINE" = 1 ]; then
  keep+=(HF_TOKEN)
  hub=(HF_HUB_OFFLINE=0)
  echo "[gr00t] --online: Hugging Face Hub access allowed for this command"
fi
envargs=()
for v in "${keep[@]}"; do
  if [ -n "${!v+x}" ]; then envargs+=("$v=${!v}"); fi
done
exec env -i "${envargs[@]}" \
  PATH="$BIN_PATH:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
  VIRTUAL_ENV="$VENV" \
  LD_LIBRARY_PATH="$LIBS" \
  PYTHONPATH="$CODE_DIR:$HERE" \
  PYTHONUNBUFFERED=1 PYTHONNOUSERSITE=1 PYTHONPYCACHEPREFIX=/tmp/pycache-gr00t \
  "${hub[@]}" HF_HUB_DISABLE_TELEMETRY=1 \
  GROOT_PATCH_MISTRAL=1 WANDB_MODE=disabled TOKENIZERS_PARALLELISM=false \
  "$@"
