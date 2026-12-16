# AUGURY — run it from a fresh clone

This is the public walkthrough for the runtime path: photo or species name in, a
verified soil-indicator reading out. The code is in this repository; the weights
and the retrieval index are two Hugging Face downloads that `setup_augury.py`
fetches and checks. Nothing here needs a GPU.

## 1. What you get

AUGURY names a plant from a photograph (DINOv2 + FAISS retrieval over a curated
gallery), looks that species up in a researched indicator database, and has a
small fine-tuned vision-language model (MiniCPM-V 4.7 1B, run under llama.cpp)
narrate the database row in plain language. A verifier strips any sentence the
row does not support, and a management guard declines spray/plough/graze advice
before generation. The retrieval gallery covers **173 species**; anything outside
it must come back as "not in the library". The output is **indicators only**:
moisture, pH, fertility, structure, salinity, and similar. It is not management
advice.

```
photo ──► DINOv2 ──► FAISS retrieval ──► species
                                          │
question ─────────────────────────────────┤
                                          ▼
              DB row ──► v3 narrator ──► verifier ──► management guard ──► answer
```

## 2. What you need

- **Python 3.10 or newer.** `run_narrator.sh` is POSIX shell; `setup_augury.py` is
  standard-library only except the optional encoder prefetch, which uses
  `huggingface_hub` from `requirements.txt`. The retrieval, selfcheck, web service
  and tests need the virtualenv.
- **About 6 GB free disk**: 1.8 GB of weights (677 MB Q4 narrator + 1.1 GB
  projector), a 24.7 MB retrieval bundle that becomes about 50 MB once extracted
  and the faiss index is built, about 0.65 GB for the DINOv2 encoder cache, and
  roughly 2 GB for the Python environment.
- **About 6 GB RAM** while the Q4 narrator is resident. Close other large apps
  first.
- **No GPU.** The verified path is CPU-only.
- **llama.cpp release b12814 or newer.** The MiniCPM-V 4.7 projector
  (`PROJECTOR_TYPE_MINICPMV4_7`) needs llama.cpp PR #29416, merged 2026-10-10.
  Older builds cannot load the projector.
- **Time**: about 13-17 seconds per photo after the model is warm on an idle
  6-core machine, one request at a time. A machine that is already running other
  work is slower. The first photo is slower because the encoder is loaded (and downloaded
  on a machine that skipped the prefetch).

## 3. Quickstart

Run these from the directory where you keep projects.

```bash
git clone https://github.com/RegeneratusLabs/AUGURY.git
cd AUGURY
python3 -m venv .venv-augury
. .venv-augury/bin/activate
python -m pip install --upgrade pip
```

Install torch from the CPU wheel index first, then the rest of the runtime. GPU
users should install the CUDA torch build that matches their driver instead of
the first command.

```bash
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
```

Get a llama.cpp build. This is the Linux x86_64 release of b12814; on another
platform, build from source (see troubleshooting) or point
`AUGURY_LLAMA_SERVER` at a binary you already have.

```bash
curl -L -o /tmp/llama-b12814.tar.gz https://github.com/ggml-org/llama.cpp/releases/download/b12814/llama-b12814-bin-ubuntu-x64.tar.gz
mkdir -p models/llama-b12814
tar xzf /tmp/llama-b12814.tar.gz -C models/llama-b12814 --strip-components=1
chmod +x models/llama-b12814/llama-server
```

Fetch, verify and place the two published downloads. This writes
`models/augury-3-vl/` and `data/vision/index-v3/`, builds `index.faiss` from the
published embeddings, and prefetches the DINOv2 encoder. The index bundle is
[vision-index-v3.tar.gz](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index/resolve/main/vision-index-v3.tar.gz)
(24.7 MB, sha256 `6e82348f5edd6c39f3d8078e627dfa399125f6dc9a6b86b1d06b854c911664f5`).

```bash
python3 scripts/setup_augury.py
```

If you do not want the encoder prefetched (the first photo will download it), add
`--skip-encoder`. The optional f16 narrator (2.0 GB) is fetched only with
`--full`; the default is Q4_K_M. `--no-verify` skips the sha256 checks and is not
recommended; `--check` reports what is missing without downloading anything.

Start the narrator. Leave it running; it prints its URL and waits.

```bash
sh scripts/run_narrator.sh
```

In a second terminal, start the web reader.

```bash
.venv-augury/bin/python scripts/serve_augury_web.py
```

Open **http://127.0.0.1:8095**, send a photo, and ask a question in the same turn
(*"what is this?"*). The default region is Australia; the page has a region
selector.

The commands below assume the virtualenv is active, so `python3` is the venv
interpreter. `run_narrator.sh` is plain `sh` and needs no Python. `setup_augury.py`
is standard-library only apart from the encoder prefetch: run it with the venv
Python and every step works, run it with a system Python that has none of
`requirements.txt` and the prefetch is the one step that fails — add
`--skip-encoder` to finish without it (the first photo then downloads the
encoder). `selfcheck.py`, the web service, `augury_chat.py` and the test suite
need the venv Python (`.venv-augury/bin/python` or an activated venv).

To use an index kept somewhere else, pass `--index-dir` to the web service or set
`AUGURY_INDEX_DIR`. The default resolution is: `--index-dir`, then
`AUGURY_INDEX_DIR`, then `data/vision/index-v3`, then `data/vision/index` — and a
directory only counts when it is searchable (`keys.json` plus either
`embeddings.npy` or `index.faiss`), so a half-populated checkout cannot silently
turn every photo into "not in the library". The service also takes `--host` (default `127.0.0.1`),
`--port` (default `8095`) and `--base-url` (default `http://127.0.0.1:8091`).

## 4. Verify it

The first command is local only (it may load the encoder from cache). Run it from
the repository root.

```bash
.venv-augury/bin/python scripts/selfcheck.py --offline
```

Expected tail: `5 passed, 0 failed`. It reports the index vector count, the
number of species, the calibrated bands, whether PCA whitening is present, the
species-DB lookup-key count, and whether the canonical/alias registries agree with
the index. The lookup-key count (2,313) is larger than the species count (2,256)
because aliases and merged duplicates are keys too.

Check the narrator as well:

```bash
.venv-augury/bin/python scripts/selfcheck.py --offline --base-url http://127.0.0.1:8091
```

Check the web service and one typed turn (start the web service first):

```bash
.venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095 --base-url http://127.0.0.1:8091
```

Check the full photo path with a real image. `--base-url` is what makes the
narrator row report instead of saying `[SKIP] narrator /health`:

```bash
.venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095 \
    --base-url http://127.0.0.1:8091 --photo /path/to/photo.jpg
```

The same path by name:

```bash
.venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095 \
    --base-url http://127.0.0.1:8091 --species "Cirsium vulgare"
```

Run the repository test suite (offline, no pytest):

```bash
.venv-augury/bin/python tests/run_all.py
```

Expected: `[tests] all 23 test file(s) passed`. Four of the test files contain
tests that read the photo gallery, the field photographs or a built `index.faiss`,
which are deliberately not shipped; on a clone without them those 13 individual
tests each print a `[skip]` line naming the missing path and the suite still exits
0. Everything that only reads tracked files still runs (for example 7 of the 9
eval-manifest tests, 8 of 9 contract tests, 4 of 7 split tests).

## 5. Use it from the API

The web service is a small JSON HTTP server. `GET /health` is a liveness check.

```bash
curl -s http://127.0.0.1:8095/health
```

A typed species turn, the same path as the page's text box:

```bash
curl -s http://127.0.0.1:8095/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"text": "Cirsium vulgare"}'
```

A photo turn. The image is raw base64, not a data URL:

```bash
curl -s http://127.0.0.1:8095/api/chat \
  -H 'Content-Type: application/json' \
  -d "{\"text\": \"what is this?\", \"image_b64\": \"$(base64 photo.jpg | tr -d '\n')\"}"
```

Both return:

```json
{
  "session": "32-hex-character id",
  "message": {
    "role": "assistant",
    "kind": "identified",
    "text": "The soil pH is ...",
    "species": "Cirsium vulgare",
    "facts": {"Soil pH": "...", "Moisture": "..."}
  }
}
```

`kind` is one of `identified`, `confirm`, `unknown`, `no_facts`, `followup`,
`declined`, `handoff`, `chat`, `error`. Keep `session` and send it back to
continue the thread; the server pins the species and its row to the session.
`region` defaults to `Australia`; `species` selects a candidate chip directly.
A `confirm` reply's candidates may carry an optional `example` object (`src`,
`credit`, and an `href` when a source URL is known). `GET /api/example/<url-quoted
canonical>` serves that reference photo from the local gallery when a permitted
file is present; the key is omitted when none is. The gallery is not part of a
fresh clone, so candidate cards fall back to text chips there.

Streaming uses the same body and emits server-sent events (`meta`, `draft`,
`final`, `error`):

```bash
curl -N -s http://127.0.0.1:8095/api/chat/stream \
  -H 'Content-Type: application/json' \
  -d '{"text": "what does capeweed indicate?"}'
```

The older `POST /api/read`, `POST /api/text` and `POST /api/followup` endpoints
still answer and are mapped onto the same turn router. The command-line
equivalent is:

```bash
.venv-augury/bin/python scripts/augury_chat.py --image photo.jpg \
    --base-url http://127.0.0.1:8091 --index-dir data/vision/index-v3
```

## 6. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `No llama-server found` | llama.cpp is not installed, or the build is older than b12814 | Download the b12814 release into `models/llama-b12814/` or build from source, then re-run `sh scripts/run_narrator.sh`. Point `AUGURY_LLAMA_SERVER` at a binary elsewhere. |
| Every photo comes back `unknown` / "not in the library" | The web service is using an empty or wrong index directory | Check that `data/vision/index-v3/keys.json` exists, run `python3 scripts/setup_augury.py`, and pass `--index-dir` or set `AUGURY_INDEX_DIR` if the index lives elsewhere. A genuinely unseen plant (outside the 173 species) also gets this answer. |
| Answers arrive empty, or only in the reasoning channel | The narrator was started without `--reasoning-format none` | Use `sh scripts/run_narrator.sh` (it always passes the flag), or add `--reasoning-format none` to a manual `llama-server` command. |
| Out of memory while loading the narrator | The f16 model is resident, or another large app is using RAM | Use the default Q4_K_M weights, close other apps, or lower the context: `AUGURY_CTX=4096 sh scripts/run_narrator.sh`. |
| The first photo takes a minute or more | DINOv2 is being downloaded/loaded for the first time (~350 MB) | Wait once. `setup_augury.py` prefetches it; later photos are back to seconds. |
| `ModuleNotFoundError: No module named 'faiss'` | `faiss-cpu` is missing from the environment | `pip install faiss-cpu`, or `pip install -r requirements.txt`. |
| A transformers version error while loading DINOv2 | The installed transformers is older than the runtime expects | `pip install 'transformers>=5.18'` and re-run. |
| `ValueError: label registry inconsistent ...` on startup | `canonical_map.json`/`alias_map.json` do not agree with the `keys.json` of the index being loaded (usually a hand-edited or mixed index directory) | Use a clean published index: point `--index-dir`/`AUGURY_INDEX_DIR` at a fresh extraction of the index tarball, or delete the local index directory and re-run `python3 scripts/setup_augury.py --force`. Do not edit the maps to silence it. |

`setup_augury.py --check` is the fastest way to see which prerequisite is missing;
it prints a numbered list with the command that fixes each item.

## 7. What is NOT included, and why

- **The 15 GB image gallery and the rebuild path.** The gallery is a
  non-commercial aggregate of third-party photographs, with per-image licences
  (iNaturalist CC-BY/CC0/CC-BY-NC and others). It cannot be redistributed in this
  repository. The runtime artifact is the compact FAISS index, which is what
  `setup_augury.py` downloads. Rebuilding the gallery index requires the gallery
  and its per-species `sources.jsonl` sidecars; the builder is
  `scripts/vision/embed_gallery.py`, but the images are not here.
- **The v3 training corpus.** The narration corpus is derived from third-party
  field guides and books whose description licences do not permit redistribution.
  The published model weights are the runnable artifact; the corpus is not.
- **No APK.** `augury-android/` is source-only and builds with Gradle against a
  device.
- **Coverage limits.** The retrieval index covers **173 of the 2,256 species** in
  the database (7.7%). On 20 fresh third-party photographs, top-1 accuracy was
  **60%**. A plant outside the gallery is reported as unknown rather than guessed.
  Coverage, not narration quality, is the binding constraint.

## 8. Licences

- **Code:** Apache-2.0. See [LICENSE](LICENSE).
- **Species database** (`data/research/database-merged.json`, `data/vision/species_list.json`)
  and generated training data: **CC-BY-4.0**. See [LICENSE-DATA](LICENSE-DATA).
- **Model:** `RegeneratusLabs/augury-3-vl` inherits **Apache-2.0** from its base
  model, [openbmb/MiniCPM-V-4.7-1B](https://huggingface.co/openbmb/MiniCPM-V-4.7-1B).
  The model card states the scope and the management boundary.
- **Gallery photographs:** not redistributed. They carry per-image licences;
  the aggregate is non-commercial. Third-party test photographs are committed as
  metadata (source, licence, attribution, URL, sha256), not as bytes.
