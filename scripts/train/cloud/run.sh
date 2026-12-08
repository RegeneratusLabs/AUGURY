#!/usr/bin/env bash
# AUGURY — MiniCPM-V 4.7 1B fine-tune on a rented GPU (Vast.ai / RunPod / bare box)
#
# Run from the repo root ON THE INSTANCE, with the gallery and the built
# conversations already present (see README.md for the one-line rsync).
#
#   METHOD=lora  ./scripts/train/cloud/run.sh            # cheap baseline (~15 min)
#   METHOD=full  ./scripts/train/cloud/run.sh            # the real fine-tune
#   EXPORT=1 PUSH=1 METHOD=full ./scripts/train/cloud/run.sh
#   ./scripts/train/cloud/run.sh --check                 # validate data, no GPU use
#
# Why these settings exist is in docs/VLM-FINETUNE-PLAN-2026-11-30.md §5; the
# short version: the vision tower stays unfrozen, packing is off, and the visual
# token budget is chosen explicitly (DOWNSAMPLE_MODE), not left to a default.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$ROOT"

METHOD="${METHOD:-lora}"
EXPORT="${EXPORT:-0}"
PUSH="${PUSH:-0}"
BASE_MODEL="${BASE_MODEL:-openbmb/MiniCPM-V-4.7-1B}"
RUN_NAME="${RUN_NAME:-augury-vlm-${METHOD}}"
REPO_ID="${REPO_ID:-RegeneratusLabs/augury-vlm-1b}"
DATA_DIR="data/training/behavior"
YAML_SRC="scripts/train/cloud/train.yaml"
YAML_RUN="scripts/train/cloud/.train.${RUN_NAME}.yaml"

log() { printf '\n[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

# ── preflight ────────────────────────────────────────────────────────────────
log "preflight"
if [[ ! -f data/training/behavior/train.jsonl ]]; then
  die "missing data/training/behavior/train.jsonl — build it locally and rsync it (see docs/GAUGE-2026-12.md)"
fi
DATA_DIR="data/training/behavior"
[[ -f "$DATA_DIR/train.jsonl" ]] || die "missing $DATA_DIR/train.jsonl"
[[ -f "$DATA_DIR/val.jsonl" ]]   || die "missing $DATA_DIR/val.jsonl"
[[ -f "$DATA_DIR/dataset_info.json" ]] || die "missing $DATA_DIR/dataset_info.json"
[[ -d data/vision/images ]] || die "missing data/vision/images — rsync the gallery (see README)"

bash scripts/qa/gate.sh "$DATA_DIR/train.jsonl" || die "data gate refused the corpus"

python3 - <<'PY'
import json, sys
from pathlib import Path
bad = missing = rows = 0
for split in ("train", "val"):
    for line in Path(f"data/training/behavior/{split}.jsonl").open():
        r = json.loads(line); rows += 1
        if not any(m["role"] == "assistant" for m in r["messages"]):
            bad += 1
        for p in r.get("images", []):
            if not Path(p).is_file():
                missing += 1
print(f"rows={rows} missing_assistant={bad} missing_images={missing}")
sys.exit(1 if (bad or missing) else 0)
PY
log "data ok"

if [[ "${1:-}" == "--check" ]]; then
  log "check only — exiting before any GPU work"; exit 0
fi

command -v nvidia-smi >/dev/null || die "no nvidia-smi — this is not a GPU instance"
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader
[[ -n "${HF_TOKEN:-}" ]] || log "WARN: HF_TOKEN unset — model download may rate-limit and PUSH will fail"

# ── dependencies ─────────────────────────────────────────────────────────────
if ! command -v llamafactory-cli >/dev/null; then
  log "installing LLaMA-Factory (a few minutes)"
  python3 -m pip install -q --upgrade pip
  python3 -m pip install -q "llamafactory==0.9.*" || python3 -m pip install -q llamafactory
fi
llamafactory-cli version || true

# ── recipe: one file, two profiles ───────────────────────────────────────────
cp "$YAML_SRC" "$YAML_RUN"
if [[ "$METHOD" == "full" ]]; then
  log "profile: full-parameter SFT (vision tower unfrozen)"
  python3 - "$YAML_RUN" <<'PY'
import sys, re
p = sys.argv[1]; s = open(p).read()
s = s.replace("finetuning_type: lora", "finetuning_type: full")
s = s.replace("learning_rate: 2.0e-4", "learning_rate: 5.0e-6")
s = s.replace("per_device_train_batch_size: 1", "per_device_train_batch_size: 2")
s = s.replace("gradient_accumulation_steps: 8", "gradient_accumulation_steps: 4")
s = s.replace("num_train_epochs: 2", "num_train_epochs: 3")
s = re.sub(r"^lora_.*$", "", s, flags=re.M)   # LoRA keys are meaningless in full FT
open(p, "w").write(s)
PY
else
  log "profile: LoRA r=16 (cheap baseline)"
fi
sed -i "s|^output_dir:.*|output_dir: ./runs/${RUN_NAME}|" "$YAML_RUN"

# ── train ────────────────────────────────────────────────────────────────────
# DOWNSAMPLE_MODE selects the visual token budget and is NOT a YAML key.
export DOWNSAMPLE_MODE="${DOWNSAMPLE_MODE:-4x}"
log "training (${METHOD}, ${DOWNSAMPLE_MODE})"
FORCE_TORCHRUN=1 llamafactory-cli train "$YAML_RUN" 2>&1 | tee "runs/${RUN_NAME}.log"

CKPT="./runs/${RUN_NAME}"
[[ -d "$CKPT" ]] || die "training produced no checkpoint at $CKPT"

# ── export ───────────────────────────────────────────────────────────────────
if [[ "$EXPORT" == "1" ]]; then
  log "merging adapter -> ./runs/${RUN_NAME}-merged"
  if [[ "$METHOD" == "lora" ]]; then
    llamafactory-cli export \
      --model_name_or_path "$BASE_MODEL" \
      --adapter_name_or_path "$CKPT" \
      --template minicpmv4_7 \
      --finetuning_type lora \
      --export_dir "./runs/${RUN_NAME}-merged" \
      --export_size 4 \
      --export_legacy_format false \
      --trust_remote_code true
  else
    cp -r "$CKPT" "./runs/${RUN_NAME}-merged"
  fi

  if [[ ! -d llama.cpp ]]; then
    log "fetching llama.cpp for GGUF conversion (needed for the phone runtime)"
    git clone --depth 1 https://github.com/ggml-org/llama.cpp
    python3 -m pip install -q -r llama.cpp/requirements.txt
  fi
  log "converting to GGUF (LLM + mmproj) and quantising Q4_K_M"
  python3 llama.cpp/convert_hf_to_gguf.py "./runs/${RUN_NAME}-merged" \
    --outfile "./runs/${RUN_NAME}-f16.gguf" --outtype f16
  python3 llama.cpp/convert_hf_to_gguf.py "./runs/${RUN_NAME}-merged" \
    --mmproj --outfile "./runs/${RUN_NAME}-mmproj-f16.gguf" --outtype f16
  if [[ -x llama.cpp/build/bin/llama-quantize ]]; then
    llama.cpp/build/bin/llama-quantize "./runs/${RUN_NAME}-f16.gguf" \
      "./runs/${RUN_NAME}-Q4_K_M.gguf" Q4_K_M
  fi
fi

# ── publish ──────────────────────────────────────────────────────────────────
if [[ "$PUSH" == "1" ]]; then
  [[ -n "${HF_TOKEN:-}" ]] || die "PUSH=1 but HF_TOKEN is unset"
  log "uploading to ${REPO_ID} (private)"
  python3 -m pip install -q huggingface_hub
  python3 - "$REPO_ID" "$RUN_NAME" <<'PY'
import sys, os
from huggingface_hub import HfApi
repo, run = sys.argv[1], sys.argv[2]
api = HfApi(token=os.environ["HF_TOKEN"])
api.create_repo(repo, repo_type="model", private=True, exist_ok=True)
for sub in (run, f"{run}-merged"):
    p = f"runs/{sub}"
    if os.path.isdir(p):
        api.upload_folder(repo_id=repo, repo_type="model", folder_path=p,
                          path_in_repo=sub)
api.upload_folder(repo_id=repo, repo_type="model", folder_path="runs",
                  allow_patterns=[f"{run}*.gguf"], path_in_repo="gguf")
print("pushed to", repo)
PY
fi

log "done — checkpoint: $CKPT"
