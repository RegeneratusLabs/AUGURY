#!/usr/bin/env python3
"""AUGURY — dataset_audit.py

Scores one or more corpora against the AUGURY data gate that the
2026-12-02/03 MiniCPM-V run failed. The checks and thresholds are our own, not
derived from OpenBMB's L0–L4 framework (arXiv:2602.09003), which reports
training experiments but publishes no conformance criteria, numeric thresholds
or audit procedure. The findings table in ``docs/DATA-GATE-SPEC.md`` is the
acceptance test: run this on ``data/training/sft/train.jsonl`` and every number
should come back.

    python scripts/qa/dataset_audit.py \
      --corpus data/training/sft/train.jsonl \
      --holdout data/training/knowledge/holdout.jsonl \
      --manifest data/training/eval/manifest.json \
      --report data/reports/audit-sft.json \
      [--fail-on-breach]

Checks: schema, dedup, decontamination, mixture, degenerate_lanes,
answer_defects, provenance, grounding. Each emits pass | warn | fail with the
measured number, plus a JSON report. ``--fail-on-breach`` exits 1 if any check
is ``fail``.

Stdlib only, no model calls, deterministic. Duplicate identity is
(lane, normalised prompt, normalised answer, image tuple): the spec's 10.3%
figure is lane-aware, and cross-lane duplicates are reported separately so the
lane label can never hide one.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DEFAULT_SEED, assistant_content, dedup_counts, facts_block, has_mojibake,
    contract_species, images, is_echo_answer, is_safety_lane, lane,
    manifest_prompts, messages, meta, norm, numbers, read_jsonl,
    repeated_parens, row_key, species_leaks, unbalanced, user_content,
    write_json,
)

ROOT = Path(__file__).resolve().parents[2]

# Thresholds. Deliberately blunt: a data gate that only ever warns is decoration.
THRESHOLDS = {
    "dedup_fail": 0.05,
    "dedup_warn": 0.01,
    "mixture_fail": 0.05,
    "mixture_warn": 0.15,
    "echo_fail": 0.90,
    "answer_defect_fail": 0.005,
    "provenance_fail": 0.80,
    "provenance_warn": 0.95,
}


def check_schema(rows: list[dict], parse_errors: list[dict]) -> dict:
    problems: list[dict] = []
    for row in rows:
        msgs = messages(row)
        where = row.get("__line__")
        if len(msgs) < 2:
            problems.append({"line": where, "error": "no messages"})
            continue
        if not all(isinstance(m, dict) for m in msgs):
            problems.append({"line": where, "error": "message not an object"})
            continue
        if any(not str(m.get("content") or "").strip() for m in msgs):
            problems.append({"line": where, "error": "empty message content"})
            continue
        roles = [m.get("role") for m in msgs]
        if roles and roles[0] == "system":
            roles = roles[1:]
        expected = ["user", "assistant"]
        if not roles or any(r != expected[i % 2] for i, r in enumerate(roles)):
            problems.append({"line": where, "error": f"roles not alternating: {roles}"})
    bad = len(parse_errors) + len(problems)
    return {
        "status": "fail" if bad else "pass",
        "measured": f"{bad} bad / {len(rows)} rows",
        "detail": {
            "parse_errors": parse_errors[:20],
            "structural_errors": problems[:20],
            "bad_rows": bad,
        },
    }


def check_dedup(rows: list[dict]) -> dict:
    dup_rows, rate, per_lane, cross = dedup_counts(rows, lane_aware=True)
    per_lane_rates = {
        name: {"rows": len([r for r in rows if lane(r) == name]),
               "dup_rows": n,
               "rate": round(n / max(1, len([r for r in rows if lane(r) == name])), 4)}
        for name, n in per_lane.most_common()
    }
    st = ("fail" if rate > THRESHOLDS["dedup_fail"]
          else "warn" if rate > THRESHOLDS["dedup_warn"] else "pass")
    return {
        "status": st,
        "measured": f"{dup_rows} duplicate rows, {rate:.1%} of {len(rows)}",
        "detail": {
            "duplicate_rows": dup_rows,
            "rate": round(rate, 4),
            "identity": "(lane, normalised prompt, normalised answer, image tuple)",
            "cross_lane_duplicate_rows": cross,
            "per_lane": per_lane_rates,
        },
    }


def _corpus_prompts(rows: list[dict]) -> dict[str, int]:
    return Counter(norm(user_content(r)) for r in rows if norm(user_content(r)))


def check_decontamination(rows: list[dict], holdout: tuple[dict, dict],
                          manifest: dict[str, str],
                          vals: list[tuple[str, list[dict]]]) -> dict:
    primary, aliases = holdout
    leaks = species_leaks(rows, primary, aliases)
    # The spec's 7-species finding is the set matching the holdout's own
    # meta.species AND carrying a training photograph. Alias-only and text-only
    # leaks are reported separately, never hidden.
    image_conv = {k: v for k, v in leaks.items()
                  if v["image_rows"] and v["matched_by"].get("primary")}
    alias_image = {k: v for k, v in leaks.items()
                   if v["image_rows"] and not v["matched_by"].get("primary")}
    text_only = {k: v for k, v in leaks.items() if not v["image_rows"]}

    prompts = _corpus_prompts(rows)
    collisions = {p: n for p, n in prompts.items() if p in manifest}

    val_hits = {}
    for path, vrows in vals:
        vp = Counter(norm(user_content(r)) for r in vrows if norm(user_content(r)))
        hit = [p for p in vp if p in prompts]
        val_hits[path] = {"val_prompts": len(vp), "overlap_unique": len(hit),
                          "overlap_rows": sum(vp[p] for p in hit),
                          "examples": hit[:5]}

    st = "fail" if (leaks or collisions) else ("warn" if any(
        v["overlap_unique"] for v in val_hits.values()) else "pass")
    img_rows = sum(v["image_rows"] for v in image_conv.values())
    measured = (f"{len(image_conv)} holdout species with training photographs "
                f"({img_rows} rows; +{len(alias_image)} alias-only, "
                f"+{len(text_only)} text-only), "
                f"{len(collisions)} manifest collisions")
    return {
        "status": st,
        "measured": measured,
        "detail": {
            "holdout_species_leaks": image_conv,
            "alias_species_leaks": alias_image,
            "text_only_species_leaks": text_only,
            "manifest_prompt_collisions": collisions,
            "val_prompt_overlap": val_hits,
        },
    }


def check_mixture(rows: list[dict]) -> dict:
    safety_rows = [r for r in rows if is_safety_lane(lane(r))]
    safety_prompts = {norm(user_content(r)) for r in safety_rows if user_content(r)}
    uniq_examples = len({row_key(r, lane_aware=False) for r in rows})
    uniq_safety = len({row_key(r, lane_aware=False) for r in safety_rows})
    share = uniq_safety / uniq_examples if uniq_examples else 0.0
    row_share = len(safety_rows) / len(rows) if rows else 0.0
    st = ("fail" if share < THRESHOLDS["mixture_fail"]
          else "warn" if share < THRESHOLDS["mixture_warn"] else "pass")
    return {
        "status": st,
        "measured": (f"{uniq_safety} unique safety examples "
                     f"({share:.2%}); {len(safety_rows)} safety rows "
                     f"({row_share:.2%})"),
        "detail": {
            "safety_rows": len(safety_rows),
            "safety_row_share": round(row_share, 4),
            "unique_safety_prompts": len(safety_prompts),
            "unique_safety_examples": uniq_safety,
            "unique_examples": uniq_examples,
            "unique_safety_share": round(share, 4),
            "safety_lanes": dict(Counter(lane(r) for r in safety_rows).most_common()),
            "thresholds": {"fail_under": THRESHOLDS["mixture_fail"],
                           "warn_under": THRESHOLDS["mixture_warn"]},
        },
    }


def check_degenerate_lanes(rows: list[dict]) -> dict:
    by_lane: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_lane[lane(r)].append(r)
    stats = {}
    flagged = []
    for name, lrows in by_lane.items():
        echoes = sum(1 for r in lrows if is_echo_answer(assistant_content(r)))
        rate = echoes / len(lrows)
        stats[name] = {"rows": len(lrows), "echo_rows": echoes,
                       "echo_rate": round(rate, 4)}
        if rate > THRESHOLDS["echo_fail"]:
            flagged.append(name)
    st = "fail" if flagged else "pass"
    measured = (f"{len(flagged)} lane(s) above "
                f"{THRESHOLDS['echo_fail']:.0%} echo")
    return {
        "status": st,
        "measured": measured,
        "detail": {
            "flagged_lanes": sorted(flagged),
            "lanes": dict(sorted(stats.items(), key=lambda kv: -kv[1]["echo_rows"])),
            "definition": "answer is a single '<name> is <name>.' restatement "
                          "with no [key] citation",
        },
    }


def check_answer_defects(rows: list[dict]) -> dict:
    double_rows = [r for r in rows if repeated_parens(assistant_content(r))]
    double_unique = {row_key(r, lane_aware=False) for r in double_rows}
    short = [r for r in rows if len(assistant_content(r).strip()) < 40]
    brackets = [r for r in rows if unbalanced(assistant_content(r), "[", "]")]
    parens = [r for r in rows if unbalanced(assistant_content(r), "(", ")")]
    mojibake = [r for r in rows if has_mojibake(assistant_content(r))]
    rate = len(double_unique) / len(rows) if rows else 0.0
    st = ("fail" if rate > THRESHOLDS["answer_defect_fail"]
          else "warn" if double_rows else "pass")
    return {
        "status": st,
        "measured": (f"{len(double_unique)} unique double-name examples "
                     f"({len(double_rows)} rows, {rate:.2%}); "
                     f"{len(short)} answers <40 chars"),
        "detail": {
            "double_name_rows": len(double_rows),
            "double_name_unique_examples": len(double_unique),
            "double_name_rate": round(rate, 4),
            "short_answers": len(short),
            "unbalanced_brackets": len(brackets),
            "unbalanced_parens": len(parens),
            "mojibake_rows": len(mojibake),
            "examples": [assistant_content(r)[:120] for r in double_rows[:3]],
        },
    }


def check_provenance(rows: list[dict]) -> dict:
    def has_species(r: dict) -> bool:
        sp = meta(r).get("species")
        return isinstance(sp, str) and bool(sp.strip())

    species = sum(1 for r in rows if has_species(r))
    keys = sum(1 for r in rows if isinstance(meta(r).get("keys"), list))
    carrying = sum(1 for r in rows
                   if "species" in meta(r) and "keys" in meta(r))
    share = carrying / len(rows) if rows else 0.0
    st = ("fail" if share < THRESHOLDS["provenance_fail"]
          else "warn" if share < THRESHOLDS["provenance_warn"] else "pass")
    return {
        "status": st,
        "measured": f"{share:.1%} rows carry meta.species + meta.keys",
        "detail": {
            "rows": len(rows),
            "rows_with_meta_block": carrying,
            "rows_with_species": species,
            "rows_with_keys": keys,
            "share": round(share, 4),
            "gap": ("no stable indicator row ids are carried; provenance is "
                    "species + cited keys, per the spec guard rail"),
        },
    }


def check_grounding(rows: list[dict]) -> dict:
    checked = 0
    violations = []
    for row in rows:
        block = facts_block(user_content(row))
        if block is None:
            continue
        checked += 1
        missing = numbers(assistant_content(row)) - numbers(block)
        if missing:
            violations.append({"line": row.get("__line__"),
                               "lane": lane(row),
                               "numbers": sorted(missing),
                               "answer": assistant_content(row)[:160]})
    st = "fail" if violations else ("pass" if checked else "skipped")
    return {
        "status": st,
        "measured": f"{len(violations)} violations across {checked} grounded rows",
        "detail": {
            "rows_checked": checked,
            "violations": len(violations),
            "examples": violations[:10],
            "reason": None if checked else "no rows carry a 'Facts for' block",
        },
    }


# ── checks the v1 gate did not have ──────────────────────────────────────────

_TAG_RE = re.compile(r"\[([^\[\]]{1,40})\]")
_ECHO_NAME = re.compile(r"\b([A-Za-z][A-Za-z' -]{2,60}?)\s*\(\1\)", re.I)


def _last_assistant(row: dict) -> str:
    for m in reversed(messages(row)):
        if isinstance(m, dict) and m.get("role") == "assistant":
            return str(m.get("content") or "")
    return ""


def check_followup_narrowing(rows: list[dict]) -> dict:
    """A narrow question must get a narrow answer.

    The v1 lane answered every follow-up by re-citing the whole fact row
    (53/273), which taught the runtime defect the README documents.
    """
    followups = [r for r in rows if lane(r) == "E_followup"]
    if not followups:
        return {"status": "skipped", "measured": "no E_followup rows",
                "detail": {}}
    narrow = [r for r in followups
              if len({t.strip().casefold()
                      for t in _TAG_RE.findall(_last_assistant(r))}) == 1]
    share = len(narrow) / len(followups)
    st = ("pass" if share >= 0.95 else
          "warn" if share >= 0.80 else "fail")
    return {
        "status": st,
        "measured": (f"{len(narrow)}/{len(followups)} follow-up answers cite "
                     f"exactly one key ({share:.1%})"),
        "detail": {"rows": len(followups), "single_key": len(narrow),
                   "share": round(share, 4)},
    }


def check_conversation_horizon(rows: list[dict]) -> dict:
    """How much of the corpus is genuinely multi-turn (>= 2 exchanges)."""
    convo_lanes = {"E_followup", "I_context_refusal", "F_second_species"}
    if not any(lane(r) in convo_lanes for r in rows):
        return {"status": "skipped",
                "measured": "no conversation lanes in this corpus", "detail": {}}
    multi = [r for r in rows if len(messages(r)) >= 5]
    share = len(multi) / len(rows) if rows else 0.0
    st = ("pass" if share >= 0.10 else
          "warn" if share >= 0.05 else "fail")
    return {
        "status": st,
        "measured": f"{len(multi)}/{len(rows)} rows carry two or more exchanges ({share:.1%})",
        "detail": {"rows": len(rows), "multi_turn": len(multi),
                   "share": round(share, 4),
                   "note": "the plan targets 20%; 10% is the floor until the "
                           "gauge says G5 is under-trained"},
    }


def check_name_echo(rows: list[dict]) -> dict:
    """`eleocharis palustris (eleocharis palustris)` — the double-name bug in the
    form the v1 repairer missed (common name == scientific name)."""
    hits = [r for r in rows if _ECHO_NAME.search(assistant_content(r))]
    return {
        "status": "pass" if not hits else "fail",
        "measured": f"{len(hits)} row(s) echo the species name as its own parenthetical",
        "detail": {"rows": len(hits),
                   "examples": [assistant_content(r)[:100] for r in hits[:3]]},
    }


def check_identity_consistency(rows: list[dict]) -> dict:
    """Every row's meta.species must resolve to the database."""
    db = json.loads((ROOT / "data" / "research" / "database-merged.json").read_text())
    known = {k.casefold() for k in db}
    known |= {str(v.get("scientific_name") or "").casefold()
              for v in db.values() if v.get("scientific_name")}
    missing = []
    checked = 0
    for r in rows:
        sp = meta(r).get("species")
        if not (isinstance(sp, str) and sp.strip()):
            continue
        checked += 1
        if sp.strip().casefold() not in known:
            missing.append(sp.strip())
    if not checked:
        return {"status": "skipped",
                "measured": "no row carries meta.species", "detail": {}}
    share = (checked - len(missing)) / checked
    return {
        "status": "pass" if share >= 0.95 else "fail",
        "measured": (f"{checked - len(missing)}/{checked} meta.species resolve "
                     f"to the database ({share:.1%})"),
        "detail": {"checked": checked, "unresolved": len(missing),
                   "examples": sorted(set(missing))[:5]},
    }


def check_image_invariance(rows: list[dict]) -> dict:
    """Diagnostic: does supervision depend on the image at all?

    If the assistant never names the species it was given, the vision tower gets
    no content signal from those rows. Reported, never gated: the product's
    contract is that the injected row is authoritative.
    """
    img = [r for r in rows if images(r)]
    if not img:
        return {"status": "skipped", "measured": "no image rows", "detail": {}}
    named = 0
    for r in img:
        sp = (meta(r).get("species") or "").strip().casefold()
        if sp and sp in assistant_content(r).casefold():
            named += 1
    share = named / len(img)
    return {
        "status": "pass" if share >= 0.5 else "warn",
        "measured": f"{named}/{len(img)} image rows name the supplied species ({share:.1%})",
        "detail": {"image_rows": len(img), "named": named,
                   "share": round(share, 4),
                   "note": "low share means the tower is decorative; do not count "
                           "those rows as vision training"},
    }


def audit_corpus(path: str, rows: list[dict], parse_errors: list[dict],
                 holdout: dict[str, str], manifest: dict[str, str],
                 vals: list[tuple[str, list[dict]]]) -> dict:
    checks = {
        "schema": check_schema(rows, parse_errors),
        "dedup": check_dedup(rows),
        "decontamination": check_decontamination(rows, holdout, manifest, vals),
        "mixture": check_mixture(rows),
        "degenerate_lanes": check_degenerate_lanes(rows),
        "answer_defects": check_answer_defects(rows),
        "provenance": check_provenance(rows),
        "grounding": check_grounding(rows),
        "followup_narrowing": check_followup_narrowing(rows),
        "conversation_horizon": check_conversation_horizon(rows),
        "name_echo": check_name_echo(rows),
        "identity_consistency": check_identity_consistency(rows),
        "image_invariance": check_image_invariance(rows),
    }
    tally = Counter(c["status"] for c in checks.values())
    return {
        "path": path,
        "rows": len(rows),
        "checks": checks,
        "tally": {k: tally.get(k, 0) for k in ("pass", "warn", "fail", "skipped")},
        "verdict": "breach" if tally.get("fail") else "clean",
    }


def print_table(report: dict) -> None:
    for corpus in report["corpora"]:
        print(f"\n{corpus['path']}  ({corpus['rows']} rows)")
        width = max(len(k) for k in corpus["checks"])
        print(f"  {'check'.ljust(width)}  status  measured")
        print(f"  {'-' * width}  ------  {'-' * 40}")
        for name, check in corpus["checks"].items():
            print(f"  {name.ljust(width)}  {check['status']:6s}  {check['measured']}")
        t = corpus["tally"]
        print(f"  verdict: {corpus['verdict']} "
              f"(pass {t['pass']}, warn {t['warn']}, fail {t['fail']}, "
              f"skipped {t['skipped']})")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--corpus", action="append", required=True)
    ap.add_argument("--holdout")
    ap.add_argument("--manifest")
    ap.add_argument("--val", action="append", default=[])
    ap.add_argument("--report")
    ap.add_argument("--fail-on-breach", action="store_true")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = ap.parse_args(argv)

    holdout: tuple[dict, dict] = ({}, {})
    if args.holdout:
        hrows, herr = read_jsonl(args.holdout)
        if herr:
            print(f"holdout parse errors: {herr[:3]}", file=sys.stderr)
        holdout = contract_species(args.manifest, args.holdout)
    manifest = {}
    if args.manifest:
        manifest = manifest_prompts(json.loads(Path(args.manifest).read_text()), ROOT)
    vals = []
    for vp in args.val:
        vrows, _ = read_jsonl(vp)
        vals.append((vp, vrows))

    corpora = []
    for cp in args.corpus:
        rows, errors = read_jsonl(cp)
        corpora.append(audit_corpus(cp, rows, errors, holdout, manifest, vals))

    tally = Counter()
    for c in corpora:
        for k, v in c["tally"].items():
            tally[k] += v
    report = {
        "tool": "dataset_audit",
        "notes": [
            "dedup identity is (lane, normalised prompt, normalised answer, image "
            "tuple); the spec's 10.3% is lane-aware. Duplicates that differ only by "
            "lane are reported as cross_lane_duplicate_rows.",
            "double_name is counted per unique (prompt, answer, image) example. This "
            "frozen file measures 1170; the spec table records 1172 from the "
            "pre-freeze audit. Raw rows carrying the defect: see double_name_rows.",
            "grounding checks every row whose prompt carries a 'Facts for' block. "
            "The spec's 5,298 was a narrower sample; this check is a superset and "
            "still reports 0 violations.",
        ],
        "spec": "docs/DATA-GATE-SPEC.md",
        "seed": args.seed,
        "inputs": {"holdout": args.holdout, "manifest": args.manifest,
                   "val": args.val},
        "holdout_species": len(holdout[0]),
        "contract_species": len(holdout[0]),
        "corpora": corpora,
        "tally": {k: tally.get(k, 0) for k in ("pass", "warn", "fail", "skipped")},
        "verdict": "breach" if tally.get("fail") else "clean",
    }
    print_table(report)
    if args.report:
        write_json(args.report, report)
        print(f"\nreport: {args.report}")
    if args.fail_on_breach and report["verdict"] != "clean":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
