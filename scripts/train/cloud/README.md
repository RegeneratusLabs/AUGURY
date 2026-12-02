# Training on a rented GPU (Vast.ai)

Everything model-shaped runs **off the OptiPlex**. That box has 15 GB and already
hosts other services; a 1B VLM plus an eval there is what got OOM-killed
repeatedly. The data build, the index and the tests run here; training and
evaluation run on the instance.

## 1 · What to rent

**RTX 4090 24 GB** — best value for a 1B VLM fine-tune. Full-parameter SFT fits in
~16–20 GB; the run is minutes-to-an-hour, not hours.

| Card | When |
|---|---|
| **RTX 4090 24 GB** | default; ~$0.30–0.50/h, **total < $5** |
| RTX A6000 / L40S 48 GB | if you want batch 4 headroom, or plan the 8B escalation |
| A100 / H100 | not worth it for 1B |
| T4 / V100 | too tight; V100 has no bf16 |

Filters on Vast: **CUDA ≥ 12.4**, **disk ≥ 60 GB**, **RAM ≥ 32 GB**, **≥ 300 Mbps**.
Use a PyTorch template image (it already has a CUDA torch), not a bare Ubuntu.

## 2 · Upload the data

From this machine, to the instance (`vast` = your SSH alias):

```bash
rsync -avz --progress \
  --include='*/' \
  --include='data/vision/images/**' \
  --include='data/training/conversations/**' \
  --include='scripts/train/cloud/**' \
  --exclude='*' \
  ./ vast:/workspace/augury/
```

That ships ~900 MB (the gallery) plus the dataset. It excludes `.git`, `models/`,
`.venv-*`, the index and the embedding cache. If your upstream is slow, `rsync`
resumes where it stopped.

## 3 · Run

```bash
ssh vast
cd /workspace/augury
export HF_TOKEN=hf_...            # from ~/.cache/huggingface/token on the OptiPlex
chmod +x scripts/train/cloud/run.sh

# validate the data without touching the GPU
./scripts/train/cloud/run.sh --check

# 1. cheap baseline (LoRA r=16) — read the loss, eyeball samples
METHOD=lora ./scripts/train/cloud/run.sh

# 2. the real fine-tune (full-parameter, vision tower unfrozen)
METHOD=full EXPORT=1 PUSH=1 ./scripts/train/cloud/run.sh
```

`EXPORT=1` merges the adapter and produces three artefacts: the f16 GGUF, **the
mmproj converted from the fine-tuned tower** (the old `mmproj-model-f16.gguf` is
stale once the tower has moved), and a Q4_K_M quant. `PUSH=1` uploads to
`RegeneratusLabs/augury-vlm-1b` privately.

## 4 · Measured baseline on the same data (do this before trusting the tune)

Start the model on the instance and point the harness at it:

```bash
llama-server -m runs/augury-vlm-full-f16.gguf \
  --mmproj runs/augury-vlm-full-mmproj-f16.gguf -c 4096 -t 8 --port 8081 &
python3 scripts/eval_conversation.py --base-url http://127.0.0.1:8081 \
  --out data/reports/tuned-$(date +%F).json
```

Compare G1–G6 against the untuned numbers already measured
(`data/reports/b-*.json`): G1 55.6%, G1b 98.2%, G2 4.2%, G3 55%, G5 84.2%.

## 5 · Things that will bite

| Symptom | Cause / fix |
|---|---|
| `DOWNSAMPLE_MODE` ignored | it is an **environment variable**, not a YAML key — `run.sh` exports it |
| Loss falls, answers go generic | vision tower got frozen — `freeze_vision_tower: false` |
| Tokenizer loses think/tool rendering after export | never save the training-only chat template with the tokenizer |
| OOM at 24 GB | drop `per_device_train_batch_size` to 1 and raise accumulation; the recipe is already 1×8 for LoRA |
| `images` not found | run from the repo root; paths in the JSONL are repo-relative |
| Slow first step | model download + tokenizer warmup; the first 2 minutes are not the run |

## 6 · Budget

| Step | Time on a 4090 | Cost |
|---|---|---|
| LoRA baseline | ~10–20 min | ~$0.10 |
| Full SFT (3 epochs, 5.6k conv) | ~30–60 min | ~$0.50 |
| Export + GGUF convert | ~10 min | ~$0.10 |
| Eval (188 requests) | ~15 min | ~$0.10 |
| **Total** | **~1.5 h** | **< $2** |
