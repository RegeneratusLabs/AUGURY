#!/usr/bin/env python3
"""AUGURY — tests for the local gallery/query split.

The defect these tests exist to prevent
---------------------------------------
The pool files some photographs under more than one species directory, because
the puller used alias keys (`barley grass/` and `hordeum leporinum/` hold the
same bytes). A split drawn per directory put the same photograph in the gallery
under one name and in the query set under the other, so 30 "held-out" queries
were scoring against themselves at similarity 1.000 and the top-1 number was
78.34% instead of 76.45%.

The generator (`scripts/build_local_split.py`) now refuses to write such a split.
These tests assert the refusal actually holds in the committed artefact, and that
the split is reproducible from the tracked generator rather than being a frozen
file nobody can regenerate.

Pure: stdlib only, no model, no network.

Run:
    .venv-augury/bin/python tests/test_local_split.py
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPLIT = ROOT / "data" / "vision" / "local_split.json"
GENERATOR = ROOT / "scripts" / "build_local_split.py"
MANIFEST = ROOT / "data" / "training" / "eval" / "manifest.json"

# The split names files inside the gallery, which is a 15 GB non-commercial
# aggregate and is not shipped. The split itself is committed; the bytes it
# points at are not.
IMAGES = ROOT / "data" / "vision" / "images"


def _split() -> dict:
    assert SPLIT.is_file(), f"{SPLIT.relative_to(ROOT)} missing — run scripts/build_local_split.py"
    return json.loads(SPLIT.read_text())


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rels(doc: dict, which: str) -> list[str]:
    return [r for v in doc["species"].values() for r in v[which]]


def test_split_is_regenerable_from_the_tracked_generator():
    """The seed is only meaningful if the code that used it is in the tree.

    Regenerates into a temp file and compares bytes. A mismatch means the
    committed split was hand-edited or built by something other than the
    generator.
    """
    assert GENERATOR.is_file(), "the split generator is not tracked"
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "split.json"
        r = subprocess.run(
            [sys.executable, str(GENERATOR), "--out", str(out)],
            capture_output=True, text=True, cwd=str(ROOT))
        assert r.returncode == 0, f"generator failed:\n{r.stdout}{r.stderr}"
        assert out.read_bytes() == SPLIT.read_bytes(), (
            "committed split does not match a fresh build from the generator — "
            "it was edited by hand or the generator changed without a rebuild"
        )


def test_no_photograph_is_on_both_sides():
    """The leak that inflated the previous measurement: same bytes, two names."""
    doc = _split()
    images = ROOT / doc["images_dir"]
    gallery = {_sha(images / r) for r in _rels(doc, "gallery")}
    queries = {_sha(images / r) for r in _rels(doc, "queries")}
    overlap = gallery & queries
    assert not overlap, (
        f"{len(overlap)} photograph(s) are in both the gallery and the queries — "
        f"those queries would match themselves (e.g. {sorted(overlap)[:2]})"
    )


def test_every_listed_file_exists():
    doc = _split()
    images = ROOT / doc["images_dir"]
    missing = [r for r in _rels(doc, "gallery") + _rels(doc, "queries")
               if not (images / r).is_file()]
    assert not missing, f"{len(missing)} listed file(s) do not exist: {missing[:5]}"


def test_queries_are_bounded_per_species():
    """Two per species, and a species is never left with queries but no gallery
    (that would make it unanswerable by construction)."""
    doc = _split()
    for key, v in doc["species"].items():
        assert len(v["queries"]) <= 2, f"{key}: {len(v['queries'])} queries"
        if v["queries"]:
            assert v["gallery"], f"{key} has queries but no gallery images"


def test_quarantined_groups_are_not_queries():
    """A photograph whose copies disagree about the species has no trustworthy
    label, so it is excluded from the split entirely — not scored, and not put
    in the gallery where its label would be trusted by the retriever."""
    doc = _split()
    listed = set(_rels(doc, "gallery")) | set(_rels(doc, "queries"))
    for q in doc["content"]["quarantined"]:
        leaked = set(q["files"]) & listed
        assert not leaked, (
            f"quarantined label-conflict photo appears in the split: {sorted(leaked)}"
        )
        assert len(q["canonical_labels"]) > 1


def test_counts_match_the_lists():
    doc = _split()
    c = doc["counts"]
    assert c["gallery"] == len(_rels(doc, "gallery")), "counts.gallery disagrees with the lists"
    assert c["queries"] == len(_rels(doc, "queries")), "counts.queries disagrees with the lists"
    assert c["content_hashes_in_both"] == 0
    assert c["unique_images"] == c["files_on_disk"] - c["redundant_copies"]
    # every unique photograph is accounted for exactly once
    assert c["unique_images"] == c["gallery"] + c["queries"] + c["quarantined_images"], (
        f"{c['unique_images']} unique images but {c['gallery']} + {c['queries']} + "
        f"{c['quarantined_images']} accounted for"
    )


def test_split_is_hashed_into_the_eval_contract():
    """If the held-out set can change without the frozen contract noticing, the
    contract is decorative."""
    if not MANIFEST.is_file():
        return
    manifest = json.loads(MANIFEST.read_text())
    recorded = manifest.get("inputs", {}).get("hashes", {}).get("local_split.json")
    assert recorded, "manifest does not hash local_split.json"
    assert recorded == _sha(SPLIT), (
        "local_split.json changed since the eval contract was frozen — "
        "re-run scripts/freeze_eval_manifest.py deliberately"
    )


# Tests that read files inside the unshipped gallery. Everything else in this
# file asserts against the committed split and manifest, so it must keep running
# on a bare checkout.
REQUIRES = {
    "test_split_is_regenerable_from_the_tracked_generator": (IMAGES,),
    "test_no_photograph_is_on_both_sides": (IMAGES,),
    "test_every_listed_file_exists": (IMAGES,),
}


def _skip_line(name: str, paths: tuple[Path, ...]) -> str | None:
    """The skip line for a test whose input is absent, or None if it can run.

    The generator rebuilds from `data/vision/images`, and these tests hash or stat
    the files it names. On a public clone the gallery is absent, so a failure
    would report the captured bytes as missing, not the code.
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
    print(f"\n{passed}/{len(tests)} split tests passed{tail}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
