"""Set up the pinned NDLOCR-Lite checkout and model files."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile

APP_ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "https://github.com/ndl-lab/ndlocr-lite.git"
COMMIT = "ba8bb854d7b3f8e904bebc47e710a9ce64ade939"
PATCHES = (
    APP_ROOT / "patches/ndlocr-lite-v2-cuda.patch",
    APP_ROOT / "patches/ndlocr-lite-v2-pdfium5.patch",
)
OCR_SOURCE = Path("src/ocr.py")


def git(directory: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(directory), "-c", "core.autocrlf=false", "-c", "core.eol=lf", *args],
        text=True,
    ).strip()


def checkout_engine(engine: Path) -> None:
    if engine.exists() or engine.is_symlink():
        return

    engine.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ndlocr-engine-", dir=engine.parent) as tmp:
        staging = Path(tmp) / "checkout"
        staging.mkdir()
        git(staging, "init", "--quiet")
        git(staging, "config", "--local", "core.autocrlf", "false")
        git(staging, "config", "--local", "core.eol", "lf")
        git(staging, "remote", "add", "origin", UPSTREAM)
        git(staging, "fetch", "--depth", "1", "origin", COMMIT)
        git(staging, "checkout", "--quiet", "--detach", COMMIT)
        if git(staging, "rev-parse", "HEAD") != COMMIT:
            raise RuntimeError(f"Unexpected upstream revision: {staging}")
        if not (engine.exists() or engine.is_symlink()):
            try:
                staging.rename(engine)
            except OSError:
                if not engine.is_dir():
                    raise


def blob_hash(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


def patch_engine(engine: Path) -> None:
    if not (engine / ".git").exists() or git(engine, "rev-parse", "HEAD") != COMMIT:
        raise RuntimeError(f"Engine directory must be at upstream commit {COMMIT}: {engine}")

    source = engine / OCR_SOURCE
    if source.is_symlink() or source.parent.is_symlink():
        raise RuntimeError(f"Refusing to patch a linked OCR source: {source}")
    original = source.read_bytes()
    normalized = original.replace(b"\r\n", b"\n")
    actual = blob_hash(normalized)
    patches = []
    for patch_file in PATCHES:
        data = patch_file.read_bytes().replace(b"\r\n", b"\n")
        match = re.search(rb"^index ([0-9a-f]{40})\.\.([0-9a-f]{40}) ", data, flags=re.MULTILINE)
        if match is None:
            raise RuntimeError(f"Missing complete Git blob hashes: {patch_file}")
        before, after = (value.decode("ascii") for value in match.groups())
        if patches and patches[-1][2] != before:
            raise RuntimeError(f"Patch does not follow the previous patch: {patch_file}")
        patches.append((data, before, after))

    final_hash = patches[-1][2]
    if actual == final_hash and original == normalized:
        return
    if actual != final_hash and actual not in {before for _, before, _ in patches}:
        raise RuntimeError(f"Unexpected changes in engine {OCR_SOURCE}. Patch skipped: {source}")

    # Apply and verify a complete result before touching the working checkout.
    with tempfile.TemporaryDirectory(prefix=".ocr-patch-", dir=engine / "src") as tmp:
        staging = Path(tmp)
        git(staging, "init", "--quiet")
        candidate = staging / OCR_SOURCE
        candidate.parent.mkdir()
        shutil.copy2(source, candidate)
        candidate.write_bytes(normalized)
        for data, before, after in patches:
            if actual == before:
                patch_file = staging / "ocr.patch"
                patch_file.write_bytes(data)
                git(staging, "apply", "--no-index", "--include=src/ocr.py", str(patch_file))
                actual = blob_hash(candidate.read_bytes())
                if actual != after:
                    raise RuntimeError(f"Unexpected Git blob after patching {OCR_SOURCE}: {actual}")
        if actual != final_hash:
            raise RuntimeError(f"Unexpected final Git blob for {OCR_SOURCE}: {actual}")
        current = source.read_bytes()
        if current == candidate.read_bytes():
            return
        if current != original:
            raise RuntimeError(f"OCR source changed during setup. Patch skipped: {source}")
        candidate.replace(source)


def install_models(engine: Path) -> None:
    model_dir = engine / "src/model"
    model_dir.mkdir(exist_ok=True)
    cache_variable = "LOCALAPPDATA" if os.name == "nt" else "XDG_CACHE_HOME"
    os.environ[cache_variable] = str(engine / ".cache")
    downloader = runpy.run_path(str(engine / "src/model_download.py"))
    checksum = downloader["_sha256"]

    for name, expected in downloader["MODELS"].values():
        target = model_dir / name
        if not target.exists() and not target.is_symlink():
            cached = downloader["get_model_path"](name, expected, model_dir)
            with tempfile.TemporaryDirectory(prefix=".model-", dir=model_dir) as tmp:
                staging = Path(tmp) / name
                shutil.copyfile(cached, staging)
                if checksum(staging) != expected:
                    raise RuntimeError(f"SHA-256 mismatch: {cached}")
                try:
                    if os.name == "nt":
                        staging.rename(target)  # Windows rename fails if the target already exists.
                    else:
                        os.link(staging, target)
                except FileExistsError:
                    pass  # Verify the file installed by a concurrent setup below.
        if not target.is_file() or checksum(target) != expected:
            raise RuntimeError(f"SHA-256 mismatch: {target}")
        print(f"Verified {name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-root", type=Path,
                        default=os.environ.get("ENGINE_ROOT") or APP_ROOT / ".engine/ndlocr-lite")
    engine = parser.parse_args(argv).engine_root.expanduser().resolve()
    try:
        checkout_engine(engine)
        patch_engine(engine)
        install_models(engine)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Engine setup failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
