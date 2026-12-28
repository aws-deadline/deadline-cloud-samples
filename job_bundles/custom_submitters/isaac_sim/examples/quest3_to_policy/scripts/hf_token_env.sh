#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# onEnter of the HuggingFaceToken step environments: exports HF_TOKEN from the Secrets Manager secret named in the
# file $1, redacted in session logs. An empty file means no token.
set -euo pipefail
SECRET_ID="$(cat "$1")"
if [ -z "$SECRET_ID" ]; then
  echo "No HuggingFaceTokenSecret: Hugging Face downloads are anonymous."
  exit 0
fi
command -v aws >/dev/null || { echo "ERROR: HuggingFaceTokenSecret is set but the AWS CLI is not on PATH" >&2; exit 1; }
RAW="$(aws secretsmanager get-secret-value --secret-id "$SECRET_ID" --query SecretString --output text)" \
  || { echo "ERROR: could not read secret $SECRET_ID (does the queue role allow secretsmanager:GetSecretValue?)" >&2; exit 1; }
# Plain text, or JSON with an HF_TOKEN or token key (or a single key).
TOKEN="$(printf '%s' "$RAW" | python3 -c '
import json, sys
raw = sys.stdin.read().strip()
try:
    d = json.loads(raw)
except ValueError:
    d = raw
if isinstance(d, dict):
    d = d.get("HF_TOKEN") or d.get("token") or (next(iter(d.values())) if len(d) == 1 else "")
print(d if isinstance(d, str) else "")
')"
unset RAW
[ -n "$TOKEN" ] || { echo "ERROR: secret $SECRET_ID holds no token (plain text, or JSON with HF_TOKEN or token)" >&2; exit 1; }
echo "openjd_redacted_env: HF_TOKEN=$TOKEN"
echo "HF_TOKEN set from $SECRET_ID"
