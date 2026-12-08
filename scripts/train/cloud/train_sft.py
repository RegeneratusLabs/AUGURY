#!/usr/bin/env python3
"""AUGURY — train_sft.py

SFT for MiniCPM-V 4.7 1B. LLaMA-Factory cannot train this model (no
`minicpmv4_7` template; its multimodal plugin raises "Processor was not found"),
so this is the training path: the model's own processor renders the chat
template, and a hand-rolled loop does assistant-only label masking, LoRA or full
fine-tuning, bf16, and loss logging.

Why assistant-only masking: loss on the prompt dilutes a small adapter's signal
and can make loss *rise*. We render the prefix with add_generation_prompt=True
and label everything after it. The model always emits `<think\\n\\n</think\\n\\n`
before assistant content, identically in the prefix and the full render, so the
two tokenisations line up exactly (verified per sample; a mismatch aborts the run
rather than silently training on the wrong tokens).

Usage:
  python train_sft.py --jsonl data/training/sft/train.jsonl \\
      --model /root/models/minicpm-v-4.7-1b --out runs/lora \\
      --method lora --max-steps 20 --limit 40 --save-steps 0
"""
import argparse, json, math, os, re, sys, time
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--jsonl", required=True)
ap.add_argument("--model", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--method", choices=["lora", "full"], default="lora")
ap.add_argument("--max-steps", type=int, default=0)
ap.add_argument("--epochs", type=float, default=3.0)
ap.add_argument("--batch", type=int, default=1)
ap.add_argument("--accum", type=int, default=8)
ap.add_argument("--lr", type=float, default=0.0)
ap.add_argument("--cutoff", type=int, default=2048)
ap.add_argument("--limit", type=int, default=0)
ap.add_argument("--save-steps", type=int, default=200)
ap.add_argument("--log", default="")
ap.add_argument("--seed", type=int, default=20261202)
ap.add_argument("--attn", default="sdpa", choices=["sdpa","eager","flash_attention_2"])
ap.add_argument("--inspect", action="store_true")
args = ap.parse_args()
if args.batch != 1:
    sys.exit("batch must be 1 (images differ in size); use --accum for effective batch")

os.environ.setdefault("DOWNSAMPLE_MODE", "4x")
import torch
from PIL import Image
from transformers import AutoModelForImageTextToText, AutoProcessor

torch.manual_seed(args.seed)
LR = args.lr or (2e-4 if args.method == "lora" else 5e-6)
ROOT = Path.cwd()
LOG = open(args.log, "a", buffering=1) if args.log else None


def log(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")


def rows():
    out = []
    for line in open(args.jsonl):
        r = json.loads(line)
        imgs = [ROOT / p for p in (r.get("images") or [])]
        if imgs and not all(p.is_file() for p in imgs):
            continue
        out.append((r, imgs))
        if args.limit and len(out) >= args.limit:
            break
    return out


def to_messages(row, n_img):
    """Render a row's messages for the processor.

    The image is attached to the FIRST user turn only. v1 attached it to every
    user turn, so a five-message conversation produced two image placeholders
    for one image; the processor rejected the sample and the loader counted it as
    a generic skip. That silently removed every multi-turn lane from training
    (909 rows on the 2026-12-08 run) while the loss curve looked clean.
    """
    msgs = []
    placed = False
    for m in row["messages"]:
        c = m.get("content") or ""
        if m["role"] == "user":
            c = re.sub(r"<\|?image_pad\|?>|<image>|<\|vision_start\|>|<\|vision_end\|>",
                       "", c).strip()
            if n_img and not placed:
                parts = [{"type": "image"}] * n_img + ([{"type": "text", "text": c}] if c else [])
                msgs.append({"role": "user", "content": parts})
                placed = True
            else:
                msgs.append({"role": "user", "content": c})
        else:
            msgs.append({"role": m["role"], "content": c})
    return msgs


def _tok(proc):
    t = getattr(proc, "tokenizer", None) or getattr(proc, "_tokenizer", None)
    return getattr(t, "_tokenizer", t)


def sample(proc, row, imgs):
    msgs = to_messages(row, len(imgs))
    if msgs[-1]["role"] != "assistant":
        return None, "no_assistant_turn"
    full = proc.apply_chat_template(msgs, tokenize=False, add_generation_prompt=False)
    pref = proc.apply_chat_template(msgs[:-1], tokenize=False, add_generation_prompt=True)
    pil = [Image.open(p).convert("RGB") for p in imgs] or None
    ef = proc(text=full, images=pil, return_tensors="pt")
    ids = ef["input_ids"][0]
    if ids.numel() > args.cutoff:
        return None, f"over_cutoff:{ids.numel()}"
    ep = proc(text=pref, images=pil, return_tensors="pt")
    n_pre = ep["input_ids"].shape[1]
    if n_pre >= ids.numel() or not torch.equal(ep["input_ids"][0], ids[:n_pre]):
        return None, "prefix_mismatch"  # never train on a guess
    labels = torch.full_like(ids, -100)
    labels[n_pre:] = ids[n_pre:]
    ef["labels"] = labels.unsqueeze(0)
    return (ef, n_pre, ids.numel(), _tok(proc)), None


def main():
    t0 = time.time()
    data = rows()
    if not data:
        sys.exit("no usable rows (images missing?)")
    log(f"[data] {len(data)} rows | method={args.method} lr={LR} accum={args.accum} "
        f"cutoff={args.cutoff} downsample={os.environ['DOWNSAMPLE_MODE']}")
    proc = AutoProcessor.from_pretrained(args.model, trust_remote_code=True)
    first, reason = sample(proc, *data[0])
    if first is None:
        sys.exit(f"first sample failed to render ({reason}); aborting before loading the model")
    ef, n_pre, n_tok, tok = first
    log(f"[mask] prefix={n_pre} tokens, supervised={n_tok - n_pre}/{n_tok}")
    log("[mask] supervised text: " + repr(tok.decode(ef["input_ids"][0][n_pre:][:200].tolist(),
                                                    skip_special_tokens=False)))
    if args.inspect:
        return 0

    dtype = torch.bfloat16
    model = AutoModelForImageTextToText.from_pretrained(
        args.model, trust_remote_code=True, dtype=dtype, device_map="cuda",
        attn_implementation=args.attn)
    model.gradient_checkpointing_enable()
    model.config.use_cache = False
    if args.method == "lora":
        from peft import LoraConfig, get_peft_model
        names = {n.split(".")[-1] for n, _ in model.named_modules()}
        want = [t for t in ("q_proj", "k_proj", "v_proj", "o_proj",
                            "gate_proj", "up_proj", "down_proj") if t in names]
        log(f"[lora] targets present: {want}")
        model = get_peft_model(model, LoraConfig(
            r=16, lora_alpha=32, lora_dropout=0.05,
            target_modules=want, bias="none", task_type="CAUSAL_LM"))
        model.enable_input_require_grads() if hasattr(model, "enable_input_require_grads") else None
    model.train()
    trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
    log(f"[model] trainable params: {trainable/1e6:.1f}M")

    total = args.max_steps or int(args.epochs * len(data) / args.accum)
    warm = max(1, int(0.05 * total))
    opt = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad],
                            lr=LR, weight_decay=0.01)
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda s: (
        (s + 1) / warm if s < warm else
        0.5 * (1 + math.cos(math.pi * min(1.0, (s - warm) / max(1, total - warm))))))

    step, micro, skipped, seen = 0, 0, 0, 0
    losses = []
    skips: dict[tuple[str, str], int] = {}
    while step < total:
        progress = False
        for r, imgs in data:
            lane = r.get("lane", "?")
            try:
                s, reason = sample(proc, r, imgs)
            except Exception as e:  # noqa: BLE001
                key = (lane, f"exception:{type(e).__name__}")
                skips[key] = skips.get(key, 0) + 1
                skipped += 1
                continue
            if s is None:
                key = (lane, reason or "unknown")
                skips[key] = skips.get(key, 0) + 1
                skipped += 1
                continue
            progress = True
            ef, _, _, _ = s
            ef = {k: (v.to("cuda", dtype=dtype) if v.is_floating_point() else v.to("cuda"))
                  for k, v in ef.items()}
            out = model(**ef)
            (out.loss / args.accum).backward()
            micro += 1
            seen += 1
            if micro % args.accum == 0:
                torch.nn.utils.clip_grad_norm_(
                    [p for p in model.parameters() if p.requires_grad], 1.0)
                opt.step(); sched.step(); opt.zero_grad(set_to_none=True)
                step += 1
                l = float(out.loss)
                losses.append(l)
                log(f"[step] {step}/{total} loss={l:.4f} lr={sched.get_last_lr()[0]:.2e} "
                    f"seen={seen} skip={skipped} "
                    f"mem={torch.cuda.max_memory_allocated()/2**30:.1f}GiB "
                    f"elapsed={time.time()-t0:.0f}s")
                if args.save_steps and step % args.save_steps == 0:
                    model.save_pretrained(f"{args.out}-step{step}")
                if step >= total:
                    break
        if not progress:
            sys.exit("every sample was skipped (cutoff or prefix mismatch)")

    Path(args.out).mkdir(parents=True, exist_ok=True)
    model.save_pretrained(args.out)
    if args.method == "full":
        proc.save_pretrained(args.out)
    n = min(10, len(losses))
    if skips:
        log("[skips] per lane (the gauge run hid 909 multi-turn rows here)")
        for (lane, reason), count in sorted(skips.items(), key=lambda kv: -kv[1]):
            log(f"[skips] {lane:24s} {reason:28s} {count}")
    log(f"[done] steps={step} first{losses[:n]} last{losses[-n:]} "
        f"mean_first={sum(losses[:n])/n:.4f} mean_last={sum(losses[-n:])/n:.4f} "
        f"peak={torch.cuda.max_memory_allocated()/2**30:.1f}GiB out={args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
