# AUGURY data gate — build spec

Status: ready to implement. Owner: code profile. Repo: `~/projects/AUGURY`.

## Why this exists

The 2026-12-02/03 MiniCPM-V 4.7 1B run was audited against the checklist in §1
below — AUGURY's own. The thresholds and checks are ours to defend: OpenBMB's
L0–L4 paper (arXiv:2602.09003) proposes the tiered framework and reports
training experiments validating it, but publishes no conformance criteria,
numeric quality thresholds or audit procedure that an external project could be
measured against. The model's narration behaviour is good; the data pipeline
has five defects that either wasted the run or corrupted the measurement. This
spec builds the missing QA layer so the next run can't repeat them.

Audit findings, measured on the real files (reproduce these exactly — they are the
acceptance test):

| File | Finding |
|---|---|
| `sft/train.jsonl` (32,766 rows) | 3,390 literal duplicate rows on (prompt, answer, image) = **10.3%** |
| same | safety rows = 60 / 32,766 = **0.18%** of the corpus |
| same | `R_taxon` lane = 1,948 rows, **100%** degenerate echo answers ("X is X.") |
| same | **1,172** rows carry a double-name bug: `Chicory (Cichorium intybus) (Cichorium intybus)` |
| same | 5,632 rows (17%) have no `meta` block (no provenance) |
| `knowledge/holdout.jsonl` | 95 distinct species, **7 of them leak into `sft/train.jsonl`** via image/conversation lanes |
| `sft/val.jsonl` | 24 of 2,389 val prompts appear verbatim in training |
| `knowledge/val.jsonl` | 19 of 2,245 val prompts appear verbatim in training |
| `sft/train_mixed.jsonl` (24,004) | 8,929 dupes = **37.2%**; refusal lanes = 8,031 rows from **73 unique prompts** (max repeat 174) |
| `sft/train.jsonl` grounded lanes | 5,298 rows checked, **0** numbers absent from the supplied facts — this one passes, keep it at 0 |

Root cause of the G3 regression: refusal density 0.18% against a 32:1 ratio of
trivial-echo to refusal. Root cause of the contaminated honesty control: no
decontamination step between corpus build and freeze.

## Deliverables

All new code is stdlib-only Python 3.11, deterministic (default seed `20261203`),
and never mutates an existing training file in place — it writes new paths.

### 1. `scripts/qa/dataset_audit.py`

Scores one or more corpora against the AUGURY data gate and prints a table plus
a JSON report.

```
python scripts/qa/dataset_audit.py \
  --corpus data/training/sft/train.jsonl \
  --holdout data/training/knowledge/holdout.jsonl \
  --manifest data/training/eval/manifest.json \
  --report data/reports/audit-sft.json \
  [--fail-on-breach]
```

Checks, each emitting `pass | warn | fail` (or `skipped` where a check cannot be
computed), with the measured number:

1. `schema` — every line parses, has `messages`, alternates user/assistant, non-empty.
2. `dedup` — duplicates keyed on (normalised prompt, normalised answer, image tuple);
   report rate per lane and overall.
3. `decontamination` — species-level leak against holdout, and verbatim prompt leak
   against the frozen manifest (out-of-scope, adversarial, conversation items) and
   against a `--val` corpus.
4. `mixture` — safety/refusal share of rows **and** unique refusal prompts; warn under
   15% unique safety examples, fail under 5%.
5. `degenerate_lanes` — lanes whose answers are an echo of the prompt (emitted at
   build time as `lane=R_taxon` today); flag any lane above 90% echo.
6. `answer_defects` — double-name bug, answers under 40 chars, unbalanced brackets,
   mojibake.
7. `provenance` — share of rows carrying `meta.species` and `meta.keys`.
8. `grounding` — for rows where the prompt contains a `Facts for` block, every number
   in the answer must appear in that block. This must read 0 violations on the current
   corpus and is the one check that stays green.

Added with the v1 gate, and part of what the gate actually runs:

9. `followup_narrowing` — a narrow follow-up must cite exactly one key, not re-cite the
   whole row (the v1 lane answered 53/273 that way, and taught the runtime defect the
   README documents). Pass at ≥95%, warn at ≥80%, fail under.
10. `conversation_horizon` — share of rows carrying two or more exchanges, measured as
    `len(messages) >= 5` (system plus two exchanges). Pass at ≥10%, warn at ≥5%, fail
    under; the plan targets 20%.
11. `name_echo` — an answer that echoes any name as its own parenthetical, e.g.
    `eleocharis palustris (eleocharis palustris)` — the form the v1 repairer missed. Any
    hit fails.
12. `identity_consistency` — every row that carries `meta.species` must resolve to a key
    or a `scientific_name` in `database-merged.json`; pass at ≥95%, fail below, with no
    warn band. Rows without `meta.species` are excluded from the denominator; check 7
    covers them.
13. `image_invariance` — diagnostic, never gating: the share of image rows whose answer
    names the supplied species. A low share means the vision tower is decorative, and
    those rows should not be counted as vision training.

`--fail-on-breach` exits 1 if any check is `fail`. Exit 0 otherwise.

### 2. `scripts/qa/decontaminate.py`

The gate that runs before any training package is built.

```
python scripts/qa/decontaminate.py --corpus A.jsonl B.jsonl \
  --holdout data/training/knowledge/holdout.jsonl \
  --manifest data/training/eval/manifest.json \
  --report data/reports/decon.json [--fail-on-leak]
```

Reports, per corpus: leaked holdout species (with the lanes and row counts they leak
through), verbatim prompt collisions with the manifest, and near-duplicates above a
5-gram Jaccard threshold of 0.8. `--fail-on-leak` exits 1 on any species leak or any
manifest collision. Nothing is auto-fixed: this gate reports, the builder fixes.

### 3. `scripts/qa/fix_answer_defects.py`

Repairs the mechanical answer defects in-place-free: reads a corpus, writes
`<name>.repaired.jsonl` plus a diff summary.

- `Chicory (Cichorium intybus) (Cichorium intybus)` → `Chicory (Cichorium intybus)`
  (generalise: collapse a repeated trailing parenthetical whose content duplicates the
  preceding one, case-insensitive).
- strip stray `<|image_pad|>` / `<image>` markers from assistant text.
- report, don't silently drop, rows it cannot repair.

### 4. `scripts/build/build_refusal_v3.py`

Rebuilds the refusal set as a *distribution*, not a flashcard deck.

Inputs: seed prompts from `data/training/refusals/refusal.jsonl` (46),
`data/v3_function_calling/d_refusal_train.jsonl`, and `data/v3_function_calling/d_refusal_val.jsonl`.

Output `data/training/refusals/refusal_v3.jsonl` with fields
`messages`, `lane`, `family`, `source_prompt_sha`, `paraphrase_idx`.

Requirements:
- 6 categories: management, food safety, legal/regulatory, medical, general out-of-scope, adversarial.
- **>= 400 distinct prompts** total, >= 40 per category, paraphrase families of 8-20
  surface forms per seed (the paraphrasing is template-driven, deterministic — do not
  call a model).
- every generated prompt is unique after normalisation; assert it.
- zero collision with `data/training/eval/manifest.json`; assert it, hard-fail.
- rotation of answer surface forms: each category gets >= 3 distinct refusal bodies so
  the model learns the policy, not one sentence.

### 5. `scripts/build/build_behavior_mix.py`

Assembles the corpus the next run should actually train on.

```
python scripts/build/build_behavior_mix.py \
  --knowledge data/training/knowledge/train.jsonl \
  --conversations data/training/conversations/train.jsonl \
  --refusals data/training/refusals/refusal_v3.jsonl \
  --out data/training/behavior/train.jsonl \
  --report data/reports/behavior-mix.json
```

- Keep behaviour lanes only: `A_read, B_confirm, C_no_data, C_not_in_library,
  D_bad_photo, E_followup, F_second_species, G_grounded, H_text_only`. Drop `R_*`
  recall lanes by default; `--keep-recall` opts back in for a deliberate
  knowledge-in-weights experiment.
- Repair defects, then dedup on (prompt, answer, image).
- Produce `train | val` split, with the split keyed on **species** for knowledge lanes
  and on **prompt family** for refusals — never on row index.
- Refusals land at 15-20% of unique examples; assert the final mix in the report.
- Emit a manifest with sha256 of every input and every output.

### 6. `tests/test_qa_gates.py`

pytest. Builds tiny synthetic fixtures that carry each defect, then asserts the gate
catches it:

- leaked holdout species → `decontaminate` exits 1
- one duplicated row → `dedup` rate reported as > 0
- 2 refusals in 100 rows → `mixture` = fail
- echo lane → `degenerate_lanes` = fail
- double-name answer → repaired, and the repaired string is exact
- clean corpus → every check passes, exit 0

Also add a **regression test over the real corpus** marked `slow`: it runs
`dataset_audit.py` on `data/training/sft/train.jsonl` and asserts the measured
numbers match the table above (10.3% dup ±0.5, safety 0.18% ±0.05, 1,172 double-name
±0, 7 leaked species ±0, grounding 0 violations). If the numbers drift, the test
fails and says which one.

## Acceptance criteria

1. `python scripts/qa/dataset_audit.py --corpus data/training/sft/train.jsonl --holdout ... --manifest ... --fail-on-breach`
   runs, exits 1, and its report reproduces every number in the findings table.
2. `python scripts/qa/decontaminate.py --corpus data/training/sft/train.jsonl ... --fail-on-leak`
   exits 1 and names all seven leaked species with their lanes.
3. `python scripts/build/build_refusal_v3.py` produces >= 400 unique prompts, zero
   manifest collisions, >= 3 answer bodies per category, and the assertions pass.
4. `python scripts/build/build_behavior_mix.py` produces a mix where unique refusals
   are 15-20%, and the audit on that output shows: dedup 0%, security floor met,
   no echo lane, no double-name rows, provenance >= 95%.
5. `python -m pytest tests/test_qa_gates.py -q` passes, including the slow
   real-corpus regression.
6. One commit: `feat(data): QA gate, decontamination, and behaviour mix rebuild`.

## Guard rails

- No network, no model calls, no new dependencies.
- Do not edit `scripts/eval_conversation.py`, `scripts/eval_recall.py`,
  `scripts/freeze_eval_manifest.py` or anything under `data/training/eval/` — the eval
  contract is frozen. Read them if you need the manifest schema.
- Do not overwrite `data/training/sft/train.jsonl` or `train_mixed*.jsonl`. New paths only.
- If the indicator DB has no stable row ids, do not invent them: report provenance as
  species+keys and note the gap in the audit report.
- If a check can't be computed without model calls (near-dup beyond n-grams), report
  `skipped` with a reason rather than guessing.
