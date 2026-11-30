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
  78.3% top-1 / 88.8% top-3 on a 374-query held-out set.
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
| **P2** | Train on rented A100 40GB: LoRA baseline → full-parameter SFT (+ optional warm start) | loss declines; 20 held-out samples on-task |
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

Budget cap **$50**; expected **< $30**.

---

## 6 · P0 results (2026-11-30)

The repo could not run its own photo path when this started: `data/vision/index`
did not exist, `embeddings.npy` was gitignored and absent, `faiss` was not
installed, and the venv named in `tests/run_all.py` was gone. Two tests failed.

| Item | Result |
|---|---|
| Venv | `.venv-augury` — torch 2.15 CPU, transformers 5.24, faiss-cpu 1.16 |
| Gallery | 188 dirs, 2,244 jpg (187 × 12; `xanthium occidentale` empty) |
| Split | `data/vision/local_split.json` — 187 species, 1,870 gallery / 374 queries, seed 20261128 |
| Index | `data/vision/index/` — 1,870 vectors × 384 dims, 175 canonical labels |
| Top-1 / top-3 | **78.34% / 88.77%** (runtime, `PhotoID` from disk) |
| PCA | refit on this gallery beat raw 768-d (77.01%) by +1.3 pp; **not significant** (McNemar p=0.36) |
| Bands | auto 0.60 → 95.2% precision / 55.3% coverage; confirm band 0.45–0.60 → 66.7% |
| Tests | **11/11 files pass** (`.venv-augury/bin/python tests/run_all.py`) |
| Eval contract | `data/training/eval/manifest.json` — 38 species excluded, 60 refusal prompts, 30 field photos hashed, 3 adversarial cases |

### Caveats that must travel with those numbers

1. **Thin gallery.** 12 images/species; not comparable to the historical 82.4%
   over the deleted 111k gallery (1,870 vectors vs 16,580).
2. **Bands are in-sample.** Thresholds were selected on the same 374 queries they
   are reported on, so 95.2% is optimistic. P1 must calibrate on one half and
   report on the other; until then treat the auto band as unproven.
3. **Burst uploads.** The split is random, not diversity-aware, so some queries
   are near-duplicates of gallery images. This inflates every number above.
4. **PCA choice is a tiebreak, not evidence** (p=0.36).
5. **`au_split.json` is dead** (17,424 of its 17,500 images are gone; 76 remain).
   It is left in place as history and must not be used for measurement.

---

## 7 · What is blocked on you

| Needed | Why | Where |
|---|---|---|
| **HF write token** for `RegeneratusLabs` | `scripts/train/cloud/run.sh` refuses to start without it; checkpoints upload privately | none configured on this host |
| **GPU rental account** (RunPod / Modal / HF Jobs), $50 cap | There is no trainable GPU here: Intel UHD 630, 6 cores, 15 GB RAM, CPU-only torch | provider pinned in P2 |
| Confirm the iNat pull (~5,600 images) | P1 cannot reach 30 img/species without it; licence sidecars are kept, gallery stays local-only | `scripts/vision/pull_inaturalist.py` |

---

## 8 · Next action

P0.5 — the **baseline measurement** through the eval harness: base MiniCPM-V 4.7 1B
on the 50 scripted items + 30 field photos, scored on G1–G6. This is the number
the fine-tune has to beat, and it needs no credentials — only CPU time.
