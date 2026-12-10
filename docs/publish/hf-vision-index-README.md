---
license: other
language:
  - en
tags:
  - vision
  - retrieval
  - dinov2
  - faiss
  - agriculture
  - bioindication
---

# AUGURY vision index — DINOv2 embeddings for plant-photo retrieval

This dataset is the retrieval half of AUGURY's photo path: a set of image embeddings and
their species labels, enough to turn a photograph into a species name (or an honest "not in
the library") on a CPU. It contains **no images** — only vectors, labels and the calibration
that makes the vectors usable.

It is a dataset, not a model. The model it was built for is
[`RegeneratusLabs/augury-3-vl`](https://huggingface.co/RegeneratusLabs/augury-3-vl); the code
that consumes this file is
[RegeneratusLabs/AUGURY](https://github.com/RegeneratusLabs/AUGURY), Apache-2.0.

## Contents

`vision-index-v3.tar.gz` (24,718,110 B, sha256
`6e82348f5edd6c39f3d8078e627dfa399125f6dc9a6b86b1d06b854c911664f5`) extracts four files with
no directory prefix; the project unpacks them into `data/vision/index-v3/`:

| File | Size | SHA-256 | What it is |
|---|---|---|---|
| `embeddings.npy` | 25,467,008 B | `f637115a3f13cb5f0a4509b7523677636cb6f45e39ebac4bd7ae231e16aefd22` | 16,580 × 384 float32, already L2-normalised and PCA-whitened. One row per gallery image. |
| `keys.json` | 355,490 B | `ae8b15d35dd67cb635e03cfafe6549d72305445602dd2128a3cafaf2baa062ca` | 16,580 label strings, one per row of `embeddings.npy`, covering **173 species**. Duplicate labels are duplicate gallery photos of the same plant. |
| `pca_whiten.npz` | 1,183,710 B | `1c37241bba768b81503fb942ca95985ef34bb1a50d319981c91c652cf7a27bbf` | `W` (768 × 384) and `mu` (768) — the whitening transform applied to queries. |
| `band_config.json` | 424 B | `23afb3a29c750b4408a4a883b49dd749cb053ce887f18c55cd6247631d6f5b24` | The calibrated decision bands: `auto_conf` 0.64, `confirm_conf` 0.30. |

There is no `index.faiss` in the bundle, on purpose: a FAISS file is not portable across
FAISS versions and would be a 25 MB duplicate of data already present. The code builds an
exact `IndexFlatIP` from `embeddings.npy` on first load and writes an `index.faiss` cache next
to it when the directory is writable.

## The retrieval protocol

The protocol is named `vision.clip-token-l2-pca-knn-ip@1` in the AUGURY app manifest.

1. **Encode.** `facebook/dinov2-base` (downloaded by `transformers` on first use) reads the
   photo; take the CLS token — `last_hidden_state[:, 0]`, 768 dimensions.
2. **Normalise.** L2-normalise the 768-d vector.
3. **Whiten.** Project with `(x - mu) @ W`, where `W` is 768 × 384 and `mu` is 768, then
   L2-normalise the 384-d result.
4. **Search.** Inner product against the 16,580 unit vectors. On unit vectors inner product
   is cosine similarity, so this is an exact nearest-neighbour search, not an approximation.
5. **Collapse.** Ask for more neighbours than needed, then collapse duplicate labels to one
   row per species, so several photos of the same plant cannot fill the top-3.

The stored embeddings are the output of steps 1–3 for the gallery images. A query is put
through the same steps, which is why `pca_whiten.npz` must be used: raw DINOv2 cosine and
whitened cosine rank differently, and the thresholds below were calibrated on the whitened
scale.

## Using it with the code

```bash
python scripts/setup_augury.py     # downloads this tarball, verifies the hash, extracts it
```

That leaves the index in `data/vision/index-v3/`. The code finds it automatically
(`AUGURY_INDEX_DIR` overrides), or you can be explicit:

```python
import sys; sys.path.insert(0, "scripts/vision")
from photo_id import PhotoID

pid = PhotoID(index_dir="data/vision/index-v3")
results = pid.identify("field.jpg", k=3)     # [{"key", "canonical", "score"}, ...]
print(pid.verdict(results))                  # "auto" | "confirm" | "unknown"
```

`identify()` returns species labels, not the raw gallery keys only: duplicate and alias keys
are resolved through the project's canonical map before the top-k is cut.

## What the bands mean

`band_config.json` is the calibrated decision policy, derived on 920 queries and measured on
the same index:

| Band | Rule | What the pipeline does | Measured on 920 queries |
|---|---|---|---|
| auto | top-1 ≥ 0.64 | asserts the species | 95.4% precision at 63.7% coverage (n=586) |
| confirm | 0.30 ≤ top-1 < 0.64 | shows the top 3 and asks which one it is; asserts nothing | 69.6% precision at 36.1% coverage (n=332) |
| unknown | top-1 < 0.30 | "not in the library" | — |

Top-1 accuracy on that Australian holdout (the 920 queries the bands were calibrated on) was
85.87%. Those numbers describe the calibration queries, not an arbitrary photograph: on 20
fresh third-party photographs the top-1 rate was 60%, and that is the number to plan around.
Coverage is 173 species of the 2,256 in AUGURY's species database.

The bands are tuned to the whitened score scale. Precision peaks near 0.65 and **falls**
above about 0.75 — the older raw-cosine thresholds (0.80 auto, 0.60 confirm) are actively
harmful on this index.

## Integrity

Check the tarball before extracting; the four member hashes above are for the extracted
files, so an install can be audited file by file:

```bash
sha256sum vision-index-v3.tar.gz
# 6e82348f5edd6c39f3d8078e627dfa399125f6dc9a6b86b1d06b854c911664f5
```

`scripts/setup_augury.py` checks the tarball against this hash before extracting.

## Licence and attribution

The embeddings are derived from a curated image library of **iNaturalist photographs**, each
with its own Creative Commons licence (CC-BY, CC0, CC-BY-NC, CC-BY-SA), with per-image licence
sidecars recording photographer, licence and source URL. The CC-BY-NC photographs make the
aggregate non-commercial. The photographs are **not** redistributed here: this dataset
contains derived feature vectors and their species labels, nothing image-shaped.

The vectors are published so that AUGURY's retrieval step can be reproduced and audited. They
**inherit the non-commercial constraint** of the photographs they were computed from. Use
them for research, evaluation and non-commercial deployment; commercial use needs the
upstream photo licences, which are not ours to grant.

We mark this `license: other` rather than `cc-by-nc-4.0` on purpose: these are derived feature
vectors, not a copy of the images, and the upstream attribution terms (credit each
photographer, per image) do not map onto an array of floats. The inherited restriction is
stated here rather than asserted as a licence over the images' content.

The species database this index is paired with is a separate work, CC-BY-4.0:
[`RegeneratusLabs/augury-species-db`](https://huggingface.co/datasets/RegeneratusLabs/augury-species-db).
