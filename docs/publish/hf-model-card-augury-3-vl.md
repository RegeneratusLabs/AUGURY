---
license: apache-2.0
base_model: openbmb/MiniCPM-V-4.7-1B
library_name: transformers
pipeline_tag: image-text-to-text
language:
  - en
tags:
  - gguf
  - minicpmv4_7
  - agriculture
  - agronomy
  - soil
  - weeds
  - bioindication
  - vision-language
  - full-fine-tune
  - conversational
datasets:
  - RegeneratusLabs/augury-datasets
  - RegeneratusLabs/augury-vision-index
  - RegeneratusLabs/augury-species-db
---

# AUGURY-3-VL — a soil-indicator narrator (MiniCPM-V 4.7, 1B)

**Version 3 of the AUGURY narrator line.** Supersedes
[`RegeneratusLabs/augury-2-vl`](https://huggingface.co/RegeneratusLabs/augury-2-vl).
v2 stays published and untouched, at its existing revision, so existing pins keep resolving.

AUGURY reads what a plant says about the soil. A photo or a species name goes in; a
soil-indicator reading comes out — moisture, pH, fertility, structure, salinity — with the
database key cited behind every factual sentence.

This repo is the narrator: a 1B vision-language model, fully fine-tuned (not LoRA) to turn a
supplied database row into plain prose. It is a **narrator, not an oracle**. The species is
named by a retrieval layer (DINOv2-base + FAISS over a curated photo library), the facts come
from a curated species database, and a verifier and a management guard sit around the model.
Asked to answer from its own weights, it invents values.

**Weights only — the rest is linked below.**

```
photo → retrieval (species) → database (indicator keys + values)
      → THIS MODEL (narration, cited) → verifier → management guard → answer
```

## What is in this repo, and what is elsewhere

| Asset | Size / SHA-256 | Home |
|---|---|---|
| `model.safetensors` — bf16 full fine-tune of every weight | 3,109,054,480 B · sha256 `97cb73caebd0f0a4b7010b9198bf5e0ae2a5cafec6e28554263759f7862c66e0` | this repo |
| `config.json`, `generation_config.json`, `tokenizer.json`, `tokenizer_config.json`, `processor_config.json`, `preprocessor_config.json`, `chat_template.jinja` | 20,004,361 B total, of which `tokenizer.json` is 19,992,481 B | this repo |
| `gguf/augury-3-vl-Q4_K_M.gguf` — laptop/phone default | 677,408,960 B · sha256 `c7ec1b7aeb89cd8ee7958729c01130dd4ac07d3601eda96f051d7d2a9f723ff7` | this repo |
| `gguf/augury-3-vl-f16.gguf` — unquantised reference text model | 2,024,370,880 B · sha256 `b8eb06a7553119e6dbaf17e611dae506b5c014e15f8df3742f24f9eac2478f4e` | this repo |
| `gguf/augury-3-vl-mmproj-f16.gguf` — vision projector, **required** for image input | 1,108,763,712 B · sha256 `eef31e382ea72fb9974d97eba6e439f9f3b1edbae4dec38499f1ec8c1ed0645d` | this repo |
| `README.md`, `LICENSE` (Apache-2.0), `NOTICE` | — | this repo |
| Code: `scripts/serve_augury_web.py`, `scripts/vision/photo_id.py`, `scripts/species_lookup.py`, `scripts/verify_claims.py`, `scripts/management_guard.py`, `scripts/setup_augury.py`, `scripts/selfcheck.py`, `scripts/run_narrator.sh`, `RUN.md` | Apache-2.0 | [RegeneratusLabs/AUGURY](https://github.com/RegeneratusLabs/AUGURY) |
| Retrieval index `vision-index-v3.tar.gz` — 16,580 vectors, 173 species, calibrated bands; extracts to `data/vision/index-v3` | 24,718,110 B · sha256 `6e82348f5edd6c39f3d8078e627dfa399125f6dc9a6b86b1d06b854c911664f5` | [`augury-vision-index`](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index) |
| Species database `database-merged.json` — this Hub file is the 2026-08-11 snapshot (2,230 species, 2,208 with indicators); the canonical repo copy has 2,256 and 2,239 | 1,155,275 B · sha256 `c6d2505b4b80cc830f5a5d4a09f53898417fe377098663ad7c0b45c74936818c` | [`augury-species-db`](https://huggingface.co/datasets/RegeneratusLabs/augury-species-db) |
| Android app data: bootstrap manifest, on-device species JSON, `dinov2-base-fp32.onnx`, the same index tarball | — | [`augury-app`](https://huggingface.co/datasets/RegeneratusLabs/augury-app) |
| Training data: the v2 generation of the same corpus family (the v3 corpus is not released, below) | — | [`augury-datasets`](https://huggingface.co/datasets/RegeneratusLabs/augury-datasets) |

There is no code, no retrieval index and no database in this repository — the table above is
where each of them lives. The Android path is a separate pipeline: it pins the older
`augury-1b` text formatter, not this model.

There are no adapters. v3 changed the full network, so there is no LoRA to publish.

The checkpoint also loads through `transformers >= 5.18` (`AutoConfig` reports `minicpmv4_7` /
`MiniCPMV4_7ForConditionalGeneration`); its processor additionally needs `torchvision` — see the
comment in the code repo's `requirements.txt`. The documented pipeline runs the GGUF in
llama.cpp instead, and needs neither.

## Run the full pipeline

Prerequisites: Python 3.10 or newer, a llama.cpp build at release **b12814 or newer**, about
**6 GB** free disk and **6 GB** RAM, and **no GPU**. Projector support for MiniCPM-V 4.7 landed in llama.cpp PR
#29416 (merged 2026-10-10); older builds cannot load the projector at all.

```bash
git clone https://github.com/RegeneratusLabs/AUGURY.git
cd AUGURY
python3 -m venv .venv-augury && . .venv-augury/bin/activate
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
python3 scripts/setup_augury.py           # weights + retrieval index, hash-verified
sh scripts/run_narrator.sh                # terminal 1: llama-server on :8091
.venv-augury/bin/python scripts/serve_augury_web.py   # terminal 2: chat UI on :8095
.venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095 --photo field.jpg
```

Use your own photo in the last line, or put a plant photo at `field.jpg` in the repo root.

**What happens on first run.** `setup_augury.py` downloads about **1.8 GB** — the Q4_K_M GGUF
plus its F16 projector — and the 24.7 MB retrieval index, checking each SHA-256 before use.
The vision encoder, `facebook/dinov2-base`, is fetched by `transformers` on the first photo
(about **0.4 GB**, once); the web service also pre-loads it in the background at startup. The
text GGUF alone is blind: without the `mmproj` file it cannot see an image. Keep the projector
at F16 — the vision tower does not quantise well.

`run_narrator.sh` starts `llama-server` on `:8091`. If you run `llama-server` by hand,
`--reasoning-format none` is mandatory: the GGUF's chat template pre-closes a thinking span,
and without the flag every answer arrives in the reasoning channel while the chat UI shows an
empty bubble.

The runbook with every flag and endpoint is
[`RUN.md`](https://github.com/RegeneratusLabs/AUGURY/blob/main/RUN.md).

## Verify the install

Run the selfcheck against the running service, with a photo of your own:

```bash
.venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095 \
    --base-url http://127.0.0.1:8091 --photo field.jpg
```

`--base-url` is what makes the narrator row report; without it the check says
`[SKIP] narrator /health` even though the photo turn works.

Then ask the running service one question directly, without a photo:

```bash
curl -sS http://127.0.0.1:8095/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"species": "cirsium vulgare",
       "region": "Australia",
       "text": "What does this indicate about soil pH?"}' \
  | python3 -m json.tool | head -20
```

A working install returns `"kind": "identified"`, message text that cites the `Soil pH` key,
a `"facts"` object holding the database row, and a `"verification"` record. A `declined` kind
means the management guard fired; an `error` kind with a narrator message means the web
service could not reach `llama-server` on `:8091`. `GET /health` is the liveness check.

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

## Limitations

- **Requires retrieval.** The shipped index recognises **173 species of the 2,256** in the
  database — 7.7% coverage. Outside that, the pipeline must say "not in the library", and
  does. This is the binding constraint: no amount of narrator tuning fixes a species that is
  not in the photo library.
- **60% top-1 on fresh photographs.** On 20 fresh third-party photographs, retrieval names
  the species first time in 60% of cases. The 85.87% top-1 figure is on the Australian
  holdout the bands were calibrated on — that is the optimistic number, not the deployment
  number.
- **1B parameters.** Shallow reasoning, no planning, English only, Australian weeds and
  Australian soil conditions.
- **Narrates what it is given.** If retrieval misidentifies the species, the output is
  confidently wrong. The verifier catches invented *numbers*, not a wrong species.
- **Region fallback.** The database covers Europe (2,102 species), Australia (221) and the UK
  (82). When the requested region has no indicator row, the lookup returns another region's
  values and sets `region_fallback` in its payload; read that field if the region matters.
- **Learned refusal boundary.** 4.4% of held-out out-of-scope prompts were answered. The guard
  is what makes that safe.
- **One evaluation sample.** At n=180 the refusal figure carries roughly ±3 points; the
  unseen-category figure rests on 20 items.
- **CPU is slow.** ~13–17 s per photo with the Q4_K_M build on a 6-core machine, one request
  at a time.
- **The text GGUF alone is blind.** Images need the F16 projector file next to it.

## Training data

The v3 corpus: 8,462 grounded narration rows plus 1,081 validation rows — single-turn fact
narration, three-turn conversations, below-threshold asks, no-data species, bad-photo
handling, refusals across six categories. Built from a 2,256-species soil-indicator database,
public botanical descriptions (APC/APNI, NSW PlantNET, WA Florabase, eFloras) and the
author's own photographs.

**The v3 corpus is not released**: it embeds third-party species descriptions and per-photo
provenance that are licensed for use, not redistribution. The public
[`RegeneratusLabs/augury-datasets`](https://huggingface.co/datasets/RegeneratusLabs/augury-datasets)
holds the **v2 generation** of the same family.

The photo gallery used to build the retrieval index is not redistributed either: it is a
non-commercial aggregate of iNaturalist CC-BY-NC photographs with per-image licence sidecars.
The published index contains derived vectors and labels, not images.

## Licence and attribution

- **Weights:** Apache-2.0. Base model
  [openbmb/MiniCPM-V-4.7-1B](https://huggingface.co/openbmb/MiniCPM-V-4.7-1B), also
  Apache-2.0; this derivative inherits that licence. See `NOTICE` and `LICENSE`.
- **Species database:** CC-BY-4.0, in
  [`augury-species-db`](https://huggingface.co/datasets/RegeneratusLabs/augury-species-db),
  with per-source provenance for Ellenberg (1991), Maughan & Amos (2022, 2024), CAWR (2021)
  and Australian extension publications.
- **Retrieval index:** derived from CC-BY-NC photographs; the vectors inherit the
  non-commercial constraint. See
  [`augury-vision-index`](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index).
- **Training corpus and photo gallery:** not public, for the third-party description and
  photo-licence reasons above. Third-party test photographs are recorded as metadata —
  source, licence, attribution, URL, SHA-256 — rather than redistributed as bytes.

Indicator claims are literature-based and not verified on-farm. AUGURY provides indicators
only, never management or remediation advice.

## Citation

```bibtex
@misc{augury-3-vl2026,
  title  = {AUGURY-3-VL: a 1B soil-indicator narrator},
  author = {Thomson, Josh},
  year   = {2026},
  url    = {https://huggingface.co/RegeneratusLabs/augury-3-vl}
}
```
