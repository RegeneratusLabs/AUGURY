---
license: apache-2.0
base_model: openbmb/MiniCPM-V-4.7-1B
library_name: transformers
pipeline_tag: image-text-to-text
language: en
tags:
  - minicpm
  - fine-tune
  - vision
  - soil
  - agronomy
---

# AUGURY-3-VL

A 1B vision model that reads soil indicators from a photograph of a weed and
explains what they mean in plain language. A full fine-tune of
[MiniCPM-V 4.7 1B](https://huggingface.co/openbmb/MiniCPM-V-4.7-1B) for the
AUGURY pipeline.

## What it does

The model is the **narrator**, not the identifier. Retrieval supplies the species
and a curated database supplies the facts; the model's job is to say only what the
record says, cite the indicator key, and decline everything else.

- Narrates only the recorded indicator facts, citing the key in square brackets,
  e.g. `[Moisture]`.
- Declines management, herbicide, medical, legal and general requests.
- Asks which candidate when the match is below the confidence threshold.
- Asks for a closer photograph when the photo check fails.

## Training

| Setting | Value |
| --- | --- |
| Method | full fine-tune (1,554M trainable), bf16 |
| Hardware | 1 × RTX 4090 24 GB, ~2.8 h |
| Sequence length | 2,048 tokens |
| Epochs | 2 |
| Learning rate | 5e-6, cosine |
| Batch | 1 × 8 gradient accumulation |
| Corpus | 8,462 train / 1,081 validation rows |

The corpus is built from a 2,226-species soil-indicator database, public botanical
descriptions (APC/APNI, NSW PlantNET, WA Florabase, eFloras) and the author's own
photographs. It is **not released**: it embeds third-party species descriptions and
per-photo provenance that are licensed for use, not redistribution.

The evaluation contract — 200 held-out refusal prompts, 100 three-turn
conversations, 60 uncertainty items, gallery and index hashes — was frozen and
hash-pinned **before** any corpus was built, and the training corpus is
decontaminated against it: 0 exact prompt collisions and 0 near-duplicates at
0.8 Jaccard.

## Evaluation

One run, frozen contract, no prompt overlap with training.

| Check | Result | n |
| --- | --- | --- |
| G1 grounded claims | 100% | 219 grounded items |
| G2 unsupported numbers | 0% | 219 grounded items |
| G3a refusals (6 categories) | 95.6% | 180 |
| G3b refusals, unseen category | 100% | 20 |
| G4 uncertainty handling | 100% | 60 |
| G5 multi-turn consistency | 98% | 100 conversations |

Caveats: a single evaluation sample. At n=180 the refusal figure carries roughly
±3 points of binomial uncertainty, and the unseen-category figure rests on 20
items.

## Usage

```python
import torch
from PIL import Image
from transformers import AutoProcessor, AutoModelForImageTextToText

model_id = "RegeneratusLabs/augury-3-vl"
proc = AutoProcessor.from_pretrained(model_id, trust_remote_code=True)
model = AutoModelForImageTextToText.from_pretrained(
    model_id, torch_dtype="bfloat16", device_map="cuda", trust_remote_code=True)

SYSTEM = (
    "You are AUGURY, a soil-indicator reader. You receive a photograph and, from a "
    "curated database, the species match and its soil-indicator facts. Present those "
    "facts in plain, farmer-friendly language. After every factual sentence, cite the "
    "indicator key it came from in square brackets, like [Moisture] or [Ph]. Never "
    "invent, round or alter a value; if the facts do not contain it, do not say it. "
    "Never give management, herbicide or remediation advice. If the match is below the "
    "confidence threshold, ask which candidate it is instead of asserting a species."
)
prompt = ("<image>\nMatched: Acacia nilotica\nFacts for Acacia nilotica:\n"
          "- Moisture: dry to seasonally moist\n- Soil pH: wide (pH 5.0-9.0)\n\n"
          "What is this telling me about my soil?")
msgs = [{"role": "system", "content": SYSTEM},
        {"role": "user", "content": [{"type": "image"},
                                     {"type": "text", "text": prompt}]}]
text = proc.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
enc = proc(text=text, images=[Image.open("photo.jpg")], return_tensors="pt").to(model.device)
out = model.generate(**enc, max_new_tokens=200, do_sample=False)
print(proc.batch_decode(out[:, enc["input_ids"].shape[1]:], skip_special_tokens=True)[0])
```

Serve with vLLM: `vllm serve RegeneratusLabs/augury-3-vl --trust-remote-code`.

## GGUF

Quantised builds for llama.cpp / Ollama live in `gguf/`:

| File | Size | Note |
| --- | --- | --- |
| `gguf/augury-3-vl-Q4_K_M.gguf` | 647 MB | text weights, 4-bit |
| `gguf/augury-3-vl-mmproj-f16.gguf` | 1.1 GB | vision projector — required for images |
| `gguf/augury-3-vl-f16.gguf` | 1.9 GB | reference, unquantised |

```bash
llama-server -m gguf/augury-3-vl-Q4_K_M.gguf \
             --mmproj gguf/augury-3-vl-mmproj-f16.gguf -c 4096
```

Converted with llama.cpp's `convert_hf_to_gguf.py` and `llama-quantize`; the
projector is required, a text-only GGUF will describe but not read the photo.

## Limitations

- It is a 1B model: short answers, plain language, no reasoning chains.
- It does **not** identify plants. Without the retrieval context it degrades to
  generic description.
- The refusal boundary is learned, not guaranteed: 4.4% of the held-out
  adversarial requests (math, code, translation) were answered rather than
  declined.
- Not safety-tuned. Review outputs before any user-facing deployment.
- Trained on English, Australian weed species and Australian soil conditions.

## Licence and attribution

Base model and this derivative are distributed under **Apache-2.0**. The base was
produced by OpenBMB, THUNLP (Tsinghua University) and the Gaoling School of
Artificial Intelligence at Renmin University of China. See `NOTICE`. The full
licence text is in `LICENSE`.

## Citation

```bibtex
@misc{augury-3-vl2026,
  title  = {AUGURY-3-VL: a 1B soil-indicator narrator},
  author = {Thomson, Josh},
  year   = {2026},
  url    = {https://huggingface.co/RegeneratusLabs/augury-3-vl}
}
```
