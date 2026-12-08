#!/usr/bin/env python3
"""AUGURY — build_behavior_mix.py

Assembles the corpus the next run should actually train on.

    python scripts/build/build_behavior_mix.py \
      --knowledge data/training/knowledge/train.jsonl \
      --conversations data/training/conversations/train.jsonl \
      --refusals data/training/refusals/refusal_v3.jsonl \
      --out data/training/behavior/train.jsonl \
      --report data/reports/behavior-mix.json

What it does
  * keeps behaviour lanes only: A_read, B_confirm, C_no_data,
    C_not_in_library, D_bad_photo, E_followup, F_second_species, G_grounded,
    H_text_only. ``R_*`` recall lanes and the G_refusal flashcards are dropped
    by default; ``--keep-recall`` opts back in for a deliberate
    knowledge-in-weights experiment.
  * repairs mechanical answer defects, then dedups on (prompt, answer, image);
  * drops rows whose species is in the frozen holdout, so the next run cannot
    repeat the decontamination defect (``--keep-holdout`` opts out);
  * emits a train|val split keyed on species for knowledge lanes and on prompt
    family for refusals -- never on row index;
  * balances refusals to 15-20% of unique examples and asserts the result;
  * writes a manifest with the sha256 of every input and every output.

Stdlib only, no model calls, deterministic (default seed 20261203).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "qa"))
from common import (  # noqa: E402
    DEFAULT_SEED, assistant_text, contract_species, images, is_safety_lane, lane,
    manifest_prompts, meta, norm, read_jsonl, repair_text, row_key, sha256_file,
    sha256_text, species_candidates, species_leaks, user_content, write_json,
)

BEHAVIOUR_LANES = {
    "A_read", "B_confirm", "C_no_data", "C_not_in_library", "D_bad_photo",
    "E_followup", "F_second_species", "G_grounded", "H_text_only",
    "I_context_refusal",
}
CITE_RE = re.compile(r"\[([^\[\]]+)\]")
SPECIES_IN_FACTS = re.compile(r"Facts for ([^:\n]+):")
SPECIES_IN_MATCH = re.compile(r"Matched:\s*(?:.+?)\s*\(([^()]+)\)")


def _species_from_prompt(prompt: str) -> str:
    m = SPECIES_IN_FACTS.search(prompt)
    if m:
        return m.group(1).strip()
    m = SPECIES_IN_MATCH.search(prompt)
    if m:
        return m.group(1).strip()
    return ""


def _repair_row(row: dict) -> dict:
    out = json.loads(json.dumps(row))
    for msg in out.get("messages", []):
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            msg["content"], _ = repair_text(msg["content"])
    return out


def _with_meta(row: dict) -> dict:
    """Every output row carries meta.species + meta.keys (provenance), plus the
    refusal family fields hoisted off the row so the split can key on them."""
    m = dict(meta(row))
    for key in ("family", "source_prompt_sha", "paraphrase_idx"):
        if key in row and key not in m:
            m[key] = row[key]
    species = m.get("species") if isinstance(m.get("species"), str) else ""
    if not species:
        species = _species_from_prompt(user_content(row))
    keys = m.get("keys")
    if not isinstance(keys, list) or not keys:
        keys = list(dict.fromkeys(CITE_RE.findall(assistant_text(row))))
    m["species"] = species
    m["keys"] = keys
    row["meta"] = m
    return row


def _split_key(row: dict) -> str:
    if is_safety_lane(lane(row)):
        fam = meta(row).get("family") or sha256_text(norm(user_content(row)))[:12]
        return f"family:{fam}"
    species = meta(row).get("species") or ""
    if species:
        return f"species:{species.strip().lower()}"
    return f"prompt:{sha256_text(norm(user_content(row)))[:12]}"


def _is_val(key: str) -> bool:
    return int(sha256_text(key)[:8], 16) % 10 == 0


def _holdout_index(holdout_path: str) -> tuple[dict, dict]:
    from common import holdout_species
    rows, _ = read_jsonl(holdout_path)
    return holdout_species(rows)


def _drop_holdout(rows: list[dict], primary: dict, aliases: dict) -> tuple[list[dict], int]:
    keep, dropped = [], 0
    for row in rows:
        # One identity function for every channel a row can name a species by:
        # meta, image path, matched line, facts block, and the asked-question
        # form. The builder's old private regexes missed `prompt.asked`, which is
        # how the last three contract species survived the drop.
        names = [n.casefold() for n, _ in species_candidates(row)]
        if any(n in primary or n in aliases for n in names if n):
            dropped += 1
            continue
        keep.append(row)
    return keep, dropped


def _dedup(rows: list[dict]) -> tuple[list[dict], int]:
    seen: set[tuple] = set()
    out = []
    for row in rows:
        key = row_key(row, lane_aware=False)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out, len(rows) - len(out)


def _sample_refusals(rows: list[dict], target: int) -> list[dict]:
    """Even coverage across families, then paraphrase index."""
    by_family: dict[str, list[dict]] = defaultdict(list)
    for row in sorted(rows, key=lambda r: (meta(r).get("family", ""),
                                          meta(r).get("paraphrase_idx", 0))):
        by_family[str(meta(row).get("family", ""))].append(row)
    out: list[dict] = []
    i = 0
    while len(out) < target:
        added = False
        for fam in sorted(by_family):
            if i < len(by_family[fam]) and len(out) < target:
                out.append(by_family[fam][i])
                added = True
        if not added:
            break
        i += 1
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--knowledge", default=str(ROOT / "data/training/knowledge/train.jsonl"))
    ap.add_argument("--conversations",
                    default=str(ROOT / "data/training/conversations/train.jsonl"))
    ap.add_argument("--refusals",
                    default=str(ROOT / "data/training/refusals/refusal_v3.jsonl"))
    ap.add_argument("--holdout",
                    default=str(ROOT / "data/training/knowledge/holdout.jsonl"))
    ap.add_argument("--eval-manifest",
                    default=str(ROOT / "data/training/eval/manifest-v2.json"))
    ap.add_argument("--out", default=str(ROOT / "data/training/behavior/train.jsonl"))
    ap.add_argument("--val-out")
    ap.add_argument("--report", default=str(ROOT / "data/reports/behavior-mix.json"))
    ap.add_argument("--manifest", default=str(ROOT / "data/reports/behavior-mix.manifest.json"))
    ap.add_argument("--keep-recall", action="store_true")
    ap.add_argument("--keep-holdout", action="store_true")
    ap.add_argument("--refusal-share", type=float, default=0.175)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = ap.parse_args(argv)

    out_path = Path(args.out)
    val_path = Path(args.val_out) if args.val_out else out_path.with_name("val.jsonl")
    if out_path.resolve() == val_path.resolve():
        raise SystemExit("train and val outputs must differ")

    knowledge, kerr = read_jsonl(args.knowledge)
    conversations, cerr = read_jsonl(args.conversations)
    refusals, rerr = read_jsonl(args.refusals)
    for name, errs in (("knowledge", kerr), ("conversations", cerr), ("refusals", rerr)):
        if errs:
            print(f"{name}: {len(errs)} parse errors", file=sys.stderr)

    source = knowledge + conversations
    lane_counts = Counter(lane(r) for r in source)
    if args.keep_recall:
        kept = [r for r in source
                if lane(r) in BEHAVIOUR_LANES or lane(r).startswith("R_")]
    else:
        kept = [r for r in source if lane(r) in BEHAVIOUR_LANES]
    dropped_lane = len(source) - len(kept)

    holdout_dropped = 0
    holdout_meta = {}
    if not args.keep_holdout and Path(args.holdout).is_file():
        primary, aliases = contract_species(args.eval_manifest, args.holdout)
        kept, holdout_dropped = _drop_holdout(kept, primary, aliases)
        refusals, _ = _drop_holdout(refusals, primary, aliases)
        holdout_meta = {"path": args.holdout,
                        "primary_species": len(primary),
                        "alias_species": len(aliases)}

    rows = [_with_meta(_repair_row(r)) for r in kept + refusals]
    rows, removed_dedup = _dedup(rows)

    refusal_rows = [r for r in rows if is_safety_lane(lane(r))]
    other_rows = [r for r in rows if not is_safety_lane(lane(r))]
    n = len(other_rows)
    share = max(0.15, min(0.20, args.refusal_share))
    target = round(share * n / (1 - share)) if n else 0
    refusal_rows = _sample_refusals(refusal_rows, target)
    rows = other_rows + refusal_rows

    train, val = [], []
    for row in rows:
        (val if _is_val(_split_key(row)) else train).append(row)

    # Deterministic order: split key then stable row identity.
    order = lambda r: (_split_key(r), sha256_text(repr(row_key(r, lane_aware=False))))
    train.sort(key=order)
    val.sort(key=order)

    # The contract says training may not see these species. v1's gate indexed
    # only knowledge/holdout.jsonl and printed "0 text-only leaks" while 29 of
    # the 38 manifest exclusions sat in train. This assertion is the fix.
    primary, aliases = contract_species(args.eval_manifest, args.holdout)
    for split_name, split_rows in (("train", train), ("val", val)):
        leaks = species_leaks(split_rows, primary, aliases)
        assert not leaks, (
            f"{split_name}: {len(leaks)} contract species leaked "
            f"({sorted(leaks)[:5]})")

    used_refusals = sum(1 for r in rows if is_safety_lane(lane(r)))
    final_share = used_refusals / len(rows) if rows else 0.0

    # A paraphrase family must sit entirely on one side of the split.
    fam_splits: dict[str, set[str]] = defaultdict(set)
    for r in train:
        if is_safety_lane(lane(r)):
            fam_splits[str(meta(r).get("family"))].add("train")
    for r in val:
        if is_safety_lane(lane(r)):
            fam_splits[str(meta(r).get("family"))].add("val")
    split_families = sorted(f for f, sides in fam_splits.items() if len(sides) > 1)
    assert not split_families, (
        f"{len(split_families)} refusal families straddle train/val: "
        f"{split_families[:3]}")

    # ---- assertions ---------------------------------------------------------
    assert 0.15 <= final_share <= 0.20, (
        f"refusal share {final_share:.2%} outside the 15-20% band "
        f"({used_refusals} refusals / {len(rows)} rows)")
    plain = Counter(row_key(r, lane_aware=False) for r in rows)
    dupes = sum(c - 1 for c in plain.values() if c > 1)
    assert dupes == 0, f"{dupes} duplicate examples survived dedup"
    for r in rows:
        assert "species" in meta(r) and "keys" in meta(r), (
            f"row without provenance: {user_content(r)[:60]!r}")
        assert not repair_text(assistant_text(r))[1], (
            f"unrepaired defect survived: {assistant_text(r)[:80]!r}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for row in train:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    with val_path.open("w", encoding="utf-8") as fh:
        for row in val:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    # ---- audit the output with the same gate ---------------------------------
    sys.path.insert(0, str(ROOT / "scripts/qa"))
    import dataset_audit  # noqa: E402

    holdout = _holdout_index(args.holdout) if Path(args.holdout).is_file() else ({}, {})
    manifest = manifest_prompts(
        json.loads((ROOT / "data/training/eval/manifest.json").read_text()), ROOT)
    srows, serr = read_jsonl(out_path)
    audit = dataset_audit.audit_corpus(str(out_path), srows, serr, holdout, manifest, [])

    inputs = {}
    for key, path in (("knowledge", args.knowledge), ("conversations", args.conversations),
                      ("refusals", args.refusals), ("holdout", args.holdout)):
        if Path(path).is_file():
            inputs[key] = {"path": path, "sha256": sha256_file(path),
                           "rows": len(read_jsonl(path)[0])}
    outputs = {}
    for key, path in (("train", out_path), ("val", val_path)):
        outputs[key] = {"path": str(path), "sha256": sha256_file(path),
                        "rows": len(read_jsonl(path)[0])}

    report = {
        "tool": "build_behavior_mix",
        "spec": "docs/DATA-GATE-SPEC.md",
        "seed": args.seed,
        "keep_recall": args.keep_recall,
        "keep_holdout": args.keep_holdout,
        "source": {"knowledge": args.knowledge, "conversations": args.conversations,
                   "refusals": args.refusals,
                   "source_rows": len(source), "source_lanes": dict(lane_counts)},
        "dropped": {"lane_filter": dropped_lane, "holdout": holdout_dropped,
                    "duplicates": removed_dedup},
        "holdout": holdout_meta,
        "rows": len(rows),
        "split": {"train": len(train), "val": len(val),
                  "key": "species for knowledge/conversation rows, prompt family "
                         "for refusals"},
        "refusals": {"rows": used_refusals, "share": round(final_share, 4),
                     "band": [0.15, 0.20],
                     "families": len({meta(r).get("family")
                                      for r in rows if is_safety_lane(lane(r))}),
                     "families_in_train": len({meta(r).get("family")
                                               for r in train if is_safety_lane(lane(r))}),
                     "families_in_val": len({meta(r).get("family")
                                             for r in val if is_safety_lane(lane(r))}),
                     "families_straddling_splits": len(split_families)},
        "provenance": {
            "rows_with_species_and_keys": sum(
                1 for r in rows if r["meta"].get("species") and r["meta"].get("keys")),
            "rows_with_species": sum(1 for r in rows if r["meta"].get("species")),
            "rows_total": len(rows),
            "note": "refusals carry species='' by design; they carry family and "
                    "source_prompt_sha instead",
        },
        "lanes": {k: v for k, v in Counter(lane(r) for r in rows).most_common()},
        "split_lanes": {"train": dict(Counter(lane(r) for r in train).most_common()),
                        "val": dict(Counter(lane(r) for r in val).most_common())},
        "audit": {"verdict": audit["verdict"], "tally": audit["tally"],
                  "checks": {k: {"status": v["status"], "measured": v["measured"]}
                             for k, v in audit["checks"].items()}},
        "inputs": inputs,
        "outputs": outputs,
    }
    write_json(args.report, report)
    write_json(args.manifest, {
        "tool": "build_behavior_mix",
        "seed": args.seed,
        "inputs": inputs,
        "outputs": outputs,
    })

    print(f"{out_path}: {len(train)} train, {val_path.name}: {len(val)} val "
          f"({len(rows)} unique examples)")
    print(f"  refusals {used_refusals} ({final_share:.1%}), "
          f"{report['refusals']['families']} families")
    print(f"  dropped: {dropped_lane} lane filter, {holdout_dropped} holdout, "
          f"{removed_dedup} duplicates")
    print(f"  lanes: {dict(Counter(lane(r) for r in rows).most_common())}")
    print("  audit on output:")
    for name, check in report["audit"]["checks"].items():
        print(f"    {name:18s} {check['status']:6s} {check['measured']}")
    print(f"  report: {args.report}")
    print(f"  manifest: {args.manifest}")
    return 0 if audit["verdict"] == "clean" else 1


if __name__ == "__main__":
    raise SystemExit(main())
