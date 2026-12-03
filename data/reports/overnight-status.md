# Overnight status — paused at the Triton wall

## What works (verified on the 48GB instance)
- `scripts/train/cloud/train_sft.py` written, compiles, runs.
- Data pipeline verified on real rows: 32,309 of 32,766 rows have images on the box.
- **Label masking is correct**: prefix 267 tokens, supervised 38/305 — the decoded
  supervised text is exactly the assistant reply plus `<|im_end|>`, nothing else.
- model loads onto the GPU (3.4 GiB) with transformers **5.25.0** (5.6.0 did not
  know `modelicpmv4_7`; the model's own config targets 5.18).
- LLaMA-Factory remains unusable for this model (no template, plugin rejects the
  processor) — confirmed against both 0.9.5 and git main.

## The blocker
After load, the first forward dies with no traceback: torch 2.6 ships **Triton 3.2**,
the model's Mamba/FLA kernels (`kernels-community/mamba-ssm`,
`_fla_cuda`) want **>= 3.3**. Needs torch >= 2.7 (Triton 3.3+) or a kernel-free
attention path (`attn_implementation="eager"`) — not yet tried.

## Still open
- pause/resume via API: **could not stop the instance** — every PUT/PATCH/POST to
  `/api/v1/instances/63681628/` returns `Not found` (`predicate mismatch for view
  get_instances_v1`). Instance 63681628 is **still running at $0.63/h**. Stop it in
  the console.
- no training run has completed; no eval numbers exist.

## Round 2 (22:40)
- FIXED pause/resume: `vastai` CLI works when XDG_CONFIG/CACHE/STATE_HOME point into the
  workspace; `vastai stop instance 63681628` returned `actual: exited / cur: stopped`.
- transformers upgraded 5.6.0 -> 5.25.0 (native MiniCPMV4_7Config; 5.6.0 did not know the arch).
- torch upgraded 2.6.0+cu124 (Triton 3.2) -> **2.11.0+cu128 (Triton 3.6)**; the Triton wall is gone.
- `attn_implementation=eager` does NOT avoid the Mamba/FLA kernels (tested; same stall).
- Smoke test after the upgrade: process alive, model loaded (3.4 GiB), but **0 steps** after
  6 min; last log line is the kernels-community/mamba-ssm version warning (re-downloading
  kernels for the new torch). Not confirmed working.
- Instance STOPPED to protect the $5 cap. Spend so far ~$1.1 (approx 1.7 h at $0.63/h).
- Next: set HF_TOKEN on the instance (unauthenticated HF rate limits were showing), rerun the
  20-step smoke, and only then the full LoRA run.

## Round 4 — TRAINING RUNNING (working)
- torch 2.11.0+cu128 / Triton 3.6.0; transformers 5.25.0; HF_TOKEN set from /root/.hf_token
- trainer fix: strip stray `<|image_pad|>`/`<image>` markers from text before templating, and
  wrap sample() in try/except so one bad row is skipped instead of killing the run.
- **Verified stepping**: step 91/4100, loss 1.79 -> 0.10, 5.6 GiB VRAM, ~4.3 s/step,
  skip ~18% of samples (prefix-equality guard + rows whose images never uploaded).
- run: tmux session `lora` on the instance, `--method lora --epochs 1 --max-steps 4100
  --save-steps 500`, output `/workspace/runs/lora-1ep`, log `/workspace/runs/lora-full.log`
- ETA ~4.9 h from 22:52 local (~03:45), ~$3.1 at $0.63/h.

### Next steps (exact)
1. When `grep -c "^\[step\]" /workspace/runs/lora-full.log` reaches 4100 (or the process exits):
   the adapter is at `/workspace/runs/lora-1ep`.
2. Evaluate on the instance:
   `cd /workspace/augury && source /venv/main/bin/activate && export HF_TOKEN=$(cat /root/.hf_token) DOWNSAMPLE_MODE=4x`
   `python scripts/eval_recall.py --set val --out data/reports/recall-val.json`
   `python scripts/eval_recall.py --set holdout --out data/reports/recall-holdout.json`
   (merging the adapter is required first: load base + PeftModel, merge_and_unload, save to
   `/workspace/runs/lora-1ep-merged`, then point llama-server at it — see README.)
3. `python scripts/eval_conversation.py --base-url http://127.0.0.1:8081 --max-tokens 220`
4. Export GGUF + **re-converted mmproj**; push to RegeneratusLabs/augury-vlm-1b (private).
5. rsync `data/reports/*.json` back here; write the morning comparison.
6. `vastai stop instance 63681628` when idle, `vastai destroy instance 63681628` at the end.
   Env for the CLI: `XDG_CONFIG_HOME=$PWD/.vastai-config XDG_CACHE_HOME=$PWD/.vastai-cache XDG_STATE_HOME=$PWD/.vastai-state`
