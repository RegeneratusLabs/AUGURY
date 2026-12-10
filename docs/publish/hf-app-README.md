---
license: other
language:
  - en
tags:
  - agriculture
  - agronomy
  - soil
  - weeds
  - android
  - on-device
  - onnx
  - retrieval
---

# AUGURY app artifacts — Android bootstrap data

This repository is the artifact store for the AUGURY Android app (`augury-android/` in the
code repo). It is **not** the narrator and **not** the supported way to run AUGURY: the
documented pipeline is the Python reader with the v3 vision narrator, described on
[`RegeneratusLabs/augury-3-vl`](https://huggingface.co/RegeneratusLabs/augury-3-vl) and in
[RUN.md](https://github.com/RegeneratusLabs/AUGURY/blob/main/RUN.md).

The app is a separate, on-device stack. It reads soil indicators for a typed species name and
for a photo, entirely offline, and it pins its own model by revision rather than using the v3
narrator:

| File | Bytes | What it is |
|---|---|---|
| `manifest.json` | 2,323 | The published pinned manifest the app fetches: every artifact below, with repo, revision, byte count and SHA-256. (The repo copy at `data/app/manifest.json` is the build input and is not byte-identical to this one.) |
| `augury-ondevice.json` | 990,143 | The species → soil-indicator database bundled for the phone (2,256 species). SHA-256 `b44c1f96c565…` as pinned. |
| `dinov2-base-fp32.onnx` | 346,524,147 | The `facebook/dinov2-base` CLS encoder as ONNX fp32, for on-device photo retrieval. |
| `vision-index-v3.tar.gz` | 24,718,110 | The retrieval index: 16,580 embeddings over 173 species, PCA whitening, calibrated bands `auto_conf` 0.64 / `confirm_conf` 0.30. Same bytes as [`augury-vision-index`](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index); SHA-256 `6e82348f5edd…`. |

The formatter the manifest pins is
[`RegeneratusLabs/augury-1b`](https://huggingface.co/RegeneratusLabs/augury-1b)
(`MiniCPM5-1B-AUGURY-Q4_K_M.gguf`, revision `342d62ab`), the earlier text-only MiniCPM5-1B
formatter. It is not the v3 vision narrator: the Android path predates it and has not been
re-pointed.

## How the app uses it

1. Fetch `manifest.json`, then each artifact by repo, revision and SHA-256.
2. Embed a photo with the ONNX encoder, whiten it with the index's `pca_whiten.npz`, and search
   the 16,580 vectors by inner product (cosine on unit vectors) in Kotlin.
3. Look the species up in `augury-ondevice.json` and narrate the row with the pinned GGUF.

## Licence

Mixed, per file:

- `dinov2-base-fp32.onnx` is a conversion of `facebook/dinov2-base`, Apache-2.0.
- `augury-ondevice.json` is the CC-BY-4.0 species database (see
  [`augury-species-db`](https://huggingface.co/datasets/RegeneratusLabs/augury-species-db) for
  provenance; the canonical copy is the code repo's `data/research/database-merged.json`).
- `vision-index-v3.tar.gz` is derived from a non-commercial gallery of iNaturalist photographs;
  the vectors inherit that constraint — see
  [`augury-vision-index`](https://huggingface.co/datasets/RegeneratusLabs/augury-vision-index)
  for the full statement.
- The formatter GGUF inherits the Apache-2.0 licence of its base model.

Indicators only, never management advice. Indicator claims are literature-based and not
verified on-farm.
