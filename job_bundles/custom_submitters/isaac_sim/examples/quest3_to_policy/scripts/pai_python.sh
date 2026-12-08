#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# `python3` for the step scripts' own helpers, with the runtime layer applied.
#
# A public image need not have python3 on PATH: nvcr.io/nvidia/isaac-lab keeps
# its interpreter under /isaac-sim/kit/python, and the old custom image only
# worked because it added that to PATH. This finds the same interpreter the
# workload commands use: the cached venv's (through the Isaac python shim), else
# Isaac's own, else the image's python3.
#
#   bash pai_python.sh SCRIPT.py [ARG ...]
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=runtime_env.sh
source "$HERE/runtime_env.sh"
# Setup chatter goes to stderr so a helper's stdout stays its own.
pai_runtime_init "$HERE" >&2 || exit 70
if [ -n "${PAI_ISAAC_SIM:-}" ] && [ -z "${PAI_ENV_DIR:-}" ]; then
  # python.sh turns every failure into exit 1; record the real code instead.
  PAI_RC_FILE="$(mktemp "${TMPDIR:-/tmp}/pai-rc.XXXXXX")" || exit 70
  export PAI_RC_FILE
  rec="$(mktemp "${TMPDIR:-/tmp}/pai-python-rc.XXXXXX")" || exit 70
  printf '#!/bin/bash\n%q "$@"\nrc=$?\necho "$rc" > "$PAI_RC_FILE"\nexit "$rc"\n' \
    "${PYTHONEXE:-$PAI_ISAAC_SIM/kit/python/bin/python3}" > "$rec"
  chmod +x "$rec"
  PYTHONEXE="$rec" "$PAI_ISAAC_SIM/python.sh" "$@"
  rc=$?
  [ -s "$PAI_RC_FILE" ] && rc="$(cat "$PAI_RC_FILE")"
  rm -f "$PAI_RC_FILE" "$rec"
  exit "$rc"
fi
PY="$(command -v python3 || command -v python || true)"
if [ -z "$PY" ]; then
  echo "ERROR: no python3 in this image or its runtime environment." >&2
  exit 70
fi
exec "$PY" "$@"
