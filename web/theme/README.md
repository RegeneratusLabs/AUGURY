# Typefaces

These are self-hosted subsets, served from the theme's `fonts/` directory (in
AUGURY: `web/theme/fonts/`, mounted at `/theme/fonts/`). No external font service
is contacted at runtime. All four are licensed under the SIL Open Font License,
Version 1.1; the full licence text for each is beside its files.

| Family | Role | Source | Licence |
|---|---|---|---|
| **Fraunces** | display serif, headings | https://fonts.google.com/specimen/Fraunces | `fraunces-OFL.txt` |
| **Instrument Sans** | interface text | https://fonts.google.com/specimen/Instrument+Sans | `instrument-sans-OFL.txt` |
| **IBM Plex Mono** | hashes, sizes, codes | https://fonts.google.com/specimen/IBM+Plex+Mono | `ibm-plex-mono-OFL.txt` |
| **GFS Didot** | the Greek wordmark Πίναξ | https://fonts.google.com/specimen/GFS+Didot | `gfs-didot-OFL.txt` |

The `.woff2` files are Latin (and Greek for GFS Didot) subsets downloaded from
Google Fonts. `fonts.css` in this directory contains the matching `@font-face`
rules and unicode ranges. To change a family, update both.
