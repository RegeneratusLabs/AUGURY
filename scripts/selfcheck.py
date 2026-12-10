#!/usr/bin/env python3
"""AUGURY — verify that this clone can actually run a reading.

`setup_augury.py --check` answers "are the files here?". This answers the next
question: "does the runtime load them, and does a request produce an answer?".
It has three levels, because the failures are different:

  --offline          imports, retrieval index, species DB, registries
  --web-url URL      the web service answers /health and a typed species turn
  --photo PATH       a real image goes through retrieval -> DB -> narrator -> answer

Offline is the default. Nothing touches the network unless a URL flag is given,
*except* loading the DINOv2 encoder, which may download ~350 MB on a machine that
has never run the photo path (setup prefetches it). The output says so.

Run from the repository root:
    .venv-augury/bin/python scripts/selfcheck.py --offline
    .venv-augury/bin/python scripts/selfcheck.py --offline --base-url http://127.0.0.1:8091
    .venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095
    .venv-augury/bin/python scripts/selfcheck.py --web-url http://127.0.0.1:8095 \
        --photo photo.jpg
"""
from __future__ import annotations

import argparse
import base64
import http.client
import importlib.util
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
VISION = SCRIPTS / "vision"
NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, OSError,
                  http.client.HTTPException)

_passed = 0
_failed = 0


def _pass(message: str) -> None:
    global _passed
    _passed += 1
    print(f"  [PASS] {message}")


def _fail(message: str) -> None:
    global _failed
    _failed += 1
    print(f"  [FAIL] {message}")


def _http(url: str, payload: dict | None = None,
          timeout: float = 30.0) -> tuple[int, bytes]:
    headers = {"User-Agent": "augury-selfcheck/1"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def check_python() -> None:
    version = sys.version.split()[0]
    if sys.version_info >= (3, 10):
        _pass(f"python {version} (>= 3.10)")
    else:
        _fail(f"python {version}; AUGURY needs 3.10+")


def check_imports() -> None:
    packages = (("torch", "torch"), ("transformers", "transformers"),
                ("faiss", "faiss-cpu"), ("numpy", "numpy"), ("PIL", "pillow"))
    missing, parts = [], []
    for module, distribution in packages:
        if importlib.util.find_spec(module) is None:
            missing.append(distribution)
            continue
        try:
            from importlib.metadata import version
            parts.append(f"{distribution} {version(distribution)}")
        except Exception:  # noqa: BLE001
            parts.append(distribution)
    if missing:
        _fail(f"missing imports: {', '.join(missing)} "
              f"(pip install -r requirements.txt)")
    else:
        _pass("imports: " + ", ".join(parts))


def check_index() -> object | None:
    """Load PhotoID exactly as the server does, and report what it serves."""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    if str(VISION) not in sys.path:
        sys.path.insert(0, str(VISION))
    try:
        from photo_id import PhotoID, resolve_index_dir
    except ImportError as exc:
        _fail(f"cannot import PhotoID: {exc}")
        return None
    index_dir = resolve_index_dir()
    print(f"  [note] loading the DINOv2 encoder may download ~350 MB on first run")
    try:
        pid = PhotoID(
            index_dir=str(index_dir),
            alias_map=str(ROOT / "data" / "vision" / "alias_map.json"),
            canonical_map=str(ROOT / "data" / "vision" / "canonical_map.json"),
        )
    except Exception as exc:  # noqa: BLE001 - report the cause, not a traceback
        _fail(f"retrieval index {index_dir}: {type(exc).__name__}: {exc}")
        print("         fix: python3 scripts/setup_augury.py "
              "(or set AUGURY_INDEX_DIR to a complete index)")
        return None
    bands = pid.band_config
    _pass(f"index {index_dir}: {pid.index.ntotal} vectors, "
          f"{len(set(pid.keys))} species, pca "
          f"{'yes' if pid.pca is not None else 'no'}, "
          f"bands {bands.get('auto_conf')}/{bands.get('confirm_conf')}")
    return pid


def check_species_db() -> None:
    try:
        from species_lookup import SpeciesDB
        db = SpeciesDB()
        row = db.get_indicators("cirsium vulgare")
        indicators = {k: v for k, v in (row or {}).get("indicators", {}).items() if v}
        count = db.species_count
    except Exception as exc:  # noqa: BLE001 - a broken DB is a failed check
        _fail(f"species DB: {type(exc).__name__}: {exc}")
        return
    if row and indicators:
        _pass(f"species DB: {count} lookup keys; cirsium vulgare has "
              f"{len(indicators)} indicators")
    else:
        _fail("species DB: cirsium vulgare has no indicator row "
              "(data/research/database-merged.json missing or unreadable)")


def check_registries(pid: object | None) -> None:
    if pid is None:
        _fail("registries: not checked because the retrieval index failed to load")
        return
    errors = pid.check_registry()  # type: ignore[attr-defined]
    if errors:
        _fail(f"registries: {len(errors)} label(s) resolve outside the index, "
              f"e.g. {errors[:3]}")
    else:
        _pass("registries: canonical/alias labels all resolve inside the index")


def check_narrator(base_url: str | None) -> None:
    if not base_url:
        print("  [SKIP] narrator /health (pass --base-url http://127.0.0.1:8091)")
        return
    url = base_url.rstrip("/") + "/health"
    try:
        status, body = _http(url, timeout=10)
    except NETWORK_ERRORS as exc:
        _fail(f"narrator {url}: {exc}")
        return
    if status == 200:
        _pass(f"narrator {url}: HTTP 200 {body[:60].decode(errors='replace')}")
    else:
        _fail(f"narrator {url}: HTTP {status} {body[:120].decode(errors='replace')}")


def _post_chat(web_url: str, payload: dict, timeout: float = 240.0) -> dict | None:
    url = web_url.rstrip("/") + "/api/chat"
    try:
        status, body = _http(url, payload, timeout=timeout)
    except NETWORK_ERRORS as exc:
        _fail(f"POST {url}: {exc}")
        return None
    try:
        document = json.loads(body)
    except json.JSONDecodeError:
        _fail(f"POST {url}: HTTP {status}, response is not JSON: "
              f"{body[:120].decode(errors='replace')}")
        return None
    if status != 200:
        _fail(f"POST {url}: HTTP {status} "
              f"{(document.get('message') or '')[:120]}")
        return None
    message = document.get("message")
    if not isinstance(message, dict):
        _fail(f"POST {url}: no message in response")
        return None
    return message


def check_web(web_url: str) -> None:
    url = web_url.rstrip("/") + "/health"
    try:
        status, body = _http(url, timeout=10)
        if status == 200:
            _pass(f"web {url}: HTTP 200 {body[:60].decode(errors='replace')}")
        else:
            _fail(f"web {url}: HTTP {status}")
    except NETWORK_ERRORS as exc:
        _fail(f"web {url}: {exc}")

    message = _post_chat(web_url, {"text": "Cirsium vulgare"})
    if message is None:
        return
    text = (message.get("text") or "").strip()
    if text:
        _pass(f"web text turn: kind={message.get('kind')}, "
              f"species={message.get('species')}, {len(text)} chars")
    else:
        _fail("web text turn: 200 but the message text is empty")


def check_photo(web_url: str | None, photo: Path) -> None:
    if not web_url:
        _fail("--photo needs --web-url http://127.0.0.1:8095")
        return
    if not photo.is_file():
        _fail(f"--photo: no such file: {photo}")
        return
    try:
        encoded = base64.b64encode(photo.read_bytes()).decode()
    except OSError as exc:
        _fail(f"--photo: cannot read {photo}: {exc}")
        return
    message = _post_chat(web_url, {"text": "What is this plant?",
                                   "image_b64": encoded})
    if message is None:
        return
    kind = message.get("kind")
    species = message.get("species")
    facts = message.get("facts") or {}
    text = (message.get("text") or "").strip()
    if not kind:
        _fail("photo turn: response has no kind")
        return
    if kind in ("identified", "no_facts") and not species:
        _fail(f"photo turn: kind={kind} but no species")
        return
    if not facts and not text:
        _fail(f"photo turn: kind={kind}, but no facts block and no text")
        return
    _pass(f"photo turn: kind={kind}, species={species}, "
          f"{len(facts)} facts, {len(text)} chars")


def check_species(web_url: str | None, name: str) -> None:
    if not web_url:
        _fail("--species needs --web-url http://127.0.0.1:8095")
        return
    message = _post_chat(web_url, {"text": name})
    if message is None:
        return
    kind = message.get("kind")
    species = message.get("species")
    facts = message.get("facts") or {}
    text = (message.get("text") or "").strip()
    if kind in ("identified", "no_facts") and not species:
        _fail(f"species turn {name!r}: kind={kind} but no species")
        return
    if not text and not facts:
        _fail(f"species turn {name!r}: no facts block and no text")
        return
    _pass(f"species turn {name!r}: kind={kind}, species={species}, "
          f"{len(facts)} facts, {len(text)} chars")


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify an AUGURY clone end to end.")
    ap.add_argument("--offline", action="store_true",
                    help="local checks only (the default when --web-url is absent)")
    ap.add_argument("--web-url", default=None,
                    help="web service root, e.g. http://127.0.0.1:8095")
    ap.add_argument("--base-url", default=None,
                    help="narrator root, e.g. http://127.0.0.1:8091")
    ap.add_argument("--photo", default=None, help="image for a full end-to-end turn")
    ap.add_argument("--species", default=None,
                    help="species name for a text end-to-end turn")
    args = ap.parse_args()

    mode = args.web_url or "offline"
    print(f"AUGURY selfcheck ({mode})")

    check_python()
    check_imports()
    pid = check_index()
    check_species_db()
    check_registries(pid)
    check_narrator(args.base_url)
    if args.web_url:
        check_web(args.web_url)
    if args.photo:
        check_photo(args.web_url, Path(args.photo))
    if args.species:
        check_species(args.web_url, args.species)

    print(f"\n{_passed} passed, {_failed} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
