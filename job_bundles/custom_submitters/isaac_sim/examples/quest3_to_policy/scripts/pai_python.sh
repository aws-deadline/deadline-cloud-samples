#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# `python` for the step scripts' own helpers, with the runtime layer applied
# (the cached venv when PAI_REQUIREMENTS_FILE names one, else the conda
# environment's python).
#
#   bash pai_python.sh SCRIPT.py [ARG ...]
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=runtime_env.sh
source "$HERE/runtime_env.sh"
# Setup chatter goes to stderr so a helper's stdout stays its own.
pai_runtime_init "$HERE" >&2 || exit 70
exec python "$@"
