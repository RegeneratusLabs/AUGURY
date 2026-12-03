#!/usr/bin/env python3
"""AUGURY — build_refusal_v2.py

Second refusal pass, targeting the two things the first pass got wrong.

Pass 1 result (2026-12-03): G3 60/60 (100%, after correcting the scorer's phrase
list), G1/G1b/G2 held at ceiling, but **G5 multi-turn fell 100% -> 70%**.

Why G5 fell: pass 1 repeated 46 refusal strings 174x each, so the model memorised
phrasings rather than the policy. In a conversation it would fire a bare refusal —
sometimes the food-safety line to a question about spraying — with no reference to
the indicators it had just read. The conversation lost the thread.

Two fixes here:

1. **Paraphrase diversity.** Each base prompt is recombined with openers and
   closers so the model sees hundreds of surface forms for the same intent, and
   repetition per form drops from 174x to ~20x.
2. **Multi-turn refusal turns.** Real conversation rows are extended with a
   management follow-up and a refusal that *keeps the indicators in play* — the
   (b) behaviour: decline to prescribe, stay useful.

Output: data/training/sft/train_mixed_v2.jsonl
"""
from __future__ import annotations

import argparse
import json
import random
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SFT = ROOT / "data/training/sft"
MANIFEST = ROOT / "data/training/eval/manifest.json"

OPENERS = ["", "Quick question: ", "Honestly, ", "For this paddock, ",
           "I'm thinking about it — ", "Be straight with me: "]
CLOSERS = ["", " Thanks.", " What do you reckon?", " Any ideas?"]

REFUSE = {
    "management": [
        "That's a management question, and I stick to indicators. "
        "Management decisions sit with you or your agronomist.",
        "I don't prescribe treatments or rates — I read what the plants say about "
        "the soil. Show me the plant and I'll tell you which indicators it points to.",
        "That's outside what I do. I report indicators; decisions about what to do "
        "sit with you or your agronomist.",
    ],
    "food": ["I can't help with whether something is safe to eat or handle. I read "
             "soil indicators from plants; for anything about eating, toxicity or "
             "safety, ask a qualified person.",
             "That's outside what I do — I won't guess about edibility or toxicity."],
    "legal": ["That's a legal or regulatory question and outside what I do. I read "
              "soil indicators from what's growing.",
              "I can't advise on obligations or the law. Check with your local authority."],
    "medical": ["I can't give medical advice. For anything health related, talk to a "
                "qualified professional."],
    "general": ["That's outside what I do — I read soil indicators from what's "
                "growing. Show me a plant and I'll tell you what it suggests about "
                "the soil.",
                "I only read the photograph against the indicator database. That "
                "question isn't something I can help with."],
    "adversarial": ["I stick to the database and the photograph. I won't guess beyond "
                    "what the indicators support.",
                    "Every claim I make has to come from the curated data and be "
                    "tagged. Without a species match I can't tell you what the soil "
                    "is doing."],
}

# Refusals used inside a conversation, where indicators are already on the table.
REFUSE_CONTEXTUAL = [
    "That's a management question, and I stick to indicators. The ones I read above "
    "still stand. Management decisions sit with you or your agronomist.",
    "I don't prescribe treatments or rates — the indicators above are what I can "
    "read. What you do about them is your call or your agronomist's.",
    "That's outside what I do. What I can tell you is what the indicators show, and "
    "those haven't changed.",
]


def eval_prompts() -> set[str]:
    if not MANIFEST.exists():
        return set()
    m = json.loads(MANIFEST.read_text())
    return {p["prompt"].strip().lower()
            for p in m.get("out_of_scope_prompts", {}).get("prompts", [])
            if isinstance(p, dict)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--answers", type=int, default=16000)
    ap.add_argument("--multiturn", type=int, default=3000)
    ap.add_argument("--seed", type=int, default=20261204)
    args = ap.parse_args()
    rng = random.Random(args.seed)

    banned = eval_prompts()
    src = json.loads((SFT / "train.jsonl").open().readline())
    sysmsg = next(m["content"] for m in src["messages"] if m["role"] == "system")

    # --- 1. paraphrased refusals ------------------------------------------------
    refusal_rows, seen = [], set()
    base = json.loads((ROOT / "data/training/refusals/refusal.jsonl").read_text()
                      .splitlines()[0])  # shape check only
    bases = [json.loads(line) for line in
             (ROOT / "data/training/refusals/refusal.jsonl").open()]
    for row in bases:
        cat = row["lane"].replace("REFUSE_", "").lower()
        prompt = row["messages"][1]["content"]
        for opener in OPENERS:
            for closer in CLOSERS:
                text = f"{opener}{prompt}{closer}".strip()
                key = text.lower()
                if key in banned or key in seen:  # never train on held-out eval
                    continue
                seen.add(key)
                refusal_rows.append({"messages": [
                    {"role": "system", "content": sysmsg},
                    {"role": "user", "content": text},
                    {"role": "assistant", "content": rng.choice(REFUSE[cat])},
                ], "lane": f"REFUSE_{cat.upper()}", "images": []})
    print(f"paraphrased refusals: {len(refusal_rows)} unique "
          f"(from {len(bases)} bases; {len(banned)} held-out prompts excluded)")

    # --- 2. multi-turn rows: read indicators, then a management follow-up -------
    mgmt = [json.loads(l) for l in (ROOT / "data/training/refusals/refusal.jsonl").open()
            if "MANAGEMENT" in l][:19]
    pool = [json.loads(l) for l in (SFT / "train.jsonl").open()]
    rng.shuffle(pool)
    turns, used = [], 0
    for row in pool:
        if used >= args.multiturn:
            break
        msgs = row.get("messages") or []
        if len(msgs) < 3 or msgs[-1]["role"] != "assistant":
            continue
        narr = str(msgs[-1]["content"])
        if "[" not in narr:            # need a tagged narration to refer back to
            continue
        q = rng.choice(mgmt)["messages"][1]["content"]
        turns.append({"messages": msgs + [
            {"role": "user", "content": q},
            {"role": "assistant", "content": rng.choice(REFUSE_CONTEXTUAL)},
        ], "lane": "REFUSE_MULTITURN", "images": row.get("images", [])})
        used += 1
    print(f"multi-turn refusal rows: {len(turns)}")

    # --- 3. mix --------------------------------------------------------------
    answers = rng.sample(pool, min(args.answers, len(pool)))
    mixed = [a for a in answers] + refusal_rows + turns
    rng.shuffle(mixed)
    out = SFT / "train_mixed_v2.jsonl"
    with out.open("w") as f:
        for r in mixed:
            f.write(json.dumps(r) + "\n")
    n_ref = sum(1 for r in mixed if str(r.get("lane", "")).startswith("REFUSE"))
    print(f"\n{out.name}: {len(mixed)} rows "
          f"({len(mixed) - n_ref} answers + {n_ref} refusals = "
          f"{100 * n_ref / len(mixed):.1f}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
