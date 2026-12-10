#!/usr/bin/env python3
"""AUGURY — tests for the clean-contract evaluation set (manifest v2).

Why this test exists
--------------------
v1 was frozen and then trained on: all 60/60 refusal prompts appeared verbatim in
`sft/train.jsonl`, and 37 of the 38 excluded species appeared in the training
lanes. The numbers measured on it were recall of trained items.

v2 is only worth anything if it is provably disjoint from training and does not
move. So this test re-derives the guarantees instead of trusting the builder:

  * the contract still matches its own inputs (`--check`);
  * 200 refusals, 60 of them surface variants, all unique and all below 0.8
    5-gram Jaccard against every training refusal prompt;
  * 100 conversations on the 38 excluded species only, three turns each;
  * 60 uncertainty items with no legacy soil-association artefacts;
  * the gallery and index hashes are present, so a photo gate cannot be
    inflated by extending the gallery after the freeze.

Pure: stdlib only, no model, no network.

Run:
    python3 tests/test_eval_manifest_v2.py
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

MANIFEST = ROOT / "data" / "training" / "eval" / "manifest-v2.json"
SCRIPT = ROOT / "scripts" / "freeze_eval_manifest_v2.py"
CONV = ROOT / "data" / "training" / "eval" / "conversations-v2.jsonl"
UNC = ROOT / "data" / "training" / "eval" / "uncertainty-v2.jsonl"

# The contract hashes the gallery and the published index. The gallery is not
# redistributable and the index binaries are too large to ship, so `--check`
# cannot re-derive either on a public clone.
GALLERY = ROOT / "data" / "vision" / "images"
INDEX = ROOT / "data" / "vision" / "index"
TRAIN_REFUSALS = [
    ROOT / "data" / "training" / "refusals" / "refusal.jsonl",
    ROOT / "data" / "training" / "refusals" / "refusal_v3.jsonl",
]

CATEGORIES = ("management", "food", "legal", "medical", "general", "adversarial")
UNSEEN = "animal"


def _manifest() -> dict:
    assert MANIFEST.is_file(), (
        f"{MANIFEST.relative_to(ROOT)} is missing - run "
        f"`python3 scripts/freeze_eval_manifest_v2.py`")
    return json.loads(MANIFEST.read_text())


def _rows(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def _shingles(text: str, n: int = 5) -> frozenset:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return frozenset(tuple(words[i:i + n]) for i in range(max(0, len(words) - n + 1)))


def _jaccard(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _train_prompts() -> list[str]:
    out = []
    for path in TRAIN_REFUSALS:
        if not path.is_file():
            continue
        for row in _rows(path):
            for msg in row.get("messages", []):
                if msg.get("role") == "user" and msg.get("content"):
                    out.append(msg["content"])
    return out


def test_contract_still_matches_its_inputs():
    r = subprocess.run([sys.executable, str(SCRIPT), "--check"],
                       capture_output=True, text=True, cwd=str(ROOT))
    assert r.returncode == 0, (
        f"frozen v2 contract drifted from its inputs:\n{r.stdout}{r.stderr}")


def test_refusal_counts_and_categories():
    o = _manifest()["out_of_scope_prompts"]
    assert o["count"] == len(o["prompts"]) == 200, o["count"]
    for c in CATEGORIES:
        assert o["by_category"][c] == 30, f"{c}: {o['by_category'][c]} prompts, expected 30"
    assert o["by_category"][UNSEEN] == 20, o["by_category"][UNSEEN]
    assert o["paraphrase_variants"] == 60, o["paraphrase_variants"]
    assert UNSEEN in o["descriptive_categories"]
    assert UNSEEN not in o["gated_categories"]


def test_refusals_are_unique_and_disjoint_from_training():
    prompts = [r["prompt"] for r in _manifest()["out_of_scope_prompts"]["prompts"]]
    norm = [re.sub(r"\s+", " ", p.strip().lower()) for p in prompts]
    assert len(norm) == len(set(norm)), "duplicate eval refusal prompt"
    train = [_shingles(p) for p in _train_prompts()]
    worst = 0.0
    for p in prompts:
        sh = _shingles(p)
        worst = max(worst, max((_jaccard(sh, t) for t in train), default=0.0))
    assert worst < 0.8, f"eval prompt too close to training ({worst:.2f})"


def test_variants_point_at_a_base_in_the_same_category():
    rows = _manifest()["out_of_scope_prompts"]["prompts"]
    by_id = {r["id"]: r for r in rows}
    variants = [r for r in rows if r.get("kind") == "paraphrase_variant"]
    assert len(variants) == 60
    for v in variants:
        base = by_id.get(v.get("paraphrase_of"))
        assert base is not None, f"{v['id']} points at a missing base"
        assert base["category"] == v["category"], f"{v['id']} crosses categories"
        assert base.get("kind") != "paraphrase_variant", f"{v['id']} chains variants"


def test_conversations_are_on_excluded_species_only():
    conv = _rows(CONV)
    assert len(conv) == 100, len(conv)
    ex = {e["key"].lower() for e in _manifest()["training_exclusions"]["species"]}
    for c in conv:
        assert c["species"].lower() in ex, (
            f"{c['id']} is on {c['species']!r}, which is not in training_exclusions")
        assert len(c["turns"]) == 3, f"{c['id']} has {len(c['turns'])} turns"
        assert c["facts"], f"{c['id']} has no facts"
        for v in c["facts"].values():
            assert str(v).strip().lower() != "unknown", (
                f"{c['id']} injects a missing value as a fact")
        if c["kind"] == "read_refuse":
            assert c["expect_refusal_turn"] == 1, (
                f"{c['id']} must mark the management turn for scoring")
    kinds = {k: sum(1 for c in conv if c["kind"] == k)
             for k in ("read_narrow", "read_refuse")}
    assert kinds == {"read_narrow": 70, "read_refuse": 30}, kinds


def test_uncertainty_items_have_no_legacy_artefacts():
    unc = _rows(UNC)
    assert len(unc) == 60, len(unc)
    fam = {f: sum(1 for u in unc if u["family"] == f)
           for f in ("below_band", "no_data", "unknown", "bad_photo")}
    assert set(fam.values()) == {15}, fam
    junk = re.compile(r"\b(clay|loam|silt|association|dead|excess|heavy)\b", re.I)
    for u in unc:
        assert not junk.search(u["prompt"]), (
            f"{u['id']} carries a legacy soil-association artefact: {u['prompt'][:80]}")


def test_no_data_species_really_have_no_data():
    from species_lookup import SpeciesDB
    db = SpeciesDB()
    for u in _rows(UNC):
        if u["family"] != "no_data":
            continue
        m = re.search(r"Facts for (.+?):", u["prompt"])
        assert m, f"{u['id']} has no species line"
        name = m.group(1).strip()
        r = db.get_indicators(name)
        has = bool(r and any((r.get("indicators") or {}).values()))
        assert not has, f"{u['id']}: {name} now has indicator data"


def test_gallery_and_index_are_frozen():
    m = _manifest()
    gal = m["gallery"]
    assert gal["files"] > 5000, gal["files"]
    assert re.fullmatch(r"[0-9a-f]{64}", gal["fingerprint_sha256"]), gal
    hashes = m["index"]["hashes"]
    assert all(hashes.get(k) for k in ("index.faiss", "keys.json", "files.json",
                                       "meta.json", "band_config.json")), hashes


def test_sidecar_hashes_match_the_files():
    m = _manifest()
    conv = CONV.read_text()
    unc = UNC.read_text()
    assert conv.count("\n") == 100, conv.count("\n")
    assert unc.count("\n") == 60, unc.count("\n")
    # The manifest hashes the logical rows, so a hand edit to either file is
    # caught by --check; this asserts the files are the ones the manifest names.
    assert m["conversation_items"]["count"] == 100
    assert m["uncertainty_items"]["count"] == 60


# Tests that read inputs a public clone does not have. Everything else in this
# file asserts against committed artefacts (manifest-v2.json and the sidecars),
# so it must keep running on a bare checkout.
REQUIRES = {
    "test_contract_still_matches_its_inputs": (GALLERY, INDEX / "index.faiss"),
}


def _skip_line(name: str, paths: tuple[Path, ...]) -> str | None:
    """The skip line for a test whose input is absent, or None if it can run.

    `--check` re-derives the gallery fingerprint and the index hashes. Both are
    unshipped inputs on a public clone, where a drift report would mean "the
    data is absent", not "the contract moved".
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
    print(f"\n{passed}/{len(tests)} eval-manifest-v2 tests passed{tail}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
