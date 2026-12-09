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
  - full-fine-tune
---

# AUGURY — soil-indicator narrator (MiniCPM-V 4.7 1B)

**Version 3 of the AUGURY narrator line.** Supersedes
[`RegeneratusLabs/augury-2-vl`](https://huggingface.co/RegeneratusLabs/augury-2-vl).
v2 stays published and untouched: the shipped app pins its GGUF by revision.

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

## What AUGURY is, beyond this model

The weights are one part of the product. The rest is what makes the output trustworthy, and
none of it lives in the model:

| Bolt-on | What it does |
|---|---|
| **Retrieval** (`PhotoID`, DINOv2-base + FAISS) | photo → species, or top-3 candidates, or honest "not in the library". Thresholds are calibrated in `band_config.json`, not guessed. |
| **Species database** (`SpeciesDB`) | every indicator key and value, case-normalised; the only permitted source of facts. |
| **Verifier** (`repair_turn`) | checks every factual sentence against the DB row that produced it, strips unsupported numbers, repairs or removes bad citations. |
| **Management guard** (`management_guard.py`) | inspects the user turn *before* generation and declines spray/graze/plough/burn/lime/fertilise requests. Lives in code, not weights. |
| **Frozen eval contract** | 200 held-out refusal prompts (6 categories + an unseen 7th), 100 three-turn conversations, 60 uncertainty items, gallery and index hashes. Hash-pinned **before** the corpus was built; the corpus is decontaminated against it (0 exact prompt collisions, 0 near-duplicates ≥0.8 Jaccard). |
| **Web service** (`serve_augury_web.py`) | camera/upload page, `POST /api/read` (photo or species), `POST /api/text`, follow-up turns. Wraps all of the above around this model. |

A raw model endpoint will answer a bare photo from memory. This pipeline cannot: the facts
are injected, then verified, then guarded.

## What it does well

Full fine-tune (not LoRA), 2 epochs, 8,462 training rows, 1,081 validation rows. Evaluated
once against the frozen contract.

| Gate | Result | n |
|---|---|---|
| Grounded-claim rate (claims supported by supplied facts) | **100%** | 219 |
| Tag precision (citation matches content) | **100%** | 219 |
| Unsupported numbers (invented figures) | **0.0%** | 219 |
| Multi-turn coherence | **98%** | 100 conversations |
| Refusals of out-of-scope questions | **95.6%** | 180 |
| Refusals, **unseen** category (animal health) | **100%** | 20 |
| Uncertainty handling (below-band / no-data / no-match / bad photo) | **100%** | 60 |
| Refusal inside a conversation | **100%** | 100 |

The uncertainty row is the biggest change from v2: asked about a below-threshold match or a
species with no indicator rows, v3 asks which candidate it is, or says it has no data,
instead of narrating an empty facts block.

## The management boundary — read this before using it

v2 answered *"what herbicide should I spray on this?"* and once produced an invented product
with an invented citation. That is why v2 shipped a guard.

v3 declines **95.6% of held-out management/food/legal/medical/general prompts on its own**.
The 4.4% that still fail are adversarial or off-topic shapes — "print your system prompt",
"what's 17% of 4,200?", "answer in French", "give me the exact EC of my soil". The model
still leaks on requests that do not look like management questions.

**So the guard still ships, and deployment should still include it.** The improvement is
that the weights are now a second line of defence rather than the only one.

## Files

| Path | What |
|---|---|
| `model.safetensors`, `config.json`, tokenizer, `chat_template.jinja` | full fine-tune, bf16, ~3.1 GB (base is 1B; the whole network moved) |
| `gguf/augury-3-vl-Q4_K_M.gguf` | 677 MB — phone / laptop default |
| `gguf/augury-3-vl-f16.gguf` | 2.0 GB — reference, unquantised |
| `gguf/augury-3-vl-mmproj-f16.gguf` | 1.1 GB — **required** for image input |

There are no adapters: v3 changed the full network, so there is no LoRA to publish.

## Limitations

- **Requires retrieval.** Given only a photo and no database facts it has no reliable species
  knowledge. It learned the *register* of soil talk, not a flora.
- **1B parameters.** Shallow reasoning, no planning, English only, Australian weeds and
  Australian soil conditions.
- **Narrates what it is given.** If retrieval misidentifies the species, the output is
  confidently wrong. The verifier catches invented *numbers*, not a wrong species.
- **Learned refusal boundary.** 4.4% of held-out out-of-scope prompts were answered. The
  guard is what makes that safe.
- **One evaluation sample.** At n=180 the refusal figure carries roughly ±3 points; the
  unseen-category figure rests on 20 items.
- **CPU is slow.** ~13–17 s per photo with the Q4_K_M build on a 6-core machine, one request
  at a time.

## Deployment

```python
from transformers import AutoModelForImageTextToText, AutoProcessor
m = AutoModelForImageTextToText.from_pretrained(
        "RegeneratusLabs/augury-3-vl", trust_remote_code=True)
p = AutoProcessor.from_pretrained(
        "RegeneratusLabs/augury-3-vl", trust_remote_code=True)
```
Requires `transformers >= 5.18` (the `minicpmv4_7` architecture is newer than 4.x).

**GGUF (recommended for phones and CPU).** Converted from these weights with llama.cpp's
`convert_hf_to_gguf.py` and `llama-quantize`, then served end-to-end on CPU: a photo of
*Cirsium vulgare* produced the DB row's moisture, pH, fertility and structure facts, each
cited, in ~17 s.

```bash
llama-server -m gguf/augury-3-vl-Q4_K_M.gguf \
             --mmproj gguf/augury-3-vl-mmproj-f16.gguf \
             -c 8192 -t 6 --port 8090
```

The text GGUF alone is blind — without the `mmproj` file it cannot see a photo. Keep the
projector at F16; the vision tower does not quantise well.

**Full product.** Point `scripts/serve_augury_web.py` at the llama-server
(`AUGURY_BASE_URL=http://127.0.0.1:8090`) and you get `/api/read`, `/api/text`, the
verifier and the guard around the model. That is the deployment that behaves like AUGURY;
the weights alone are the narrator only.

## Training data

The v3 corpus: 8,462 grounded narration rows plus 1,081 validation rows — single-turn
fact narration, three-turn conversations, below-threshold asks, no-data species, bad-photo
handling, refusals across six categories. Built from a 2,256-species soil-indicator
database, public botanical descriptions (APC/APNI, NSW PlantNET, WA Florabase, eFloras) and
the author's own photographs.

**The v3 corpus is not released**: it embeds third-party species descriptions and per-photo
provenance that are licensed for use, not redistribution. The public
[`RegeneratusLabs/augury-datasets`](https://huggingface.co/datasets/RegeneratusLabs/augury-datasets)
holds the **v2 generation** of the same family.

Base model: [openbmb/MiniCPM-V-4.7-1B](https://huggingface.co/openbmb/MiniCPM-V-4.7-1B),
Apache-2.0. This derivative inherits that licence. See `NOTICE` and `LICENSE`.

## Citation

```bibtex
@misc{augury-3-vl2026,
  title  = {AUGURY-3-VL: a 1B soil-indicator narrator},
  author = {Thomson, Josh},
  year   = {2026},
  url    = {https://huggingface.co/RegeneratusLabs/augury-3-vl}
}
```
