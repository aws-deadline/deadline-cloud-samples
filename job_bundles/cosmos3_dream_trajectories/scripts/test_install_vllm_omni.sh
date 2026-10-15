#!/usr/bin/env bash
# Tests for install_vllm_omni.sh, with uv stubbed so nothing is downloaded.
#
#   bash scripts/test_install_vllm_omni.sh
#
# On macOS, flock and sha256sum are absent, so they are stubbed too.

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/install_vllm_omni.sh"
STUBS="$(mktemp -d)"
WORK="$(mktemp -d)"
trap 'rm -rf "$STUBS" "$WORK"' EXIT
REAL_PATH="$PATH"
PASS=0
FAIL=0

check() {
    local label="$1" ok="$2"
    if [ "$ok" = "1" ]; then
        echo "ok    $label"; PASS=$((PASS + 1))
    else
        echo "FAIL  $label"; printf '%s\n' "$OUT" | sed 's/^/        /' | head -8
        FAIL=$((FAIL + 1))
    fi
}

# uv venv DIR creates a fake venv; uv pip install writes bin/vllm, and counts
# installs so the reuse path can be asserted.
cat > "$STUBS/uv" <<EOF
#!/usr/bin/env bash
echo "\$*" >> "$WORK/uv-args"
case "\$1" in
    venv) dir="\${@: -1}"; mkdir -p "\$dir/bin"
          printf '#!/bin/sh\nexit 0\n' > "\$dir/bin/python"; chmod +x "\$dir/bin/python" ;;
    pip)  py="\$4"; dir="\$(dirname "\$(dirname "\$py")")"
          [ -n "\${UV_STUB_FAIL:-}" ] && { echo "stub uv: resolution failed" >&2; exit 2; }
          [ -n "\${UV_STUB_NO_VLLM:-}" ] || { printf '#!/bin/sh\n' > "\$dir/bin/vllm"; chmod +x "\$dir/bin/vllm"; }
          echo x >> "$WORK/installs" ;;
esac
EOF
chmod +x "$STUBS/uv"
command -v flock >/dev/null 2>&1 || { printf '#!/bin/sh\nexit 0\n' > "$STUBS/flock"; chmod +x "$STUBS/flock"; }
command -v sha256sum >/dev/null 2>&1 || { printf '#!/bin/sh\nshasum -a 256 "$@"\n' > "$STUBS/sha256sum"; chmod +x "$STUBS/sha256sum"; }

run() { OUT=$(cd "$WORK" && env PATH="$STUBS:$REAL_PATH" "$@" bash "$SCRIPT" \
              "vllm==1 vllm-omni==1" "$WORK/cache" "$WORK/sess" 2>&1); RC=$?; }

run
check "a first install succeeds" "$([ "$RC" -eq 0 ] && echo 1)"
check "publishes COSMOS3_VENV" "$(printf '%s' "$OUT" | grep -q "openjd_env: COSMOS3_VENV=$WORK/cache/venvs/vllm-omni-" && echo 1)"
check "publishes HF_HOME beside the venv" "$(printf '%s' "$OUT" | grep -q "openjd_env: HF_HOME=$WORK/cache/hf" && echo 1)"
check "moves TMPDIR off /tmp into the session" "$(printf '%s' "$OUT" | grep -q "openjd_env: TMPDIR=$WORK/sess/tmp" && echo 1)"

run
check "a second session reuses the venv" "$(printf '%s' "$OUT" | grep -q "reusing the installed venv" && [ "$(wc -l < "$WORK/installs" | tr -d ' ')" = 1 ] && echo 1)"

for VENV in "$WORK"/cache/venvs/vllm-omni-*; do [ -d "$VENV" ] && break; done
rm -f "$VENV/.complete"
run
check "a venv without its marker is rebuilt" "$(printf '%s' "$OUT" | grep -q "creating the venv" && echo 1)"

rm -rf "$WORK/cache"
run UV_STUB_FAIL=1
check "a failed pip install fails the action" "$([ "$RC" -ne 0 ] && echo 1)"
check "and leaves no completion marker" "$([ -z "$(ls "$WORK"/cache/venvs/*/.complete 2>/dev/null)" ] && echo 1)"

rm -rf "$WORK/cache"
run UV_STUB_NO_VLLM=1
check "a package list without vllm is reported" "$([ "$RC" -ne 0 ] && printf '%s' "$OUT" | grep -q "bin/vllm is missing" && echo 1)"

OUT=$(cd "$WORK" && PATH="$(dirname "$(command -v python3)"):/usr/bin:/bin" bash "$SCRIPT" "vllm" "$WORK/c2" "$WORK/s2" 2>&1); RC=$?
if command -v uv >/dev/null 2>&1 && [ "$(dirname "$(command -v uv)")" = "$(dirname "$(command -v python3)")" ]; then
    echo "skip  a missing uv is reported (uv is beside python3 here)"
else
    check "a missing uv is reported" "$([ "$RC" -ne 0 ] && printf '%s' "$OUT" | grep -q "uv is not on PATH" && echo 1)"
fi

# The conda queue environment can put its interpreter inside the session
# directory, so each session sees a different python3 path. The venv must be
# keyed on the version only and built on a uv-managed Python, or every session
# rebuilds and leaves a venv pointing at a deleted interpreter.
rm -rf "$WORK/cache" "$WORK/installs" "$WORK/uv-args"
REAL_PY="$(command -v python3)"
run_session() {
    mkdir -p "$WORK/$1/.env/bin"
    ln -sf "$REAL_PY" "$WORK/$1/.env/bin/python3"
    (cd "$WORK" && env PATH="$WORK/$1/.env/bin:$STUBS:$REAL_PATH" bash "$SCRIPT" \
        "vllm==1 vllm-omni==1" "$WORK/cache" "$WORK/$1" 2>&1)
}
OUT_sessA=$(run_session sessA)
OUT_sessB=$(run_session sessB)
VENV_A=$(printf '%s' "$OUT_sessA" | sed -n 's/^openjd_env: COSMOS3_VENV=//p')
VENV_B=$(printf '%s' "$OUT_sessB" | sed -n 's/^openjd_env: COSMOS3_VENV=//p')
check "two session interpreter paths share one venv" "$([ -n "$VENV_A" ] && [ "$VENV_A" = "$VENV_B" ] && echo 1)"
check "the second session reuses it" "$(printf '%s' "$OUT_sessB" | grep -q "reusing the installed venv" && [ "$(wc -l < "$WORK/installs" | tr -d ' ')" = 1 ] && echo 1)"
check "the venv is built on a uv-managed Python, not the session's" "$(grep -q -- "venv --python 3\.[0-9]* --python-preference only-managed" "$WORK/uv-args" && ! grep -q -- "--python $WORK/sess" "$WORK/uv-args" && echo 1)"
check "managed Pythons are stored under the cache root" "$(printf '%s' "$OUT_sessA" | grep -q "under $WORK/cache/python" && echo 1)"

# A venv whose interpreter no longer runs is rebuilt, not reused.
printf '#!/bin/sh\nexit 127\n' > "$VENV_A/bin/python"
OUT=$(cd "$WORK" && env PATH="$STUBS:$REAL_PATH" bash "$SCRIPT" "vllm==1 vllm-omni==1" "$WORK/cache" "$WORK/sessC" 2>&1)
check "a venv with a broken interpreter is rebuilt" "$(printf '%s' "$OUT" | grep -q "creating the venv" && echo 1)"

echo ""
echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
