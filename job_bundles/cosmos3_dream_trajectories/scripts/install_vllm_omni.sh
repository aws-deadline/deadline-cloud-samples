#!/usr/bin/env bash
# Install vLLM-Omni into a venv layered on the queue's conda environment, once
# per worker, and publish where it is to the rest of the session.
#
# vLLM and vLLM-Omni ship as PyPI wheels only, so the conda environment supplies
# Python, uv, ffmpeg and gcc, and this script pip-installs the rest. Every
# native wheel in the closure is tagged manylinux_2_31 or older, which the
# glibc 2.34 on Amazon Linux 2023 satisfies, so no container is needed.
#
# The venv is NOT written into the conda environment. The queue environment
# caches and shares that environment between jobs, so modifying it would leak
# this job's packages into the next one. The venv lives under the cache root
# instead, keyed by the package list and the Python version, so a later session
# on the same worker (step 2 is a separate session from step 1) reuses it.
#
# The venv's interpreter is a uv-managed Python stored under the cache root, not
# the conda environment's. A conda queue environment can create its
# environment inside the session directory, so its interpreter path changes
# every session and is deleted when the session ends. A venv built on it would
# point at a missing interpreter, and keying on that path would never reuse.
#
# Usage: install_vllm_omni.sh <pip-packages> <cache-root> <session-dir>
#
# An empty <cache-root> means the fleet's persistent volume when it has one
# (Deadline Cloud sets DEADLINE_PERSISTENT_MOUNT), otherwise /var/tmp on the
# root volume. Only the persistent volume survives worker replacement.
#
# Prints `openjd_env:` lines so the step's later environments and tasks inherit:
#   COSMOS3_VENV   the venv holding vllm
#   HF_HOME        the Hugging Face cache, beside the venv
#   TMPDIR         a scratch directory in the session

set -euo pipefail

PACKAGES="${1:?pip packages required}"
CACHE_ROOT="${2:-}"
SESSION_DIR="${3:?session dir required}"

log() { echo "[install_vllm_omni] $*"; }
fail() { echo "openjd_fail: $*" >&2; exit 1; }

PYTHON="$(command -v python3 || true)"
[ -n "$PYTHON" ] || fail "python3 is not on PATH. The queue's conda queue environment
did not activate an environment; check that CondaPackages includes python."
command -v uv >/dev/null 2>&1 || fail "uv is not on PATH. Add uv to CondaPackages."
command -v flock >/dev/null 2>&1 || fail "flock is not on PATH; it ships with util-linux."

# /tmp on a service-managed worker is a 16 GiB tmpfs, which also counts against
# RAM. A torch + vLLM install unpacks well over that, and the server's own
# scratch belongs on disk too, so point every temporary directory at the
# session directory, which is on the root volume.
export TMPDIR="${SESSION_DIR}/tmp"
mkdir -p "$TMPDIR"
echo "openjd_env: TMPDIR=${TMPDIR}"

if [ -z "$CACHE_ROOT" ]; then
    CACHE_ROOT="${DEADLINE_PERSISTENT_MOUNT:-/var/tmp}/cosmos3"
fi
log "cache root: ${CACHE_ROOT}"
mkdir -p "$CACHE_ROOT" || fail "cannot create the cache root ${CACHE_ROOT}"
[ -w "$CACHE_ROOT" ] || fail "the cache root ${CACHE_ROOT} is not writable by $(id -un)"

# The uv download cache sits beside the venvs so uv can hardlink from it, and
# off /tmp for the reason above.
export UV_CACHE_DIR="${CACHE_ROOT}/uv-cache"
export UV_LINK_MODE=hardlink
export PIP_CACHE_DIR="${CACHE_ROOT}/pip-cache"
export UV_PYTHON_INSTALL_DIR="${CACHE_ROOT}/python"

# Match the conda environment's Python version, so the bundled scripts and the
# server agree, but not its path.
PY_VERSION=$("$PYTHON" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
KEY=$(printf '%s|%s' "$PACKAGES" "$PY_VERSION" | sha256sum | cut -c1-16)
VENV="${CACHE_ROOT}/venvs/vllm-omni-${KEY}"
mkdir -p "${CACHE_ROOT}/venvs"
log "python ${PY_VERSION} (uv-managed, under ${UV_PYTHON_INSTALL_DIR})"
log "packages: ${PACKAGES}"
log "venv: ${VENV}"

# Two sessions on one multi-GPU worker can start together. The lock makes the
# second wait for the first install instead of racing it into the same venv.
exec 9>"${VENV}.lock"
flock 9

# The marker is written last, so a session killed mid-install leaves a venv
# without it, and the next session rebuilds from scratch. A venv cannot be built
# elsewhere and moved into place: its scripts embed their absolute path.
# A venv whose interpreter no longer runs, for example because the managed
# Python under the cache root was removed, is rebuilt rather than reused.
if [ -f "${VENV}/.complete" ] && "${VENV}/bin/python" -c 'pass' 2>/dev/null; then
    log "reusing the installed venv"
else
    rm -rf "$VENV"
    log "creating the venv; the first install downloads several GB of wheels"
    uv venv --python "$PY_VERSION" --python-preference only-managed "$VENV"
    # Word splitting is intended: PACKAGES is a space-separated requirement list.
    # shellcheck disable=SC2086
    uv pip install --python "${VENV}/bin/python" $PACKAGES
    touch "${VENV}/.complete"
    log "installed"
fi

[ -x "${VENV}/bin/vllm" ] || fail "${VENV}/bin/vllm is missing after the install.
The package list must include vllm and vllm-omni: ${PACKAGES}"
"${VENV}/bin/python" -c 'import vllm_omni' \
    || fail "vllm_omni does not import from ${VENV}. See the error above."

flock -u 9

echo "openjd_env: COSMOS3_VENV=${VENV}"
mkdir -p "${CACHE_ROOT}/hf"
echo "openjd_env: HF_HOME=${CACHE_ROOT}/hf"
log "HF_HOME=${CACHE_ROOT}/hf"
