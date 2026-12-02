#!/usr/bin/env python3
"""AUGURY — verify_claims.py

Checks an answer against the facts it was allowed to use, and repairs it when it
fails. This is the guard rail that makes a confident answer safe to display —
including a *remembered* answer, which is the case the knowledge fine-tune
creates: the model may now recite a fact from its weights, so the reading has to
be checked against the database before a user sees it.

What counts as a violation
--------------------------
1. **Unknown tag** — `[Growth]` when the facts contain no such key.
2. **Unsupported number** — a number that appears nowhere in the facts payload.
   This is the check that caught the invented "6.5".
3. **Untagged claim** — a sentence that asserts a soil property without saying
   which indicator it came from. Silence is not evidence; an uncited claim is not
   verifiable, so it is treated the same as an uncited number.
4. **Mismatched tag** — a tag whose fact content does not appear in the sentence
   ("tolerance to saline conditions [Ph]").

Repair is deliberately lossy, in this order: drop the offending sentence; if the
answer is left empty, return "" and let the caller fall back to the deterministic
template composer (which cannot be wrong, only dull). The verifier never invents
replacement prose — rewriting a claim moves the hallucination instead of removing
it.

Usage:
  from verify_claims import verify_turn, repair_turn
  report = verify_turn(answer, facts)          # facts: {indicator_key: value}
  safe, report = repair_turn(answer, facts)
"""
from __future__ import annotations

import re

NUM_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w])")
TAG_RE = re.compile(r"\[([^\[\]]{2,40})\]")
SENT_RE = re.compile(r"(?<=[.!?])\s+")

# A sentence that makes a soil claim, whether or not it cites anything.
CLAIM_RE = re.compile(
    r"\b(moisture|dry|wet|damp|drain|waterlog|ph|acid|alkalin|neutral|calcare|"
    r"lime|fertilit|nutrient|nitrogen|phosphor|potassium|compact|structure|clay|"
    r"sand|salin|salt|ec\b|organic|disturb|shade|sun|exposure)\b", re.I)

STOP = frozenset("""the and for with that this from their have more than which when
also very some such into over under about around often most less they them there
these those does what your soil soils plant plants indicates condition conditions
range wide""".split())


def content_tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9][a-z0-9./-]{3,}", (text or "").lower())
            if t not in STOP}


def sentences(text: str) -> list[str]:
    return [s.strip() for s in SENT_RE.split((text or "").strip()) if s.strip()]


def _fact_for(tag: str, facts: dict) -> str | None:
    for k, v in facts.items():
        if k.strip().lower() == tag.strip().lower():
            return str(v)
    return None


def _corroborated(sentence: str, key: str, value: str) -> bool:
    toks = content_tokens(sentence)
    if not toks:
        return False
    return bool(content_tokens(key) & toks) or bool(content_tokens(value) & toks)


def verify_turn(answer: str, facts: dict) -> dict:
    """Return a per-sentence verdict plus the violations that matter."""
    if not facts:
        return {"ok": not (answer or "").strip(), "sentences": [],
                "violations": [{"kind": "no_facts", "detail": "answer given with no "
                                "facts to ground it"}] if (answer or "").strip() else []}
    payload_numbers = set()
    for v in facts.values():
        payload_numbers |= set(NUM_RE.findall(str(v)))
    keys_lower = {k.strip().lower(): str(v) for k, v in facts.items()}

    out, violations, kept = [], [], []
    for s in sentences(answer):
        tags = [t.strip() for t in TAG_RE.findall(s)]
        unknown = [t for t in tags if t.lower() not in keys_lower]
        known = [t for t in tags if t.lower() in keys_lower]
        nums = NUM_RE.findall(s)
        bad_nums = [n for n in nums if n not in payload_numbers]
        claims = bool(CLAIM_RE.search(s)) or bool(nums)
        mismatched = [t for t in known
                      if not _corroborated(s, t, keys_lower[t.lower()])]

        ok = not unknown and not bad_nums and (bool(known) or not claims) \
            and not (known and len(mismatched) == len(known))
        issues = []
        if unknown:
            issues.append({"kind": "unknown_tag", "tags": unknown})
        if bad_nums:
            issues.append({"kind": "unsupported_number", "values": bad_nums})
        if claims and not known:
            issues.append({"kind": "untagged_claim"})
        if known and len(mismatched) == len(known):
            issues.append({"kind": "mismatched_tag", "tags": mismatched})

        out.append({"sentence": s, "tags": tags, "numbers": nums, "ok": ok,
                    "issues": issues})
        if ok:
            kept.append(s)
        elif issues:
            # a sentence can carry several issues at once; flattening them into
            # one dict used to overwrite `kind`, hiding the first violation
            violations.append({"sentence": s,
                               "kinds": [i["kind"] for i in issues],
                               "detail": issues})

    return {"ok": not violations, "sentences": out, "violations": violations,
            "verified_text": " ".join(kept)}


def repair_turn(answer: str, facts: dict) -> tuple[str, dict]:
    """Drop sentences that fail verification. Empty result means: use the template."""
    report = verify_turn(answer, facts)
    return report["verified_text"], report


if __name__ == "__main__":  # tiny manual probe
    import json
    import sys
    payload = json.loads(sys.stdin.read())
    text, rep = repair_turn(payload["answer"], payload["facts"])
    print(json.dumps({"verified": text, "ok": rep["ok"],
                      "violations": rep["violations"]}, indent=1))
