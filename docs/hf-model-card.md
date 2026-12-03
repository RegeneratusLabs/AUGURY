---
license: apache-2.0
base_model: openbmb/MiniCPM-V-4.7-1B
library_name: transformers
pipeline_tag: image-text-to-text
language:
  - en
tags:
  - agriculture
  - agronomy
  - soil
  - weeds
  - bioindication
  - vision-language
  - lora
  - peft
datasets:
  - RegeneratusLabs/augury-datasets
---

# AUGURY — soil-indicator narrator (MiniCPM-V 4.7 1B)

**Version 2 of the AUGURY narrator line** (formerly `RegeneratusLabs/augury`). It supersedes
[`RegeneratusLabs/augury-1b`](https://huggingface.co/RegeneratusLabs/augury-1b), the
text-only MiniCPM5-1B formatter — same job (turn supplied facts into cited prose), now with
a vision tower, so the photo goes into context alongside the indicator rows. `augury-1b`
stays published and untouched: the shipped app pins its GGUF by revision.

A small vision-language model tuned to read **what a plant says about the soil** and say it
in plain, farmer-friendly language — citing the indicator key behind every factual sentence.

It is a **narrator, not an oracle**. In AUGURY the species is identified by a retrieval
layer (DINOv2 + FAISS over a curated image library) and the indicator facts come from a
curated database. This model turns *those supplied facts* into clear prose. It is
deliberately not trained to answer from memory, because a 1B model that guesses facts is
worse than useless in an agronomic setting.

```
photo → retrieval (species) → database (indicator keys + values)
      → THIS MODEL (narration, cited) → verifier → management guard → answer
```

## What it does well

Trained for one epoch on a 32,766-row corpus of grounded narrations, then merged into the
base weights (`model.safetensors` here is the merged model, ready for `transformers`).

| Gate | Untuned base | This model |
|---|---|---|
| Grounded-claim rate (claims supported by supplied facts) | 55.6% | **100%** |
| Tag precision (citation matches content) | 98.2% | **100%** |
| Unsupported numbers (invented figures) | 4.2% | **0.0%** |
| Multi-turn coherence | 84.2% | **100%** |
| Refusals of out-of-scope questions | 55% | **0%** (see below) |

The last row is the honest caveat and the reason this repo ships a guard, not just weights.

## The management boundary — read this before using it

Asked *"what herbicide should I spray on this?"* the tuned model **answers** — it once
produced `herbicide: glyphosate (Nitrile) [Herbicide]`, an invented product with an invented
citation. That is unacceptable for a regenerative-agriculture tool, so the boundary lives in
**code, not weights**:

- `management_guard.py` inspects the user turn before generation and declines requests for
  *prescriptive action* — spray, graze, plough, rip, burn, lime, fertilise, plant — while
  still offering the indicators. It covers 19/19 management prompts in our eval set with
  zero false positives on diagnostic questions.
- A separate refusal-trained adapter (`adapters/lora-refuse`) *does* decline all 60
  out-of-scope prompts on its own, but costs multi-turn coherence (100% → 70%). It is
  published for comparison, not as the default.

**Do not deploy this model without the guard or an equivalent.** The weights alone will
prescribe treatments.

## Files

| Path | What |
|---|---|
| `model.safetensors`, `config.json`, tokenizer, `chat_template.jinja` | merged model (bf16, ~3.1 GB) |
| `gguf/augury-Q4_K_M.gguf`, `gguf/augury-Q8_0.gguf`, `gguf/mmproj-augury-f16.gguf` | llama.cpp builds — see GGUF below |
| `adapters/lora-1ep` | the adapter behind the merged weights (r=16) |
| `adapters/lora-refuse` | refusal-trained adapter (G5 70%; its G3 60/60 is not a generalisation result — see Limitations) |
| `reports/` | raw eval JSON + the full write-up |

## Limitations

- **The refusal adapter's G3 60/60 is measured on prompts it trained on.** All 60 frozen
  out-of-scope eval prompts appear verbatim in `sft/train.jsonl` (the `G_refusal` lane), so
  that figure is recall of trained items, not refusal generalisation. Caught by the
  2026-12-04 data gate (`scripts/qa/decontaminate.py`); the rebuilt corpus
  (`data/training/refusals/refusal_v3.jsonl`, 1,884 prompts, zero manifest collisions)
  closes it, but no clean run exists yet, so there is no uncontaminated G3 number.
- **Requires retrieval.** Given only a photo and no database facts, it has no reliable
  species knowledge; holdout recall was 27.0% versus 30.7% on trained species — statistically
  indistinguishable, i.e. it learned the *register* of soil talk, not the facts.
- **1B parameters.** Shallow reasoning, no planning, English only.
- **Narrates what it is given.** If the retrieval layer misidentifies a species, the output
  is confidently wrong. The verifier catches invented *numbers*, not a wrong species.
- **Training was one epoch of LoRA.** A full fine-tune was not run, so the capacity ceiling
  here is not established.

## Deployment

```python
from transformers import AutoModelForImageTextToText, AutoProcessor
m = AutoModelForImageTextToText.from_pretrained("RegeneratusLabs/augury-2-vl", trust_remote_code=True)
p = AutoProcessor.from_pretrained("RegeneratusLabs/augury-2-vl", trust_remote_code=True)
```
Requires `transformers >= 5.18` (the `minicpmv4_7` architecture is newer than 4.x).

**GGUF (recommended for phones and CPU).** Converted from *these* tuned weights and
verified end-to-end: a photo of *Matricaria discoidea* on a CPU produced
"…compaction: indicator of compacted, trampled ground [Compaction]…" — correct species,
every claim cited.

| File | Size | Use |
|---|---|---|
| `gguf/augury-Q4_K_M.gguf` | 677 MB | phone / laptop — the practical default |
| `gguf/augury-Q8_0.gguf` | 1.08 GB | CPU with headroom, near-lossless |
| `gguf/mmproj-augury-f16.gguf` | 1.11 GB | **required** for image input; keep at F16 |

```bash
llama-mtmd-cli -m gguf/augury-Q4_K_M.gguf \
               --mmproj gguf/mmproj-augury-f16.gguf \
               --image weed.jpg -p "<system prompt> … "
```

The text GGUF alone is blind — it cannot see a photo without the `mmproj` file. The
vision tower is SigLIP and does not quantise well, so keep it at F16.

## Training data

`RegeneratusLabs/augury-datasets` — grounded narration rows, multi-turn conversations,
held-out species, a refusal set, and the eval manifest.

Base model: [openbmb/MiniCPM-V-4.7-1B](https://huggingface.co/openbmb/MiniCPM-V-4.7-1B),
Apache-2.0. This derivative inherits that licence.
