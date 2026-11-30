#!/usr/bin/env python3
"""AUGURY — build_local_split.py

Builds the gallery/query split for the *re-pulled* image pool, with one rule that
the previous split missed: **a photograph is split as content, not as a path.**

Why that rule exists
--------------------
The pool files some photographs under more than one species directory, because
the puller used alias keys (`barley grass/` and `hordeum leporinum/` hold the
same 309,518-byte file; `plantago lanceolata/` and `ribwort plantain/` likewise).
A split drawn per directory therefore put the *same photograph* in the gallery
under one name and in the query set under the other. Those queries scored
top-1 at similarity 1.000 — they were matching themselves — and 30 of 374
"held-out" queries were in that state.

That is the same defect that produced this project's earlier 97.9% figure, which
was caught only after a leakage check. Here the check is built in: every image is
hashed, duplicates are collapsed to one representative, and the script refuses to
write a split in which any content hash appears on both sides.

Two smaller honesty rules
-------------------------
* A duplicate group whose copies disagree about the canonical species (a genus
  bucket merged into a species, e.g. `cirsium spp` → `cirsium vulgare` alongside
  `cirsium arvense`) is **quarantined**: excluded from the split entirely, so it
  is neither gallery nor query. The true label is unknown, and putting it in the
  gallery would hand the retriever an image whose label we do not trust.
* Queries are chosen per *canonical* species, so alias directories share one
  quota rather than each getting their own.

Output schema matches `au_split.json` and what `cache_embeddings.py` /
`build_index_v2.py` read:

    {"seed", "images_dir", "species": {key: {"gallery": [...], "queries": [...]}},
     "counts": {...}, "content": {"duplicate_groups": {...}, "quarantined": [...]}}

Paths are relative to `images_dir` and the dictionary key is always the directory
the file lives in, because the embedding cache is keyed by directory.

Usage:
  .venv-augury/bin/python scripts/build_local_split.py \
      [--images-dir data/vision/images] [--out data/vision/local_split.json] \
      [--queries-per-species 2] [--seed 20261130]

Stdlib only. Deterministic: same inputs + seed -> byte-identical output.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def discover(images_dir: Path) -> dict[str, list[Path]]:
    out: dict[str, list[Path]] = {}
    for d in sorted(images_dir.iterdir()):
        if not d.is_dir():
            continue
        jpgs = sorted(d.glob("*.jpg"))
        if jpgs:
            out[d.name] = jpgs
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--images-dir", default=str(ROOT / "data" / "vision" / "images"))
    ap.add_argument("--out", default=str(ROOT / "data" / "vision" / "local_split.json"))
    ap.add_argument("--canonical-map",
                    default=str(ROOT / "data" / "vision" / "canonical_map.json"))
    ap.add_argument("--queries-per-species", type=int, default=2)
    ap.add_argument("--seed", type=int, default=20261130)
    args = ap.parse_args()

    images_dir = Path(args.images_dir)
    if not images_dir.is_dir():
        print(f"gallery not found: {images_dir}", file=sys.stderr)
        return 2
    canon = {}
    cm = Path(args.canonical_map)
    if cm.is_file():
        canon = json.loads(cm.read_text()).get("canonical", {})

    species_dirs = discover(images_dir)
    total_files = sum(len(v) for v in species_dirs.values())

    # ── group by content ────────────────────────────────────────────────────
    by_hash: dict[str, list[tuple[str, Path]]] = collections.defaultdict(list)
    for key, paths in species_dirs.items():
        for p in paths:
            by_hash[sha256_file(p)].append((key, p))

    duplicate_groups = {h: [f"{k}/{p.name}" for k, p in v]
                        for h, v in by_hash.items() if len(v) > 1}

    # ── collapse each group to one representative, or quarantine it ─────────
    quarantined: list[dict] = []
    groups: dict[str, list[tuple[str, Path, str]]] = collections.defaultdict(list)
    for h, members in by_hash.items():
        labels = {canon.get(k, k) for k, _ in members}
        if len(labels) > 1:
            quarantined.append({
                "sha256": h,
                "files": [f"{k}/{p.name}" for k, p in members],
                "canonical_labels": sorted(labels),
                "why": ("copies filed under directories that canonicalise to different "
                        "species; the true label is unknown, so the photograph is "
                        "excluded from the split entirely (neither gallery nor query)"),
            })
            continue
        key, path = sorted(members, key=lambda kp: (kp[0], kp[1].name))[0]
        groups[labels.pop()].append((key, path, h))

    # ── choose queries per canonical species ────────────────────────────────
    split: dict[str, dict[str, list[str]]] = {}
    n_q = n_g = 0
    for label in sorted(groups):
        entries = sorted(groups[label], key=lambda e: (e[0], e[1].name))
        rng = random.Random(f"{args.seed}:{label}")
        want = args.queries_per_species
        # need at least one gallery image per species to stay answerable
        want = min(want, max(0, len(entries) - 1))
        chosen = rng.sample(range(len(entries)), want) if want else []
        queries, gallery = [], []
        for i, (key, path, _h) in enumerate(entries):
            (queries if i in chosen else gallery).append(f"{key}/{path.name}")
        # the index build keys embeddings by directory, and one dictionary key
        # holds one directory's files — so a species that spans alias dirs is
        # emitted as one entry per directory
        per_dir: dict[str, dict[str, list[str]]] = {}
        for rel in gallery:
            per_dir.setdefault(rel.split("/")[0], {"gallery": [], "queries": []})["gallery"].append(rel)
        for rel in queries:
            per_dir.setdefault(rel.split("/")[0], {"gallery": [], "queries": []})["queries"].append(rel)
        for d, v in per_dir.items():
            split.setdefault(d, {"gallery": [], "queries": []})
            split[d]["gallery"] += v["gallery"]
            split[d]["queries"] += v["queries"]
            n_g += len(v["gallery"])
            n_q += len(v["queries"])

    # ── refuse to write a leaking split ─────────────────────────────────────
    def hashes_of(rels: list[str]) -> set[str]:
        return {sha256_file(images_dir / r) for r in rels}

    gallery_hashes = hashes_of([r for v in split.values() for r in v["gallery"]])
    query_hashes = hashes_of([r for v in split.values() for r in v["queries"]])
    leak = gallery_hashes & query_hashes
    if leak:
        print(f"REFUSING: {len(leak)} image content hash(es) appear in both gallery "
              f"and queries — the split would score queries against themselves",
              file=sys.stderr)
        return 3

    # Every unique photograph must be accounted for exactly once: in the
    # gallery, in the queries, or quarantined. If these do not add up, the
    # recorded provenance is wrong even when the split itself is fine.
    accounted = n_g + n_q + len(quarantined)
    if accounted != len(by_hash):
        print(f"REFUSING: {len(by_hash)} unique images but {n_g} gallery + {n_q} "
              f"queries + {len(quarantined)} quarantined = {accounted}",
              file=sys.stderr)
        return 4

    doc = {
        "seed": args.seed,
        "images_dir": str(images_dir.relative_to(ROOT)) if images_dir.is_relative_to(ROOT)
        else str(images_dir),
        "note": ("Content-deduplicated split. Duplicate photographs filed under alias "
                 "directories are collapsed to one representative, and the script "
                 "refuses to write a split with any content hash on both sides."),
        "species": dict(sorted(split.items())),
        "counts": {
            "species_dirs": len(species_dirs),
            "species_dirs_with_queries": sum(1 for v in split.values() if v["queries"]),
            "files_on_disk": total_files,
            "unique_images": len(by_hash),
            "gallery": n_g,
            "queries": n_q,
            "duplicate_groups": len(duplicate_groups),
            "redundant_copies": total_files - len(by_hash),
            "quarantined_groups": len(quarantined),
            "quarantined_images": len(quarantined),
            "content_hashes_in_both": 0,
        },
        "content": {
            "duplicate_groups": duplicate_groups,
            "quarantined": quarantined,
        },
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=1) + "\n")

    c = doc["counts"]
    try:
        shown = out.relative_to(ROOT)
    except ValueError:          # --out may point outside the repo (tests do this)
        shown = out
    print(f"wrote {shown}")
    print(f"  files on disk      : {c['files_on_disk']} in {c['species_dirs']} dirs")
    print(f"  unique images      : {c['unique_images']} "
          f"({c['duplicate_groups']} duplicate groups, {c['redundant_copies']} copies)")
    print(f"  gallery / queries  : {c['gallery']} / {c['queries']}")
    print(f"  quarantined groups : {c['quarantined_groups']} (label conflict — excluded from the split)")
    print(f"  content in both    : {c['content_hashes_in_both']} (enforced)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
