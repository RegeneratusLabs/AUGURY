#!/usr/bin/env python3
"""AUGURY — fix_answer_defects.py

Repairs the mechanical answer defects without touching the input file. Reads a
corpus and writes ``<name>.repaired.jsonl`` plus a diff summary.

    python scripts/qa/fix_answer_defects.py \
      --corpus data/training/knowledge/train.jsonl \
      [--out data/training/knowledge/train.repaired.jsonl] \
      [--report data/reports/fix-knowledge.json] \
      [--fields assistant|all]

Repairs
  * repeated parentheticals: ``Chicory (Cichorium intybus) (Cichorium intybus)``
    -> ``Chicory (Cichorium intybus)``, case-insensitive, repeated until stable;
  * stray ``<|image_pad|>`` / ``<image>`` markers in assistant text.

Rows it cannot repair (mojibake, unbalanced brackets, empty or very short
answers) are reported with line numbers, never silently dropped. Stdlib only,
deterministic.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DEFAULT_SEED, assistant_content, assistant_text, has_mojibake, read_jsonl,
    repeated_parens, repair_text, unbalanced, write_json,
)

SHORT_ANSWER = 40


def repair_row(row: dict, fields: str) -> tuple[dict, list[str], list[str]]:
    """Return (row, repairs, unrepairable). Mutates a copy."""
    out = json.loads(json.dumps(row))
    repairs: list[str] = []
    unrepairable: list[str] = []
    for msg in out.get("messages", []):
        if not isinstance(msg, dict):
            unrepairable.append("message_not_an_object")
            continue
        if msg.get("role") != "assistant" and fields != "all":
            continue
        text = str(msg.get("content") or "")
        if not text:
            continue
        fixed, applied = repair_text(text)
        if applied:
            repairs.extend(applied)
            msg["content"] = fixed
    answer = assistant_content(out)
    if has_mojibake(answer):
        unrepairable.append("mojibake")
    if unbalanced(answer, "[", "]"):
        unrepairable.append("unbalanced_brackets")
    if unbalanced(answer, "(", ")"):
        unrepairable.append("unbalanced_parens")
    if not answer.strip():
        unrepairable.append("empty_answer")
    elif len(answer.strip()) < SHORT_ANSWER:
        unrepairable.append("answer_under_40_chars")
    return out, repairs, unrepairable


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--corpus", required=True)
    ap.add_argument("--out")
    ap.add_argument("--report")
    ap.add_argument("--fields", choices=("assistant", "all"), default="assistant")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = ap.parse_args(argv)

    corpus = Path(args.corpus)
    out_path = Path(args.out) if args.out else corpus.with_suffix(".repaired.jsonl")
    if out_path.resolve() == corpus.resolve():
        print("refusing to overwrite the input corpus in place", file=sys.stderr)
        return 2
    report_path = (Path(args.report) if args.report
                   else out_path.with_suffix(out_path.suffix + ".diff.json"))

    rows, parse_errors = read_jsonl(corpus)
    before = Counter()
    for row in rows:
        if repeated_parens(assistant_content(row)):
            before["double_name"] += 1
        if "<image" in assistant_text(row).lower() or \
                "<|image_pad|>" in assistant_text(row).lower():
            before["image_marker"] += 1

    out_rows: list[dict] = []
    changed = 0
    applied = Counter()
    unrepairable: list[dict] = []
    samples: list[dict] = []
    for row in rows:
        fixed, repairs, problems = repair_row(row, args.fields)
        if repairs:
            changed += 1
            applied.update(repairs)
            if len(samples) < 5 and repeated_parens(assistant_content(row)):
                samples.append({"line": row.get("__line__"),
                                "before": assistant_content(row)[:160],
                                "after": assistant_content(fixed)[:160]})
        if problems:
            unrepairable.append({"line": row.get("__line__"),
                                 "reasons": problems,
                                 "answer": assistant_text(fixed)[:120]})
        fixed.pop("__line__", None)
        out_rows.append(fixed)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for row in out_rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    after = Counter()
    for row in out_rows:
        if repeated_parens(assistant_content(row)):
            after["double_name"] += 1
        if "<image" in assistant_text(row).lower() or \
                "<|image_pad|>" in assistant_text(row).lower():
            after["image_marker"] += 1

    report = {
        "tool": "fix_answer_defects",
        "spec": "docs/DATA-GATE-SPEC.md",
        "seed": args.seed,
        "corpus": str(corpus),
        "output": str(out_path),
        "fields": args.fields,
        "rows": len(rows),
        "parse_errors": parse_errors,
        "rows_changed": changed,
        "before": dict(before),
        "after": dict(after),
        "repairs_applied": dict(applied),
        "unrepairable_rows": len(unrepairable),
        "unrepairable": unrepairable[:50],
        "samples": samples,
    }
    write_json(report_path, report)
    print(f"{corpus} -> {out_path}")
    print(f"  rows {len(rows)}, changed {changed}")
    print(f"  before {dict(before)}")
    print(f"  after  {dict(after)}")
    print(f"  unrepairable rows: {len(unrepairable)} "
          f"(reported, kept as-is)")
    print(f"  report: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
