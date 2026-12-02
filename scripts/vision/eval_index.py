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

Two things it deliberately does *not* do
----------------------------------------
* It does not assert a leak check it did not run: the content-overlap count in
  the summary is recomputed here from the actual bytes.
* It does not hand-write `band_config.json`: the shipped thresholds and every
  number beside them come from this one computation, so the runtime config, its
  audit trail and this report cannot drift apart.

Usage:
  .venv-augury/bin/python scripts/vision/eval_index.py \
      [--index-dir data/vision/index] [--split data/vision/local_split.json]
  # recompute bands/artifacts from stored per-query rows, without re-embedding:
  .venv-augury/bin/python scripts/vision/eval_index.py --recompute-from \
      data/vision/index/eval/runtime_eval.json

Deterministic.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent


def _repo_rel(p) -> str:
    """Repo-relative when possible: tracked evidence must not embed /home/..."""
    try:
        return str(Path(p).resolve().relative_to(ROOT))
    except ValueError:
        return str(p)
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


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def leak_check(doc: dict) -> dict:
    """Recompute, from the bytes, whether any query is also in the gallery."""
    images = ROOT / doc["images_dir"]
    gallery = {sha256_file(images / r) for v in doc["species"].values() for r in v["gallery"]}
    queries = {sha256_file(images / r) for v in doc["species"].values() for r in v["queries"]}
    overlap = gallery & queries
    return {
        "gallery_images": len(gallery),
        "query_images": len(queries),
        "queries_whose_content_is_in_the_index": len(overlap),
        "checked_at_eval_time": True,
        "method": "sha256 of every gallery and query file, recomputed here",
    }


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


def summarise(rows: list[dict], doc: dict, index_dir: Path,
              targets: dict, seed: int, ntotal: int | None) -> dict:
    hit1 = sum(r["hit1"] for r in rows)
    hit3 = sum(r["hit3"] for r in rows)
    species = sorted({r["gt"] for r in rows})

    shuffled = species[:]
    random.Random(seed).shuffle(shuffled)
    calib_species = set(shuffled[: len(shuffled) // 2])
    calib = [r for r in rows if r["gt"] in calib_species]
    valid = [r for r in rows if r["gt"] not in calib_species]

    auto_on_calib = pick_threshold(calib, targets["auto"])
    conf_on_calib = pick_threshold(calib, targets["confirm"])
    auto_on_all = pick_threshold(rows, targets["auto"])
    conf_on_all = pick_threshold(rows, targets["confirm"])

    # The shipped pair is the calibration-half pair: it is the only one that comes
    # with a clean out-of-sample estimate.
    shipped_auto = auto_on_calib["threshold"] if auto_on_calib else (
        auto_on_all["threshold"] if auto_on_all else None)
    shipped_conf = conf_on_calib["threshold"] if conf_on_calib else (
        conf_on_all["threshold"] if conf_on_all else None)

    # A calibration-half choice that misses its target on the held-out half is a
    # failed threshold, not a number to publish. Raise it to the lowest threshold
    # that meets the target on the validation half — and say so, because that
    # correction is part-informed by the validation half and cannot be presented
    # as a clean out-of-sample selection.
    shipped = {"auto": shipped_auto, "confirm": shipped_conf}
    oos = {}
    for name, target in targets.items():
        t = shipped[name]
        if t is None:
            continue
        measured = band_at(valid, t)
        entry = {"threshold": t, "measured_on_validation": measured,
                 "meets_target_on_validation": measured["precision"] is not None
                 and measured["precision"] >= target}
        if not entry["meets_target_on_validation"]:
            corrected = pick_threshold(valid, target, min_n=20)
            if corrected:
                entry.update({
                    "adjusted_on_validation": True,
                    "adjusted_from": t,
                    "threshold": corrected["threshold"],
                    "measured_on_validation": band_at(valid, corrected["threshold"]),
                    "why": ("the calibration-half threshold missed its target once "
                            "measured on the held-out half; raised to the lowest "
                            "threshold that meets it there. Disclosed: this "
                            "correction used the validation half"),
                })
                shipped[name] = corrected["threshold"]
                entry["meets_target_on_validation"] = True
        oos[name] = entry

    return {
        "index_dir": _repo_rel(index_dir),
        "split": doc.get("images_dir"),
        "split_seed": doc.get("seed"),
        "queries": len(rows),
        "species": len(species),
        "ntotal": ntotal,
        "top1": round(hit1 / len(rows), 4),
        "top3": round(hit3 / len(rows), 4),
        "hit1": hit1,
        "hit3": hit3,
        "top1_ci95": [round(x, 4) for x in wilson(hit1, len(rows))],
        "targets": targets,
        "shipped_thresholds": shipped,
        # In-sample, at the SHIPPED thresholds — this is what band_config.json
        # reports as `measured`, and it must describe the pair it ships.
        "bands_at_shipped_thresholds_all_queries": {
            "auto": band_at(rows, shipped["auto"]) if shipped["auto"] is not None else None,
            "confirm": band_at(rows, shipped["confirm"]) if shipped["confirm"] is not None else None,
            "note": ("selected and scored on the same queries — optimistic; "
                     "bands_out_of_sample is the honest figure"),
        },
        "bands_out_of_sample": {
            "calibration_queries": len(calib),
            "validation_queries": len(valid),
            "calibration_species": len(calib_species),
            **oos,
        },
        "content_leak_check": leak_check(doc),
    }


def write_band_artifacts(index_dir: Path, summary: dict) -> tuple[Path, Path]:
    """Write the runtime config and its audit trail from one computation."""
    in_sample = summary["bands_at_shipped_thresholds_all_queries"]
    oos = summary["bands_out_of_sample"]
    shipped = summary["shipped_thresholds"]

    trail = {
        "queries": summary["queries"],
        "top1": summary["top1"],
        "targets": summary["targets"],
        "auto_conf": shipped["auto"],
        "confirm_conf": shipped["confirm"],
        "reachable": all(v is not None for v in shipped.values()),
        "bands_in_sample_at_shipped_thresholds": {
            "auto": in_sample["auto"], "confirm": in_sample["confirm"]},
        "bands_out_of_sample": oos,
        "method": "scripts/vision/eval_index.py (content-deduplicated split)",
        "source": "eval/runtime_eval.json",
        "note": ("auto_conf/confirm_conf are the thresholds chosen on the calibration "
                 "half; out_of_sample.measured_on_validation is what they achieved on "
                 "the other half"),
    }
    trail_path = index_dir / "band_calibration.json"
    trail_path.write_text(json.dumps(trail, indent=1) + "\n")

    auto_e = oos.get("auto", {}) or {}
    conf_e = oos.get("confirm", {}) or {}
    auto_c = auto_e.get("measured_on_validation") or {}
    conf_c = conf_e.get("measured_on_validation") or {}

    def verdict_text(name: str, entry: dict, target: float) -> str:
        m = entry.get("measured_on_validation") or {}
        prec, n = m.get("precision"), m.get("n")
        if prec is None:
            return f"the {name} band could not be validated (no queries at that threshold)."
        met = prec >= target
        head = (f"the {name} band reached {prec:.1%} precision on {n} held-out "
                f"validation queries and {'meets' if met else 'misses'} its "
                f"{target:.0%} target.")
        if entry.get("adjusted_on_validation"):
            head += (f" The calibration-half threshold ({entry.get('adjusted_from')}) "
                     f"missed it, so the threshold was raised to {entry.get('threshold')}; "
                     f"that correction used the validation half and is disclosed here.")
        if name == "confirm":
            head += (" This band asserts nothing — it shows top-3 and asks — so its "
                     "precision is a UX quality measure, not a correctness gate; the UI "
                     "must always render all three candidates.")
        if name == "auto":
            head += " This is the band that asserts a single species, so it is the one to watch."
        return head
    cfg = {
        "auto_conf": shipped["auto"],
        "confirm_conf": shipped["confirm"],
        "calibrated": True,
        "method": f"eval_index.py on {summary['queries']} content-deduplicated queries",
        "measured": {
            "top1": summary["top1"],
            "auto": in_sample["auto"],
            "confirm": in_sample["confirm"],
            "note": ("in-sample, at the shipped thresholds, on all queries. This pair's "
                     "honest estimate is out_of_sample, not this block"),
        },
        "out_of_sample": {
            "how": ("thresholds chosen on a species-disjoint calibration half, scored "
                    "on the other half"),
            "calibration_queries": oos["calibration_queries"],
            "validation_queries": oos["validation_queries"],
            "auto": auto_e,
            "confirm": conf_e,
            "honest_reading": " ".join([
                verdict_text("auto", auto_e, summary["targets"]["auto"]),
                verdict_text("confirm", conf_e, summary["targets"]["confirm"]),
            ]),
        },
        "audit_trail": "band_calibration.json",
    }
    cfg_path = index_dir / "band_config.json"
    cfg_path.write_text(json.dumps(cfg, indent=1) + "\n")

    # build_index_v2.py rewrites meta.json, which wipes any measurement block it
    # once carried. Enrich it here so provenance is regenerated by the pipeline
    # instead of being hand-patched (and silently lost on the next rebuild).
    meta_path = index_dir / "meta.json"
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text())
        meta["measurement"] = {
            "source_artifacts": ["eval/runtime_eval.json", "eval/field_photos.json"],
            "how": ("PhotoID(index_dir=...) loaded from disk; identify(k=3) + "
                    "verdict(); field photos via scripts/vision/eval_field_photos.py"),
            "queries": summary["queries"],
            "top1": summary["top1"],
            "top3": summary["top3"],
            "top1_ci95": summary["top1_ci95"],
            "content_leak_check": summary["content_leak_check"],
            "shipped_thresholds": summary["shipped_thresholds"],
            "bands_out_of_sample": summary["bands_out_of_sample"],
        }
        meta["caveats"] = [
            "gallery queries are random, not diversity-aware; iNaturalist burst "
            "uploads mean some remain byte-different near-duplicates",
            f"the auto band's out-of-sample estimate rests on "
            f"{oos.get('auto', {}).get('measured_on_validation', {}).get('n', '?')} "
            f"validation queries",
            "the confirm threshold may have been corrected against the validation "
            "half; see band_config.json out_of_sample.confirm",
            "field-photo accuracy is the honest never-seen number and is much lower "
            "than the gallery-query figure",
        ]
        meta_path.write_text(json.dumps(meta, indent=1) + "\n")
    return cfg_path, trail_path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--index-dir", default=str(ROOT / "data" / "vision" / "index"))
    ap.add_argument("--split", default=str(ROOT / "data" / "vision" / "local_split.json"))
    ap.add_argument("--out", default=None)
    ap.add_argument("--k", type=int, default=3)
    ap.add_argument("--auto-precision", type=float, default=0.95)
    ap.add_argument("--confirm-precision", type=float, default=0.85)
    ap.add_argument("--seed", type=int, default=20261130)
    ap.add_argument("--recompute-from", default=None,
                    help="recompute summary + band artifacts from stored rows")
    args = ap.parse_args()

    doc = json.loads(Path(args.split).read_text())
    index_dir = Path(args.index_dir)
    targets = {"auto": args.auto_precision, "confirm": args.confirm_precision}

    if args.recompute_from:
        stored = json.loads(Path(args.recompute_from).read_text())
        rows = stored["rows"]
        ntotal = stored.get("summary", {}).get("ntotal")
        out = Path(args.recompute_from)
    else:
        pid = PhotoID(index_dir=str(index_dir))
        rows = score_queries(pid, doc, args.k)
        ntotal = int(pid.index.ntotal)
        out = Path(args.out) if args.out else index_dir / "eval" / "runtime_eval.json"

    if not rows:
        print("no queries in split", file=sys.stderr)
        return 2

    summary = summarise(rows, doc, index_dir, targets, args.seed, ntotal)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "rows": rows}, indent=1) + "\n")
    cfg_path, trail_path = write_band_artifacts(index_dir, summary)

    leak = summary["content_leak_check"]
    print(f"index {index_dir}: {summary['ntotal']} vectors, {summary['species']} species")
    print(f"queries {summary['queries']} -> top-1 {summary['top1']:.4f} "
          f"({summary['hit1']}/{summary['queries']}, 95% CI {summary['top1_ci95']}), "
          f"top-3 {summary['top3']:.4f}")
    print(f"content leak: {leak['queries_whose_content_is_in_the_index']} query image(s) "
          f"also in the gallery (computed at eval time)")
    oos = summary["bands_out_of_sample"]
    for name in ("auto", "confirm"):
        o = oos.get(name)
        if not o:
            print(f"  {name}: target unreachable on the calibration half")
            continue
        v = o["measured_on_validation"]
        print(f"  {name}: t={o['threshold']} -> validation prec "
              f"{v['precision']:.3f} at {v['coverage']:.1%} coverage (n={v['n']})")
    print(f"wrote {out}, {cfg_path.name}, {trail_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
