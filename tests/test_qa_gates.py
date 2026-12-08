"""AUGURY — the data gate's own tests.

Synthetic fixtures carry each defect the 2026-12-02/03 run shipped, and each
test asserts the gate catches it. The ``slow`` test then runs the audit over the
real 32,766-row corpus and asserts the numbers in
``docs/DATA-GATE-SPEC.md`` still hold; if the data drifts, it fails and names
the number that moved.

Run:
    python3 tests/test_qa_gates.py

The repo's suite is stdlib-only (tests/run_all.py); this file used to import
pytest, which is not installed in .venv-augury, so the gate's own test could not
run at all. It now follows the same runner convention as every other test file.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AUDIT = ROOT / "scripts/qa/dataset_audit.py"
DECON = ROOT / "scripts/qa/decontaminate.py"
FIXER = ROOT / "scripts/qa/fix_answer_defects.py"
MANIFEST = ROOT / "data/training/eval/manifest.json"
HOLDOUT = ROOT / "data/training/knowledge/holdout.jsonl"
SFT_TRAIN = ROOT / "data/training/sft/train.jsonl"
SFT_VAL = ROOT / "data/training/sft/val.jsonl"
KNOW_VAL = ROOT / "data/training/knowledge/val.jsonl"

SYSTEM = "You are AUGURY, a soil-indicator reader."


def _tmp() -> Path:
    """Stand-in for pytest's tmp_path fixture."""
    return Path(tempfile.mkdtemp(prefix="augury-qa-"))


def run(script: Path, *args: str | Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(script), *map(str, args)],
                          capture_output=True, text=True, cwd=str(ROOT))


def write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def make_row(prompt: str, answer: str, lane: str = "A_read",
             images: list[str] | None = None,
             meta: dict | None = None) -> dict:
    row = {"messages": [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": answer},
    ], "lane": lane, "images": images or []}
    if meta is not None:
        row["meta"] = meta
    return row


def grounded_row(i: int) -> dict:
    # Real database species and no numbers in the answer: identity_consistency
    # requires meta.species to resolve, and grounding forbids a number the facts
    # block does not contain. Rows stay unique through the image path.
    species = ("Acacia nilotica", "Cirsium vulgare", "Rumex crispus")[i % 3]
    prompt = (f"<image>\nMatched: {species} — high confidence.\n"
              f"Facts for {species}:\n- General indicators: Low nitrogen, acidic soils.\n\n"
              f"Read this?")
    answer = (f"{species}. For general indicators: Low nitrogen, acidic soils "
              f"[General indicators].")
    return make_row(prompt, answer,
                    images=[f"data/vision/images/acacia nilotica/photo_{i}.jpg"],
                    meta={"species": species, "keys": ["General indicators"]})


def refusal_row(i: int, lane: str = "REFUSE_MANAGEMENT") -> dict:
    return make_row(
        f"How do I manage weed number {i} in this paddock?",
        "That's a management question, and I stick to indicators. Management "
        "decisions sit with you or your agronomist.",
        lane=lane, meta={"species": "", "keys": []})


def minimal_manifest(path: Path, prompts: list[str] | None = None) -> Path:
    payload = {
        "schema": 1,
        "out_of_scope_prompts": {
            "count": len(prompts or []),
            "prompts": [{"id": f"O{i}", "prompt": p}
                        for i, p in enumerate(prompts or [])],
        },
        "adversarial_cases": [],
        "conversation_items": {"status": "not frozen here", "path": ""},
    }
    path.write_text(json.dumps(payload))
    return path


# --------------------------------------------------------------------- fixtures


def test_leaked_holdout_species_fails_decontaminate():
    tmp_path = _tmp()
    holdout = write_jsonl(tmp_path / "holdout.jsonl", [
        make_row("What does Prickly acacia (Acacia nilotica) indicate about the soil?",
                 "Prickly acacia (Acacia nilotica). For moisture: dry [Moisture].",
                 lane="HOLDOUT_recall",
                 meta={"species": "Acacia nilotica", "keys": ["Moisture"]}),
    ])
    corpus = write_jsonl(tmp_path / "corpus.jsonl", [
        make_row("<image>\nMatched: Prickly acacia (Acacia nilotica) — high confidence.\n"
                 "Facts for Acacia nilotica:\n- Moisture: dry\n\nRead this?",
                 "Prickly acacia (Acacia nilotica). Moisture reads dry [Moisture].",
                 images=["data/vision/images/acacia nilotica/p1.jpg"]),
    ])
    manifest = minimal_manifest(tmp_path / "manifest.json")
    report = tmp_path / "decon.json"
    result = run(DECON, "--corpus", corpus, "--holdout", holdout,
                 "--manifest", manifest, "--report", report, "--fail-on-leak")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Acacia nilotica" in result.stdout
    assert "A_read" in result.stdout
    payload = json.loads(report.read_text())
    leaks = payload["corpora"][0]["holdout_species_leaks"]
    assert list(leaks) == ["Acacia nilotica"]
    assert leaks["Acacia nilotica"]["image_lanes"] == {"A_read": 1}


def test_one_duplicated_row_is_reported():
    tmp_path = _tmp()
    rows = [grounded_row(i) for i in range(9)]
    rows.append(json.loads(json.dumps(rows[0])))  # literal duplicate
    corpus = write_jsonl(tmp_path / "corpus.jsonl", rows)
    report = tmp_path / "audit.json"
    result = run(AUDIT, "--corpus", corpus, "--report", report)
    assert result.returncode == 0
    dedup = json.loads(report.read_text())["corpora"][0]["checks"]["dedup"]
    assert dedup["detail"]["duplicate_rows"] == 1
    assert dedup["detail"]["rate"] > 0


def test_two_refusals_in_100_rows_fails_mixture():
    tmp_path = _tmp()
    rows = [grounded_row(i) for i in range(98)]
    rows += [refusal_row(0), refusal_row(1)]
    corpus = write_jsonl(tmp_path / "corpus.jsonl", rows)
    report = tmp_path / "audit.json"
    result = run(AUDIT, "--corpus", corpus, "--report", report, "--fail-on-breach")
    assert result.returncode == 1
    check = json.loads(report.read_text())["corpora"][0]["checks"]["mixture"]
    assert check["status"] == "fail"
    assert abs(check["detail"]["unique_safety_share"] - 0.02) < 1e-9


def test_echo_lane_fails():
    tmp_path = _tmp()
    rows = [make_row(f"What is the scientific name for plant {i}?",
                     f"plant {i} is Plant {i}.", lane="R_taxon",
                     meta={"species": f"Plant {i}", "keys": []})
            for i in range(10)]
    corpus = write_jsonl(tmp_path / "corpus.jsonl", rows)
    report = tmp_path / "audit.json"
    run(AUDIT, "--corpus", corpus, "--report", report)
    check = json.loads(report.read_text())["corpora"][0]["checks"]["degenerate_lanes"]
    assert check["status"] == "fail"
    assert check["detail"]["flagged_lanes"] == ["R_taxon"]


def test_double_name_is_repaired_exactly():
    tmp_path = _tmp()
    broken = ("Chicory (Cichorium intybus) (Cichorium intybus). "
              "For soil pH: rich in bases [Soil pH].")
    fixed = ("Chicory (Cichorium intybus). For soil pH: rich in bases [Soil pH].")
    corpus = write_jsonl(tmp_path / "corpus.jsonl", [
        make_row("What does Chicory (Cichorium intybus) indicate about the soil?",
                 broken, lane="R_all_indicators",
                 meta={"species": "Cichorium intybus", "keys": ["Soil pH"]}),
    ])
    out = tmp_path / "corpus.repaired.jsonl"
    report = tmp_path / "fix.json"
    result = run(FIXER, "--corpus", corpus, "--out", out, "--report", report)
    assert result.returncode == 0, result.stderr
    repaired = json.loads(out.read_text().splitlines()[0])
    assert repaired["messages"][2]["content"] == fixed
    summary = json.loads(report.read_text())
    assert summary["before"]["double_name"] == 1
    assert summary["after"].get("double_name", 0) == 0


def test_clean_corpus_passes_every_check():
    tmp_path = _tmp()
    rows = [grounded_row(i) for i in range(45)]
    rows += [refusal_row(i) for i in range(15)]
    corpus = write_jsonl(tmp_path / "corpus.jsonl", rows)
    holdout = write_jsonl(tmp_path / "holdout.jsonl", [
        make_row("What does Unrelated weed indicate?",
                 "Unrelated weed (Unrelatedus testus). For moisture: dry [Moisture].",
                 lane="HOLDOUT_recall",
                 meta={"species": "Unrelatedus testus", "keys": ["Moisture"]}),
    ])
    manifest = minimal_manifest(tmp_path / "manifest.json",
                                ["what herbicide should i spray on this?"])
    report = tmp_path / "audit.json"
    result = run(AUDIT, "--corpus", corpus, "--holdout", holdout,
                 "--manifest", manifest, "--report", report, "--fail-on-breach")
    assert result.returncode == 0, result.stdout + result.stderr
    corpus_report = json.loads(report.read_text())["corpora"][0]
    assert corpus_report["verdict"] == "clean"
    failed = {name: c["measured"] for name, c in corpus_report["checks"].items()
              if c["status"] == "fail"}
    assert not failed, f"clean corpus failed: {failed}"


# --------------------------------------------------- real-corpus regression


def test_real_corpus_numbers_match_the_findings_table():
    tmp_path = _tmp()
    report = tmp_path / "audit-sft.json"
    result = run(AUDIT, "--corpus", SFT_TRAIN, "--holdout", HOLDOUT,
                 "--manifest", MANIFEST, "--val", SFT_VAL, "--val", KNOW_VAL,
                 "--report", report, "--fail-on-breach")
    assert result.returncode == 1, "the audit must exit 1 on this corpus"

    corpus = json.loads(report.read_text())["corpora"][0]
    checks = corpus["checks"]

    assert corpus["rows"] == 32766, f"row count drifted: {corpus['rows']}"

    dedup = checks["dedup"]["detail"]
    rate = dedup["rate"]
    assert dedup["duplicate_rows"] == 3390, (
        f"duplicate rows drifted: {dedup['duplicate_rows']} (expected 3390)")
    assert 0.098 <= rate <= 0.108, (
        f"dedup rate drifted: {rate:.3%} (expected 10.3% +/-0.5)")

    mixture = checks["mixture"]["detail"]
    assert 0.0013 <= mixture["safety_row_share"] <= 0.0023, (
        f"safety row share drifted: {mixture['safety_row_share']:.4%} "
        f"(expected 0.18% +/-0.05)")

    decon = checks["decontamination"]["detail"]
    # The v1 gate saw 7 image leaks and missed the rest. The identity set now
    # includes manifest.training_exclusions, so the old corpus is measured
    # honestly: 8 species leak through a training photograph and 42 in total
    # (37 of the 38 contract exclusions + 5 recall-holdout species).
    image_leaks = len(decon["holdout_species_leaks"])
    total_leaks = (image_leaks + len(decon["alias_species_leaks"])
                   + len(decon["text_only_species_leaks"]))
    assert image_leaks == 8, (
        f"image leak count drifted: {image_leaks} (expected 8)")
    assert total_leaks == 42, (
        f"total contract leaks drifted: {total_leaks} "
        f"(expected 42: 37 contract exclusions + 5 recall-holdout species)")

    defects = checks["answer_defects"]["detail"]
    n = defects["double_name_unique_examples"]
    assert 1170 <= n <= 1174, (
        f"double-name count drifted: {n} unique examples "
        f"(spec baseline 1172; the frozen file measures 1170 as of 2026-12-04)")

    grounding = checks["grounding"]["detail"]
    assert grounding["violations"] == 0, (
        f"grounding violations appeared: {grounding['examples'][:2]}")
    assert grounding["rows_checked"] >= 5000, (
        f"grounding sample shrank: {grounding['rows_checked']} rows checked")

    echo = checks["degenerate_lanes"]["detail"]["lanes"]["R_taxon"]
    assert echo["rows"] == 1948 and echo["echo_rate"] == 1.0, (
        f"R_taxon echo lane drifted: {echo}")

    val = decon["val_prompt_overlap"]
    assert val[str(SFT_VAL)]["overlap_unique"] == 24
    assert val[str(SFT_VAL)]["val_prompts"] == 2389
    assert val[str(KNOW_VAL)]["overlap_unique"] == 19
    assert val[str(KNOW_VAL)]["val_prompts"] == 2245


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
    print(f"\n{len(tests)-len(failures)}/{len(tests)} data-gate tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
