#!/usr/bin/env python3
"""AUGURY — eval_field_photos.py

Runs the third-party field photographs through the real retrieval path.

Why this exists
---------------
The field set is the only honest test the project has: 30 photographs scraped
from outside the gallery (20 target species + 10 deliberately non-target
"controls"), never in any split. Its result has been quoted in the plan and in
`index/meta.json`, but until now no tracked code reproduced it and no per-photo
row was committed — a number nobody could re-run.

Two things this measures that the query-set eval cannot
------------------------------------------------------
* Behaviour on photographs a real user would take: the gallery queries are
  iNaturalist photos of the same distribution, the field set is not.
* What happens to a photograph of something that is not a weed. The system has
  no weed/not-weed gate, so a *library* species photographed by accident is
  identified confidently and gets a soil reading. That is a product gap, and this
  script separates it from a retrieval miss rather than lumping them together.

Usage:
  .venv-augury/bin/python scripts/vision/eval_field_photos.py \
      [--index-dir data/vision/index] [--out data/vision/index/eval/field_photos.json]

Writes per-photo rows plus a summary. Deterministic.
"""
from __future__ import annotations

import argparse
import json
import sys
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent


def _repo_rel(p) -> str:
    """Repo-relative when possible: tracked evidence must not embed /home/..."""
    try:
        return str(Path(p).resolve().relative_to(ROOT))
    except ValueError:
        return str(p)
sys.path.insert(0, str(ROOT / "scripts" / "vision"))

from PIL import Image  # noqa: E402

from photo_id import PhotoID  # noqa: E402

# Some of these photographs are large (one is ~100 MP); PIL's bomb guard is aimed
# at hostile input, not at a known local test set.
Image.MAX_IMAGE_PIXELS = None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--index-dir", default=str(ROOT / "data" / "vision" / "index"))
    ap.add_argument("--corpus", default=str(ROOT / "data" / "thirdparty" / "corpus.json"))
    ap.add_argument("--out", default=None)
    ap.add_argument("--k", type=int, default=3)
    args = ap.parse_args()

    corpus = json.loads(Path(args.corpus).read_text())
    pid = PhotoID(index_dir=args.index_dir)
    library = set(pid.known)

    rows = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for c in corpus:
            path = ROOT / c["photo"]
            if not path.is_file():
                continue
            res = pid.identify(path, k=args.k)
            top = res[0] if res else None
            gt = pid.canonical(c["key"])
            control = bool(c.get("is_control"))
            predicted = top["canonical"] if top else None
            rows.append({
                "key": c["key"],
                "is_control": control,
                "photo": c["photo"],
                "sha256": c.get("sha256"),
                "gt": gt,
                "top1": predicted,
                "score": round(top["score"], 6) if top else 0.0,
                "top3": [r["canonical"] for r in res],
                "verdict": pid.verdict(res),
                "hit1": bool(top and predicted == gt),
                "hit3": any(r["canonical"] == gt for r in res),
                # A control accepted as a species the library actually contains is
                # a control-set error (the product has no weed gate), not a
                # retrieval error. Keep the two distinguishable.
                "accepted_is_library_species": bool(control and predicted in library),
            })

    pos = [r for r in rows if not r["is_control"]]
    ctl = [r for r in rows if r["is_control"]]
    false_accepts = [r for r in ctl if r["verdict"] != "unknown"]

    def dist(rs):
        out: dict[str, int] = {}
        for r in rs:
            out[r["verdict"]] = out.get(r["verdict"], 0) + 1
        return out

    summary = {
        "index_dir": _repo_rel(args.index_dir),
        "index_vectors": int(pid.index.ntotal),
        "photos": len(rows),
        "positive": {
            "n": len(pos),
            "top1": sum(r["hit1"] for r in pos),
            "top3": sum(r["hit3"] for r in pos),
            "verdicts": dist(pos),
        },
        "control": {
            "n": len(ctl),
            "refused": sum(1 for r in ctl if r["verdict"] == "unknown"),
            "verdicts": dist(ctl),
            "false_accepts": [
                {"key": r["key"], "accepted_as": r["top1"], "score": r["score"],
                 "verdict": r["verdict"],
                 "is_library_species": r["accepted_is_library_species"]}
                for r in false_accepts
            ],
        },
        "note": ("the field set is in no split and never in the gallery; a control "
                 "accepted as a library species is a control-set error and a product "
                 "gap (no weed/not-weed gate), not a retrieval error"),
    }

    out = Path(args.out) if args.out else Path(args.index_dir) / "eval" / "field_photos.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "rows": rows}, indent=1) + "\n")

    p, c = summary["positive"], summary["control"]
    print(f"field photos: {summary['photos']} ({p['n']} positive, {c['n']} control)")
    print(f"  positive top-1 {p['top1']}/{p['n']}, top-3 {p['top3']}/{p['n']}")
    print(f"  positive verdicts: {p['verdicts']}")
    print(f"  controls refused: {c['refused']}/{c['n']}  verdicts: {c['verdicts']}")
    for f in c["false_accepts"]:
        kind = "library species (control-set error)" if f["is_library_species"] \
            else "NOT a library species (retrieval error)"
        print(f"    {f['key']} -> {f['accepted_as']} {f['score']:.3f} "
              f"[{f['verdict']}] {kind}")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
