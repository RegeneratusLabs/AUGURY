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

AUGURY reads what a plant says about the soil. A photo or a species name goes in; a reading
comes out — moisture, pH, fertility, structure, salinity — in plain language, with the database
key cited behind every factual sentence.

This repo is the **narrator** only: a 1B vision-language model, fully fine-tuned (not LoRA),
that turns a supplied database row into prose. The species is named by retrieval, the facts come
from a curated database, a verifier checks every sentence against the row, and a management
guard declines spray/plough/graze advice before generation. Asked to answer from its own
weights it invents values — it learned the register of soil talk, not a flora. **Weights only;
the pipeline is one command away below.**

```
photo → retrieval (DINOv2 + FAISS) → database row → THIS MODEL → verifier → guard → answer
```

## Run the full pipeline

Python 3.10+, [llama.cpp b12814 or newer](https://github.com/ggml-org/llama.cpp/releases/tag/b12814)
(the MiniCPM-V 4.7 projector landed in PR #29416), ~6 GB disk and RAM, no GPU.

```bash
git clone https://github.com/RegeneratusLabs/AUGURY.git && cd AUGURY
python3 -m venv .venv-augury && . .venv-augury/bin/activate
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
python3 scripts/setup_augury.py           # 1.8 GB weights + 24.7 MB index, sha256-checked
sh scripts/run_narrator.sh                # terminal 1: llama-server on :8091
.venv-augury/bin/python scripts/serve_augury_web.py   # terminal 2: chat page on :8095
```

Then verify the whole chain, photo included:

```bash
.venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095 \
    --base-url http://127.0.0.1:8091 --photo your-photo.jpg
# 9 passed, 0 failed — including a full photo turn
```

The runbook (prerequisites, API, troubleshooting) is
[RUN.md](https://github.com/RegeneratusLabs/AUGURY/blob/main/RUN.md). The vision encoder,
`facebook/dinov2-base` (~0.35 GB), is fetched on the first photo unless setup prefetched it.

## What is in this repo

| File | Size / SHA-256 |
|---|---|
| `model.safetensors` — bf16 full fine-tune of every weight | 3,109,054,480 B · `97cb73caebd0f0a4b7010b9198bf5e0ae2a5cafec6e28554263759f7862c66e0` |
| `gguf/augury-3-vl-Q4_K_M.gguf` — CPU/phone default | 677,408,960 B · `c7ec1b7aeb89cd8ee7958729c01130dd4ac07d3601eda96f051d7d2a9f723ff7` |
| `gguf/augury-3-vl-f16.gguf` — unquantised reference | 2,024,370,880 B · `b8eb06a7553119e6dbaf17e611dae506b5c014e15f8df3742f24f9eac2478f4e` |
| `gguf/augury-3-vl-mmproj-f16.gguf` — vision projector, **required for images** | 1,108,763,712 B · `eef31e382ea72fb9974d97eba6e439f9f3b1edbae4dec38499f1ec8c1ed0645d` |
| config, tokenizer, processor, chat template | 20,004,361 B total |

The text GGUF alone is blind: without the projector it cannot see a photo, and the projector
does not quantise well — keep it F16.

The checkpoint also loads through `transformers >= 5.18` (`AutoConfig` reports `minicpmv4_7` /
`MiniCPMV4_7ForConditionalGeneration`); its processor additionally needs `torchvision`. The
documented pipeline runs the GGUF in llama.cpp and needs neither.

The rest of the system: code at
[RegeneratusLabs/AUGURY](https://github.com/RegeneratusLabs/AUGURY) (Apache-2.0), the retrieval
index at
[augury-vision-index](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index)
(16,580 vectors, 173 species), the facts at
[augury-species-db](https://huggingface.co/datasets/RegeneratusLabs/augury-species-db)
(2,256 species, CC-BY-4.0).

## What it achieves

| Gate | Result | n |
|---|---|---|
| Grounded-claim rate (claims supported by the supplied row) | **100%** | 219 |
| Citation precision (tag matches the sentence) | **100%** | 219 |
| Unsupported numbers (invented figures) | **0.0%** | 219 |
| Multi-turn coherence | **98%** | 100 conversations |
| Refusals of out-of-scope questions | **95.6%** | 180 |
| Refusals, unseen category (animal health) | **100%** | 20 |
| Uncertainty handling (below-band / no-data / no-match / bad photo) | **100%** | 60 |
| Refusal inside a conversation | **100%** | 100 |

Trained on 8,462 grounded narration rows, 2 epochs, 1,081 validation rows; evaluated once
against a frozen contract. The 4.4% of held-out out-of-scope prompts the weights still answer
are why the code guard ships.

## Limits

- **Coverage.** The shipped index recognises 173 of the 2,256 species — 7.7%. Outside that the
  pipeline says "not in the library", and it does not guess. On 20 fresh third-party
  photographs, top-1 was **60%**; the 85.87% holdout figure is the calibration set, not
  deployment.
- **Requires retrieval.** Given a photo and no row, the model has no reliable species
  knowledge, and if retrieval misidentifies the plant the answer is confidently wrong. The
  verifier catches invented numbers, not a wrong species.
- **1B parameters.** Shallow reasoning, no planning, English only, Australian weeds and soils.
- **CPU is slow.** ~13–17 s per photo with the Q4_K_M build on an idle 6-core machine, one
  request at a time.
- **The training corpus is not public.** It embeds third-party species descriptions and per-photo
  provenance licensed for use, not redistribution. The gallery behind the index is likewise not
  redistributed; the published vectors and labels are.

## Licence and citation

Apache-2.0, inherited from [openbmb/MiniCPM-V-4.7-1B](https://huggingface.co/openbmb/MiniCPM-V-4.7-1B);
see `LICENSE` and `NOTICE`. The species database is CC-BY-4.0; the retrieval index is derived
from a non-commercial gallery of iNaturalist photographs and inherits that constraint.
Indicators only — never management or remediation advice. Indicator claims are literature-based
and not verified on-farm.

```bibtex
@misc{augury-3-vl2026,
  title  = {AUGURY-3-VL: a 1B soil-indicator narrator},
  author = {Thomson, Josh},
  year   = {2026},
  url    = {https://huggingface.co/RegeneratusLabs/augury-3-vl}
}
```
