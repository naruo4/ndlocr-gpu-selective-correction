"""Check native CUDA or run fresh NDLOCR OCR without the correction stages."""

import argparse
import os
from pathlib import Path
import subprocess
import sys

from ndlocr_pipeline import APP_ROOT, sha256_file, verify_engine_models, verify_ndlocr_outputs
import platform_runtime as runtime


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Initialize all four CUDA model sessions.")
    mode.add_argument("--pdf", type=Path, help="Run fresh CUDA OCR on one PDF containing text.")
    parser.add_argument("--output-dir", type=Path, help="A new directory for the OCR artifacts.")
    parser.add_argument("--engine-root", type=Path,
                        default=os.environ.get("ENGINE_ROOT") or APP_ROOT / ".engine/ndlocr-lite")
    args = parser.parse_args(argv)
    if args.pdf and args.output_dir is None:
        parser.error("--pdf requires --output-dir")
    if args.check and args.output_dir is not None:
        parser.error("--output-dir is only for --pdf")

    engine = args.engine_root.expanduser().resolve()
    ocr = engine / "src/ocr.py"
    if not ocr.is_file():
        raise RuntimeError(f"NDLOCR engine not found: {ocr}. Run scripts/setup_engine.py first.")
    verify_engine_models(ocr)
    ocr_args = ["--device", "cuda", "--require-cuda"]

    if args.check:
        ocr_args += ["--output", str(engine), "--check-device"]
    else:
        pdf = args.pdf.expanduser().resolve(strict=True)
        if not pdf.is_file() or pdf.suffix.lower() != ".pdf":
            raise ValueError(f"Expected a PDF file: {pdf}")
        input_hash = sha256_file(pdf)
        output = args.output_dir.expanduser().absolute()
        output.mkdir(parents=True, exist_ok=False)
        ocr_args += ["--sourcepdf", str(pdf), "--output", str(output),
                     "--pdf-dpi", "300", "--no-pdf-page-output"]

    command = runtime.cuda_ocr_command(sys.executable, ocr, ocr_args, python_options=("-u",))
    runtime.run_checked(command, cwd=engine, env=runtime.cuda_env())
    if args.check:
        print("[OK] All four CUDA model sessions initialized. OCR process exited.")
        return 0

    artifacts = verify_ndlocr_outputs(
        Path(sys.executable), pdf, output / f"{pdf.stem}.json", output / f"{pdf.stem}_text.pdf",
    )
    if not artifacts.get("ok") or not artifacts.get("ocr_lines") or not (output / f"{pdf.stem}.txt").is_file():
        raise RuntimeError(f"Fresh OCR output verification failed: {artifacts}")
    if sha256_file(pdf) != input_hash:
        raise RuntimeError(f"Input PDF changed during OCR: {pdf}")

    print(f"[OK] Fresh CUDA OCR: {artifacts['input_pages']} pages, {artifacts['ocr_lines']} lines. OCR process exited.")
    print(f"Output: {output}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        print(f"CUDA OCR child failed (exit {error.returncode}). See its diagnostic output above.", file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, ValueError, RuntimeError) as error:
        print(f"CUDA OCR failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
