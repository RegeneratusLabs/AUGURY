# AUGURY

**Name the weed, read the soil.** AUGURY turns a photo of a plant — or its name — into the
soil conditions that plant indicates: moisture, pH, fertility, structure, salinity. Plain
language, in a chat, with the database key cited behind every factual sentence.

> "The plant is the mirror of the soil." — Gérard Ducerf

```
photo or name → retrieval (DINOv2 + FAISS) → species database row
              → narrator (MiniCPM-V 4.7 1B) → verifier → answer
                                              └ management guard: indicators only
```

The species is **retrieved**, the facts come from a **curated database**, and the model only
narrates the row it is handed. Ask it to answer from memory and it invents numbers — so the
row is always supplied, a verifier checks every sentence against it, and a code guard declines
management advice (*"what should I spray?"*) before the model runs.

## The field reader

![AUGURY's field reader on desktop: a plant photo, a question and an answer in one chat thread, with candidate species cards showing reference photos](docs/release-v3.1.0/screenshots/confirm-photos-desktop.png)

The web reader is now a field chat on the shared Pinax theme — paper and ink, moss and brass,
self-hosted type, no external requests. A photo, a question and the answer share one thread;
the source row folds out under the answer, and the streamed draft is dimmed until it is
verified.

When a photo is uncertain, AUGURY asks which of three candidates it is and puts a reference
photo under each species name rather than guessing. Those photos come from a private local
reference gallery: they are absent on a fresh clone, which falls back to text chips, and only
permitted licences (cc0, cc-by, cc-by-sa) are used.

## What it achieves

| | |
|---|---|
| Species in the database | **2,256** (2,239 with indicator data; Europe · UK · Australia) |
| Species the photo path can recognise | **173** — 7.7% of the database |
| Top-1 on 20 fresh third-party photographs | **60%** — the honest deployment number |
| Top-1 on the calibration holdout | 85.87% |
| Grounded claims / correct citations | **100% / 100%** (n=219) |
| Invented numbers | **0.0%** (n=219) |
| Multi-turn coherence | **98%** (n=100 conversations) |
| Refusals of out-of-scope questions | **95.6%** (n=180); the code guard is what makes it safe |
| Speed | ~13–17 s per photo, CPU, one request at a time |

Coverage is the binding constraint: a plant outside the 173 comes back as *"not in the
library"*, never as a guess.

## Run it

Python 3.10+, [llama.cpp b12814 or newer](https://github.com/ggml-org/llama.cpp/releases/tag/b12814)
(the MiniCPM-V 4.7 projector landed in PR #29416), ~6 GB disk, ~6 GB RAM. No GPU.

```bash
git clone https://github.com/RegeneratusLabs/AUGURY.git && cd AUGURY
python3 -m venv .venv-augury && . .venv-augury/bin/activate
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
python3 scripts/setup_augury.py        # 1.8 GB of weights + 24.7 MB index, sha256-checked
sh scripts/run_narrator.sh             # terminal 1: llama-server on :8091
.venv-augury/bin/python scripts/serve_augury_web.py   # terminal 2: field reader on :8095
```

Open **http://127.0.0.1:8095** (the field reader) and send a plant photo and a question.
`POST /api/chat` does the same from code. Full walkthrough, API and troubleshooting: [RUN.md](RUN.md).

Prove the install:

```bash
.venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095 \
    --base-url http://127.0.0.1:8091 --photo your-photo.jpg
# 9 passed, 0 failed — including a full photo turn
```

Just want the database? Open [`augury.html`](augury.html) — one file, no install, no model,
no network.

## What is in this repo

| | |
|---|---|
| [`scripts/serve_augury_web.py`](scripts/serve_augury_web.py) | the chat reader: photo and question in one turn, sessions, follow-ups |
| [`web/`](web/) | the field reader's static page, the shared Pinax theme files, self-hosted fonts |
| [`scripts/vision/photo_id.py`](scripts/vision/photo_id.py) | DINOv2 + FAISS retrieval, calibrated accept/confirm bands |
| [`scripts/species_lookup.py`](scripts/species_lookup.py) | the database lookup — the only source of facts |
| [`scripts/verify_claims.py`](scripts/verify_claims.py), [`scripts/management_guard.py`](scripts/management_guard.py) | the two boundaries, in code |
| [`scripts/setup_augury.py`](scripts/setup_augury.py), [`scripts/selfcheck.py`](scripts/selfcheck.py), [`RUN.md`](RUN.md) | fetch and prove it |
| [`augury.html`](augury.html) | the single-file name lookup |

The model, the retrieval index and the database live on the Hub:
[**augury-3-vl**](https://huggingface.co/RegeneratusLabs/augury-3-vl) ·
[**augury-vision-index**](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index) ·
[**augury-species-db**](https://huggingface.co/datasets/RegeneratusLabs/augury-species-db).

## Limits

- **Coverage.** 173 of 2,256 species. Raising it is the next real piece of work.
- **Reference photos need the local gallery.** Candidate cards show one only when the local
  gallery holds a permitted image; a fresh clone gets the text chips, and the gallery is not
  shipped.
- **Retrieval comes first.** If it names the wrong plant, the answer is confidently wrong; the
  verifier catches invented numbers, not a misidentified species.
- **CPU only, and slow.** ~13–17 s per photo on an idle 6-core machine.
- **English, Australian weeds, Australian soils.**
- **The gallery and the v3 training corpus are not public** — third-party photograph and
  description licences. The published weights and index are the runnable artefacts.
- **No APK.** `augury-android/` is source-only and pins the older `augury-1b` formatter.

## Docs and licence

[Run guide](RUN.md) · [Release notes](docs/release-notes-v3.1.0.md) ·
[Chat surface](docs/WEB-CHAT.md) · [Release: v3.1.0](https://github.com/RegeneratusLabs/AUGURY/releases/tag/v3.1.0)
· [Previous: v3.0.0](https://github.com/RegeneratusLabs/AUGURY/releases/tag/v3.0.0)

Apache-2.0 code · CC-BY-4.0 database · the retrieval index is derived from a non-commercial
photo gallery and inherits that constraint; no photographs are redistributed. Indicators only —
never management or remediation advice.
