#!/usr/bin/env python3
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

STAGE3_VERSION = "stage3-v1.4-pdfium-hyphenfix-r2"
UID_RE = re.compile(r"^p(?P<page>\d{4,})_o(?P<order>\d{4,})$")
VALID_ACTIONS = {"KEEP", "REPLACE", "UNREADABLE", "UNRESOLVED"}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite existing Stage 3 output: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def normalize_no_ws(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def normalize_pdf_layer_text(text: str) -> str:
    """Normalize only CJK Compatibility Ideographs for the PDF text layer.

    ReportLab's built-in Japanese CID font drops some U+F900-U+FAFF glyphs
    (for example U+FA5B). Converting only that block to its NFKC equivalent
    preserves ordinary punctuation / width distinctions while keeping the PDF
    searchable. Corrected JSON/TXT are never normalized or modified.
    """
    out = []
    for ch in str(text or ""):
        cp = ord(ch)
        if 0xF900 <= cp <= 0xFAFF:
            out.append(unicodedata.normalize("NFKC", ch))
        else:
            out.append(ch)
    return "".join(out)


def normalize_pdf_compare(text: str) -> str:
    # PDFium represents a hyphen that it classifies as a line-break /
    # hyphenation character as U+0002 in extracted text.  The PDF layer still
    # contains the original ASCII hyphen; normalize this PDFium-only marker
    # back to '-' for validation/search comparisons.
    text = str(text or "").replace("\x02", "-")
    return normalize_no_ws(normalize_pdf_layer_text(text))


def _pdfium_text_all(textpage: Any) -> str:
    """Extract all text without relying on version-sensitive default redirects."""
    getter = getattr(textpage, "get_text_bounded", None)
    if getter is not None:
        return getter() or ""
    return textpage.get_text_range() or ""


def _pdfium_object_bounds(obj: Any) -> tuple[float, float, float, float]:
    """Return page-object bounds across pypdfium2 v4/v5 API names."""
    getter = getattr(obj, "get_bounds", None)
    if getter is None:
        getter = getattr(obj, "get_pos", None)
    if getter is None:
        raise RuntimeError(
            "Unsupported pypdfium2 page-object API: neither get_bounds() nor get_pos() is available"
        )
    left, bottom, right, top = getter()
    return float(left), float(bottom), float(right), float(top)


def _pdfium_image_px_size(obj: Any) -> tuple[int, int]:
    """Return native image pixel size across pypdfium2 v4/v5 API names."""
    getter = getattr(obj, "get_px_size", None)
    if getter is None:
        getter = getattr(obj, "get_size", None)
    if getter is None:
        raise RuntimeError(
            "Unsupported pypdfium2 image API: neither get_px_size() nor get_size() is available"
        )
    width, height = getter()
    return int(width), int(height)


def count_pdf_compat_chars(doc: dict[str, Any]) -> int:
    total = 0
    for page in doc.get("contents", []):
        for line in page:
            if not isinstance(line, dict):
                continue
            for ch in str(line.get("text", "")):
                if 0xF900 <= ord(ch) <= 0xFAFF:
                    total += 1
    return total


# Minimal PDF content-stream lexer used only to identify text objects (BT ... ET)
# outside literal / hex strings.  This lets Stage 3 remove an existing invisible
# OCR layer without reconstructing the visible page artwork.  It is particularly
# useful for ABBYY FineReader PDFs, which often consist of several image / mask
# XObjects plus one invisible text object per page.
_PDF_WS = set(b"\x00\x09\x0a\x0c\x0d\x20")
_PDF_DELIMS = set(b"()<>[]{}/%")
_PDF_BREAK = _PDF_WS | _PDF_DELIMS


def _content_tokens(data: bytes):
    i = 0
    n = len(data)
    while i < n:
        c = data[i]
        if c in _PDF_WS:
            i += 1
            continue
        if c == 0x25:  # % comment
            i += 1
            while i < n and data[i] not in (0x0A, 0x0D):
                i += 1
            continue
        if c == 0x28:  # literal string (...), with nesting and escapes
            i += 1
            depth = 1
            while i < n and depth:
                c2 = data[i]
                if c2 == 0x5C:  # backslash escape
                    i += 2
                    continue
                if c2 == 0x28:
                    depth += 1
                elif c2 == 0x29:
                    depth -= 1
                i += 1
            continue
        if c == 0x3C and i + 1 < n and data[i + 1] != 0x3C:  # <hex string>
            i += 1
            while i < n and data[i] != 0x3E:
                i += 1
            i += 1
            continue
        if c == 0x2F:  # /Name
            i += 1
            while i < n and data[i] not in _PDF_BREAK:
                i += 1
            continue
        if c in _PDF_DELIMS:
            i += 1
            continue
        start = i
        while i < n and data[i] not in _PDF_BREAK:
            i += 1
        if i > start:
            yield data[start:i], start, i


def analyze_text_objects(data: bytes) -> list[dict[str, Any]]:
    """Return BT..ET ranges and whether each explicitly uses text render mode 3."""
    objects: list[dict[str, Any]] = []
    current_start: int | None = None
    inner_tokens: list[bytes] = []
    for token, start, end in _content_tokens(data):
        if token == b"BT":
            if current_start is not None:
                # Nested BT is malformed / unsafe for our deterministic scrubber.
                objects.append({"start": current_start, "end": start, "invisible": False, "malformed": True})
            current_start = start
            inner_tokens = []
            continue
        if token == b"ET" and current_start is not None:
            invisible = any(a == b"3" and b == b"Tr" for a, b in zip(inner_tokens, inner_tokens[1:]))
            has_text_show = any(t in {b"Tj", b"TJ", b"'", b'"'} for t in inner_tokens)
            objects.append({
                "start": current_start,
                "end": end,
                "invisible": invisible,
                "has_text_show": has_text_show,
                "malformed": False,
            })
            current_start = None
            inner_tokens = []
            continue
        if current_start is not None:
            inner_tokens.append(token)
    if current_start is not None:
        objects.append({"start": current_start, "end": len(data), "invisible": False, "malformed": True})
    return objects


def strip_invisible_text_objects(data: bytes) -> tuple[bytes, int, int]:
    objects = analyze_text_objects(data)
    invisible = [
        o for o in objects
        if o.get("invisible") and o.get("has_text_show") and not o.get("malformed")
    ]
    unsafe = [
        o for o in objects
        if o.get("malformed") or (o.get("has_text_show") and not o.get("invisible"))
    ]
    if unsafe:
        return data, 0, len(unsafe)
    if not invisible:
        return data, 0, 0
    out = bytearray()
    pos = 0
    for obj in invisible:
        out.extend(data[pos:int(obj["start"])])
        pos = int(obj["end"])
    out.extend(data[pos:])
    return bytes(out), len(invisible), 0


def parse_uid(uid: str) -> tuple[int, int]:
    m = UID_RE.match(uid)
    if not m:
        raise ValueError(f"Invalid uid format: {uid!r}")
    return int(m.group("page")), int(m.group("order"))


def count_lines(doc: dict[str, Any]) -> int:
    contents = doc.get("contents")
    if not isinstance(contents, list):
        raise ValueError("source JSON: top-level 'contents' must be a list")
    total = 0
    for i, page in enumerate(contents, 1):
        if not isinstance(page, list):
            raise ValueError(f"source JSON: contents[{i-1}] must be a list")
        total += len(page)
    return total


def structure_digest_without_text(doc: dict[str, Any]) -> str:
    cloned = copy.deepcopy(doc)
    for page in cloned.get("contents", []):
        for line in page:
            if isinstance(line, dict) and "text" in line:
                line["text"] = None
    payload = json.dumps(cloned, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def find_corrections_input(inputs: list[str], stage2_root: Path | None) -> Path:
    candidates: list[Path] = []
    for raw in inputs:
        p = Path(raw).expanduser()
        if p.is_dir():
            q = p / "corrections_stage2_v2.json"
            if q.is_file():
                candidates.append(q)
        elif p.is_file() and p.name == "corrections_stage2_v2.json":
            candidates.append(p)
        elif p.is_file() and p.suffix.lower() == ".json":
            try:
                data = load_json(p)
            except Exception:
                continue
            if isinstance(data, dict) and data.get("version") == "stage2-v2.0" and isinstance(data.get("decisions"), list):
                candidates.append(p)
    if candidates:
        return max(candidates, key=lambda p: p.stat().st_mtime)
    if inputs:
        raise FileNotFoundError("None of the specified Stage 2 corrections inputs is valid.")
    if stage2_root is None:
        raise ValueError("Specify a Stage 2 result or --stage2-root.")
    if not stage2_root.is_dir():
        raise FileNotFoundError(f"Stage 2 v2 root not found: {stage2_root}")
    candidates = list(stage2_root.glob("*/corrections_stage2_v2.json"))
    if not candidates:
        raise FileNotFoundError(f"No corrections_stage2_v2.json under {stage2_root}")
    return max(candidates, key=lambda p: p.stat().st_mtime)


def resolve_existing_path(raw: Any, fallbacks: Iterable[Path] = ()) -> Path | None:
    if isinstance(raw, (str, os.PathLike)) and str(raw).strip():
        p = Path(raw).expanduser()
        if p.is_file():
            return p.resolve()
    for p in fallbacks:
        if p.is_file():
            return p.resolve()
    return None


def infer_book_name(corrections_path: Path, corrections: dict[str, Any]) -> str:
    source_json = str(corrections.get("source_json", ""))
    if source_json:
        return Path(source_json).stem
    if corrections_path.parent.name:
        return corrections_path.parent.name
    return "book"


@dataclass
class ApplyResult:
    corrected: dict[str, Any]
    report: dict[str, Any]
    replacements: list[dict[str, Any]]


def validate_and_apply(source_json_path: Path, corrections_path: Path) -> ApplyResult:
    source = load_json(source_json_path)
    corrections = load_json(corrections_path)
    if not isinstance(source, dict) or not isinstance(corrections, dict):
        raise ValueError("source/corrections JSON must be objects")
    if corrections.get("version") != "stage2-v2.0":
        raise ValueError(f"Refusing non-v2 corrections: version={corrections.get('version')!r}")

    decisions = corrections.get("decisions")
    if not isinstance(decisions, list):
        raise ValueError("corrections JSON: 'decisions' must be a list")

    pages_before = len(source.get("contents", []))
    lines_before = count_lines(source)
    structure_before = structure_digest_without_text(source)
    source_hash = sha256_file(source_json_path)
    corrections_hash = sha256_file(corrections_path)

    seen: set[str] = set()
    duplicate_uids: list[str] = []
    invalid_actions: list[dict[str, Any]] = []
    uid_errors: list[dict[str, Any]] = []
    original_mismatches: list[dict[str, Any]] = []
    empty_replacements: list[dict[str, Any]] = []
    replacement_entries: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    action_counts = Counter()

    for d in decisions:
        if not isinstance(d, dict):
            uid_errors.append({"uid": None, "error": "decision_not_object"})
            continue
        uid = str(d.get("uid", ""))
        action = str(d.get("action", ""))
        action_counts[action] += 1
        if uid in seen:
            duplicate_uids.append(uid)
        seen.add(uid)
        if action not in VALID_ACTIONS:
            invalid_actions.append({"uid": uid, "action": action})
            continue
        try:
            page_no, order = parse_uid(uid)
        except Exception as exc:
            uid_errors.append({"uid": uid, "error": str(exc)})
            continue
        if page_no < 1 or page_no > pages_before:
            uid_errors.append({"uid": uid, "error": f"page_out_of_range:{page_no}"})
            continue
        page = source["contents"][page_no - 1]
        if order < 0 or order >= len(page):
            uid_errors.append({"uid": uid, "error": f"order_out_of_range:{order}"})
            continue
        line = page[order]
        if not isinstance(line, dict):
            uid_errors.append({"uid": uid, "error": "target_line_not_object"})
            continue
        actual = str(line.get("text", ""))
        expected = str(d.get("original", ""))
        if actual != expected:
            original_mismatches.append({
                "uid": uid,
                "page_number": page_no,
                "order": order,
                "expected_original": expected,
                "actual_source_text": actual,
            })
        if action == "UNRESOLVED":
            unresolved.append({"uid": uid, "page": page_no, "disposition": "original_ocr_retained"})
        if action == "REPLACE":
            corrected_text = d.get("corrected")
            if not isinstance(corrected_text, str) or corrected_text == "":
                empty_replacements.append({"uid": uid, "corrected": corrected_text})
            else:
                replacement_entries.append({
                    "uid": uid,
                    "page_number": page_no,
                    "order": order,
                    "original": expected,
                    "corrected": corrected_text,
                })

    declared_count = corrections.get("candidate_count")
    declared_counts = corrections.get("counts") if isinstance(corrections.get("counts"), dict) else {}
    consistency_errors: list[str] = []
    if declared_count is not None and int(declared_count) != len(decisions):
        consistency_errors.append(f"candidate_count={declared_count} but decisions={len(decisions)}")
    for action in VALID_ACTIONS:
        if action in declared_counts and int(declared_counts[action]) != action_counts.get(action, 0):
            consistency_errors.append(
                f"counts[{action}]={declared_counts[action]} but decisions={action_counts.get(action, 0)}"
            )
    declared_replacements = corrections.get("replacements")
    if isinstance(declared_replacements, list) and len(declared_replacements) != action_counts.get("REPLACE", 0):
        consistency_errors.append(
            f"replacements list={len(declared_replacements)} but REPLACE decisions={action_counts.get('REPLACE', 0)}"
        )

    fatal = bool(duplicate_uids or invalid_actions or uid_errors or original_mismatches or empty_replacements or consistency_errors)

    report: dict[str, Any] = {
        "stage": "stage3_apply",
        "version": STAGE3_VERSION,
        "source_json": str(source_json_path),
        "corrections_json": str(corrections_path),
        "source_json_sha256": source_hash,
        "corrections_json_sha256": corrections_hash,
        "source_pages": pages_before,
        "source_ocr_lines": lines_before,
        "stage2_candidates": len(decisions),
        "actions": {k: action_counts[k] for k in ("KEEP", "REPLACE", "UNREADABLE", "UNRESOLVED")},
        "unresolved": unresolved,
        "planned_replacements": len(replacement_entries),
        "duplicate_uids": duplicate_uids,
        "invalid_actions": invalid_actions,
        "uid_errors": uid_errors,
        "original_text_mismatches": original_mismatches,
        "empty_replacements": empty_replacements,
        "consistency_errors": consistency_errors,
        "status": "FAILED_VALIDATION" if fatal else "VALIDATED",
    }

    if fatal:
        return ApplyResult(corrected=source, report=report, replacements=replacement_entries)

    corrected = copy.deepcopy(source)
    changed = []
    for rep in replacement_entries:
        line = corrected["contents"][rep["page_number"] - 1][rep["order"]]
        before_keys = set(line.keys())
        before_nontext = {k: copy.deepcopy(v) for k, v in line.items() if k != "text"}
        line["text"] = rep["corrected"]
        after_keys = set(line.keys())
        after_nontext = {k: copy.deepcopy(v) for k, v in line.items() if k != "text"}
        if before_keys != after_keys or before_nontext != after_nontext:
            raise AssertionError(f"Metadata changed while applying {rep['uid']}")
        changed.append(rep["uid"])

    pages_after = len(corrected.get("contents", []))
    lines_after = count_lines(corrected)
    structure_after = structure_digest_without_text(corrected)
    report.update({
        "applied_replacements": len(changed),
        "applied_uids": changed,
        "pages_after": pages_after,
        "ocr_lines_after": lines_after,
        "structure_digest_before": structure_before,
        "structure_digest_after": structure_after,
    })
    if pages_after != pages_before or lines_after != lines_before or structure_after != structure_before:
        report["status"] = "FAILED_POST_APPLY_INVARIANT"
        return ApplyResult(corrected=corrected, report=report, replacements=replacement_entries)

    report["status"] = "APPLIED_OK"
    return ApplyResult(corrected=corrected, report=report, replacements=replacement_entries)


def corrected_txt(doc: dict[str, Any]) -> str:
    pages = doc.get("contents", [])
    chunks = []
    for page_no, page in enumerate(pages, 1):
        lines = [str(line.get("text", "")) for line in page if isinstance(line, dict)]
        # Stage 3初版は物理OCR line順をそのまま保持。ページ間は空行2つ。
        chunks.append("\n".join(lines))
    return "\n\n".join(chunks) + "\n"


def candidate_pdf_paths(corrections: dict[str, Any], source_json_path: Path, explicit: Path | None) -> list[Path]:
    book = source_json_path.stem
    paths: list[Path] = []
    if explicit:
        paths.append(explicit)
    raw = corrections.get("source_pdf")
    if isinstance(raw, str) and raw:
        sp = Path(raw).expanduser()
        # Prefer image-only sibling before the _text PDF.
        if sp.stem.endswith("_text"):
            paths.append(sp.with_name(sp.stem[:-5] + sp.suffix))
        paths.append(sp)
    sj_dir = source_json_path.parent
    paths += [sj_dir / f"{book}.pdf", sj_dir / f"{book}_text.pdf"]
    try:
        ndlocr_root = source_json_path.parents[2]
        paths += [
            ndlocr_root / "INPUT" / f"{book}.pdf",
            ndlocr_root / "INPUT" / f"{book}_text.pdf",
            ndlocr_root / "OUTPUT" / f"{book}.pdf",
            ndlocr_root / "OUTPUT" / f"{book}_text.pdf",
        ]
    except IndexError:
        pass
    dedup: list[Path] = []
    seen = set()
    for p in paths:
        try:
            key = str(p.resolve())
        except Exception:
            key = str(p)
        if key not in seen:
            seen.add(key)
            dedup.append(p)
    return dedup



def _page_content_bytes_pypdf(page) -> bytes:
    contents = page.get_contents()
    if contents is None:
        return b""
    try:
        return contents.get_data() or b""
    except Exception as exc:
        raise RuntimeError("Failed to decode PDF page content stream") from exc


def _pypdf_image_entries(page) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    try:
        keys = list(page.images.keys())
    except Exception:
        return entries
    for key in keys:
        try:
            img = page.images[key]
            ref = img.indirect_reference
            obj = ref.get_object() if ref is not None else None
            if obj is None:
                continue
            width = int(obj.get("/Width", 0) or 0)
            height = int(obj.get("/Height", 0) or 0)
            entries.append({
                "key": key,
                "width": width,
                "height": height,
                "has_smask": obj.get("/SMask") is not None,
                "has_mask": obj.get("/Mask") is not None,
                "indirect_reference": ref,
            })
        except Exception:
            continue
    return entries


def inspect_pdf(path: Path, corrected_json: dict[str, Any], dominant_threshold: float) -> dict[str, Any]:
    try:
        import pypdfium2 as pdfium
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError("Stage 3 PDF inspection requires pypdfium2 and pypdf") from exc

    doc = pdfium.PdfDocument(str(path))
    reader = PdfReader(str(path))
    try:
        expected_pages = len(corrected_json.get("contents", []))
        text_chars = 0
        pages_info = []
        all_dominant_safe = True
        all_text_scrubbable = True
        total_text_objects = 0
        total_invisible_text_objects = 0
        total_unsafe_text_objects = 0

        for i in range(len(doc)):
            page = doc[i]
            textpage = None
            try:
                textpage = page.get_textpage()
                txt = _pdfium_text_all(textpage)
                page_text_chars = len(normalize_no_ws(txt))
                text_chars += page_text_chars

                pypdf_page = reader.pages[i]
                stream = _page_content_bytes_pypdf(pypdf_page)
                objs = analyze_text_objects(stream)
                page_obj_total = len(objs)
                page_obj_invisible = sum(
                    1 for o in objs
                    if o.get("invisible") and o.get("has_text_show") and not o.get("malformed")
                )
                page_obj_unsafe = sum(
                    1 for o in objs
                    if o.get("malformed") or (o.get("has_text_show") and not o.get("invisible"))
                )
                total_text_objects += page_obj_total
                total_invisible_text_objects += page_obj_invisible
                total_unsafe_text_objects += page_obj_unsafe

                # Extractable text must be fully accounted for by page-level
                # rendering-mode-3 BT..ET objects. Text inside Form XObjects is
                # deliberately not scrubbed because it may be visible artwork.
                page_scrubbable = page_obj_unsafe == 0 and (page_text_chars == 0 or page_obj_invisible > 0)
                if not page_scrubbable:
                    all_text_scrubbable = False

                page_w, page_h = page.get_size()
                page_area = max(float(page_w) * float(page_h), 1.0)
                rotation = int(pypdf_page.get("/Rotate", 0) or 0) % 360
                image_entries = _pypdf_image_entries(pypdf_page)
                best = None
                image_count = 0
                for obj in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]):
                    try:
                        image_count += 1
                        left, bottom, right, top = _pdfium_object_bounds(obj)
                        width_px, height_px = _pdfium_image_px_size(obj)
                        coverage = max(0.0, (right - left) * (top - bottom)) / page_area
                        matches = [
                            ent for ent in image_entries
                            if ent["width"] == width_px and ent["height"] == height_px
                        ]
                        # The dominant-image fallback is allowed only when we can
                        # map the PDFium page object back to an unmasked pypdf image.
                        mapped = next((ent for ent in matches if not ent["has_smask"] and not ent["has_mask"]), None)
                        cand = {
                            "pixel_width": width_px,
                            "pixel_height": height_px,
                            "rect": [left, bottom, right, top],
                            "coverage": coverage,
                            "mapped_unmasked_image": bool(mapped),
                        }
                        if best is None or coverage > best["coverage"]:
                            best = cand
                    finally:
                        obj.close()

                dominant_safe = bool(
                    best
                    and best["coverage"] >= dominant_threshold
                    and best.get("mapped_unmasked_image")
                    and rotation == 0
                )
                if not dominant_safe:
                    all_dominant_safe = False
                pages_info.append({
                    "page_number": i + 1,
                    "width_pt": float(page_w),
                    "height_pt": float(page_h),
                    "rotation": rotation,
                    "text_chars": page_text_chars,
                    "image_count": image_count,
                    "dominant_image": best,
                    "dominant_image_safe": dominant_safe,
                    "text_object_count": page_obj_total,
                    "invisible_text_object_count": page_obj_invisible,
                    "unsafe_text_object_count": page_obj_unsafe,
                    "invisible_text_scrubbable": page_scrubbable,
                })
            finally:
                if textpage is not None:
                    textpage.close()
                page.close()

        return {
            "path": str(path),
            "sha256": sha256_file(path),
            "page_count": len(doc),
            "expected_page_count": expected_pages,
            "page_count_match": len(doc) == expected_pages,
            "extracted_text_chars": text_chars,
            "is_image_only": text_chars == 0,
            "text_object_count": total_text_objects,
            "invisible_text_object_count": total_invisible_text_objects,
            "unsafe_text_object_count": total_unsafe_text_objects,
            "all_extractable_text_is_scrubbable_invisible": all_text_scrubbable and len(doc) == expected_pages,
            "all_pages_have_safe_dominant_image": all_dominant_safe and len(doc) == expected_pages,
            "pages": pages_info,
        }
    finally:
        doc.close()


def choose_pdf_source(corrections: dict[str, Any], source_json_path: Path, corrected_json: dict[str, Any], explicit: Path | None, dominant_threshold: float) -> tuple[Path, dict[str, Any], str, list[dict[str, Any]]]:
    inspections = []
    candidates = [explicit] if explicit else candidate_pdf_paths(corrections, source_json_path, explicit)
    existing = [p.resolve() for p in candidates if p.is_file()]
    if not existing:
        raise FileNotFoundError("No source PDF found. Use --source-pdf to specify the image-only original or searchable PDF.")
    # First pass: prefer a true image-only PDF.
    for p in existing:
        info = inspect_pdf(p, corrected_json, dominant_threshold)
        inspections.append(info)
        if info["page_count_match"] and info["is_image_only"]:
            return p, info, "image_only_original", inspections
    # Second pass: preserve the entire visible page and strip only page-level
    # BT..ET text objects that explicitly use rendering mode 3 (invisible).
    for info in inspections:
        if info["page_count_match"] and info.get("all_extractable_text_is_scrubbable_invisible"):
            return Path(info["path"]), info, "strip_invisible_ocr_text", inspections
    # Last-resort deterministic fallback for simple scanner PDFs: clone one
    # dominant, unmasked raster XObject per page without re-encoding it.
    for info in inspections:
        if info["page_count_match"] and info["all_pages_have_safe_dominant_image"]:
            return Path(info["path"]), info, "extract_dominant_page_images", inspections
    raise RuntimeError(
        "No safe PDF background source. Existing text cannot be losslessly scrubbed and at least one page cannot be reconstructed from a dominant raster image."
    )


def reconstruct_image_only_from_searchable(source_pdf: Path, inspection: dict[str, Any], output_path: Path) -> None:
    """Rebuild a simple image-only PDF by reusing the original dominant image XObject.

    This fallback is intentionally conservative: every page must have one
    mapped, unmasked dominant raster image and zero rotation. The image stream
    itself is cloned without raster re-encoding.
    """
    try:
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    except ImportError as exc:
        raise RuntimeError("Dominant-image PDF reconstruction requires pypdf") from exc

    reader = PdfReader(str(source_pdf))
    writer = PdfWriter()
    if reader.metadata:
        writer.add_metadata({k: str(v) for k, v in reader.metadata.items() if v is not None})

    for i, pinfo in enumerate(inspection["pages"]):
        dominant = pinfo.get("dominant_image")
        if not pinfo.get("dominant_image_safe") or not dominant:
            raise RuntimeError(f"Unsafe page image extraction at page {i+1}")

        src_page = reader.pages[i]
        width_px = int(dominant.get("pixel_width", 0) or 0)
        height_px = int(dominant.get("pixel_height", 0) or 0)
        matches = [
            ent for ent in _pypdf_image_entries(src_page)
            if ent["width"] == width_px
            and ent["height"] == height_px
            and not ent["has_smask"]
            and not ent["has_mask"]
        ]
        if not matches:
            raise RuntimeError(f"Failed to map dominant image XObject at page {i+1}")
        img_ref = matches[0]["indirect_reference"].clone(writer)

        page_w = float(pinfo["width_pt"])
        page_h = float(pinfo["height_pt"])
        new_page = writer.add_blank_page(width=page_w, height=page_h)
        x0, y0, x1, y1 = [float(v) for v in dominant["rect"]]
        w = x1 - x0
        h = y1 - y0
        if w <= 0 or h <= 0:
            raise RuntimeError(f"Invalid dominant image bounds at page {i+1}")

        resources = DictionaryObject({
            NameObject("/XObject"): DictionaryObject({NameObject("/ImNDL"): img_ref})
        })
        new_page[NameObject("/Resources")] = resources
        stream = DecodedStreamObject()
        stream.set_data(f"q\n{w:.8f} 0 0 {h:.8f} {x0:.8f} {y0:.8f} cm\n/ImNDL Do\nQ\n".encode("ascii"))
        new_page.replace_contents(stream)

    with output_path.open("wb") as f:
        writer.write(f)
        f.flush()
        os.fsync(f.fileno())


def reconstruct_by_stripping_invisible_ocr(source_pdf: Path, output_path: Path) -> dict[str, Any]:
    """Clone a searchable PDF and remove only invisible page-level BT..ET OCR objects.

    Visible images, masks, page boxes, vector graphics, and image placement are
    retained. If a non-invisible / malformed text object is encountered the
    function refuses to continue rather than guessing.
    """
    try:
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import DecodedStreamObject
    except ImportError as exc:
        raise RuntimeError("Invisible OCR stream stripping requires pypdf") from exc

    reader = PdfReader(str(source_pdf))
    writer = PdfWriter()
    # Clone the full document first so outlines/metadata/page dictionaries are
    # preserved, then edit the cloned page streams in the writer.
    writer.clone_document_from_reader(reader)
    removed = 0
    touched_pages = 0
    for pno, page in enumerate(writer.pages, 1):
        data = _page_content_bytes_pypdf(page)
        new_data, n_removed, n_unsafe = strip_invisible_text_objects(data)
        if n_unsafe:
            raise RuntimeError(f"Unsafe non-invisible/malformed text object at page {pno}")
        if n_removed:
            stream = DecodedStreamObject()
            stream.set_data(new_data)
            page.replace_contents(stream)
            touched_pages += 1
            removed += n_removed

    with output_path.open("wb") as f:
        writer.write(f)
        f.flush()
        os.fsync(f.fileno())
    return {"removed_text_objects": removed, "touched_pages": touched_pages}


def _render_pdfium_image(doc, page_index: int, dpi: int):
    page = doc[page_index]
    bitmap = None
    try:
        scale = max(float(dpi), 36.0) / 72.0
        bitmap = page.render(scale=scale)
        return bitmap.to_pil().convert("RGB").copy()
    finally:
        if bitmap is not None:
            bitmap.close()
        page.close()


def compare_visual_samples(
    reference_pdf: Path, candidate_pdf: Path, dpi: int, extra_page_indices: Iterable[int] = (),
) -> list[dict[str, Any]]:
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise RuntimeError("Visual PDF comparison requires pypdfium2") from exc
    ref = pdfium.PdfDocument(str(reference_pdf))
    out = pdfium.PdfDocument(str(candidate_pdf))
    try:
        visual = []
        page_indices = set(pick_visual_samples(min(len(out), len(ref)))) | set(extra_page_indices)
        for idx in sorted(page_indices):
            a = _render_pdfium_image(ref, idx, dpi)
            b = _render_pdfium_image(out, idx, dpi)
            same_shape = a.size == b.size and a.mode == b.mode
            if same_shape:
                sa = a.tobytes()
                sb = b.tobytes()
                diff = sum(1 for x, y in zip(sa, sb) if x != y)
                diff_ratio = diff / max(len(sa), 1)
            else:
                diff_ratio = 1.0
            visual.append({"page_number": idx + 1, "pixel_byte_diff_ratio": diff_ratio})
        return visual
    finally:
        out.close()
        ref.close()


def build_corrected_pdf_pypdf(base_pdf: Path, corrected_json: dict[str, Any], output_tmp: Path) -> None:
    """Create corrected searchable PDF without legacy AGPL PDF backend.

    ReportLab emits the Japanese invisible CID text layer; pypdf merges it onto
    the verified image-only background. Stage 3 then validates both text coverage
    and PDFium-rendered visual parity before publishing the file.
    """
    overlay_path = output_tmp.with_name(output_tmp.stem + ".overlay.pdf")
    build_overlay_pdf(corrected_json, base_pdf, overlay_path)
    merge_overlay(base_pdf, overlay_path, output_tmp)


def ocr_line_bounds(line: dict[str, Any]) -> tuple[float, float, float, float] | None:
    points = line.get("boundingBox")
    if not isinstance(points, list) or len(points) < 4:
        return None
    try:
        xs = [float(point[0]) for point in points[:4]]
        ys = [float(point[1]) for point in points[:4]]
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    xmin, ymin, xmax, ymax = min(xs), min(ys), max(xs), max(ys)
    if not all(math.isfinite(value) for value in xs + ys) or xmin >= xmax or ymin >= ymax:
        return None
    return xmin, ymin, xmax, ymax


def is_vertical_line(line: dict[str, Any], width: float, height: float) -> bool:
    flag = line.get("isVertical")
    if isinstance(flag, str):
        return flag.strip().lower() == "true"
    if isinstance(flag, bool):
        return flag
    return height > width


def boxes_overlap(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    return (
        width >= 0.65 * min(a[2] - a[0], b[2] - b[0])
        and height >= 0.65 * min(a[3] - a[1], b[3] - b[1])
    )


def separate_overlapping_text(
    document: dict[str, Any], missing_positions: Iterable[tuple[int, int]],
) -> tuple[dict[str, Any], set[int]]:
    """Separate colliding horizontal lines in the invisible overlay only."""
    affected = {}
    for page_number, order in missing_positions:
        affected.setdefault(page_number - 1, set()).add(order)

    overlay = {**document, "contents": document["contents"].copy()}
    adjusted_pages = set()
    for page_index, missing_orders in affected.items():
        lines = document["contents"][page_index]
        bounds = {}
        for order, line in enumerate(lines):
            if not isinstance(line, dict) or not normalize_no_ws(line.get("text", "")):
                continue
            box = ocr_line_bounds(line)
            if box and not is_vertical_line(line, box[2] - box[0], box[3] - box[1]):
                bounds[order] = box
        adjusted = lines.copy()
        seen = set()
        for order in sorted(missing_orders & bounds.keys()):
            if order in seen:
                continue
            group = {order}
            queue = [order]
            while queue:
                current = queue.pop()
                neighbours = {
                    other for other, b in bounds.items()
                    if other not in group and boxes_overlap(bounds[current], b)
                }
                group.update(neighbours)
                queue.extend(neighbours)
            seen.update(group)
            if len(group) < 2:
                continue
            top = min(bounds[member][1] for member in group)
            bottom = max(bounds[member][3] for member in group)
            band = (bottom - top) / len(group)
            if band < 2:
                continue
            # Keep the invisible lines within the original group and space their baselines.
            for index, member in enumerate(sorted(group)):
                xmin, _, xmax, _ = bounds[member]
                upper = top + (index + 0.06) * band
                lower = top + (index + 0.82) * band
                adjusted[member] = {
                    **lines[member],
                    "boundingBox": [[xmin, upper], [xmin, lower], [xmax, upper], [xmax, lower]],
                }
            overlay["contents"][page_index] = adjusted
            adjusted_pages.add(page_index)
    return overlay, adjusted_pages


def build_overlay_pdf(corrected_json: dict[str, Any], base_pdf: Path, overlay_path: Path) -> None:
    try:
        from pypdf import PdfReader
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.pdfgen import canvas
    except ImportError as exc:
        raise RuntimeError("Stage 3 PDF output requires pypdf and reportlab") from exc

    reader = PdfReader(str(base_pdf))
    contents = corrected_json.get("contents", [])
    page_infos = corrected_json.get("pages", [])
    if len(reader.pages) != len(contents):
        raise ValueError(f"PDF/JSON page mismatch: {len(reader.pages)} vs {len(contents)}")
    if not isinstance(page_infos, list) or len(page_infos) != len(contents):
        raise ValueError("corrected JSON 'pages' metadata missing or page count mismatch")

    # Use one horizontal Japanese CID font for both orientations.  For vertical
    # OCR lines we rotate the text matrix 90 degrees clockwise.  This avoids
    # the vertical-CID advance / clipping behavior that dropped line suffixes
    # in v1.0 while keeping the hidden text inside the NDLOCR bbox.
    font_name = "HeiseiKakuGo-W5"
    pdfmetrics.registerFont(UnicodeCIDFont(font_name, isVertical=False))

    c = canvas.Canvas(str(overlay_path))
    for i, (pdf_page, lines, meta) in enumerate(zip(reader.pages, contents, page_infos), 1):
        page_w = float(pdf_page.mediabox.width)
        page_h = float(pdf_page.mediabox.height)
        c.setPageSize((page_w, page_h))
        img_w = float(meta.get("img_width", 0) or 0)
        img_h = float(meta.get("img_height", 0) or 0)
        if img_w <= 0 or img_h <= 0:
            raise ValueError(f"Missing img_width/img_height for page {i}")
        sx = page_w / img_w
        sy = page_h / img_h

        for line in lines:
            if not isinstance(line, dict):
                continue
            # JSON/TXT remain byte-for-byte deterministic.  Only the PDF layer
            # receives the narrow compatibility-ideograph normalization.
            text = normalize_pdf_layer_text(str(line.get("text", "")))
            bounds = ocr_line_bounds(line)
            if not text or bounds is None:
                continue
            xmin, ymin, xmax, ymax = bounds
            line_w_px = xmax - xmin
            line_h_px = ymax - ymin

            x = xmin * sx
            y_top = page_h - ymin * sy
            bw = line_w_px * sx
            bh = line_h_px * sy
            tx = c.beginText()
            tx.setTextRenderMode(3)  # invisible but searchable/selectable
            if is_vertical_line(line, line_w_px, line_h_px):
                font_size = max(0.5, min(bw * 0.82, 72.0))
                tx.setFont(font_name, font_size)
                try:
                    natural = float(pdfmetrics.stringWidth(text, font_name, font_size))
                except Exception:
                    natural = 0.0
                if natural > 0:
                    scale = (bh * 0.96 / natural) * 100.0
                    tx.setHorizScale(max(0.1, min(1000.0, scale)))
                # Local +X becomes page -Y: top -> bottom.  Keep the entire
                # hidden line inside its bbox so extractors do not drop suffixes.
                tx.setTextTransform(0, -1, 1, 0, x + bw * 0.50, y_top - bh * 0.02)
                tx.textOut(text)
            else:
                font_size = max(0.5, min(bh * 0.82, 72.0))
                tx.setFont(font_name, font_size)
                try:
                    natural = float(pdfmetrics.stringWidth(text, font_name, font_size))
                except Exception:
                    natural = 0.0
                if natural > 0:
                    scale = (bw * 0.96 / natural) * 100.0
                    tx.setHorizScale(max(0.1, min(1000.0, scale)))
                baseline = y_top - bh + max((bh - font_size) * 0.45, 0.0)
                tx.setTextOrigin(x + bw * 0.02, baseline)
                tx.textOut(text)
            c.drawText(tx)
        c.showPage()
    c.save()


def merge_overlay(base_pdf: Path, overlay_pdf: Path, output_tmp: Path) -> None:
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError as exc:
        raise RuntimeError("pypdf is required") from exc
    base = PdfReader(str(base_pdf))
    overlay = PdfReader(str(overlay_pdf))
    if len(base.pages) != len(overlay.pages):
        raise ValueError("base/overlay page mismatch")
    writer = PdfWriter()
    # Clone the complete base document first so outlines, metadata, page boxes,
    # and other catalog-level structures survive the OCR-layer rebuild.
    writer.clone_document_from_reader(base)
    for bp, op in zip(writer.pages, overlay.pages):
        bp.merge_page(op)
    with output_tmp.open("wb") as f:
        writer.write(f)
        f.flush()
        os.fsync(f.fileno())


def pick_visual_samples(page_count: int) -> list[int]:
    if page_count <= 0:
        return []
    vals = {0, page_count - 1, page_count // 2}
    if page_count >= 8:
        vals |= {page_count // 4, (page_count * 3) // 4}
    return sorted(v for v in vals if 0 <= v < page_count)


def validate_pdf(
    output_pdf: Path, visual_reference_pdf: Path, corrected_json: dict[str, Any],
    replacements: list[dict[str, Any]], dpi: int, extra_page_indices: Iterable[int] = (),
) -> dict[str, Any]:
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise RuntimeError("Stage 3 PDF validation requires pypdfium2") from exc

    out = pdfium.PdfDocument(str(output_pdf))
    try:
        expected_pages = len(corrected_json.get("contents", []))
        expected_chars = sum(
            len(normalize_pdf_compare(line.get("text", "")))
            for page in corrected_json["contents"]
            for line in page
            if isinstance(line, dict)
        )

        extracted_pages: list[str] = []
        for i in range(len(out)):
            page = out[i]
            textpage = None
            try:
                textpage = page.get_textpage()
                extracted_pages.append(_pdfium_text_all(textpage))
            finally:
                if textpage is not None:
                    textpage.close()
                page.close()
        extracted_chars = sum(len(normalize_pdf_compare(t)) for t in extracted_pages)
        ratio = extracted_chars / max(expected_chars, 1)

        replacement_hits: list[bool] = []
        replacement_misses: list[dict[str, Any]] = []
        old_hits = []
        for rep in replacements:
            pno = rep["page_number"]
            page_text = normalize_pdf_compare(extracted_pages[pno - 1]) if 1 <= pno <= len(extracted_pages) else ""
            new = normalize_pdf_compare(rep["corrected"])
            old = normalize_pdf_compare(rep["original"])
            hit = bool(new and new in page_text)
            replacement_hits.append(hit)
            if not hit:
                replacement_misses.append({"uid": rep["uid"], "page_number": pno, "corrected": rep["corrected"]})
            if old and old != new and old not in new:
                old_hits.append({"uid": rep["uid"], "found": old in page_text})

        line_total = 0
        line_hits = 0
        line_misses: list[dict[str, Any]] = []
        missing_positions: list[tuple[int, int]] = []
        for pno, page in enumerate(corrected_json.get("contents", []), 1):
            page_text = normalize_pdf_compare(extracted_pages[pno - 1]) if pno <= len(extracted_pages) else ""
            for order, line in enumerate(page):
                if not isinstance(line, dict):
                    continue
                text = normalize_pdf_compare(line.get("text", ""))
                if not text:
                    continue
                line_total += 1
                if text in page_text:
                    line_hits += 1
                else:
                    missing_positions.append((pno, order))
                    if len(line_misses) < 100:
                        line_misses.append({"page_number": pno, "order": order, "text": line.get("text", "")})
        line_hit_rate = line_hits / max(line_total, 1)

        visual = compare_visual_samples(visual_reference_pdf, output_pdf, dpi, extra_page_indices)

        status = "OK"
        errors = []
        if len(out) != expected_pages:
            errors.append(f"page_count={len(out)} expected={expected_pages}")
        if not (0.98 <= ratio <= 1.02):
            errors.append(f"text_char_ratio={ratio:.3f} suggests missing or duplicate layer")
        hit_rate = sum(replacement_hits) / max(len(replacement_hits), 1)
        if replacements and sum(replacement_hits) != len(replacement_hits):
            errors.append(f"corrected replacement search hits={sum(replacement_hits)}/{len(replacement_hits)}")
        if line_hits != line_total:
            errors.append(f"full OCR-line search hits={line_hits}/{line_total}")
        old_found = [x for x in old_hits if x["found"]]
        if any(v["pixel_byte_diff_ratio"] > 0.0005 for v in visual):
            errors.append("visual render differs from source on sampled pages")
        if errors:
            status = "FAILED"
        return {
            "status": status,
            "errors": errors,
            "page_count": len(out),
            "expected_page_count": expected_pages,
            "expected_text_chars_no_ws": expected_chars,
            "extracted_text_chars_no_ws": extracted_chars,
            "text_char_ratio": ratio,
            "replacement_search_hits": sum(replacement_hits),
            "replacement_search_total": len(replacement_hits),
            "replacement_search_hit_rate": hit_rate,
            "replacement_search_misses": replacement_misses,
            "full_line_search_hits": line_hits,
            "full_line_search_total": line_total,
            "full_line_search_hit_rate": line_hit_rate,
            "full_line_search_misses_sample": line_misses,
            "full_line_missing_positions": missing_positions,
            "old_ocr_exact_line_hits": old_found,
            "pdf_text_normalization": "comparison only: PDFium U+0002 hyphenation marker -> ASCII hyphen; CJK compatibility ideographs U+F900-U+FAFF -> NFKC; PDF layer preserves original text",
            "pdfium_hyphen_marker_count": sum(t.count("\x02") for t in extracted_pages),
            "pdf_compat_normalized_char_count": count_pdf_compat_chars(corrected_json),
            "visual_samples": visual,
            "output_sha256": sha256_file(output_pdf),
        }
    finally:
        out.close()


def make_validation_text(apply_report: dict[str, Any], pdf_report: dict[str, Any] | None, pdf_inspection: dict[str, Any] | None) -> str:
    lines = [
        f"NDLOCR Repair Stage 3 validation ({STAGE3_VERSION})",
        "",
        f"Apply status: {apply_report.get('status')}",
        f"Pages: {apply_report.get('source_pages')} -> {apply_report.get('pages_after', '-')}",
        f"OCR lines: {apply_report.get('source_ocr_lines')} -> {apply_report.get('ocr_lines_after', '-')}",
        f"Stage2 candidates: {apply_report.get('stage2_candidates')}",
        f"KEEP: {apply_report.get('actions', {}).get('KEEP', 0)}",
        f"REPLACE: {apply_report.get('actions', {}).get('REPLACE', 0)}",
        f"UNREADABLE: {apply_report.get('actions', {}).get('UNREADABLE', 0)}",
        f"Applied replacements: {apply_report.get('applied_replacements', 0)}",
        f"Original mismatches: {len(apply_report.get('original_text_mismatches', []))}",
        f"Duplicate uids: {len(apply_report.get('duplicate_uids', []))}",
    ]
    for row in apply_report.get("unresolved", []):
        lines.append(f"UNRESOLVED (original OCR retained): p.{row['page']} {row['uid']}")
    if pdf_inspection:
        lines += [
            "",
            "PDF source:",
            f"  path: {pdf_inspection.get('selected_source_pdf')}",
            f"  mode: {pdf_inspection.get('background_mode')}",
        ]
    if pdf_report:
        ratio = pdf_report.get("text_char_ratio")
        ratio_text = f"{float(ratio):.3f}" if isinstance(ratio, (int, float)) else "n/a"
        lines += [
            "",
            f"PDF validation: {pdf_report.get('status')}",
            f"PDF pages: {pdf_report.get('page_count')} / {pdf_report.get('expected_page_count')}",
            f"Text char ratio: {ratio_text}",
            f"Corrected replacement search: {pdf_report.get('replacement_search_hits')}/{pdf_report.get('replacement_search_total')}",
            f"Full OCR-line search: {pdf_report.get('full_line_search_hits')}/{pdf_report.get('full_line_search_total')}",
            f"Old OCR exact-line hits: {len(pdf_report.get('old_ocr_exact_line_hits', []))}",
        ]
        if pdf_report.get("overlay_adjusted_pages"):
            pages = ", ".join(str(page) for page in pdf_report["overlay_adjusted_pages"])
            lines.append(f"Overlapping invisible text separated on pages: {pages}")
        for e in pdf_report.get("errors", []):
            lines.append(f"  ERROR: {e}")
    return "\n".join(lines) + "\n"



def archive_failed_pdf_attempt(output_dir: Path, paths: list[Path]) -> bool:
    """Archive a previous FAILED PDF attempt without deleting or overwriting it."""
    validation = output_dir / "pdf_validation.json"
    existing = [p for p in paths if p.exists()]
    if not existing:
        return False
    if not validation.is_file():
        raise FileExistsError(f"Existing PDF/report outputs are incomplete under: {output_dir}")
    try:
        prior = load_json(validation)
    except Exception as exc:
        raise RuntimeError("Existing pdf_validation.json is unreadable; refusing overwrite") from exc
    if prior.get("status") != "FAILED":
        raise FileExistsError(f"Existing PDF/report outputs are not a failed attempt: {output_dir}")
    history = output_dir / "history"
    history.mkdir(parents=True, exist_ok=True)
    tag = str(prior.get("output_sha256", "failed"))[:12] or "failed"
    for src in existing:
        stem = src.stem
        suffix = src.suffix
        dest = history / f"{stem}.failed-{tag}{suffix}"
        n = 2
        while dest.exists():
            dest = history / f"{stem}.failed-{tag}-{n}{suffix}"
            n += 1
        shutil.move(str(src), str(dest))
    return True

def main() -> int:
    ap = argparse.ArgumentParser(description="Apply Stage 2 v2 corrections and rebuild searchable PDF non-destructively")
    ap.add_argument("inputs", nargs="*", help="corrections_stage2_v2.json or its Stage2_V2 book directory")
    ap.add_argument("--stage2-root", type=Path, default=os.getenv("STAGE2_V2_ROOT"))
    ap.add_argument("--stage3-root", type=Path, default=os.getenv("STAGE3_ROOT"))
    ap.add_argument("--source-json", type=Path)
    ap.add_argument("--source-pdf", type=Path, help="Prefer the image-only original PDF when available")
    ap.add_argument("--output-dir", type=Path)
    ap.add_argument("--mode", choices=["all", "apply", "pdf"], default="all")
    ap.add_argument("--dominant-image-coverage", type=float, default=float(os.getenv("STAGE3_DOMINANT_IMAGE_COVERAGE", "0.90")))
    ap.add_argument("--visual-sample-dpi", type=int, default=int(os.getenv("STAGE3_VISUAL_SAMPLE_DPI", "96")))
    args = ap.parse_args()
    print(f"[Stage3] implementation: {STAGE3_VERSION}")
    print("[Stage3] PDFium hyphen validation normalization: U+0002 -> ASCII hyphen")

    corrections_path = find_corrections_input(args.inputs, args.stage2_root).resolve()
    corrections = load_json(corrections_path)
    book = infer_book_name(corrections_path, corrections)

    source_json_path = resolve_existing_path(
        args.source_json,
        [Path(corrections["source_json"]).expanduser()] if args.source_json is None and corrections.get("source_json") else [],
    )
    if source_json_path is None:
        raise FileNotFoundError("Source NDLOCR JSON not found. Use --source-json.")

    if args.output_dir is None and args.stage3_root is None:
        ap.error("Specify --output-dir or --stage3-root.")
    output_dir = (args.output_dir or (args.stage3_root / book)).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    corrected_json_path = output_dir / f"{book}_corrected.json"
    corrected_txt_path = output_dir / f"{book}_corrected.txt"
    corrected_pdf_path = output_dir / f"{book}_corrected.pdf"
    apply_report_path = output_dir / "apply_report.json"
    pdf_inspection_path = output_dir / "pdf_inspection.json"
    pdf_validation_path = output_dir / "pdf_validation.json"
    apply_validation_text_path = output_dir / "apply_validation_report.txt"
    validation_text_path = output_dir / "validation_report.txt"

    # Never permit source/output aliasing.
    for outp in [corrected_json_path, corrected_txt_path, corrected_pdf_path]:
        if outp.resolve() in {source_json_path.resolve(), corrections_path.resolve()}:
            raise ValueError(f"Output aliases an input: {outp}")

    apply_result: ApplyResult | None = None
    corrected_doc: dict[str, Any]

    if args.mode in {"all", "apply"}:
        apply_result = validate_and_apply(source_json_path, corrections_path)
        # Validation completes before any corrected artifact is published.
        if apply_result.report["status"] != "APPLIED_OK":
            atomic_write_json(apply_report_path, apply_result.report)
            atomic_write_text(apply_validation_text_path, make_validation_text(apply_result.report, None, None))
            print(json.dumps(apply_result.report, ensure_ascii=False, indent=2))
            return 2
        corrected_doc = apply_result.corrected
        corrected_json_bytes = (json.dumps(corrected_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        corrected_txt_bytes = corrected_txt(corrected_doc).encode("utf-8")
        apply_result.report["corrected_json"] = str(corrected_json_path)
        apply_result.report["corrected_txt"] = str(corrected_txt_path)
        apply_result.report["corrected_json_sha256"] = hashlib.sha256(corrected_json_bytes).hexdigest()
        apply_result.report["corrected_txt_sha256"] = hashlib.sha256(corrected_txt_bytes).hexdigest()
        # Publish once.  On a v1.0 PDF-validation retry, verified corrected
        # JSON/TXT may already exist: reuse them byte-for-byte, never overwrite.
        existing_apply = any(p.exists() for p in [apply_report_path, corrected_json_path, corrected_txt_path])
        if existing_apply:
            if not (corrected_json_path.is_file() and corrected_txt_path.is_file() and apply_report_path.is_file()):
                raise RuntimeError("Partial existing Stage 3 apply outputs; refusing automatic overwrite")
            if corrected_json_path.read_bytes() != corrected_json_bytes:
                raise RuntimeError("Existing corrected JSON differs from deterministic Stage 3 result")
            if corrected_txt_path.read_bytes() != corrected_txt_bytes:
                raise RuntimeError("Existing corrected TXT differs from deterministic Stage 3 result")
            disk_report = load_json(apply_report_path)
            if disk_report.get("corrected_json_sha256") and disk_report["corrected_json_sha256"] != sha256_file(corrected_json_path):
                raise RuntimeError("Existing corrected JSON hash differs from apply_report.json")
            if disk_report.get("corrected_txt_sha256") and disk_report["corrected_txt_sha256"] != sha256_file(corrected_txt_path):
                raise RuntimeError("Existing corrected TXT hash differs from apply_report.json")
            apply_result.report = disk_report
            print(f"[OK] corrected JSON (existing verified): {corrected_json_path}")
            print(f"[OK] corrected TXT  (existing verified): {corrected_txt_path}")
        else:
            atomic_write_json(apply_report_path, apply_result.report)
            atomic_write_bytes(corrected_json_path, corrected_json_bytes)
            atomic_write_bytes(corrected_txt_path, corrected_txt_bytes)
            print(f"[OK] corrected JSON: {corrected_json_path}")
            print(f"[OK] corrected TXT : {corrected_txt_path}")
        if args.mode == "apply":
            atomic_write_text(apply_validation_text_path, make_validation_text(apply_result.report, None, None))
            return 0
    else:
        if not corrected_json_path.is_file():
            raise FileNotFoundError(f"Corrected JSON not found for --mode pdf: {corrected_json_path}")
        corrected_doc = load_json(corrected_json_path)
        # Re-run the deterministic Stage 2 -> Stage 3 dry-run and require the on-disk
        # corrected JSON to be exactly the expected result. This also restores the
        # replacement list needed for PDF validation.
        apply_result = validate_and_apply(source_json_path, corrections_path)
        if apply_result.report.get("status") != "APPLIED_OK":
            raise RuntimeError("Stage 3 apply validation no longer passes; refusing PDF rebuild")
        if corrected_doc != apply_result.corrected:
            raise RuntimeError("Existing corrected JSON differs from the deterministic Stage 3 apply result")
        if apply_report_path.is_file():
            disk_report = load_json(apply_report_path)
            if disk_report.get("corrected_json_sha256") and disk_report["corrected_json_sha256"] != sha256_file(corrected_json_path):
                raise RuntimeError("corrected JSON hash differs from apply_report.json")
            apply_result.report = disk_report

    if args.mode in {"all", "pdf"}:
        if corrected_pdf_path.exists():
            raise FileExistsError(f"Refusing to overwrite existing corrected PDF: {corrected_pdf_path}")
        archived = archive_failed_pdf_attempt(
            output_dir,
            [pdf_inspection_path, pdf_validation_path, validation_text_path],
        )
        if archived:
            print(f"[OK] previous FAILED PDF reports archived under: {output_dir / 'history'}")

        selected, selected_info, bg_mode, inspections = choose_pdf_source(
            corrections,
            source_json_path,
            corrected_doc,
            args.source_pdf.resolve() if args.source_pdf else None,
            args.dominant_image_coverage,
        )
        pdf_inspection = {
            "stage": "stage3_pdf_inspection",
            "version": STAGE3_VERSION,
            "selected_source_pdf": str(selected),
            "background_mode": bg_mode,
            "dominant_image_coverage_threshold": args.dominant_image_coverage,
            "pdf_text_normalization": "comparison only: PDFium U+0002 hyphenation marker -> ASCII hyphen; CJK compatibility ideographs U+F900-U+FAFF -> NFKC; PDF layer preserves original text",
            "pdf_compat_normalized_char_count": count_pdf_compat_chars(corrected_doc),
            "candidates": inspections,
        }

        with tempfile.TemporaryDirectory(prefix="ndlocr_stage3_") as td:
            tdir = Path(td)
            background_stats: dict[str, Any] = {}
            if bg_mode == "image_only_original":
                base_pdf = selected
                background_stats = {"method": "reuse_image_only_original"}
            elif bg_mode == "strip_invisible_ocr_text":
                base_pdf = tdir / "clean_image_only.pdf"
                background_stats = reconstruct_by_stripping_invisible_ocr(selected, base_pdf)
                background_stats["method"] = "strip_invisible_BT_ET_text_objects"
            else:
                base_pdf = tdir / "clean_image_only.pdf"
                reconstruct_image_only_from_searchable(selected, selected_info, base_pdf)
                background_stats = {"method": "extract_dominant_page_images"}

            # The base must contain no extractable text before the corrected OCR
            # layer is added.  For a reconstructed base, also verify visual parity
            # against the selected source *before* text insertion. This separates
            # background reconstruction failures from text-layer failures.
            base_check = inspect_pdf(base_pdf, corrected_doc, args.dominant_image_coverage)
            if not base_check.get("is_image_only"):
                raise RuntimeError("Internal safety check failed: Stage 3 base PDF still contains extractable text")
            background_visual = compare_visual_samples(selected, base_pdf, args.visual_sample_dpi)
            pdf_inspection["background_reconstruction"] = background_stats
            pdf_inspection["background_check"] = {
                "is_image_only": bool(base_check.get("is_image_only")),
                "extracted_text_chars": base_check.get("extracted_text_chars"),
                "visual_samples": background_visual,
            }
            atomic_write_json(pdf_inspection_path, pdf_inspection)
            if any(v["pixel_byte_diff_ratio"] > 0.0005 for v in background_visual):
                pdf_report = {
                    "status": "FAILED",
                    "errors": ["background reconstruction differs from source before corrected OCR layer insertion"],
                    "page_count": base_check.get("page_count"),
                    "expected_page_count": base_check.get("expected_page_count"),
                    "background_visual_samples": background_visual,
                    "background_mode": bg_mode,
                }
                atomic_write_json(pdf_validation_path, pdf_report)
                atomic_write_text(validation_text_path, make_validation_text(apply_result.report, pdf_report, pdf_inspection))
                print(json.dumps(pdf_report, ensure_ascii=False, indent=2))
                return 3

            output_tmp = tdir / "corrected.pdf"
            build_corrected_pdf_pypdf(base_pdf, corrected_doc, output_tmp)

            # Validate before publishing final PDF.
            pdf_report = validate_pdf(output_tmp, selected, corrected_doc, apply_result.replacements, args.visual_sample_dpi)
            if (
                pdf_report["full_line_missing_positions"]
                and pdf_report["page_count"] == pdf_report["expected_page_count"]
                and all(sample["pixel_byte_diff_ratio"] <= 0.0005 for sample in pdf_report["visual_samples"])
            ):
                overlay_doc, pages = separate_overlapping_text(corrected_doc, pdf_report["full_line_missing_positions"])
                if pages:
                    adjusted_pages = sorted(page + 1 for page in pages)
                    print(f"[PDF retry] Separating overlapping invisible text on pages {adjusted_pages}")
                    build_corrected_pdf_pypdf(base_pdf, overlay_doc, output_tmp)
                    pdf_report = validate_pdf(
                        output_tmp, selected, corrected_doc, apply_result.replacements,
                        args.visual_sample_dpi, pages,
                    )
                    pdf_report["overlay_adjusted_pages"] = adjusted_pages
            if pdf_report["status"] != "OK":
                atomic_write_json(pdf_validation_path, pdf_report)
                atomic_write_text(validation_text_path, make_validation_text(apply_result.report, pdf_report, pdf_inspection))
                print(json.dumps(pdf_report, ensure_ascii=False, indent=2))
                return 3
            atomic_write_bytes(corrected_pdf_path, output_tmp.read_bytes())
            pdf_report["published_pdf"] = str(corrected_pdf_path)
            pdf_report["published_pdf_sha256"] = sha256_file(corrected_pdf_path)
            atomic_write_json(pdf_validation_path, pdf_report)
            atomic_write_text(validation_text_path, make_validation_text(apply_result.report, pdf_report, pdf_inspection))
            print(f"[OK] corrected PDF : {corrected_pdf_path}")
            print(f"[OK] PDF validation: {pdf_report['replacement_search_hits']}/{pdf_report['replacement_search_total']} replacement lines searchable")
            print(f"[OK] Full text layer : {pdf_report['full_line_search_hits']}/{pdf_report['full_line_search_total']} OCR lines searchable")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise SystemExit(1)
