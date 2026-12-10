---
license: cc-by-4.0
language:
  - en
tags:
  - agriculture
  - agronomy
  - soil
  - weeds
  - bioindication
  - biology
---

# AUGURY Species Database

Deterministic species → soil-indicator database. The source of truth for AUGURY:
models never emit facts from memory — they receive these records from the lookup
engine (`species_lookup.py`) and present them conversationally.

Indicators only: moisture, pH, fertility, structure, salinity, organic matter and the
rest — never management or remediation advice. Compiled from the literature and **not
verified on-farm**.

## Files

| File | Size | What it is |
|---|---|---|
| `database-merged.json` | 1,155,275 B | 2,230 species in this published snapshot, of which 2,208 carry indicator data; per-region indicator dicts (Moisture, Soil pH, Fertility, Salinity, Structure, ...), plus nutrients claims where researched. Regions: Europe 2,102 · Australia 188 · UK 82. |
| `species_list.json` | 1,134,977 B | 2,230-species vision list: image keys, common names, `is_au` flag, the same indicator data (used by the vision dataset builders). |
| `unified_species_database.json` | 208,192 B | Legacy consolidated view, superseded by `database-merged.json`. Kept for old consumers. |

## Which copy is canonical

This Hub repo is a **dated snapshot**, published 2026-08-11 and unchanged since. The
**canonical** file for the running pipeline is the repo copy at
`data/research/database-merged.json` in the
[code repository](https://github.com/RegeneratusLabs/AUGURY) — that is where corrections and
new species land, and it is the file `SpeciesDB` merges into every lookup.

The canonical copy currently holds **2,256 species**, of which **2,239** carry indicator
data, with region counts **Europe 2,102 · Australia 221 · UK 82**. The snapshot published
here (sha256 `c6d2505b4b80cc830f5a5d4a09f53898417fe377098663ad7c0b45c74936818c`) is the copy
the 2026-09-18 third-party test ran against. Measured against the canonical copy it is 26
species behind, and 28 rows that exist in both differ. If a count or a value in a report
disagrees with this card, which copy was read explains it.

To use the canonical copy from a clone, pass nothing: `SpeciesDB()` resolves the research
database relative to the repository root.

## Provenance (see also `LICENSE-DATA` in the code repository)

| Source | Region | Notes |
|---|---|---|
| Ellenberg Indicator Values (1991) | Europe | 2,793 species, cited values |
| Maughan & Amos bioindicators guides (2022, 2024) | UK | manual extraction |
| CAWR Bioindicators Field Guide (2021) | UK | manual transcription |
| AU government extension publications (SA, VIC, NSW DPI, QLD DAF) | Australia | 188 AU species |
| Web-sourced indicator claims (`data/mining/`) | mixed | unverified, flagged |

Provenance is graded, never overstated. Three levels are distinguished in the app:

- **Recorded** — the species carries `provenance.sources`: a named document, usually a URL,
  and which indicators it was read for.
- **Named in the evidence** — the evidence string itself names its source (NSW DPIRD,
  HerbiGuide, Weeds Australia, AWRI, GRDC, PIRSA, ...).
- **Pipeline default** — the dataset-level lineage for that region, labelled as such:
  Ellenberg (1991) for Europe, Maughan & Amos (2022, 2024) plus CAWR for the UK, the
  Australian research/mining layer for AU — recorded per dataset, **not** per species.

## Regions and indicator keys

Region counts in the canonical copy: Australia 221 · UK 82 · Europe 2,102.

The 12 indicator keys the app knows how to render:

`Moisture`, `Soil pH`, `Ph`, `Fertility`, `Structure`, `Salinity`, `Organic matter`,
`Soil type`, `Disturbance`, `General indicators`, `Other indicators`, `Species`.

Keys are free-form: the app renders whatever keys a row has, so a new dimension needs no
code change. Values are never normalised, merged or rewritten. A species carries the keys
that were researched for it, not a fixed set of twelve — `cirsium vulgare` in Australia has
six.

## Use it

```python
import sys; sys.path.insert(0, "scripts")
from species_lookup import SpeciesDB
db = SpeciesDB()
row = db.get_indicators("cirsium vulgare", region="Australia")
```

`row` is a dict with `scientific_name`, `common_names`, `region`, `indicators`, `source`,
`region_fallback`, `requested_region`, `canonical_key`, `merged_from` and `nutrients`.
For this query `row["region"]` is `"Australia"`, `row["region_fallback"]` is `False`, and
`row["indicators"]` holds six keys (`Moisture`, `Soil pH`, `Fertility`, `Structure`,
`Salinity`, `General indicators`) with the literature text as values. `get_indicators`
returns `None` for an unknown species or one with no usable indicator data — callers are
expected to say "no data" rather than narrate an empty row.

Region policy: if the requested region has no row, the first populated region is used and
`region_fallback` is set `True`, with `requested_region` preserved, so a caller can disclose
that the answer is not region-specific instead of passing foreign data off as local.

## Boundary

AUGURY provides indicators only — never management or remediation advice. "What does this
weed say about my soil?" is in scope; "what should I spray on it?" is declined in code, not
by the database.

## License

CC-BY-4.0. Indicator claims are literature-based and **not verified on-farm**.
AUGURY provides indicators only — never management or remediation advice.

The code that reads this database is Apache-2.0. The retrieval index that pairs with it is a
separate, non-commercial work derived from CC-BY-NC photographs:
[`RegeneratusLabs/augury-vision-index`](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index).
