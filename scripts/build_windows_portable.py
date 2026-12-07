"""Build the self-contained Windows x64 ZIP from committed source and pinned inputs."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

import setup_engine

ROOT = setup_engine.APP_ROOT
sys.path.insert(0, str(ROOT / "PIPELINE"))
from platform_runtime import WINDOWS_CUDA_DLLS

APP_FILES = (
    "PIPELINE", "WEBUI", "LICENSE", "README.md", "README.en.md",
    "THIRD_PARTY_NOTICES.md", "docs/windows-native-step0.md", "docs/windows-native-step4.md", "docs/windows-native-step5.md",
    "docs/windows-native-step6.md", "docs/windows-portable.md",
    "patches",
    "scripts/portable_windows",
)
PACKAGE = "NDLOCR-Windows-x64"
PYTHON_ZIP = "python-3.12.10-embed-amd64.zip"
CRT_REQUIRED = {"msvcp140.dll", "msvcp140_1.dll", "vcruntime140.dll", "vcruntime140_1.dll"}
CRT_NAME = re.compile(r"(?:msvcp140(?:_[\da-z]+)*|vcruntime140(?:_[\da-z]+)*|concrt140)\.dll")
CUDA_BINARIES = {
    f"nvidia/{component}/bin/{name}"
    for component, names in WINDOWS_CUDA_DLLS.items() for name in names
}
# cuDNN may load additional sublibraries at inference time.
CUDA_BINARIES.update(f"nvidia/cudnn/bin/cudnn_{part}64_9.dll"
                     for part in ("cnn", "engines_tensor_ir", "ext"))


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def stage_input(item, cache, *, offline):
    path = cache / item["file"]
    if path.is_file():
        if sha256(path) != item["sha256"]:
            raise ValueError(f"SHA-256 mismatch: {path}")
        return path
    if offline:
        raise FileNotFoundError(f"Missing offline input: {path}")
    print(f"Fetching {path.name}", flush=True)
    with tempfile.TemporaryDirectory(dir=cache) as directory:
        candidate = Path(directory) / path.name
        with urllib.request.urlopen(item["url"], timeout=90) as source, candidate.open("wb") as target:
            shutil.copyfileobj(source, target, 1024 * 1024)
        if sha256(candidate) != item["sha256"]:
            raise ValueError(f"SHA-256 mismatch: {item['url']}")
        candidate.replace(path)
    return path


def extract(archive, root, *, cuda=False):
    """Extract the locked ZIP or wheel without allowing link or path escapes."""
    with zipfile.ZipFile(archive) as bundle:
        for entry in bundle.infolist():
            name = entry.filename
            relative = PurePosixPath(name)
            parts = relative.parts
            if (not parts or relative.is_absolute() or ".." in parts
                    or any(re.search(r'[:\\<>|?*"]|[ .]$', part) for part in parts)
                    or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError(f"Unsupported archive entry: {name}")
            if entry.is_dir():
                continue
            if parts[0].endswith(".data"):
                if len(parts) < 3 or parts[1] not in {"purelib", "platlib"}:
                    raise ValueError(f"Unsupported wheel data entry: {name}")
                parts = parts[2:]
            if cuda and name not in CUDA_BINARIES and not (
                parts[0].endswith(".dist-info") and parts[-1] != "RECORD"
            ):
                continue
            destination = root.joinpath(*parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(entry) as source, destination.open("xb") as target:
                shutil.copyfileobj(source, target, 1024 * 1024)


def export_tree(repo, revision, paths, destination):
    archive = subprocess.check_output(
        ["git", "-C", str(repo), "archive", "--format=zip", revision, *paths]
    )
    extract(io.BytesIO(archive), destination)


def stage_app(stage, revision):
    export_tree(ROOT, revision, APP_FILES, stage)
    templates = stage / "scripts/portable_windows"
    for name in ("run_gui.bat", "run_cui.bat"):
        data = (templates / name).read_bytes().replace(b"\r\n", b"\n")
        (stage / name).write_bytes(data.replace(b"\n", b"\r\n"))
    for name in ("python312._pth", "sitecustomize.py"):
        shutil.copyfile(templates / name, stage / "python" / name)
    shutil.rmtree(stage / "scripts")


def stage_engine(stage, scratch, source):
    engine = scratch / "upstream"
    if source is None:
        setup_engine.checkout_engine(engine)
    else:
        engine.mkdir()
        setup_engine.git(engine, "init", "--quiet")
        setup_engine.git(engine, "fetch", "--quiet", "--depth=1", str(source), setup_engine.COMMIT)
        setup_engine.git(engine, "checkout", "--quiet", "--detach", "FETCH_HEAD")

    setup_engine.patch_engine(engine)
    setup_engine.install_models(engine)
    target = stage / ".engine/ndlocr-lite"
    # Only tracked upstream files are eligible, with the verified patches applied.
    tracked = subprocess.check_output(
        ["git", "-C", str(engine), "ls-files", "-z", "--", "src", "LICENCE", "LICENCE_DEPENDENCEIES"]
    ).decode("utf-8").split("\0")
    for name in filter(None, tracked):
        relative = Path(name)
        if ".ipynb_checkpoints" in relative.parts or relative.name == "tablecenternet_s_800_v3.onnx":
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(engine / relative, destination)


def stage_crt(source, python):
    crt = {dll.name.lower(): dll for dll in source.iterdir()
           if dll.is_file() and CRT_NAME.fullmatch(dll.name.lower())}
    if CRT_REQUIRED - crt.keys():
        raise ValueError(f"Incomplete x64 Visual C++ CRT: {', '.join(sorted(CRT_REQUIRED - crt.keys()))}")
    hashes = {}
    for name, path in sorted(crt.items()):
        with path.open("rb") as stream:
            header = stream.read(64)
            if len(header) != 64 or header[:2] != b"MZ":
                raise ValueError(f"Expected Windows x64 DLL: {path}")
            stream.seek(struct.unpack_from("<I", header, 60)[0])
            if stream.read(6) != b"PE\0\0\x64\x86":
                raise ValueError(f"Expected Windows x64 DLL: {path}")
        destination = python / name
        shutil.copyfile(path, destination)
        hashes[name] = sha256(destination)
    return hashes


def stage_runtime(stage, inputs, lock):
    python = stage / "python"
    extract(inputs[PYTHON_ZIP], python)
    site = python / "Lib/site-packages"
    for wheel in lock["wheels"]:
        extract(inputs[wheel["file"]], site, cuda=wheel["name"].startswith("nvidia-"))

    if missing := sorted(name for name in CUDA_BINARIES if not (site / name).is_file()):
        raise ValueError("Missing packaged CUDA runtime files: " + ", ".join(missing))
    notices = stage / "licenses"
    notices.mkdir()
    fonts = python / "fonts"
    fonts.mkdir()
    shutil.copyfile(inputs["NotoSansCJKjp-Regular.otf"], fonts / "NotoSansCJKjp-Regular.otf")
    for name in ("NotoSansCJK-OFL.txt", "DINOv3-LICENSE.md", "FlatBuffers-LICENSE"):
        shutil.copyfile(inputs[name], notices / name)


def write_zip(stage, target):
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for path in sorted(stage.rglob("*"), key=lambda p: p.relative_to(stage).as_posix()):
            if not path.is_file():
                continue
            member = zipfile.ZipInfo(PACKAGE + "/" + path.relative_to(stage).as_posix())
            member.create_system = 0
            member.compress_type = zipfile.ZIP_DEFLATED
            member.file_size = path.stat().st_size
            with path.open("rb") as source, bundle.open(member, "w") as destination:
                shutil.copyfileobj(source, destination, 1024 * 1024)


def build(args):
    if args.output.exists():
        raise FileExistsError(args.output)
    if args.offline and args.engine_repo is None:
        raise ValueError("--offline requires --engine-repo")
    lock_path = ROOT / "scripts/portable-windows.lock.json"
    revision = setup_engine.git(ROOT, "rev-parse", "HEAD")
    # Build from the committed lock, even in a working tree with local edits.
    lock = json.loads(setup_engine.git(ROOT, "show", f"{revision}:{lock_path.relative_to(ROOT).as_posix()}"))
    args.input_cache.mkdir(parents=True, exist_ok=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".portable-build-", dir=args.output.parent) as directory:
        scratch = Path(directory)
        stage = scratch / PACKAGE
        stage.mkdir()
        inputs = {item["file"]: stage_input(item, args.input_cache, offline=args.offline)
                  for item in (*lock["files"], *lock["wheels"])}
        print("Assembling the Windows runtime", flush=True)
        stage_runtime(stage, inputs, lock)
        crt = stage_crt(args.crt_dir, stage / "python")
        stage_app(stage, revision)
        print("Preparing the pinned engine and OCR models", flush=True)
        stage_engine(stage, scratch, args.engine_repo)
        manifest = {"app_commit": revision, "engine_commit": setup_engine.COMMIT,
                    "inputs": lock, "app_local_crt_sha256": crt}
        (stage / "BUILD-MANIFEST.json").write_bytes(
            (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("ascii")
        )
        print("Writing the portable ZIP", flush=True)
        candidate = scratch / "portable.zip"
        write_zip(stage, candidate)
        digest = sha256(candidate)
        if args.output.exists():
            raise FileExistsError(args.output)
        candidate.rename(args.output)
        print(f"{digest}  {args.output.name}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=lambda s: Path(s).resolve(), required=True)
    parser.add_argument("--crt-dir", type=lambda s: Path(s).resolve(), required=True,
                        help="Authorized x64 Microsoft.VC143.CRT redistributable directory.")
    parser.add_argument("--input-cache", type=lambda s: Path(s).resolve(),
                        default=ROOT / "OUTPUT/step5/inputs")
    parser.add_argument("--engine-repo", type=lambda s: Path(s).resolve(),
                        help="Local Git repository containing the pinned upstream commit.")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args(argv)
    try:
        build(args)
    except (OSError, ValueError, subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        print(f"Portable build failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
