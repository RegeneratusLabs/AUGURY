# AUGURY v3.0.0

**Name the weed, read the soil.** AUGURY takes a photograph (or a species name) and says
what that plant indicates about the soil — moisture, pH, fertility, structure, salinity —
in plain language, citing the database key behind every factual sentence.

This is the first release a stranger can run end to end: code in this repository, weights
and the retrieval index on Hugging Face, one setup command, **no GPU**.

---

## Run it

Needs Python 3.10+, [llama.cpp release b12814 or newer](https://github.com/ggml-org/llama.cpp/releases/tag/b12814)
(the MiniCPM-V 4.7 projector landed in PR #29416), ~6 GB disk, ~6 GB RAM.

```bash
git clone https://github.com/RegeneratusLabs/AUGURY.git && cd AUGURY
python3 -m venv .venv-augury && . .venv-augury/bin/activate
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
python3 scripts/setup_augury.py        # 1.8 GB of weights + 24.7 MB index, every sha256 checked
sh scripts/run_narrator.sh             # terminal 1 — llama-server on :8091
.venv-augury/bin/python scripts/serve_augury_web.py   # terminal 2 — chat page on :8095
```

Open **http://127.0.0.1:8095**, send a plant photo, ask *"what is this telling me about my
soil?"*. You get a species, its database row, and a narrated reading with citations. Ask
*"what should I spray?"* and it declines — indicators only, never management advice.

Prove the install with one command:

```bash
.venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095 \
    --base-url http://127.0.0.1:8091 --photo your-photo.jpg
# 9 passed, 0 failed — including a full photo turn
```

The full walkthrough, API and troubleshooting table are in [RUN.md](https://github.com/RegeneratusLabs/AUGURY/blob/main/RUN.md).

---

## What you get

| Part | What it is | Where |
|---|---|---|
| **Narrator** | `augury-3-vl` — MiniCPM-V 4.7 1B, full fine-tune, bf16 + GGUF Q4_K_M / f16 + F16 projector | [model card](https://huggingface.co/RegeneratusLabs/augury-3-vl) |
| **Retrieval** | DINOv2-base + FAISS over 16,580 embeddings of 173 species, calibrated bands (`auto` 0.64, `confirm` 0.30) | [augury-vision-index](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index) |
| **Database** | 2,256 species × 12 indicator keys, CC-BY-4.0, per-source provenance | [augury-species-db](https://huggingface.co/datasets/RegeneratusLabs/augury-species-db) |
| **Code** | web reader, retrieval, verifier, management guard, setup, selfcheck, tests | this repo (Apache-2.0) |
| **Name lookup** | `augury.html` — one file, no server, no install, no model | [augury.html](https://github.com/RegeneratusLabs/AUGURY/blob/main/augury.html) |

Pipeline: `photo → DINOv2 + FAISS retrieval → species database row → narrator → verifier → management guard → answer`.

---

## The honest numbers

| | |
|---|---|
| Species in the database | **2,256** (2,239 with indicator data) |
| Species the photo path can recognise | **173** — 7.7% of the database |
| Top-1 on the calibration holdout | 85.87% |
| Top-1 on 20 fresh third-party photographs | **60%** — this is the number to plan around |
| Grounded-claim rate / citation precision | **100% / 100%** (n=219) |
| Unsupported numbers invented | **0.0%** (n=219) |
| Multi-turn coherence | **98%** (n=100 conversations) |
| Refusals of out-of-scope questions | **95.6%** (n=180); the code guard is still what makes it safe |
| Uncertainty handling (no match / no data / bad photo) | **100%** (n=60) |
| Speed | ~13–17 s per photo, CPU, one request at a time |

---

## What changed in this release

- **Runnable from a fresh clone.** New `scripts/setup_augury.py` (stdlib, hash-verified
  downloads, safe extraction, builds the search index), `scripts/selfcheck.py`,
  `scripts/run_narrator.sh`, `requirements.txt` + a verified lock file, and `RUN.md`.
- **The published index now works.** The Hub bundle ships vectors but no FAISS file;
  `PhotoID` builds the exact inner-product index itself, and the web service takes
  `--index-dir` / `AUGURY_INDEX_DIR` instead of silently reading an untracked dev index.
- **The model card is a manual, not a teaser.** Quickstart, asset table with sizes and
  SHA-256, the pipeline diagram, the licence split, and the limits — all on the Hub, with
  the code linked. The index, database and app repos got their own cards too.
- **A stranger's test run is green.** The suite passes on a clone; the 13 tests that need
  the deliberately unshipped gallery print one `[skip]` line each instead of failing, and
  `requests` is now declared.
- **Corrected claims.** The README quotes the shipped index's bands (0.64/0.30, 95.4% /
  69.6%) and the v3 gates, not v2-era or dev-index figures; disk, port and example
  numbers now match what the code actually does.

---

## Known limits

- **Coverage is the binding constraint** — 173 of 2,256 species. A plant outside the
  gallery comes back as "not in the library", never as a guess.
- **Retrieval comes first.** If it names the wrong species, the answer is confidently
  wrong; the verifier catches invented *numbers*, not a misidentified plant.
- **CPU only, and slow** — ~13–17 s per photo on an idle 6-core machine.
- **English, Australian weeds, Australian soils.**
- **The gallery and the v3 training corpus are not public** — third-party photograph and
  description licences. The runnable artefacts are the weights and the index.
- **No APK.** The Android app is source-only and still pins the older `augury-1b`
  formatter; the documented pipeline is the Python reader with `augury-3-vl`.

---

## Licences

- **Code:** Apache-2.0.
- **Model:** Apache-2.0, inherited from [openbmb/MiniCPM-V-4.7-1B](https://huggingface.co/openbmb/MiniCPM-V-4.7-1B); see [NOTICE](https://huggingface.co/RegeneratusLabs/augury-3-vl/blob/main/NOTICE).
- **Database:** CC-BY-4.0.
- **Retrieval index:** derived from a non-commercial gallery of iNaturalist photographs; the
  vectors inherit that constraint, and no photographs are redistributed.

Indicator claims are literature-based and not verified on-farm. AUGURY provides indicators
only — never management or remediation advice.

---

## Verified

Fresh-clone clean-room run on an independent machine: setup exit 0 with all hashes checked,
`selfcheck` 9/9 including a photo turn (`identified`, 6 facts, `verification: ok`), suite
23/23 with no failures. Model-card hashes match the Hub artefacts byte for byte.
