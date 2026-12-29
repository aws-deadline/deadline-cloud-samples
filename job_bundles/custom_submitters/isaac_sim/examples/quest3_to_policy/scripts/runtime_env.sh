# shellcheck shell=bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The runtime layer: prepares the conda queue environment session (the isaaclab
# package) so the workloads can run in it. Sourced (not executed) by
# run_step.sh and pai_python.sh, so its exports reach the task command.
#
#   pai_runtime_init SCRIPT_DIR
#
# What it sets up:
#
#   HOME and caches                  -> on the persistent volume, below
#   ACCEPT_EULA/HEADLESS/            -> pai_nvidia_license: EULA only when the customer accepts it
#     ENABLE_CAMERAS
#   PYTHONPYCACHEPREFIX              -> exported below
#   LeRobot, ffmpeg, ...             -> $PAI_REQUIREMENTS_FILE, built by
#                                       runtime_setup.py into a cached venv
#
# Override (tests, odd fleets): DEADLINE_PAI_ROOT replaces the persistent-volume root.

pai_log() { echo "[runtime] $*"; }

# NVIDIA's license terms for Isaac Sim / Omniverse Kit are accepted by the customer, never by this script:
# the job parameter AcceptNvidiaOmniverseLicense reaches the steps as PAI_ACCEPT_NVIDIA_OMNIVERSE_LICENSE, and the
# EULA variables are set only when it is true (and cleared otherwise, so an inherited value doesn't accept for
# the customer). NVIDIA telemetry stays off: PRIVACY_CONSENT is always unset.
pai_nvidia_license() {
  unset PRIVACY_CONSENT
  if [ "${PAI_ACCEPT_NVIDIA_OMNIVERSE_LICENSE:-false}" = true ]; then
    export ACCEPT_EULA=Y OMNI_KIT_ACCEPT_EULA=YES
  else
    unset ACCEPT_EULA OMNI_KIT_ACCEPT_EULA
  fi
}

pai_runtime_init() {
  local script_dir="$1"

  if [ -n "${DEADLINE_PAI_ROOT:-}" ]; then
    PAI_ROOT="$DEADLINE_PAI_ROOT"
  elif [ -n "${DEADLINE_PERSISTENT_MOUNT:-}" ] && [ -d "$DEADLINE_PERSISTENT_MOUNT" ] \
       && [ -w "$DEADLINE_PERSISTENT_MOUNT" ]; then
    PAI_ROOT="$DEADLINE_PERSISTENT_MOUNT/deadline-physical-ai"
  else
    # Not /tmp: on service-managed Linux workers it is a 16 GiB tmpfs (RAM), too small for the GR00T venv and
    # weights. /var/tmp is on the worker's disk and lasts for the worker's lifetime, so later sessions on the
    # same worker reuse the environments and downloads. One directory per user, private to it.
    PAI_ROOT="/var/tmp/deadline-physical-ai-$(id -u)"
    if ! { mkdir -p "$PAI_ROOT" && chmod 700 "$PAI_ROOT"; } 2>/dev/null || [ ! -O "$PAI_ROOT" ]; then
      # Same ownership gate as /var/tmp: a pre-owned directory here would let another local
      # user plant activate.sh or .pyc files the job executes.
      PAI_ROOT="${TMPDIR:-/tmp}/deadline-physical-ai-$(id -u)"
      if ! { mkdir -p "$PAI_ROOT" && chmod 700 "$PAI_ROOT"; } 2>/dev/null || [ ! -O "$PAI_ROOT" ]; then
        echo "ERROR: no private cache directory: /var/tmp and ${TMPDIR:-/tmp} both failed the ownership check" >&2
        return 70
      fi
    fi
    pai_log "no persistent volume: caches in $PAI_ROOT (kept for this worker's lifetime)"
  fi
  export PAI_ROOT
  mkdir -p "$PAI_ROOT/home" "$PAI_ROOT/envs" "$PAI_ROOT/pip-cache" || {
    echo "ERROR: cannot create $PAI_ROOT" >&2
    return 70
  }

  # Identity. getpass.getuser() (torch, wandb) raises KeyError without LOGNAME/USER for a uid with no passwd
  # entry. HOME on the volume keeps ~/.cache/ov, ~/.nv/ComputeCache, ~/.local/share/ov and ~/.cache/torch
  # across sessions.
  local name
  name="$(id -un 2>/dev/null)" || name="uid$(id -u)"
  export USER="$name" LOGNAME="$name"
  export HOME="$PAI_ROOT/home"
  export XDG_CACHE_HOME="$HOME/.cache"
  export TORCH_HOME="$HOME/.cache/torch"
  export PIP_CACHE_DIR="$PAI_ROOT/pip-cache"
  # The queue environment sets HF_HOME to its model cache when it has one.
  export HF_HOME="${HF_HOME:-$HOME/.cache/huggingface}"
  export WANDB_MODE="${WANDB_MODE:-disabled}"
  # Kit writes a lot of __pycache__; keep it off the shared conda environment.
  export PYTHONPYCACHEPREFIX="$PAI_ROOT/pycache"   # not shared /tmp: another user could plant .pyc files
  mkdir -p "$XDG_CACHE_HOME" "$PYTHONPYCACHEPREFIX" 2>/dev/null || true

  local base_py
  base_py="$(command -v python || true)"
  if [ -z "$base_py" ]; then
    echo "ERROR: no python on PATH: run inside the conda queue environment." >&2
    return 70
  fi
  # Headless settings and the customer's license choice, when the environment has Isaac Sim.
  if "$base_py" -c 'import importlib.util, sys; sys.exit(0 if importlib.util.find_spec("isaacsim") else 1)' 2>/dev/null; then
    pai_nvidia_license
    # --headless alone gives no cameras; ENABLE_CAMERAS selects the rendering kit.
    export HEADLESS="${HEADLESS:-1}"
    export ENABLE_CAMERAS="${ENABLE_CAMERAS:-1}"
    pai_log "Isaac Sim conda environment: $base_py"
  fi

  local req="${PAI_REQUIREMENTS_FILE:-}"
  if [ -z "$req" ] || [ ! -s "$req" ]; then
    pai_log "no requirements file: running on the conda environment's Python"
    return 0
  fi
  # The venv is keyed on base_py, whose path names the conda environment (its hash changes with its packages).
  local out rc capture
  capture="$(mktemp "${TMPDIR:-/tmp}/pai-setup.XXXXXX")"
  "$base_py" -I "$script_dir/runtime_setup.py" ensure \
      --root "$PAI_ROOT/envs" --python "$base_py" --requirements "$req" \
      2>&1 | tee "$capture"
  rc="${PIPESTATUS[0]}"
  out="$(tail -1 "$capture")"
  rm -f "$capture"
  if [ "$rc" -ne 0 ] || [ "${out#PAI_ENV_DIR=}" = "$out" ]; then
    echo "ERROR: could not build the workload's Python environment (see [runtime] lines above)." >&2
    return 70
  fi
  # shellcheck disable=SC1091
  source "${out#PAI_ENV_DIR=}/activate.sh"
  pai_log "environment: $PAI_ENV_DIR"
  return 0
}
