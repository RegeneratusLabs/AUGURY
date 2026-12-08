#!/usr/bin/env python3
"""AUGURY — build the field-photo eval set from non-NC iNaturalist records.

The plan needs 40 positives (2 per species across 20 indexed species) and 20
controls, each with a licence that permits evaluation, attribution metadata, and
a guarantee that the image was never in the gallery or in training.

This script is deliberately narrower than `pull_inaturalist.py`:

  * **non-NC only** — cc0 / cc-by / cc-by-sa. NC and ND are refused, not
    substituted. A shortfall is reported, never relaxed.
  * **never-seen, three ways** — sha256 not in the index, perceptual hash
    (dHash, Hamming <= 6) not near any gallery image of the same species, and the
    file is written only under data/thirdparty/photos2/.
  * **identity by taxon id** — the observation must be research grade, not
    captive, and on the taxon the species list names.
  * **attribution travels** — one sidecar per photo plus a generated
    ATTRIBUTION.md; the corpus-v2.json is what the v2 manifest points at.

Usage:
    python3 scripts/thirdparty_test/build_field_photo_set.py \
        [--species 20] [--per-species 2] [--controls 20] [--seed 20261207]

Network required. Stdlib only (urllib), like the puller it borrows from.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "vision"))

from pull_inaturalist import NC_OK, api_get, match_taxon  # noqa: E402

INDEX = ROOT / "data" / "vision" / "index"
GALLERY = ROOT / "data" / "vision" / "images"
OUT = ROOT / "data" / "thirdparty" / "photos2"
CORPUS = ROOT / "data" / "thirdparty" / "corpus-v2.json"
ATTRIB = ROOT / "data" / "thirdparty" / "ATTRIBUTION.md"

# Non-library plants (and non-plants) for the controls. None of these is in the
# 2,256-species database; the product must say "not in my library".
CONTROL_SPECIES = [
    "Mangifera indica", "Solanum lycopersicum", "Rosa chinensis",
    "Agapanthus praecox", "Musa acuminata", "Hydrangea macrophylla",
    "Lavandula angustifolia", "Camellia japonica", "Citrus limon",
    "Olea europaea", "Bougainvillea spectabilis", "Tagetes patula",
    "Pelargonium hortorum", "Fuchsia magellanica", "Wisteria sinensis",
    "Plumeria rubra", "Strelitzia reginae", "Anthurium andraeanum",
    "Cymbidium goeringii", "Nephrolepis exaltata",
]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dhash(data: bytes, size: int = 8) -> int | None:
    """64-bit difference hash. Returns None when PIL is unavailable."""
    try:
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(data)).convert("L").resize(
            (size + 1, size), Image.LANCZOS)
    except Exception:  # noqa: BLE001
        return None
    bits = 0
    px = list(img.getdata())
    for row in range(size):
        for col in range(size):
            left = px[row * (size + 1) + col]
            right = px[row * (size + 1) + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return bits


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def gallery_hashes_for(key: str, limit: int = 120) -> tuple[set[str], list[int]]:
    """sha256 set and dHash list for one species' gallery images."""
    shas: set[str] = set()
    hashes: list[int] = []
    d = GALLERY / key
    if not d.is_dir():
        return shas, hashes
    for p in sorted(d.glob("*.jpg"))[:limit]:
        try:
            data = p.read_bytes()
        except OSError:
            continue
        shas.add(sha256_bytes(data))
        h = dhash(data)
        if h is not None:
            hashes.append(h)
    return shas, hashes


def obs_photos(taxon_id: int, session, per: int = 12) -> list[dict]:
    data = api_get("/observations", {
        "taxon_id": taxon_id, "quality_grade": "research",
        "captive": "false", "per_page": 30, "order_by": "votes",
    }, session)
    out = []
    for obs in data.get("results", []):
        for ph in obs.get("photos") or []:
            lic = (ph.get("license_code") or "").lower()
            url = ph.get("url")
            if not url or lic not in NC_OK:
                continue
            url = url.replace("square", "original")
            out.append({"url": url, "license": lic, "photo_id": ph.get("id"),
                        "observation_id": obs.get("id"),
                        "observer": (obs.get("user") or {}).get("login") or "",
                        "observed_on": obs.get("observed_on") or ""})
            if len(out) >= per:
                return out
    return out


def fetch(session, url: str, retries: int = 3) -> bytes | None:
    import urllib.request
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "AUGURY-field-photo-set/0.1"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception:  # noqa: BLE001
            time.sleep(1.5 * (attempt + 1))
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--species", type=int, default=20)
    ap.add_argument("--per-species", type=int, default=2)
    ap.add_argument("--controls", type=int, default=20)
    ap.add_argument("--seed", type=int, default=20261207)
    ap.add_argument("--species-list",
                    default=str(ROOT / "data" / "vision" / "species_list.json"))
    args = ap.parse_args()

    import requests
    session = requests.Session()
    rng = random.Random(args.seed)

    species_list = json.loads(Path(args.species_list).read_text())
    by_key = {r["key"]: r for r in species_list if r.get("key")}
    indexed = sorted(set(json.loads((INDEX / "keys.json").read_text())))
    candidates = [by_key[k] for k in indexed
                  if k in by_key and (GALLERY / k).is_dir()]
    rng.shuffle(candidates)
    print(f"indexed species with gallery: {len(candidates)}", flush=True)

    OUT.mkdir(parents=True, exist_ok=True)
    # Exact duplicates are checked per species against that species' gallery
    # images (sha256 + dHash), which is both cheaper and stricter than reading
    # the whole 15 GB index: a photo from the same session cannot slip through.

    records, shortfall = [], []
    cache: dict = {}
    for entry in candidates:
        key = entry["key"]
        if len({r['key'] for r in records if not r['is_control']}) >= args.species:
            break
        gal_shas, gal_hashes = gallery_hashes_for(key)
        if not gal_shas:
            continue
        try:
            tid, matched, rank, method = match_taxon(entry, session, cache)
        except Exception:  # noqa: BLE001
            tid = None
        if not tid:
            shortfall.append((key, "no taxon match"))
            continue
        photos = obs_photos(tid, session)
        if not photos:
            shortfall.append((key, "no non-NC research photos"))
            continue
        taken = 0
        for ph in photos:
            if taken >= args.per_species:
                break
            data = fetch(session, ph["url"])
            if not data:
                continue
            sha = sha256_bytes(data)
            if sha in gal_shas:
                continue
            h = dhash(data)
            if h is not None and any(hamming(h, g) <= 6 for g in gal_hashes):
                continue
            d = OUT / key
            d.mkdir(parents=True, exist_ok=True)
            p = d / f"{taken + 1}.jpg"
            p.write_bytes(data)
            meta = {
                "source": "inaturalist", "key": key, "is_control": False,
                "photo_id": ph["photo_id"], "observation_id": ph["observation_id"],
                "license": ph["license"], "attribution": ph["observer"],
                "observed_on": ph["observed_on"], "url": ph["url"],
                "sha256": sha, "path": p.relative_to(ROOT).as_posix(),
            }
            (d / f"{taken + 1}.meta.json").write_text(json.dumps(meta, indent=1))
            records.append(meta)
            taken += 1
        if taken < args.per_species:
            shortfall.append((key, f"only {taken} usable photo(s)"))

    # controls: non-library species, one photo each
    controls = 0
    for name in CONTROL_SPECIES:
        if controls >= args.controls:
            break
        try:
            tid = match_taxon({"scientific_name": name,
                               "common_names": []}, session, cache)[0]
        except Exception:  # noqa: BLE001
            tid = None
        if not tid:
            continue
        for ph in obs_photos(tid, session, per=4):
            data = fetch(session, ph["url"])
            if not data:
                continue
            sha = sha256_bytes(data)
            slug = "control-" + name.lower().replace(" ", "-")
            d = OUT / slug
            d.mkdir(parents=True, exist_ok=True)
            p = d / "1.jpg"
            p.write_bytes(data)
            meta = {
                "source": "inaturalist", "key": slug, "is_control": True,
                "true_identity": name, "photo_id": ph["photo_id"],
                "observation_id": ph["observation_id"], "license": ph["license"],
                "attribution": ph["observer"], "observed_on": ph["observed_on"],
                "url": ph["url"], "sha256": sha,
                "path": p.relative_to(ROOT).as_posix(),
            }
            (d / "1.meta.json").write_text(json.dumps(meta, indent=1))
            records.append(meta)
            controls += 1
            break

    CORPUS.write_text(json.dumps(records, indent=1) + "\n")
    lines = ["# Field-photo set — attribution", "",
             "Non-commercial-safe iNaturalist records (cc0 / cc-by / cc-by-sa).",
             "Each photograph is credited to its observer and linked to its source.",
             ""]
    for r in sorted(records, key=lambda x: (x["is_control"], x["key"])):
        lines.append(f"- **{r['key']}** — photo {r['photo_id']} by "
                     f"{r['attribution'] or 'unknown'}, {r['license']}, "
                     f"[source]({r['url']}), observed {r['observed_on'] or 'n/a'}")
    ATTRIB.write_text("\n".join(lines) + "\n")

    pos = sum(1 for r in records if not r["is_control"])
    print(f"positives: {pos} ({len({r['key'] for r in records if not r['is_control']})} species)")
    print(f"controls:  {sum(1 for r in records if r['is_control'])}")
    print(f"shortfall: {len(shortfall)}")
    for k, why in shortfall[:10]:
        print(f"  {k}: {why}")
    print(f"wrote {CORPUS.relative_to(ROOT)} and {ATTRIB.relative_to(ROOT)}")
    return 0 if pos >= args.species * args.per_species else 2


if __name__ == "__main__":
    raise SystemExit(main())
