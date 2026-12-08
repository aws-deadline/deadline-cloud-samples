#!/usr/bin/env bash
# Run one command in the GR00T N1.7 Python 3.12 environment, inside the session container.
#
#   bash gr00t_run.sh --code-dir ISAAC_GR00T_DIR -- python script.py [ARGS...]
#
# Must run under run_step.sh (after pai_runtime_init): it needs the Isaac-side runtime environment
# ($PAI_ENV_DIR, built from workload_requirements.txt), whose opt/ holds the python-build-standalone CPython 3.12
# and FFmpeg 7.1 shared libraries.
#
# What it does:
#   1. Builds (once per fleet volume) or reuses the GR00T venv: runtime_setup.py `ensure` on CPython 3.12 with
#      gr00t_requirements.txt, keyed and locked exactly like the Isaac-side environment.
#   2. Runs the command in a SANITIZED environment. The Isaac runtime layer exports Isaac Sim's PYTHONPATH (3.11
#      site-packages, Kit prebundles), LD_LIBRARY_PATH (Kit libraries) and Kit variables; any of them leaking into
#      a 3.12 torch 2.9 process breaks imports or loads the wrong shared libraries.
#   3. Enforces the offline condition: HF_HUB_OFFLINE=1 (plus TRANSFORMERS_OFFLINE / HF_DATASETS_OFFLINE), so no
#      Hugging Face Hub access at run time. Weights and the backbone config were downloaded by gr00t_fetch.py.
set -euo pipefail

CODE_DIR=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --code-dir) CODE_DIR="$2"; shift 2 ;;
    --) shift; break ;;
    *) echo "gr00t_run.sh: unknown option '$1'" >&2; exit 64 ;;
  esac
done
[ "$#" -gt 0 ] || { echo "gr00t_run.sh: no command after --" >&2; exit 64; }
[ -n "$CODE_DIR" ] && [ -f "$CODE_DIR/gr00t/__init__.py" ] \
  || { echo "gr00t_run.sh: --code-dir must hold the Isaac-GR00T source (gr00t/__init__.py)" >&2; exit 64; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ISAAC_ENV="${PAI_ENV_DIR:?gr00t_run.sh must run under run_step.sh (PAI_ENV_DIR unset)}"
PY312="$ISAAC_ENV/opt/bin/python3.12"
[ -x "$PY312" ] || { echo "ERROR: no CPython 3.12 at $PY312 (workload_requirements.txt tarball missing?)" >&2; exit 70; }

capture="$(mktemp "${TMPDIR:-/tmp}/gr00t-setup.XXXXXX")"
set +e
env -u PYTHONPATH -u PYTHONHOME -u LD_PRELOAD LD_LIBRARY_PATH="$ISAAC_ENV/opt/lib" \
  "$PY312" -I "$HERE/runtime_setup.py" ensure --root "$PAI_ROOT/envs" \
    --image "${DEADLINE_DOCKER_IMAGE:-}" --image-id "${DEADLINE_DOCKER_IMAGE_ID:-}" \
    --python "$PY312" --requirements "$HERE/evaluate_gr00t_gr00t_requirements.txt" 2>&1 | tee "$capture"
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

# Whitelist, not blacklist: everything else from the Isaac layer is dropped.
keep=(HOME USER LOGNAME TMPDIR TERM LANG LC_ALL XDG_CACHE_HOME TORCH_HOME PIP_CACHE_DIR HF_HOME
      NVIDIA_VISIBLE_DEVICES NVIDIA_DRIVER_CAPABILITIES CUDA_VISIBLE_DEVICES PYTORCH_CUDA_ALLOC_CONF
      DEADLINE_DOCKER_IMAGE DEADLINE_DOCKER_IMAGE_ID DEADLINE_PERSISTENT_MOUNT PAI_ROOT
      GR00T_BACKBONE_DIR GR00T_WEIGHTS_DIR OMP_NUM_THREADS)
envargs=()
for v in "${keep[@]}"; do
  if [ -n "${!v+x}" ]; then envargs+=("$v=${!v}"); fi
done
exec env -i "${envargs[@]}" \
  PATH="$GENV/venv/bin:$ISAAC_ENV/opt/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
  VIRTUAL_ENV="$GENV/venv" \
  LD_LIBRARY_PATH="$ISAAC_ENV/opt/lib" \
  PYTHONPATH="$CODE_DIR:$HERE" \
  PYTHONUNBUFFERED=1 PYTHONNOUSERSITE=1 PYTHONPYCACHEPREFIX=/tmp/pycache-gr00t \
  HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_DATASETS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 \
  GROOT_PATCH_MISTRAL=1 WANDB_MODE=disabled TOKENIZERS_PARALLELISM=false \
  "$@"
