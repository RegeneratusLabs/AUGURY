#!/usr/bin/env python3
"""AUGURY — decontaminate.py

The gate that runs before any training package is built. It reports, per corpus:

  * leaked holdout species, with the lanes and row counts they leak through;
  * verbatim prompt collisions with the frozen eval manifest;
  * near-duplicates against the manifest above a 5-gram Jaccard of 0.8;
  * optionally, verbatim collisions with a validation corpus (``--val``).

    python scripts/qa/decontaminate.py --corpus A.jsonl B.jsonl \
      --holdout data/training/knowledge/holdout.jsonl \
      --manifest data/training/eval/manifest.json \
      --report data/reports/decon.json [--fail-on-leak]

Nothing is auto-fixed: this gate reports, the builder fixes. ``--fail-on-leak``
exits 1 on any species leak or manifest collision. Stdlib only, deterministic.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DEFAULT_SEED, contract_species, jaccard, manifest_prompts, norm,
    read_jsonl, shingles, species_leaks, user_content, write_json,
)

ROOT = Path(__file__).resolve().parents[2]
NEAR_DUP_THRESHOLD = 0.8


def find_near_dups(prompts: list[str], manifest: dict[str, str],
                   limit: int = 100) -> list[dict]:
    """Corpus prompts at Jaccard >= 0.8 against any frozen eval prompt.

    An inverted index on manifest shingles keeps this linear-ish on a 33k corpus.
    """
    manifest_sh = {p: shingles(p) for p in manifest if shingles(p)}
    index: dict[tuple, set[str]] = {}
    for p, sh in manifest_sh.items():
        for gram in sh:
            index.setdefault(gram, set()).add(p)

    hits: dict[tuple[str, str], float] = {}
    for prompt in prompts:
        sh = shingles(prompt)
        if not sh:
            continue
        candidates: set[str] = set()
        for gram in sh:
            candidates |= index.get(gram, set())
        best = 0.0
        best_p = None
        for mp in candidates:
            score = jaccard(sh, manifest_sh[mp])
            if score > best:
                best, best_p = score, mp
        if best_p is not None and best >= NEAR_DUP_THRESHOLD:
            key = (prompt, best_p)
            if key not in hits:
                hits[key] = best
    ranked = sorted(hits.items(), key=lambda kv: (-kv[1], kv[0][0]))[:limit]
    return [{"prompt": a, "manifest_prompt": b, "jaccard": round(s, 4)}
            for (a, b), s in ranked]


def gate_corpus(path: str, rows: list[dict], holdout: dict[str, str],
                manifest: dict[str, str], val_paths: list[str]) -> dict:
    primary, aliases = holdout
    leaks = species_leaks(rows, primary, aliases)
    image_conv = {k: v for k, v in leaks.items()
                  if v["image_rows"] and v["matched_by"].get("primary")}
    alias_image = {k: v for k, v in leaks.items()
                   if v["image_rows"] and not v["matched_by"].get("primary")}
    text_only = {k: v for k, v in leaks.items() if not v["image_rows"]}

    prompts = [norm(user_content(r)) for r in rows if norm(user_content(r))]
    prompt_counts = Counter(prompts)
    collisions = {p: n for p, n in prompt_counts.items() if p in manifest}
    near = find_near_dups(prompts, manifest)

    vals = {}
    for vp in val_paths:
        vrows, _ = read_jsonl(vp)
        vprom = Counter(norm(user_content(r)) for r in vrows if norm(user_content(r)))
        hit = [p for p in vprom if p in prompt_counts]
        vals[vp] = {"val_prompts": len(vprom), "overlap_unique": len(hit),
                    "examples": hit[:5]}

    breach = bool(leaks or collisions)
    return {
        "path": path,
        "rows": len(rows),
        "holdout_species_leaks": image_conv,
        "alias_species_leaks": alias_image,
        "text_only_species_leaks": text_only,
        "manifest_prompt_collisions": collisions,
        "near_duplicates": near,
        "val_prompt_overlap": vals,
        "verdict": "leak" if breach else "clean",
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--corpus", action="append", required=True)
    ap.add_argument("--holdout", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--val", action="append", default=[])
    ap.add_argument("--report")
    ap.add_argument("--fail-on-leak", action="store_true")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = ap.parse_args(argv)

    hrows, herr = read_jsonl(args.holdout)
    if herr:
        print(f"holdout parse errors: {herr[:3]}", file=sys.stderr)
    holdout = contract_species(args.manifest, args.holdout)
    manifest = manifest_prompts(json.loads(Path(args.manifest).read_text()), ROOT)

    corpora = []
    for cp in args.corpus:
        rows, _ = read_jsonl(cp)
        corpora.append(gate_corpus(cp, rows, holdout, manifest, args.val))

    report = {
        "tool": "decontaminate",
        "spec": "docs/DATA-GATE-SPEC.md",
        "seed": args.seed,
        "holdout_species": len(holdout[0]),
        "manifest_prompts": len(manifest),
        "near_dup_threshold": NEAR_DUP_THRESHOLD,
        "corpora": corpora,
        "verdict": "leak" if any(c["verdict"] == "leak" for c in corpora) else "clean",
    }

    for c in corpora:
        print(f"\n{c['path']}  ({c['rows']} rows)")
        leaked = c["holdout_species_leaks"]
        print(f"  holdout species leaked via image/conversation lanes: {len(leaked)}")
        for sp, info in leaked.items():
            lanes = ", ".join(f"{k}x{v}" for k, v in info["image_lanes"].items())
            print(f"    - {sp}: {info['image_rows']} image rows [{lanes}]")
        if c["alias_species_leaks"]:
            print(f"  alias-only photographic leaks "
                  f"({len(c['alias_species_leaks'])}; scientific-name folder "
                  f"not in holdout meta.species):")
            for sp, info in c["alias_species_leaks"].items():
                lanes = ", ".join(f"{k}x{v}" for k, v in info["image_lanes"].items())
                print(f"    - {sp}: {info['image_rows']} image rows [{lanes}]")
        if c["text_only_species_leaks"]:
            print(f"  same species in text-only rows too; "
                  f"{len(c['text_only_species_leaks'])} exclusively text-only:")
            for sp, info in c["text_only_species_leaks"].items():
                lanes = ", ".join(f"{k}x{v}" for k, v in info["text_lanes"].items())
                print(f"    - {sp}: {info['text_rows']} rows [{lanes}]")
        print(f"  manifest prompt collisions: {len(c['manifest_prompt_collisions'])}")
        for p, n in list(c["manifest_prompt_collisions"].items())[:10]:
            print(f"    - {p!r} x{n}")
        print(f"  near-duplicates >= {NEAR_DUP_THRESHOLD}: {len(c['near_duplicates'])}")
        for nd in c["near_duplicates"][:5]:
            print(f"    - {nd['jaccard']:.3f}  {nd['prompt'][:70]!r}")
        print(f"  verdict: {c['verdict']}")

    if args.report:
        write_json(args.report, report)
        print(f"\nreport: {args.report}")
    if args.fail_on_leak and report["verdict"] != "clean":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
