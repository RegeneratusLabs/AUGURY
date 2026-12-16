# AUGURY v3.1.0 — the field reader

**Name the weed, read the soil.** The same pipeline and honesty rules — with a reference photo
under each candidate instead of a guess.

![AUGURY's field reader on desktop](https://raw.githubusercontent.com/RegeneratusLabs/AUGURY/main/docs/release-v3.1.0/screenshots/field-reader-desktop.png)

v3.0.0 made AUGURY runnable end to end. v3.1.0 gives it the face of a field reader and makes
the uncertainty legible. The pipeline and the honesty rules did not change: the same model,
retrieval index, database and guards. The environment variables and start commands are
unchanged.

---

## The look

AUGURY now wears the shared Pinax theme: paper and ink, moss and brass, Fraunces for display,
Instrument Sans for interface text, IBM Plex Mono for codes. The families are self-hosted
subsets under `web/theme/fonts/`; the shared theme also carries GFS Didot for the Πίναξ
wordmark. The page makes no external requests and loads no external fonts.

That look lives in static files under `web/`. The stdlib Python server serves them as-is;
there is no build step. The theme files — `theme.css`, `fonts.css` and the font binaries —
match the shared Pinax theme. The layout is responsive down to 320 px, and `?embed=1` hides
the AUGURY brand so the page can sit inside the Pinax shell.

## The direction

A field chat, not a form. A photo, a question and the answer arrive in one thread, with the
source row folded out under the answer rather than parked in a separate panel. The streamed
draft is shown dimmed and is replaced by the verified text when the model's answer has been
checked.

The new surface shares a visual system with other field apps, but it remains its own app: the
same Python server and turn routing, its own page. The `POST /api/chat` turn contract is
unchanged apart from the optional `example` on candidates. The only new endpoint is
`GET /api/example/<url-quoted canonical>`.

## The gallery

When a photo lands in the low-confidence confirm band, AUGURY asks instead of guessing:
*"That looks like one of these. Which one is it? I don't want to guess from a photo."* Each
candidate now shows a reference photo under the species name, with its source and licence and,
where available, a link to the iNaturalist photo page. Clicking a card selects the species,
the same as the old text chip; text chips remain the fallback when no photo exists.

The examples come from the local reference gallery (`data/vision/images/<canonical>/` and its
`sources.jsonl` sidecar). Selection is deterministic, path-safe and licence-ordered: cc0, then
cc-by, then cc-by-sa. A cc-by-nc, unknown or unlicensed file is never used. The server adds an
optional `example` object to candidate payloads and serves the image at
`GET /api/example/<url-quoted canonical>`. Old saved sessions are restored and backfilled on
read, without rewriting the stored session.

170 of the 173 species in the active v3 index have a permitted example. `Ficaria verna`,
`Melandrium rubrum` and `Tormentilla erecta` have no gallery directory and stay text-only.

The gallery is a private local working copy: not bundled, not fetched from the network, not
redistributed. A public clone without the gallery still gets the text-chip fallback. The
sidecars do not contain photographer names, so the credit shows the source and licence and
links to the photo page; author attribution would be needed before any display beyond the
local checkout.

## Run it

Base setup has not changed. The one setup command and the requirements are in
[RUN.md](https://github.com/RegeneratusLabs/AUGURY/blob/main/RUN.md) and the
[v3.0.0 release notes](https://github.com/RegeneratusLabs/AUGURY/blob/main/docs/release-notes-v3.0.0.md).
Once the environment is in place:

```bash
sh scripts/run_narrator.sh                            # terminal 1 — llama-server on :8091
.venv-augury/bin/python scripts/serve_augury_web.py  # terminal 2 — the field reader on :8095
```

Open **http://127.0.0.1:8095**. The page served there is the field reader described here.

## Screenshots

Captured from the released page at 1440×900 (desktop) and 780×1688 (mobile). The landing and
reading views are the real reader; the reading is a typed lookup with the data row open. The
confirm views show an illustrative low-confidence result with CC0 reference photos — the
confirm text, candidate cards, examples and credits are rendered by the released code.

**Desktop landing.**

![AUGURY field reader, desktop landing](https://raw.githubusercontent.com/RegeneratusLabs/AUGURY/main/docs/release-v3.1.0/screenshots/field-reader-desktop.png)

**Desktop confirm, with a reference photo under each candidate.**

![AUGURY field reader, desktop confirm with candidate reference photos](https://raw.githubusercontent.com/RegeneratusLabs/AUGURY/main/docs/release-v3.1.0/screenshots/confirm-photos-desktop.png)

**Mobile reading, with the data row open.**

![AUGURY field reader, mobile reading with the data row expanded](https://raw.githubusercontent.com/RegeneratusLabs/AUGURY/main/docs/release-v3.1.0/screenshots/reading-mobile.png)

**Mobile confirm, with candidate reference photos.**

![AUGURY field reader, mobile confirm with candidate reference photos](https://raw.githubusercontent.com/RegeneratusLabs/AUGURY/main/docs/release-v3.1.0/screenshots/confirm-photos-mobile.png)

## Also in this release

- **The page is now static files.** The reader's HTML, CSS, script, theme and fonts live under
  `web/` instead of being embedded in the server, and are served by the same stdlib Python
  server.
- **The web-chat suite is 77 checks.** It now smoke-tests that the page and its JS, CSS, shared
  theme and self-hosted font are served, plus the example endpoint, licence preference and
  exclusion, a traversal-looking URL returning 404, and session backfill. The full suite is
  still 23 test files, all passing.
- **The data gate's checklist is stated as AUGURY's own.** The spec and audit docstrings now
  record that the 13 checks and their thresholds are AUGURY's, not conformance criteria from
  OpenBMB's L0–L4 paper (arXiv:2602.09003), which publishes no numeric thresholds or audit
  procedure.

## Verified

- `.venv-augury/bin/python tests/test_web_chat.py` — 77 checks, all passing. The suite runs the
  real router, verifier, guard and session store against a fake model, fake retrieval and fake
  species database, with no model and no network.
- `.venv-augury/bin/python tests/run_all.py` — all 23 test files pass.
- `node --check web/app.js` — passes.
- Live deployment: `/api/health` ok; `GET /api/example/acacia%20nilotica` returns a 375×500
  JPEG; a missing example and a traversal URL return 404.
- Screenshots were generated from the running page at 1440×900 and 780×1688. Candidate
  reference-photo screenshots use CC0/permitted local-gallery photos.

## Known limits

- **Reference photos are local only.** A candidate card has a photo only when the local gallery
  holds a permitted one. A fresh clone gets the text chips; the gallery is not shipped, and the
  sidecars carry no photographer names.
- **Coverage is the binding constraint** — 173 of 2,256 species. A plant outside the index comes
  back as *"not in the library"*, never as a guess.
- **Retrieval comes first.** If it names the wrong species, the answer is confidently wrong;
  the verifier catches invented numbers, not a misidentified plant.
- **CPU only, and slow** — one request at a time.
- **The gallery and the v3 training corpus are not public** — third-party photograph and
  description licences. The published weights and index are the runnable artefacts.
- **No APK.** The Android app is source-only and still pins the older `augury-1b` formatter.

## Licences

- **Code:** Apache-2.0.
- **Model:** Apache-2.0, inherited from
  [openbmb/MiniCPM-V-4.7-1B](https://huggingface.co/openbmb/MiniCPM-V-4.7-1B); see
  [NOTICE](https://huggingface.co/RegeneratusLabs/augury-3-vl/blob/main/NOTICE).
- **Database:** CC-BY-4.0.
- **Retrieval index:** derived from a non-commercial gallery of iNaturalist photographs; the
  vectors inherit that constraint, and no photographs are redistributed.
- **Candidate reference photos:** local gallery photos used under cc0, cc-by or cc-by-sa, never
  cc-by-nc or unknown, with source and licence shown.

Indicator claims are literature-based and not verified on-farm. AUGURY provides indicators
only — never management or remediation advice.
