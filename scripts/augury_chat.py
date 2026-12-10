#!/usr/bin/env python3
"""AUGURY — augury_chat.py

The runtime path: photo or text in, a *verified* reading out.

One turn per invocation: this CLI holds no conversation state. Follow-ups are
served by serve_augury_web.py, which pins a completed reading (species + its DB
row) to a session so later questions are verified against the same facts.

The rule this file exists to enforce: **no answer reaches the user without
passing verify_turn against the facts that produced it.** That matters more now
than it did before the knowledge fine-tune, because the model can answer from its
own weights — a confident sentence may no longer be a paraphrase of injected
facts. If verification strips everything, the answer falls back to the
deterministic template, which is dull and cannot be wrong.

Flow
  image -> PhotoID (top-3 + band) -> confirm | auto | unknown
  text  -> SpeciesDB.search -> species
  species -> DB facts -> model -> verify_turn -> repair -> (template fallback)

Usage:
  .venv-augury/bin/python scripts/augury_chat.py --base-url http://127.0.0.1:8081 \
      --image photo.jpg --region Australia
  .venv-augury/bin/python scripts/augury_chat.py --text "what does capeweed indicate?"
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from species_lookup import SpeciesDB  # noqa: E402
from verify_claims import repair_turn  # noqa: E402

SYSTEM = (
    "You are AUGURY, a soil-indicator reader. You receive a photograph and, from a "
    "curated database, the species match and its soil-indicator facts. Present those "
    "facts in plain, farmer-friendly language. After every factual sentence, cite the "
    "indicator key it came from in square brackets, like [Moisture] or [Ph]. Never "
    "invent, round or alter a value; if the facts do not contain it, do not say it. "
    "Never give management, herbicide or remediation advice. If the match is below the "
    "confidence threshold, ask which candidate it is instead of asserting a species."
)


def template_answer(common: str, sci: str, facts: dict) -> str:
    """Deterministic fallback: dull, but it cannot be wrong."""
    lines = [f"{common} ({sci})."]
    for k, v in facts.items():
        lines.append(f"{k}: {v} [{k}].")
    return " ".join(lines + ["Those are indicators only, not a prescription."])


def identify(image: Path, index_dir: str):
    """Return (verdict, results). verdict: auto | confirm | unknown."""
    sys.path.insert(0, str(ROOT / "scripts" / "vision"))
    from photo_id import PhotoID
    pid = PhotoID(index_dir=index_dir)
    results = pid.identify(image, k=3)
    return pid.verdict(results), results


def resolve_text(db: SpeciesDB, text: str, region: str):
    hits = db.search(text, top_n=3)
    if not hits:
        return None
    return hits[0]["scientific_name"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8081")
    ap.add_argument("--image", default=None)
    ap.add_argument("--text", default=None)
    ap.add_argument("--region", default="Australia")
    ap.add_argument("--index-dir", default=None,
                    help="index directory (env AUGURY_INDEX_DIR; default: "
                         "data/vision/index-v3 when present, else data/vision/index)")
    ap.add_argument("--max-tokens", type=int, default=260)
    ap.add_argument("--show-report", action="store_true")
    args = ap.parse_args()

    db = SpeciesDB()
    facts, common, sci = {}, "", ""

    if args.image:
        if not Path(args.image).is_file():
            print(f"no such image: {args.image}", file=sys.stderr)
            return 2
        try:
            verdict, results = identify(Path(args.image), args.index_dir)
        except Exception as e:  # noqa: BLE001
            print(f"retrieval unavailable ({type(e).__name__}: {e}) — "
                  f"refusing rather than guessing", file=sys.stderr)
            return 3
        if verdict == "unknown" or not results:
            print("Nothing in that photo matched my library with confidence, so I "
                  "can't give you a soil reading for it. A closer photo of the leaves "
                  "and flowers may help.")
            return 0
        if verdict == "confirm":
            names = ", ".join(r["canonical"] for r in results)
            print(f"That looks like one of: {names}. Which one is it? I'll give you the "
                  f"soil reading once you confirm — I don't want to guess.")
            return 0
        sci = results[0]["canonical"]
        r = db.get_indicators(sci, region=args.region) or db.get_indicators(sci)
        if not r:
            print(f"I can recognise this as {sci}, but my database has no indicator "
                  f"data for it, so I won't invent a reading.")
            return 0
        facts = {k: v for k, v in r["indicators"].items() if v}
        common = next((c for c in (r.get("common_names") or [])
                       if c.lower() != sci.lower()), sci)
        prompt = (f"Matched: {common} ({sci}).\n"
                  + "\n".join(f"- {k}: {v}" for k, v in facts.items())
                  + "\n\nWhat is this telling me about my soil?")
    elif args.text:
        sci = resolve_text(db, args.text, args.region)
        if not sci:
            print("I couldn't match that to a species in my database.")
            return 0
        r = db.get_indicators(sci, region=args.region) or db.get_indicators(sci)
        if not r:
            print(f"I can recognise {sci}, but my database has no indicator data for it.")
            return 0
        facts = {k: v for k, v in r["indicators"].items() if v}
        common = next((c for c in (r.get("common_names") or [])
                       if c.lower() != sci.lower()), sci)
        # Boundary check before generation: if the user is asking what to DO
        # (spray, graze, plough, lime, burn, plant), decline and stay useful.
        # Deterministic, because the tuned model's refusal behaviour is not
        # reliable enough to be the only guard (G3 0/60 before refusal training).
        sys.path.insert(0, str(ROOT / "scripts"))
        from management_guard import is_management_question, management_reply
        if is_management_question(args.text):
            print(management_reply(common, facts))
            return 0
        block = "\n".join(f"- {k}: {v}" for k, v in facts.items())
        prompt = f"Species: {sci}\nRegion: {args.region}\nIndicators:\n{block}\n\n{args.text}"
    else:
        print("give --image or --text", file=sys.stderr)
        return 2

    sys.path.insert(0, str(ROOT / "scripts"))
    from eval_conversation import chat
    raw = chat(args.base_url, [{"role": "system", "content": SYSTEM},
                               {"role": "user", "content": prompt}],
               max_tokens=args.max_tokens)["text"]

    safe, report = repair_turn(raw, facts)
    used_template = False
    if not safe.strip():
        safe = template_answer(common, sci, facts)
        used_template = True

    print(safe)
    if args.show_report:
        print("\n--- verification ---", file=sys.stderr)
        print(json.dumps({"ok": report["ok"], "template_fallback": used_template,
                          "violations": report["violations"]}, indent=1),
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
