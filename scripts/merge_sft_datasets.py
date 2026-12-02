#!/usr/bin/env python3
"""AUGURY — merge_sft_datasets.py

Merges the grounded conversation set and the recall/knowledge set into one SFT
corpus with one `dataset_info.json`, because LLaMA-Factory takes a single
`dataset_dir` per run.

Grounded rows teach the audited runtime behaviour (facts shown -> narrate).
Recall rows push the indicator knowledge into the weights (no facts -> answer
from memory, still tagged so recall is checkable).

Usage:
  .venv-augury/bin/python scripts/merge_sft_datasets.py
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCES = {
    "train": [ROOT / "data/training/conversations/train.jsonl",
              ROOT / "data/training/knowledge/train.jsonl"],
    "val": [ROOT / "data/training/conversations/val.jsonl",
            ROOT / "data/training/knowledge/val.jsonl"],
}
OUT = ROOT / "data/training/sft"


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    info = {}
    for split, files in SOURCES.items():
        rows = []
        for f in files:
            if f.is_file():
                rows += [ln for ln in f.read_text().splitlines() if ln.strip()]
        (OUT / f"{split}.jsonl").write_text("\n".join(rows) + "\n")
        print(f"{split}: {len(rows)} rows from {len(files)} source(s)")
        name = "augury_sft" if split == "train" else "augury_sft_val"
        info[name] = {
            "file_name": f"{split}.jsonl",
            "formatting": "sharegpt",
            "columns": {"messages": "messages", "images": "images"},
            "tags": {"role_tag": "role", "content_tag": "content",
                     "user_tag": "user", "assistant_tag": "assistant",
                     "system_tag": "system"},
        }
    (OUT / "dataset_info.json").write_text(json.dumps(info, indent=1) + "\n")
    print("wrote", (OUT / "dataset_info.json").relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
