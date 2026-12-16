# The chat surface (web reader)

**Status:** working, single machine. `scripts/serve_augury_web.py`.

The reader used to be a form: take a photo, get one card, then a bolted-on
follow-up box. It is now a chat. A turn is a message that may carry a photo and a
question together, the session keeps a transcript, and the answer arrives in the
thread with the source row folded underneath.

The pipeline did not change. What changed is the **interface contract**: a turn is
no longer "a reading", it is "a message", and a message can contain both of the
things a farmer actually sends at once — *"I have this growing in my paddock,
what is it?"* with the photo attached.

```
POST /api/chat  {session?, text?, image_b64?, region?, species?}
             → {session, message}
```

`message` is the stored assistant turn: `{role, kind, text, facts?, species?,
candidates?, verification?}`. The client renders that; it does not compose
anything.

## Look and direction

The page is static: `web/index.html`, `web/app.css`, `web/app.js` and `web/theme/`,
served by the same stdlib Python server, with no build step. It uses the shared Pinax
theme — paper and ink, moss and brass, with Fraunces, Instrument Sans and IBM Plex
Mono self-hosted under `web/theme/fonts/` (the shared theme also carries GFS Didot for
the Πίναξ wordmark). No external requests or font services are used.
`web/theme/theme.css`, `web/theme/fonts.css` and the font binaries are the shared Pinax
theme files.

One thread and one composer: a turn can carry a photo and a question together, and the
answer lands in the thread. The source row folds out under the answer; the streamed
draft is shown dimmed until the verified text replaces it. The layout holds down to
320 px. `?embed=1` hides the AUGURY brand so the page can sit inside the Pinax shell.

A low-confidence confirm shows candidate cards: a reference photo under each species
name when the local gallery has one (see below), and a text chip when it does not.
Clicking a card selects the species, the same as a chip.

## Turn routing, in order

The order is load-bearing, not incidental:

1. **The management guard** (`management_guard.is_management_question`) runs on
   every route, and before any route that could answer with a reading:
   - a photo turn still *identifies* the plant (retrieval is not generation, and
     the decline can then name it), but nothing is narrated;
   - a species pick from a chip is checked, so tapping a candidate while typing
     "should I spray it?" is a decline, not a reading with the question dropped;
   - a pending candidate list does not absorb "should I spray the second one?",
     even though that sentence carries an ordinal;
   - a turn that is *only* a plant name is a lookup, not advice — "Sow thistle"
     is a real common name and "sow" is also a management verb.
2. **Explicit species** (`species` from a candidate chip) → read that species.
3. **A photo** → retrieval → auto / confirm / unknown / no-facts, then read.
4. **A typed reply that names a pending candidate** ("the second one",
   "parkinsonia") → read that candidate. This is what makes a confirm turn a
   conversation rather than a form.
5. **Smalltalk** — a greeting is matched on the *whole* turn, so
   "hi, is it bad for sheep?" reaches the handoff instead of "G'day, ask away".
6. **Follow-up on the pinned species** — a single indicator key is answered from
   the row (exact, instant, no model); a named other species switches the
   reading; a prose request goes to the model with `FOLLOW_SYSTEM`; anything else
   is a handoff.
7. **Typed species lookup** → the same reading path as a photo.

## Answer classes

| kind | who composes it | what it may say |
|---|---|---|
| `identified` | lead (code) + narration (model, verified) | the DB row, cited |
| `confirm` | code | three candidates, asks which |
| `unknown` / `no_facts` | code | it does not know / has no row |
| `followup` | code (key lookup) or model (verified) | the row |
| `declined` | `management_reply` | indicators, no prescription |
| `handoff` | code | names its scope, quotes keys, points to an agronomist/extension service |
| `chat` | code | greeting, capability, thanks |
| `error` | code | what failed |

`handoff` is the class the chat needed. The old fallback — *"I can only read the
indicator row in my database, and it doesn't record that"* — is true and reads as
broken. The handoff still asserts nothing outside the row; it names what the row
does hold and passes the decision on. When the question names an indicator the row
lacks ("and salinity?"), it says so directly: *"I don't record salinity for Onion
weed — the row holds General indicators."*

## Presentation

The bubble is prose, not a record dump. Three things make that true and none of
them touch a fact:

- the model is called with `enable_thinking: false` — otherwise MiniCPM-V's
  template puts the whole answer in the reasoning channel and `content` comes
  back empty, which used to trigger the template fallback (a field list);
- the verifier's `[Key]` citations are stripped for display (`strip_citations`),
  because the data row underneath is the citation;
- the model's field-line register is rewritten into sentences
  (`naturalise` / `sentence_for`): "For moisture: fresh to dry [Moisture]." →
  "The moisture is fresh to dry."

The 1B cannot do better than this on its own: asked to "rewrite as two natural
sentences" it echoes the input, and an example-driven prompt still yields
"X reads Y". Genuine flowing prose needs a code-side composer that paraphrases
values (a product decision, because it edits wording) or a stronger narrator
model. The data row is what makes the terse register acceptable meanwhile.

### Candidate reference photos

A `confirm` candidate may carry an optional `example` so the bubble can show a
reference photo beneath the species name:

```json
{"src": "/api/example/cirsium%20vulgare", "credit": "iNaturalist · CC0",
 "href": "https://www.inaturalist.org/photos/768461513"}
```

`src` is `GET /api/example/<url-quoted canonical>`, which serves the image bytes
from the local reference gallery (`data/vision/images/<canonical>/` and its
`sources.jsonl` sidecar). The gallery is a private local working copy: never
bundled and never fetched from the network. Only permissive licences are used —
cc0, then cc-by, then cc-by-sa — and NC or unknown licences are never used,
with no fallback to an unlicensed file. `credit` is the friendly source and
licence ("iNaturalist · CC0"); `href` appears only when a real source URL can be
formed (an inaturalist photo with a numeric id). The `example` key is omitted
when no permitted file exists, so the UI must treat it as optional; the three
index species with no gallery directory simply get none. Restored sessions
backfill the example on read when the gallery now has one, without rewriting the
stored session.

## Verification is unchanged

Every model-produced answer still passes `repair_turn` before it is shown. The
streamed draft is labelled and dimmed in the UI and is replaced by the verified
text — the same draft-then-grounded pattern the Android app already used. The
lead sentence is composed from the same row in code, so it is safe by
construction.

## Sessions

`data/web-sessions/<32-hex-sid>/` holds `session.json` (transcript, pinned
species, region) and the photos (`img_<12hex>.<ext>`, served by
`GET /api/img/<sid>/<name>`). Sessions survive a restart; 200-session cap, 14-day
TTL, in-memory cache in front. `GET /api/session/<sid>` restores a transcript;
`/?s=<sid>` opens one directly.

Transcripts are capped at 60 messages. The model only sees the last few turns,
and never the initial reading — replaying it primes the 1B to re-narrate the whole
row on every question.

## Streaming

`POST /api/chat/stream` emits `meta`, `draft` (…), `final`, or `error`. The client
parses SSE from `fetch`, shows the draft dimmed, and swaps it for the verified
message. Measured against the real 1B on CPU: first draft at 2.4 s, final at
3.2 s for a follow-up; a photo turn is ~6 s end to end.

## What this deliberately does not do

- No management advice, ever — that is the guard, and it runs before generation.
- No facts outside the row. The handoff exists so the model is not asked to be
  helpful with knowledge it does not have.
- No multi-species comparison yet. Switching species works; "compare these two
  rows side by side" is the next natural addition.
- The Android app is still the wizard UI. It can adopt the same turn contract
  later; the verification and guard already live in `core/`.

## Tests

```bash
.venv-augury/bin/python tests/test_web_chat.py    # 77 checks, no model, no network
.venv-augury/bin/python tests/run_all.py
```

The chat test runs the real router, verifier, guard and session store against a
fake OpenAI-compatible endpoint, a fake retrieval layer and a fake species DB. It
pins the properties this surface could silently break: the question is answered
before the narration, the guard still fires on a follow-up turn, the handoff
invents no number, the transcript and photo survive a restart, and the streamed
final is the same verified answer a blocking client would get. It also fetches the
page and its JS, CSS, shared theme and self-hosted font, and checks the example
endpoint: licence preference and exclusion, a traversal-looking URL returning 404, and
session backfill.
