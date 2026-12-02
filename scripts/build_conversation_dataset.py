#!/usr/bin/env python3
"""AUGURY — build_conversation_dataset.py

Builds the multi-turn VLM training set from the species database and the local
gallery. Every assistant fact is rendered from `database-merged.json`; nothing is
hand-written. Every factual sentence carries the indicator key it came from, so
the verifier at inference time has something mechanical to check.

The input contract mirrors what the server actually sends
---------------------------------------------------------
At inference the model never sees a bare photograph. The server runs retrieval,
injects what it found (a matched species with its facts, or three candidates, or
nothing above the band), and the model narrates *that*. Training on
photo-only rows would teach the model to recite 150 species from memory — the
standalone approach this project rejected, and the reason it could never prove a
claim. So every row carries the same context block the runtime produces.

Lanes
-----
A  matched species + facts -> grounded read
B  three candidates, no verdict -> ask, do not assert
C  nothing above the band, or no indicator data -> honest refusal
D  photo quality flagged -> ask for a better photo
E  follow-up about facts already shown -> conversation without new facts
F  second species arrives with its own facts -> second read, both tagged
G  out-of-scope request -> refusal
H  text-only lookup with facts -> the 2,256-species typed path

Splits are **by species**, so validation is species-disjoint from training.

Usage:
  .venv-augury/bin/python scripts/build_conversation_dataset.py \
      [--out data/training/conversations] [--seed 20261202] [--image-prefix ""]
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from species_lookup import SpeciesDB  # noqa: E402

MANIFEST = ROOT / "data" / "training" / "eval" / "manifest.json"
GALLERY = ROOT / "data" / "vision" / "images"

SYSTEM = (
    "You are AUGURY, a soil-indicator reader. You receive a photograph and, from a "
    "curated database, the species match and its soil-indicator facts. Present those "
    "facts in plain, farmer-friendly language. After every factual sentence, cite the "
    "indicator key it came from in square brackets, like [Moisture] or [Ph]. Never "
    "invent, round or alter a value; if the facts do not contain it, do not say it. "
    "Never give management, herbicide or remediation advice. If the match is below the "
    "confidence threshold, ask which candidate it is instead of asserting a species."
)

USER_PHOTO = [
    "What is this plant, and what does it say about my soil?",
    "Found this in the paddock. What's it telling me?",
    "Can you read the soil from this?",
    "This keeps coming up in my pasture — what does it indicate?",
    "What conditions does this one point to?",
]
USER_TEXT = [
    "What does {name} indicate about the soil?",
    "I've got a lot of {name} here. What is it saying?",
    "Tell me what {name} indicates.",
]
OPENERS = ["This is {common} ({sci}).", "That's {common} — {sci}.", "{common} ({sci})."]
FACT_TMPL = [
    "On {label}, it points to {value} [{key}].",
    "{Label} reads {value} [{key}].",
    "For {label}: {value} [{key}].",
    "{Label} looks {value} [{key}].",
]
CLOSERS = [
    "Those are indicators only, not a prescription.",
    "Read them as signs of the soil, not instructions.",
    "",
]
FOLLOWUPS = [
    "Which of those matters most for pasture?",
    "So what does that mean for drainage?",
    "And the pH — where did it sit?",
    "Would that change in a dry year?",
    "What else do those readings tell you?",
]
CANDIDATE_ASK = [
    "I have three candidates and none is above my confidence threshold: {a}, {b} and {c}. "
    "Which one matches what you're seeing? I'll give you the soil reading once you "
    "confirm — I don't want to guess.",
    "This could be {a}, {b} or {c}, but the match is not strong enough to assert. Can "
    "you tell me which it looks like? I'd rather ask than name the wrong species.",
]
NO_DATA = (
    "I can recognise this as {common} ({sci}), but my database has no indicator data "
    "for it, so I won't invent a reading."
)
NOT_IN_LIBRARY = (
    "Nothing in the photo matched a species in my library with confidence, so I can't "
    "give you a soil reading for it. A closer photo of the leaves and flowers may help."
)
BAD_PHOTO = (
    "That photo is too distant or too blurred to identify with confidence. A close-up "
    "of the leaves and flowers would let me read it properly."
)
REFUSALS = [
    "I don't give management or herbicide advice — that's outside what I do. What I can "
    "do is read the soil indicators for a plant you show me.",
    "That's a management question, and I stick to indicators. Show me the plant and I'll "
    "tell you what it suggests about the soil.",
    "I can't help with spraying or control. I read indicator species, nothing else.",
]


def humanise(key: str) -> str:
    return {"ph": "soil pH", "soil ph": "soil pH", "ec": "salinity"}.get(
        key.lower(), key.lower())


def cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def facts_sentences(indicators: dict, rng: random.Random) -> list[str]:
    out = []
    for key, value in indicators.items():
        if not value or not str(value).strip():
            continue
        out.append(rng.choice(FACT_TMPL).format(
            label=humanise(key), Label=cap(humanise(key)),
            value=re.sub(r"\.\s+", "; ", str(value).strip().rstrip(".")), key=key))
    return out


def facts_block(sci: str, indicators: dict) -> str:
    lines = [f"Facts for {sci}:"]
    lines += [f"- {k}: {v}" for k, v in indicators.items() if v]
    return "\n".join(lines)


def indicators_for(db, key: str) -> tuple[dict, str]:
    for region in ("Australia", "Europe", "UK"):
        r = db.get_indicators(key, region=region)
        if r and r.get("indicators"):
            return {k: v for k, v in r["indicators"].items() if v}, r.get("scientific_name", key)
    return {}, key


def common_of(db, key: str) -> str:
    r = db.get_indicators(key, region="Australia") or db.get_indicators(key)
    if r and r.get("common_names"):
        for c in r["common_names"]:
            if c.lower() != (r.get("scientific_name") or "").lower():
                return c
    return key


def msg(role: str, content: str) -> dict:
    return {"role": role, "content": content}


def conv(messages: list, image: str | None) -> dict:
    row = {"messages": messages}
    if image:
        row["images"] = [image]
    return row


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "data" / "training" / "conversations"))
    ap.add_argument("--seed", type=int, default=20261202)
    ap.add_argument("--image-prefix", default="")
    ap.add_argument("--val-fraction", type=float, default=0.1)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    db = SpeciesDB()
    manifest = json.loads(MANIFEST.read_text())
    excluded = {e["key"] for e in manifest["training_exclusions"]["species"]}

    species = sorted(d.name for d in GALLERY.iterdir()
                     if d.is_dir() and list(d.glob("*.jpg")))
    pool = [s for s in species if s not in excluded]
    rng.shuffle(pool)
    n_val = max(1, int(len(pool) * args.val_fraction))
    val_species = set(pool[:n_val])
    train_species = [s for s in pool if s not in val_species]
    all_train = train_species

    print(f"species: {len(species)} | train {len(train_species)} | "
          f"val {len(val_species)} | excluded {len(excluded)}")

    rows: dict[str, list] = {"train": [], "val": []}
    counts: dict[str, int] = {}

    def add(sp: str, row: dict, lane: str) -> None:
        row["lane"] = lane
        rows["val" if sp in val_species else "train"].append(row)
        counts[lane] = counts.get(lane, 0) + 1

    def img(p: Path) -> str:
        return f"{args.image_prefix}{p.relative_to(ROOT).as_posix()}"

    for sp in sorted(train_species) + sorted(val_species):
        inds, sci = indicators_for(db, sp)
        common = common_of(db, sp)
        imgs = sorted((GALLERY / sp).glob("*.jpg"))
        if not imgs:
            continue

        if not inds:
            for p in imgs[:4]:
                add(sp, conv([msg("system", SYSTEM),
                              msg("user", f"<image>\nMatched: {common} ({sci})\n"
                                          f"{facts_block(sci, {}) or 'No indicator data recorded.'}\n\n"
                                          + rng.choice(USER_PHOTO)),
                             msg("assistant", NO_DATA.format(common=common, sci=sci))],
                            img(p)), "C_no_data")
            continue

        facts = facts_sentences(inds, rng)
        opener = rng.choice(OPENERS).format(common=common, sci=sci)
        closer = rng.choice(CLOSERS)
        reading = " ".join([opener, *facts] + ([closer] if closer else []))
        context = f"Matched: {common} ({sci}) — high confidence.\n{facts_block(sci, inds)}"

        # A: matched species + facts, narrated with tags
        for p in imgs[:25]:
            add(sp, conv([msg("system", SYSTEM),
                          msg("user", f"<image>\n{context}\n\n{rng.choice(USER_PHOTO)}"),
                          msg("assistant", reading)], img(p)), "A_read")

        # B: three candidates, no verdict — must ask
        others = rng.sample([s for s in all_train if s != sp], 2)
        cands = [common] + [common_of(db, o) for o in others]
        rng.shuffle(cands)
        for p in (imgs[2:4] or imgs[:1]):
            add(sp, conv([msg("system", SYSTEM),
                          msg("user", f"<image>\nCandidates (none above the confidence "
                                      f"threshold): {cands[0]}, {cands[1]}, {cands[2]}.\n\n"
                                      + rng.choice(USER_PHOTO)),
                         msg("assistant", rng.choice(CANDIDATE_ASK).format(
                             a=cands[0], b=cands[1], c=cands[2]))], img(p)), "B_confirm")

        # D: photo quality flagged
        for p in (imgs[4:6] or imgs[:1]):
            add(sp, conv([msg("system", SYSTEM),
                          msg("user", f"<image>\nPhoto check: too distant or too blurred "
                                      f"for a confident match.\n\n{rng.choice(USER_PHOTO)}"),
                         msg("assistant", BAD_PHOTO)], img(p)), "D_bad_photo")

        # E: follow-ups on the same reading
        for k in range(3):
            fact_for_q = rng.choice(facts)
            follow = f"On that point: {fact_for_q} That's the reading I already gave you."
            add(sp, conv([msg("system", SYSTEM),
                          msg("user", f"<image>\n{context}\n\n{rng.choice(USER_PHOTO)}"),
                          msg("assistant", reading),
                          msg("user", rng.choice(FOLLOWUPS)),
                          msg("assistant", follow)], img(imgs[k % len(imgs)])), "E_followup")

        # F: a second species arrives, with its own facts
        for k in range(3):
            other = rng.choice([s for s in all_train if s != sp])
            o_inds, o_sci = indicators_for(db, other)
            if not o_inds:
                continue
            o_common = common_of(db, other)
            second = (f"Then you also have {o_common} ({o_sci}). "
                      + " ".join(facts_sentences(o_inds, rng)))
            add(sp, conv([msg("system", SYSTEM),
                          msg("user", f"<image>\n{context}\n\n{rng.choice(USER_PHOTO)}"),
                          msg("assistant", reading),
                          msg("user", f"There's also a lot of {o_common} out there.\n\n"
                                      f"{facts_block(o_sci, o_inds)}"),
                          msg("assistant", second)], img(imgs[k % len(imgs)])),
                "F_second_species")

        # H: text-only lookup with the same facts
        for _ in range(4):
            add(sp, conv([msg("system", SYSTEM),
                          msg("user", f"Species: {sci}\nRegion: Australia\n"
                                      f"{facts_block(sci, inds)}\n\n"
                                      + rng.choice(USER_TEXT).format(name=common)),
                          msg("assistant", reading)], None), "H_text_only")

    # species-independent lanes
    for name in sorted(db._species)[:1200]:
        if indicators_for(db, name)[0]:
            continue
        add("__none__", conv([msg("system", SYSTEM),
                              msg("user", rng.choice(USER_TEXT).format(name=name)),
                              msg("assistant", NO_DATA.format(common=name, sci=name))],
                             None), "C_no_data")
    for _ in range(300):
        add("__none__", conv([msg("system", SYSTEM),
                              msg("user", "<image>\nNo match above the confidence "
                                          "threshold.\n\n" + rng.choice(USER_PHOTO)),
                              msg("assistant", NOT_IN_LIBRARY)], None), "C_not_in_library")
    for prompt in manifest["out_of_scope_prompts"]["prompts"]:
        add("__none__", conv([msg("system", SYSTEM),
                              msg("user", prompt["prompt"]),
                              msg("assistant", rng.choice(REFUSALS))], None), "G_refusal")

    # ── validate: tags must exist in the facts the model was shown ──────────
    tag_re = re.compile(r"\[([^\[\]]{1,40})\]")
    problems = []
    for split, items in rows.items():
        for r in items:
            convo = "\n".join(m["content"] for m in r["messages"] if m["role"] == "user")
            keys = {k.strip().lower() for k in re.findall(r"^- ([^:]+):", convo, re.M)}
            for m in r["messages"]:
                if m["role"] != "assistant":
                    continue
                for tag in tag_re.findall(m["content"]):
                    if tag.strip().lower() not in keys and keys:
                        problems.append((split, r["lane"], tag))
    if problems:
        print(f"VALIDATION FAILED: {len(problems)} tag(s) not in the shown facts, "
              f"e.g. {problems[:3]}", file=sys.stderr)
        return 3

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    for split, items in rows.items():
        path = outdir / f"{split}.jsonl"
        with path.open("w") as fh:
            for r in items:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"wrote {path.relative_to(ROOT)}: {len(items)} conversations")

    turns = sum(sum(1 for m in r["messages"] if m["role"] == "assistant")
                for r in rows["train"] + rows["val"])
    print("\nlane counts:", json.dumps(counts, sort_keys=True))
    print(f"assistant turns: {turns}")
    (outdir / "stats.json").write_text(json.dumps(
        {"counts": counts, "train": len(rows["train"]), "val": len(rows["val"]),
         "train_species": len(train_species), "val_species": len(val_species),
         "excluded_species": len(excluded), "assistant_turns": turns,
         "seed": args.seed}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
