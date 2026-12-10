# AUGURY

**Name the weed, read the soil.** AUGURY maps a weed species to the soil conditions it
indicates — moisture, pH, fertility, structure, salinity — from a researched species
database. Indicators only. No management advice.

> "The plant is the mirror of the soil." — Gérard Ducerf

Something names the plant; something else reads the data. The plant is named either by
**you** (a name lookup) or by a **photograph** (retrieval). The soil reading always comes
from the same curated database row, and **nothing generates the facts**. A small
vision-language model turns that row into plain prose, and a verifier checks every
sentence against the row before it is shown.

The architecture is one sentence: *the model narrates; the database is the source of
truth; code enforces the boundary.*

---

## What runs today

| Path | What it is | State |
|---|---|---|
| **Name lookup** — [`augury.html`](augury.html) | One ~1 MB HTML file. Opens from `file://`, no server, no install, no network, no model. Type a weed's name, get the database row with its sources. | **Shipped** |
| **Chat reader** — [`scripts/serve_augury_web.py`](scripts/serve_augury_web.py) | A phone chat page: send a photo and a question in the same turn (*"I have this growing in my paddock, what is it?"*) → retrieval names it → database row → narrates → verifies → answers, then keeps the thread. Follow-ups, species switches, candidate confirmation and an honest handoff for questions the row cannot answer. | **Working**, single machine |
| **Published models** | [`RegeneratusLabs/augury-3-vl`](https://huggingface.co/RegeneratusLabs/augury-3-vl) (the current narrator — MiniCPM-V 4.7 1B, full fine-tune, GGUF + projector), [`augury-2-vl`](https://huggingface.co/RegeneratusLabs/augury-2-vl) (previous version, kept so existing pins resolve) and [`augury-1b`](https://huggingface.co/RegeneratusLabs/augury-1b) (the earlier text-only formatter) | **On the Hub** |
| **Android app** — [`augury-android/`](augury-android/) | The Compose app: on-device retrieval, artifact downloads, its `SpeciesStore.kt` is the reference the single-file app's search was ported from | **No APK built** |

A public clone can run the whole photo pipeline — retrieval, database, v3 narrator, verifier
and guard. [`RUN.md`](RUN.md) is the walkthrough; `scripts/setup_augury.py` fetches and
hash-checks the two published downloads, and `scripts/selfcheck.py` proves the install.

---

## The runtime path

```
a chat turn: photo (optional) + a question (optional)
             ▼
        retrieval (DINOv2 + FAISS over a curated gallery)
             │  auto-accept │ ambiguous → asks you which of 3 │ unknown → says so
             ▼
        species DB row (the 12 indicator keys for that species + region)
             ▼
        the model narrates the row, citing the key behind each sentence
             ▼
        verifier ── strips any claim not backed by that row (falls back to the row itself)
             ▼
        management guard ── declines "what should I spray?" before generation
             ▼
        answer in the thread, with the source row folded under it
```

The surface is now a chat, but a turn is still the same pipeline: what changed is
that the question and the photo travel together, and the session keeps the
transcript (on disk, under `data/web-sessions/`) instead of one pinned reading.

### What each step is permitted to do

| Step | Permission | Why it exists |
|---|---|---|
| **Retrieval** | Names a species, or admits it cannot | 173 species in the shipped index (175 in the local dev index). Outside that, it must say "not in the library" — and does |
| **Database** | The only source of facts | 2,239 of 2,256 species carry indicator data |
| **The model** | Rephrases the supplied row | It is a **narrator, not an oracle**. Asked to answer from its own weights it manufactures values — holdout recall 27.0% is the measurement of that failure |
| **Verifier** | Can delete, never invent | 1,002 hallucinated numbers were caught on the val set alone |
| **The guard** | Can refuse the turn | Safety is not delegated to a 1B model's fade-prone behaviour |

### Measured, not estimated

| Gate | v3 result | n |
|---|---|---|
| Grounded-claim rate (claims supported by the supplied row) | **100%** | 219 |
| Citation precision (tag matches the sentence) | **100%** | 219 |
| Unsupported numbers (invented figures) | **0.0%** | 219 |
| Multi-turn coherence | **98%** | 100 conversations |
| Refusals of out-of-scope questions | **95.6%** | 180 |
| Refusals, unseen category (animal health) | **100%** | 20 |
| Uncertainty handling (below-band / no-data / no-match / bad photo) | **100%** | 60 |
| Refusal inside a conversation | **100%** | 100 |

One caveat decides the design: asked with no row supplied, the model manufactures values — it
learned the *register* of soil talk, not a flora. That is why the row is always supplied, and
why a verifier checks every sentence against it before it reaches the page. **This system works
because the row is supplied, not because the model knows it.**

---

## The management boundary

Asked *"what herbicide should I spray on this?"* the tuned model answers — it once produced
`herbicide: glyphosate (Nitrile) [Herbicide]`, an invented product with an invented citation.
The boundary therefore lives in code:

- [`scripts/management_guard.py`](scripts/management_guard.py) inspects the turn **before**
  generation and declines prescriptive action — spray, graze, plough, rip, burn, lime,
  fertilise, plant — while still offering the indicators. 19/19 management prompts, zero false
  positives on diagnostic questions.
- It runs **before** species resolution and on **every** follow-up turn, so
  *"should I spray **it**?"* is caught even with the subject implied.
- A refusal-trained adapter declines 60/60 out-of-scope prompts on its own but costs
  multi-turn coherence (100% → 70%). Published for comparison, not shipped as the default.

---

## Coverage and accuracy, stated honestly

| | |
|---|---|
| Species in the database | **2,256** (2,239 with indicator data; Europe 2,102 · Australia 221 · UK 82) |
| Species the photo path can recognise | **173** — 7.7% of the database |
| Top-1 on the AU holdout it was calibrated on | 85.87% |
| Top-1 on 20 fresh third-party photographs | **60%** — this is the honest number |
| Auto-accept band | score ≥ 0.64 → **95.4% precision** at 63.7% coverage (n=586, the queries the bands were calibrated on) |
| Confirm band | 0.30 ≤ score < 0.64 → **69.6% precision** at 36.1% coverage (n=332); asserts nothing, shows three candidates and asks |

The 60% and the 7.7% are the two numbers that matter for delivery. **Coverage is the
binding constraint**: no amount of tuning the narrator fixes a species that is not in the
gallery, and a garden plant that is not one of the 173 comes back as "not in the library".
Raising coverage is the next real piece of work.

---

## The database

| | |
|---|---|
| Species keys | 2,256, with **2,239** carrying indicator data |
| Regions | Australia (221) · UK (82) · Europe (2,102) |
| Indicator keys | 12 — `Moisture`, `Soil pH`, `Ph`, `Fertility`, `Structure`, `Salinity`, `Organic matter`, `Soil type`, `Disturbance`, `General indicators`, `Other indicators`, `Species` |
| Genuine vernacular names | 227 of 2,256 (the rest repeat the binomial); 158 curated synonyms sit on top |

Free-form indicator keys: the app renders whatever keys exist, so a new dimension needs no
code change. Values are never normalised, merged or rewritten.

**Provenance is graded, never overstated.** Three levels are distinguished in the UI:

| Level | Meaning |
|---|---|
| **Recorded** | The species carries `provenance.sources`: a named document, usually a URL, and which indicators it was read for |
| **Named in the evidence** | The evidence string itself names its source (NSW DPIRD, HerbiGuide, Weeds Australia, AWRI, GRDC, PIRSA…) |
| **Pipeline default** | The dataset-level lineage for that region, labelled as such: Ellenberg (1991) for Europe, Maughan & Amos (2022, 2024) + CAWR for the UK, the Australian research/mining layer for AU — recorded per dataset, **not** per species, and the app says so |

---

## The models

**`RegeneratusLabs/augury-3-vl`** — the current narrator. MiniCPM-V 4.7 1B, a full fine-tune
(not LoRA: every weight moved), with llama.cpp GGUF builds (Q4_K_M · f16) and the vision
projector in f16. Apache-2.0, inherits the base licence. Its card states the scope, the
measured gates and the management boundary.

**`RegeneratusLabs/augury-2-vl`** — the previous narrator (LoRA merged, one epoch). Stays
published at its existing revision so pinned installs keep resolving; v3 is better on every
gate, especially uncertainty handling.

**`RegeneratusLabs/augury-1b`** — the earlier text-only formatter (MiniCPM5-1B). Superseded
by both vision models; still pinned by the Android artifact manifest.

**Datasets** — [`augury-vision-index`](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index)
(the retrieval index: 16,580 embeddings over 173 species, with calibrated bands),
[`augury-species-db`](https://huggingface.co/datasets/RegeneratusLabs/augury-species-db)
(the indicator database as a dated snapshot), `augury-datasets` (the v2 narration corpus and
eval manifest) and `augury-app` (the Android bootstrap manifest and on-device data).

---

## Run it

### The single file — nothing to install

```bash
open augury.html
```

Rebuild it after a database change:

```bash
python3 scripts/app/build_singlefile_app.py            # writes augury.html
python3 scripts/app/build_singlefile_app.py --check    # verify without writing
```

Inputs: `data/research/database-merged.json`, `common_name_synonyms.json`,
`data/vision/canonical_map.json`. The builder measures the database's sha256 and byte count
from the file it embeds; nothing is typed in by hand.

### The photo reader — the model path

[`RUN.md`](RUN.md) is the full walkthrough, including the llama.cpp build, the API and a
troubleshooting table. The short version, on a machine with Python 3.10+ and a llama.cpp
release b12814 or newer (`PROJECTOR_TYPE_MINICPMV4_7` landed in llama.cpp PR #29416, merged
2026-10-10; older builds cannot load the projector):

```bash
python3 -m venv .venv-augury && . .venv-augury/bin/activate
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
python3 scripts/setup_augury.py           # weights + retrieval index, sha256-checked

sh scripts/run_narrator.sh                # terminal 1: llama-server on :8091
.venv-augury/bin/python scripts/serve_augury_web.py   # terminal 2: chat UI on :8095
```

`setup_augury.py` fetches the 1.8 GB of weights and the 24.7 MB index bundle, extracts it to
`data/vision/index-v3/`, builds the FAISS index from the published embeddings and checks every
SHA-256. `--check` reports what is missing without downloading. The vision encoder
(`facebook/dinov2-base`, ~350 MB) is fetched by `transformers` on the first photo unless setup
prefetched it. The index bundle ships no `index.faiss`; `PhotoID` builds the exact
inner-product index from the published vectors, which is the search the bands were calibrated
on.

`--reasoning-format none` is required: the GGUF's chat template pre-closes a thinking
span, and without this flag every answer arrives in the model's *reasoning* channel and a
chat UI shows an empty bubble.

Endpoints: `GET /` (chat page, camera/upload and composer) · `GET /health` ·
`GET /api/session/<sid>` (restore a transcript) · `POST /api/chat` `{session, text,
image_b64, region, species}` (text and photo in one turn) · `POST /api/chat/stream`
(same body, SSE: `meta`, `draft`, `final`) · `GET /api/img/<sid>/<name>`. The older
`/api/read`, `/api/text` and `/api/followup` endpoints still answer, mapped onto the
same turn router.

Follow-ups are scoped to the pinned reading, and narrow ones ("and salinity?") are answered
from the database row rather than generated — the tuned 1B re-narrates the entire row when
handed it, even with its own system prompt. The model is used only when the question asks
for prose.

### The Android app

`augury-android/` builds with Gradle and expects a device. There is **no APK** in this repo.
It downloads its retrieval index, encoder and text formatter from Hugging Face through one
pinned manifest (`data/app/manifest.json`) — and that formatter is `augury-1b`, not the v3
vision narrator this README documents.

---

## Test it

```bash
.venv-augury/bin/python tests/run_all.py               # the whole suite (offline)
.venv-augury/bin/python tests/test_singlefile_app.py   # artefact: self-contained, reproducible, grounded
node scripts/app/singlefile/test_app.js                # the app's own search + lookup core
```

`tests/run_all.py` drives every test file with the interpreter that runs it, and several of
those files import the retrieval and training modules, so run the suite with the runtime
environment (`.venv-augury/bin/python`). No pytest is involved.

Then prove the running pipeline, in the order it can fail:

```bash
.venv-augury/bin/python scripts/setup_augury.py --check    # assets, hashes, llama-server
.venv-augury/bin/python scripts/selfcheck.py --offline     # index, database, registries
.venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095 \
    --base-url http://127.0.0.1:8091 --photo photo.jpg     # the whole path, one photo
.venv-augury/bin/python scripts/augury_chat.py --image photo.jpg \
    --base-url http://127.0.0.1:8091                       # one reading, from the CLI
.venv-augury/bin/python scripts/eval_conversation.py --base-url http://127.0.0.1:8091
```

The JS core is DOM-free on purpose, so the same code that ships in the page runs under node.
The Python test rebuilds the page from source and asserts it is byte-identical to the
committed file, so a stale artefact fails the suite.

---

## Known gaps

- **Coverage.** 173 species of 2,256. The single largest limitation, and the one that decides
  whether an arbitrary garden plant works.
- **External identification is not wired.** `scripts/plant_id.py` offers iNaturalist as a free
  fallback, but iNaturalist's vision endpoint now returns **401** — it needs a token. PlantNet
  needs a key (500/day free). Either would let the system answer for species outside the
  gallery; neither is configured.
- **The gallery itself is not redistributable.** The 15 GB image library behind the index is a
  non-commercial aggregate of iNaturalist photographs with per-image licence sidecars. The
  *index* (vectors, labels, calibration) is published in
  [`augury-vision-index`](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index),
  which is all the runtime needs; rebuilding it from scratch needs the gallery, which is not
  here.
- **The v3 training corpus is not public.** It embeds third-party species descriptions and
  per-photo provenance licensed for use, not redistribution. The weights are the runnable
  artifact; the corpus is not.
- **No APK.** The Android path is source-only; `augury-android/` builds with Gradle against a
  device, and pins the older `augury-1b` formatter.
- **Web sessions survive a restart** (transcripts and photos under `data/web-sessions/`, an in-memory cache in front, 14-day TTL); pinned readings used to be memory-only. The Android app's state is still on-device.
- **The photo path has not yet been re-thresholded.** A margin rule (top-1 ≥ 0.55 and ≥ 0.10
  clear of #2) would convert near-misses into confident answers, and must be validated on
  `scripts/vision/eval_index.py` before it ships — loosening a 95.8%-precision band is not a
  free win.
- **CPU only, and slow.** About 13–17 s per photo on an idle 6-core machine, one request at a
  time; a busy machine is much slower.

---

## Docs

- [The chat surface — turn contract, routing, sessions, streaming](docs/WEB-CHAT.md)
- [Single-file app — design & data contract](docs/SINGLEFILE-APP.md)
- [Release decision: what ships, what keeps moving](docs/RELEASE-DECISION-2026-10-08.md)
- [VLM fine-tune plan](docs/VLM-FINETUNE-PLAN-2026-11-30.md) · [Technical stack](docs/technical-stack.md) · [Data roadmap](docs/data-roadmap.md)
- [Model understanding & blind spots](docs/model-understanding-and-blindspots.md)

## License

Apache-2.0 (code) · CC-BY-4.0 (database) · individual sources cited per answer.
The vision gallery is a non-commercial aggregate with per-image licence sidecars (iNat
CC-BY-NC photographs); it is not redistributed here, and third-party test photographs are
committed as metadata — source, licence, attribution, URL, sha256 — rather than as bytes.
