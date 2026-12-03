#!/usr/bin/env python3
"""Small PDF backend shared by NDLOCR correction stages.

Rendering and text extraction use pypdfium2 (PDFium, permissive license).
PDF structure editing remains in pypdf where Stage 3 needs deterministic stream
manipulation.  This module intentionally contains no legacy AGPL PDF backend dependency.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def _pdfium():
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:  # pragma: no cover - runtime environment dependent
        raise RuntimeError(
            "PDF rendering/text extraction requires pypdfium2. Install with: pip install pypdfium2"
        ) from exc
    return pdfium


def page_count(path: Path | str) -> int:
    pdfium = _pdfium()
    doc = pdfium.PdfDocument(str(path))
    try:
        return len(doc)
    finally:
        doc.close()


def render_page_rgb(doc: Any, page_index: int, dpi: float):
    """Render one PDFium page and return an independent RGB Pillow image."""
    page = doc[page_index]
    bitmap = None
    try:
        scale = max(float(dpi), 36.0) / 72.0
        bitmap = page.render(scale=scale)
        # .copy() detaches the Pillow image from PDFium bitmap memory.
        return bitmap.to_pil().convert("RGB").copy()
    finally:
        if bitmap is not None:
            bitmap.close()
        page.close()


def render_page_rgb_from_path(path: Path | str, page_index: int, dpi: float):
    pdfium = _pdfium()
    doc = pdfium.PdfDocument(str(path))
    try:
        return render_page_rgb(doc, page_index, dpi)
    finally:
        doc.close()


def extract_text_pages(path: Path | str) -> list[str]:
    pdfium = _pdfium()
    doc = pdfium.PdfDocument(str(path))
    out: list[str] = []
    try:
        for i in range(len(doc)):
            page = doc[i]
            textpage = None
            try:
                textpage = page.get_textpage()
                out.append(textpage.get_text_bounded() or "")
            finally:
                if textpage is not None:
                    textpage.close()
                page.close()
        return out
    finally:
        doc.close()


def page_sizes(path: Path | str) -> list[tuple[float, float]]:
    pdfium = _pdfium()
    doc = pdfium.PdfDocument(str(path))
    sizes: list[tuple[float, float]] = []
    try:
        for i in range(len(doc)):
            page = doc[i]
            try:
                w, h = page.get_size()
                sizes.append((float(w), float(h)))
            finally:
                page.close()
        return sizes
    finally:
        doc.close()
