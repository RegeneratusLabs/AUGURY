#!/usr/bin/env python3
"""AUGURY — tests for gallery sidecar integrity and backfill.

Context
-------
`pull_inaturalist.py` clears and rewrites each species' `sources.jsonl` on a run
and re-derives the entry list from files already on disk. An interrupted and
restarted run therefore left 21 images present but unrecorded across 5 species.
The sidecar is the record that would gate any dataset publication, so the
important property is not "the files exist" but "every file has a provenance
entry, and no licence was invented to get there".

The rule under test: a licence is either *recovered from corroborating evidence*
(an exact photo_id match elsewhere in the gallery) or explicitly marked
`requires_verification`. It is never guessed.

Pure and offline. Run:
    .venv-augury/bin/python tests/test_sidecars.py
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import backfill_sidecars as bs  # noqa: E402
from backfill_sidecars import (  # noqa: E402
    IMAGES, INAT_NAME_RE, _images, _sidecar_entries, build_photo_index, collect,
)

IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")


def _all_sidecar_entries():
    for sp in sorted(IMAGES.iterdir()):
        if sp.is_dir():
            for e in _sidecar_entries(sp / "sources.jsonl"):
                yield sp.name, e


def test_every_gallery_image_has_a_sidecar_entry():
    """No image may be present without a provenance record."""
    missing = []
    for sp in sorted(IMAGES.iterdir()):
        if not sp.is_dir():
            continue
        imgs = set(_images(sp))
        if not imgs:
            continue
        have = {e.get("file") for e in _sidecar_entries(sp / "sources.jsonl")}
        gap = imgs - have
        if gap:
            missing.append((sp.name, sorted(gap)[:3], len(gap)))
    assert missing == [], f"{len(missing)} species still have unrecorded images: {missing[:5]}"


def test_backfill_is_idempotent():
    """A second pass must find nothing to do."""
    assert collect() == {}, "backfill would re-append entries"


def test_no_licence_was_invented():
    """Every entry either has a licence or is explicitly marked unresolved."""
    bad = []
    for sp, e in _all_sidecar_entries():
        if "file" not in e:
            continue
        lic = e.get("license")
        status = e.get("license_status")
        if lic in (None, "", "unverified"):
            if status != "requires_verification":
                bad.append((sp, e.get("file"), lic, status))
        elif not isinstance(lic, str) or not lic.strip():
            bad.append((sp, e.get("file"), lic, status))
    assert bad == [], f"entries with an ambiguous licence: {bad[:5]}"


def test_recovered_licences_cite_their_evidence():
    """A 'recovered' licence must name where it came from."""
    for sp, e in _all_sidecar_entries():
        if e.get("license_status") == "recovered":
            assert e.get("recovered_from"), (
                f"{sp}/{e.get('file')} claims a recovered licence with no evidence"
            )
            src = e["recovered_from"]
            assert src.get("species") and src.get("file"), (
                f"{sp}/{e.get('file')} has incomplete recovery evidence: {src}"
            )


def test_unverified_entries_are_actionable():
    """An unresolved entry must carry enough to verify it in one call."""
    for sp, e in _all_sidecar_entries():
        if e.get("license_status") == "requires_verification":
            assert e.get("photo_id"), f"{sp}/{e.get('file')} has no photo_id"
            assert e.get("verify_url", "").startswith("https://"), (
                f"{sp}/{e.get('file')} has no verify_url"
            )
            assert str(e["photo_id"]) in e["verify_url"], (
                f"{sp}/{e.get('file')} verify_url does not reference its photo_id"
            )


def test_inaturalist_filenames_are_parseable():
    """The backfill depends on the puller's <taxon>_<photo>.jpg contract."""
    sample = "557826_682686807.jpg"
    m = INAT_NAME_RE.match(sample)
    assert m, f"{sample!r} does not match the filename contract"
    assert m.group(1) == "557826" and m.group(2) == "682686807"
    # a deepweeds name must NOT match (different provenance)
    assert INAT_NAME_RE.match("dw_20170706-110255-0.jpg") is None


def _cross_species_photo_ids() -> dict:
    """photo_id -> species keys it is recorded under, for ids seen more than once.

    A photo_id recorded under two keys is the corroborating evidence the
    backfill uses to recover a licence for an unrecorded image.
    """
    seen: dict = {}
    for sp in sorted(IMAGES.iterdir()):
        if not sp.is_dir():
            continue
        for e in _sidecar_entries(sp / "sources.jsonl"):
            pid = e.get("photo_id")
            if pid:
                seen.setdefault(pid, set()).add(sp.name)
    return {pid: keys for pid, keys in seen.items() if len(keys) > 1}


def _mini_corpus(root: Path) -> None:
    """Write a two-species gallery with the puller's layout and sidecars.

    `alpha species` holds an inaturalist-named image that no sidecar records — the
    interrupted-run defect the backfill exists to repair. Its photo_id is recorded
    under a different species key, which is the corroboration that lets the
    licence be recovered instead of guessed.
    """
    orphan_sp = root / "alpha species"
    corrobor_sp = root / "beta species"
    orphan_sp.mkdir(parents=True)
    corrobor_sp.mkdir(parents=True)
    for d, name in ((orphan_sp, "111_9001.jpg"), (orphan_sp, "111_9002.jpg"),
                    (corrobor_sp, "222_9001.jpg")):
        (d / name).write_bytes(b"")           # content is irrelevant to the backfill
    (orphan_sp / "sources.jsonl").write_text(
        json.dumps({"photo_id": 9002, "file": "111_9002.jpg", "license": "cc-by",
                    "source": "inaturalist"}) + "\n"
    )
    (corrobor_sp / "sources.jsonl").write_text(
        json.dumps({"photo_id": 9001, "file": "222_9001.jpg", "license": "cc-by",
                    "source": "inaturalist"}) + "\n"
    )


def test_photo_index_detects_corroboration():
    """The recovery mechanism itself: same photo_id recorded under another key.

    Runs the real `build_photo_index` / `collect` against a temporary mini-corpus
    so the mechanism is pinned without depending on any particular gallery byte.
    The historical case (agrostis capillaris' orphans corroborated by an image
    filed under agrostis tenuis) is not in the re-pulled gallery and must not be
    the only thing this test can assert.
    """
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _mini_corpus(root)
        saved = bs.IMAGES
        bs.IMAGES = root
        try:
            index = bs.build_photo_index()
            assert index, "expected a non-empty photo_id index"
            assert 9001 in index, (
                f"photo_id recorded under another species was not indexed: {index}"
            )
            lic, sp, file = index[9001]
            assert lic == "cc-by", f"corroborating record lost its licence: {index[9001]}"
            assert sp == "beta species" and file == "222_9001.jpg", (
                f"corroboration is attributed to the wrong record: {index[9001]}"
            )

            plan = bs.collect()
        finally:
            bs.IMAGES = saved

    # the orphan is resolved *from the corroborating record*, with its evidence named
    entries = plan.get("alpha species", [])
    orphan = [e for e in entries if e.get("file") == "111_9001.jpg"]
    assert len(orphan) == 1, f"orphan was not planned for backfill: {plan}"
    e = orphan[0]
    assert e["license"] == "cc-by", f"licence was not recovered: {e}"
    assert e["license_status"] == "recovered", f"licence not marked recovered: {e}"
    assert e["recovered_from"] == {"species": "beta species", "file": "222_9001.jpg"}, (
        f"recovery does not cite its evidence: {e}"
    )
    assert e["verify_url"].endswith("/9001"), f"verify_url is wrong: {e}"
    # ... and the recorded image is not re-planned
    assert [x.get("file") for x in entries] == ["111_9001.jpg"], (
        f"backfill would touch an already-recorded image: {entries}"
    )


def test_real_gallery_corroboration_is_detected():
    """If the live pool still has a corroboration case, the index must see it."""
    dups = _cross_species_photo_ids()
    if not dups:
        return  # nothing in this pool to assert; the mechanism test above stands
    index = build_photo_index()
    assert index, "expected a non-empty photo_id index"
    corroborated = {pid: keys for pid, keys in dups.items() if index.get(pid)}
    assert corroborated, (
        f"{len(dups)} photo_ids are recorded under two species keys but none is in "
        f"the photo index, e.g. {list(dups.items())[:3]}"
    )
    pid = sorted(corroborated, key=str)[0]
    keys = corroborated[pid]
    lic, sp, _f = index[pid]
    assert lic, f"corroborating record {pid} ({sorted(keys)}) should carry a licence"
    assert sp in keys, f"{pid} attributed to {sp!r}, not one of {sorted(keys)}"


def test_sidecar_entries_are_valid_json_lines():
    for sp in sorted(IMAGES.iterdir()):
        if not sp.is_dir():
            continue
        sc = sp / "sources.jsonl"
        if not sc.exists():
            continue
        for i, ln in enumerate(sc.read_text().splitlines(), 1):
            if not ln.strip():
                continue
            try:
                json.loads(ln)
            except json.JSONDecodeError as e:
                raise AssertionError(f"{sp.name}/sources.jsonl line {i} is invalid JSON: {e}") from e


# Tests that walk the unshipped gallery (`sources.jsonl` lives inside it). The
# filename-contract and mini-corpus tests build their own fixture, so they keep
# running on a bare checkout.
REQUIRES = {
    "test_every_gallery_image_has_a_sidecar_entry": (IMAGES,),
    "test_backfill_is_idempotent": (IMAGES,),
    "test_no_licence_was_invented": (IMAGES,),
    "test_recovered_licences_cite_their_evidence": (IMAGES,),
    "test_unverified_entries_are_actionable": (IMAGES,),
    "test_real_gallery_corroboration_is_detected": (IMAGES,),
    "test_sidecar_entries_are_valid_json_lines": (IMAGES,),
}


def _skip_line(name: str, paths: tuple[Path, ...]) -> str | None:
    """The skip line for a test whose input is absent, or None if it can run.

    `data/vision/images` is a 15 GB non-commercial aggregate and is not shipped;
    the backfill judgement is about that gallery's provenance, so with no gallery
    there is nothing to judge.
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
    print(f"\n{passed}/{len(tests)} sidecar tests passed{tail}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
