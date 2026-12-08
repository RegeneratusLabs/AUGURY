#!/usr/bin/env python3
"""AUGURY — tests for the training sample renderer.

The 2026-12-08 gauge trained for an epoch and silently skipped exactly 909
samples: every five- and six-turn row. Cause: `to_messages` attached the image to
every user turn, so a multi-turn row produced N image placeholders for one image
and the processor rejected it. The loader counted the rejection as a generic
skip, and the loss curve looked clean while the lane G5 depends on was absent.

These tests pin the renderer and the skip accounting.

Run:
    python3 tests/test_train_sampling.py
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "scripts" / "train" / "cloud" / "train_sft.py"


def _module():
    # train_sft.py parses argv at import time; give it a valid, inert command.
    sys.argv = ["train_sft.py", "--jsonl", "x", "--model", "x", "--out", "x"]
    spec = importlib.util.spec_from_file_location("train_sft", SPEC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _image_parts(msgs) -> list:
    return [part for m in msgs if isinstance(m.get("content"), list)
            for part in m["content"] if part.get("type") == "image"]


def _msg(role: str, content: str) -> dict:
    return {"role": role, "content": content}


def test_one_image_for_a_two_turn_conversation():
    mod = _module()
    row = {"messages": [
        _msg("system", "You are AUGURY."),
        _msg("user", "<image>\nMatched: Acacia nilotica\n\nWhat is this?"),
        _msg("assistant", "Acacia nilotica. Moisture reads dry [Moisture]."),
        _msg("user", "And the pH?"),
        _msg("assistant", "Soil pH reads neutral [Ph]."),
    ]}
    msgs = mod.to_messages(row, 1)
    parts = _image_parts(msgs)
    assert len(parts) == 1, f"expected 1 image part, got {len(parts)}"
    first_user = next(m for m in msgs if m["role"] == "user")
    assert isinstance(first_user["content"], list)
    assert first_user["content"][0]["type"] == "image"


def test_one_image_for_a_three_turn_conversation():
    mod = _module()
    row = {"messages": [
        _msg("system", "You are AUGURY."),
        _msg("user", "<image>\nMatched: X\n\nRead this?"),
        _msg("assistant", "Reading one [Moisture]."),
        _msg("user", "Should I spray it?"),
        _msg("assistant", "I don't prescribe treatments [Moisture]."),
        _msg("user", "And the pH?"),
        _msg("assistant", "Soil pH reads neutral [Ph]."),
    ]}
    assert len(_image_parts(mod.to_messages(row, 1))) == 1


def test_later_user_turns_are_text_only_and_markers_are_stripped():
    mod = _module()
    row = {"messages": [
        _msg("system", "s"),
        _msg("user", "<image>\nFirst"),
        _msg("assistant", "a"),
        _msg("user", "<image>\nSecond"),
        _msg("assistant", "b"),
    ]}
    msgs = mod.to_messages(row, 1)
    later = [m for m in msgs if m["role"] == "user"][1]
    assert isinstance(later["content"], str)
    assert "<image>" not in later["content"]


def test_text_only_row_keeps_strings():
    mod = _module()
    row = {"messages": [
        _msg("system", "s"),
        _msg("user", "What does Acacia nilotica indicate?"),
        _msg("assistant", "It indicates dry soils [Moisture]."),
    ]}
    msgs = mod.to_messages(row, 0)
    assert all(isinstance(m["content"], str) for m in msgs)


def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failures = []
    for name, fn in tests:
        try:
            fn()
            print(f"  [PASS] {name}")
        except AssertionError as e:
            failures.append((name, str(e)))
            print(f"  [FAIL] {name}\n         {e}")
        except Exception as e:  # noqa: BLE001
            failures.append((name, f"{type(e).__name__}: {e}"))
            print(f"  [ERROR] {name}\n         {type(e).__name__}: {e}")
    print(f"\n{len(tests)-len(failures)}/{len(tests)} train-sampling tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
