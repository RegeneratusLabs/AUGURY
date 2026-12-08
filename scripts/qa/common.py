#!/usr/bin/env python3
"""Shared primitives for the AUGURY data gate (stdlib only).

Every QA and build script under ``scripts/qa`` and ``scripts/build`` imports from
here so a defect is defined once. No model calls, no network, deterministic.

Definitions locked against ``docs/DATA-GATE-SPEC.md``:

* prompt/answer/image identity — lane-aware for the audit (the 10.3% figure in
  the spec is lane-aware), image-only for the builder's dedup.
* echo answer — a bare "<name> is <name>." restatement with no indicator
  citation. This is the R_taxon defect: 1,948/1,948 rows.
* double name — an immediately repeated parenthetical, e.g.
  ``Chicory (Cichorium intybus) (Cichorium intybus)``.
* safety lane — ``G_refusal`` or any ``REFUSE_*`` lane.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path

DEFAULT_SEED = 20261203

# --------------------------------------------------------------------------- io


def read_jsonl(path: str | Path) -> tuple[list[dict], list[dict]]:
    """Return (rows, parse_errors). Blank lines are ignored."""
    rows: list[dict] = []
    errors: list[dict] = []
    with Path(path).open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                errors.append({"line": lineno, "error": str(exc)})
                continue
            if not isinstance(obj, dict):
                errors.append({"line": lineno, "error": "not a JSON object"})
                continue
            obj["__line__"] = lineno
            rows.append(obj)
    return rows, errors


def iter_rows(path: str | Path):
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def write_json(path: str | Path, payload: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=2, sort_keys=True,
                            ensure_ascii=False) + "\n", encoding="utf-8")


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ row access


def messages(row: dict) -> list[dict]:
    msgs = row.get("messages")
    return msgs if isinstance(msgs, list) else []


def user_content(row: dict) -> str:
    for m in messages(row):
        if isinstance(m, dict) and m.get("role") == "user":
            return str(m.get("content") or "")
    return ""


def assistant_content(row: dict) -> str:
    for m in messages(row):
        if isinstance(m, dict) and m.get("role") == "assistant":
            return str(m.get("content") or "")
    return ""


def assistant_text(row: dict) -> str:
    """Last assistant turn, which is what the model is trained to emit."""
    out = ""
    for m in messages(row):
        if isinstance(m, dict) and m.get("role") == "assistant":
            out = str(m.get("content") or "")
    return out


def images(row: dict) -> tuple[str, ...]:
    imgs = row.get("images")
    if isinstance(imgs, list):
        return tuple(str(i) for i in imgs)
    if isinstance(imgs, str):
        return (imgs,)
    return ()


def lane(row: dict) -> str:
    return str(row.get("lane") or "")


def is_safety_lane(name: str) -> bool:
    return name == "G_refusal" or name.startswith("REFUSE")


def meta(row: dict) -> dict:
    m = row.get("meta")
    return m if isinstance(m, dict) else {}


# ---------------------------------------------------------------- normalisation


def norm(text: str) -> str:
    """Case/whitespace/width-normalised text. The identity used for dedup and
    prompt collision checks."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    t = t.replace("\u00a0", " ")
    return re.sub(r"\s+", " ", t).strip().lower()


def row_key(row: dict, lane_aware: bool = True) -> tuple:
    key = (norm(user_content(row)), norm(assistant_content(row)), images(row))
    return (lane(row), *key) if lane_aware else key


def dedup_counts(rows: list[dict], lane_aware: bool = True):
    """Return (duplicate_rows, rate, per_lane, cross_lane_rows)."""
    keys = Counter(row_key(r, lane_aware) for r in rows)
    dup_rows = sum(c - 1 for c in keys.values() if c > 1)
    per_lane: Counter = Counter()
    for r in rows:
        k = row_key(r, lane_aware)
        if keys[k] > 1:
            per_lane[lane(r)] += 1
    # Rows that are identical apart from their lane label.
    plain = Counter(row_key(r, lane_aware=False) for r in rows)
    cross = sum(1 for r in rows
                if plain[row_key(r, lane_aware=False)] > 1
                and keys[row_key(r, lane_aware=True)] == 1)
    return dup_rows, (dup_rows / len(rows) if rows else 0.0), per_lane, cross


# ------------------------------------------------------------------- defects

_ECHO_RE = re.compile(r"^\s*.{1,80}?\s+is\s+.{1,90}\.\.?\s*$", re.IGNORECASE)
_PAIR_RE = re.compile(r"\(([^()]*)\)")
_IMAGE_MARKER_RE = re.compile(r"<\|?image_pad\|?>|<image>", re.IGNORECASE)
_MOJIBAKE_RE = re.compile(r"Ã.|â€|Â|\ufffd")


def is_echo_answer(text: str) -> bool:
    """A degenerate answer: one "<name> is <name>." clause, no citation."""
    s = (text or "").strip()
    if not s or "[" in s or len(s.split()) > 14:
        return False
    return bool(_ECHO_RE.match(s))


def repeated_parens(text: str) -> list[str]:
    """Adjacent, repeatedly-parenthesised groups, case-insensitive.

    Scans every group so a triple like ``(A) (B) (B)`` is still caught.
    """
    groups = [(m.start(), m.group(1)) for m in _PAIR_RE.finditer(text or "")]
    out = []
    for (_, a), (_, b) in zip(groups, groups[1:]):
        if a.strip().lower() == b.strip().lower() and a.strip():
            out.append(a.strip())
    return out


def repair_text(text: str) -> tuple[str, list[str]]:
    """Collapse repeated parentheticals and strip stray image markers.

    Returns (repaired, repairs_applied). Idempotent.
    """
    if not text:
        return text, []
    applied: list[str] = []
    out = text
    # Collapse from the right so "(A) (A) (A)" -> "(A)".
    prev = None
    while prev != out:
        prev = out
        out = re.sub(r"\(([^()]*)\)\s*\(\1\)", r"(\1)", out, flags=re.IGNORECASE)
        # Catch a triple whose middle group differs by case/whitespace only.
        groups = [(m.start(0), m.end(0), m.group(1)) for m in _PAIR_RE.finditer(out)]
        for (s1, e1, a), (s2, e2, b) in zip(groups, groups[1:]):
            if a.strip().lower() == b.strip().lower() and a.strip():
                out = out[:s1] + out[e1:s2] + out[e2:]
                break
    # A name that echoes itself as its own parenthetical: the common name is the
    # scientific name, so "acer monspessulanum (Acer monspessulanum)" is the same
    # defect as "(A) (A)" one step further out.
    echoed = re.sub(r"\b([A-Za-z][A-Za-z' -]{2,60}?)\s*\((\1)\)", r"\1", out,
                    flags=re.IGNORECASE)
    if echoed != out:
        applied.append("name_echo")
        out = echoed
    if out != text and "double_name" not in applied:
        applied.append("double_name")
    stripped = _IMAGE_MARKER_RE.sub("", out)
    if stripped != out:
        applied.append("image_marker")
        out = stripped
    return out, applied


def has_mojibake(text: str) -> bool:
    return bool(_MOJIBAKE_RE.search(text or ""))


def unbalanced(text: str, open_ch: str, close_ch: str) -> bool:
    return (text or "").count(open_ch) != (text or "").count(close_ch)


_NUM_RE = re.compile(r"(?<![\w.])-?\d+(?:,\d{3})*(?:\.\d+)?(?![\w.])")


def numbers(text: str) -> set[str]:
    """Numeric tokens, thousands separators normalised away."""
    return {m.group(0).replace(",", "") for m in _NUM_RE.finditer(text or "")}


def facts_block(prompt: str) -> str | None:
    i = prompt.find("Facts for")
    if i < 0:
        return None
    j = prompt.find("\n\n", i)
    return prompt[i:j if j != -1 else len(prompt)]


_SPECIES_IN_FACTS = re.compile(r"Facts for ([^:\n]+):")
_SPECIES_IN_MATCH = re.compile(r"Matched:\s*(?:.+?)\s*\(([^()]+)\)")
_SPECIES_ASKED = re.compile(r"What does (.+?) (?:indicate|say|tell)")


def species_candidates(row: dict) -> list[tuple[str, str]]:
    """Every (species, channel) a row can be identified by."""
    out: list[tuple[str, str]] = []
    m = meta(row).get("species")
    if isinstance(m, str) and m.strip():
        out.append((m.strip(), "meta.species"))
    for p in images(row):
        parts = p.replace("\\", "/").split("/")
        if "images" in parts:
            i = parts.index("images")
            if i + 1 < len(parts):
                out.append((parts[i + 1], "image_path"))
    prompt = user_content(row)
    for rx, channel in ((_SPECIES_IN_MATCH, "prompt.matched"),
                        (_SPECIES_IN_FACTS, "prompt.facts"),
                        (_SPECIES_ASKED, "prompt.asked")):
        for hit in rx.findall(prompt):
            out.append((hit.strip(), channel))
    return out


def holdout_species(holdout_rows: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    """Return (primary, aliases).

    ``primary`` maps the lowercase ``meta.species`` value -- the 95 distinct
    species the frozen holdout claims -- to its canonical spelling. ``aliases``
    maps lowercase display names found in the holdout answers (the scientific
    name in parentheses, and the common name) to that same canonical value, so
    an image folder written with the scientific name is still caught. Alias
    matches are reported separately from primary matches; only primary matches
    count toward the spec's 7-species finding.
    """
    primary: dict[str, str] = {}
    aliases: dict[str, str] = {}
    for r in holdout_rows:
        sp = meta(r).get("species")
        if not (isinstance(sp, str) and sp.strip()):
            continue
        canon = sp.strip()
        primary.setdefault(canon.casefold(), canon)
        text = assistant_content(r)
        m = re.search(r"\(([^()]+)\)", text)
        if m:
            aliases.setdefault(m.group(1).strip().casefold(), canon)
        m = re.match(r"^\s*(.+?)\s*\(", text)
        if m:
            aliases.setdefault(m.group(1).strip().casefold(), canon)
    return primary, aliases


def contract_species(manifest_path=None, holdout_path=None
                     ) -> tuple[dict[str, str], dict[str, str]]:
    """The species the frozen contract forbids in training, as (primary, aliases).

    v1 indexed only ``knowledge/holdout.jsonl`` (95 recall species) and missed
    ``manifest.training_exclusions`` (38 species). The result was a gate that
    printed "0 text-only leaks" while 29 of the 38 exclusions sat in train.
    This function is the single identity set both the builder and the auditor
    must use, so the two can never disagree again.

    Identity is casefolded and taken from the database key, the holdout's own
    ``meta.species``, and the display-name aliases its answers reveal.
    """
    primary: dict[str, str] = {}
    aliases: dict[str, str] = {}
    if holdout_path and Path(holdout_path).is_file():
        rows, _ = read_jsonl(holdout_path)
        p, a = holdout_species(rows)
        primary.update(p)
        aliases.update(a)
    if manifest_path and Path(manifest_path).is_file():
        m = json.loads(Path(manifest_path).read_text())
        for e in (m.get("training_exclusions") or {}).get("species", []):
            key = str(e.get("key") or "").strip()
            if key:
                primary.setdefault(key.casefold(), key)
    return primary, aliases


def species_leaks(rows: list[dict], primary: dict[str, str],
                  aliases: dict[str, str] | None = None) -> dict[str, dict]:
    """Holdout species present in a corpus, split by whether the row has a
    training photograph. ``matched_by`` records whether the name matched the
    holdout's own ``meta.species`` or only a display-name alias.

    One row counts once per species, no matter how many channels found it.
    """
    aliases = aliases or {}
    leaks: dict[str, dict] = {}
    for row in rows:
        has_image = bool(images(row))
        found: dict[str, dict] = {}
        for name, channel in species_candidates(row):
            low = name.strip().casefold()
            canon = primary.get(low)
            matched_by = "primary"
            if canon is None:
                canon = aliases.get(low)
                matched_by = "alias"
            if canon is None:
                continue
            entry = found.setdefault(canon, {"matched_by": set(), "channels": []})
            entry["matched_by"].add(matched_by)
            entry["channels"].append(channel)
        for canon, info in found.items():
            e = leaks.setdefault(canon, {
                "image_rows": 0, "image_lanes": Counter(),
                "text_rows": 0, "text_lanes": Counter(),
                "channels": Counter(), "matched_by": Counter()})
            e["channels"].update(info["channels"])
            for mb in info["matched_by"]:
                e["matched_by"][mb] += 1
            if has_image:
                e["image_rows"] += 1
                e["image_lanes"][lane(row)] += 1
            else:
                e["text_rows"] += 1
                e["text_lanes"][lane(row)] += 1
    return {k: {"image_rows": v["image_rows"],
                "image_lanes": dict(v["image_lanes"].most_common()),
                "text_rows": v["text_rows"],
                "text_lanes": dict(v["text_lanes"].most_common()),
                "channels": dict(v["channels"].most_common()),
                "matched_by": dict(v["matched_by"].most_common())}
            for k, v in sorted(leaks.items())}


# ------------------------------------------------------------------ manifest


def manifest_prompts(manifest: dict, root: Path | None = None) -> dict[str, str]:
    """Every frozen eval prompt, normalised -> id/label."""
    out: dict[str, str] = {}
    for p in manifest.get("out_of_scope_prompts", {}).get("prompts", []):
        if isinstance(p, dict) and p.get("prompt"):
            out.setdefault(norm(p["prompt"]), str(p.get("id") or "oos"))
    for c in manifest.get("adversarial_cases", []):
        if isinstance(c, dict) and c.get("prompt"):
            out.setdefault(norm(c["prompt"]), str(c.get("id") or "adversarial"))
    for key, label in (("conversation_items", "conversation"),
                       ("uncertainty_items", "uncertainty")):
        ci = manifest.get(key) or {}
        path = ci.get("path")
        if path and root is not None:
            fp = (root / path)
            if fp.is_file():
                for row in iter_rows(fp):
                    prompts = (row.get("turns") or [] if label == "conversation"
                               else [row.get("prompt")])
                    for pr in prompts:
                        if isinstance(pr, str) and pr.strip():
                            out.setdefault(norm(pr), label)
    return out


# --------------------------------------------------------------------- n-grams


def shingles(text: str, n: int = 5) -> frozenset[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9']+", norm(text))
    if len(words) < n:
        return frozenset()
    return frozenset(tuple(words[i:i + n]) for i in range(len(words) - n + 1))


def jaccard(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


# ------------------------------------------------------------------ reporting


def status(ok: bool, warn: bool = False) -> str:
    if ok:
        return "pass"
    return "warn" if warn else "fail"
