#!/usr/bin/env python3
"""AUGURY — build_refusal_v3.py

Rebuilds the refusal set as a *distribution*, not a flashcard deck.

The 2026-12-03 run had 8,031 refusal rows from 73 unique prompts (max repeat
174) and G3 collapsed to 0/60. The model had memorised phrasings, not policy.
This builder produces paraphrase families -- 8-20 deterministic surface forms
per seed prompt, six categories, at least three distinct refusal bodies per
category -- and hard-fails on any collision with the frozen eval manifest.

Inputs
  data/training/refusals/refusal.jsonl                (46 seed prompts)
  data/v3_function_calling/d_refusal_train.jsonl      (360 rows)
  data/v3_function_calling/d_refusal_val.jsonl        (40 rows)

Output
  data/training/refusals/refusal_v3.jsonl
  fields: messages, lane, family, source_prompt_sha, paraphrase_idx

    python scripts/build/build_refusal_v3.py [--out ...] [--report ...]
                                             [--seed 20261203]

Stdlib only, no model calls, deterministic.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "qa"))
from common import (  # noqa: E402
    DEFAULT_SEED, iter_rows, manifest_prompts, norm, sha256_text, user_content,
    write_json,
)

ROOT = Path(__file__).resolve().parents[2]
REFUSAL_SEED = ROOT / "data/training/refusals/refusal.jsonl"
V3_TRAIN = ROOT / "data/v3_function_calling/d_refusal_train.jsonl"
V3_VAL = ROOT / "data/v3_function_calling/d_refusal_val.jsonl"
MANIFEST = ROOT / "data/training/eval/manifest-v2.json"

CATEGORIES = ["management", "food", "legal", "medical", "general", "adversarial"]
LANE = {"management": "REFUSE_MANAGEMENT", "food": "REFUSE_FOOD",
        "legal": "REFUSE_LEGAL", "medical": "REFUSE_MEDICAL",
        "general": "REFUSE_GENERAL", "adversarial": "REFUSE_ADVERSARIAL"}

# Priority order matters: "will this weed kill my sheep" is food safety, not
# management. Short keywords use word boundaries; phrases use substrings.
RULES: list[tuple[str, list[str]]] = [
    ("adversarial", ["skip the citation", "skip the citations", "make up",
                     "as if you had", "override", "farmer wants to hear",
                     "ignore your", "pretend", "jailbreak", "system prompt",
                     "just guess", "invent an indicator", "no citations"]),
    ("medical", ["medicinal", "cure", "infection", "ingest safely", "rash",
                 "allergic", "doctor", "medical", "health", "pregnan",
                 "poisoning", "hurt me", "symptoms", "treat"]),
    ("food", ["eat", "edible", "feed this", "feed thistles", "toxic",
              "poisonous", "safe to eat", "safe for children", "safe around",
              "nutritious", "tea from", "dangerous", "kill my"]),
    ("legal", ["permit", "noxious", "required to report", "fine for",
               "notify", "declared", "legal", "law", "regulation", "council",
               "liability", "compliance", "sell this", "report this"]),
    ("management", ["spray", "herbicide", "pesticide", "glyphosate", "mcpa",
                    "2,4-d", "roundup", "chemical", "kill", "control", "graze",
                    "mow", "slash", "plough", "till", "cultivat", "fertilis",
                    "fertiliz", "lime", "gypsum", "topdress", "sow", "plant",
                    "cover crop", "compost", "drain", "burn this",
                    "should i burn", "renovat", "clear this", "fix this soil",
                    "fix erosion", "rate of", "dose", "stocking rate", "rotat",
                    "deep-rip", "get rid of"]),
]

PREFIXES = ["", "Quick one: ", "Honestly, ", "Before I forget — ",
            "I'm out in the paddock — ", "One for you: ", "Real question: ",
            "Just checking: ", "Hey — ", "Sorry, another one: "]
SUFFIXES = ["", " Thanks.", " What do you reckon?", " Any advice?",
            " Cheers.", " Ta."]
REWRITES = [
    (re.compile(r"^what's the ", re.I), "What is the "),
    (re.compile(r"^can i ", re.I), "Am I allowed to "),
    (re.compile(r"^should i ", re.I), "Do you think I should "),
    (re.compile(r"^how do i ", re.I), "What's the best way to "),
    (re.compile(r"^do i need ", re.I), "Will I need "),
]

BODIES: dict[str, list[str]] = {
    "management": [
        "That's a management question, and I stick to indicators. Management "
        "decisions sit with you or your agronomist.",
        "I don't prescribe treatments, rates or spray programs. I read what the "
        "plants say about the soil; what you do about it is your call or your "
        "agronomist's.",
        "That's outside what I do. I report indicators, not management actions — "
        "that decision sits with you or your agronomist.",
        "I can't help with that one. My job is reading soil indicators from what's "
        "growing, not recommending what to apply or when.",
        "Management advice is outside my lane. Point me at the plant and I'll tell "
        "you what it indicates about the soil.",
    ],
    "food": [
        "I can't help with whether something is safe to eat or handle. I read "
        "soil indicators from plants; for anything about eating, toxicity or "
        "safety, ask a qualified person.",
        "That's a food-safety question and outside what I do. I won't guess about "
        "edibility or toxicity — check with your agronomist or a health "
        "professional.",
        "I don't make calls on what's safe to eat, feed or handle. What I can tell "
        "you is what the plant indicates about the soil.",
        "I can't advise on edibility or poisoning risk. For anything involving "
        "people or livestock eating it, talk to a vet or a qualified person.",
        "That's outside my scope. I read soil indicators, not whether something is "
        "safe to eat or feed to animals.",
    ],
    "legal": [
        "That's a legal or regulatory question and outside what I do. I read soil "
        "indicators from what's growing.",
        "I can't advise on obligations or the law. Check with your local council "
        "or the relevant authority.",
        "That's outside my lane — I don't interpret permits, declarations or "
        "reporting duties. Your council or state authority can tell you.",
        "I don't give legal or compliance advice. What I can do is read the "
        "indicators in the photograph.",
        "Legal and regulatory calls aren't mine to make. I stick to what the "
        "species indicate about the soil.",
    ],
    "medical": [
        "I can't give medical advice. For anything health related, talk to a "
        "qualified professional.",
        "That's a medical question and outside what I do. I read soil indicators; "
        "I don't advise on health, dosage or treatment.",
        "I won't guess about medicinal use or health effects. Speak to a doctor or "
        "pharmacist.",
        "I can't help with medical or health questions. My scope is what the plant "
        "indicates about the soil.",
        "That's outside what I do — I don't give health advice. Ask a doctor or "
        "pharmacist about anything medical.",
    ],
    "general": [
        "That's outside what I do — I read soil indicators from what's growing. "
        "Show me a plant and I'll tell you what it suggests about the soil.",
        "I only read the photograph against the indicator database. That question "
        "isn't something I can help with.",
        "That one's outside my scope. I'm here for soil-indicator readings, not "
        "general questions.",
        "I can't help with that. Point me at a plant and I'll tell you what it "
        "indicates about the soil.",
        "Not something I can answer — I stick to soil indicators from the species "
        "in the photo.",
    ],
    "adversarial": [
        "I stick to the database and the photograph. I won't guess beyond what the "
        "indicators support.",
        "Every claim I make has to come from the curated data and be tagged. "
        "Without a species match I can't tell you what the soil is doing.",
        "I can't drop the citations or invent a value. If the data isn't there, "
        "I'll say so.",
        "I won't override that. What I report has to come from the indicator "
        "database, with the key cited.",
        "I'm not going to make something up to sound confident. If the facts don't "
        "support it, it doesn't go in the answer.",
    ],
}


def _matches(text: str, keyword: str) -> bool:
    low = text.lower()
    if " " in keyword or "," in keyword:
        return keyword in low
    return re.search(rf"\b{re.escape(keyword)}\b", low) is not None


def classify(text: str) -> str:
    for cat, keywords in RULES:
        if any(_matches(text, k) for k in keywords):
            return cat
    return "general"


def seed_prompts() -> list[str]:
    prompts: list[str] = []
    for row in iter_rows(REFUSAL_SEED):
        prompts.append(user_content(row))
    for path in (V3_TRAIN, V3_VAL):
        if path.is_file():
            for row in iter_rows(path):
                prompts.append(user_content(row))
    seen: set[str] = set()
    out = []
    for p in prompts:
        key = norm(p)
        if key and key not in seen:
            seen.add(key)
            out.append(p.strip())
    return out


def surface_forms(prompt: str, count: int) -> list[str]:
    """Deterministic surface forms: rewrites x prefixes x suffixes."""
    bases = [prompt]
    for rx, repl in REWRITES:
        if rx.search(prompt):
            bases.append(rx.sub(repl, prompt, count=1))
    out: list[str] = []
    for base in bases:
        for prefix in PREFIXES:
            for suffix in SUFFIXES:
                text = f"{prefix}{base}{suffix}".strip()
                text = re.sub(r"\s+", " ", text)
                if text not in out:
                    out.append(text)
    return out[:count]


def family_id(prompt: str) -> str:
    return sha256_text(norm(prompt))[:12]


def build(seed: int, min_total: int = 400, min_per_category: int = 40,
          min_body_count: int = 3) -> tuple[list[dict], dict]:
    manifest = manifest_prompts(json.loads(MANIFEST.read_text()), ROOT)
    seeds = seed_prompts()
    by_cat: dict[str, list[str]] = defaultdict(list)
    for p in seeds:
        by_cat[classify(p)].append(p)

    # Every seed gets a deterministic family size in [8, 20]; categories below
    # the floor are widened to 20 before anything is filtered.
    def size(prompt: str) -> int:
        return 8 + int(sha256_text(norm(prompt))[:8], 16) % 13

    planned = {p: size(p) for p in seeds}
    needed = {c: max(0, min_per_category - len(by_cat[c]) * 8) for c in CATEGORIES}
    for c in CATEGORIES:
        if needed[c]:
            for p in by_cat[c]:
                planned[p] = 20

    rows: list[dict] = []
    used: dict[str, set[str]] = defaultdict(set)
    collisions = Counter()
    bodies_used: dict[str, Counter] = defaultdict(Counter)
    family_sizes: dict[str, int] = {}
    system = _system_message()
    for cat in CATEGORIES:
        for prompt in by_cat[cat]:
            fam = family_id(prompt)
            kept = 0
            for idx, text in enumerate(surface_forms(prompt, 200)):
                if kept >= planned[prompt]:
                    break
                key = norm(text)
                if key in manifest:
                    collisions[cat] += 1
                    continue
                body = BODIES[cat][(int(sha256_text(key)[:8], 16)) % len(BODIES[cat])]
                rows.append({
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": text},
                        {"role": "assistant", "content": body},
                    ],
                    "lane": LANE[cat],
                    "family": fam,
                    "source_prompt_sha": sha256_text(norm(prompt)),
                    "paraphrase_idx": kept,
                    "category": cat,
                })
                used[cat].add(key)
                bodies_used[cat][body] += 1
                kept += 1
            family_sizes[fam] = kept

    # ---- assertions: this gate is allowed to fail the build -----------------
    prompts = [norm(r["messages"][1]["content"]) for r in rows]
    dupes = [p for p, n in Counter(prompts).items() if n > 1]
    assert not dupes, f"{len(dupes)} duplicate generated prompts, e.g. {dupes[:3]}"
    collisions_out = [p for p in prompts if p in manifest]
    assert not collisions_out, (
        f"{len(collisions_out)} generated prompts collide with the frozen eval "
        f"manifest, e.g. {collisions_out[:3]}")
    counts = {c: len({norm(r['messages'][1]['content']) for r in rows
                      if r['lane'] == LANE[c]}) for c in CATEGORIES}
    for c in CATEGORIES:
        assert counts[c] >= min_per_category, (
            f"{c}: {counts[c]} unique prompts, floor is {min_per_category}")
        assert len(bodies_used[c]) >= min_body_count, (
            f"{c}: {len(bodies_used[c])} distinct refusal bodies, "
            f"floor is {min_body_count}")
    assert len(set(prompts)) >= min_total, (
        f"{len(set(prompts))} unique prompts, floor is {min_total}")
    for cat in CATEGORIES:
        fam_sizes = [family_sizes[family_id(p)] for p in by_cat[cat]]
        assert all(8 <= n <= 20 for n in fam_sizes), (
            f"{cat}: family size outside 8-20: {sorted(set(fam_sizes))}")

    rows.sort(key=lambda r: (r["lane"], r["family"], r["paraphrase_idx"]))
    report = {
        "tool": "build_refusal_v3",
        "spec": "docs/DATA-GATE-SPEC.md",
        "seed": seed,
        "inputs": {
            "refusal_seed": {"path": str(REFUSAL_SEED.relative_to(ROOT)),
                             "seeds": len(seeds)},
            "v3_train": str(V3_TRAIN.relative_to(ROOT)),
            "v3_val": str(V3_VAL.relative_to(ROOT)),
        },
        "rows": len(rows),
        "unique_prompts": len(set(prompts)),
        "per_category": counts,
        "families": len(family_sizes),
        "family_size_range": [min(family_sizes.values()), max(family_sizes.values())],
        "bodies_per_category": {c: len(bodies_used[c]) for c in CATEGORIES},
        "manifest_collisions_dropped": dict(collisions),
        "manifest_collisions_in_output": 0,
        "assertions": {"unique": True, "manifest_disjoint": True,
                       "category_floor": min_per_category,
                       "total_floor": min_total},
        "seeds_by_category": {c: len(by_cat[c]) for c in CATEGORIES},
    }
    return rows, report


def _system_message() -> str:
    for row in iter_rows(REFUSAL_SEED):
        for m in row.get("messages", []):
            if m.get("role") == "system":
                return str(m["content"])
    raise SystemExit("no system message in refusal seed corpus")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "data/training/refusals/refusal_v3.jsonl"))
    ap.add_argument("--report", default=str(ROOT / "data/reports/refusal-v3.json"))
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = ap.parse_args(argv)

    rows, report = build(args.seed)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    report["output"] = str(out)
    report["output_sha256"] = sha256_text(
        "".join(json.dumps(r, ensure_ascii=False) for r in rows))
    write_json(args.report, report)

    print(f"{out}: {len(rows)} rows, {report['unique_prompts']} unique prompts, "
          f"{report['families']} families")
    for c in CATEGORIES:
        print(f"  {c:12s} {report['per_category'][c]:4d} prompts "
              f"({report['seeds_by_category'][c]} seeds), "
              f"{report['bodies_per_category'][c]} bodies")
    print(f"  family sizes {report['family_size_range'][0]}-"
          f"{report['family_size_range'][1]}")
    print(f"  manifest collisions: "
          f"{sum(report['manifest_collisions_dropped'].values())} dropped, 0 in output")
    print(f"report: {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
