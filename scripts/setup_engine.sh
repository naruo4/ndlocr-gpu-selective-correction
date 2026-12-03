#!/usr/bin/env bash
set -euo pipefail

APP_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
ENGINE_ROOT="${ENGINE_ROOT:-$APP_ROOT/.engine/ndlocr-lite}"
PYTHON="${PIPELINE_PYTHON:-$APP_ROOT/.venv/bin/python}"
PATCH="$APP_ROOT/patches/ndlocr-lite-v2-cuda.patch"
PDFIUM_PATCH="$APP_ROOT/patches/ndlocr-lite-v2-pdfium5.patch"
COMMIT="ba8bb854d7b3f8e904bebc47e710a9ce64ade939"
UPSTREAM="https://github.com/ndl-lab/ndlocr-lite.git"

if [[ ! -x "$PYTHON" ]]; then
  printf 'Pipeline Python not found: %s\n' "$PYTHON" >&2
  exit 1
fi

if [[ ! -e "$ENGINE_ROOT" ]]; then
  mkdir -p -- "$(dirname -- "$ENGINE_ROOT")"
  staging="$(mktemp -d "$(dirname -- "$ENGINE_ROOT")/.ndlocr-engine.XXXXXX")"
  trap 'if [[ -n "$staging" ]]; then rm -rf -- "$staging"; fi' EXIT
  git -C "$staging" init --quiet
  git -C "$staging" remote add origin "$UPSTREAM"
  git -C "$staging" fetch --depth 1 origin "$COMMIT"
  git -C "$staging" checkout --quiet --detach FETCH_HEAD
  mv -nT -- "$staging" "$ENGINE_ROOT"
fi

if [[ ! -e "$ENGINE_ROOT/.git" || "$(git -C "$ENGINE_ROOT" rev-parse HEAD)" != "$COMMIT" ]]; then
  printf 'Engine directory must be at upstream commit %s: %s\n' "$COMMIT" "$ENGINE_ROOT" >&2
  exit 1
fi

# Only migrate recognized engine states; never overwrite local custom edits.
cuda_expected="$(sed -n 's/^index [^.]*\.\.\([[:xdigit:]]*\).*/\1/p' "$PATCH")"
pdfium_expected="$(sed -n 's/^index [^.]*\.\.\([[:xdigit:]]*\).*/\1/p' "$PDFIUM_PATCH")"
actual="$(git -C "$ENGINE_ROOT" hash-object src/ocr.py)"

if [[ "$actual" != "$pdfium_expected" ]]; then
  if [[ "$actual" != "$cuda_expected" ]]; then
    if git -C "$ENGINE_ROOT" diff --quiet HEAD -- src/ocr.py; then
      git -C "$ENGINE_ROOT" apply "$PATCH"
    else
      printf 'Unexpected changes in engine src/ocr.py. Patch skipped.\n' >&2
      exit 1
    fi
  fi
  git -C "$ENGINE_ROOT" apply "$PDFIUM_PATCH"
fi

if [[ "$(git -C "$ENGINE_ROOT" hash-object src/ocr.py)" != "$pdfium_expected" ]]; then
  printf 'Unexpected changes in patched engine src/ocr.py.\n' >&2
  exit 1
fi

"$PYTHON" -B - "$ENGINE_ROOT" <<'PY'
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile

engine = Path(sys.argv[1]).resolve()
model_dir = engine / "src/model"
model_dir.mkdir(exist_ok=True)
os.environ["XDG_CACHE_HOME"] = str(engine / ".cache")
downloader = runpy.run_path(str(engine / "src/model_download.py"))
for name, expected in downloader["MODELS"].values():
    target = model_dir / name
    if not target.exists():
        cached = downloader["get_model_path"](name, expected, model_dir)
        with tempfile.NamedTemporaryFile(dir=model_dir, prefix=f".{name}.") as staging:
            shutil.copyfile(cached, staging.name)
            os.link(staging.name, target)
    if downloader["_sha256"](target) != expected:
        raise SystemExit(f"SHA-256 mismatch: {target}")
    print(f"Verified {name}")
PY
