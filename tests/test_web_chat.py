#!/usr/bin/env python3
"""AUGURY — the chat surface (scripts/serve_augury_web.py) end to end.

No model, no torch, no network beyond localhost: a fake OpenAI-compatible
endpoint narrates the facts it is handed, a fake retrieval layer returns a
scripted match, and the real turn router, verifier, guard and session store run
unmodified.

The properties under test are the ones the chat rewrite could silently break:

  * a turn carries a photo AND a question, and the question is answered first;
  * the management guard still fires before generation, on a follow-up turn;
  * an out-of-row question gets the conversational handoff, not the old wall;
  * a transcript survives a memory wipe (disk restore) and its images are
    served back byte-identical;
  * confirm candidates may carry an optional local reference example, which
    survives that restore while NC-only photos are refused;
  * the streaming endpoint emits a draft then a verified final, and the final
    text is what a non-streaming client gets.

Run:
    .venv-augury/bin/python tests/test_web_chat.py
"""
from __future__ import annotations

import base64
import json
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "vision"))

import serve_augury_web as serve  # noqa: E402

# A 1x1 PNG; valid image bytes, nothing else.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000d4944415478da63fcffff3f0300050001a5f64540000000004945"
    "4e44ae426082"
)
# A different valid 1x1 PNG, so selection tests cannot pass on payload equality.
PNG_RED = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753"
    "de0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e"
    "44ae426082"
)

CIRSIUM = {
    "Moisture": "moist, drained", "Soil pH": "slightly acid (6.1)", "Fertility": "moderate",
    "Salinity": "low", "Structure": "compacted",
}
ARCTOTHECA = {"Moisture": "dry", "Soil pH": "moderate (5.4)"}


class FakeUpstream(BaseHTTPRequestHandler):
    """OpenAI-compatible /v1/chat/completions that narrates the supplied row."""

    def log_message(self, *a):
        pass

    def _narration(self, payload: dict) -> str:
        user = (payload.get("messages") or [{}])[-1].get("content") or ""
        if isinstance(user, list):
            user = " ".join(p.get("text", "") for p in user if isinstance(p, dict))
        rows = []
        for line in str(user).splitlines():
            line = line.strip()
            if line.startswith("- ") and ": " in line:
                k, v = line[2:].split(": ", 1)
                if k and v:
                    rows.append((k, v))
        if not rows:
            return "I can read the indicators in the row."
        return " ".join(f"{k}: {v} [{k}]." for k, v in rows)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(n) or b"{}")
        text = self._narration(payload)
        if not payload.get("stream"):
            body = {"choices": [{"message": {"content": text}}]}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunks = [text[: max(1, len(text) // 3)], text[max(1, len(text) // 3): 2 * len(text) // 3],
                  text[2 * len(text) // 3:]]
        for c in chunks:
            if c:
                self.wfile.write(("data: " + json.dumps(
                    {"choices": [{"delta": {"content": c}}]}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class FakePID:
    mode = "auto"

    def identify(self, path, k=3):
        if self.mode == "unknown":
            return []
        if self.mode == "confirm":
            return [
                {"key": "cirsium vulgare", "canonical": "cirsium vulgare", "score": 0.58},
                {"key": "cirsium arvense", "canonical": "cirsium arvense", "score": 0.55},
                {"key": "sonchus oleraceus", "canonical": "sonchus oleraceus", "score": 0.51},
            ]
        return [{"key": "cirsium vulgare", "canonical": "cirsium vulgare", "score": 0.91}]

    def verdict(self, results):
        if self.mode == "unknown":
            return "unknown"
        return self.mode


class FakeDB:
    SPECIES = {
        "cirsium vulgare": (CIRSIUM, ["Spear thistle"]),
        "cirsium arvense": ({"Moisture": "moist"}, ["Creeping thistle"]),
        "sonchus oleraceus": ({"Moisture": "moist"}, ["Sow thistle"]),
        "arctotheca calendula": (ARCTOTHECA, ["Capeweed"]),
        "eichhornia crassipes": ({"Moisture": "still, slow water"}, ["Water hyacinth"]),
        "typha latifolia": ({"Salinity": "low", "Moisture": "wet"},
                            ["Cattail", "Typha latifolia"]),
        # Distinct plants whose indicator rows are byte-identical.
        "melilotus officinalis": ({"Moisture": "dry"}, ["Yellow Sweetclover"]),
        "origanum vulgare": ({"Moisture": "dry"}, ["Oregano"]),
        # A row carrying both spellings of one indicator.
        "echium plantagineum": ({"Ph": "prefers pH 7", "Soil pH": "prefers pH 7"},
                                ["Paterson's curse"]),
    }

    def get_indicators(self, sci, region=None):
        row = self.SPECIES.get((sci or "").lower())
        if not row:
            return None
        facts, common = row
        return {"indicators": dict(facts), "common_names": [sci] + common}

    def search(self, text, top_n=5):
        t = (text or "").lower()
        hits = []
        for sci, (facts, common) in self.SPECIES.items():
            if any(n.lower() in t for n in [sci] + common):
                hits.append({"scientific_name": sci, "common_names": common,
                             "match_type": "exact_common", "score": 1.0, "key": sci})
        return hits[:top_n]


def post(port: int, path: str, body: dict) -> dict:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def post_stream(port: int, path: str, body: dict) -> list[tuple[str, dict]]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    events = []
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read().decode()
    for chunk in raw.split("\n\n"):
        ev, data = "message", ""
        for line in chunk.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if data:
            events.append((ev, json.loads(data)))
    return events


def get(port: int, path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as r:
        return r.status, r.headers.get("Content-Type", ""), r.read()


def get_status(port: int, path: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def write_gallery_species(gallery: Path, species: str, entries: list[dict],
                          files: dict[str, bytes]) -> None:
    d = gallery / species
    d.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (d / name).write_bytes(data)
    (d / "sources.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


def main() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = ""):
        print(("  PASS  " if cond else "  FAIL  ") + name + (f" — {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    up_url = f"http://127.0.0.1:{upstream.server_address[1]}"

    tmp = Path(tempfile.mkdtemp(prefix="augury-web-"))
    old_sess = serve.SESS_DIR
    serve.SESS_DIR = tmp
    serve.SESSIONS.clear()
    serve.Handler.base_url = up_url
    serve.get_pid = lambda: FakePID()
    serve.get_db = lambda: FakeDB()

    # A local reference gallery, never the real one. The fake candidates need a
    # permitted example each; selection and refusal cases add their own dirs.
    old_gallery = serve.GALLERY_DIR
    gallery = tmp / "gallery"
    gallery.mkdir()
    serve.GALLERY_DIR = gallery
    serve._resolve_example.cache_clear()
    write_gallery_species(
        gallery, "cirsium vulgare",
        [{"photo_id": 768461513, "file": "spear.png", "license": "cc0",
          "source": "inaturalist"}],
        {"spear.png": PNG})
    write_gallery_species(
        gallery, "cirsium arvense",
        [{"photo_id": 1001, "file": "creeping.png", "license": "cc-by",
          "source": "gbif"}],
        {"creeping.png": PNG})
    write_gallery_species(
        gallery, "sonchus oleraceus",
        [{"photo_id": 1002, "file": "sow.png", "license": "cc-by-sa",
          "source": "deepweeds"}],
        {"sow.png": PNG})

    server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    try:
        # 0 · the field-reader page and its assets are served
        status, ctype, page = get(port, "/")
        check("the field-reader page is served",
              status == 200 and ctype.startswith("text/html")
              and b"<title>AUGURY" in page)
        check("the page loads the app and the shared Pinax theme",
              b"/app.js" in page and b"/app.css" in page and b"/theme/theme.css" in page)
        status, ctype, js = get(port, "/app.js")
        check("the candidate-card script is served",
              status == 200 and b"candidateCards" in js)
        status, ctype, css = get(port, "/app.css")
        check("the field-reader stylesheet is served",
              status == 200 and ctype.startswith("text/css") and b".candidates" in css)
        status, ctype, theme = get(port, "/theme/theme.css")
        check("the shared Pinax theme is served",
              status == 200 and b"--moss" in theme)
        status, ctype, font = get(port, "/theme/fonts/instrument-sans-latin.woff2")
        check("the self-hosted font is served",
              status == 200 and ctype == "font/woff2" and font[:4] == b"wOF2")

        # 1 · photo + question in one turn
        FakePID.mode = "auto"
        out = post(port, "/api/chat", {
            "text": "I have this growing in my paddock, what is it?",
            "image_b64": base64.b64encode(PNG).decode(),
            "region": "Australia",
        })
        sid = out["session"]
        msg = out["message"]
        check("image+question returns an identified reading", msg["kind"] == "identified", msg["kind"])
        check("the question is answered first",
              msg["text"].startswith("That's Spear thistle (Cirsium vulgare)"), msg["text"][:60])
        check("the row is attached", "Soil pH" in msg.get("facts", {}))
        check("the reading is verified", (msg.get("verification") or {}).get("ok") is True)

        # 2 · transcript and image survive on disk
        status, ctype, body = get(port, f"/api/session/{sid}")
        state = json.loads(body)
        check("transcript has the user turn and the reading", len(state["messages"]) == 2,
              str(len(state["messages"])))
        check("user turn carries the photo", state["messages"][0].get("image", "").startswith("/api/img/"))
        check("the final turn returns the durable user photo",
              out.get("user", {}).get("image") == state["messages"][0]["image"],
              str(out.get("user")))
        img_path = state["messages"][0]["image"]
        _, ict, ibytes = get(port, img_path)
        check("stored photo round-trips byte-identical", ibytes == PNG, ict)
        serve.SESSIONS.clear()
        status, _, body = get(port, f"/api/session/{sid}")
        check("session restores from disk after a memory wipe",
              len(json.loads(body)["messages"]) == 2)

        # 3 · follow-up naming one indicator answers from the row
        out = post(port, "/api/chat", {"session": sid, "text": "and salinity?"})
        check("narrow follow-up answered from the database",
              out["message"]["text"].startswith("The salinity is low"),
              out["message"]["text"][:60])

        # 4 · out-of-row question gets the handoff, not the wall
        out = post(port, "/api/chat", {"session": sid, "text": "is it bad for sheep?"})
        txt = out["message"]["text"]
        check("off-row question is a handoff", out["message"]["kind"] == "handoff",
              out["message"]["kind"])
        check("handoff names a human next step", "agronomist" in txt and "extension" in txt, txt)
        check("handoff invents no number", "[Salinity]" not in txt and "6.1" not in txt, txt)

        # 5 · the guard still wins, on a follow-up turn
        out = post(port, "/api/chat", {"session": sid, "text": "should I spray it?"})
        check("management question declined", out["message"]["kind"] == "declined",
              out["message"]["kind"])

        # 5b · the guard is not bypassed by the new routes
        out = post(port, "/api/chat", {
            "text": "should I spray this with roundup?",
            "image_b64": base64.b64encode(PNG).decode(), "region": "Australia"})
        check("photo + spray question is declined, not read as a photo",
              out["message"]["kind"] == "declined", out["message"]["kind"])
        check("the declined photo turn still names the plant",
              out["message"].get("species") == "cirsium vulgare", str(out["message"].get("species")))

        out = post(port, "/api/chat", {"session": sid, "species": "cirsium vulgare",
                                       "text": "should I spray it?"})
        check("species pick + spray question is declined",
              out["message"]["kind"] == "declined", out["message"]["kind"])

        FakePID.mode = "confirm"
        pend = post(port, "/api/chat", {"image_b64": base64.b64encode(PNG).decode(),
                                        "region": "Australia"})
        out = post(port, "/api/chat", {"session": pend["session"],
                                       "text": "should I spray the second one?"})
        check("pending candidates + spray question is declined, not confirmed",
              out["message"]["kind"] == "declined", out["message"]["kind"])
        FakePID.mode = "auto"

        # 5c · a name that starts with a management verb is still a name
        out = post(port, "/api/chat", {"session": "",
                                       "species": "sonchus oleraceus",
                                       "text": "Sow thistle"})
        check("a chip tap on 'Sow thistle' reads the species",
              out["message"]["kind"] == "identified"
              and out["message"]["species"] == "sonchus oleraceus", out["message"]["kind"])

        out = post(port, "/api/chat", {"text": "sow thistle"})
        check("a bare 'sow thistle' is a lookup, not advice",
              out["message"]["kind"] == "identified", out["message"]["kind"])

        out = post(port, "/api/chat", {"text": "sow thistle — should I spray it?"})
        check("a name with a spray question is still declined",
              out["message"]["kind"] == "declined", out["message"]["kind"])

        FakePID.mode = "confirm"
        pend2 = post(port, "/api/chat", {"image_b64": base64.b64encode(PNG).decode(),
                                         "region": "Australia"})
        out = post(port, "/api/chat", {"session": pend2["session"], "text": "Sow thistle"})
        check("a typed candidate name resolves the confirm turn",
              out["message"]["kind"] == "identified"
              and out["message"]["species"] == "sonchus oleraceus", out["message"]["kind"])
        FakePID.mode = "auto"

        # 5d · a bare name switches species; it never answers from the pinned row
        out = post(port, "/api/chat", {"session": sid, "text": "Water hyacinth"})
        check("a bare different name switches species",
              out["message"]["kind"] == "identified"
              and out["message"]["species"] == "eichhornia crassipes", out["message"]["kind"])
        out = post(port, "/api/chat", {"session": sid, "text": "Typha latifolia"})
        check("a name containing 'ph' is not read as the pinned pH",
              out["message"]["species"] == "typha latifolia", out["message"]["kind"])
        out = post(port, "/api/chat", {"session": sid, "text": "what about water hyacinth?"})
        check("a sentence naming another plant switches too",
              out["message"]["species"] == "eichhornia crassipes", out["message"]["kind"])

        # pin back to the thistle, then ask for it by its alias common name
        post(port, "/api/chat", {"session": sid, "species": "cirsium vulgare", "text": ""})
        out = post(port, "/api/chat", {"session": sid, "text": "spear thistle"})
        check("an alias of the pinned plant is the same row, not a rival",
              out["message"]["species"] == "cirsium vulgare"
              and "same row" in out["message"]["text"], out["message"]["text"][:80])

        check("a candidate without a canonical key cannot crash the turn",
              serve.pure_candidate("sow thistle", [{"common": "Sow thistle"}]) is not None)

        # 5e · identical indicator rows are not identical plants
        post(port, "/api/chat", {"session": sid, "species": "melilotus officinalis",
                                 "text": ""})
        out = post(port, "/api/chat", {"session": sid, "text": "origanum vulgare"})
        check("a same-facts species is still a different plant",
              out["message"]["species"] == "origanum vulgare"
              and "same row" not in out["message"]["text"], out["message"]["text"][:80])

        # 5f · "ph" must not match inside ordinary words
        post(port, "/api/chat", {"session": sid, "species": "echium plantagineum",
                                 "text": ""})
        out = post(port, "/api/chat", {"session": sid, "text": "photosynthesis"})
        check("'ph' does not fire inside photosynthesis",
              "Ph:" not in out["message"]["text"], out["message"]["text"][:80])
        out = post(port, "/api/chat", {"session": sid, "text": "what about ph?"})
        check("a row with Ph and Soil pH answers the pH question once",
              out["message"]["kind"] == "followup"
              and out["message"]["text"].lower().count("the soil ph is") == 1,
              out["message"]["kind"] + ": " + out["message"]["text"][:70])
        out = post(port, "/api/chat", {"session": sid, "text": "what about the soil ph?"})
        check("'soil ph' on a two-spelling row still answers", 
              out["message"]["kind"] == "followup", out["message"]["kind"])

        post(port, "/api/chat", {"session": sid, "species": "typha latifolia", "text": ""})
        out = post(port, "/api/chat", {"session": sid, "text": "is it salty soil?"})
        check("'salty' resolves to Salinity", out["message"]["kind"] == "followup"
              and "salinity" in out["message"]["text"].lower(), out["message"]["kind"])
        out = post(port, "/api/chat", {"session": sid, "text": "it's waterlogged here"})
        check("'waterlogged' resolves to Moisture", out["message"]["kind"] == "followup"
              and "moisture" in out["message"]["text"].lower(), out["message"]["kind"])
        out = post(port, "/api/chat", {"session": sid, "text": "what about saltbush?"})
        check("'saltbush' does not fire as a salt question",
              out["message"]["kind"] == "handoff", out["message"]["kind"] + ": "
              + out["message"]["text"][:70])

        # 6 · smalltalk does not read as a failed lookup
        out = post(port, "/api/chat", {"session": sid, "text": "hi"})
        check("greeting gets a greeting", out["message"]["kind"] == "chat", out["message"]["kind"])

        out = post(port, "/api/chat", {"session": sid, "text": "hi, is it bad for sheep?"})
        check("a greeting followed by a real question is not swallowed",
              out["message"]["kind"] == "handoff", out["message"]["kind"])

        # 6b · a corrupt session file degrades to an empty thread
        broken = "f" * 32
        broken_dir = serve.SESS_DIR / broken
        broken_dir.mkdir(parents=True, exist_ok=True)
        (broken_dir / "session.json").write_text("[1, 2, 3]")
        status, _, body = get(port, f"/api/session/{broken}")
        check("a corrupt session file does not 500", status == 200, str(status))
        check("the corrupt session restores empty", json.loads(body)["messages"] == [])

        # 7 · candidate confirmation
        FakePID.mode = "confirm"
        out = post(port, "/api/chat", {
            "text": "", "image_b64": base64.b64encode(PNG).decode(), "region": "Australia"})
        confirm_sid = out["session"]
        check("low-confidence photo asks instead of asserting",
              out["message"]["kind"] == "confirm" and len(out["message"]["candidates"]) == 3)
        cands = out["message"]["candidates"]
        examples = [c.get("example") or {} for c in cands]
        check("each confirm candidate carries an example src",
              len(examples) == 3 and all(e.get("src", "").startswith("/api/example/")
                                         for e in examples), str(examples))
        check("example credits use friendly source and licence names",
              [e.get("credit") for e in examples]
              == ["iNaturalist · CC0", "GBIF · CC BY", "DeepWeeds · CC BY-SA"],
              str([e.get("credit") for e in examples]))
        check("only the inaturalist example carries a photo href",
              examples[0].get("href") == "https://www.inaturalist.org/photos/768461513"
              and all("href" not in e for e in examples[1:]), str(examples))
        for c in cands:
            ex = c["example"]
            st, ct, eb = get(port, ex["src"])
            check(f"example photo for {c['canonical']} round-trips",
                  st == 200 and ct.startswith("image/") and eb == PNG,
                  f"{st} {ct} {len(eb)}")

        serve.SESSIONS.clear()
        _, _, body = get(port, f"/api/session/{confirm_sid}")
        restored = next((m for m in json.loads(body)["messages"]
                         if m.get("kind") == "confirm"), {})
        restored_cands = restored.get("candidates") or []
        check("confirm examples survive a disk restore",
              len(restored_cands) == 3
              and all((c.get("example") or {}).get("src") for c in restored_cands),
              str(restored_cands)[:120])

        out = post(port, "/api/chat", {"session": confirm_sid, "text": "the second one"})
        check("an ordinal reply confirms the candidate",
              out["message"]["kind"] == "identified"
              and out["message"]["species"] == "cirsium arvense", out["message"]["kind"])

        # 7b · reference gallery: licence preference, exclusion, path safety
        prefer = "testus preferens"
        write_gallery_species(
            gallery, prefer,
            [{"photo_id": 1, "file": "a-nc.png", "license": "cc-by-nc",
              "source": "inaturalist"},
             {"photo_id": 2, "file": "b-by.png", "license": "cc-by",
              "source": "inaturalist"}],
            {"a-nc.png": PNG_RED, "b-by.png": PNG})
        serve._resolve_example.cache_clear()
        ex = serve.example_for(prefer)
        check("a non-commercial photo is skipped for a permissive one",
              (ex or {}).get("src") == "/api/example/testus%20preferens"
              and (ex or {}).get("credit") == "iNaturalist · CC BY", str(ex))
        st, ct, body = get(port, (ex or {}).get("src", ""))
        check("the preferred example is served, not the NC file",
              st == 200 and ct.startswith("image/") and body == PNG, f"{st} {ct} {len(body)}")

        exclusive = "testus exclusus"
        write_gallery_species(
            gallery, exclusive,
            [{"photo_id": 3, "file": "nc.png", "license": "cc-by-nc",
              "source": "inaturalist"}],
            {"nc.png": PNG_RED})
        serve._resolve_example.cache_clear()
        check("a species with only NC photos has no example",
              serve.example_for(exclusive) is None)
        st, body = get_status(port, "/api/example/testus%20exclusus")
        check("an NC-only example URL is a plain 404",
              st == 404 and body == b"not found", f"{st} {body!r}")

        missing = "testus absens"
        serve._resolve_example.cache_clear()
        check("a species with no gallery directory has no example",
              serve.example_for(missing) is None)
        asked = serve._ask([{"canonical": missing, "common": "Absent", "score": 0.4}])
        check("a candidate with no permitted example omits the key",
              bool(asked) and "example" not in asked[0], str(asked))

        st, body = get_status(port, "/api/example/..%2F..%2Fetc")
        check("a traversal-looking example URL is a plain 404",
              st == 404 and body == b"not found", f"{st} {body!r}")

        legacy = serve.legacy_payload({"session": "x", "message": {"candidates": [
            {"canonical": "cirsium vulgare", "score": 0.5,
             "example": {"src": "/api/example/cirsium%20vulgare",
                         "credit": "iNaturalist · CC0"}}]}})
        check("legacy candidate mapping keeps the example",
              legacy["candidates"][0].get("example", {}).get("src")
              == "/api/example/cirsium%20vulgare")

        # 7c · restored sessions backfill examples on read, not on disk
        legacy_sid = "e" * 32
        legacy_dir = serve.SESS_DIR / legacy_sid
        legacy_dir.mkdir(parents=True, exist_ok=True)
        legacy_file = legacy_dir / "session.json"
        legacy_cands = [
            {"canonical": "cirsium vulgare", "common": "Spear thistle", "score": 0.58},
            {"canonical": "cirsium arvense", "common": "Creeping thistle", "score": 0.55},
            {"canonical": "sonchus oleraceus", "common": "Sow thistle", "score": 0.51},
        ]
        legacy_session = {
            "id": legacy_sid,
            "region": "Australia",
            "created": 1.0,
            "updated": 2.0,
            "species": None,
            "common": None,
            "facts": {},
            "score": None,
            "candidates": [dict(c) for c in legacy_cands],
            "messages": [{
                "role": "assistant", "kind": "confirm", "ts": 2.0,
                "text": ("That looks like one of these. Which one is it? I don't want to "
                         "guess from a photo."),
                "headline": "Possible matches - which one is it?",
                "candidates": [dict(c) for c in legacy_cands],
            }],
        }
        legacy_file.write_text(json.dumps(legacy_session))
        before = legacy_file.read_text()
        serve.SESSIONS.clear()
        status, _, body = get(port, f"/api/session/{legacy_sid}")
        state = json.loads(body)
        restored_msg = state["messages"][0]
        restored_cands = restored_msg["candidates"]
        check("legacy confirm candidates gain examples on read",
              [(c.get("example") or {}).get("src") for c in restored_cands]
              == ["/api/example/cirsium%20vulgare",
                  "/api/example/cirsium%20arvense",
                  "/api/example/sonchus%20oleraceus"],
              str(restored_cands)[:120])
        expected_msg = {k: v for k, v in legacy_session["messages"][0].items()
                        if k != "candidates"}
        check("session read preserves the other message fields",
              {k: v for k, v in restored_msg.items() if k != "candidates"}
              == expected_msg, str(restored_msg)[:120])
        check("reading a session does not rewrite its file",
              legacy_file.read_text() == before)
        check("the stored session is not mutated by the read",
              "example" not in serve.SESSIONS[legacy_sid]["messages"][0]
              ["candidates"][0])
        out = post(port, "/api/chat", {"session": legacy_sid, "text": "the second one"})
        check("a legacy confirm turn still resolves from the restored candidates",
              out["message"]["kind"] == "identified"
              and out["message"]["species"] == "cirsium arvense", out["message"]["kind"])

        # 8 · unknown photo is honest
        FakePID.mode = "unknown"
        out = post(port, "/api/chat", {
            "image_b64": base64.b64encode(PNG).decode(), "region": "Australia"})
        check("unknown photo is not invented", out["message"]["kind"] == "unknown",
              out["message"]["kind"])

        # 9 · typed lookup, and the streaming path
        FakePID.mode = "auto"
        out = post(port, "/api/chat", {"text": "what does capeweed indicate?"})
        check("typed species lookup narrates", out["message"]["kind"] == "identified"
              and out["message"]["species"] == "arctotheca calendula")

        events = post_stream(port, "/api/chat/stream", {"text": "what does capeweed indicate?"})
        kinds = [e for e, _ in events]
        check("stream emits meta, draft, final", kinds[:1] == ["meta"] and "draft" in kinds
              and kinds[-1] == "final", ",".join(kinds))
        final = [d for e, d in events if e == "final"][-1]["message"]
        check("streamed final is verified", (final.get("verification") or {}).get("ok") is True)
        check("streamed final keeps the species lead", "capeweed" in final["text"].lower(),
              final["text"][:60])

        # 9b · presentation: prose without citation brackets, clean common names
        spoken = serve.naturalise(
            "This is Sheeps sorrel sand / (Rumex acetosella). For moisture: fresh to dry "
            "[Moisture]. Structure reads sandy; acid [Structure].")
        check("citations are stripped from the spoken answer",
              "[" not in spoken and "The moisture is fresh to dry." in spoken, spoken[:90])
        check("the plant is named once, not by the model",
              "This is" not in spoken, spoken[:60])
        check("a junk common name yields to a clean one",
              serve.clean_common(["Sheeps sorrel sand /", "Rumex acetosella", "sheep sorrel"],
                                 "rumex acetosella") == "sheep sorrel")

        # 10 · legacy endpoints still answer, old shape intact
        out = post(port, "/api/text", {"text": "what does capeweed indicate?"})
        check("legacy /api/text still works", out["kind"] == "identified" and out["answer"],
              str(out.get("kind")))

        out = post(port, "/api/chat", {
            "image_b64": base64.b64encode(b"not an image at all").decode(),
            "region": "Australia"})
        check("a non-image payload is rejected, not stored as a broken photo",
              out["message"]["kind"] == "error" and "format" in out["message"]["text"],
              out["message"]["text"][:60])

        out = post(port, "/api/read", {"image_b64": "a"})
        check("legacy error carries the old `message` field",
              out["kind"] == "error" and bool(out.get("message")), str(out))

    finally:
        server.shutdown()
        upstream.shutdown()
        serve.SESS_DIR = old_sess
        serve.GALLERY_DIR = old_gallery
        serve._resolve_example.cache_clear()
        serve.SESSIONS.clear()
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s): " + ", ".join(failures))
        return 1
    print("all web chat checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
