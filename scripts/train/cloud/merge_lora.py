"""Merge a LoRA adapter into the base V4.7 model and save a servable HF checkpoint."""
import os, sys, torch
from transformers import AutoModelForImageTextToText, AutoProcessor
from peft import PeftModel
adapter, out, base = sys.argv[1], sys.argv[2], sys.argv[3]
os.environ.setdefault("DOWNSAMPLE_MODE", "4x")
m = AutoModelForImageTextToText.from_pretrained(
    base, trust_remote_code=True, dtype=torch.bfloat16, device_map="cpu")
m = PeftModel.from_pretrained(m, adapter)
m = m.merge_and_unload()
m.save_pretrained(out)
AutoProcessor.from_pretrained(base, trust_remote_code=True).save_pretrained(out)
print("merged ->", out, flush=True)
