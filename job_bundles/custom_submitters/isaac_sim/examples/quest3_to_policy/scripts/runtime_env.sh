# shellcheck shell=bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The runtime layer: turns a PUBLIC, unmodified image into one the workloads can
# run in. Sourced (not executed) by run_step.sh, so its exports reach the task
# command.
#
#   pai_runtime_init SCRIPT_DIR
#
# What a custom Isaac Sim image would bake, and
# where each item lives now:
#
#   ENV HOME=/tmp/isaac-home         -> HOME on the persistent volume, below
#   chmod a+rx /isaac-sim,           -> not needed: tasks run as container root
#   chmod -R a+rwX kit/{cache,...}      (--user 0:0, mapped to the host job user)
#   isaac-env shim (entrypoint       -> pai_isaac_env, below
#     exports + setup_python_env.sh)
#   /usr/local/bin/python shim       -> <env>/shim/python (runtime_setup.py)
#   ENV ACCEPT_EULA/PRIVACY_CONSENT/ -> pai_nvidia_license: EULA only when the customer accepts it
#     HEADLESS/ENABLE_CAMERAS
#   ENV PYTHONPYCACHEPREFIX          -> exported below
#   LeRobot, ffmpeg, X11             -> the workload's requirements file, built
#                                       by runtime_setup.py into a cached venv
#
# The image ENTRYPOINT never runs (the queue environment starts the container
# with --entrypoint /bin/sh and docker-execs every action). For
# nvcr.io/nvidia/isaac-lab:2.3.2 that entrypoint is /isaac-sim/runheadless.sh,
# which only gates on ACCEPT_EULA (license.sh), prints the privacy notice and
# starts the WebRTC streaming app, so there is nothing of it to keep. The
# environment Isaac Python needs comes from /isaac-sim/python.sh instead:
# CARB_APP_PATH, ISAAC_PATH, EXP_PATH and `source setup_python_env.sh` (here, for
# every command), plus RESOURCE_NAME, LD_PRELOAD=kit/libcarb.so and
# vulkan_check.sh (through the python shim, for python commands only, as in the
# old image).
#
# Overrides (tests, odd fleets): DEADLINE_PAI_ROOT replaces the persistent-volume
# root; DEADLINE_PAI_RUNTIME=off skips this layer entirely, for an image that
# already bakes everything.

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

pai_isaac_env() {
  # Same exports as Isaac Sim's python.sh and the old image's isaac-env shim.
  local isaac_sim="$1"
  export CARB_APP_PATH="$isaac_sim/kit"
  export ISAAC_PATH="$isaac_sim"
  export EXP_PATH="$isaac_sim/apps"
  # setup_python_env.sh expands $PYTHONPATH / $LD_LIBRARY_PATH unguarded, which
  # aborts a `set -u` caller when they are unset.
  local had_u=0
  case "$-" in *u*) had_u=1; set +u ;; esac
  # shellcheck disable=SC1091
  source "$isaac_sim/setup_python_env.sh"
  [ "$had_u" -eq 1 ] && set -u
  # The old image's ENV lines, except the EULA, which only the customer accepts.
  pai_nvidia_license
  # --headless alone gives no cameras; ENABLE_CAMERAS selects the rendering kit.
  export HEADLESS="${HEADLESS:-1}"
  export ENABLE_CAMERAS="${ENABLE_CAMERAS:-1}"
}

pai_kit_cache() {
  # Kit writes its shader and derived-data caches into the INSTALL tree
  # (kit/cache), not HOME, and the container is --rm. Point it at the volume,
  # one directory per image, since the caches are version specific. This is the
  # a warm cache saves minutes of cold boot.
  local isaac_sim="$1" image_key="$2"
  local target="$PAI_ROOT/kit-cache/$image_key"
  local link="$isaac_sim/kit/cache"
  mkdir -p "$target" 2>/dev/null || { pai_log "WARNING: cannot create $target; Kit cache stays cold"; return 0; }
  if [ -L "$link" ] && [ "$(readlink "$link")" = "$target" ]; then
    :
  elif rm -rf "$link" 2>/dev/null && ln -s "$target" "$link" 2>/dev/null; then
    :
  else
    pai_log "WARNING: cannot link $link to $target (not root?); Kit cache stays cold"
    return 0
  fi
  if [ -n "$(find "$target" -type f 2>/dev/null | head -1)" ]; then
    pai_log "Kit cache: WARM ($target)"
  else
    pai_log "Kit cache: COLD ($target): expect a slow first Kit boot"
  fi
}

pai_runtime_init() {
  local script_dir="$1"
  if [ "${DEADLINE_PAI_RUNTIME:-on}" = "off" ]; then
    pai_log "DEADLINE_PAI_RUNTIME=off: using the image as is"
    return 0
  fi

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
      PAI_ROOT="${TMPDIR:-/tmp}/deadline-physical-ai"
    fi
    pai_log "no persistent volume: caches in $PAI_ROOT (kept for this worker's lifetime)"
  fi
  export PAI_ROOT
  mkdir -p "$PAI_ROOT/home" "$PAI_ROOT/envs" "$PAI_ROOT/pip-cache" || {
    echo "ERROR: cannot create $PAI_ROOT" >&2
    return 70
  }

  # Identity. Tasks run as container root (--user 0:0), so these resolve to
  # root, but an image run under another uid has no passwd entry, and
  # getpass.getuser() (torch, wandb) raises KeyError without LOGNAME/USER.
  # HOME on the volume keeps ~/.cache/ov, ~/.nv/ComputeCache,
  # ~/.local/share/ov and ~/.cache/torch (ACT's ResNet-18 weights) across
  # sessions; an unknown uid would otherwise get an unwritable HOME=/.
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
  # Kit writes a lot of __pycache__; keep it off read-only image paths.
  export PYTHONPYCACHEPREFIX="${PYTHONPYCACHEPREFIX:-/tmp/pycache}"
  mkdir -p "$XDG_CACHE_HOME" "$PYTHONPYCACHEPREFIX" 2>/dev/null || true

  local image="${DEADLINE_DOCKER_IMAGE:-}" image_id="${DEADLINE_DOCKER_IMAGE_ID:-}"
  # No image in a Conda queue environment session: key the cached venv on the conda environment instead, whose
  # name (hashname_<channels+packages hash> for NamedCondaEnv AUTOMATIC) changes with the packages it holds.
  if [ -z "$image" ] && [ -z "$image_id" ] && [ -n "${CONDA_PREFIX:-}" ]; then
    image="conda:$(basename "$CONDA_PREFIX")"
  fi
  local image_key
  image_key="$(printf '%s' "${image_id:-${image:-unknown}}" | sed 's/^sha256://' | tr -c 'A-Za-z0-9._-' '_' | cut -c1-40)"

  local isaac_sim="" base_py=""
  local candidate="${ISAACSIM_ROOT_PATH:-/isaac-sim}"
  if [ -f "$candidate/python.sh" ] && [ -f "$candidate/setup_python_env.sh" ]; then
    isaac_sim="$candidate"
    pai_isaac_env "$isaac_sim"
    pai_kit_cache "$isaac_sim" "$image_key"
    base_py="$isaac_sim/kit/python/bin/python3"
    export PAI_ISAAC_SIM="$isaac_sim"
    pai_log "Isaac Sim image: $isaac_sim"
  else
    base_py="$(command -v python3 || command -v python || true)"
    # A Conda queue environment session (the isaacsim / isaaclab conda packages): no image, but the same Isaac Sim,
    # so apply the headless settings and the customer's license choice, as pai_isaac_env does for the image.
    if [ -n "$base_py" ] && "$base_py" -c 'import importlib.util, sys; sys.exit(0 if importlib.util.find_spec("isaacsim") else 1)' 2>/dev/null; then
      pai_nvidia_license
      export HEADLESS="${HEADLESS:-1}"
      export ENABLE_CAMERAS="${ENABLE_CAMERAS:-1}"
      pai_log "Isaac Sim conda environment: $base_py"
    fi
  fi

  # run_step.sh points PAI_REQUIREMENTS_FILE at requirements/<workload>.txt, so
  # a bundle can carry one requirements set per stage.
  local req="${PAI_REQUIREMENTS_FILE:-$script_dir/workload_requirements.txt}"
  if [ ! -s "$req" ]; then
    pai_log "no workload_requirements.txt: running on the image's own Python"
    return 0
  fi
  if [ -z "$base_py" ] || [ ! -x "$base_py" ]; then
    echo "ERROR: the image has no python3, so the workload's requirements cannot be installed." >&2
    return 70
  fi
  local out rc capture
  capture="$(mktemp "${TMPDIR:-/tmp}/pai-setup.XXXXXX")"
  "$base_py" -I "$script_dir/runtime_setup.py" ensure \
      --root "$PAI_ROOT/envs" --image "$image" --image-id "$image_id" \
      --python "$base_py" --requirements "$req" --isaac-sim "$isaac_sim" \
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
