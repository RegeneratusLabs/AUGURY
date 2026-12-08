#!/usr/bin/env bash
# AUGURY — the gauge. One full-parameter epoch on the rebuilt corpus, then the
# v2 probe. This is the only GPU spend before the decision; it answers:
#
#   1. do the behaviour lanes move G3 and G5 without breaking G1?
#   2. does full fine-tuning fit the card?
#
# The stop rule is pre-registered in docs/GAUGE-2026-12.md and applied by
# gauge_verdict.py at the end. Run it on the rented instance, from the unpacked
# bundle:
#
#   bash scripts/train/cloud/gauge.sh
#
# Env: BASE_MODEL (default openbmb/MiniCPM-V-4.7-1B), HF_TOKEN, EPOCHS (1).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$ROOT"

BASE_MODEL="${BASE_MODEL:-openbmb/MiniCPM-V-4.7-1B}"
EPOCHS="${EPOCHS:-1}"
OUT="runs/gauge"
LOG="runs/gauge-train.log"
PORT="${PORT:-8081}"

log() { printf '\n[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

# ── 1. the corpus is the one the gate approved ──────────────────────────────
log "verifying corpus"
EXPECTED="$(cat data/reports/behavior-train.sha256 2>/dev/null || true)"
ACTUAL="$(python3 - <<'PY'
import hashlib
h = hashlib.sha256()
with open("data/training/behavior/train.jsonl", "rb") as fh:
    for chunk in iter(lambda: fh.read(1 << 20), b""):
        h.update(chunk)
print(h.hexdigest())
PY
)"
[[ -n "$EXPECTED" && "$EXPECTED" == "$ACTUAL" ]] || \
  die "corpus hash mismatch (expected ${EXPECTED:-none}, got $ACTUAL)"

# ── 2. the gate must pass on this machine too ───────────────────────────────
log "gate"
SKIP_CONTRACT=1 bash scripts/qa/gate.sh data/training/behavior/train.jsonl

# ── 2b. python deps the model needs ─────────────────────────────────────────
if ! python3 -c "import torch, transformers, peft, PIL" >/dev/null 2>&1; then
  log "installing torch/transformers/peft (the image may already have torch)"
  python3 -m pip install -q "torch" "transformers>=5.18" "peft" "accelerate" "pillow"
fi
python3 -c "import torch; print('torch', torch.__version__, 'cuda', torch.cuda.is_available())"
python3 -c "import transformers; print('transformers', transformers.__version__)"

# ── 3. base model ───────────────────────────────────────────────────────────
if [[ ! -f models/base/config.json ]]; then
  log "downloading $BASE_MODEL"
  mkdir -p models/base
  python3 - "$BASE_MODEL" <<'PY'
import sys
from huggingface_hub import snapshot_download
snapshot_download(sys.argv[1], local_dir="models/base",
                  allow_patterns=["*.json", "*.safetensors", "*.model",
                                  "*.py", "*.jinja", "*.txt"])
PY
fi

# ── 4. one epoch, full parameter ────────────────────────────────────────────
log "training: full FT, $EPOCHS epoch(s)"
mkdir -p runs
python3 scripts/train/cloud/train_sft.py \
  --jsonl data/training/behavior/train.jsonl \
  --model models/base \
  --out "$OUT" \
  --method full \
  --epochs "$EPOCHS" \
  --cutoff 2048 \
  --batch 1 \
  --accum 8 \
  --lr 5e-6 \
  --log "$LOG"

# ── 5. serve the merged weights ─────────────────────────────────────────────
log "serving $OUT on :$PORT"
python3 scripts/serve_augury.py --model "$OUT" --port "$PORT" > runs/gauge-serve.log 2>&1 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT

for i in $(seq 1 120); do
  if curl -sf "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 \
     || curl -sf "http://127.0.0.1:$PORT/v1/models" >/dev/null 2>&1; then
    log "server up after ${i}s"; break
  fi
  sleep 1
done
curl -sf "http://127.0.0.1:$PORT/v1/models" >/dev/null || die "server never came up"

# ── 6. the probe (no field photos: that set is pending and not gauge-critical) ─
log "evaluating on the v2 probe"
python3 scripts/eval_conversation.py \
  --base-url "http://127.0.0.1:$PORT" \
  --manifest data/training/eval/manifest-v2.json \
  --skip-field-photos \
  --out data/reports/gauge.json

# ── 7. pre-registered verdict ───────────────────────────────────────────────
python3 scripts/train/cloud/gauge_verdict.py data/reports/gauge.json \
  | tee runs/gauge-verdict.txt
