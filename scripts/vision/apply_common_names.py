#!/usr/bin/env python3
"""AUGURY — apply backfilled common names to the retrieval species list.

The backfill writes data/research/common_names_backfill.json; SpeciesDB reads
that file directly. This script also updates data/vision/species_list.json so
the retrieval labels and any future corpus build see the same names.

A name equal to the scientific name is a placeholder, not a common name, so it
is replaced. Species with no backfilled name keep their Latin name.

Run:
    python3 scripts/vision/apply_common_names.py [--check]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SL = ROOT / "data" / "vision" / "species_list.json"
BF = ROOT / "data" / "research" / "common_names_backfill.json"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="report without writing")
    args = ap.parse_args()

    if not BF.is_file():
        print("[apply] no backfill file; run backfill_common_names.py first")
        return 1
    backfill = json.loads(BF.read_text())
    species = json.loads(SL.read_text())

    updated, already, unresolved = 0, 0, 0
    for s in species:
        sci = (s.get("scientific_name") or s.get("key") or "").strip()
        if not sci:
            continue
        rec = backfill.get(sci.casefold()) or {}
        name = (rec.get("common") or "").strip()
        names = [c for c in (s.get("common_names") or [])
                 if c and c.strip().casefold() != sci.casefold()]
        if names:
            already += 1
            continue
        if not name:
            unresolved += 1
            continue
        s["common_names"] = [name]
        updated += 1

    print(f"[apply] {len(species)} species · real names before {already} · "
          f"filled {updated} · still unnamed {unresolved}")
    if args.check:
        return 0
    SL.write_text(json.dumps(species, indent=1, ensure_ascii=False) + "\n")
    print(f"[apply] wrote {SL.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
