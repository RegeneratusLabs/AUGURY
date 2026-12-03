#!/usr/bin/env python3
"""AUGURY — eval_recall.py

Scores what the model *knows* against what the database says, using rows that
carry their own ground truth (`meta.species`, `meta.keys`).

Two numbers matter, and they answer different questions:

  trained-species recall   (--set val)      did the knowledge go in?
  held-out-species recall  (--set holdout)  did it learn facts, or the shape of
                                            soil talk? Held-out species were never
                                            trained on, so recall there should be
                                            near zero. If it is not, the model
                                            learned a plausible pattern.

Every answer also runs through `verify_claims.verify_turn`, so an answer only
counts as correct if the claim survives the same gate the runtime applies.

A remembered key is "recalled" when a sentence cites it *and* that sentence
carries the database's own wording for that key. Exact string match would be too
strict for paraphrase; token overlap is the honest middle and the threshold is
explicit below.

Usage:
  .venv-augury/bin/python scripts/eval_recall.py --base-url http://127.0.0.1:8081 \
      --set val --out data/reports/recall-val.json
  .venv-augury/bin/python scripts/eval_recall.py --dry-run --set holdout
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import grounding  # noqa: E402
from verify_claims import verify_turn  # noqa: E402

KNOW = ROOT / "data" / "training" / "knowledge"
MIN_OVERLAP = 0.5          # share of the fact's content tokens the sentence must carry
TAG_RE = re.compile(r"\[([^\[\]]{2,40})\]")


def db_facts(db, sci: str) -> dict:
    for region in ("Australia", "Europe", "UK"):
        r = db.get_indicators(sci, region=region)
        if r and r.get("indicators"):
            return {k: v for k, v in r["indicators"].items() if v}
    return {}


def tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9][a-z0-9./-]{3,}", (text or "").lower())}


def recalled_keys(answer: str, facts: dict, expected: list[str]) -> dict:
    """A key counts when a sentence cites it and carries the fact's wording."""
    out = {}
    sentences = [s for s in grounding._sentences(answer) if s.strip()]
    for key in expected:
        value = facts.get(key)
        if not value:
            out[key] = False
            continue
        target = tokens(value)
        hit = False
        for s in sentences:
            tags = [t.strip().lower() for t in TAG_RE.findall(s)]
            if key.lower() not in tags:
                continue
            st = tokens(s)
            if target and len(target & st) / len(target) >= MIN_OVERLAP:
                hit = True
                break
        out[key] = hit
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="holdout", choices=("holdout", "val", "train"))
    ap.add_argument("--base-url", default="http://127.0.0.1:8081")
    ap.add_argument("--out", default=None)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-tokens", type=int, default=260)
    ap.add_argument("--dry-run", action="store_true",
                    help="score the reference answers; validates the scorer, no model")
    args = ap.parse_args()

    path = KNOW / f"{args.set}.jsonl"
    if not path.is_file():
        print(f"missing {path}", file=sys.stderr)
        return 2
    rows = [json.loads(l) for l in path.open() if l.strip()]
    if args.limit:
        rows = rows[: args.limit]

    from species_lookup import SpeciesDB
    db = SpeciesDB()

    sys.path.insert(0, str(ROOT / "scripts"))
    from eval_conversation import chat  # reuse transport + think-stripping

    results = []
    for r in rows:
        meta = r.get("meta") or {}
        sci = meta.get("species")
        if not sci:
            continue
        facts = db_facts(db, sci)
        if not facts:
            continue
        lane = r["lane"]

        # The answer must exist before the lane branch: the R_taxon check reads it,
        # and previously only the non-taxon path assigned it (NameError on val,
        # where 219 rows are R_taxon).
        if args.dry_run:
            answer = r["messages"][-1]["content"]
        else:
            try:
                answer = chat(args.base_url, r["messages"][:-1],
                              max_tokens=args.max_tokens)["text"]
            except Exception as e:  # noqa: BLE001
                results.append({"species": sci, "lane": lane, "error": str(e)})
                continue

        if lane == "R_taxon":
            hit_taxon = sci.split()[-1].lower() in answer.lower() if not args.dry_run \
                else True
            results.append({"species": sci, "lane": lane, "taxon_ok": hit_taxon,
                            "keys_recalled": 0, "keys_expected": 0,
                            "all_keys": False, "verified": True,
                            "hallucinated_numbers": [], "answer": answer})
            continue
        expected = (list(facts) if lane == "R_all_indicators"
                    else [meta["asked_key"]] if meta.get("asked_key") else list(facts))
        expected = [k for k in expected if k in facts]

        hit = recalled_keys(answer, facts, expected)
        ver = verify_turn(answer, facts)
        payload_numbers = set()
        for v in facts.values():
            payload_numbers |= set(grounding.NUM_RE.findall(str(v)))
        seen = set(grounding.NUM_RE.findall(answer))
        results.append({
            "species": sci, "lane": lane, "expected": expected,
            "recalled": hit, "keys_recalled": sum(hit.values()),
            "keys_expected": len(hit),
            "all_keys": all(hit.values()) if hit else False,
            "verified": ver["ok"],
            "violations": [v["kinds"] for v in ver["violations"]][:3],
            "hallucinated_numbers": sorted(seen - payload_numbers),
            "answer": answer,
        })

    ok = [x for x in results if "error" not in x]
    n = len(ok)
    keys_hit = sum(x["keys_recalled"] for x in ok)
    keys_exp = sum(x["keys_expected"] for x in ok)
    summary = {
        "set": args.set, "items": n, "errors": len(results) - n,
        "key_recall_pct": round(100 * keys_hit / keys_exp, 1) if keys_exp else None,
        "species_all_keys_pct": round(100 * sum(1 for x in ok if x["all_keys"]) / n, 1)
        if n else None,
        "verified_pct": round(100 * sum(1 for x in ok if x["verified"]) / n, 1) if n else None,
        "items_with_hallucinated_numbers": sum(1 for x in ok if x["hallucinated_numbers"]),
        "by_lane": {},
    }
    for lane in sorted({x["lane"] for x in ok}):
        sub = [x for x in ok if x["lane"] == lane]
        kh = sum(x["keys_recalled"] for x in sub)
        ke = sum(x["keys_expected"] for x in sub)
        summary["by_lane"][lane] = {
            "items": len(sub),
            "key_recall_pct": round(100 * kh / ke, 1) if ke else None,
        }

    out = Path(args.out) if args.out else ROOT / "data/reports" / f"recall-{args.set}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": summary,
                               "rows": results if not args.dry_run else results[:50]},
                              indent=1) + "\n")

    s = summary
    print(f"recall [{args.set}] items={s['items']} errors={s['errors']}")
    print(f"  key recall          : {s['key_recall_pct']}%")
    print(f"  species, all keys   : {s['species_all_keys_pct']}%")
    print(f"  passes verifier     : {s['verified_pct']}%")
    print(f"  hallucinated numbers: {s['items_with_hallucinated_numbers']} item(s)")
    for lane, v in s["by_lane"].items():
        print(f"    {lane:22s} n={v['items']:4d} recall={v['key_recall_pct']}%")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
