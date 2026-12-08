#!/usr/bin/env bash
# AUGURY — build the training bundle locally, so instance time is GPU time.
#
# Ships exactly what the run needs and nothing else: the behaviour corpus, the
# images it references (not the 15 GB gallery), the frozen contract, the training
# and evaluation scripts, the gate's approval hash, and a sha256 manifest.
#
# Usage:
#   scripts/train/cloud/package.sh [outdir]
# Output:
#   dist/augury-gauge-<sha256>.tar.gz
#   dist/augury-gauge-<sha256>.sha256
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$ROOT"

PY="${PY:-}"
if [ -z "$PY" ]; then
  if [ -x ".venv-augury/bin/python" ]; then PY=".venv-augury/bin/python"; else PY="python3"; fi
fi

TRAIN="data/training/behavior/train.jsonl"
VAL="data/training/behavior/val.jsonl"
OUTDIR="${1:-dist}"

[[ -f "$TRAIN" ]] || { echo "missing $TRAIN — build it and run scripts/qa/gate.sh" >&2; exit 1; }
[[ -f "$VAL" ]]   || { echo "missing $VAL" >&2; exit 1; }

# The gate must have approved this exact corpus.
bash scripts/qa/gate.sh "$TRAIN" >/dev/null
SHA="$(cat data/reports/behavior-train.sha256)"
ACTUAL="$("$PY" - "$TRAIN" <<'PY'
import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as fh:
    for chunk in iter(lambda: fh.read(1 << 20), b""):
        h.update(chunk)
print(h.hexdigest())
PY
)"
[[ "$SHA" == "$ACTUAL" ]] || { echo "corpus changed since the gate ran" >&2; exit 1; }

mkdir -p "$OUTDIR"
LIST="$(mktemp)"
trap 'rm -f "$LIST"' EXIT

# 1. images actually referenced by the corpus
"$PY" - "$TRAIN" "$VAL" >> "$LIST" <<'PY'
import json, sys
seen = set()
for path in sys.argv[1:]:
    for line in open(path):
        row = json.loads(line)
        for p in row.get("images") or []:
            seen.add(p)
for p in sorted(seen):
    print(p)
PY

# 2. everything else the run needs
cat >> "$LIST" <<'EOF'
data/training/behavior/train.jsonl
data/training/behavior/val.jsonl
data/training/eval/manifest-v2.json
data/training/eval/conversations-v2.jsonl
data/training/eval/uncertainty-v2.jsonl
data/reports/behavior-train.sha256
data/research/database-merged.json
data/vision/canonical_map.json
scripts/train/cloud/train_sft.py
scripts/train/cloud/gauge.sh
scripts/train/cloud/gauge_verdict.py
scripts/train/cloud/merge_lora.py
scripts/train/cloud/post_train.sh
scripts/qa/common.py
scripts/qa/dataset_audit.py
scripts/qa/decontaminate.py
scripts/qa/fix_answer_defects.py
scripts/qa/gate.sh
scripts/build/build_refusal_v3.py
scripts/build/build_behavior_mix.py
scripts/eval_conversation.py
scripts/eval_recall.py
scripts/grounding.py
scripts/verify_claims.py
scripts/management_guard.py
scripts/species_lookup.py
scripts/serve_augury.py
scripts/freeze_eval_manifest_v2.py
docs/GAUGE-2026-12.md
EOF

# 3. only files that exist; report the rest as missing rather than failing late
MISSING=0
while IFS= read -r f; do
  [[ -e "$f" ]] || { echo "  missing: $f"; MISSING=$((MISSING+1)); }
done < "$LIST"
[[ "$MISSING" -eq 0 ]] || { echo "$MISSING required file(s) missing" >&2; exit 1; }

ARCHIVE="$OUTDIR/augury-gauge-${SHA:0:12}.tar.gz"
tar -czf "$ARCHIVE" -T "$LIST"
( cd "$OUTDIR" && sha256sum "$(basename "$ARCHIVE")" > "$(basename "$ARCHIVE").sha256" )

echo "bundle:  $ARCHIVE ($(du -h "$ARCHIVE" | cut -f1))"
echo "sha256:  $(cat "$ARCHIVE.sha256")"
echo "corpus:  $SHA"
echo "files:   $(wc -l < "$LIST")"
