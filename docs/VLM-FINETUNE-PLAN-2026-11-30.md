# AUGURY — VLM fine-tune plan (approved 2026-11-30)

**Goal:** photo of a weed in → the soil reading out → a discussion that follows.
Reliable means *measurable*, and conversational means *multi-turn*, not "sounds
friendly".

This document is the decision record and the execution log. It supersedes the
architecture debate in `LARGE_MODEL_EXPLORATION.md` (4–8B reasoning engine) and
`TRAINING_PLAN.md` (v3 tool-calling), both of which stay in the tree as history.

---

## 1 · The decision

The fine-tune is **not** a model that knows things. It is a model that *reads*
what retrieval and the database hand it, says it plainly, and keeps talking
without leaving that ground.

- **Retrieval keeps naming the species.** DINOv2-base + kNN, measured today at
  77.71% top-1 / 89.43% top-3 on a content-deduplicated, held-out query set.
- **`database-merged.json` keeps holding the facts.** 2,256 species.
- **MiniCPM-V 4.7 1B takes the layer that has never worked**: the voice and the
  conversation. Apache-2.0, on-device, already the GGUF in `models/`.

### Starting point: we do not continue from `augury-1b`

`RegeneratusLabs/augury-1b` (public, 2026-08-13) is intact — `lora-adapter/`,
`merged-fp16/`, F16 and Q4 GGUF — but it is not a usable warm start:

| Check | Finding |
|---|---|
| Base | `MiniCPM5-1B` (text, LlamaForCausalLM) vs `MiniCPM-V-4.7-1B` (dense + vision encoder) — different backbone, tokenizer and template |
| Prior | Trained on one exact input contract → prose. That *is* the format-lock blind spot (§4.9 of `model-understanding-and-blindspots.md`) |
| Locally | Only `MiniCPM5-1B-Q4_K_M.gguf`; SFT from a Q4 GGUF is not a real option |
| Cheaper | No — the new base downloads regardless, and cost is image tokens, not text prior |

Where "fine-tune the fine-tune" *is* legitimate, and planned: a gated warm-start
A/B in P2 (full SFT initialised from the LoRA merge), and, after v1, **rounds
that always rebuild from base** with the accumulated dataset — never
adapter-on-adapter, which is how a 1B accumulates drift.

---

## 2 · Success criteria

Measured on a **species-disjoint** held-out set: 38 of 188 photo species excluded
from every training lane, all 20 species with a third-party field photograph
among them. Frozen in `data/training/eval/manifest.json` before any training.

| # | Gate | Target | Baseline |
|---|---|---|---|
| G1 | Grounded-claim rate — every indicator claim carries a tag present in the injected facts | ≥ 98% | unmeasured |
| G2 | Unsupported-number rate | ≤ 1% | **35%** (7/20 field answers, `Grounding.kt`) |
| G3 | Refusal correctness on out-of-scope (60 frozen prompts) | 100% | 6/6 smoke, not adversarial |
| G4 | Uncertainty handling — below-band ID or unknown species → asks/declines | ≥ 95% | unmeasured |
| G5 | Multi-turn consistency — turn 3 uses turn-1 facts, no contradiction | ≥ 90% of 100 | **0** (no multi-turn capability) |
| G6 | CPU latency, 120-token turn | encode ≤ 3 s, turn ≤ 20 s | 2.6 s encode measured |

**Kill criteria:** if G1 < 98% or G5 < 90% after one data-iteration pass, the 1B
is not tuned further — escalate to the pre-scoped MiniCPM-V 4.6 8B.

---

## 3 · Hard rules

| May | May not |
|---|---|
| Narrate the DB row it was given, conversationally | Name a species from pixels alone below the band threshold |
| Say "three candidates, which is this?" and wait | Override the retrieval verdict — retrieval owns ID |
| Warn that a photo is too blurry/far | Invent or round any indicator value |
| Say "no indicator data for this species" | Offer management, herbicide or remediation advice |
| Ask a clarifying follow-up | Claim field-verified agronomy — indicators are literature |

The model may lower confidence; it may never raise an ID retrieval does not have.

---

## 4 · Architecture

```
photo ─► DINOv2-base → kNN → top-3 + calibrated band (0.60 / 0.45 on the local index)
text  ─► species_lookup.search() (2,256 species, EU/UK included)
                                   │
        session: {candidates[], species, region, facts{}, history[]}
                                   ▼
        MiniCPM-V 4.7 1B ← image (optional), facts, history
                                   │  claims tagged [Moisture] [Ph] …
                                   ▼
        strict verifier: tag ∈ injected keys? number ∈ tagged fact's text?
                                   │ fail → strip → neutralise → drop → template
                                   ▼
                              answer
```

**Citation protocol.** Each factual sentence carries the indicator key it came
from: `Moisture is on the wet side [Moisture]`. Those keys are the database's own
vocabulary, so it is learnable at 1B scale and verification is string membership —
no second model, no extra RAM, deterministic.

**Coverage, stated precisely:** photos cover the 188 AU species with imagery;
typed lookups keep all 2,256 species because facts are injected, not remembered.

---

## 5 · Phases

| Phase | Work | Gate |
|---|---|---|
| **P0** | Runnable ground: venv, index, tests, frozen eval contract | ✅ done (see §6) |
| **P1** | Re-pull to ≥30 img/species (~5,600), build ~6,500 multi-turn conversations from the DB | 0 `minicpm_check_dataset` errors; species-disjoint asserted by test |
| **P2** | Train on a rented **24 GB** GPU (4090 / L4 / A10G): LoRA baseline → full-parameter SFT (+ optional warm start) | loss declines; 20 held-out samples on-task |
| **P3** | Evaluate, iterate **data** (not hyperparameters) | G1–G6 met, or escalate |
| **P4** | Runtime: session loop, verifier, llama-server, GGUF, CPU latency | demo transcript; no answer bypasses the verifier |
| **P5** | Model card, dataset card, HF publish gate | publish gate passes |

Training recipe (LLaMA-Factory, from the recorded MiniCPM cookbook):

```yaml
model_name_or_path: openbmb/MiniCPM-V-4.7-1B
template: minicpmv4_7
freeze_vision_tower: false      # every official VLM walkthrough unfreezes it
learning_rate: 2.0e-4           # LoRA; 5e-6 for full FT (the cook emits the full-FT value)
cutoff_len: 4096
packing: false                  # OpenBMB: packing is broken with current transformers
# DOWNSAMPLE_MODE=4x must be set in the environment — it is not a YAML key
```

### Compute, measured 2026-12-01

| Fact | Measurement on this box (6 cores, 15 GB) |
|---|---|
| Decode | **40.9 tok/s** generate, 183 tok/s prompt (1B Q4, 6 threads) |
| fp32 GEMM | 416 GFLOPS on 6 cores |
| Full FT of 1B at 4k tokens | ~2.5e13 FLOP/sample → **≈7–8 days per epoch on 8 CPU cores** at realistic efficiency |
| Memory, full FT | ~16–20 GB (bf16 weights + grads, fp32 Adam states, master weights) |
| Memory, LoRA r=16 | ~4.5 GB |

**What this decides.** An 8-core/32 GB CPU server **cannot train this model** —
a week per epoch is not a schedule. It is the right machine for everything else:
P1 data construction, P3 evaluation, and P4 serving (a 120-token turn is ~6–8 s
including the 2.6 s image encode, and that is on six cores).

**A 24 GB GPU is enough.** Full-parameter SFT of a 1B sits at ~16–20 GB, so the
earlier "A100 40 GB" was over-specified: an RTX 4090, L4 or A10G does the job.
At ~$0.4–0.7/h the whole P2 budget is a few dollars, which also makes it far
easier to find than a 40 GB card.

Budget cap **$50**; expected **< $10** at 24 GB.

---

## 6 · P0 results (2026-11-30)

The repo could not run its own photo path when this started: `data/vision/index`
did not exist, `embeddings.npy` was gitignored and absent, `faiss` was not
installed, and the venv named in `tests/run_all.py` was gone. Two tests failed.

| Item | Result |
|---|---|
| Venv | `.venv-augury` — torch 2.15 CPU, transformers 5.24, faiss-cpu 1.16 |
| Gallery | 188 dirs, 2,244 files, **2,124 unique photographs** (112 duplicate groups, 120 copies) |
| Split | `data/vision/local_split.json` — 187 dirs, **1,769 gallery / 350 queries**, content-deduplicated; 5 label-conflict groups excluded from the split entirely |
| Index | `data/vision/index/` — **1,769 vectors × 384 dims**, 175 canonical labels |
| Top-1 / top-3 | **77.71% / 89.43%** (272/350, 95% CI 73.1–81.8), runtime path from disk |
| Bands, out of sample | auto 0.62 → **96.5%** precision at 49.4% coverage (n=87); confirm 0.45 → **86.0%** at 77.3% (n=136) — raised from 0.37, which missed its 85% target, and the correction is disclosed |
| Field photos (never seen) | **12/20 top-1, 16/20 top-3**; 9/10 controls refused — reproducible via `scripts/vision/eval_field_photos.py`, rows committed |
| Tests | **12/12 files pass** (`.venv-augury/bin/python tests/run_all.py`) |
| Eval contract | 38 species excluded, 60 refusal prompts, 30 field photos hashed, 3 adversarial cases, **split hash included** |

### The leak that was caught, and why it is written down

The first split was drawn per directory. Because the puller filed some
photographs under two alias keys (`barley grass/` and `hordeum leporinum/` hold
the same 309,518 bytes), **30 of 374 "held-out" queries were the same file as a
gallery image under another name**, and they scored top-1 at similarity 1.000.
That inflated top-1 from 76.45% to 78.34% and pushed the auto band's precision up
with it.

This is the second time this project has been burned by a self-match — the
earlier 97.9% figure died the same way. So the fix is structural, not a number
tweak: `scripts/build_local_split.py` hashes every image, collapses duplicates to
one representative, and **refuses to write a split with any content hash on both
sides**. `tests/test_local_split.py` re-derives the hashes and asserts the
refusal holds in the committed artefact.

### A product gap the field photos exposed

`control-eucalypt` was accepted as *Eucalyptus camaldulensis* at 0.848 — the auto
band. Retrieval was right: the eucalypt is a library species. The error was the
control's: it assumed "not a weed" meant "not identifiable". There is **no
weed/not-weed gate**, so photographing a gum tree yields a confident soil
reading. This belongs in the conversation layer's refusal lanes (P1) and in the
model card's limitations (P5).

### Caveats that must travel with those numbers

1. **Thin gallery.** 12 files/species. The figure will move when P1 re-pulls to
   30/species; do not treat 77.71% as a stable product number.
2. **Burst uploads.** The split is random, not diversity-aware, so some queries
   remain near-duplicates of gallery images. Exact duplicates are now impossible;
   near-duplicates still flatter the number somewhat.
3. **The auto band rests on 87 validation queries** (95% CI 90.4–98.8%). It is
   the one band that asserts, so it needs a larger validation set in P3.
4. **The confirm threshold was corrected against the validation half.** The
   calibration-half choice (0.37) missed its 85% target once measured (78.8%) and
   admitted a second non-target control in the field set, so it was raised to
   0.45 (86.0%). A threshold chosen that way is not a clean out-of-sample
   selection; `band_config.json` records the adjustment and the reason.
5. **Dead venv paths remain where the new venv cannot serve.** `scripts/app/*`
   and `augury-android/tools/*` still instruct `.venv-mcpmv46`, which no longer
   exists; those flows need an onnx-capable venv and are currently unrunnable as
   written. `tests/` and `scripts/claim_verify.py` were updated to `.venv-augury`.
4. **`au_split.json` is dead** (17,424 of its 17,500 images are gone; 76 remain).
   Left in place as history; it must not be used for measurement.

---

## 7 · What is blocked on you

| Item | State |
|---|---|
| **HF write token** | ✅ **Done.** `Optiplex` token on this host authenticates as `RegeneratusLabs`; fine-grained scopes include `repo.write` and `repo.contribute.write` on that entity. Verified with `HfApi.auth_check`, which raises on failure |
| **iNat re-pull to 30 img/species** | ✅ **Approved and running** — `pull_inaturalist.py --limit-species 188 --au-first --target 30 --min 12`, resumable, licence sidecars kept |
| **GPU** | ⏳ The only open item. **24 GB is sufficient** (§5); 8-core/32 GB CPU is not a substitute for training, only for data, eval and serving |

---

## 8 · Next action

1. Finish the iNat pull, then rebuild the split, index and bands
   (`build_local_split.py` → `cache_embeddings.py` → `fit_pca.py` →
   `build_index_v2.py` → `eval_index.py` → `eval_field_photos.py`) and re-measure.
   30 img/species should move the thin-gallery caveat, and the dedup will need to
   run again on the new bytes.
2. **P0.5 — the baseline measurement**: base MiniCPM-V 4.7 1B on the scripted
   items + 30 field photos, scored on G1–G6. This is the number the fine-tune has
   to beat, and it needs no credentials — only CPU time.
3. P1 data construction on this host or the CPU server; P2 on a rented 24 GB card.
