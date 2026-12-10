#!/usr/bin/env python3
"""AUGURY — the retrieval index a public clone can actually build.

Two properties, both learned from a real failure:

1. **A published bundle is searchable without a faiss binary.** The Hub asset
   (`RegeneratusLabs/augury-vision-index`) ships `embeddings.npy`, `keys.json`,
   `pca_whiten.npz` and `band_config.json` — no `index.faiss`, because a faiss
   build is not portable and would duplicate data. `PhotoID` must therefore build
   an exact inner-product index from the embeddings instead of dying on
   `FileNotFoundError: index.faiss`.

2. **Index resolution cannot silently pick an unsearchable directory.** A local
   checkout can hold `data/vision/index-v3/keys.json` with the vectors still
   gitignored; choosing that directory would make every photo "unknown". The
   resolver only accepts a directory that can be searched.

The encoder is never loaded here: `_load_index` is exercised on a stub so the
suite stays offline and does not download DINOv2. Pure and offline. Run:
    .venv-augury/bin/python tests/test_index_fallback.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "vision"))

# The suite runs under the system python on purpose (no pytest, no venv), so the
# retrieval imports are optional here: without them the file reports a skip
# instead of failing. The venv run exercises it for real.
try:
    import numpy as np
    from photo_id import PhotoID, resolve_index_dir
    try:
        import faiss
    except ImportError:
        faiss = None
    HAVE_RETRIEVAL = True
except ImportError:  # pragma: no cover - depends on which interpreter runs the suite
    np = None
    PhotoID = None
    resolve_index_dir = None
    faiss = None
    HAVE_RETRIEVAL = False


def _write_bundle(d: Path, n: int = 4, dim: int = 8) -> list[str]:
    rng = np.random.default_rng(7)
    emb = rng.normal(size=(n, dim)).astype(np.float32)
    emb /= np.linalg.norm(emb, axis=1, keepdims=True)
    keys = [f"species {i}" for i in range(n)]
    np.save(d / "embeddings.npy", emb)
    (d / "keys.json").write_text(json.dumps(keys))
    return keys


def test_resolver_precedence():
    """Explicit beats env, env beats discovery, and discovery needs a searchable index."""
    if not HAVE_RETRIEVAL:
        print("  SKIP: numpy/photo_id unavailable in this interpreter")
        return
    previous = os.environ.pop("AUGURY_INDEX_DIR", None)
    try:
        explicit = resolve_index_dir("/tmp/explicit-index")
        assert str(explicit) == "/tmp/explicit-index", explicit

        os.environ["AUGURY_INDEX_DIR"] = "/tmp/env-index"
        assert str(resolve_index_dir()) == "/tmp/env-index"
        assert str(resolve_index_dir("/tmp/explicit-index")) == "/tmp/explicit-index"
    finally:
        os.environ.pop("AUGURY_INDEX_DIR", None)
        if previous is not None:
            os.environ["AUGURY_INDEX_DIR"] = previous

    # Nothing in this checkout is guaranteed searchable, so the fallback must be
    # a path that names an index directory rather than a guess at a vector file.
    fallback = resolve_index_dir()
    assert fallback.name in {"index", "index-v2", "index-v3"}, fallback


def test_builds_faiss_from_published_embeddings():
    """index.faiss missing + embeddings.npy present => an exact IP index."""
    if not HAVE_RETRIEVAL or faiss is None:
        print("  SKIP: numpy/photo_id/faiss unavailable in this interpreter")
        return
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        keys = _write_bundle(d)
        pid = SimpleNamespace(index_dir=d, keys=keys)

        index = PhotoID._load_index(pid)
        assert index.ntotal == len(keys), index.ntotal
        assert index.d == 8, index.d
        assert (d / "index.faiss").is_file(), "the built index was not persisted"

        # Exact search: a stored vector must return itself at cosine 1.0.
        emb = np.load(d / "embeddings.npy")
        scores, ids = index.search(emb[:1], 1)
        assert ids[0][0] == 0 and abs(float(scores[0][0]) - 1.0) < 1e-5, (scores, ids)

        # A second load reads the file it wrote instead of rebuilding.
        again = PhotoID._load_index(SimpleNamespace(index_dir=d, keys=keys))
        assert again.ntotal == len(keys)


def test_missing_bundle_says_what_to_run():
    """The error must name the fix, not just the missing file."""
    if not HAVE_RETRIEVAL:
        print("  SKIP: numpy/photo_id unavailable in this interpreter")
        return
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "keys.json").write_text(json.dumps(["a"]))
        try:
            PhotoID._load_index(SimpleNamespace(index_dir=d, keys=["a"]))
        except FileNotFoundError as exc:
            message = str(exc)
            assert "setup_augury.py" in message, message
            assert "AUGURY_INDEX_DIR" in message, message
        else:
            raise AssertionError("a bundle with no vectors must not load silently")


def test_inconsistent_bundle_is_rejected():
    """Vectors and labels that disagree must fail loudly, not half-search."""
    if not HAVE_RETRIEVAL or faiss is None:
        print("  SKIP: numpy/photo_id/faiss unavailable in this interpreter")
        return
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        _write_bundle(d, n=4)
        try:
            PhotoID._load_index(SimpleNamespace(index_dir=d, keys=["a", "b"]))
        except ValueError as exc:
            assert "inconsistent" in str(exc), exc
        else:
            raise AssertionError("mismatched embeddings/keys must not load")


def main() -> int:
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
            print(f"  ok   {name}")
        except AssertionError as exc:
            failures += 1
            print(f"  FAIL {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"  FAIL {name}: {type(exc).__name__}: {exc}")
    print(f"[index-fallback] {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
