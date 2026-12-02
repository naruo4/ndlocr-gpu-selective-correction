#!/usr/bin/env python3
"""NDLOCR-Lite repair probe (stage 0).

Reads NDLOCR-Lite JSON, detects suspicious OCR text lines using conservative
heuristics, and optionally crops the corresponding regions from the original
PDF for later VLM review.

This script does NOT modify OCR text or the PDF.
"""
from __future__ import annotations

import argparse
import csv
import html
import io
import json
import re
import shutil
import sys
import unicodedata
from pathlib import Path

# Small, intentionally conservative set. Compatibility ideographs are detected
# separately by Unicode block, so this mainly catches old-form glyphs that often
# appeared in observed NDLOCR mistakes.
RARE_OCR_GLYPHS = set("國圖蠶")
COMMON_MIXED_TOKENS = re.compile(r"^(?:B2B|C2C|O2O|P2P|Web3|IPv[46]|H2O)$", re.I)


def str_true(v) -> bool:
    return str(v).strip().lower() in {"1", "true", "yes", "y"}


def detect_suspicion(text: str, confidence: float | None) -> tuple[float, list[str]]:
    """Return (score, reasons). score >= 2 is a default candidate."""
    score = 0.0
    reasons: list[str] = []

    if confidence is not None:
        if confidence < 0.60:
            score += 3.0
            reasons.append(f"very_low_confidence:{confidence:.3f}")
        elif confidence < 0.75:
            score += 2.0
            reasons.append(f"low_confidence:{confidence:.3f}")
        elif confidence < 0.82:
            score += 1.0
            reasons.append(f"mid_confidence:{confidence:.3f}")

    if "\ufffd" in text:
        score += 4.0
        reasons.append("unicode_replacement_character")

    compat = sorted({ch for ch in text if 0xF900 <= ord(ch) <= 0xFAFF})
    if compat:
        score += 3.0
        reasons.append("cjk_compatibility_character:" + "".join(compat))

    old = sorted(set(text) & RARE_OCR_GLYPHS)
    if old:
        score += 2.0
        reasons.append("rare_old_glyph:" + "".join(old))

    # OCR often turns YouTube into You'Tube. Avoid normal contractions such as What's.
    if re.search(r"[A-Za-z]+['’][A-Z][A-Za-z]+", text):
        score += 2.0
        reasons.append("odd_apostrophe_inside_latin_word")

    # W EB etc. Uppercase-only constraint avoids matching ordinary English phrases.
    if re.search(r"\b[A-Z]\s+[A-Z]{2,}\b", text):
        score += 2.0
        reasons.append("split_uppercase_latin_word")

    # Z0Z0, G00g1c, etc. Some legitimate technical tokens exist, so keep weight modest.
    for tok in re.findall(r"[A-Za-z0-9]+", text):
        if (
            len(tok) >= 4
            and sum(ch.isdigit() for ch in tok) >= 2
            and any(ch.isalpha() for ch in tok)
            and not COMMON_MIXED_TOKENS.fullmatch(tok)
        ):
            score += 1.5
            reasons.append("mixed_latin_digits:" + tok)
            break

    # 生成A-, C-0C etc. Frequently observed OCR confusion around Latin letter + hyphen.
    if re.search(r"[一-龯々ぁ-んァ-ヶー][A-Za-z]-", text):
        score += 2.0
        reasons.append("japanese_plus_letter_hyphen")

    stripped = text.strip()
    if (
        len(stripped) <= 5
        and re.fullmatch(r"[A-Za-z0-9 .:=+\-_/]+", stripped or " ")
        and confidence is not None
        and confidence < 0.90
    ):
        score += 2.0
        reasons.append("short_ascii_low_confidence")

    if re.search(r"[一-龯々ぁ-んァ-ヶー][{}]", text) or re.search(r"[{}][一-龯々ぁ-んァ-ヶー]", text):
        score += 1.5
        reasons.append("ascii_brace_adjacent_to_japanese")

    weird = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in {"Co", "Cs"} or (cat == "Cc" and ch not in "\n\t\r"):
            weird.append(ch)
    if weird:
        score += 4.0
        reasons.append("private_or_control_unicode")

    return score, reasons


def bbox_rect(points):
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def collect_candidates(data: dict, threshold: float) -> list[dict]:
    contents = data.get("contents") or []
    pages_meta = data.get("pages") or []
    out: list[dict] = []

    for page_index, page_lines in enumerate(contents):
        for order, item in enumerate(page_lines):
            text = str(item.get("text", ""))
            conf = item.get("confidence")
            try:
                conf_f = float(conf) if conf is not None else None
            except (TypeError, ValueError):
                conf_f = None
            score, reasons = detect_suspicion(text, conf_f)
            if score < threshold:
                continue

            prev_text = page_lines[order - 1].get("text", "") if order > 0 else ""
            next_text = page_lines[order + 1].get("text", "") if order + 1 < len(page_lines) else ""
            page_meta = pages_meta[page_index] if page_index < len(pages_meta) else {}
            bbox = item.get("boundingBox") or []
            out.append({
                "candidate_id": len(out) + 1,
                "page_index": page_index,
                "page_number": page_index + 1,
                "line_order": order,
                "line_id": item.get("id"),
                "text": text,
                "confidence": conf_f,
                "score": round(score, 3),
                "reasons": reasons,
                "is_vertical": str_true(item.get("isVertical")),
                "bounding_box": bbox,
                "page_image_width": page_meta.get("img_width"),
                "page_image_height": page_meta.get("img_height"),
                "previous_text": prev_text,
                "next_text": next_text,
                "crop_file": None,
            })
    return out


def crop_candidates(pdf_path: Path, candidates: list[dict], data: dict, crop_dir: Path, margin: int) -> None:
    try:
        import pypdfium2 as pdfium
        from pdf_backend import render_page_rgb
    except Exception as e:  # pragma: no cover - runtime environment dependent
        raise RuntimeError(
            "PDF crop requires pypdfium2 and Pillow. Install with: pip install pypdfium2 pillow"
        ) from e

    crop_dir.mkdir(parents=True, exist_ok=True)
    pages_meta = data.get("pages") or []
    render_dpi = int(round(float((data.get("pdfinfo") or {}).get("render_dpi") or 300.0)))
    doc = pdfium.PdfDocument(str(pdf_path))

    by_page: dict[int, list[dict]] = {}
    for c in candidates:
        by_page.setdefault(c["page_index"], []).append(c)

    for page_index, items in sorted(by_page.items()):
        if page_index < 0 or page_index >= len(doc):
            for c in items:
                c.setdefault("warnings", []).append("page_out_of_range")
            continue

        img = render_page_rgb(doc, page_index, render_dpi)

        meta = pages_meta[page_index] if page_index < len(pages_meta) else {}
        src_w = float(meta.get("img_width") or img.width)
        src_h = float(meta.get("img_height") or img.height)
        sx = img.width / src_w if src_w else 1.0
        sy = img.height / src_h if src_h else 1.0

        for c in items:
            pts = c.get("bounding_box") or []
            if len(pts) < 2:
                c.setdefault("warnings", []).append("missing_bbox")
                continue
            x0, y0, x1, y1 = bbox_rect(pts)
            # Context margin is in NDLOCR render pixels, then scaled to current render.
            m_x = margin * (1.35 if c.get("is_vertical") else 1.0)
            m_y = margin * (0.75 if c.get("is_vertical") else 1.0)
            cx0 = max(0, int((x0 - m_x) * sx))
            cy0 = max(0, int((y0 - m_y) * sy))
            cx1 = min(img.width, int((x1 + m_x) * sx + 0.999))
            cy1 = min(img.height, int((y1 + m_y) * sy + 0.999))
            if cx1 <= cx0 or cy1 <= cy0:
                c.setdefault("warnings", []).append("invalid_crop_rect")
                continue

            crop = img.crop((cx0, cy0, cx1, cy1))
            filename = f"c{c['candidate_id']:04d}_p{c['page_number']:04d}_l{int(c['line_id'] or 0):03d}.png"
            crop.save(crop_dir / filename, optimize=True)
            c["crop_file"] = f"crops/{filename}"
            c["rendered_crop_rect"] = [cx0, cy0, cx1, cy1]
            c["rendered_page_size"] = [img.width, img.height]

    doc.close()


def write_outputs(out_dir: Path, source_json: Path, pdf_path: Path | None, data: dict, candidates: list[dict], threshold: float) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

    payload = {
        "stage": "stage0_rule_based_probe",
        "source_json": str(source_json),
        "source_pdf": str(pdf_path) if pdf_path else None,
        "page_count": len(data.get("contents") or []),
        "ocr_line_count": sum(len(p) for p in (data.get("contents") or [])),
        "candidate_count": len(candidates),
        "candidate_page_count": len({c["page_number"] for c in candidates}),
        "threshold": threshold,
        "note": "Rule-based seed only. High-confidence semantic OCR errors can be missed; the next stage should use a text LLM to expand/filter candidates.",
        "candidates": candidates,
    }
    (out_dir / "suspects.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    with (out_dir / "suspects.tsv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["candidate_id", "page", "line_id", "confidence", "score", "vertical", "text", "reasons", "crop"])
        for c in candidates:
            w.writerow([
                c["candidate_id"], c["page_number"], c["line_id"], c["confidence"], c["score"],
                c["is_vertical"], c["text"], ";".join(c["reasons"]), c.get("crop_file") or ""
            ])

    counts = {}
    for c in candidates:
        for r in c["reasons"]:
            key = r.split(":", 1)[0]
            counts[key] = counts.get(key, 0) + 1
    summary_lines = [
        "NDLOCR Repair Probe - Stage 0",
        "",
        f"pages: {payload['page_count']}",
        f"ocr lines: {payload['ocr_line_count']}",
        f"suspects: {payload['candidate_count']}",
        f"pages containing suspects: {payload['candidate_page_count']}",
        f"threshold: {threshold}",
        f"crops generated: {sum(bool(c.get('crop_file')) for c in candidates)}",
        "",
        "reason counts:",
    ]
    summary_lines.extend(f"  {k}: {v}" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    summary_lines += ["", payload["note"], ""]
    (out_dir / "summary.txt").write_text("\n".join(summary_lines), encoding="utf-8")

    rows = []
    for c in candidates:
        crop = c.get("crop_file")
        img_html = f'<img src="{html.escape(crop)}" loading="lazy">' if crop else '<span class="nocrop">no PDF crop</span>'
        context = " / ".join(x for x in [c.get("previous_text", ""), c.get("text", ""), c.get("next_text", "")] if x)
        rows.append(f"""
        <tr>
          <td>{c['candidate_id']}</td><td>{c['page_number']}</td><td>{c['line_id']}</td>
          <td>{'' if c['confidence'] is None else f'{c['confidence']:.3f}'}</td><td>{c['score']:.1f}</td>
          <td class="ocr">{html.escape(c['text'])}<div class="ctx">{html.escape(context)}</div></td>
          <td>{html.escape(', '.join(c['reasons']))}</td><td>{img_html}</td>
        </tr>""")
    html_doc = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><title>NDLOCR Repair Probe</title>
<style>
body{{font-family:sans-serif;margin:20px;background:#fafafa;color:#222}}
table{{border-collapse:collapse;width:100%;background:white}}th,td{{border:1px solid #ddd;padding:6px;vertical-align:top}}
th{{position:sticky;top:0;background:#eee}}img{{max-width:380px;max-height:260px}}.ocr{{min-width:260px}}.ctx{{font-size:.82em;color:#666;margin-top:5px}}.nocrop{{color:#999}}
</style></head><body>
<h1>NDLOCR Repair Probe - Stage 0</h1>
<p>OCR lines: {payload['ocr_line_count']} / suspects: {len(candidates)} / pages: {payload['candidate_page_count']}</p>
<p>これはルールベースの一次候補です。高confidenceの意味的な誤読は次段のテキストLLMで補います。</p>
<table><thead><tr><th>ID</th><th>PDF page</th><th>line</th><th>conf</th><th>score</th><th>OCR + context</th><th>reasons</th><th>crop</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></body></html>"""
    (out_dir / "review.html").write_text(html_doc, encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="Detect suspicious NDLOCR lines and crop corresponding PDF regions.")
    ap.add_argument("--json", required=True, type=Path, help="NDLOCR-Lite JSON")
    ap.add_argument("--pdf", type=Path, help="Original PDF. Optional; without it, no crops are generated.")
    ap.add_argument("--out", required=True, type=Path, help="Output directory")
    ap.add_argument("--threshold", type=float, default=2.0, help="Suspicion score threshold (default 2.0)")
    ap.add_argument("--margin", type=int, default=70, help="Crop context margin in NDLOCR render pixels")
    args = ap.parse_args()

    data = json.loads(args.json.read_text(encoding="utf-8"))
    if not isinstance(data.get("contents"), list):
        raise SystemExit("Invalid NDLOCR JSON: missing contents[]")

    candidates = collect_candidates(data, args.threshold)

    if args.out.exists():
        # Keep the output folder deterministic for drag/drop reruns.
        shutil.rmtree(args.out)
    args.out.mkdir(parents=True, exist_ok=True)

    if args.pdf:
        if not args.pdf.exists():
            raise SystemExit(f"PDF not found: {args.pdf}")
        crop_candidates(args.pdf, candidates, data, args.out / "crops", args.margin)

    write_outputs(args.out, args.json, args.pdf, data, candidates, args.threshold)
    print(f"pages={len(data.get('contents') or [])}")
    print(f"ocr_lines={sum(len(p) for p in (data.get('contents') or []))}")
    print(f"suspects={len(candidates)}")
    print(f"suspect_pages={len({c['page_number'] for c in candidates})}")
    print(f"output={args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
