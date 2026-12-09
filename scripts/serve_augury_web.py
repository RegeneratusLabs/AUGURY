#!/usr/bin/env python3
"""AUGURY — serve_augury_web.py

A phone-facing HTTP service over the REAL runtime path, not a raw model:

    photo -> PhotoID (DINOv2 + FAISS) -> species | top-3 confirm | honest unknown
          -> species DB facts -> model narration -> verify/repair -> guard -> answer

The point of this file is that no answer reaches a user without having passed
`repair_turn` against the facts that produced it, and that a low-confidence match
asks instead of asserting. A raw model endpoint confabulates on a bare photo;
this one cannot, because every factual sentence is checked against the DB row.

Endpoints:
    GET  /              mobile page (camera / upload)
    GET  /health        liveness
    POST /api/read      {"image_b64": "...", "region": "Australia"}
    POST /api/read      {"species": "cirsium vulgare", "region": "Australia"}
    POST /api/text      {"text": "what does capeweed indicate?", "region": "Australia"}

Backend model is llama-server: AUGURY_BASE_URL (default http://127.0.0.1:8091).
Usage:
    .venv-augury/bin/python scripts/serve_augury_web.py --port 8095
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import sys
import tempfile
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "vision"))

from species_lookup import SpeciesDB  # noqa: E402
from verify_claims import repair_turn  # noqa: E402
from management_guard import is_management_question, management_reply  # noqa: E402
from eval_conversation import chat  # noqa: E402

INDEX_DIR = ROOT / "data" / "vision" / "index"
BAND_HINT = {
    "auto": "Recognised from the photo",
    "confirm": "Possible matches - which one is it?",
    "unknown": "Not in the library",
}

def _headline(common: str, sci: str) -> str:
    """`common` usually already carries the scientific name; never double it."""
    c = (common or "").strip()
    if not sci:
        return c or "Recognised"
    if sci.casefold() in c.casefold():
        return c
    return f"{c} ({sci})" if c else sci


SYSTEM = (
    "You are AUGURY, a soil-indicator reader. You receive a photograph and, from a "
    "curated database, the species match and its soil-indicator facts. Present those "
    "facts in plain, farmer-friendly language. After every factual sentence, cite the "
    "indicator key it came from in square brackets, like [Moisture] or [Ph]. Never "
    "invent, round or alter a value; if the facts do not contain it, do not say it. "
    "Never give management, herbicide or remediation advice. If the match is below the "
    "confidence threshold, ask which candidate it is instead of asserting a species."
)

FOLLOW_SYSTEM = (
    "You are AUGURY, a soil-indicator reader. A plant has already been identified and its "
    "soil-indicator facts are listed. Answer the question in at most two sentences using ONLY "
    "those facts, and cite the indicator key in square brackets, like [Moisture]. Do not "
    "repeat the whole reading. If the facts do not answer the question, say plainly that the "
    "database does not cover it. Never invent, round or alter a value. Never give management, "
    "herbicide or remediation advice."
)

_db: SpeciesDB | None = None
_pid = None

# A pinned reading, so "what about salinity?" has a subject. Deliberately tiny:
# the facts never change once a species is matched, which is what makes follow-ups
# both cheap and safe to verify. In-memory only; this is a single-user tailnet tool.
SESSIONS: dict[str, dict] = {}
MAX_SESSIONS = 200
MAX_HISTORY = 8


def pin_session(sid: str | None, res: dict, region: str) -> str:
    """Remember a completed reading under a session id."""
    sid = sid or uuid.uuid4().hex
    SESSIONS[sid] = {
        "species": res.get("species"),
        "common": res.get("common") or res.get("species"),
        "facts": res.get("facts") or {},
        "region": region,
        "prompt": res.pop("_prompt", ""),
        "answer": res.get("answer") or "",
        "history": [],
    }
    while len(SESSIONS) > MAX_SESSIONS:
        SESSIONS.pop(next(iter(SESSIONS)))
    return sid


def get_db() -> SpeciesDB:
    global _db
    if _db is None:
        _db = SpeciesDB()
    return _db


def get_pid():
    global _pid
    if _pid is None:
        from photo_id import PhotoID
        _pid = PhotoID(index_dir=str(INDEX_DIR))
    return _pid


def strip_think(text: str) -> str:
    """The tuned GGUF echoes its template's `<think>` marker; it is not content."""
    t = (text or "").lstrip()
    if t[:6].lower() == "<think":
        i = t.find(">")
        t = t[i + 1:] if i != -1 else t[6:]
    return t.strip()


def facts_for(sci: str, region: str):
    """DB row for a species: (facts, common_name) or (None, None)."""
    db = get_db()
    r = db.get_indicators(sci, region=region) or db.get_indicators(sci)
    if not r:
        return None, None
    facts = {k: v for k, v in (r.get("indicators") or {}).items() if v}
    if not facts:
        return None, None
    common = next((c for c in (r.get("common_names") or [])
                   if c.lower() != sci.lower()), sci)
    return facts, common


def narrate(prompt: str, facts: dict, base_url: str) -> dict:
    raw = chat(base_url, [{"role": "system", "content": SYSTEM},
                          {"role": "user", "content": prompt}],
               max_tokens=260)["text"]
    safe, report = repair_turn(raw, facts)
    used_template = False
    if not safe.strip():
        used_template = True
        safe = " ".join([f"{k}: {v} [{k}]." for k, v in facts.items()]
                        + ["Those are indicators only, not a prescription."])
    return {
        "answer": strip_think(safe),
        "verification": {"ok": bool(report.get("ok")),
                         "violations": report.get("violations", [])},
        "template_fallback": used_template,
    }


def handle_image(b64: str, region: str, base_url: str) -> dict:
    """Identify from a photo, then narrate the DB facts for the match."""
    try:
        raw = base64.b64decode(b64.split(",")[-1], validate=False)
    except (binascii.Error, ValueError):
        return {"kind": "error", "message": "That image could not be decoded."}
    if len(raw) > 12_000_000:
        return {"kind": "error", "message": "Image too large (12 MB limit)."}

    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as fh:
        fh.write(raw)
        tmp = Path(fh.name)
    try:
        pid = get_pid()
        results = pid.identify(tmp, k=3)
        verdict = pid.verdict(results)
    finally:
        tmp.unlink(missing_ok=True)

    if verdict == "unknown" or not results:
        return {"kind": "unknown", "headline": BAND_HINT["unknown"],
                "answer": ("Nothing in that photo matched my library with confidence, so I "
                           "can't give you a soil reading for it. A closer photo of the "
                           "leaves and flowers may help.")}

    if verdict == "confirm":
        return {"kind": "confirm", "headline": BAND_HINT["confirm"],
                "candidates": [{"key": r["key"], "canonical": r["canonical"],
                                "score": round(float(r["score"]), 4)} for r in results],
                "answer": "That looks like one of these. Which one is it? I don't want to guess."}

    sci = results[0]["canonical"]
    score = round(float(results[0]["score"]), 4)
    facts, common = facts_for(sci, region)
    if not facts:
        return {"kind": "no_facts", "species": sci, "score": score,
                "headline": f"Recognised: {sci}",
                "answer": (f"I can recognise this as {sci}, but my database has no indicator "
                           f"data for it, so I won't invent a reading.")}

    prompt = (f"Matched: {common} ({sci}).\n"
              + "\n".join(f"- {k}: {v}" for k, v in facts.items())
              + "\n\nWhat is this telling me about my soil?")
    out = narrate(prompt, facts, base_url)
    return {"kind": "identified", "species": sci, "common": common, "score": score,
            "headline": _headline(common, sci), "facts": facts, "_prompt": prompt, **out}


def handle_species(sci: str, region: str, base_url: str) -> dict:
    """User confirmed a candidate: narrate its DB row."""
    facts, common = facts_for(sci, region)
    if not facts:
        return {"kind": "no_facts", "species": sci,
                "answer": f"My database has no indicator data for {sci}."}
    prompt = (f"Matched: {common} ({sci}).\n"
              + "\n".join(f"- {k}: {v}" for k, v in facts.items())
              + "\n\nWhat is this telling me about my soil?")
    out = narrate(prompt, facts, base_url)
    return {"kind": "identified", "species": sci, "common": common,
            "headline": _headline(common, sci), "facts": facts, "_prompt": prompt, **out}


SUMMARY_RE = re.compile(
    r"\b(summari[sz]e|explain|simpler|simply|tell me more|overview|in short|"
    r"what does (it|this|that) (all )?mean|put it)\b"
)

KEY_ALIASES = {
    "salinity": ["salinity", "salt", "saline", "brackish"],
    "ph": ["ph", "acid", "alkaline", "acidity", "alkalinity"],
    "moisture": ["moisture", "water", "drain", "wet", "dry", "damp"],
    "fertility": ["fertility", "nutrient", "nitrogen", "fertile", "phosph"],
    "structure": ["structure", "compaction", "compacted", "texture"],
    "disturbance": ["disturbance", "disturbed", "trampl"],
}


def match_fact_key(text: str, facts: dict) -> str | None:
    """Which indicator is this question *about*, if exactly one?

    A follow-up that names one key is a database lookup, not a generation task.
    Answering it from the row is exact, instant, and cannot drift — the model
    re-narrated the whole reading when asked "and salinity?".
    """
    t = text.lower()
    hits = set()
    for key in facts:
        kl = key.lower()
        base = kl.replace("soil ", "")
        if kl in t or (base and base in t) or (kl == "soil ph" and re.search(r"\bph\b", t)):
            hits.add(key)
    for canon, words in KEY_ALIASES.items():
        if any(re.search(rf"\b{w}", t) for w in words):
            for key in facts:
                if canon in key.lower():
                    hits.add(key)
    return hits.pop() if len(hits) == 1 else None


def handle_followup(sid: str, text: str, base_url: str) -> dict:
    """A follow-up question about the pinned reading.

    The facts are fixed for the session, so the same verifier can police every
    turn: an answer may only restate what is in that one DB row. The guard runs
    first, because "should I spray it?" carries an implicit subject the pattern
    match still catches.
    """
    s = SESSIONS.get(sid)
    if not s:
        return {"kind": "error",
                "message": "No reading in this session yet - send a photo first."}
    facts, common, sci = s["facts"], s["common"], s["species"]

    if is_management_question(text):
        reply = management_reply(common, facts)
        s["history"] += [{"role": "user", "content": text},
                         {"role": "assistant", "content": reply}]
        return {"kind": "declined", "answer": reply, "headline": "Management question"}

    key = match_fact_key(text, facts)
    if key:
        answer = (f"{key}: {facts[key]} [{key}]. "
                  f"Those are indicators only, not a prescription.")
        s["history"] += [{"role": "user", "content": text},
                         {"role": "assistant", "content": answer}]
        return {"kind": "followup", "answer": answer, "source": "database",
                "verification": {"ok": True, "violations": []}}

    # The tuned 1B narrates the entire fact row whenever it is handed the row,
    # even told "answer only the question" with a separate system prompt. So a
    # narrow follow-up is answered from the database, never generated. Only a
    # request that is actually asking for prose goes to the model.
    if not SUMMARY_RE.search(text.lower()):
        keys = ", ".join(facts)
        answer = (f"I can only read the indicator row in my database, and it doesn't record "
                  f"that. For {common} it holds: {keys}. Ask me about one of those and I'll "
                  f"quote the row exactly.")
        s["history"] += [{"role": "user", "content": text},
                         {"role": "assistant", "content": answer}]
        del s["history"][:-MAX_HISTORY]
        return {"kind": "followup", "answer": answer, "source": "database",
                "verification": {"ok": True, "violations": []}}

    # Not the reading system prompt: that one asks the model to "present those
    # facts", which is exactly why a follow-up re-narrated the entire reading.
    # Nor do we replay the full narration as history - it primes the same shape.
    block = "\n".join(f"- {k}: {v}" for k, v in facts.items())
    msgs = [{"role": "system", "content": FOLLOW_SYSTEM},
            {"role": "user", "content": f"Facts for {common} ({sci}):\n{block}"}]
    msgs += s["history"][-MAX_HISTORY:]
    msgs.append({"role": "user", "content": text})

    raw = chat(base_url, msgs, max_tokens=220)["text"]
    safe, report = repair_turn(raw, facts)
    used_template = False
    if not safe.strip():
        used_template = True
        safe = " ".join([f"{k}: {v} [{k}]." for k, v in facts.items()]
                        + ["Those are indicators only, not a prescription."])
    answer = strip_think(safe)
    s["history"] += [{"role": "user", "content": text},
                     {"role": "assistant", "content": answer}]
    del s["history"][:-MAX_HISTORY]
    return {"kind": "followup", "answer": answer,
            "verification": {"ok": bool(report.get("ok")),
                             "violations": report.get("violations", [])},
            "template_fallback": used_template}


def handle_text(text: str, region: str, base_url: str) -> dict:
    db = get_db()
    hits = db.search(text, top_n=3) or []
    sci = hits[0]["scientific_name"] if hits else None
    facts, common = facts_for(sci, region) if sci else ({}, None)

    # The boundary is checked FIRST. Checking it after species resolution meant
    # "should I spray this thistle?" fell through to "I couldn't match a species"
    # whenever the question named no species — the guard never fired.
    if is_management_question(text):
        return {"kind": "declined",
                "species": sci,
                "headline": (_headline(common, sci) if sci else "Management question"),
                "answer": management_reply(common or sci, facts),
                "facts": facts or {}}

    if not sci:
        return {"kind": "unknown",
                "answer": "I couldn't match that to a species in my database."}
    if not facts:
        return {"kind": "no_facts", "species": sci,
                "answer": f"I can recognise {sci}, but my database has no indicator data."}

    block = "\n".join(f"- {k}: {v}" for k, v in facts.items())
    prompt = f"Species: {sci}\nRegion: {region}\nIndicators:\n{block}\n\n{text}"
    out = narrate(prompt, facts, base_url)
    return {"kind": "identified", "species": sci, "common": common,
            "headline": _headline(common, sci), "facts": facts, "_prompt": prompt, **out}


PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>AUGURY - read your soil</title>
<style>
  :root{--bg:#F7F3EA;--fg:#1d2118;--muted:#6b7264;--card:#fffdf7;--line:#dfd8c8;
        --accent:#43603F;--warn:#8a5a1a}
  @media (prefers-color-scheme:dark){:root{--bg:#14170F;--fg:#eef0e6;--muted:#a3a897;
        --card:#1c2118;--line:#333a2c;--accent:#9fc48f;--warn:#e0a355}}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);
       font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
       padding:16px 16px calc(28px + env(safe-area-inset-bottom))}
  h1{font-size:1.35rem;margin:.2rem 0 .1rem}
  .sub{color:var(--muted);font-size:.9rem;margin-bottom:16px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:14px;
        padding:16px;margin-bottom:14px}
  label.row{display:flex;align-items:center;justify-content:space-between;gap:12px;
            font-size:.9rem;color:var(--muted);margin-bottom:10px}
  select{font:inherit;padding:10px 12px;border-radius:10px;border:1px solid var(--line);
         background:var(--card);color:var(--fg);min-width:150px}
  .big{display:block;width:100%;padding:18px;border-radius:14px;border:0;
       background:var(--accent);color:#fff;font:inherit;font-weight:600;font-size:1.05rem;
       text-align:center;cursor:pointer}
  .big.alt{background:transparent;color:var(--accent);border:1px solid var(--accent)}
  .big:disabled{opacity:.5}
  input[type=file]{display:none}
  #status{margin-top:14px;color:var(--muted);font-size:.9rem;min-height:1.2em}
  .throb{display:inline-block;width:.8em;height:.8em;border-radius:50%;
         border:2px solid var(--muted);border-top-color:transparent;
         animation:s .8s linear infinite;vertical-align:-.05em;margin-right:.4em}
  @keyframes s{to{transform:rotate(360deg)}}
  .answer{white-space:pre-wrap}
  table{width:100%;border-collapse:collapse;margin-top:10px;font-size:.92rem}
  td{padding:7px 0;border-top:1px solid var(--line);vertical-align:top}
  td.k{color:var(--muted);width:38%;padding-right:10px}
  .pill{display:inline-block;font-size:.75rem;padding:2px 8px;border-radius:99px;
        border:1px solid var(--line);color:var(--muted);margin-right:6px}
  .cand{display:block;width:100%;text-align:left;margin:8px 0;padding:14px;
        border-radius:12px;border:1px solid var(--line);background:var(--card);
        color:var(--fg);font:inherit;cursor:pointer}
  .cand small{color:var(--muted)}
  .turn{padding:8px 0;border-top:1px solid var(--line);font-size:.95rem}
  .turn b{color:var(--muted);font-weight:600;margin-right:6px}
  .fine{color:var(--muted);font-size:.8rem;margin-top:12px}
  img#preview{width:100%;border-radius:12px;margin-top:12px;display:none}
</style></head>
<body>
<h1>AUGURY</h1>
<div class="sub">Photograph a weed. Read the soil. Indicators only - never a prescription.</div>

<div class="card">
  <label class="row">Region
    <select id="region">
      <option>Australia</option><option>UK</option><option>Europe</option>
    </select>
  </label>
  <input type="file" id="fileCam" accept="image/*" capture="environment">
  <input type="file" id="fileLib" accept="image/*">
  <button class="big" id="pickCam">Take a photo</button>
  <button class="big alt" id="pickLib" style="margin-top:10px">Upload from library</button>
  <img id="preview" alt="">
  <div id="status"></div>
</div>

<div id="out"></div>

<div class="card">
  <label class="row">Or type a species name</label>
  <input id="text" placeholder="e.g. capeweed, creeping thistle"
         style="width:100%;padding:14px;border-radius:12px;border:1px solid var(--line);
                background:var(--card);color:var(--fg);font:inherit">
  <button class="big alt" id="ask" style="margin-top:10px">Ask</button>
</div>

<div class="fine">Every factual sentence is checked against the curated database before
it reaches you. Where the photo is ambiguous AUGURY asks which plant it is rather than
guessing. No photographs leave this machine.</div>

<script>
const $ = s => document.querySelector(s);
const out = $('#out'), status = $('#status');
let pending = null;

function busy(msg){
  status.innerHTML = '<span class="throb"></span>' + msg;
}
function idle(){ status.textContent = ''; }

function esc(s){ return String(s).replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }

function renderCard(title, body, facts){
  let html = '<div class="card"><div class="pill">' + esc(title) + '</div>' +
             '<div class="answer">' + esc(body) + '</div>';
  if (facts && Object.keys(facts).length){
    html += '<table>';
    for (const [k,v] of Object.entries(facts))
      html += '<tr><td class="k">' + esc(k) + '</td><td>' + esc(v) + '</td></tr>';
    html += '</table>';
  }
  html += '</div>';
  out.innerHTML = html;
}

function renderCandidates(list){
  let html = '<div class="card"><div class="pill">Which one is it?</div>';
  for (const c of list){
    html += '<button class="cand" data-key="' + esc(c.canonical) + '">' +
            esc(c.canonical) + ' <small>(' + Math.round(c.score*100) + '% match)</small></button>';
  }
  html += '<div class="fine">Confirming stops me from guessing.</div></div>';
  out.innerHTML = html;
  out.querySelectorAll('.cand').forEach(b => b.onclick = () => {
    const key = b.dataset.key;
    busy('Reading ' + key + '...');
    fetch('/api/read', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({species:key, region: $('#region').value, session: SID})})
      .then(r => r.json()).then(res => { idle(); show(res); })
      .catch(e => { idle(); status.textContent = 'Error: ' + e; });
  });
}

let SID = sessionStorage.getItem('augury_sid') || '';
let TURNS = [];

function saveSid(s){ if (s){ SID = s; sessionStorage.setItem('augury_sid', s); } }

function followupHTML(){
  return '<div class="card" id="fu">' +
    '<div class="pill">Ask about this reading</div>' +
    '<div id="fud"></div>' +
    '<input id="fut" placeholder="e.g. and salinity? what about compaction?" ' +
      'style="width:100%;padding:14px;border-radius:12px;border:1px solid var(--line);' +
      'background:var(--card);color:var(--fg);font:inherit">' +
    '<button class="big alt" id="fus" style="margin-top:10px">Ask</button>' +
    '<div class="fine">Follow-ups are checked against the same database row as the ' +
    'reading, so they cannot invent a value either.</div></div>';
}

function renderTurns(){
  const d = $('#fud'); if (!d) return;
  d.innerHTML = TURNS.map(t =>
    '<div class="turn"><b>' + (t.who === 'you' ? 'You' : 'AUGURY') + '</b>' +
    esc(t.text) + (t.bad ? ' <small>(unverified)</small>' : '') + '</div>').join('');
}

function askFollowup(){
  const el = $('#fut'), btn = $('#fus');
  const t = (el.value || '').trim();
  if (!t || !SID) return;
  TURNS.push({who:'you', text:t}); renderTurns();
  el.value = ''; btn.disabled = true;
  fetch('/api/followup', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({session:SID, text:t})})
    .then(r => r.json()).then(res => {
      btn.disabled = false;
      const ok = res.verification ? res.verification.ok : true;
      TURNS.push({who:'model', text: res.answer || res.message || '(no answer)',
                  bad: res.kind !== 'declined' && !ok});
      renderTurns();
    })
    .catch(e => { btn.disabled = false;
      TURNS.push({who:'model', text:'Error: ' + e}); renderTurns(); });
}

function bindFollowup(){
  const btn = $('#fus'); if (btn) btn.onclick = askFollowup;
  const el = $('#fut');
  if (el) el.onkeydown = ev => { if (ev.key === 'Enter') askFollowup(); };
}

function show(res){
  if (res.kind === 'confirm'){ renderCandidates(res.candidates || []); return; }
  if (res.kind === 'error'){ renderCard('Problem', res.message || 'Unknown error'); return; }
  if (res.kind === 'unknown'){ renderCard('Not recognised', res.answer); return; }
  if (res.kind === 'no_facts'){ renderCard(res.headline || 'Recognised', res.answer); return; }
  renderCard(res.headline || 'Reading', res.answer, res.facts);
  if (res.session){
    saveSid(res.session); TURNS = [];
    out.innerHTML += followupHTML();
    bindFollowup();
  }
}

// `capture` on an input forces the camera on iOS and Android, so the gallery
// disappears entirely. Two inputs, two buttons: the camera one keeps `capture`,
// the library one must not have it.
const handleFile = ev => {
  const f = ev.target.files && ev.target.files[0];
  if (!f) return;
  const img = $('#preview'); img.src = URL.createObjectURL(f); img.style.display = 'block';
  busy('Identifying and reading...');
  const rd = new FileReader();
  rd.onload = () => {
    fetch('/api/read', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({image_b64: rd.result, region: $('#region').value, session: SID})})
      .then(r => r.json()).then(res => { idle(); show(res); })
      .catch(e => { idle(); status.textContent = 'Error: ' + e; });
  };
  rd.readAsDataURL(f);
  ev.target.value = '';
};
$('#fileCam').onchange = handleFile;
$('#fileLib').onchange = handleFile;
$('#pickCam').onclick = () => $('#fileCam').click();
$('#pickLib').onclick = () => $('#fileLib').click();

$('#ask').onclick = () => {
  const t = ($('#text').value || '').trim();
  if (!t) return;
  busy('Reading...');
  fetch('/api/text', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({text:t, region: $('#region').value, session: SID})})
    .then(r => r.json()).then(res => { idle(); show(res); })
    .catch(e => { idle(); status.textContent = 'Error: ' + e; });
};
</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    base_url = "http://127.0.0.1:8091"
    server_version = "AUGURY/1.0"

    def log_message(self, fmt, *a):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % a))

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        if isinstance(obj, dict) and "kind" not in obj:
            obj = {"kind": "error", "message": obj.get("message", "error")}
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        elif path == "/health":
            self._send(200, b'{"status":"ok"}', "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 20_000_000:
                return self._json({"message": "bad request size"}, 413)
            data = json.loads(self.rfile.read(n) or b"{}")
            region = (data.get("region") or "Australia").strip()

            if path == "/api/read":
                if data.get("image_b64"):
                    res = handle_image(data["image_b64"], region, self.base_url)
                elif data.get("species"):
                    res = handle_species(data["species"], region, self.base_url)
                else:
                    return self._json({"message": "need image_b64 or species"}, 400)
                if res.get("kind") == "identified":
                    res["session"] = pin_session(data.get("session"), res, region)
                res.pop("_prompt", None)
                return self._json(res)

            if path == "/api/followup":
                text = (data.get("text") or "").strip()
                if not text:
                    return self._json({"message": "need text"}, 400)
                return self._json(handle_followup(data.get("session") or "",
                                                  text, self.base_url))

            if path == "/api/text":
                text = (data.get("text") or "").strip()
                if not text:
                    return self._json({"message": "need text"}, 400)
                res = handle_text(text, region, self.base_url)
                if res.get("kind") == "identified":
                    res["session"] = pin_session(data.get("session"), res, region)
                res.pop("_prompt", None)
                return self._json(res)

            return self._send(404, b"not found", "text/plain")
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json({"message": f"{type(exc).__name__}: {exc}"}, 500)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8095)
    ap.add_argument("--base-url", default="http://127.0.0.1:8091")
    args = ap.parse_args()

    Handler.base_url = args.base_url
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"AUGURY web on http://{args.host}:{args.port}  (model: {args.base_url})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
