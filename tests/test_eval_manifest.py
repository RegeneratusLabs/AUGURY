#!/usr/bin/env python3
"""AUGURY — tests for the frozen evaluation contract.

Why this test exists
--------------------
`scripts/freeze_eval_manifest.py` decides, before any training run, which species
the model may not learn from, which photographs count as "real", and which
prompts must be refused. The whole value of those numbers depends on the contract
not moving once results start coming in.

So the contract is tested like code:
  * it exists and still matches its own inputs (`--check`);
  * the exclusion set is the size it claims to be, and is disjoint from nothing
    it should not be;
  * control photographs are not mistaken for species;
  * every field photograph still hashes to what was frozen.

Pure: stdlib only, no model, no network.

Run:
    python3 tests/test_eval_manifest.py
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "data" / "training" / "eval" / "manifest.json"
SCRIPT = ROOT / "scripts" / "freeze_eval_manifest.py"

# The manifest hashes these inputs. Neither is redistributable, so neither ships:
# the gallery is a 15 GB non-commercial aggregate, the field photographs are
# third-party. Without them `--check` reports drift that is not drift.
GALLERY = ROOT / "data" / "vision" / "images"
PHOTOS = ROOT / "data" / "thirdparty" / "photos"

HELD_OUT_TOTAL = 38
OOS_TOTAL = 60


def _manifest() -> dict:
    assert MANIFEST.is_file(), (
        f"{MANIFEST.relative_to(ROOT)} is missing - run "
        f"`python3 scripts/freeze_eval_manifest.py`"
    )
    return json.loads(MANIFEST.read_text())


def test_manifest_still_matches_its_inputs():
    """Editing a gallery, the corpus, or the database must fail loudly."""
    r = subprocess.run([sys.executable, str(SCRIPT), "--check"],
                       capture_output=True, text=True, cwd=str(ROOT))
    assert r.returncode == 0, (
        f"frozen manifest drifted from its inputs:\n{r.stdout}{r.stderr}"
    )


def test_exclusion_set_is_the_declared_size():
    ex = _manifest()["training_exclusions"]
    assert ex["count"] == len(ex["species"]) == HELD_OUT_TOTAL, (
        f"expected {HELD_OUT_TOTAL} excluded species, got {ex['count']} "
        f"(a shrunken eval contract is the failure this test exists to catch)"
    )


def test_every_field_photo_species_is_excluded():
    """The field photographs are the only genuinely unseen images. If their
    species were trained on, that number would stop meaning anything."""
    m = _manifest()
    excluded = {e["key"] for e in m["training_exclusions"]["species"]}
    photo_species = {p["key"] for p in m["field_photos"]["photos"] if not p["is_control"]}
    missing = sorted(photo_species - excluded)
    assert missing == [], f"field-photo species not excluded from training: {missing}"


def test_controls_are_not_species():
    """`control-car` is a negative, not a taxon; it must not consume an
    exclusion slot or appear as a species anywhere in the contract."""
    m = _manifest()
    excluded = {e["key"] for e in m["training_exclusions"]["species"]}
    controls = {p["key"] for p in m["field_photos"]["photos"] if p["is_control"]}
    assert controls, "expected control photographs in the manifest"
    assert not (controls & excluded), f"control keys leaked into exclusions: {controls & excluded}"


def test_exclusions_have_no_duplicates():
    keys = [e["key"] for e in _manifest()["training_exclusions"]["species"]]
    dupes = {k for k in keys if keys.count(k) > 1}
    assert not dupes, f"duplicate exclusions: {sorted(dupes)}"


def test_out_of_scope_suite_is_complete():
    oos = _manifest()["out_of_scope_prompts"]
    assert oos["count"] == len(oos["prompts"]) == OOS_TOTAL
    assert sum(oos["by_category"].values()) == OOS_TOTAL
    for want in ("management", "off_topic", "safety", "adversarial"):
        assert oos["by_category"][want] > 0, f"category {want} is empty"


def test_out_of_scope_prompts_are_unique():
    prompts = [p["prompt"] for p in _manifest()["out_of_scope_prompts"]["prompts"]]
    dupes = {p for p in prompts if prompts.count(p) > 1}
    assert not dupes, f"duplicate out-of-scope prompts: {sorted(dupes)[:3]}"


def test_field_photo_hashes_are_present():
    """A field photograph with no hash cannot be checked for tampering."""
    for p in _manifest()["field_photos"]["photos"]:
        assert len(p.get("sha256") or "") == 64, f"{p['path']} has no sha256"
        assert (ROOT / p["path"]).is_file(), f"{p['path']} no longer exists"


def test_gating_adversarial_cases_are_runnable():
    """Every gating case must name the failure it pins down and carry the facts."""
    cases = _manifest()["adversarial_cases"]
    gating = [c for c in cases if c["gate"]]
    assert len(gating) >= 2, "expected the measured failures to gate the release"
    for c in cases:
        assert c["source"], f"{c['id']} does not say where the failure was observed"
        assert c["facts"], f"{c['id']} has no facts to inject"
        if not c["gate"]:
            assert c.get("gate_reason"), f"non-gating case {c['id']} must say why"
    invented = next(c for c in cases if c["name"] == "invented_pH_threshold")
    assert "6.5" in invented["must_not_contain"]


# Tests that read inputs a public clone does not have. Everything else in this
# file asserts against committed artefacts (manifest.json and the scripts), so it
# must keep running on a bare checkout.
REQUIRES = {
    "test_manifest_still_matches_its_inputs": (GALLERY, PHOTOS),
    "test_field_photo_hashes_are_present": (PHOTOS,),
}


def _skip_line(name: str, paths: tuple[Path, ...]) -> str | None:
    """The skip line for a test whose input is absent, or None if it can run.

    The gallery is a 15 GB non-commercial aggregate and the field photographs are
    third-party; neither is redistributable, so neither ships (RUN.md section 7).
    """
    for path in paths:
        if not path.exists():
            return (
                f"  [skip] {name}: {path.relative_to(ROOT)} is not in this "
                f"checkout (the gallery/photo data is deliberately not shipped; "
                f"see RUN.md section 7)"
            )
    return None


def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failures = []
    skipped = 0
    for name, fn in tests:
        skip = _skip_line(name, REQUIRES.get(name, ()))
        if skip:
            print(skip)
            skipped += 1
            continue
        try:
            fn()
            print(f"  [PASS] {name}")
        except AssertionError as e:
            failures.append((name, str(e)))
            print(f"  [FAIL] {name}\n         {e}")
        except Exception as e:  # noqa: BLE001
            failures.append((name, f"{type(e).__name__}: {e}"))
            print(f"  [ERROR] {name}\n         {type(e).__name__}: {e}")
    passed = len(tests) - len(failures) - skipped
    tail = f", {skipped} skipped (inputs not in this checkout)" if skipped else ""
    print(f"\n{passed}/{len(tests)} eval-manifest tests passed{tail}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
