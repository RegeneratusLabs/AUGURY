#!/usr/bin/env python3
"""AUGURY — fetch and verify the two public downloads.

The narrator weights, projector and retrieval index live on Hugging Face, not in
git, so a fresh clone is code without a runnable pipeline. It is stdlib-only except
the optional encoder prefetch, which imports huggingface_hub (in requirements.txt);
everything that touches the network and the disk before that runs on a bare Python.

    python3 scripts/setup_augury.py          # fetch + verify + build the search index
    python3 scripts/setup_augury.py --check  # local state only; no network

--check exits 0 only when the assets, runtime imports, index, encoder cache and a
llama.cpp binary are present; otherwise it prints a numbered list with a fix for
each item. Exit codes: 0 success, 1 incomplete, 2 download/verify/extract failure.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import tarfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HF = "https://huggingface.co"
MODEL_REPO = "RegeneratusLabs/augury-3-vl"
INDEX_REPO = "RegeneratusLabs/augury-vision-index"
ENCODER_REPO = "facebook/dinov2-base"
CHUNK = 1 << 20
INDEX_FILES = ("keys.json", "embeddings.npy", "pca_whiten.npz", "band_config.json")
LLAMA_HELP = (
    "curl -L -o /tmp/llama-b12814.tar.gz "
    "https://github.com/ggml-org/llama.cpp/releases/download/b12814/"
    "llama-b12814-bin-ubuntu-x64.tar.gz && mkdir -p models/llama-b12814 && "
    "tar xzf /tmp/llama-b12814.tar.gz -C models/llama-b12814 --strip-components=1 && "
    "chmod +x models/llama-b12814/llama-server")
LLAMA_BUILD = (
    "git clone https://github.com/ggml-org/llama.cpp && "
    "cmake -B llama.cpp/build -S llama.cpp -DGGML_NATIVE=ON && "
    "cmake --build llama.cpp/build --target llama-server -j")


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    path: Path
    size: int
    sha256: str


def human_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit in ("KiB", "MiB", "GiB"):
        n /= 1024
        if n < 1024 or unit == "GiB":
            return f"{n:.1f} {unit}"
    return f"{n:.1f} GiB"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def asset_state(asset: Asset, verify: bool) -> tuple[str, str]:
    if not asset.path.is_file():
        return "missing", "not downloaded"
    size = asset.path.stat().st_size
    if size != asset.size:
        return "bad", f"{size} bytes, expected {asset.size}"
    if not verify:
        return "ok", f"{human_bytes(size)}, sha256 not checked"
    digest = sha256_file(asset.path)
    if digest != asset.sha256:
        return "bad", f"sha256 {digest[:12]}... does not match the published file"
    return "ok", f"{human_bytes(size)}, sha256 ok"


def _progress(name: str, done: int, total: int, started: float, last: int) -> int:
    pct = int(done * 100 / total) if total else 0
    rate = done / max(time.monotonic() - started, 1e-6) / (1 << 20)
    if sys.stderr.isatty():
        sys.stderr.write(
            f"\r  {name:<30s} {human_bytes(done):>11s} / {human_bytes(total):<11s}"
            f" {pct:3d}%  {rate:5.1f} MiB/s")
        sys.stderr.flush()
        return last
    if pct >= last + 5 or done == total:
        print(f"  {name}: {pct:3d}%  {human_bytes(done)} / {human_bytes(total)}",
              file=sys.stderr, flush=True)
        return pct - pct % 5
    return last


def download(asset: Asset, *, force: bool, verify: bool, label: str) -> int | None:
    """Stream to <target>.part, verify, then rename atomically.

    A partial file is kept on failure, so a killed download resumes with a Range
    request instead of starting over.
    """
    target = asset.path
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and not force:
        state, detail = asset_state(asset, verify)
        print(f"  [{'skip' if state == 'ok' else 'redo'}] {label}: {detail}",
              file=sys.stderr)
        if state == "ok":
            return 0
        target.unlink()
    if force:
        for stale in (target, Path(str(target) + ".part")):
            stale.unlink(missing_ok=True)

    part = Path(str(target) + ".part")
    offset = part.stat().st_size if part.is_file() else 0
    if offset > asset.size:
        part.unlink()
        offset = 0
    received = 0
    if offset < asset.size:
        request = urllib.request.Request(
            asset.url, headers={"User-Agent": "augury-setup/1",
                                "Range": f"bytes={offset}-"})
        started, last = time.monotonic(), -5
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                if offset and getattr(response, "status", 200) != 206:
                    offset = 0                      # server ignored Range
                print(f"  [get]  {label}: {human_bytes(asset.size)}", file=sys.stderr)
                with part.open("ab" if offset else "wb") as out:
                    done = offset
                    while chunk := response.read(CHUNK):
                        out.write(chunk)
                        received += len(chunk)
                        done += len(chunk)
                        last = _progress(asset.name, done, asset.size, started, last)
        except Exception as exc:  # noqa: BLE001 - any network/IO failure is retryable
            print(f"\n  [fail] {label}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            print(f"         partial kept at {part}; re-run to resume", file=sys.stderr)
            return None
        if sys.stderr.isatty():
            sys.stderr.write("\n")

    if part.stat().st_size != asset.size:
        print(f"  [fail] {label}: got {part.stat().st_size} bytes, "
              f"expected {asset.size}", file=sys.stderr)
        return None
    if verify:
        print(f"  [hash] {label}: verifying sha256", file=sys.stderr)
        if sha256_file(part) != asset.sha256:
            part.unlink()
            print(f"  [fail] {label}: sha256 mismatch; deleted the download",
                  file=sys.stderr)
            return None
    os.replace(part, target)
    print(f"  [ok]   {label}: {human_bytes(asset.size)}, "
          f"{'sha256 ok' if verify else 'size ok (sha256 not checked)'}",
          file=sys.stderr)
    return received


def index_ready(index_dir: Path) -> bool:
    return all((index_dir / name).is_file() for name in INDEX_FILES)


def extract_index(tarball: Path, index_dir: Path) -> None:
    """Extract the bundle, refusing any member outside the index directory."""
    index_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tarball, "r:gz") as tar:
        for member in tar.getmembers():
            parts = Path(member.name).parts
            if member.name.startswith("/") or ".." in parts:
                raise ValueError(f"unsafe path in tarball: {member.name}")
            if member.isdir():
                continue
            if not member.isfile() or (source := tar.extractfile(member)) is None:
                raise ValueError(f"unexpected member in tarball: {member.name}")
            destination = index_dir.joinpath(*parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("wb") as out:
                shutil.copyfileobj(source, out)
    missing = [name for name in INDEX_FILES if not (index_dir / name).is_file()]
    if missing:
        raise ValueError(f"index bundle is missing {', '.join(missing)}")


def build_faiss(index_dir: Path) -> str:
    """Build the exact inner-product index the bands were calibrated against.

    The bundle ships embeddings.npy and no index.faiss because a faiss file is
    not portable across faiss versions. PhotoID does the same build on first
    load; doing it here makes setup's verification a real search.
    """
    output = index_dir / "index.faiss"
    if output.is_file():
        return "present"
    try:
        import faiss
        import numpy as np
    except ImportError as exc:
        return f"skipped ({exc.name} not installed; PhotoID builds it on first use)"
    embeddings = np.load(index_dir / "embeddings.npy").astype(np.float32)
    keys = json.loads((index_dir / "keys.json").read_text())
    if len(embeddings) != len(keys):
        raise ValueError(f"{len(embeddings)} embeddings but {len(keys)} labels")
    index = faiss.IndexFlatIP(int(embeddings.shape[1]))
    index.add(embeddings)
    faiss.write_index(index, str(output))
    return f"built ({index.ntotal} vectors)"


def encoder_snapshot() -> Path | None:
    name = "models--" + ENCODER_REPO.replace("/", "--")
    roots = [Path.home() / ".cache" / "huggingface" / "hub", ROOT / ".cache-hf" / "hub"]
    if os.environ.get("HF_HOME"):
        roots.insert(0, Path(os.environ["HF_HOME"]) / "hub")
    if os.environ.get("HF_HUB_CACHE"):
        roots.insert(0, Path(os.environ["HF_HUB_CACHE"]))
    for root in roots:
        snapshots = root / name / "snapshots"
        if snapshots.is_dir():
            for snapshot in sorted(snapshots.iterdir(), reverse=True):
                if (snapshot / "model.safetensors").is_file() \
                        and (snapshot / "config.json").is_file():
                    return snapshot
    return None


def prefetch_encoder() -> tuple[bool, str]:
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        return False, "huggingface_hub is not installed (pip install -r requirements.txt)"
    repo_cache = ROOT / ".cache-hf" / "hub"
    kwargs = {"cache_dir": str(repo_cache)} \
        if (repo_cache / "models--facebook--dinov2-base").is_dir() else {}
    try:
        return True, snapshot_download(ENCODER_REPO, **kwargs)
    except Exception as exc:  # noqa: BLE001 - network/auth errors look the same here
        return False, f"{type(exc).__name__}: {exc}"


def find_llama_server() -> Path | None:
    explicit = os.environ.get("AUGURY_LLAMA_SERVER")
    if explicit and Path(explicit).is_file() and os.access(explicit, os.X_OK):
        return Path(explicit)
    found = sorted(ROOT.glob("models/llama-*/llama-server"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    found = [p for p in found if p.is_file() and os.access(p, os.X_OK)]
    if found:
        return found[0]
    which = shutil.which("llama-server")
    return Path(which) if which else None


def inspect_index(index_dir: Path) -> tuple[bool, str]:
    missing = [name for name in INDEX_FILES if not (index_dir / name).is_file()]
    if missing:
        return False, f"missing {', '.join(missing)}"
    keys = json.loads((index_dir / "keys.json").read_text())
    band = json.loads((index_dir / "band_config.json").read_text())
    try:
        import numpy as np
        shape = np.load(index_dir / "embeddings.npy", mmap_mode="r").shape
    except ImportError:
        shape = None
    except Exception as exc:  # noqa: BLE001
        return False, f"embeddings.npy unreadable: {exc}"
    if shape is not None and (len(shape) != 2 or shape[0] != len(keys)):
        return False, f"embeddings shape {shape} does not match {len(keys)} labels"
    detail = f"{len(keys)} vectors, {len(set(keys))} species, " \
             f"bands {band.get('auto_conf')}/{band.get('confirm_conf')}"
    if shape is not None:
        detail += f", dim {shape[1]}"
    return True, detail + ", pca yes"


def dependency_status() -> tuple[bool, str, list[str]]:
    packages = (("torch", "torch"), ("transformers", "transformers"),
                ("faiss", "faiss-cpu"), ("numpy", "numpy"), ("PIL", "pillow"),
                ("huggingface_hub", "huggingface_hub"),
                ("safetensors", "safetensors"), ("tokenizers", "tokenizers"))
    missing, parts = [], []
    from importlib.metadata import version
    for module, distribution in packages:
        if importlib.util.find_spec(module) is None:
            missing.append(distribution)
            continue
        try:
            parts.append(f"{distribution} {version(distribution)}")
        except Exception:  # noqa: BLE001
            parts.append(distribution)
    return not missing, ", ".join(parts), missing


def assets(args: argparse.Namespace, models_dir: Path) -> list[tuple[Asset, str]]:
    repo = f"{HF}/{MODEL_REPO}/resolve/main/gguf"
    items = [
        (Asset("augury-3-vl-Q4_K_M.gguf", f"{repo}/augury-3-vl-Q4_K_M.gguf",
               models_dir / "augury-3-vl-Q4_K_M.gguf", 677_408_960,
               "c7ec1b7aeb89cd8ee7958729c01130dd4ac07d3601eda96f051d7d2a9f723ff7"),
         "narrator weights (Q4_K_M)"),
        (Asset("augury-3-vl-mmproj-f16.gguf", f"{repo}/augury-3-vl-mmproj-f16.gguf",
               models_dir / "augury-3-vl-mmproj-f16.gguf", 1_108_763_712,
               "eef31e382ea72fb9974d97eba6e439f9f3b1edbae4dec38499f1ec8c1ed0645d"),
         "vision projector (f16)")]
    if args.full:
        items.append(
            (Asset("augury-3-vl-f16.gguf", f"{repo}/augury-3-vl-f16.gguf",
                   models_dir / "augury-3-vl-f16.gguf", 2_024_370_880,
                   "b8eb06a7553119e6dbaf17e611dae506b5c014e15f8df3742f24f9eac2478f4e"),
             "narrator weights (f16, optional)"))
    items.append(
        (Asset("vision-index-v3.tar.gz",
               f"{HF}/datasets/{INDEX_REPO}/resolve/main/vision-index-v3.tar.gz",
               models_dir / ".downloads" / "vision-index-v3.tar.gz", 24_718_110,
               "6e82348f5edd6c39f3d8078e627dfa399125f6dc9a6b86b1d06b854c911664f5"),
         "retrieval index (v3)"))
    return items


def run_check(args: argparse.Namespace) -> int:
    print("AUGURY setup check (local state only; no network)")
    failures: list[tuple[str, str, str]] = []
    script = Path(__file__).resolve()

    def report(good: bool, label: str, detail: str, fix: str = "") -> None:
        print(f"  [{'ok' if good else 'missing'}] {label}: {detail}")
        if not good:
            failures.append((label, detail, fix))

    version = sys.version.split()[0]
    report(sys.version_info >= (3, 10), "python", version,
           "install Python 3.10+ and re-run this check")
    deps_ok, deps_detail, missing = dependency_status()
    report(deps_ok, "python packages",
           deps_detail if deps_ok else f"missing {', '.join(missing)}",
           "pip install torch --index-url https://download.pytorch.org/whl/cpu && "
           "pip install -r requirements.txt")
    for asset, label in assets(args, Path(args.models_dir)):
        if not asset.name.endswith(".tar.gz"):
            try:
                state, detail = asset_state(asset, not args.no_verify)
            except OSError as exc:
                state, detail = "bad", f"unreadable: {exc}"
            report(state == "ok", label, detail,
                   f"{sys.executable} {script}" + (" --force" if state == "bad" else ""))
    try:
        index_ok, index_detail = inspect_index(Path(args.index_dir))
    except Exception as exc:  # noqa: BLE001 - a corrupt index is a failed check
        index_ok, index_detail = False, f"unreadable: {type(exc).__name__}: {exc}"
    report(index_ok, f"index {args.index_dir}", index_detail,
           f"{sys.executable} {script}")
    encoder = encoder_snapshot()
    report(encoder is not None, "encoder cache",
           str(encoder) if encoder else
           "facebook/dinov2-base not cached (the first photo would download it)",
           f"{sys.executable} {script}")
    llama = find_llama_server()
    report(llama is not None, "llama-server",
           str(llama) if llama else "no llama.cpp narrator binary found",
           f"{LLAMA_HELP}  (or: {LLAMA_BUILD}; then export "
           f"AUGURY_LLAMA_SERVER=llama.cpp/build/bin/llama-server)")
    if not failures:
        print("\nAll checks passed. Next:")
        print("  sh scripts/run_narrator.sh")
        print("  .venv-augury/bin/python scripts/serve_augury_web.py")
        print("  open http://127.0.0.1:8095")
        return 0
    print("\nMissing:")
    for number, (label, detail, fix) in enumerate(failures, 1):
        print(f"  {number}. {label}: {detail}")
        print(f"     fix: {fix}")
    print(f"\n{len(failures)} item(s) missing; see the fixes above.")
    return 1


def run_setup(args: argparse.Namespace) -> int:
    started = time.monotonic()
    models_dir, index_dir = Path(args.models_dir), Path(args.index_dir)
    models_dir.mkdir(parents=True, exist_ok=True)
    print(f"AUGURY setup: {ROOT}", flush=True)
    print(f"  weights: {models_dir}\n  index:   {index_dir}\n", flush=True)
    items = assets(args, models_dir)
    received = 0
    for asset, label in items:
        if asset.name.endswith(".tar.gz"):
            continue
        amount = download(asset, force=args.force, verify=not args.no_verify,
                          label=label)
        if amount is None:
            return 2
        received += amount

    index_asset = next(a for a, _ in items if a.name.endswith(".tar.gz"))
    if index_ready(index_dir) and not args.force:
        print(f"  [skip] retrieval index: already present in {index_dir}",
              file=sys.stderr)
    else:
        amount = download(index_asset, force=args.force,
                          verify=not args.no_verify, label="retrieval index (v3)")
        if amount is None:
            return 2
        received += amount
        try:
            extract_index(index_asset.path, index_dir)
        except (tarfile.TarError, ValueError, OSError) as exc:
            print(f"  [fail] retrieval index: {exc}", file=sys.stderr)
            return 2
        index_asset.path.unlink(missing_ok=True)
        print(f"  [ok]   retrieval index: extracted to {index_dir}", file=sys.stderr)

    try:
        detail = build_faiss(index_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"  [fail] index.faiss: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(f"  [ok]   index search: {detail}", file=sys.stderr)

    if args.skip_encoder:
        print("  [skip] encoder: --skip-encoder (the first photo downloads it)",
              file=sys.stderr)
    else:
        print("  [get]  encoder: facebook/dinov2-base (~350 MB on first use)",
              file=sys.stderr)
        good, detail = prefetch_encoder()
        if not good:
            print(f"  [fail] encoder: {detail}", file=sys.stderr)
            print("         re-run with --skip-encoder to finish offline",
                  file=sys.stderr)
            return 2
        print(f"  [ok]   encoder: {detail}", file=sys.stderr)

    print(f"\nFetched {human_bytes(received)} in {time.monotonic() - started:.1f} s.")
    print("Next steps:")
    print("  sh scripts/run_narrator.sh")
    print("  .venv-augury/bin/python scripts/serve_augury_web.py")
    print("  open http://127.0.0.1:8095")
    print("  .venv-augury/bin/python scripts/selfcheck.py --offline")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Fetch and verify AUGURY's public assets.")
    ap.add_argument("--check", action="store_true",
                    help="verify local state only; no network")
    ap.add_argument("--full", action="store_true",
                    help="also fetch the optional f16 narrator (2.0 GB)")
    ap.add_argument("--force", action="store_true",
                    help="re-download even when a file already matches")
    ap.add_argument("--skip-encoder", action="store_true",
                    help="do not prefetch facebook/dinov2-base")
    ap.add_argument("--models-dir", default="models/augury-3-vl",
                    help="where the GGUF files go (default: models/augury-3-vl)")
    ap.add_argument("--index-dir", default="data/vision/index-v3",
                    help="where the retrieval index goes (default: data/vision/index-v3)")
    ap.add_argument("--no-verify", action="store_true",
                    help="skip sha256 (not recommended)")
    args = ap.parse_args()
    args.models_dir = str(Path(args.models_dir) if Path(args.models_dir).is_absolute()
                          else ROOT / args.models_dir)
    args.index_dir = str(Path(args.index_dir) if Path(args.index_dir).is_absolute()
                         else ROOT / args.index_dir)
    try:
        return run_check(args) if args.check else run_setup(args)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
