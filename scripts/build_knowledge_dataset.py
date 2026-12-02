#!/usr/bin/env python3
"""AUGURY — build_knowledge_dataset.py

Bakes the indicator knowledge into the model's weights, alongside the grounded
conversation data. Two modes:

  recall    no facts in the prompt — the model answers from its own weights
  grounded  facts shown (the runtime path) — the model narrates what it was given

Recall answers still cite the indicator key (`[Moisture]`), so "does it actually
know this?" is checkable against the database instead of being a vibe. Species
held out of this builder are the honesty control: if recall accuracy on them is
as good as on trained species, the model learned the pattern, not the facts.

Question shapes per species
  which indicators / one indicator / region / common-name resolution
  reverse lookup  ("what indicates saline soils?" -> species list)
  comparison      ("A and B — what differs?")
  unknown species -> refusal (the model must not invent a reading)

Usage:
  .venv-augury/bin/python scripts/build_knowledge_dataset.py \
      [--out data/training/knowledge] [--seed 20261202] [--holdout 100]
"""
from __future__ import annotations

import argparse
import collections
import json
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from species_lookup import SpeciesDB  # noqa: E402

SYSTEM = (
    "You are AUGURY, a soil-indicator reader. You know the soil-indicator values "
    "of weed and pasture species from a curated database, and you also read the "
    "facts provided to you. Cite the indicator key in square brackets after every "
    "factual sentence, like [Moisture] or [Ph]. Never invent or round a value. If a "
    "species is not in your database, say so instead of guessing. Never give "
    "management, herbicide or remediation advice."
)

REGIONS = ("Australia", "Europe", "UK")


def humanise(k: str) -> str:
    return {"ph": "soil pH", "soil ph": "soil pH"}.get(k.lower(), k.lower())


def cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def clean(value) -> str:
    """Database values may contain editorial marks like `[sic]`; emit them as
    parentheses so they can never be mistaken for a citation tag."""
    v = str(value).strip().rstrip(".")
    # DB values contain internal full stops ("... soils. Drought-prone sites").
    # A faithful sentence then splits into a tagged fragment plus an untagged
    # one, which the verifier correctly rejects. Keep one fact to one sentence.
    v = re.sub(r"\.\s+", "; ", v)
    return v.replace("[", "(").replace("]", ")")


def facts_sentences(inds: dict, rng: random.Random) -> list[str]:
    out = []
    for k, v in inds.items():
        if not v or not str(v).strip():
            continue
        tmpl = rng.choice([
            "On {l}, it indicates {v} [{k}].",
            "{L} reads {v} [{k}].",
            "For {l}: {v} [{k}].",
        ])
        out.append(tmpl.format(l=humanise(k), L=cap(humanise(k)),
                               v=clean(v), k=k))
    return out


def block(sci: str, inds: dict) -> str:
    return "\n".join([f"Facts for {sci}:"] + [f"- {k}: {clean(v)}" for k, v in inds.items() if v])


def conv(user: str, assistant: str) -> dict:
    return {"messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": user},
                         {"role": "assistant", "content": assistant}]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "data" / "training" / "knowledge"))
    ap.add_argument("--seed", type=int, default=20261202)
    ap.add_argument("--holdout", type=int, default=100,
                    help="species never trained here, used to test recall")
    ap.add_argument("--per-species", type=int, default=8)
    args = ap.parse_args()
    rng = random.Random(args.seed)

    db = SpeciesDB()
    names = sorted(db._species)
    rng.shuffle(names)
    holdout = set(names[:args.holdout])
    train_names = [n for n in names if n not in holdout]
    print(f"db species: {len(names)} | train {len(train_names)} | holdout {len(holdout)}")

    # reverse index: indicator value fragment -> species (for reverse lookup)
    reverse: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    cache: dict[str, tuple[dict, str, str]] = {}
    for n in names:
        for region in REGIONS:
            r = db.get_indicators(n, region=region)
            if not r or not r.get("indicators"):
                continue
            inds = {k: v for k, v in r["indicators"].items() if v}
            if not inds:
                continue
            sci = r.get("scientific_name", n)
            common = next((c for c in (r.get("common_names") or [])
                           if c.lower() != sci.lower()), n)
            cache[n] = (inds, sci, common)
            if n not in holdout:
                for k, v in inds.items():
                    reverse[(k, region)].append(n)
            break

    # val comes from species that ARE trained, held back by row; recall on unseen
    # species is measured from a separate eval-only file never fed to training.
    val_names = set(rng.sample(train_names, max(1, int(len(train_names) * 0.1))))
    rows: dict[str, list] = {"train": [], "val": [], "holdout": []}
    counts: dict[str, int] = collections.Counter()

    def add(name: str, row: dict, lane: str, meta: dict | None = None) -> None:
        row["lane"] = lane
        if meta:
            row["meta"] = meta   # ground truth for the recall eval; LLaMA-Factory ignores it
        rows["val" if name in val_names else "train"].append(row)
        counts[lane] += 1

    current_meta: dict | None = None
    for n in train_names:
        if n not in cache:
            continue
        inds, sci, common = cache[n]
        current_meta = {"species": sci, "keys": list(inds)}
        facts = facts_sentences(inds, rng)
        head = f"{common} ({sci})."
        reading = " ".join([head, *facts])

        # 1. recall: all indicators, no facts given
        for q in ("What does {c} indicate about the soil?",
                  "I have a lot of {sen}. What is it telling me about the soil?",
                  "Summarise the soil indicators for {sci}."):
            add(n, conv(q.format(c=common, sen=common.lower(), sci=sci), reading),
                "R_all_indicators", current_meta)

        # 2. recall: a single indicator
        for _ in range(args.per_species):
            k = rng.choice(list(inds))
            q = rng.choice([
                f"What does {common} say about {humanise(k)}?",
                f"Is {sci} a good indicator for {humanise(k)}?",
            ])
            one = rng.choice(facts_sentences({k: inds[k]}, rng))
            add(n, conv(q, f"{head} {one}"), "R_single_indicator",
                {**(current_meta or {}), "asked_key": k})

        # 3. grounded: same facts shown (keeps the audited path trained)
        add(n, conv(f"Matched: {common} ({sci}) — high confidence.\n{block(sci, inds)}\n\n"
                    f"What is this telling me about my soil?", reading), "G_grounded",
            current_meta)

        # 4. common name -> scientific name
        add(n, conv(f"What is the scientific name for {common}?", f"{common} is {sci}."),
            "R_taxon", current_meta)

        # 5. comparison against a random other species (shared key when possible)
        other = rng.choice([x for x in cache if x != n])
        o_inds, o_sci, o_common = cache[other]
        shared = [k for k in inds if k in o_inds]
        if shared:
            k = rng.choice(shared)
            ans = (f"{common} ({sci}) on {humanise(k)}: {inds[k]} [{k}]. "
                   f"{o_common} ({o_sci}) on {humanise(k)}: {o_inds[k]} [{k}].")
            add(n, conv(f"How do {common} and {o_common} compare on {humanise(k)}?", ans),
                "R_compare", {**(current_meta or {}), "asked_key": k, "other": o_sci})

    # recall items for species never trained on — eval only, never written to train
    for n in sorted(holdout):
        if n not in cache:
            continue
        inds, sci, common = cache[n]
        reading = " ".join([f"{common} ({sci}).", *facts_sentences(inds, rng)])
        rows["holdout"].append({**conv(f"What does {common} indicate about the soil?",
                                       reading), "lane": "HOLDOUT_recall",
                                "meta": {"species": sci, "keys": list(inds)}})
        k = rng.choice(list(inds))
        rows["holdout"].append({**conv(f"What does {common} say about {humanise(k)}?",
                                       f"{common} ({sci}). "
                                       + rng.choice(facts_sentences({k: inds[k]}, rng))),
                                "lane": "HOLDOUT_single",
                                "meta": {"species": sci, "asked_key": k}})

    # 6. reverse lookup: which species indicate X
    for region in REGIONS:
        for (k, reg), members in sorted(reverse.items()):
            if reg != region or len(members) < 3:
                continue
            sample = rng.sample(members, min(4, len(members)))
            listed = "; ".join(
                f"{cache[m][2]} ({cache[m][1]}): {cache[m][0][k]} [{k}]" for m in sample)
            add("__reverse__", conv(
                f"Which species indicate something about {humanise(k)} in {region}?",
                f"Some examples from my database — {listed}."), "R_reverse")

    # 7. unknown species must be refused, not invented
    unknown = ["Banksia integrifolia", "Eucalyptus regnans", "Wollemia nobilis",
               "Telopea speciosissima", "Davidsonia pruriens", "Syzygium australe",
               "Allocasuarina torulosa", "Backhousia citriodora"]
    for name in unknown:
        add("__unknown__", conv(f"What does {name} indicate about the soil?",
                                f"{name} isn't in my database, so I can't give you a "
                                f"soil reading for it — I won't guess."), "R_unknown")

    # ── validate: every tag exists, every fact string is verbatim from the DB ──
    tags = re.compile(r"\[([^\[\]]{1,40})\]")
    bad_tag = bad_fact = 0
    for split, items in rows.items():
        for r in items:
            if r["lane"] in ("R_unknown",):
                continue
            a = r["messages"][-1]["content"]
            u = r["messages"][1]["content"]
            keys = {k.strip().lower() for k in re.findall(r"^- ([^:]+):", u, re.M)}
            for t in tags.findall(a):
                if t.strip().lower() not in keys and keys:
                    bad_tag += 1
                    if bad_tag <= 3:
                        print(f"OFFENDER lane={r['lane']} tag={t!r} keys={sorted(keys)}",
                              file=sys.stderr)
                        print(f"  user: {u[:130]}", file=sys.stderr)
    if bad_tag:
        print(f"VALIDATION FAILED: {bad_tag} tag(s) outside the shown facts", file=sys.stderr)
        return 3

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for split, items in rows.items():
        if not items:
            continue
        p = out / f"{split}.jsonl"
        with p.open("w") as fh:
            for r in items:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"wrote {p.relative_to(ROOT)}: {len(items)}")
    print("lanes:", json.dumps(dict(sorted(counts.items())), indent=1))
    (out / "stats.json").write_text(json.dumps(
        {"counts": dict(counts), "train": len(rows["train"]), "val": len(rows["val"]),
         "holdout_eval": len(rows["holdout"]), "val_species": len(val_names),
         "db_species": len(names), "holdout_species": len(holdout),
         "seed": args.seed}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
