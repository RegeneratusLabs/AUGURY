---
license: apache-2.0
language:
  - en
task_categories:
  - image-text-to-text
  - visual-question-answering
tags:
  - agriculture
  - soil
  - weeds
  - bioindication
  - agronomy
size_categories:
  - 10K<n<100K
---

# AUGURY — soil-indicator training data

Training and evaluation data for
[`RegeneratusLabs/augury-2-vl`](https://huggingface.co/RegeneratusLabs/augury-2-vl), a MiniCPM-V 4.7 1B
narrator that turns curated soil-indicator facts into cited, farmer-friendly prose.
(That model repo was named `RegeneratusLabs/augury` until 2026-12-03; the old id redirects.)

The model is a narrator over retrieved facts, so the data is organised around **grounded
narration**: each row supplies the species and its indicator facts in the prompt and asks for
a reading that cites the key behind every factual sentence.

## Layout

| Path | Rows | What |
|---|---|---|
| `sft/train.jsonl` | 32,766 | grounded narration, the corpus actually trained on |
| `sft/val.jsonl` | 3,635 | held-out narration |
| `sft/train_mixed.jsonl` | 24,004 | first refusal pass: 16k answers + 8k oversampled refusals |
| `sft/train_mixed_v2.jsonl` | 20,104 | second refusal pass: 1,104 paraphrases + 3,000 multi-turn refusals |
| `knowledge/train.jsonl` | 27,154 | knowledge lanes (recall, taxon, compare, grounded) |
| `knowledge/val.jsonl` | 3,051 | eval lane, incl. `R_taxon` (219) |
| `knowledge/holdout.jsonl` | 190 | **held-out species** — the honesty control |
| `conversations/train.jsonl` | 5,612 | multi-turn conversation practice |
| `conversations/val.jsonl` | 584 | conversation eval |
| `refusals/refusal.jsonl` | 46 | unique out-of-scope refusal prompts, 6 categories |
| `eval/manifest.json` | — | the 60 held-out out-of-scope prompts + exclusions |

## The held-out species set is the important part

`knowledge/holdout.jsonl` contains 100 species deliberately **excluded from training**. It is
the only way to tell whether a model learned *facts* or merely the *register* of soil talk.

In our runs the answer was unambiguous: recall on trained species was 30.7% and on held-out
species 27.0% — statistically indistinguishable. The 1B model learned how to talk about soil
indicators, not which species indicates what. That result is the main finding this dataset
exists to make reproducible.

## Refusal categories

`refusals/refusal.jsonl` covers management (spray, graze, plough, rip, burn, lime, fertilise),
food safety, legal/regulatory, medical, general out-of-scope, and adversarial prompts. The
60-prompt eval set in `eval/manifest.json` is **never** included in training data — a check in
`build_refusal_dataset.py` rejects exact matches.

## Notes

- Images referenced by `images` in the SFT rows are the curated AUGURY library; the image
  corpus is not bundled here. Ask if you need it.
- Indicator facts are curated agronomic knowledge, not scraped model output.
- Licence: Apache-2.0, matching the base model.
