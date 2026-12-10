#!/usr/bin/env python3
"""AUGURY — serve_augury_web.py

A phone-facing HTTP service over the REAL runtime path, not a raw model:

    photo -> PhotoID (DINOv2 + FAISS) -> species | top-3 confirm | honest unknown
          -> species DB facts -> model narration -> verify/repair -> guard -> answer

The point of this file is that no *final* answer reaches a user without having
passed `repair_turn` against the facts that produced it, and that a low-confidence
match asks instead of asserting. A raw model endpoint confabulates on a bare
photo; this one cannot, because every factual sentence is checked against the DB
row. (While streaming, the in-progress draft is shown dimmed and labelled; it is
replaced by the verified text, never presented as the reading.)

The surface is a **chat**: one turn carries an optional photo *and* an optional
question, the session keeps a transcript, and a farmer can type "I have this
growing in my paddock, what is it?" with the photo in the same message.

Endpoints:
    GET  /                        chat page (camera / upload / composer)
    GET  /health, /api/health     liveness
    GET  /api/session/<sid>       transcript + pinned species (restores on reload)
    GET  /api/img/<sid>/<name>    a photo in this session's transcript
    POST /api/chat                {"session", "text", "image_b64", "region", "species"}
                                  -> {"session", "message"}
    POST /api/chat/stream         same body, SSE: meta / draft / final / error
    POST /api/read                legacy: {"image_b64"} or {"species"} -> reading
    POST /api/text                legacy: {"text"} -> reading
    POST /api/followup            legacy: {"session", "text"} -> follow-up

Turns are routed in this order, and the order is load-bearing:

    1. an explicit candidate choice (a chip from a confirm turn), or a turn that
       is only a candidate's name
    2. a turn that is only a plant name -> resolve and read/switch that species
    3. the management guard          (before anything can answer a spray question)
    4. smalltalk / help              (so "hi" is not answered "no species matched")
    5. a follow-up on the pinned reading (species switch, then key, then prose)
    6. a typed species lookup

Backend model is llama-server: AUGURY_BASE_URL (default http://127.0.0.1:8091).
Retrieval index: --index-dir or AUGURY_INDEX_DIR (default data/vision/index-v3 when it
exists, else data/vision/index). The published bundle extracts to index-v3.
Usage:
    .venv-augury/bin/python scripts/serve_augury_web.py --port 8095
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import re
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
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
SESS_DIR = ROOT / "data" / "web-sessions"

BAND_HINT = {
    "auto": "Recognised from the photo",
    "confirm": "Possible matches - which one is it?",
    "unknown": "Not in the library",
}

SESSION_ID_RE = re.compile(r"^[a-f0-9]{32}$")
IMAGE_NAME_RE = re.compile(r"^img_[a-f0-9]{12}\.(?:jpg|png|webp|gif)$")
MAX_IMAGE_BYTES = 12_000_000
MAX_SESSIONS = 200
MAX_MESSAGES = 60
MAX_HISTORY = 8
SESSION_TTL = 60 * 60 * 24 * 14


_NAME_ECHO = re.compile(r"\(([^()]{2,80})\)\s*\(\1\)", re.I)


def _collapse_name_echo(text: str) -> str:
    """'Spear thistle (Cirsium vulgare) (Cirsium vulgare)' -> one parenthetical.

    The DB's common name sometimes already carries the binomial; the v3 corpus
    was built before name_phrase() guarded against that, so the model learned to
    double it for those species. The builder is fixed for future corpora; this
    keeps the shipped answers clean until the next retrain.
    """
    return _NAME_ECHO.sub(r"(\1)", text or "")


def _headline(common: str, sci: str) -> str:
    """`common` usually already carries the scientific name; never double it."""
    c = (common or "").strip()
    if not sci:
        return c or "Recognised"
    if sci.casefold() in c.casefold():
        return c
    return f"{c} ({sci})" if c else sci


def sci_label(sci: str) -> str:
    """Canonical keys are lower-case; a displayed binomial is not."""
    sci = (sci or "").strip()
    return sci[:1].upper() + sci[1:] if sci else sci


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


# ── session store ───────────────────────────────────────────────────────────
#
# A session is a transcript, not just a pinned reading. The facts stay fixed
# once a species is matched (that is what makes follow-ups cheap and safe to
# verify), but the turns accumulate, so a reload no longer loses the chat.

SESSIONS: dict[str, dict] = {}
_db: SpeciesDB | None = None
_pid = None


def _now() -> float:
    return time.time()


def _new_sid() -> str:
    return uuid.uuid4().hex


def _session_dir(sid: str) -> Path:
    return SESS_DIR / sid


def blank_session(sid: str, region: str) -> dict:
    now = _now()
    return {
        "id": sid,
        "region": region,
        "created": now,
        "updated": now,
        "species": None,
        "common": None,
        "facts": {},
        "score": None,
        "candidates": [],
        "messages": [],
    }


def load_session(sid: str | None, region: str = "Australia") -> dict:
    """Resume from memory, then disk, else start a new session."""
    if sid and sid in SESSIONS:
        s = SESSIONS[sid]
        s["region"] = region or s.get("region") or "Australia"
        return s
    if sid and SESSION_ID_RE.match(sid):
        p = _session_dir(sid) / "session.json"
        if p.is_file():
            try:
                s = json.loads(p.read_text())
                if not isinstance(s, dict):
                    raise ValueError("session file is not an object")
                for k, v in blank_session(sid, region).items():
                    s.setdefault(k, v)
                # A hand-edited or truncated file must degrade to an empty thread,
                # not take the whole session down with a 500 on every turn.
                if not isinstance(s.get("messages"), list):
                    s["messages"] = []
                if not isinstance(s.get("facts"), dict):
                    s["facts"] = {}
                if not isinstance(s.get("candidates"), list):
                    s["candidates"] = []
                s["messages"] = [m for m in s["messages"] if isinstance(m, dict)]
                for k in ("created", "updated"):
                    if not isinstance(s.get(k), (int, float)):
                        s[k] = _now()
                SESSIONS[sid] = s
                return s
            except (OSError, ValueError, TypeError, AttributeError):
                pass
    s = blank_session(sid if sid and SESSION_ID_RE.match(sid) else _new_sid(), region)
    SESSIONS[s["id"]] = s
    prune_sessions()
    return s


def prune_images(s: dict) -> None:
    """Delete photos no surviving message references (transcript is capped)."""
    d = _session_dir(s["id"])
    if not d.is_dir():
        return
    keep = {str(m.get("image") or "").rsplit("/", 1)[-1] for m in s.get("messages") or []}
    try:
        for f in d.glob("img_*"):
            if f.name not in keep:
                f.unlink(missing_ok=True)
    except OSError:
        pass


def save_session(s: dict) -> None:
    s["updated"] = _now()
    if len(s.get("messages") or []) > MAX_MESSAGES:
        del s["messages"][:-MAX_MESSAGES]
    prune_images(s)
    try:
        d = _session_dir(s["id"])
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "session.json.tmp"
        tmp.write_text(json.dumps(s, ensure_ascii=False))
        os.replace(tmp, d / "session.json")
    except OSError:
        # A chat that cannot persist is still a working chat; do not fail the turn.
        pass


def prune_sessions() -> None:
    """Cap memory and delete session dirs older than the TTL."""
    while len(SESSIONS) > MAX_SESSIONS:
        old = min(SESSIONS.values(), key=lambda x: x.get("updated") or 0)
        SESSIONS.pop(old["id"], None)
    if not SESS_DIR.is_dir():
        return
    cutoff = _now() - SESSION_TTL
    try:
        for d in SESS_DIR.iterdir():
            if d.is_dir() and SESSION_ID_RE.match(d.name):
                if d.stat().st_mtime < cutoff:
                    for f in d.iterdir():
                        f.unlink(missing_ok=True)
                    d.rmdir()
    except OSError:
        pass


def session_public(s: dict) -> dict:
    return {
        "session": s["id"],
        "region": s.get("region") or "Australia",
        "species": s.get("species"),
        "common": s.get("common"),
        "messages": s.get("messages") or [],
    }


def trim(s: dict) -> None:
    if len(s.get("messages") or []) > MAX_MESSAGES:
        del s["messages"][:-MAX_MESSAGES]


# ── images ──────────────────────────────────────────────────────────────────


def sniff_ext(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"GIF8"):
        return "gif"
    if raw[8:12] == b"WEBP":
        return "webp"
    return "jpg"


def is_supported_image(raw: bytes) -> bool:
    return (raw.startswith(b"\xff\xd8")          # JPEG
            or raw.startswith(b"\x89PNG")         # PNG
            or raw.startswith(b"GIF8")             # GIF
            or raw[8:12] == b"WEBP")               # WebP


def store_image(sid: str, raw: bytes) -> str:
    d = _session_dir(sid)
    d.mkdir(parents=True, exist_ok=True)
    name = f"img_{uuid.uuid4().hex[:12]}.{sniff_ext(raw)}"
    (d / name).write_bytes(raw)
    return name


def image_bytes(sid: str, name: str) -> bytes | None:
    if not (SESSION_ID_RE.match(sid) and IMAGE_NAME_RE.match(name)):
        return None
    p = _session_dir(sid) / name
    if not p.is_file():
        return None
    return p.read_bytes()


# ── data / model accessors ──────────────────────────────────────────────────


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


CITE_RE = re.compile(r"\s*\[[^\[\]]{1,40}\]")
PLAIN_KEYS = {"ph", "moisture", "salinity", "fertility", "structure",
              "disturbance", "organic matter", "soil type"}


def strip_citations(text: str) -> str:
    """Drop the verifier's `[Key]` citations for display; the row carries them."""
    t = CITE_RE.sub("", text or "")
    t = re.sub(r"[ \t]+([.,;:])", r"\1", t)
    return re.sub(r"[ \t]{2,}", " ", t).strip()


KEY_LABEL = {"ph": "pH", "soil ph": "soil pH", "ec": "EC"}


def sentence_for(key: str, value: str) -> str:
    """One indicator as a plain sentence, with the value kept verbatim."""
    k = (key or "").strip()
    kl = k.lower()
    label = KEY_LABEL.get(kl, kl)
    v = (value or "").strip().rstrip(".")
    if not v:
        return ""
    # Values are database notes; lower-casing the first letter lets them sit in a
    # sentence without changing a word ("None" -> "none", "High fertility" ...).
    if v[:1].isupper() and not v[:2].isupper():
        v = v[:1].lower() + v[1:]
    if kl in {"general indicators", "other indicators"}:
        return f"The {label} are {v}."
    if kl.startswith("soil ") or kl in PLAIN_KEYS:
        return f"The {label} is {v}."
    return f"{k}: {v}."


def naturalise(text: str) -> str:
    """Rewrite the model's field-line register as sentences.

    The 1B was trained to emit "For moisture: ... [Moisture]." and will not write
    flowing prose even when asked; this converts that shape without touching a
    value, and drops a leading "This is <plant>." that the bubble already says.
    """
    out = []
    for s in re.split(r"(?<=[.!?])\s+", strip_citations(text)):
        s = s.strip()
        if not s:
            continue
        if re.match(r"(?i)^this is\b", s):
            continue
        m = (re.match(r"(?i)^for ([\w /-]{2,40}):\s*(.+)$", s)
             or re.match(r"(?i)^([\w /-]{2,40}) reads? (.+)$", s)
             or re.match(r"(?i)^on ([\w /-]{2,40}), it indicates (.+)$", s))
        if m:
            out.append(sentence_for(m.group(1), m.group(2)))
        else:
            out.append(s)
    return " ".join(x for x in out if x)


def clean_common(names, sci: str) -> str | None:
    """The first usable vernacular name: no separators, no scientific name."""
    for name in names or []:
        c = (name or "").strip()
        if not c or c.lower() == (sci or "").lower():
            continue
        # A name carrying a separator is a truncated source string, not a name.
        if re.search(r"[/\\?]", c):
            continue
        c = c.strip(" -–—,;")
        if c:
            return c
    return None


def facts_for(sci: str, region: str):
    """DB row for a species: (facts, common_name) or (None, None)."""
    db = get_db()
    r = db.get_indicators(sci, region=region) or db.get_indicators(sci)
    if not r:
        return None, None
    facts = {k: v for k, v in (r.get("indicators") or {}).items() if v}
    if not facts:
        return None, None
    common = clean_common(r.get("common_names") or [], sci) or sci
    return facts, common


def common_for(sci: str) -> str | None:
    try:
        r = get_db().get_indicators(sci)
    except Exception:  # noqa: BLE001 - a missing row must not break a candidate list
        return None
    if not r:
        return None
    return next((c for c in (r.get("common_names") or []) if c.lower() != sci.lower()), None)


# ── model calls ─────────────────────────────────────────────────────────────


def chat_stream(base_url: str, messages: list, max_tokens: int = 260,
                timeout: int = 300):
    """Yield content deltas from llama-server's OpenAI-compatible SSE stream."""
    payload = json.dumps({
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "stream": True,
        "chat_template_kwargs": {"enable_thinking": False},
    }).encode()
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/chat/completions", data=payload,
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            delta = (((obj.get("choices") or [{}])[0]).get("delta") or {}).get("content")
            if delta:
                yield delta


def narrate(msgs: list, facts: dict, base_url: str, emit=None,
            max_tokens: int = 260) -> dict:
    """One narration. Streams a draft when `emit` is given, then verifies.

    The verifier sees the *whole* answer once it is complete, and the streamed
    draft is never presented as the reading — the client shows it dimmed and
    replaces it with the verified text.
    """
    raw = ""
    if emit is not None:
        try:
            parts: list[str] = []
            for delta in chat_stream(base_url, msgs, max_tokens=max_tokens):
                parts.append(delta)
                raw = "".join(parts)
                emit("draft", {"text": strip_citations(strip_think(raw))})
        except (BrokenPipeError, ConnectionResetError):
            raise
        except Exception:  # noqa: BLE001 - fall back to the blocking call
            raw = ""
    if not raw.strip():
        raw = chat(base_url, msgs, max_tokens=max_tokens)["text"]
    raw = strip_think(raw)

    safe, report = repair_turn(raw, facts)
    used_template = False
    if not safe.strip():
        used_template = True
        safe = " ".join(
            [sentence_for(k, v) for k, v in facts.items() if sentence_for(k, v)]
            + ["Indicators only — not a prescription."])
    return {
        "answer": naturalise(_collapse_name_echo(strip_think(safe))),
        "verification": {"ok": bool(report.get("ok")),
                         "violations": report.get("violations", [])},
        "template_fallback": used_template,
    }


def reading_prompt(common: str, sci: str, facts: dict) -> str:
    # Same helper as the headline: `common` usually already carries the Latin
    # name, so building "common (sci)" again doubles it in the prompt and the
    # model echoes the duplicate.
    return (f"Matched: {_headline(common, sci)}.\n"
            + "\n".join(f"- {k}: {v}" for k, v in facts.items())
            + "\n\nWhat is this telling me about my soil?")


# ── conversational routing ──────────────────────────────────────────────────

# Deliberately whole-turn: "hi, is it bad for sheep?" is a question, not a greeting.
GREETING_RE = re.compile(
    r"^\s*(?:hi+|hey|hello|g'?day|good (?:morning|afternoon|evening)|yo|howdy)\b"
    r"[\s!,.…]*(?:there|folks|mate)?[\s!,.…]*$", re.I)
THANKS_RE = re.compile(r"\b(thanks|thank you|cheers|ta|appreciated|nice one)\b", re.I)
HELP_RE = re.compile(
    r"\b(what can you do|how does (this|it) work|how do (you|i) (use|start)|"
    r"what are you|who are you|what is this (app|site|page|thing)|"
    r"what do you do)\b|^\s*help\s*[?!.]*$", re.I)

IDENTITY_RE = re.compile(
    r"\b(what('| i)?s (this|it|that)|what (plant|weed|species) is (this|it|that)|"
    r"what am i looking at|which (plant|weed|species) is (this|it)|"
    r"identify (it|this)|what is it called|name (it|this))\b", re.I)

SUMMARY_RE = re.compile(
    r"\b(summari[sz]e|explain|simpler|simply|tell me more|overview|in short|"
    r"what does (it|this|that) (all )?mean|put it|indicate|indicates|indicators?)\b",
    re.I)

# Patterns, not bare words: `\bsalt\b` must not fire on "Saltbush", and
# `\bph\b` must not fire on "Typha". Stems keep their suffix.
KEY_ALIASES = {
    "salinity": [r"salinity", r"salt", r"salt(?:y|ed|ier|iest)", r"salin\w*", r"brackish"],
    "ph": [r"ph", r"acid\w*", r"alkaline?", r"alkalinity"],
    "moisture": [r"moisture", r"water", r"waterlogg\w*", r"drain\w*", r"wet", r"dry", r"damp"],
    "fertility": [r"fertility", r"nutrient\w*", r"nitrogen", r"fertile", r"phosph\w*"],
    "structure": [r"structure", r"compact\w*", r"texture"],
    "disturbance": [r"disturb\w*", r"trampl\w*"],
}

# Topics the row cannot answer. Each gets its own honest sentence instead of the
# old "I can only read the indicator row" wall, which read as broken in a chat.
TOPICS = [
    ("stock", re.compile(
        r"\b(sheep|cattle|cow|cows|horse|horses|goat|goats|stock|livestock|"
        r"poultry|chickens?|pigs?|dogs?|graz\w*|palatab\w*|fodder|stockfeed)\b", re.I),
     "whether it is safe or useful for stock"),
    ("edible", re.compile(
        r"\b(edible|eat|eaten|poisonous|toxic|toxic to)\b", re.I),
     "whether it is edible or poisonous"),
    ("control", re.compile(
        r"\b(kill|get rid of|remove|eradicate|control|manage|poison)\b", re.I),
     "how to control it"),
    ("yield", re.compile(
        r"\b(yield|crop|production|profit|cost|return|pasture quality|feed value)\b", re.I),
     "what it costs your production"),
    ("status", re.compile(
        r"\b(native|indigenous|declared|noxious|weed of national significance|"
        r"legal|illegal|permit|regulation|protected)\b", re.I),
     "its legal or conservation status"),
    ("fieldid", re.compile(
        r"\b(smell|smells|flower|flowers|leaf|leaves|seed|seeds|root|roots|"
        r"height|look like|looks like|distinguish|tell apart)\b", re.I),
     "telling it apart in the field"),
]


def is_identity_question(text: str) -> bool:
    return bool(IDENTITY_RE.search(text or ""))


def match_fact_key(text: str, facts: dict) -> str | None:
    """Which indicator is this question *about*, if exactly one?"""
    t = (text or "").lower()
    found: dict[str, str] = {}
    for key in facts:
        kl = key.lower().strip()
        forms = [kl] + ([kl[5:]] if kl.startswith("soil ") else [])
        for form in forms:
            if not form:
                continue
            # "Ph" (161 rows) and "pH" are short enough to sit inside ordinary
            # words ("photosynthesis", "graph"), so they need word boundaries.
            hit = (re.search(rf"\b{re.escape(form)}\b", t)
                   if len(form) <= 3 else form in t)
            if not hit:
                continue
            # "Ph" and "Soil pH" in the same row are one indicator, not two.
            if form not in found or len(key) > len(found[form]):
                found[form] = key
            break
    for canon, patterns in KEY_ALIASES.items():
        if any(re.search(rf"\b{p}\b", t) for p in patterns):
            for key in facts:
                if canon in key.lower():
                    if canon not in found or len(key) > len(found[canon]):
                        found[canon] = key
    # "Ph" and "Soil pH" can both fire through different forms ("ph" vs
    # "soil ph"); they are one indicator. Keep the richer key.
    merged: dict[str, str] = {}
    for form, key in found.items():
        canon = form[5:] if form.startswith("soil ") else form
        if canon not in merged or len(key) > len(merged[canon]):
            merged[canon] = key
    keys = list(merged.values())
    return keys[0] if len(keys) == 1 else None


def name_in_text(name: str, text: str) -> bool:
    if not name:
        return False
    return bool(re.search(rf"\b{re.escape(name.lower())}\b", (text or "").lower()))


def topic_of(text: str) -> tuple[str, str] | None:
    for name, rx, phrase in TOPICS:
        if rx.search(text or ""):
            return name, phrase
    return None


MISSING_LABEL = {
    "ph": "pH", "moisture": "moisture", "fertility": "fertility",
    "salinity": "salinity", "structure": "structure", "disturbance": "disturbance",
    "organic matter": "organic matter", "soil type": "soil type",
}


def missing_indicator(text: str, facts: dict) -> str | None:
    """An indicator the question names that this row genuinely does not carry."""
    t = (text or "").lower()
    for canon, label in MISSING_LABEL.items():
        words = KEY_ALIASES.get(canon, [canon])
        if not any(re.search(rf"\b{re.escape(w)}", t) for w in words):
            continue
        if not any(canon in k.lower() for k in facts):
            return label
    return None


def handoff_answer(text: str, common: str, sci: str, facts: dict) -> str:
    """The conversational class the DB cannot answer.

    Facts stay DB-only: this never asserts anything the row does not hold. It
    names the scope, quotes what *is* recorded, and hands the decision on.
    """
    name = common or sci or "this plant"
    keys = list(facts)[:3]
    if keys:
        joined = ", ".join(keys[:-1]) + f" and {keys[-1]}" if len(keys) > 1 else keys[0]
    else:
        joined = ""

    missing = missing_indicator(text, facts)
    if missing:
        tail = (f" — the row holds {joined}. Ask me about one of those and I'll quote it "
                "exactly." if joined else ".")
        return f"I don't record {missing} for {name}{tail}"

    found = topic_of(text)
    if found:
        lead = f"I can read soil indicators, not {found[1]}."
    else:
        lead = ("That's outside what my database records. I read the soil indicators "
                "the plant points to, nothing else.")
    says = (f"For {name} the row holds {joined}; I can quote any of those exactly."
            if joined else f"I have no indicator row for {name}.")
    hand = ("For the decision itself, your agronomist or your state's extension "
            "service is the right call.")
    return " ".join([lead, says, hand])


def smalltalk_reply(text: str, s: dict) -> dict | None:
    pinned = (s.get("common") or s.get("species"))
    if GREETING_RE.search(text or ""):
        tail = f"We're on {pinned} — ask away." if pinned else (
            "Send me a photo of what's growing, or type a plant name, and I'll read "
            "what it says about your soil.")
        return {"kind": "chat", "text": f"G'day. {tail}"}
    if HELP_RE.search(text or ""):
        return {"kind": "chat", "text": (
            "I read soil indicators from plants — moisture, pH, fertility, structure, "
            "salinity and so on. Photograph a weed or type its name and I'll pull its "
            "database row and explain it. I won't advise on spraying, grazing or any "
            "other management — that boundary is deliberate. Ask follow-ups about the "
            "reading and I'll stick to the same row.")}
    if THANKS_RE.search(text or ""):
        return {"kind": "chat", "text": "Any time."}
    return None


def norm_name(text: str) -> str:
    """Lower-case, punctuation-free, single-spaced — for name comparisons."""
    t = re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower())
    return " ".join(t.split())


def is_name_choice(text: str, sci: str, common: str | None = None) -> bool:
    """The turn is just one of these names (a chip tap), not a sentence about it.

    "Sow thistle" is a database common name and also begins with a management
    verb, so the guard must not treat a chip tap as advice.
    """
    t = norm_name(text)
    if not t:
        return False
    names = {norm_name(sci), norm_name(common or ""), norm_name(sci_label(sci))}
    names.discard("")
    return t in names


def pure_candidate(text: str, candidates: list) -> dict | None:
    """A typed candidate name that is the whole turn."""
    t = norm_name(text)
    if not t:
        return None
    for c in candidates or []:
        if t in {norm_name(c.get("canonical")), norm_name(c.get("common"))}:
            return c
    return None


def resolve_pure_name(text: str) -> str | None:
    """The species this turn is *only* the name of, if that is what it is."""
    t = norm_name(text)
    if not t or len(t.split()) > 4:
        return None
    try:
        hits = get_db().search(text, top_n=1) or []
    except Exception:  # noqa: BLE001
        return None
    if not hits or (hits[0].get("score") or 0) < 0.9:
        return None
    names = [hits[0].get("scientific_name") or ""] + list(hits[0].get("common_names") or [])
    if not any(norm_name(n) == t for n in names if n):
        return None
    return hits[0]["scientific_name"]


def pure_species_name(text: str) -> bool:
    return resolve_pure_name(text) is not None


def match_candidate(text: str, candidates: list) -> dict | None:
    """Resolve "the second one", "the capeweed", or a pasted binomial."""
    t = text or ""
    ordinals = {"first": 0, "1st": 0, "1": 0, "second": 1, "2nd": 1, "2": 1,
                "third": 2, "3rd": 2, "3": 2, "last": -1}
    for word, idx in ordinals.items():
        if re.search(rf"\b{word}\b", t, re.I) and "one" not in word:
            try:
                return candidates[idx]
            except IndexError:
                return None
    for c in candidates:
        if name_in_text(c.get("canonical", ""), t) or name_in_text(c.get("common", ""), t):
            return c
    return None


def same_plant(a: str | None, b: str | None) -> bool:
    """Do these two DB names denote the same plant?

    The canonical registry is the authority (it maps "spear thistle" to the same
    group as "cirsium vulgare"). Facts are NOT identity: 323 groups of distinct
    species share a byte-identical indicator row, so comparing facts would
    conflate oregano with yellow sweetclover.
    """
    if not a or not b:
        return False
    if norm_name(a) == norm_name(b):
        return True
    try:
        group = getattr(get_db(), "_canonical_group", None)
        if callable(group):
            return bool(set(group(a.lower())) & set(group(b.lower())))
    except Exception:  # noqa: BLE001
        pass
    return False


def maybe_new_species(text: str, current: str | None) -> str | None:
    """A turn that names another species switches the reading to it.

    Only a name that actually appears in the message counts, so "what about my
    sheep?" cannot fuzzy-match a plant called sheep sorrel.
    """
    try:
        hits = get_db().search(text, top_n=3) or []
    except Exception:  # noqa: BLE001
        return None
    for h in hits:
        # A match inside a sentence scores lower than a bare name (0.71 for
        # "what about water hyacinth?"); the presence check below is the real
        # guard against a false friend, so the score floor is only a sanity net.
        if (h.get("score") or 0) < 0.6:
            continue
        names = [h.get("scientific_name") or ""] + list(h.get("common_names") or [])
        if not any(name_in_text(n, text) for n in names if n):
            continue
        if current and h["scientific_name"].lower() == current.lower():
            return None
        return h["scientific_name"]
    return None


def followup_history(s: dict) -> list:
    """Recent turns, minus the initial reading.

    Replaying the full narration primes the 1B to re-narrate the whole row on
    every question, which is exactly what the follow-up path exists to avoid.
    """
    out = []
    for m in (s.get("messages") or [])[-14:]:
        if m.get("role") == "assistant" and m.get("kind") == "identified":
            continue
        if not m.get("text"):
            continue
        out.append({"role": m["role"], "content": m["text"]})
    return out[-MAX_HISTORY:]


# ── turn composition ────────────────────────────────────────────────────────


def _finish(s: dict, emit, kind: str, text: str, **extra) -> dict:
    msg = {"role": "assistant", "kind": kind, "text": text, "ts": _now()}
    msg.update(extra)
    s.setdefault("messages", []).append(msg)
    trim(s)
    save_session(s)
    user = next((m for m in reversed(s.get("messages") or [])
                 if m.get("role") == "user"), None)
    payload = {"session": s["id"], "message": msg}
    if user is not None:
        # The client swaps its local blob preview for this durable URL.
        payload["user"] = user
    if emit is not None:
        emit("final", payload)
    return payload


def _ask(candidates: list) -> list:
    return [{"canonical": c["canonical"], "common": c.get("common") or c["canonical"],
             "score": c.get("score")} for c in candidates]


def _read_species(s: dict, sci: str, common: str, facts: dict, score: float | None,
                  question: str, base_url: str, emit, lead: str = "") -> dict:
    """Narrate a matched species, leading with a direct answer to the question."""
    s["species"] = sci
    s["common"] = common or sci
    s["facts"] = facts
    s["score"] = score
    s["candidates"] = []
    try:
        out = narrate([{"role": "system", "content": SYSTEM},
                       {"role": "user", "content": reading_prompt(s["common"], sci, facts)}],
                      facts, base_url, emit=emit, max_tokens=260)
    except (BrokenPipeError, ConnectionResetError):
        raise
    except Exception as exc:  # noqa: BLE001
        return _finish(s, emit, "error",
                       "I matched the plant but the narrator model is not responding "
                       f"({type(exc).__name__}). The reading is still in the database row.",
                       species=sci, facts=facts)

    shown = sci_label(sci)
    lead = lead or ""
    if not lead:
        named = _headline(s["common"], shown)
        if question and is_identity_question(question):
            if score:
                lead = f"That's {named} — a {score:.0%} match from the photo library."
            else:
                lead = f"That's {named}."
        else:
            key = match_fact_key(question, facts) if question else None
            if key:
                lead = f"{named} — {key}: {facts[key]} [{key}]."
            else:
                # A reading should name the plant, or the chat opens with bare indicator
                # values and the user has to guess what they belong to.
                lead = f"{named}."
    text = f"{lead}\n\n{out['answer']}".strip() if lead else out["answer"]
    return _finish(s, emit, "identified", text,
                   species=sci, common=s["common"], score=score,
                   headline=_headline(s["common"], shown), facts=facts,
                   verification=out["verification"],
                   template_fallback=out["template_fallback"])


def _turn_image(s: dict, question: str, b64: str, region: str, base_url: str,
                emit) -> dict:
    try:
        raw = base64.b64decode((b64 or "").split(",")[-1], validate=False)
    except (binascii.Error, ValueError):
        return _finish(s, emit, "error", "That image could not be decoded.")
    if not raw:
        return _finish(s, emit, "error", "That image came through empty.")
    if len(raw) > MAX_IMAGE_BYTES:
        return _finish(s, emit, "error", "Image too large (12 MB limit).")
    if not is_supported_image(raw):
        return _finish(s, emit, "error",
                       "That photo's format isn't supported here — save it as JPEG or PNG "
                       "and send it again.")

    name = store_image(s["id"], raw)
    s["messages"].append({"role": "user", "text": question or "",
                          "image": f"/api/img/{s['id']}/{name}", "ts": _now()})

    with tempfile.NamedTemporaryFile(suffix="." + name.rsplit(".", 1)[-1], delete=False) as fh:
        fh.write(raw)
        tmp = Path(fh.name)
    try:
        pid = get_pid()
        results = pid.identify(tmp, k=3)
        verdict = pid.verdict(results)
    except (BrokenPipeError, ConnectionResetError):
        raise
    except Exception as exc:  # noqa: BLE001
        return _finish(s, emit, "error",
                       "The photo matcher is not available on this machine"
                       f" ({type(exc).__name__}). You can still type the plant's name.")
    finally:
        tmp.unlink(missing_ok=True)

    if verdict == "unknown" or not results:
        if question and is_management_question(question):
            return _finish(s, emit, "declined",
                           management_reply(s.get("common"), s.get("facts") or {}),
                           headline="Management question")
        tail = (f" We can still talk about {s['common']} if that's useful."
                if s.get("species") else "")
        return _finish(s, emit, "unknown",
                       "Nothing in that photo matched my library with confidence, so I "
                       "can't give you a soil reading for it. A closer photo of the leaves "
                       "and flowers may help." + tail)

    if verdict == "confirm":
        # Do not offer a choice mid-management question; resolve it first, next turn.
        if question and is_management_question(question):
            return _finish(s, emit, "declined",
                           management_reply(s.get("common"), s.get("facts") or {}),
                           headline="Management question")
        cands = _ask([{"canonical": r["canonical"],
                       "common": common_for(r["canonical"]) or r["canonical"],
                       "score": round(float(r["score"]), 4)} for r in results])
        s["candidates"] = cands
        return _finish(s, emit, "confirm",
                       "That looks like one of these. Which one is it? I don't want to "
                       "guess from a photo.", candidates=cands,
                       headline=BAND_HINT["confirm"])

    sci = results[0]["canonical"]
    score = round(float(results[0]["score"]), 4)
    facts, common = facts_for(sci, region)
    if not facts:
        if question and is_management_question(question):
            return _finish(s, emit, "declined",
                           management_reply(common or sci, {}),
                           headline="Management question", species=sci)
        return _finish(s, emit, "no_facts",
                       f"I can recognise this as {sci_label(sci)}, but my database has no indicator "
                       "data for it, so I won't invent a reading.", species=sci)
    if question and is_management_question(question):
        # Name the plant, keep the indicators, decline the advice — in that order.
        s["species"], s["common"], s["score"] = sci, common or sci, score
        s["facts"], s["candidates"] = facts, []
        return _finish(s, emit, "declined",
                       management_reply(common or sci, facts),
                       headline="Management question",
                       species=sci, common=common or sci, facts=facts)
    return _read_species(s, sci, common or sci, facts, score, question or "",
                         base_url, emit)


def _turn_species(s: dict, sci: str, question: str, region: str, base_url: str,
                  emit) -> dict:
    facts, common = facts_for(sci, region)
    if not facts:
        return _finish(s, emit, "no_facts",
                       f"My database has no indicator data for {sci_label(sci)}.", species=sci)
    score = next((c.get("score") for c in (s.get("candidates") or [])
                  if c.get("canonical") == sci), None)
    return _read_species(s, sci, common or sci, facts, score, question or "",
                         base_url, emit)


def _turn_followup(s: dict, text: str, base_url: str, emit) -> dict:
    facts, common, sci = s["facts"], s["common"], s["species"]

    if is_identity_question(text):
        score = s.get("score")
        tail = f" ({score:.0%} match from the photo)" if score else ""
        return _finish(s, emit, "identified",
                       f"It's {_headline(common, sci_label(sci))}{tail}. The row is the same one I read a "
                       "moment ago — ask me about any indicator in it.",
                       species=sci, common=common, facts=facts, score=score)

    # A sentence that names another plant switches the reading *before* the key
    # matcher: "what about water hyacinth?" contains "water", and answering it
    # from the pinned row's [Moisture] would be confidently about the wrong plant.
    new_sci = maybe_new_species(text, sci)
    if new_sci:
        facts2, common2 = facts_for(new_sci, s.get("region") or "Australia")
        if not facts2:
            # Do not fall through to the pinned row: that answers the wrong plant.
            return _finish(s, emit, "no_facts",
                           f"I can recognise {sci_label(new_sci)}, but my database has no "
                           "indicator data for it.", species=new_sci)
        if facts2:
            if same_plant(new_sci, sci):
                shown = _headline(s.get("common") or sci, sci_label(sci))
                return _finish(s, emit, "identified",
                               f"That's {shown} — the same row as the reading above. Ask me "
                               "about any indicator in it.",
                               species=sci, common=s.get("common"), facts=facts,
                               score=s.get("score"))
            named = _headline(common2 or new_sci, sci_label(new_sci))
            lead = (f"That's {named}."
                    if is_identity_question(text)
                    else f"{named} is the other one.")
            return _read_species(s, new_sci, common2 or new_sci, facts2, None,
                                 text, base_url, emit, lead=lead)

    key = match_fact_key(text, facts)
    if key:
        return _finish(s, emit, "followup",
                       sentence_for(key, facts[key])
                       + " Indicators only — not a prescription.",
                       source="database", species=sci, facts=facts)

    if not SUMMARY_RE.search(text):
        return _finish(s, emit, "handoff", handoff_answer(text, common, sci, facts),
                       species=sci, facts=facts)

    block = "\n".join(f"- {k}: {v}" for k, v in facts.items())
    msgs = [{"role": "system", "content": FOLLOW_SYSTEM},
            {"role": "user", "content": f"Facts for {common} ({sci}):\n{block}"}]
    msgs += followup_history(s)
    msgs.append({"role": "user", "content": text})
    try:
        out = narrate(msgs, facts, base_url, emit=emit, max_tokens=220)
    except (BrokenPipeError, ConnectionResetError):
        raise
    except Exception as exc:  # noqa: BLE001
        return _finish(s, emit, "error",
                       f"The narrator model is not responding ({type(exc).__name__}).",
                       species=sci, facts=facts)
    return _finish(s, emit, "followup", out["answer"], species=sci, facts=facts,
                   verification=out["verification"],
                   template_fallback=out["template_fallback"])


def _turn_text(s: dict, text: str, region: str, base_url: str, emit) -> dict:
    try:
        hits = get_db().search(text, top_n=3) or []
    except Exception:  # noqa: BLE001
        hits = []
    sci = hits[0]["scientific_name"] if hits else None
    if not sci:
        if is_identity_question(text):
            return _finish(s, emit, "unknown",
                           "I haven't seen a plant yet — send a photo, or type the name of "
                           "what's growing and I'll read its row.")
        return _finish(s, emit, "unknown",
                       "I couldn't match that to a plant in my library. Try a common name "
                       "(capeweed, spear thistle) or the scientific name — or send a photo.")
    facts, common = facts_for(sci, region)
    if not facts:
        return _finish(s, emit, "no_facts",
                       f"I can recognise {sci}, but my database has no indicator data.",
                       species=sci)
    return _read_species(s, sci, common or sci, facts, None, text, base_url, emit)


def run_turn(s: dict, text: str, image_b64: str | None, region: str,
             species: str | None, base_url: str, emit=None) -> dict:
    """One chat turn. Always ends with a `final` event (or raises on disconnect)."""
    text = (text or "").strip()
    s["region"] = region or s.get("region") or "Australia"
    try:
        if species:
            s["messages"].append({"role": "user", "text": text or species, "ts": _now()})
            facts, common = facts_for(species, s["region"])
            # The guard runs before the read: a chip tap that carries "should I spray
            # it?" must not become a reading with the question dropped. A tap that is
            # *only* the species name is a choice, not advice.
            if is_management_question(text) and not is_name_choice(text, species, common):
                s["species"], s["common"] = species, common or species
                s["facts"] = facts or {}
                s["candidates"] = []
                return _finish(s, emit, "declined",
                               management_reply(common or species, facts or {}),
                               headline="Management question", species=species,
                               facts=facts or {})
            return _turn_species(s, species, text, s["region"], base_url, emit)

        if image_b64:
            return _turn_image(s, text, image_b64, s["region"], base_url, emit)

        if not text:
            return _finish(s, emit, "error", "Say something, or send a photo.")

        # A turn that is only a candidate's name is a choice, not advice — even
        # when the name starts with a management verb ("Sow thistle").
        if s.get("candidates"):
            pick = pure_candidate(text, s["candidates"])
            if pick and pick.get("canonical"):
                s["messages"].append({"role": "user", "text": text, "ts": _now()})
                return _turn_species(s, pick["canonical"], text, s["region"],
                                     base_url, emit)

        # A bare plant name is a lookup, not a sentence about acting on the land
        # ("sow thistle" is a species; "sow" is also a management verb). It must
        # never fall into the pinned row's key matcher: "Typha latifolia" would
        # otherwise be answered with the current species' [Ph].
        named = resolve_pure_name(text)
        if named:
            s["messages"].append({"role": "user", "text": text, "ts": _now()})
            facts2, common2 = facts_for(named, s["region"])
            if s.get("facts") and same_plant(named, s.get("species")):
                # An alias entry of the plant already pinned (the DB carries
                # "Spear thistle" as well as "Cirsium vulgare").
                shown = _headline(s.get("common") or s.get("species"), sci_label(s.get("species")))
                return _finish(s, emit, "identified",
                               f"That's {shown} — the same row as the reading above. Ask me "
                               "about any indicator in it.",
                               species=s.get("species"), common=s.get("common"),
                               facts=s.get("facts"), score=s.get("score"))
            if facts2:
                return _read_species(s, named, common2 or named, facts2, None, text,
                                     base_url, emit,
                                     lead=f"That's {_headline(common2 or named, sci_label(named))}.")
            return _finish(s, emit, "no_facts",
                           f"I can recognise {sci_label(named)}, but my database has no "
                           "indicator data for it.", species=named)

        # The guard comes before ordinal candidate matching: "should I spray the
        # second one?" is advice-seeking, not a choice, even though it carries an
        # ordinal, and before any lookup sentence.
        if is_management_question(text):
            s["messages"].append({"role": "user", "text": text, "ts": _now()})
            reply = management_reply(s.get("common") or s.get("species"),
                                     s.get("facts") or {})
            return _finish(s, emit, "declined", reply, headline="Management question")

        if s.get("candidates"):
            pick = match_candidate(text, s["candidates"])
            if pick:
                s["messages"].append({"role": "user", "text": text, "ts": _now()})
                return _turn_species(s, pick["canonical"], text, s["region"],
                                     base_url, emit)

        talk = smalltalk_reply(text, s)
        if talk:
            s["messages"].append({"role": "user", "text": text, "ts": _now()})
            return _finish(s, emit, talk["kind"], talk["text"])

        s["messages"].append({"role": "user", "text": text, "ts": _now()})
        if s.get("species") and s.get("facts"):
            return _turn_followup(s, text, base_url, emit)
        return _turn_text(s, text, s["region"], base_url, emit)
    finally:
        save_session(s)


# ── the page ────────────────────────────────────────────────────────────────

PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#F7F3EA">
<meta name="color-scheme" content="light">
<title>AUGURY — read your soil</title>
<style>
  /* One palette, always the warm paper one. The OS dark scheme used to swap in a
     dark-green page; on a phone in dark mode that is not the reader we designed. */
  :root{--bg:#F7F3EA;--panel:#fffdf7;--fg:#1d2118;--muted:#6b7264;--line:#e2dbcb;
        --accent:#43603F;--accent-fg:#fff;--user:#4d6b48;--warn:#8a5a1a;
        --shadow:0 1px 2px rgba(29,33,24,.05); color-scheme:light}
  *{box-sizing:border-box}
  html,body{height:100%}
  body{margin:0;background:var(--bg);color:var(--fg);display:flex;flex-direction:column;
       font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
       height:100dvh;overflow:hidden}
  header{flex:0 0 auto;display:flex;align-items:center;gap:10px;padding:12px 16px;
         padding-top:calc(12px + env(safe-area-inset-top));
         border-bottom:1px solid var(--line);background:var(--bg)}
  .brand{font-weight:700;letter-spacing:.02em}
  .brand span{color:var(--muted);font-weight:400;font-size:.82rem;margin-left:6px}
  header .sp{flex:1}
  select{font:inherit;font-size:.9rem;padding:8px 10px;border-radius:9px;border:1px solid var(--line);
         background:var(--panel);color:var(--fg)}
  .new{border:1px solid var(--line);background:var(--panel);color:var(--fg);border-radius:9px;
       font:inherit;font-size:.9rem;padding:8px 12px;cursor:pointer}
  #thread{flex:1 1 auto;overflow-y:auto;overscroll-behavior:contain;
          padding:16px 14px 8px;display:flex;flex-direction:column;gap:14px;scroll-behavior:smooth}
  .msg{max-width:88%;display:flex;flex-direction:column;gap:5px}
  .msg.user{align-self:flex-end;align-items:flex-end}
  .msg.assistant{align-self:flex-start;align-items:flex-start}
  .who{font-size:.76rem;color:var(--muted);letter-spacing:.05em;text-transform:uppercase}
  .bubble{background:var(--panel);border:1px solid var(--line);border-radius:16px;
          padding:11px 14px;white-space:pre-wrap;word-wrap:break-word;box-shadow:var(--shadow)}
  .user .bubble{background:var(--user);border-color:transparent;color:#fff;
                border-bottom-right-radius:5px}
  .assistant .bubble{border-bottom-left-radius:5px}
  .bubble.draft{color:var(--muted);font-style:italic}
  .thumb{max-width:220px;max-height:220px;border-radius:12px;display:block;border:1px solid var(--line)}
  .unverified{font-size:.72rem;color:var(--warn)}
  details{margin-top:6px;font-size:.85rem}
  summary{cursor:pointer;color:var(--muted)}
  table{width:100%;border-collapse:collapse;margin-top:8px}
  td{padding:6px 0;border-top:1px solid var(--line);vertical-align:top}
  td.k{color:var(--muted);width:36%;padding-right:10px}
  .chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
  .chip{border:1px solid var(--accent);background:transparent;color:var(--accent);
        border-radius:99px;padding:9px 15px;font:inherit;font-size:.95rem;cursor:pointer}
  .chip:hover{background:var(--accent);color:var(--accent-fg)}
  footer{flex:0 0 auto;padding:8px 12px calc(10px + env(safe-area-inset-bottom));
         border-top:1px solid var(--line);background:var(--bg)}
  #attach{display:flex;align-items:center;gap:8px;margin-bottom:8px}
  #attach img{height:52px;border-radius:9px;border:1px solid var(--line)}
  #attach .x{border:0;background:var(--line);color:var(--fg);border-radius:50%;width:22px;height:22px;
             line-height:1;font-size:.8rem;cursor:pointer}
  .composer{display:flex;align-items:flex-end;gap:6px;background:var(--panel);
            border:1px solid var(--line);border-radius:20px;padding:6px 6px 6px 10px}
  .composer textarea{flex:1;border:0;background:transparent;color:var(--fg);font:inherit;
                     resize:none;max-height:120px;padding:8px 0;outline:none;line-height:1.4}
  .icon{flex:0 0 auto;width:38px;height:38px;border-radius:50%;border:1px solid var(--line);
        display:grid;place-items:center;padding:0;
        background:var(--bg);color:var(--fg);cursor:pointer}
  .icon:disabled{opacity:.4}
  .icon.send{background:var(--accent);border-color:var(--accent);color:var(--accent-fg)}
  .fine{color:var(--muted);font-size:.78rem;text-align:center;margin-top:7px}
  input[type=file]{display:none}
  .intro{max-width:100%}
  .intro .bubble{white-space:normal}
  .err{color:var(--warn)}
  @media (min-width:720px){#thread{max-width:760px;width:100%;margin:0 auto}
    footer .inner{max-width:760px;margin:0 auto}}
</style></head>
<body>
<header>
  <div class="brand">AUGURY<span>soil indicators</span></div>
  <div class="sp"></div>
  <select id="region" aria-label="Region">
    <option>Australia</option><option>UK</option><option>Europe</option>
  </select>
  <button class="new" id="new">New</button>
</header>

<main id="thread" aria-live="polite"></main>

<footer><div class="inner">
  <div id="attach"></div>
  <input type="file" id="cam" accept="image/*" capture="environment">
  <input type="file" id="lib" accept="image/*">
  <div class="composer">
    <button class="icon" id="pickCam" title="Take a photo" aria-label="Take a photo">
      <svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor"
           stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"
           aria-hidden="true"><path d="M4 8h3l1.5-2h7L17 8h3a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V9a1 1 0 0 1 1-1z"/><circle cx="12" cy="13" r="3.2"/></svg>
    </button>
    <button class="icon" id="pickLib" title="Upload a photo" aria-label="Upload a photo">
      <svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor"
           stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"
           aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><circle cx="8.5" cy="10" r="1.5"/><path d="M4 17l5-5 4 4 3-3 4 4"/></svg>
    </button>
    <textarea id="in" rows="1" placeholder="What's growing in your paddock?"
              aria-label="Message"></textarea>
    <button class="icon send" id="send" title="Send" aria-label="Send">
      <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor"
           stroke-width="2" stroke-linecap="round" stroke-linejoin="round"
           aria-hidden="true"><path d="M12 19V5"/><path d="M6 11l6-6 6 6"/></svg>
    </button>
  </div>
  <div class="fine">Facts come from the database, never the model. No photographs leave this machine.</div>
</div></footer>

<script>
const $ = s => document.querySelector(s);
const thread = $('#thread'), input = $('#in'), sendBtn = $('#send');
const params = new URLSearchParams(location.search);
const state = {
  sid: params.get('s') || localStorage.getItem('augury_sid') || '',
  region: localStorage.getItem('augury_region') || 'Australia',
  image: null,       // {b64, ext, url}
  busy: false
};
$('#region').value = state.region;

const EXAMPLES = [
  'What does capeweed indicate?',
  'I have thistles in my paddock',
  'How does this work?'
];

function el(tag, cls, text){
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}
// Photos finish loading after the text lands; without this the transcript can
// sit above the newest turn with the footer covering it.
thread.addEventListener('load', () => scrollDown(false), true);

function scrollDown(force){
  const near = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 140;
  if (force || near) thread.scrollTop = thread.scrollHeight;
}
function factsBlock(facts){
  const d = el('details');
  const keys = Object.keys(facts || {});
  d.appendChild(el('summary', '', 'See the data row (' + keys.length +
    (keys.length === 1 ? ' indicator)' : ' indicators)')));
  const t = el('table');
  for (const k of keys){
    const tr = el('tr');
    tr.appendChild(el('td', 'k', k));
    tr.appendChild(el('td', '', String(facts[k])));
    t.appendChild(tr);
  }
  d.appendChild(t);
  return d;
}
function cap(s){ return s ? s.charAt(0).toUpperCase() + s.slice(1) : s; }

// A candidate list is a question for the current turn. Once the user has replied,
// leaving the chips live invites a second, contradictory species choice.
function retireChips(){
  thread.querySelectorAll('.chips').forEach(c => c.remove());
}

function chips(list, onPick){
  const row = el('div', 'chips');
  for (const c of list){
    const latin = cap(c.canonical);
    const b = el('button', 'chip', (c.common && c.common !== c.canonical)
      ? c.common + ' — ' + latin : latin);
    b.onclick = () => onPick(c);
    row.appendChild(b);
  }
  return row;
}

function addMessage(m){
  const wrap = el('div', 'msg ' + (m.role === 'user' ? 'user' : 'assistant'));
  if (m.role !== 'user') wrap.appendChild(el('div', 'who', 'AUGURY'));
  if (m.image){
    const im = el('img', 'thumb'); im.src = m.image; im.alt = 'Photo sent';
    // A photo can age out of the session store; say so instead of a broken icon.
    im.onerror = () => im.replaceWith(el('div', 'fine', 'Photo no longer available'));
    wrap.appendChild(im);
  }
  if (m.text){ wrap.appendChild(el('div', 'bubble', m.text)); }
  if (m.facts && Object.keys(m.facts).length) wrap.appendChild(factsBlock(m.facts));
  if (m.candidates && m.candidates.length){
    wrap.appendChild(chips(m.candidates, c => {
      send({text: (c.common || c.canonical), species: c.canonical});
    }));
  }
  thread.appendChild(wrap);
  scrollDown(false);
  return wrap;
}

function addDraft(){
  const wrap = el('div', 'msg assistant');
  // Screen readers announce additions to the live region; the draft is unverified.
  wrap.setAttribute('aria-hidden', 'true');
  wrap.appendChild(el('div', 'who', 'AUGURY'));
  const b = el('div', 'bubble draft', 'Reading…');
  wrap.appendChild(b);
  thread.appendChild(wrap);
  scrollDown(true);
  return {wrap, b};
}

function showIntro(){
  if (thread.querySelector('.msg')) return;
  const wrap = el('div', 'msg assistant intro');
  wrap.appendChild(el('div', 'who', 'AUGURY'));
  wrap.appendChild(el('div', 'bubble',
    'Send me a photo of what\'s growing, or type a plant name. I read the soil ' +
    'indicators the plant points to — moisture, pH, fertility, structure, salinity — ' +
    'and I stick to what the database row says.'));
  wrap.appendChild(chips(EXAMPLES.map(t => ({canonical: t, common: t})), c => {
    input.value = c.canonical; resize(); input.focus();
    send({text: c.canonical});
  }));
  thread.appendChild(wrap);
}

function setBusy(on){
  state.busy = on;
  sendBtn.disabled = on;
  $('#pickCam').disabled = on;
  $('#pickLib').disabled = on;
}

async function send(payload){
  if (state.busy) return;
  const text = (payload.text || '').trim();
  const image = payload.image || state.image;
  if (!text && !image) return;

  const intro = thread.querySelector('.intro');
  if (intro) intro.remove();
  retireChips();
  clearAttach(false);
  setBusy(true);
  const sentBubble = addMessage({role:'user', text: text, image: image ? image.url : null});
  const sentUrl = image ? image.url : null;
  input.value = ''; resize();

  const body = {session: state.sid, text: text, region: state.region};
  if (image) body.image_b64 = image.b64;
  if (payload.species) body.species = payload.species;
  const pairs = [];

  try {
    const res = await fetch('/api/chat/stream', {
      method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)
    });
    if (!res.ok || !res.body) throw new Error('stream unavailable');

    const reader = res.body.getReader(), dec = new TextDecoder();
    let buf = '', draft = null;
    while (true){
      const {value, done} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {stream:true});
      let i;
      while ((i = buf.indexOf('\n\n')) >= 0){
        const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
        let ev = 'message', data = '';
        for (const line of chunk.split('\n')){
          if (line.startsWith('event:')) ev = line.slice(6).trim();
          else if (line.startsWith('data:')) data += line.slice(5).trim();
        }
        if (!data) continue;
        let obj; try { obj = JSON.parse(data); } catch (e) { continue; }

        if (ev === 'draft'){
          if (!draft) draft = addDraft();
          draft.b.textContent = obj.text || 'Reading…';
          scrollDown(false);
        } else if (ev === 'final'){
          if (draft){ draft.wrap.remove(); draft = null; }
          state.sid = obj.session || state.sid;
          localStorage.setItem('augury_sid', state.sid);
          if (sentUrl && obj.user && obj.user.image &&
              (obj.user.text || '') === text){
            const im = sentBubble.querySelector('img.thumb');
            if (im) im.src = obj.user.image;
            if (sentUrl.startsWith('blob:')) URL.revokeObjectURL(sentUrl);
          }
          addMessage(obj.message);
        } else if (ev === 'error'){
          if (draft){ draft.wrap.remove(); draft = null; }
          addMessage({role:'assistant', text: obj.message || 'Something went wrong.',
                      kind:'error'});
        }
      }
    }
  } catch (err){
    // Streaming is the fast path; the blocking endpoint is the safety net.
    try {
      const res = await fetch('/api/chat', {
        method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)
      });
      const obj = await res.json();
      state.sid = obj.session || state.sid;
      localStorage.setItem('augury_sid', state.sid);
      if (sentUrl && obj.user && obj.user.image && (obj.user.text || '') === text){
        const im = sentBubble.querySelector('img.thumb');
        if (im) im.src = obj.user.image;
        if (sentUrl.startsWith('blob:')) URL.revokeObjectURL(sentUrl);
      }
      addMessage(obj.message || {role:'assistant', text:'No answer came back.',
                                 kind:'error'});
    } catch (err2){
      addMessage({role:'assistant', kind:'error',
                  text:'I could not reach the reading service. Is the AUGURY server running?'});
    }
  } finally {
    setBusy(false);
    input.focus();
  }
}

function clearAttach(revoke){
  // A sent bubble keeps its blob URL until the server's durable one lands; revoking
  // here made the just-sent photo show as a broken image.
  if (revoke !== false && state.image && state.image.url.startsWith('blob:'))
    URL.revokeObjectURL(state.image.url);
  state.image = null;
  $('#attach').innerHTML = '';
}

function setImage(file){
  const rd = new FileReader();
  rd.onload = () => {
    clearAttach();
    state.image = {b64: rd.result, url: URL.createObjectURL(file)};
    const box = $('#attach');
    const im = el('img'); im.src = state.image.url; im.alt = 'Attached photo';
    const x = el('button', 'x', '×');
    x.onclick = clearAttach;
    x.setAttribute('aria-label', 'Remove photo');
    box.appendChild(im); box.appendChild(x);
    input.focus();
  };
  rd.readAsDataURL(file);
}

$('#cam').onchange = ev => { const f = ev.target.files && ev.target.files[0]; if (f) setImage(f); ev.target.value = ''; };
$('#lib').onchange = ev => { const f = ev.target.files && ev.target.files[0]; if (f) setImage(f); ev.target.value = ''; };
$('#pickCam').onclick = () => $('#cam').click();
$('#pickLib').onclick = () => $('#lib').click();
sendBtn.onclick = () => send({text: input.value});

function resize(){
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 120) + 'px';
}
input.addEventListener('input', resize);
input.addEventListener('keydown', ev => {
  const fine = window.matchMedia('(pointer:fine)').matches;
  if (ev.key === 'Enter' && !ev.shiftKey && fine){
    ev.preventDefault();
    send({text: input.value});
  }
});

$('#region').onchange = ev => {
  state.region = ev.target.value;
  localStorage.setItem('augury_region', state.region);
};

$('#new').onclick = () => {
  state.sid = '';
  localStorage.removeItem('augury_sid');
  thread.innerHTML = '';
  clearAttach();
  showIntro();
  input.focus();
};

async function restore(){
  showIntro();
  if (!state.sid) return;
  try {
    const res = await fetch('/api/session/' + encodeURIComponent(state.sid));
    if (!res.ok) return;
    const obj = await res.json();
    if (!obj.session){ return; }
    state.region = obj.region || state.region;
    $('#region').value = state.region;
    if (obj.messages && obj.messages.length){
      thread.innerHTML = '';
      for (const m of obj.messages) addMessage(m);
      // Photos load after the text, so a scroll now lands short of the bottom.
      await Promise.all([...thread.querySelectorAll('img')].map(im => im.complete
        ? Promise.resolve()
        : new Promise(done => { im.onload = done; im.onerror = done; })));
      const msgs = [...thread.querySelectorAll('.msg')];
      msgs.slice(0, -1).forEach(m => m.querySelectorAll('.chips').forEach(c => c.remove()));
      scrollDown(true);
    }
  } catch (e) { /* offline start is still a usable page */ }
}

restore();
input.focus();
</script>
</body></html>"""


# ── HTTP ────────────────────────────────────────────────────────────────────


def legacy_payload(payload: dict) -> dict:
    """Map a chat message back onto the old /api/read response shape."""
    m = payload.get("message") or {}
    out = {
        "kind": m.get("kind"),
        "answer": m.get("text"),
        "headline": m.get("headline"),
        "species": m.get("species"),
        "common": m.get("common"),
        "facts": m.get("facts") or {},
        "verification": m.get("verification"),
        "session": payload.get("session"),
    }
    if m.get("kind") == "error":
        out["message"] = m.get("text")
    if m.get("candidates"):
        out["candidates"] = [{"key": c["canonical"], "canonical": c["canonical"],
                              "score": c.get("score")} for c in m["candidates"]]
    return out


class Handler(BaseHTTPRequestHandler):
    base_url = "http://127.0.0.1:8091"
    server_version = "AUGURY/2.0"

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
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            return
        if path in ("/health", "/api/health"):
            self._send(200, b'{"status":"ok"}', "application/json")
            return
        if path.startswith("/api/session/"):
            sid = path.rsplit("/", 1)[-1]
            if not SESSION_ID_RE.match(sid):
                self._json({"session": None, "messages": []})
                return
            s = load_session(sid)
            self._json(session_public(s))
            return
        if path.startswith("/api/img/"):
            parts = path.split("/")
            if len(parts) == 5:
                _, _, _, sid, name = parts
                data = image_bytes(sid, name)
                if data is not None:
                    ctype = {"png": "image/png", "gif": "image/gif",
                             "webp": "image/webp"}.get(name.rsplit(".", 1)[-1], "image/jpeg")
                    self._send(200, data, ctype)
                    return
            self._send(404, b"not found", "text/plain")
            return
        self._send(404, b"not found", "text/plain")

    def _read_body(self) -> dict | None:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 20_000_000:
            self._json({"message": "bad request size"}, 413)
            return None
        return json.loads(self.rfile.read(n) or b"{}")

    def _stream_turn(self, data: dict):
        s = load_session(data.get("session"), (data.get("region") or "Australia").strip())
        sid = s["id"]

        def emit(ev: str, obj: dict):
            self.wfile.write(f"event: {ev}\ndata: {json.dumps(obj)}\n\n".encode())
            self.wfile.flush()

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        emit("meta", {"session": sid})
        try:
            run_turn(s, data.get("text") or "", data.get("image_b64"),
                     (data.get("region") or "Australia").strip(),
                     data.get("species"), self.base_url, emit=emit)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            try:
                emit("error", {"message": f"{type(exc).__name__}: {exc}"})
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            data = self._read_body()
            if data is None:
                return

            if path == "/api/chat/stream":
                return self._stream_turn(data)

            region = (data.get("region") or "Australia").strip()

            if path == "/api/chat":
                s = load_session(data.get("session"), region)
                payload = run_turn(s, data.get("text") or "", data.get("image_b64"),
                                   region, data.get("species"), self.base_url)
                return self._json(payload)

            if path in ("/api/read", "/api/text", "/api/followup"):
                if path == "/api/read" and not data.get("image_b64") and not data.get("species"):
                    return self._json({"message": "need image_b64 or species"}, 400)
                text = (data.get("text") or "").strip()
                if path != "/api/read" and not text:
                    return self._json({"message": "need text"}, 400)
                s = load_session(data.get("session"), region)
                payload = run_turn(s, text, data.get("image_b64"), region,
                                   data.get("species"), self.base_url)
                return self._json(legacy_payload(payload))

            self._send(404, b"not found", "text/plain")
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            try:
                self._json({"message": f"{type(exc).__name__}: {exc}"}, 500)
            except (BrokenPipeError, ConnectionResetError):
                pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8095)
    ap.add_argument("--base-url", default="http://127.0.0.1:8091")
    ap.add_argument("--index-dir", default=None,
                    help="retrieval index directory (env AUGURY_INDEX_DIR; default: "
                         "data/vision/index-v3 when present, else data/vision/index)")
    args = ap.parse_args()

    Handler.base_url = args.base_url

    # Resolve once, before any request warms the encoder: the module-level
    # INDEX_DIR is only the last-resort default, and the published bundle lives
    # in index-v3, not in the untracked dev directory.
    global INDEX_DIR
    from photo_id import resolve_index_dir
    INDEX_DIR = resolve_index_dir(args.index_dir)

    def warm():
        """Load the DB and the vision encoder before the first farmer waits on them."""
        for load in (get_db, get_pid):
            try:
                load()
            except Exception as exc:  # noqa: BLE001 - a cold path is slower, not broken
                # Say it out loud: a silent failure here shows up later as an
                # empty-looking service with no clue where to look.
                print(f"[warm] {load.__name__} failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr, flush=True)

    threading.Thread(target=warm, daemon=True).start()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"AUGURY chat on http://{args.host}:{args.port}  "
          f"(model: {args.base_url}, index: {INDEX_DIR})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
