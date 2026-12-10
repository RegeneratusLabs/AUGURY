#!/usr/bin/env python3
"""AUGURY — backfill real common names for every species in the library.

The database stores the scientific name in `common_names` as a fallback, so a
naive "has a common name" check reads 100% while only ~9% of species actually
have one. This script fills the gap from iNaturalist (preferred English common
name per taxon id, or a name search for taxa without a cached id) and then GBIF
vernacular names for whatever is left. It never invents a name: a species that
no source can name keeps its scientific name and is reported as unresolved.

Writes data/research/common_names_backfill.json incrementally, so it can be
resumed. Run:
    python3 scripts/vision/backfill_common_names.py [--limit N]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SL = ROOT / "data" / "vision" / "species_list.json"
CACHE = ROOT / "data" / "vision" / "inat_taxa_cache.json"
OUT = ROOT / "data" / "research" / "common_names_backfill.json"

UA = {"User-Agent": "augury-common-names/1.0 (soil-indicator research)"}
SLEEP = 1.05          # 60 req/min is the documented iNat limit


def get_json(url: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def clean(name: str | None, sci: str) -> str | None:
    if not name:
        return None
    n = re.sub(r"\s+", " ", str(name)).strip()
    if not n or n.casefold() == sci.casefold():
        return None
    if re.search(r"[^\x00-\x7f]", n):   # a diacritic is a strong non-English signal
        return None
    if len(n) < 3 or n.casefold() in {"sp", "spp", "species", "unknown"}:
        return None
    return n[:1].upper() + n[1:]


def inat_by_id(tid: int, sci: str) -> str | None:
    d = get_json(f"https://api.inaturalist.org/v1/taxa/{tid}?locale=en")
    for r in d.get("results") or []:
        # The cached id was resolved for this species already; a taxon name that
        # differs (subspecies/synonym) must not throw the lookup away.
        # iNat returns the English preferred name; the explicit `common_names`
        # list is empty in most responses, so requiring it resolved almost
        # nothing. Non-English leakage is caught by the ASCII guard and GBIF's
        # per-record language field.
        got = clean(r.get("preferred_common_name"), sci)
        if got:
            return got
        for c in (r.get("common_names") or []):
            if (c.get("lexicon") or "").strip().lower() in ("english", "en"):
                got = clean(c.get("name"), sci)
                if got:
                    return got
    return None


def inat_by_name(sci: str) -> tuple[str | None, int | None]:
    q = urllib.parse.quote(sci)
    d = get_json(f"https://api.inaturalist.org/v1/taxa?q={q}&rank=species&per_page=5&locale=en")
    for r in d.get("results") or []:
        if (r.get("name") or "").casefold() != sci.casefold():
            continue
        got = clean(r.get("preferred_common_name"), sci)
        if got:
            return got, r.get("id")
    return None, None


def gbif(sci: str) -> str | None:
    d = get_json("https://api.gbif.org/v1/species/match?name=" + urllib.parse.quote(sci))
    key = d.get("usageKey")
    if not key:
        return None
    v = get_json(f"https://api.gbif.org/v1/species/{key}/vernacularNames?lang=eng")
    for r in v.get("results") or []:
        # GBIF's ?lang=eng is not a filter: it returns every language. Read the
        # per-record field or Danish/Icelandic names leak in.
        if (r.get("language") or "").strip().lower() not in ("eng", "en"):
            continue
        got = clean(r.get("vernacularName"), sci)
        if got and not re.search(r"[A-Z]{3,}", got):   # drop acronyms/jargon
            return got
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--of", type=int, default=1)
    args = ap.parse_args()

    species = json.loads(SL.read_text())
    cache = json.loads(CACHE.read_text())
    out = OUT if args.of == 1 else OUT.with_name(f"{OUT.stem}.{args.shard}.json")
    done: dict = json.loads(out.read_text()) if out.is_file() else {}

    todo = []
    for s in species:
        sci = s.get("scientific_name") or s.get("key") or ""
        if not sci:
            continue
        names = [c for c in (s.get("common_names") or [])
                 if c and c.strip().casefold() != sci.casefold()]
        if names:
            continue
        if sci.casefold() in done:
            continue
        todo.append(sci)
    if args.of > 1:
        todo = todo[args.shard:: args.of]
    if args.limit:
        todo = todo[: args.limit]
    print(f"[names] {len(todo)} species need a common name", flush=True)

    for i, sci in enumerate(todo, 1):
        rec = {"sci": sci, "common": None, "source": None}
        tid = cache.get(sci.casefold())
        for attempt in (1, 2):
            try:
                got = inat_by_id(int(tid), sci) if tid else None
                if not got:
                    got, found_id = inat_by_name(sci)
                    if found_id:
                        tid = found_id
                    time.sleep(SLEEP)
                if got:
                    rec.update(common=got, source="inat", taxon_id=tid)
                    break
                got = gbif(sci)
                if got:
                    rec.update(common=got, source="gbif")
                    break
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    print("[names] 429, sleeping 30s", flush=True)
                    time.sleep(30)
                    continue
                break
            except Exception as e:  # noqa: BLE001
                print(f"[names] {sci}: {type(e).__name__}", flush=True)
                break
        done[sci.casefold()] = rec
        if i % 25 == 0 or i == len(todo):
            out.write_text(json.dumps(done, indent=1, sort_keys=True))
            named = sum(1 for v in done.values() if v.get("common"))
            print(f"[names] {i}/{len(todo)} · named {named} · last {sci} -> {rec['common']}",
                  flush=True)
        time.sleep(SLEEP)

    out.write_text(json.dumps(done, indent=1, sort_keys=True))
    named = sum(1 for v in done.values() if v.get("common"))
    unresolved = [v["sci"] for v in done.values() if not v.get("common")]
    print(f"[names] done: {named}/{len(done)} named; {len(unresolved)} unresolved",
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
