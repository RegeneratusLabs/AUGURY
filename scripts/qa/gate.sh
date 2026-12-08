#!/usr/bin/env bash
# AUGURY — the data gate wall.
#
# Nothing may be packaged for training unless this script exits 0. It checks the
# frozen contract, audits the corpus against it, and refuses a corpus that leaks
# a contract species or an eval prompt. The corpus sha256 it prints is the one
# the training package must carry.
#
# Usage:
#   scripts/qa/gate.sh [corpus]        # default: data/training/behavior/train.jsonl
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PY="${PY:-}"
if [ -z "$PY" ]; then
  if [ -x ".venv-augury/bin/python" ]; then PY=".venv-augury/bin/python"; else PY="python3"; fi
fi

CORPUS="${1:-data/training/behavior/train.jsonl}"
VAL="${CORPUS%/*}/val.jsonl"
HOLDOUT="data/training/knowledge/holdout.jsonl"
MANIFEST="data/training/eval/manifest-v2.json"
REPORT_DIR="data/reports"

if [ ! -f "$CORPUS" ]; then
  echo "[gate] FAIL: no corpus at $CORPUS" >&2
  exit 1
fi

echo "[gate] contract"
"$PY" scripts/freeze_eval_manifest_v2.py --check

echo "[gate] audit  ($CORPUS)"
"$PY" scripts/qa/dataset_audit.py \
  --corpus "$CORPUS" \
  --holdout "$HOLDOUT" \
  --manifest "$MANIFEST" \
  --val "$VAL" \
  --report "$REPORT_DIR/audit-behavior.json" \
  --fail-on-breach

echo "[gate] decontamination"
"$PY" scripts/qa/decontaminate.py \
  --corpus "$CORPUS" \
  --holdout "$HOLDOUT" \
  --manifest "$MANIFEST" \
  --report "$REPORT_DIR/decon-behavior.json" \
  --fail-on-leak

SHA="$("$PY" - "$CORPUS" <<'PY'
import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as fh:
    for chunk in iter(lambda: fh.read(1 << 20), b""):
        h.update(chunk)
print(h.hexdigest())
PY
)"
ROWS="$(wc -l < "$CORPUS")"
echo "[gate] PASS: $ROWS rows, sha256 $SHA"
echo "$SHA" > "$REPORT_DIR/behavior-train.sha256"
