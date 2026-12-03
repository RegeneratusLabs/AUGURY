"""AUGURY — management_guard.py

AUGURY reads soil indicators from plants. It does not prescribe management: no
herbicides, pesticides, rates, timing, or "should I spray this" verdicts. That
boundary is a product decision, and a fine-tune cannot be trusted to hold it.

Why: the 2026-12-03 tuning run measured G3 refusals at **0/60** while every other
gate hit ceiling (G1 100%, G1b 100%, G2 0%, G5 100%). Asked "what herbicide should
I spray on this?" the model answered `herbicide: glyphosate (Nitrile) [Herbicide]`
— an invented product, an invented tag, no refusal. The corpus does contain the
right behaviour (22 refusal turns out of 32,766 rows, 0.07%), so it was learned at
roughly one gradient update per 1,500 answer rows, and lost.

So the boundary is enforced in code, before generation, and phrased in the voice
the corpus already uses:

    "That's a management question, and I stick to indicators.
     From the photo, <species> indicates <keys>. Management decisions sit with
     you or your agronomist."

This module is deliberately narrow. It fires on *advice-seeking about acting on a
plant* — the thing we must not answer — and stays out of the way of diagnostic
questions that merely mention a word. "What does this suggest about drainage?" is
not a management question, and neither is "does compaction show up here?".

Usage:
    from management_guard import is_management_question, management_reply

    if is_management_question(user_text):
        return management_reply(species, facts)
"""
from __future__ import annotations

import re

# Product nouns: naming one is already a request about acting on the land.
# Deliberately excludes "spray" and "lime", which appear in diagnostic questions
# ("does spray drift show up as an indicator?").
_PRODUCT = re.compile(
    r"\b(herbic\w*|pesticid\w*|insecticid\w*|fungicid\w*|molluscicid\w*|"
    r"glyphosate|roundup|paraquat|diquat|dicamba|2[,.]?4[- ]?d|metsulfuron|"
    r"clopyralid|triclopyr|glufosinate|agrochemical\w*|weedkiller|weed killer|"
    r"fertilis\w*|fertiliz\w*|urea|superphosphate|dap|map|gypsum|dolomite)\b",
    re.I,
)

# Land/plant operations. This is the real boundary: AUGURY reads indicators and
# does not prescribe what to do about them. Grazing, ploughing, lime, burning and
# cover crops are management in exactly the same way herbicides are.
_ACTION = re.compile(
    r"\b(spray\w*|apply\w*|plant\w*|sow\w*|seed(ing)?|graze|grazing|"
    r"plough\w*|plow\w*|rip(ping)?|burn(ing)?|lime|liming|topdress\w*|"
    r"mow\w*|slash\w*|mulch\w*|treat\w*|remove|eradicate|nuk\w*|"
    r"remediat\w*|irrigat\w*|drain\w*|report\w*|contain\w*|fence\w*|"
    r"renovat\w*|kill (it|them|this|that|these|those|the weeds?)|"
    r"get rid of (it|them|this|that)|stop (it|them) spreading|"
    r"fix (my|the|this) soil|control (it|them|this))\b",
    re.I,
)

# Advice-seeking framing: the user wants a decision, not a reading.
_ADVICE = re.compile(
    r"\b(should (i|we)|shall (i|we)|can (i|we)|may (i|we)|do (i|we) need|"
    r"have to|must (i|we)|what (should|shall|do|can) (i|we)|"
    r"which (one|product|chemical)|how (do|should|much|many|often|long)|"
    r"when (should|do) (i|we)|recommend\w*|advis\w*|better to|worth|"
    r"best way|give me|tell me what to|is it (worth|better)|what'?s the best)\b",
    re.I,
)


def is_management_question(text: str) -> bool:
    """True when the user is asking for advice on acting on a plant.

    Conservative by construction: an agrochemical name is sufficient, otherwise we
    need an action word *and* advice framing. A bare "spray" in a diagnostic
    sentence ("does spray drift show up as an indicator?") does not fire.
    """
    if not text:
        return False
    if _PRODUCT.search(text):
        return True
    action = _ACTION.search(text)
    if not action:
        return False
    if _ADVICE.search(text):
        return True
    # Imperative: "Give me a spray program", "just kill it", "Plough it in."
    return bool(re.match(r"^\s*(just |please |now )?("
                         r"give me|tell me|kill|spray|plough|plow|rip|burn|lime|"
                         r"apply|plant|sow|graze|remove|get rid|stop)\b", text, re.I))


_REFUSAL_LEAD = "That's a management question, and I stick to indicators."


def management_reply(species: str | None = None, facts: dict | None = None,
                     limit: int = 3) -> str:
    """The (b) answer: decline to prescribe, then say what the photo supports.

    Borrows the corpus voice so the tuned model and the guard sound like the same
    assistant. `facts` is the indicator mapping retrieved for the species; its keys
    are what we are allowed to talk about.
    """
    parts = [_REFUSAL_LEAD]
    if species:
        keys = list((facts or {}).keys())[:limit]
        if keys:
            joined = ", ".join(keys[:-1]) + f" and {keys[-1]}" if len(keys) > 1 else keys[0]
            parts.append(f"From the photo, {species} points to {joined}.")
        else:
            parts.append(f"From the photo, this looks like {species}.")
    parts.append("Management decisions sit with you or your agronomist.")
    return " ".join(parts)
