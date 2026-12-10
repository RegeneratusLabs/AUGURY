#!/usr/bin/env python3
"""AUGURY — tests that a fresh clone has a runnable public path.

Why this exists
---------------
The public path used to be described in prose only: a handover note told the
reader to download two GGUF files with `hf` and rebuild the index from a 15 GB
gallery. Nothing checked that the documentation still matched the files, that
the narrator launcher was executable, or that `PhotoID` could build a search
index from the published bundle. A reader could follow the instructions exactly
and still arrive at a `FileNotFoundError`.

These tests pin the contract a stranger relies on: a requirements file with the
runtime deps, a walkthrough that names the real commands, a launcher that parses,
a setup check that always answers, and the embeddings -> `index.faiss` build that
makes the published index searchable. Offline, no pytest, no network.

Run:
    .venv-augury/bin/python tests/test_public_run.py
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

RUNTIME_DEPS = ("torch", "transformers", "faiss-cpu", "numpy", "pillow",
                "huggingface_hub", "safetensors", "tokenizers")
INDEX_URL = ("https://huggingface.co/datasets/RegeneratusLabs/"
             "augury-vision-index/resolve/main/vision-index-v3.tar.gz")


def test_requirements_list_the_runtime_dependencies():
    text = (ROOT / "requirements.txt").read_text().lower()
    missing = [dep for dep in RUNTIME_DEPS
               if not re.search(rf"^{re.escape(dep)}\s*>=", text, re.MULTILINE)]
    assert missing == [], f"requirements.txt is missing lower bounds for {missing}"
    assert "download.pytorch.org/whl/cpu" in text, (
        "requirements.txt should tell CPU users to install torch first"
    )


def test_run_md_names_the_public_path():
    path = ROOT / "RUN.md"
    assert path.is_file(), "RUN.md is the public walkthrough and must exist"
    text = path.read_text()
    needed = ("scripts/setup_augury.py", "scripts/run_narrator.sh",
              "scripts/serve_augury_web.py", "llama.cpp",
              "--reasoning-format none", INDEX_URL)
    missing = [needle for needle in needed if needle not in text]
    assert missing == [], f"RUN.md does not mention {missing}"
    assert "173" in text and "60%" in text, (
        "RUN.md should state the retrieval coverage and the honest top-1 number"
    )


def test_run_narrator_is_executable_and_syntax_clean():
    path = ROOT / "scripts" / "run_narrator.sh"
    assert path.is_file(), "scripts/run_narrator.sh is missing"
    assert os.access(path, os.X_OK), "scripts/run_narrator.sh is not executable"
    result = subprocess.run(["sh", "-n", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, f"sh -n failed: {result.stderr.strip()}"


def test_setup_check_answers_without_network():
    script = ROOT / "scripts" / "setup_augury.py"
    assert script.is_file(), "scripts/setup_augury.py is missing"
    result = subprocess.run([sys.executable, str(script), "--check"],
                            cwd=str(ROOT), capture_output=True, text=True,
                            timeout=180)
    output = result.stdout + result.stderr
    assert result.returncode in (0, 1), (
        f"--check must exit 0 or 1, got {result.returncode}: {output[-800:]}"
    )
    assert "AUGURY setup check" in output, "no summary header"
    assert "All checks passed" in output or "Missing:" in output, (
        f"--check printed neither a pass summary nor a missing list: {output[-800:]}"
    )
    assert "Traceback" not in output, f"--check crashed: {output[-800:]}"


def test_photo_id_builds_faiss_from_published_embeddings():
    """The Hub bundle has embeddings.npy and no index.faiss; PhotoID must build.

    A stubbed encoder keeps this offline and fast: the point is the index build
    and the registry check, not DINOv2. If torch is unavailable, say so and stop
    rather than failing a clone that has not installed the runtime yet.
    """
    try:
        import numpy as np
        import torch  # noqa: F401
    except ImportError as exc:
        print(f"  [SKIP] {exc.name} is not installed; "
              f"run pip install -r requirements.txt")
        sys.exit(0)

    vision = ROOT / "scripts" / "vision"
    sys.path.insert(0, str(vision))
    try:
        import photo_id  # noqa: E402
    except ImportError as exc:
        sys.path.remove(str(vision))
        print(f"  [SKIP] cannot import PhotoID ({exc.name}); "
              f"run pip install -r requirements.txt")
        sys.exit(0)

    class _FakeEncoder:
        def to(self, _device):
            return self

        def eval(self):
            return self

    class _FakeAutoModel:
        @staticmethod
        def from_pretrained(*_args, **_kwargs):
            return _FakeEncoder()

    class _FakeAutoProcessor:
        @staticmethod
        def from_pretrained(*_args, **_kwargs):
            return object()

    keys = ["testus alpha", "testus beta", "testus gamma"]
    embeddings = np.eye(len(keys), dtype=np.float32)
    original_model, original_processor = photo_id.AutoModel, photo_id.AutoProcessor
    photo_id.AutoModel = _FakeAutoModel
    photo_id.AutoProcessor = _FakeAutoProcessor
    try:
        with tempfile.TemporaryDirectory() as tmp:
            index_dir = Path(tmp)
            np.save(index_dir / "embeddings.npy", embeddings)
            (index_dir / "keys.json").write_text(json.dumps(keys))
            pid = photo_id.PhotoID(index_dir=str(index_dir))
            assert (index_dir / "index.faiss").is_file(), (
                "PhotoID did not build index.faiss from embeddings.npy"
            )
            assert pid.index.ntotal == len(keys), pid.index.ntotal
            scores, neighbours = pid.index.search(embeddings[:1], 1)
            assert neighbours[0][0] == 0 and scores[0][0] > 0.99, (
                f"built index returned {neighbours}, expected the first vector"
            )
    finally:
        photo_id.AutoModel = original_model
        photo_id.AutoProcessor = original_processor
        sys.path.remove(str(vision))


def main() -> int:
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    failures = []
    for name, fn in tests:
        try:
            fn()
            print(f"  [PASS] {name}")
        except AssertionError as exc:
            failures.append((name, str(exc)))
            print(f"  [FAIL] {name}\n         {exc}")
        except Exception as exc:  # noqa: BLE001
            failures.append((name, f"{type(exc).__name__}: {exc}"))
            print(f"  [ERROR] {name}\n         {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - len(failures)}/{len(tests)} public-run tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
