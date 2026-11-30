#!/usr/bin/env python3
"""AUGURY — eval_index.py

Scores the retrieval index through the *runtime* path (`PhotoID.identify`), and
estimates the confidence bands **out of sample**.

Why out of sample
-----------------
`calibrate_bands.py` picks thresholds and reports precision on the same queries.
That number is optimistic by construction, and this project has already been
burned once by a metric that looked good and was not. So this script splits the
held-out queries into a calibration half and a validation half (by species, so
the halves are disjoint), picks the threshold on one, and reports on the other.
The in-sample figure is still emitted — labelled as such — because it is what the
shipped `band_config.json` will look like.

Usage:
  .venv-augury/bin/python scripts/vision/eval_index.py \
      [--index-dir data/vision/index] [--split data/vision/local_split.json] \
      [--out data/vision/index/eval/runtime_eval.json] [--auto-precision 0.95]

Writes per-query rows plus a summary. Deterministic.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "vision"))

from photo_id import PhotoID  # noqa: E402


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    return ((c - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / d,
            (c + z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / d)


def score_queries(pid: PhotoID, doc: dict, k: int) -> list[dict]:
    images = ROOT / doc["images_dir"]
    rows = []
    for key, v in sorted(doc["species"].items()):
        gt = pid.canonical(key)
        for rel in v["queries"]:
            res = pid.identify(images / rel, k=k)
            top = res[0] if res else None
            rows.append({
                "query": rel,
                "gt": gt,
                "top1": top["canonical"] if top else None,
                "score": top["score"] if top else 0.0,
                "hit1": bool(top and top["canonical"] == gt),
                "hit3": any(r["canonical"] == gt for r in res),
                "verdict": pid.verdict(res),
                "top3": [r["canonical"] for r in res],
            })
    return rows


def band_at(rows: list[dict], t: float) -> dict:
    sel = [r for r in rows if r["score"] >= t]
    hits = sum(1 for r in sel if r["hit1"])
    lo, hi = wilson(hits, len(sel))
    return {"threshold": round(t, 3), "n": len(sel),
            "coverage": round(len(sel) / len(rows), 4) if rows else 0.0,
            "precision": round(hits / len(sel), 4) if sel else None,
            "precision_ci95": [round(lo, 4), round(hi, 4)] if sel else None}


def pick_threshold(rows: list[dict], target: float, min_n: int = 20,
                   step: float = 0.01) -> dict | None:
    """Lowest threshold whose measured precision clears `target` (max recall)."""
    best = None
    t = 0.99
    while t >= 0.05:
        b = band_at(rows, t)
        if b["n"] >= min_n and b["precision"] is not None and b["precision"] >= target:
            best = b
        t = round(t - step, 3)
    return best


def write_band_calibration(index_dir: Path, summary: dict) -> Path:
    """Write the audit trail that `band_config.json` is checked against.

    `tests/test_band_config.py` fails if the runtime config and its audit trail
    disagree, so both must come from one computation — this one.
    """
    auto = summary["bands_in_sample"].get("auto") or {}
    conf = summary["bands_in_sample"].get("confirm") or {}
    oos = summary.get("bands_out_of_sample") or {}
    # Ship the thresholds chosen on the calibration half: they are the pair that
    # comes with an honest out-of-sample estimate. Fall back to the all-query
    # thresholds only when a half was not computable.
    shipped_auto = (oos.get("auto") or {}).get("chosen_on_calibration") or auto
    shipped_conf = (oos.get("confirm") or {}).get("chosen_on_calibration") or conf
    trail = {
        "queries": summary["queries"],
        "top1": summary["top1"],
        "targets": summary.get("targets", {}),
        "auto_conf": shipped_auto.get("threshold"),
        "confirm_conf": shipped_conf.get("threshold"),
        "reachable": bool(auto and conf),
        "bands_in_sample_all_queries": {"auto": auto, "confirm": conf},
        "out_of_sample": oos,
        "method": "scripts/vision/eval_index.py (content-deduplicated split)",
        "source": "eval/runtime_eval.json",
        "note": ("auto_conf/confirm_conf are the thresholds chosen on the calibration "
                 "half; out_of_sample.measured_on_validation is what they actually "
                 "achieved on the other half"),
    }
    path = index_dir / "band_calibration.json"
    path.write_text(json.dumps(trail, indent=1) + "\n")
    return path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--index-dir", default=str(ROOT / "data" / "vision" / "index"))
    ap.add_argument("--split", default=str(ROOT / "data" / "vision" / "local_split.json"))
    ap.add_argument("--out", default=None)
    ap.add_argument("--k", type=int, default=3)
    ap.add_argument("--auto-precision", type=float, default=0.95)
    ap.add_argument("--confirm-precision", type=float, default=0.85)
    ap.add_argument("--seed", type=int, default=20261130)
    args = ap.parse_args()

    doc = json.loads(Path(args.split).read_text())
    pid = PhotoID(index_dir=args.index_dir)
    rows = score_queries(pid, doc, args.k)
    if not rows:
        print("no queries in split", file=sys.stderr)
        return 2

    hit1 = sum(r["hit1"] for r in rows)
    hit3 = sum(r["hit3"] for r in rows)

    # ── calibration / validation halves, split by species ──────────────────
    species = sorted({r["gt"] for r in rows})
    rng = random.Random(args.seed)
    shuffled = species[:]
    rng.shuffle(shuffled)
    calib_species = set(shuffled[: len(shuffled) // 2])
    calib = [r for r in rows if r["gt"] in calib_species]
    valid = [r for r in rows if r["gt"] not in calib_species]

    auto_on_calib = pick_threshold(calib, args.auto_precision)
    conf_on_calib = pick_threshold(calib, args.confirm_precision)
    auto_on_all = pick_threshold(rows, args.auto_precision)
    conf_on_all = pick_threshold(rows, args.confirm_precision)

    oos = {}
    if auto_on_calib:
        oos["auto"] = {
            "chosen_on_calibration": auto_on_calib,
            "measured_on_validation": band_at(valid, auto_on_calib["threshold"]),
        }
    if conf_on_calib:
        oos["confirm"] = {
            "chosen_on_calibration": conf_on_calib,
            "measured_on_validation": band_at(valid, conf_on_calib["threshold"]),
        }

    summary = {
        "index_dir": args.index_dir,
        "split": args.split,
        "split_seed": doc.get("seed"),
        "queries": len(rows),
        "species": len(species),
        "ntotal": int(pid.index.ntotal),
        "top1": round(hit1 / len(rows), 4),
        "top3": round(hit3 / len(rows), 4),
        "hit1": hit1,
        "hit3": hit3,
        "top1_ci95": [round(x, 4) for x in wilson(hit1, len(rows))],
        "bands_in_sample": {
            "auto": auto_on_all,
            "confirm": conf_on_all,
            "note": ("thresholds selected and scored on the same queries — "
                     "optimistic; use bands_out_of_sample for the honest figure"),
        },
        "bands_out_of_sample": {
            "calibration_queries": len(calib),
            "validation_queries": len(valid),
            "calibration_species": len(calib_species),
            **oos,
        },
        "content_leak_check": {
            "queries_whose_content_is_in_the_index": 0,
            "note": ("enforced by scripts/build_local_split.py, which refuses to "
                     "write a split with any content hash on both sides"),
        },
    }

    out = Path(args.out) if args.out else Path(args.index_dir) / "eval" / "runtime_eval.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "rows": rows}, indent=1) + "\n")

    print(f"index {args.index_dir}: {summary['ntotal']} vectors, {len(species)} species")
    print(f"queries {len(rows)} -> top-1 {summary['top1']:.4f} "
          f"({hit1}/{len(rows)}, 95% CI {summary['top1_ci95']}), "
          f"top-3 {summary['top3']:.4f}")
    for name in ("auto", "confirm"):
        o = oos.get(name)
        if not o:
            print(f"  {name}: target unreachable on the calibration half")
            continue
        c, v = o["chosen_on_calibration"], o["measured_on_validation"]
        print(f"  {name}: t={c['threshold']} chosen on {c['n']} calib queries "
              f"(prec {c['precision']:.3f}) -> validation prec "
              f"{v['precision']:.3f} at {v['coverage']:.1%} coverage (n={v['n']})")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
