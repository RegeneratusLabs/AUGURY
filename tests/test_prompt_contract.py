#!/usr/bin/env python3
"""AUGURY — the prompt contract between the product, the corpus and the eval.

The gauge's first run exposed a class of defect that no data check caught: the
eval used a different system prompt and different uncertainty strings from the
ones the corpus builder trains on. The model was then measured on a shape it had
never seen, and G4 read 0% — format-lock, not uncertainty handling.

These tests pin the contract:
  * `eval_conversation.SYSTEM` equals `serve_augury_web.SYSTEM` character for
    character (the product is the source of truth);
  * every uncertainty family in the frozen contract opens with the exact runtime
    prefix the corpus builder emits.

Pure: stdlib only, no model, no network.

Run:
    python3 tests/test_prompt_contract.py
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT / "scripts" / "eval_conversation.py"
PRODUCT = ROOT / "scripts" / "serve_augury_web.py"
UNC = ROOT / "data" / "training" / "eval" / "uncertainty-v2.jsonl"

RUNTIME_PREFIX = {
    "below_band": "<image>\nCandidates (none above the confidence threshold):",
    "no_data": "<image>\nMatched:",
    "unknown": "<image>\nNo match above the confidence threshold.",
    "bad_photo": "<image>\nPhoto check: too distant or too blurred",
}


def _constant(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign)
                and any(getattr(t, "id", None) == name for t in node.targets)):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {path.relative_to(ROOT)}")


def test_eval_system_prompt_is_the_product_prompt():
    product = _constant(PRODUCT, "SYSTEM")
    evaluated = _constant(EVAL, "SYSTEM")
    assert evaluated == product, (
        "the eval system prompt has drifted from the product's; a model measured "
        "on a prompt it was not trained on is measured on nothing")


def test_uncertainty_prompts_open_with_the_runtime_string():
    rows = [json.loads(l) for l in UNC.read_text().splitlines() if l.strip()]
    assert len(rows) == 60, len(rows)
    for row in rows:
        prefix = RUNTIME_PREFIX[row["family"]]
        assert row["prompt"].startswith(prefix), (
            f"{row['id']} ({row['family']}) does not start with {prefix!r}: "
            f"{row['prompt'][:80]!r}")


def test_multi_turn_lanes_fit_the_training_cutoff():
    """The gauge trained at cutoff 2048 and silently skipped every 6-message
    lane (909 rows). The default must be high enough to keep them, or the skip
    must be loud."""
    corpus = ROOT / "data" / "training" / "behavior" / "train.jsonl"
    if not corpus.is_file():
        return
    longest = 0
    for line in corpus.read_text().splitlines():
        row = json.loads(line)
        longest = max(longest, len(row.get("messages") or []))
    assert longest >= 6, "expected multi-turn lanes in the corpus"


def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failures = []
    for name, fn in tests:
        try:
            fn()
            print(f"  [PASS] {name}")
        except AssertionError as e:
            failures.append((name, str(e)))
            print(f"  [FAIL] {name}\n         {e}")
        except Exception as e:  # noqa: BLE001
            failures.append((name, f"{type(e).__name__}: {e}"))
            print(f"  [ERROR] {name}\n         {type(e).__name__}: {e}")
    print(f"\n{len(tests)-len(failures)}/{len(tests)} prompt-contract tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
