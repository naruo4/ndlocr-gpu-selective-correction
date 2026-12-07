"""Compare fresh OCR and replay the saved STEP 0 correction responses."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

INPUT_SHA256 = "0ba8be2e09a4f48a572a0b5c0b4339c449bae572ec32ea9dc1eca2aca5bf47a3"
MODEL = "qwen/qwen3-vl-8b"
VERIFY_FIELDS = ("status", "replacement_search_hits", "replacement_search_total",
                 "full_line_search_hits", "full_line_search_total", "text_char_ratio")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def document_hash(path):
    document = read_json(path)
    document["pdfinfo"].pop("pdf_path", None)
    return digest(document)


def ocr_txt_content(text):
    # One optional final newline is a serialization detail of the raw OCR TXT.
    return digest(text.removesuffix("\n"))


def artifacts(directory, stem, *, corrected):
    from pdf_backend import extract_text_pages

    basename = stem + "_corrected" if corrected else stem
    pdf = directory / (basename + (".pdf" if corrected else "_text.pdf"))
    pages = extract_text_pages(pdf)
    txt = (directory / f"{basename}.txt").read_text(encoding="utf-8")
    result = {
        "pages": len(pages),
        "json": document_hash(directory / f"{basename}.json"),
        "txt": digest(txt),
        "pdf_text_per_page": digest([text.replace("\r\n", "\n") for text in pages]),
        "pdf_sha256": file_hash(pdf),
    }
    if not corrected:
        result["txt_content"] = ocr_txt_content(txt)
    return result


def reference_with_ocr_txt_content(reference, txt_path):
    if "txt_content" in reference["ocr"]:
        return reference
    txt = txt_path.read_text(encoding="utf-8")
    if digest(txt) != reference["ocr"]["txt"]:
        raise ValueError("Fixture OCR TXT does not match the saved Linux reference")
    return {**reference, "ocr": {**reference["ocr"], "txt_content": ocr_txt_content(txt)}}


def compare_ocr(actual, reference):
    diagnostics = {
        "ocr_txt_with_terminal_newline_equal": actual["txt"] == reference["txt"],
        "ocr_pdf_bytes_equal": actual["pdf_sha256"] == reference["pdf_sha256"],
        "ocr_pdf_extracted_text_equal": actual["pdf_text_per_page"] == reference["pdf_text_per_page"],
    }
    # PDFium can extract different text from identical PDFs on different systems.
    # Keep extraction equality mandatory when the initial PDFs differ in bytes.
    equivalent_pdf = diagnostics["ocr_pdf_bytes_equal"] or diagnostics["ocr_pdf_extracted_text_equal"]
    same_ocr = all(actual[key] == reference[key] for key in ("pages", "lines", "json", "txt_content"))
    return same_ocr and equivalent_pdf, diagnostics


def cache_hashes(directory):
    return {path.name: file_hash(path) for path in sorted(directory.glob("*.json"))}


def replay(stages, pdf, fixture, work):
    env = {**os.environ, "NO_PROXY": "*", "no_proxy": "*", "LLM_REASONING_EFFORT": "none"}
    env.pop("LLM_API_KEY", None)
    env.pop("STAGE2_V2_ROOT", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    def run(stage, *options):
        bootstrap = (
            "import runpy, sys; from pathlib import Path; "
            "sys.argv.pop(0); sys.path.insert(0, str(Path(sys.argv[0]).parent)); "
            "runpy.run_path(sys.argv[0], run_name='__main__')"
        )
        command = [sys.executable, "-I", "-B", "-X", "utf8", "-u", "-c", bootstrap,
                   str(stages / stage), *map(str, options)]
        subprocess.run(command, env=env, check=True)

    for n, total in ((1, 7), (2, 60)):
        name = f"stage{n}-cache"
        source = fixture / name
        target = work / name
        if len(cache_hashes(source)) != total:
            raise RuntimeError(f"Expected {total} stored responses in {source}")
        shutil.copytree(source, target)
        env[f"NDLOCR_STAGE{n}_CACHE_DIR"] = str(target)

    ocr_json = fixture / "ocr" / f"{pdf.stem}.json"
    s0 = work / "stage0"
    s1 = work / "stage1" / pdf.stem
    s2 = work / "stage2"
    s3 = work / "stage3"
    offline = ("--base-url", "http://127.0.0.1:0/v1", "--model", MODEL)
    source = ("--json", ocr_json, "--pdf", pdf)
    run("stage0.py", *source, "--out", s0, "--threshold", 2.0)
    run("stage1_v1_4.py", *source, "--out", s1, *offline, "--rule-threshold", 2.0,
        "--batch-lines", 70, "--batch-overlap", 0, "--crop-margin", 35,
        "--temperature", 0, "--max-tokens", 512, "--retries", 0, "--timeout", 1)
    run("stage2_v2.py", s1, "--stage1-root", s1.parent, "--out-root", s2, *offline,
        "--max-tokens", 512, "--retries", 0, "--timeout", 1)
    run("stage3_v1_4.py", s2 / pdf.stem, "--stage2-root", s2, "--stage3-root", s3,
        "--source-json", ocr_json, "--source-pdf", pdf, "--output-dir", s3,
        "--visual-sample-dpi", 96, "--dominant-image-coverage", 0.90)

    for n in (1, 2):
        name = f"stage{n}-cache"
        if cache_hashes(fixture / name) != cache_hashes(work / name):
            raise RuntimeError(f"Replay changed {name}")

    from stage3_v1_4 import compare_visual_samples

    s0_rows = read_json(s0 / "suspects.json")["candidates"]
    s1_rows = read_json(s1 / "suspects_stage1.json")["candidates"]
    s2_data = read_json(s2 / pdf.stem / "corrections_stage2_v2.json")
    decisions = s2_data["decisions"]
    if sum(row.get("resumed") is True for row in decisions) != 60:
        raise RuntimeError("Stage 2 did not reuse all 60 answers")
    validation = read_json(s3 / "pdf_validation.json")
    corrected = artifacts(s3, pdf.stem, corrected=True)
    visual = compare_visual_samples(pdf, s3 / f"{pdf.stem}_corrected.pdf", 96, range(20))
    return {
        "stage0_candidates": digest([(row["page_number"], row["line_order"], row["text"]) for row in s0_rows]),
        "stage1_candidates": digest([(row["uid"], row["origins"], row["text"]) for row in s1_rows]),
        "stage2_decisions": digest([(row["uid"], row["action"], row["corrected"]) for row in decisions]),
        "stage2_counts": s2_data["counts"],
        "validation": {key: validation[key] for key in VERIFY_FIELDS},
        "corrected": corrected,
        "visual_diffs": [row["pixel_byte_diff_ratio"] for row in visual],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-root", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--pdf", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="A new output directory")
    parser.add_argument("--native-ocr", type=Path, help="Output of a fresh ocr_cuda.py run")
    parser.add_argument("--reference", type=Path, help="Linux baseline comparison.json")
    args = parser.parse_args()

    pdf = args.pdf.resolve(strict=True)
    if file_hash(pdf) != INPUT_SHA256:
        raise ValueError("Input PDF SHA-256 differs from the STEP 0 fixture")
    stages = args.app_root.resolve() / "PIPELINE/stages"
    sys.path.insert(0, str(stages))
    work = args.out.resolve()
    work.mkdir(parents=True, exist_ok=False)
    fixture = args.fixture.resolve()
    ocr_directory = args.native_ocr or fixture / "ocr"
    ocr_json = read_json(ocr_directory / f"{pdf.stem}.json")
    report = {
        "input_sha256": INPUT_SHA256,
        "ocr_source": "fresh" if args.native_ocr else "saved",
        "ocr": {**artifacts(ocr_directory, pdf.stem, corrected=False),
                "lines": sum(len(rows) for rows in ocr_json["contents"])},
        **replay(stages, pdf, fixture, work),
    }
    if file_hash(pdf) != INPUT_SHA256:
        raise RuntimeError("Source PDF changed")
    differences = []
    if args.reference:
        expected = reference_with_ocr_txt_content(
            read_json(args.reference), fixture / "ocr" / f"{pdf.stem}.txt",
        )
        for section in ("input_sha256", "ocr", "stage0_candidates", "stage1_candidates",
                        "stage2_decisions", "stage2_counts", "validation", "corrected", "visual_diffs"):
            actual, reference = report[section], expected[section]
            if section == "ocr":
                equivalent, diagnostics = compare_ocr(actual, reference)
                report.update(diagnostics)
                if not equivalent:
                    differences.append(section)
                continue
            if section == "corrected":
                # Record PDF byte equality independently from the strict text comparison.
                report[f"{section}_pdf_bytes_equal"] = actual["pdf_sha256"] == reference["pdf_sha256"]
                actual = {k: v for k, v in actual.items() if k != "pdf_sha256"}
                reference = {k: v for k, v in reference.items() if k != "pdf_sha256"}
            if actual != reference:
                differences.append(section)
        if not args.native_ocr:
            differences.append("fresh native OCR evidence missing")
    report["differences"] = differences
    (work / "comparison.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Comparison: {work / 'comparison.json'}")
    if differences:
        print("Differences: " + ", ".join(differences), file=sys.stderr)
    return int(bool(differences))


if __name__ == "__main__":
    raise SystemExit(main())
