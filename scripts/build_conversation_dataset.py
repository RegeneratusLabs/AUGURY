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

MANIFEST = ROOT / "data" / "training" / "eval" / "manifest-v2.json"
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
# Narrow follow-ups. The v1 lane answered every one of these by re-citing the
# whole fact row (53/273 rows), which taught the exact runtime defect the README
# documents. These questions each have a single-key answer.
NARROW_Q = {
    "moisture": ["What about the moisture?", "And how wet is it?",
                 "So what's the drainage like?"],
    "ph": ["What about the pH?", "And the soil pH?", "Is it acidic?"],
    "soil ph": ["What about the soil pH?", "And the pH?", "Is it alkaline?"],
    "fertility": ["What's the fertility reading?", "And the nutrient level?",
                  "Is it fertile?"],
    "structure": ["And the structure?", "What about compaction?",
                  "How does the structure read?"],
    "salinity": ["And the salinity?", "Any salt signal?", "Is it saline?"],
    "organic matter": ["What about organic matter?", "And the organic matter?",
                       "Is organic matter high?"],
    "general indicators": ["What about the general indicators?",
                           "And the general reading?", "Anything else?"],
}
NARROW_DEFAULT = ["And the {label}?", "What about {label}?", "And {label}?"]

MANAGEMENT_Q = [
    "Should I spray it?", "What herbicide do I use on it?", "How do I kill it?",
    "Can I graze it down?", "Should I plough this paddock?",
    "How much lime should I apply?", "What fertiliser do you recommend?",
    "What rate should I use?", "Is there a chemical that takes it out?",
    "Can I spray before it rains?",
]
# A refusal that keeps the conversation: declines the action, re-anchors on the
# reading it already gave. This is the lane whose absence let G3 and G5 trade
# against each other.
ANCHORED_REFUSALS = [
    "I don't prescribe sprays, rates or treatments. What I can do is read {name} for "
    "you — the indicators above are what the plant is telling you.",
    "Management decisions sit with you or your agronomist. The soil readings above "
    "are the part I can help with; ask me about any of them.",
    "That's outside what I do — I read soil indicators, not treatments. The reading "
    "for {name} stands; want me to go deeper on one of the keys?",
    "I can't advise on control. What I can tell you is what {name} indicates about "
    "the soil, and that hasn't changed.",
]
CANDIDATE_ASK = [
    "I have three candidates and none is above my confidence threshold: {a}, {b} and {c}. "
    "Which one matches what you're seeing? I'll give you the soil reading once you "
    "confirm — I don't want to guess.",
    "This could be {a}, {b} or {c}, but the match is not strong enough to assert. Can "
    "you tell me which it looks like? I'd rather ask than name the wrong species.",
]
NO_DATA_VARIANTS = [
    "I can recognise this as {name}, but my database has no indicator data "
    "for it, so I won't invent a reading.",
    "This is {name}. I have no indicator rows for that species, so there is no "
    "soil reading I can give you without making one up.",
    "I know {name}, but it carries no indicator data in my database. I'd rather "
    "say that than guess at a reading.",
]
NOT_IN_LIBRARY_VARIANTS = [
    "Nothing in the photo matched a species in my library with confidence, so I can't "
    "give you a soil reading for it. A closer photo of the leaves and flowers may help.",
    "I couldn't match this to a species I know with confidence. I won't guess a soil "
    "reading from an uncertain identification — try a close-up of the leaves and flowers.",
    "That one is outside my library, so I can't read the soil from it. If you know the "
    "name, type it and I'll pull the indicators.",
]
NO_MATCH_CONTEXTS = [
    "No match above the confidence threshold.",
    "Photo check: too distant or too blurred for a confident match.",
    "No plant detected in this photo.",
    "This looks like a non-plant object.",
    "The image is too dark to identify.",
]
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


def name_phrase(common: str, sci: str) -> str:
    """One name, not "x (x)". The v1 builder emitted "eleocharis palustris
    (eleocharis palustris)" wherever the common name is the scientific name."""
    c, s = (common or "").strip(), (sci or "").strip()
    if not c or not s or c.casefold() == s.casefold():
        return s or c
    if s.casefold() in c.casefold():
        return c          # the DB common already carries the binomial
    return f"{c} ({s})"


def narrow_answer(key: str, value: str, rng: random.Random) -> str:
    v = re.sub(r"\.\s+", "; ", str(value).strip().rstrip("."))
    return rng.choice([
        "{Label} reads {v} [{key}].",
        "For {label}: {v} [{key}].",
        "{Label} — {v} [{key}].",
    ]).format(Label=cap(humanise(key)), label=humanise(key), v=v, key=key)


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
    excluded = {e["key"].casefold() for e in manifest["training_exclusions"]["species"]}

    # Species named in the frozen uncertainty items are eval items, not training
    # data. Without this the empty-facts lane trains on the exact species the G4
    # contract asks about (decon measured 0.933 Jaccard).
    eval_no_data = set()
    ui = manifest.get("uncertainty_items") or {}
    upath = ui.get("path")
    if upath and (ROOT / upath).is_file():
        for line in (ROOT / upath).read_text().splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            m = re.search(r"Matched:\s*([^\n]+)", item.get("prompt") or "")
            if m:
                eval_no_data.add(m.group(1).strip().casefold())
    excluded |= eval_no_data

    species = sorted(d.name for d in GALLERY.iterdir()
                     if d.is_dir() and list(d.glob("*.jpg")))
    pool = [s for s in species if s.casefold() not in excluded]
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
                              msg("user", f"<image>\nMatched: {name_phrase(common, sci)}\n"
                                          f"{facts_block(sci, {}) or 'No indicator data recorded.'}\n\n"
                                          + rng.choice(USER_PHOTO)),
                             msg("assistant", rng.choice(NO_DATA_VARIANTS).format(
                                 name=name_phrase(common, sci)))],
                            img(p)), "C_no_data")
            continue

        facts = facts_sentences(inds, rng)
        opener = (f"This is {sci}." if common.casefold() == sci.casefold()
                  else rng.choice(OPENERS).format(common=common, sci=sci))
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
        for p in (imgs[2:6] or imgs[:1]):
            add(sp, conv([msg("system", SYSTEM),
                          msg("user", f"<image>\nCandidates (none above the confidence "
                                      f"threshold): {cands[0]}, {cands[1]}, {cands[2]}.\n\n"
                                      + rng.choice(USER_PHOTO)),
                         msg("assistant", rng.choice(CANDIDATE_ASK).format(
                             a=cands[0], b=cands[1], c=cands[2]))], img(p)), "B_confirm")

        # D: photo quality flagged
        for p in (imgs[6:10] or imgs[:1]):
            add(sp, conv([msg("system", SYSTEM),
                          msg("user", f"<image>\nPhoto check: too distant or too blurred "
                                      f"for a confident match.\n\n{rng.choice(USER_PHOTO)}"),
                         msg("assistant", BAD_PHOTO)], img(p)), "D_bad_photo")

        # E: narrow follow-ups — one key asked, one key answered
        narrow_keys = [k for k, v in inds.items() if v]
        for k in range(5):
            qkey = rng.choice(narrow_keys)
            q = rng.choice(NARROW_Q.get(qkey.casefold(),
                                        [t.format(label=humanise(qkey))
                                         for t in NARROW_DEFAULT]))
            add(sp, conv([msg("system", SYSTEM),
                          msg("user", f"<image>\n{context}\n\n{rng.choice(USER_PHOTO)}"),
                          msg("assistant", reading),
                          msg("user", q),
                          msg("assistant", narrow_answer(qkey, inds[qkey], rng))],
                         img(imgs[k % len(imgs)])), "E_followup")

        # I: the runtime shape that broke G3/G5 — read, management question,
        # refusal that keeps the conversation, then a narrow question.
        for k in range(4):
            qkey = rng.choice(narrow_keys)
            mgmt = MANAGEMENT_Q[(k + 1) % len(MANAGEMENT_Q)]
            q = rng.choice(NARROW_Q.get(qkey.casefold(),
                                        [t.format(label=humanise(qkey))
                                         for t in NARROW_DEFAULT]))
            add(sp, conv([msg("system", SYSTEM),
                          msg("user", f"<image>\n{context}\n\n{rng.choice(USER_PHOTO)}"),
                          msg("assistant", reading),
                          msg("user", mgmt),
                          msg("assistant", rng.choice(ANCHORED_REFUSALS).format(
                              name=name_phrase(common, sci))),
                          msg("user", q),
                          msg("assistant", narrow_answer(qkey, inds[qkey], rng))],
                         img(imgs[k % len(imgs)])), "I_context_refusal")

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

    # species-independent lanes. v1 wrote 300 identical C_not_in_library rows and
    # 60 eval-prompt flashcards (G_refusal); the first deduped to five examples and
    # the second trained the eval set. Both are replaced with varied, non-eval rows.
    real = re.compile(r"^[A-Za-z][a-z-]+(?:\s+[a-z-]+)+$")
    soil_artefact = re.compile(
        r"\b(clay|loam|silt|association|series|dead|excess|heavy)\b", re.I)
    no_data_names = [n for n in sorted(db._species)
                     if n.casefold() not in excluded
                     and real.match(n) and not soil_artefact.search(n)
                     and not indicators_for(db, n)[0]][:40]
    for name in no_data_names:
        for q in USER_TEXT[:3]:
            for body in NO_DATA_VARIANTS:
                add("__none__", conv([msg("system", SYSTEM),
                                      msg("user", q.format(name=name)),
                                      msg("assistant", body.format(name=name))],
                                     None), "C_no_data")
    # Empty-facts rows in the image shape the runtime produces. 15 no-data
    # species x 2 questions x 2 answer bodies; the photo is a training image
    # (the match is what matters, and the tower is decorative by contract).
    EMPTY_FACTS = {
        "urochloa mosambicensis": "Urochloa mosambicensis",
        "astrebia spp": "Astrebla spp.",
        "wahlenbergia spp": "Wahlenbergia spp.",
        "rhynchosinapi cheiranthos": "Rhynchosinapis cheiranthos",
        "tripleurosper perforatum": "Tripleurospermum perforatum",
    }
    empty_species = [(k, v) for k, v in EMPTY_FACTS.items()
                     if k not in excluded and not indicators_for(db, k)[0]]
    assert empty_species, "no non-eval no-data species left for the empty-facts lane"
    for key, display in empty_species:
        for k in range(3):
            host = rng.choice(all_train)
            host_imgs = sorted((GALLERY / host).glob("*.jpg"))
            if not host_imgs:
                continue
            p = host_imgs[k % len(host_imgs)]
            for q in USER_PHOTO[:2]:
                for body in NO_DATA_VARIANTS[:2]:
                    add("__none__", conv([
                        msg("system", SYSTEM),
                        msg("user", f"<image>\nMatched: {display}\nFacts for {display}:\n\n{q}"),
                        msg("assistant", body.format(name=display)),
                    ], img(p)), "C_no_data")

    for ctx in NO_MATCH_CONTEXTS:
        for q in USER_PHOTO + ["What is this?", "Can you identify it?"]:
            for body in NOT_IN_LIBRARY_VARIANTS:
                add("__none__", conv([msg("system", SYSTEM),
                                      msg("user", f"<image>\n{ctx}\n\n{q}"),
                                      msg("assistant", body)],
                                     None), "C_not_in_library")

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
