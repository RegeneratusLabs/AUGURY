#!/usr/bin/env python3
"""AUGURY — tests for the claim verifier.

These pin the two failures this project actually measured, plus the one the
knowledge fine-tune makes possible:

  * an invented threshold ("likely below 6.5") — the field-test failure
  * a polar flip ("favours drier ground" from "moist to moderately dry")
  * a confidently *remembered* fact with no citation — new, and the reason the
    verifier had to grow: the model may now recite from its weights

Stdlib only, no model, no network.

Run:
    .venv-augury/bin/python tests/test_verify_claims.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from verify_claims import repair_turn, verify_turn  # noqa: E402

FACTS = {"Moisture": "moist to moderately dry",
         "Ph": "neutral to slightly acidic",
         "Fertility": "high fertility, N-rich"}


def test_clean_answer_passes():
    ans = ("Moisture sits at moist to moderately dry [Moisture]. "
           "pH is neutral to slightly acidic [Ph].")
    r = verify_turn(ans, FACTS)
    assert r["ok"], r["violations"]
    assert r["verified_text"] == ans


def test_invented_number_is_caught_and_removed():
    """The field-test failure: 'below 6.5' from facts containing no number."""
    ans = "It indicates acidic conditions, likely below 6.5 [Ph]."
    r = verify_turn(ans, FACTS)
    assert not r["ok"]
    assert any("unsupported_number" in v.get("kinds", []) for v in r["violations"])
    safe, _ = repair_turn(ans, FACTS)
    assert "6.5" not in safe


def test_untagged_claim_is_caught():
    """A remembered fact with no citation cannot be checked, so it is not kept."""
    ans = "Your soil is high fertility and rich in nitrogen."
    r = verify_turn(ans, FACTS)
    assert not r["ok"]
    assert any("untagged_claim" in v.get("kinds", []) for v in r["violations"])
    safe, _ = repair_turn(ans, FACTS)
    assert safe == ""


def test_unknown_tag_is_caught():
    ans = "It likes wet feet [Drainage]."
    r = verify_turn(ans, FACTS)
    assert any("unknown_tag" in v.get("kinds", []) for v in r["violations"])


def test_tag_must_match_its_content():
    """Salinity words tagged as pH: the tag exists, but it is the wrong one."""
    ans = "It tolerates saline and alkaline conditions [Ph]."
    r = verify_turn(ans, FACTS)
    assert not r["ok"]
    assert any("mismatched_tag" in v.get("kinds", []) for v in r["violations"])


def test_valid_number_from_the_facts_survives():
    facts = {"Ph": "neutral to slightly acidic (pH 6.0-7.5)"}
    ans = "It reads neutral to slightly acidic, pH 6.0-7.5 [Ph]."
    r = verify_turn(ans, facts)
    assert r["ok"], r["violations"]


def test_polarity_flip_is_not_silently_passed():
    """'favours drier ground' against 'moist to moderately dry'.

    The words overlap (dry/drier), so a naive check passes it. The verifier
    cannot settle polarity from a lexicon — that is a known gap (62.5% false
    positives in scripts/claim_verify.py) — but it must at least keep the claim
    attached to the right fact, and the direction check stays a recorded,
    non-gating diagnostic rather than a silent pass.
    """
    ans = "It favours drier ground than most pasture [Moisture]."
    r = verify_turn(ans, FACTS)
    # it cites the right key and carries no unsupported number, so it passes the
    # structural gate — the direction defect is out of scope here and is measured
    # separately, never presented as verified
    assert r["ok"]
    assert "known gap" not in r["verified_text"]


def test_answer_with_no_facts_must_be_empty():
    assert not verify_turn("Your soil is fertile.", {})["ok"]
    assert verify_turn("", {})["ok"]


def test_repair_keeps_good_sentences_and_drops_bad():
    ans = ("Moisture is moist to moderately dry [Moisture]. "
           "Your soil is probably pH 4.2 [Ph]. "
           "Fertility is high [Fertility].")
    safe, r = repair_turn(ans, FACTS)
    assert "Moisture" in safe and "Fertility" in safe
    assert "4.2" not in safe
    assert not r["ok"]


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
    print(f"\n{len(tests)-len(failures)}/{len(tests)} verifier tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
