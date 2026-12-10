# shellcheck shell=bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Sourced by the GR00T steps: downloads the Isaac-GR00T code and the model once per worker (gr00t_fetch.py)
# and sets their paths in the calling shell. Needs PAI_SCRIPT_DIR.
#
#   gr00t_fetch_code WORKLOAD OUTPUT_DIR PHASE COMMIT_FILE                    -> CODE
#   gr00t_fetch_model WORKLOAD OUTPUT_DIR PHASE MODEL_ID_FILE REVISION_FILE \
#       BACKBONE_ID_FILE BACKBONE_REVISION_FILE                             -> WEIGHTS, BACKBONE (needs CODE)
#
# The *_FILE arguments are embedded files holding the parameter text, never interpolated into a shell.

gr00t_fetch_code() {
  local env_file
  env_file="$(mktemp "${TMPDIR:-/tmp}/gr00t_code.XXXXXX")"
  bash "$PAI_SCRIPT_DIR/run_step.sh" --workload "$1" --phase "$3" --output-dir "$2" --timeout 1800 \
    -- python "$PAI_SCRIPT_DIR/gr00t_fetch.py" code --commit-file "$4" --out-file "$env_file"
  CODE="$(sed -n 's/^CODE=//p' "$env_file")"
  rm -f "$env_file"
}

gr00t_fetch_model() {
  local env_file
  env_file="$(mktemp "${TMPDIR:-/tmp}/gr00t_model.XXXXXX")"
  bash "$PAI_SCRIPT_DIR/run_step.sh" --workload "$1" --phase "$3" --output-dir "$2" --timeout 3600 \
    -- bash "$PAI_SCRIPT_DIR/gr00t_run.sh" --code-dir "$CODE" --online \
    -- python "$PAI_SCRIPT_DIR/gr00t_fetch.py" model --model-id-file "$4" --revision-file "$5" \
         --backbone-id-file "$6" --backbone-revision-file "$7" --out-file "$env_file"
  unset HF_TOKEN   # only the download needs it
  WEIGHTS="$(sed -n 's/^WEIGHTS=//p' "$env_file")"
  BACKBONE="$(sed -n 's/^BACKBONE=//p' "$env_file")"
  rm -f "$env_file"
}
