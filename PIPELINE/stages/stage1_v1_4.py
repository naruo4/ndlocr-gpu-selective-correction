#!/usr/bin/env python3
"""NDLOCR Repair Stage 1.

Pipeline:
  1) Read NDLOCR-Lite JSON.
  2) Detect rule-based suspicious OCR lines (Stage 0 compatible heuristics).
  3) Reconstruct page text with physical line breaks removed, then send
     whole-page-aware batches to Qwen3-VL for semantic OCR-corruption screening.
  4) If a batch is over-selected, automatically run one stricter recheck.
  5) Union rule + LLM candidates.
  5) If the original PDF is supplied, generate *context crops* containing the
     target line plus spatially adjacent line/column context.

This stage never modifies the source JSON or PDF and does not attempt to guess
corrected text. It prepares high-recall candidates for the later Vision stage.
"""
from __future__ import annotations

import argparse
import csv
import html
import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from llm_response import redact_api_key

RARE_OCR_GLYPHS = set("國圖蠶")
COMMON_MIXED_TOKENS = re.compile(r"^(?:B2B|C2C|O2O|P2P|Web3|IPv[46]|H2O)$", re.I)

SYSTEM_PROMPT = r"""あなたは日本語書籍のOCR品質検査器です。

このタスクで最も重要なルール:
- 入力の各OCR行は「紙面上の物理的な行・列」です。
- 行末や列末で文章・単語が途中で切れていること自体は完全に正常です。
- 必ず各ページの continuous を主文脈として読んでください。
- continuous は物理的な行切れを取り除いて連結した参考本文です。
- 前後行を連結すれば自然になるものは絶対に候補にしないでください。

原画像で再確認すべき候補:
- 連結後も意味を壊している不自然な漢字・仮名の置換
- Z0Z0 / 生成A- のような英字・数字・記号の明白なOCR混同
- 語の内部に不自然な文字や記号が入り、通常の語として成立しない
- 前後を連結しても明らかに文字が欠落している
- OCR由来と強く疑われる文字化け・読み順崩壊

候補にしないもの:
- 行・列の途中で文や単語が切れているだけ
- ページ末・ページ頭で文章が続いているだけ
- 正常な固有名詞、数字、英単語、専門用語
- 著者独自の表現、口語、古い字体
- 文体上少し不自然に見えるだけ
- 事実確認が必要なだけ
- confidence が低いという理由だけ

Stage 0で低confidence等は別途拾うため、あなたは意味上の「強いOCR破損」に集中してください。
返答は指定されたJSONだけにしてください。
"""


def str_true(v: Any) -> bool:
    return str(v).strip().lower() in {"1", "true", "yes", "y"}


def safe_float(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def detect_suspicion(text: str, confidence: float | None) -> tuple[float, list[str]]:
    """Conservative Stage-0-compatible rules. score >= 2 is a seed candidate."""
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

    if re.search(r"[A-Za-z]+['’][A-Z][A-Za-z]+", text):
        score += 2.0
        reasons.append("odd_apostrophe_inside_latin_word")

    if re.search(r"\b[A-Z]\s+[A-Z]{2,}\b", text):
        score += 2.0
        reasons.append("split_uppercase_latin_word")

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

    weird: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in {"Co", "Cs"} or (cat == "Cc" and ch not in "\n\t\r"):
            weird.append(ch)
    if weird:
        score += 4.0
        reasons.append("private_or_control_unicode")

    return score, reasons


def bbox_rect(points: list[list[float]] | list[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def rect_union(rects: Iterable[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    rs = list(rects)
    return min(r[0] for r in rs), min(r[1] for r in rs), max(r[2] for r in rs), max(r[3] for r in rs)


def overlap_ratio(a0: float, a1: float, b0: float, b1: float) -> float:
    inter = max(0.0, min(a1, b1) - max(a0, b0))
    denom = max(1.0, min(a1 - a0, b1 - b0))
    return inter / denom


def load_lines(data: dict) -> tuple[list[dict], dict[str, dict]]:
    rows: list[dict] = []
    lookup: dict[str, dict] = {}
    contents = data.get("contents") or []
    pages_meta = data.get("pages") or []
    for page_index, page_lines in enumerate(contents):
        page_meta = pages_meta[page_index] if page_index < len(pages_meta) else {}
        for order, item in enumerate(page_lines):
            uid = f"p{page_index + 1:04d}_o{order:04d}"
            conf = safe_float(item.get("confidence"))
            bbox = item.get("boundingBox") or []
            row = {
                "uid": uid,
                "page_index": page_index,
                "page_number": page_index + 1,
                "line_order": order,
                "line_id": item.get("id"),
                "text": str(item.get("text", "")),
                "confidence": conf,
                "is_vertical": str_true(item.get("isVertical")),
                "bounding_box": bbox,
                "page_image_width": page_meta.get("img_width"),
                "page_image_height": page_meta.get("img_height"),
            }
            rows.append(row)
            lookup[uid] = row
    return rows, lookup


def rule_candidates(rows: list[dict], threshold: float) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for row in rows:
        score, reasons = detect_suspicion(row["text"], row["confidence"])
        if score >= threshold:
            out[row["uid"]] = {"score": round(score, 3), "reasons": reasons}
    return out


@dataclass
class LLMConfig:
    base_url: str
    model: str
    api_key: str
    batch_lines: int
    timeout: int
    temperature: float
    max_tokens: int
    retries: int



CACHE_VERSION = "stage1.4-page-context-v1"


class LLMResponseError(ValueError):
    """Malformed/empty completion with diagnostics preserved for troubleshooting."""

    def __init__(self, message: str, *, content: str = "", reasoning_content: str = "", finish_reason: str = "", response: Any = None):
        super().__init__(message)
        self.content = content
        self.reasoning_content = reasoning_content
        self.finish_reason = finish_reason
        self.response = response

    def diagnostic_record(self) -> dict:
        return {
            "finish_reason": self.finish_reason,
            "content": self.content,
            "reasoning_content": self.reasoning_content,
            "response": self.response,
        }


def page_join_text(page_rows: list[dict]) -> str:
    """Create reading-context text with physical line/column breaks removed.

    NDLOCR's list order is preserved. Orientation changes get a light separator
    so a page heading and a body block are not fused into one artificial word.
    """
    if not page_rows:
        return ""
    parts: list[str] = []
    prev_v = None
    for r in page_rows:
        t = str(r.get("text", "")).strip()
        if not t:
            continue
        v = bool(r.get("is_vertical"))
        if parts and prev_v is not None and v != prev_v:
            parts.append(" ｜ ")
        parts.append(t)
        prev_v = v
    return "".join(parts)


def build_page_units(rows: list[dict]) -> list[dict]:
    by_page: dict[int, list[dict]] = {}
    for r in rows:
        by_page.setdefault(int(r["page_index"]), []).append(r)

    units: list[dict] = []
    for page_index in sorted(by_page):
        page_rows = sorted(by_page[page_index], key=lambda x: int(x["line_order"]))
        units.append({
            "page_index": page_index,
            "page_number": page_index + 1,
            "rows": page_rows,
            "continuous": page_join_text(page_rows),
        })
    return units


def pack_page_batches(rows: list[dict], max_lines: int) -> list[list[dict]]:
    """Pack whole pages up to max_lines. A very large single page may exceed it."""
    units = build_page_units(rows)
    batches: list[list[dict]] = []
    cur: list[dict] = []
    count = 0
    for u in units:
        n = len(u["rows"])
        if cur and count + n > max_lines:
            batches.append(cur)
            cur = []
            count = 0
        cur.append(u)
        count += n
    if cur:
        batches.append(cur)
    return batches


class OpenAICompatibleClient:
    """Qwen3-VL Stage-1 client with page-aware context and resumable checkpoints."""

    def __init__(self, cfg: LLMConfig, raw_dir: Path):
        self.cfg = cfg
        self.reasoning_effort = os.getenv("LLM_REASONING_EFFORT", "").strip()
        self.raw_dir = raw_dir
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.model = cfg.model.strip() or self._discover_model()
        if not self.model:
            raise RuntimeError(
                "LLM model is empty and /v1/models returned no model. "
                "Load Qwen3-VL in LM Studio or set LLM_MODEL."
            )

    def _request(self, method: str, url: str, payload: dict | None = None) -> Any:
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self.cfg.timeout) as resp:
            return redact_api_key(json.load(resp), self.cfg.api_key)

    def _discover_model(self) -> str:
        url = self.cfg.base_url.rstrip("/") + "/models"
        try:
            obj = self._request("GET", url)
        except Exception as e:
            detail = redact_api_key(str(e), self.cfg.api_key)
            raise RuntimeError(f"Cannot connect to LLM endpoint: {url}\n{detail}") from None
        models = obj.get("data") if isinstance(obj, dict) else None
        if not models:
            return ""
        ids = [str(m.get("id", "")) for m in models if isinstance(m, dict)]
        for mid in ids:
            if "qwen3-vl" in mid.lower():
                return mid
        return ids[0] if ids else ""

    @staticmethod
    def _extract_json(content: str) -> dict:
        """Extract the first usable JSON object from a model response.

        LM Studio / local models occasionally wrap structured output in a code
        fence or prepend a short sentence even when response_format is supplied.
        Scan for a decodable object rather than relying on one greedy regex.
        """
        content = str(content or "").strip()
        if not content:
            raise ValueError("LLM response did not contain a usable JSON object")

        # Fast path: exact JSON.
        try:
            obj = json.loads(content)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

        # Common markdown wrapper.
        fenced = re.sub(r"^```(?:json)?\s*", "", content, flags=re.I)
        fenced = re.sub(r"\s*```$", "", fenced)
        if fenced != content:
            try:
                obj = json.loads(fenced)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass

        # Robustly scan every opening brace using JSONDecoder.raw_decode. This
        # handles prose before/after JSON and avoids a greedy {.*} capture.
        decoder = json.JSONDecoder()
        for m in re.finditer(r"\{", content):
            try:
                obj, _ = decoder.raw_decode(content[m.start():])
            except Exception:
                continue
            if isinstance(obj, dict):
                return obj

        raise ValueError("LLM response did not contain a usable JSON object")

    @staticmethod
    def _flatten_pages(pages: list[dict]) -> tuple[list[dict], list[dict]]:
        """Return flat rows and compact page payload with batch-local row indexes."""
        flat: list[dict] = []
        compact_pages: list[dict] = []
        for pg in pages:
            lines = []
            for r in pg["rows"]:
                i = len(flat)
                flat.append(r)
                lines.append({
                    "i": i,
                    "c": r["confidence"],
                    "v": r["is_vertical"],
                    "t": r["text"],
                })
            compact_pages.append({
                "p": pg["page_number"],
                "continuous": pg["continuous"],
                "lines": lines,
            })
        return flat, compact_pages

    def _signature(self, pages: list[dict], strict: bool) -> str:
        flat, compact = self._flatten_pages(pages)
        obj = {
            "cache_version": CACHE_VERSION,
            "model": self.model,
            "strict": strict,
            "uids": [r["uid"] for r in flat],
            "pages": compact,
        }
        if self.reasoning_effort:
            obj["reasoning_effort"] = self.reasoning_effort
        raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _call_indexes(
        self,
        batch_no: int,
        pages: list[dict],
        *,
        strict: bool,
        suffix: str = "",
    ) -> tuple[list[int], dict]:
        flat, compact_pages = self._flatten_pages(pages)
        n = len(flat)
        if n == 0:
            return [], {}

        if strict:
            instruction = (
                "前回は候補を拾いすぎています。再審査してください。"
                "各ページのcontinuousを最優先で読み、前後を連結すれば自然な行は必ず除外してください。"
                "文字列そのものに明白なOCR破損がある行だけ残してください。"
                "迷うものは除外してください。"
            )
        else:
            instruction = (
                "各ページのcontinuousを先に読み、その後linesを照合してください。"
                "物理的な行末・列末による途中切れは正常です。"
                "前後を連結して自然なら選ばないでください。"
                "文字列そのものに強いOCR破損がある行だけ選んでください。"
            )

        user_prompt = (
            instruction
            + " 返答sにはバッチ内のi整数だけを入れてください。"
            + suffix
            + "\n"
            + json.dumps({"pages": compact_pages}, ensure_ascii=False, separators=(",", ":"))
        )

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "ocr_suspect_indexes",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "s": {
                                "type": "array",
                                "items": {
                                    "type": "integer",
                                    "minimum": 0,
                                    "maximum": max(0, n - 1),
                                },
                                "uniqueItems": True,
                            }
                        },
                        "required": ["s"],
                        "additionalProperties": False,
                    },
                },
            },
            "temperature": 0,
            "top_p": 0.8,
            "max_tokens": self.cfg.max_tokens,
            "stream": False,
        }

        url = self.cfg.base_url.rstrip("/") + "/chat/completions"
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        obj = self._request("POST", url, payload)
        choice = obj["choices"][0]
        msg = choice["message"]
        content = str(msg.get("content") or "")
        reasoning_content = str(msg.get("reasoning_content") or "")
        finish_reason = str(choice.get("finish_reason") or "")

        # A completion stopped by max_tokens is not a normal malformed-JSON
        # retry case. Local models can enter a repetition loop (for example,
        # repeatedly emitting the same candidate indexes), so sending the same
        # full batch again usually wastes a retry and may fail identically.
        # Surface it explicitly so classify() can split the batch immediately.
        if finish_reason == "length":
            raise LLMResponseError(
                "LLM completion hit max_tokens (finish_reason=length); split recovery required",
                content=content,
                reasoning_content=reasoning_content,
                finish_reason=finish_reason,
                response=obj,
            )

        try:
            parsed = self._extract_json(content)
        except Exception as content_err:
            # Some local backends/models have occasionally placed the final
            # structured answer in reasoning_content despite thinking=False.
            try:
                parsed = self._extract_json(reasoning_content)
            except Exception:
                raise LLMResponseError(
                    str(content_err),
                    content=content,
                    reasoning_content=reasoning_content,
                    finish_reason=finish_reason,
                    response=obj,
                ) from content_err
        indexes = parsed.get("s")
        if not isinstance(indexes, list):
            raise ValueError("JSON field s is not a list")

        good: list[int] = []
        for x in indexes:
            if isinstance(x, bool):
                continue
            try:
                ix = int(x)
            except Exception:
                continue
            if 0 <= ix < n and ix not in good:
                good.append(ix)

        return good, {
            "finish_reason": finish_reason,
            "content": content,
            "reasoning_content": reasoning_content,
            "usage": obj.get("usage", {}),
            "request_uids": [r["uid"] for r in flat],
        }

    def _call_with_overselection_guard(self, batch_no: int, pages: list[dict]) -> tuple[list[str], dict]:
        """Run one semantic classification, including the existing strict recheck."""
        flat, _ = self._flatten_pages(pages)
        idx, meta = self._call_indexes(batch_no, pages, strict=False)

        rechecked = False
        first_count = len(idx)
        if len(flat) >= 20 and first_count >= 8 and first_count / len(flat) >= 0.25:
            rechecked = True
            idx2, meta2 = self._call_indexes(
                batch_no,
                pages,
                strict=True,
                suffix=f" 前回は{first_count}/{len(flat)}行を選びました。明白な破損だけに絞ってください。",
            )
            idx = idx2
            meta["strict_recheck_response"] = meta2

        selected = [flat[ix]["uid"] for ix in idx]
        meta.update({
            "row_count": len(flat),
            "first_pass_count": first_count,
            "strict_recheck": rechecked,
            "selected_indexes": idx,
            "selected_uids": selected,
        })
        return selected, meta

    @staticmethod
    def _split_pages_for_recovery(pages: list[dict]) -> tuple[list[dict], list[dict]] | None:
        """Split a failed request while preserving full-page continuous context."""
        if len(pages) > 1:
            mid = len(pages) // 2
            return pages[:mid], pages[mid:]

        if not pages:
            return None
        pg = pages[0]
        rows = list(pg.get("rows") or [])
        if len(rows) <= 1:
            return None
        mid = len(rows) // 2
        base = {k: v for k, v in pg.items() if k != "rows"}
        left = [{**base, "rows": rows[:mid]}]
        right = [{**base, "rows": rows[mid:]}]
        return left, right

    def _recover_by_split(
        self,
        batch_no: int,
        pages: list[dict],
        *,
        depth: int = 0,
        max_depth: int = 5,
        min_rows: int = 4,
        force_split: bool = False,
    ) -> tuple[list[str], list[dict]]:
        """Recover a malformed completion by retrying smaller independent fragments.

        False negatives are preferable to aborting a 300-page run, so an
        irreducible fragment is skipped after being logged. Stage-0 rule seeds
        remain active for those rows and Stage-2 never edits uncandidate lines.
        """
        flat, _ = self._flatten_pages(pages)
        diagnostics: list[dict] = []

        # Give each fragment one fresh call before splitting further. A fragment
        # is deliberately not subjected to the outer retries again, preventing
        # pathological request explosions. When the parent failed specifically
        # with finish_reason=length, force_split=True skips the same-size retry
        # and immediately tries smaller fragments.
        if not force_split:
            try:
                selected, meta = self._call_with_overselection_guard(batch_no, pages)
                diagnostics.append({
                    "status": "recovered",
                    "depth": depth,
                    "row_count": len(flat),
                    "page_numbers": sorted({int(r["page_number"]) for r in flat}),
                    "selected_count": len(selected),
                    "meta": meta,
                })
                return selected, diagnostics
            except Exception as e:
                length_failure = isinstance(e, LLMResponseError) and e.finish_reason == "length"
                d = {
                    "status": "failed_fragment",
                    "depth": depth,
                    "row_count": len(flat),
                    "page_numbers": sorted({int(r["page_number"]) for r in flat}),
                    "error": redact_api_key(str(e), self.cfg.api_key),
                    "immediate_split": length_failure,
                }
                if isinstance(e, LLMResponseError):
                    d.update(e.diagnostic_record())
                diagnostics.append(d)
                if length_failure:
                    print(
                        f"  LLM fragment hit max_tokens ({len(flat)} rows); immediate split",
                        flush=True,
                    )
        else:
            diagnostics.append({
                "status": "immediate_split",
                "depth": depth,
                "row_count": len(flat),
                "page_numbers": sorted({int(r["page_number"]) for r in flat}),
                "reason": "parent_finish_reason_length",
            })

        if depth >= max_depth or len(flat) <= min_rows:
            diagnostics.append({
                "status": "skipped_fragment",
                "depth": depth,
                "row_count": len(flat),
                "page_numbers": sorted({int(r["page_number"]) for r in flat}),
                "uids": [str(r["uid"]) for r in flat],
            })
            return [], diagnostics

        parts = self._split_pages_for_recovery(pages)
        if parts is None:
            diagnostics.append({
                "status": "skipped_fragment",
                "depth": depth,
                "row_count": len(flat),
                "page_numbers": sorted({int(r["page_number"]) for r in flat}),
                "uids": [str(r["uid"]) for r in flat],
            })
            return [], diagnostics

        selected_all: list[str] = []
        for part in parts:
            selected, diag = self._recover_by_split(
                batch_no,
                part,
                depth=depth + 1,
                max_depth=max_depth,
                min_rows=min_rows,
            )
            diagnostics.extend(diag)
            for uid in selected:
                if uid not in selected_all:
                    selected_all.append(uid)
        return selected_all, diagnostics

    def classify(self, batch_no: int, pages: list[dict]) -> tuple[list[str], str]:
        checkpoint = self.raw_dir / f"batch_{batch_no:04d}.json"
        signature = self._signature(pages, strict=False)
        flat, _ = self._flatten_pages(pages)

        if checkpoint.exists():
            try:
                old = json.loads(checkpoint.read_text(encoding="utf-8"))
                if (
                    old.get("status") == "ok"
                    and old.get("cache_version") == CACHE_VERSION
                    and old.get("signature") == signature
                    and old.get("model") == self.model
                    and isinstance(old.get("selected_uids"), list)
                ):
                    return [str(x) for x in old["selected_uids"]], "RESUMED"
            except Exception:
                pass

        last_err: Exception | None = None
        immediate_split = False
        for attempt in range(1, self.cfg.retries + 2):
            try:
                selected, meta = self._call_with_overselection_guard(batch_no, pages)
                record = {
                    "status": "ok",
                    "cache_version": CACHE_VERSION,
                    "signature": signature,
                    "batch": batch_no,
                    "attempt": attempt,
                    "model": self.model,
                    "page_numbers": [p["page_number"] for p in pages],
                    **meta,
                }
                checkpoint.write_text(
                    json.dumps(record, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                return selected, "OK"

            except Exception as e:
                last_err = e
                fail = self.raw_dir / f"batch_{batch_no:04d}_failed_attempt{attempt}.json"
                failure_record = {
                    "status": "failed",
                    "cache_version": CACHE_VERSION,
                    "batch": batch_no,
                    "attempt": attempt,
                    "error": redact_api_key(str(e), self.cfg.api_key),
                }
                if isinstance(e, LLMResponseError):
                    failure_record.update(e.diagnostic_record())
                try:
                    fail.write_text(
                        json.dumps(failure_record, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
                if isinstance(e, LLMResponseError) and e.finish_reason == "length":
                    immediate_split = True
                    print(
                        f"  LLM batch {batch_no} hit max_tokens; immediate split recovery",
                        flush=True,
                    )
                    break
                if attempt <= self.cfg.retries:
                    time.sleep(min(0.5 * attempt, 1.0))

        if isinstance(last_err, (urllib.error.URLError, TimeoutError, ConnectionError)):
            raise RuntimeError(
                f"Stage 1 API failure in batch {batch_no}: {type(last_err).__name__}. "
                "Check the API and retry. Completed batch checkpoints are retained."
            ) from None

        # A single malformed local-LLM completion should not discard hours of
        # completed work. Retry the failed batch in smaller fragments. Whole-page
        # continuous text is retained even when a page's rows are subdivided.
        selected, recovery = self._recover_by_split(
            batch_no,
            pages,
            force_split=immediate_split,
        )
        skipped = [d for d in recovery if d.get("status") == "skipped_fragment"]
        recovery_file = self.raw_dir / f"batch_{batch_no:04d}_recovery.json"
        try:
            recovery_file.write_text(
                json.dumps(
                    {
                        "status": "recovered_with_split" if not skipped else "degraded",
                        "cache_version": CACHE_VERSION,
                        "batch": batch_no,
                        "original_error": redact_api_key(str(last_err), self.cfg.api_key),
                        "immediate_split": immediate_split,
                        "selected_uids": selected,
                        "skipped_fragments": len(skipped),
                        "diagnostics": recovery,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

        # Cache complete split recovery. Degraded recovery is intentionally not
        # cached as OK so a later rerun can retry the skipped fragment.
        if not skipped:
            record = {
                "status": "ok",
                "cache_version": CACHE_VERSION,
                "signature": signature,
                "batch": batch_no,
                "attempt": "split_recovery",
                "model": self.model,
                "page_numbers": [p["page_number"] for p in pages],
                "row_count": len(flat),
                "selected_uids": selected,
                "recovered_by_split": True,
                "immediate_split": immediate_split,
                "recovery_file": recovery_file.name,
            }
            checkpoint.write_text(
                json.dumps(record, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return selected, "RECOVERED_SPLIT"

        return selected, f"DEGRADED_SKIPPED:{len(skipped)}"


def run_llm_scan(
    rows: list[dict],
    client: OpenAICompatibleClient,
    batch_lines: int,
    overlap: int = 0,
) -> tuple[dict[str, dict], list[str]]:
    del overlap  # v1.4 packs whole pages instead of overlapping raw line windows.
    out: dict[str, dict] = {}
    warnings: list[str] = []
    batches = pack_page_batches(rows, batch_lines)
    total_batches = len(batches)
    valid_uids = {r["uid"] for r in rows}

    for batch_no, pages in enumerate(batches, 1):
        flat = [r for pg in pages for r in pg["rows"]]
        pnums = [pg["page_number"] for pg in pages]
        pdesc = str(pnums[0]) if len(pnums) == 1 else f"{pnums[0]}-{pnums[-1]}"
        print(
            f"LLM batch {batch_no}/{total_batches}  pages {pdesc} / rows {len(flat)}",
            flush=True,
        )
        suspects, status = client.classify(batch_no, pages)
        batch_uids = {r["uid"] for r in flat}
        if status == "RESUMED":
            print("  resumed from checkpoint", flush=True)
        elif status == "RECOVERED_SPLIT":
            print("  recovered malformed LLM response by split retry", flush=True)
            warnings.append(f"llm_batch_recovered_by_split:{batch_no}")
        elif status.startswith("DEGRADED_SKIPPED:"):
            skipped = status.split(":", 1)[1]
            raise RuntimeError(
                f"Stage 1 batch {batch_no} remains incomplete ({skipped} fragment(s)). "
                "Check the API and retry. Completed batch checkpoints are retained."
            )
        for uid in suspects:
            uid = str(uid)
            if uid not in valid_uids or uid not in batch_uids:
                warnings.append(f"ignored_invalid_uid:{uid}:batch{batch_no}")
                continue
            out[uid] = {
                "severity": "medium",
                "reason": "page_context_semantic_ocr_anomaly",
                "batch": batch_no,
            }
    return out, warnings


def choose_spatial_context(page_rows: list[dict], target: dict) -> list[dict]:
    """Return target + nearest same-orientation neighbors on both sides.

    Vertical text: nearest column on the right and left with y-overlap.
    Horizontal text: nearest line above and below with x-overlap.
    This is geometric rather than list-order based, preventing unrelated headers
    from creating huge crops on mixed-layout pages.
    """
    pts = target.get("bounding_box") or []
    if len(pts) < 2:
        return [target]
    tx0, ty0, tx1, ty1 = bbox_rect(pts)
    tcx, tcy = (tx0 + tx1) / 2, (ty0 + ty1) / 2
    vertical = bool(target.get("is_vertical"))
    src_w = float(target.get("page_image_width") or 1200)
    src_h = float(target.get("page_image_height") or 1700)

    neg: list[tuple[float, dict]] = []
    pos: list[tuple[float, dict]] = []
    for r in page_rows:
        if r["uid"] == target["uid"] or bool(r.get("is_vertical")) != vertical:
            continue
        b = r.get("bounding_box") or []
        if len(b) < 2:
            continue
        x0, y0, x1, y1 = bbox_rect(b)
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        if vertical:
            if overlap_ratio(ty0, ty1, y0, y1) < 0.18:
                continue
            delta = cx - tcx
            if abs(delta) > src_w * 0.24:
                continue
        else:
            if overlap_ratio(tx0, tx1, x0, x1) < 0.18:
                continue
            delta = cy - tcy
            if abs(delta) > src_h * 0.16:
                continue
        if delta < 0:
            neg.append((abs(delta), r))
        elif delta > 0:
            pos.append((abs(delta), r))

    chosen = [target]
    if neg:
        chosen.append(min(neg, key=lambda x: x[0])[1])
    if pos:
        chosen.append(min(pos, key=lambda x: x[0])[1])
    return chosen


def crop_contexts(pdf_path: Path, candidates: list[dict], rows: list[dict], data: dict, crop_dir: Path, margin: int) -> None:
    try:
        import pypdfium2 as pdfium
        from pdf_backend import render_page_rgb
    except Exception as e:
        raise RuntimeError("PDF crop requires pypdfium2 and Pillow: pip install pypdfium2 pillow") from e

    crop_dir.mkdir(parents=True, exist_ok=True)
    pages_meta = data.get("pages") or []
    render_dpi = int(round(float((data.get("pdfinfo") or {}).get("render_dpi") or 300.0)))
    doc = pdfium.PdfDocument(str(pdf_path))

    rows_by_page: dict[int, list[dict]] = {}
    for r in rows:
        rows_by_page.setdefault(r["page_index"], []).append(r)
    cand_by_page: dict[int, list[dict]] = {}
    for c in candidates:
        cand_by_page.setdefault(c["page_index"], []).append(c)

    for page_index, items in sorted(cand_by_page.items()):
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
            context_rows = choose_spatial_context(rows_by_page.get(page_index, []), c)
            rects = []
            for r in context_rows:
                b = r.get("bounding_box") or []
                if len(b) >= 2:
                    rects.append(bbox_rect(b))
            if not rects:
                c.setdefault("warnings", []).append("missing_bbox")
                continue
            x0, y0, x1, y1 = rect_union(rects)
            # Small outer breathing room; the neighboring line/column itself supplies context.
            m = float(margin)
            cx0 = max(0, int((x0 - m) * sx))
            cy0 = max(0, int((y0 - m) * sy))
            cx1 = min(img.width, int((x1 + m) * sx + 0.999))
            cy1 = min(img.height, int((y1 + m) * sy + 0.999))
            if cx1 <= cx0 or cy1 <= cy0:
                c.setdefault("warnings", []).append("invalid_crop_rect")
                continue
            crop = img.crop((cx0, cy0, cx1, cy1))
            filename = f"c{c['candidate_id']:04d}_p{c['page_number']:04d}_l{int(c['line_id'] or 0):03d}.png"
            crop.save(crop_dir / filename, compress_level=1)
            c["crop_file"] = f"context_crops/{filename}"
            c["context_uids"] = [r["uid"] for r in context_rows]
            c["context_texts"] = [r["text"] for r in context_rows]
            c["rendered_crop_rect"] = [cx0, cy0, cx1, cy1]
            c["rendered_page_size"] = [img.width, img.height]

    doc.close()


def build_candidates(rows: list[dict], rules: dict[str, dict], llm: dict[str, dict]) -> list[dict]:
    out: list[dict] = []
    for r in rows:
        uid = r["uid"]
        if uid not in rules and uid not in llm:
            continue
        c = dict(r)
        c["candidate_id"] = len(out) + 1
        c["origins"] = []
        c["rule_score"] = None
        c["rule_reasons"] = []
        c["llm_severity"] = None
        c["llm_reason"] = None
        if uid in rules:
            c["origins"].append("rule")
            c["rule_score"] = rules[uid]["score"]
            c["rule_reasons"] = rules[uid]["reasons"]
        if uid in llm:
            c["origins"].append("llm")
            c["llm_severity"] = llm[uid]["severity"]
            c["llm_reason"] = llm[uid]["reason"]
        c["crop_file"] = None
        out.append(c)
    return out


def write_outputs(out_dir: Path, source_json: Path, pdf_path: Path | None, data: dict, rows: list[dict], candidates: list[dict], rules: dict, llm: dict, model: str, warnings: list[str]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "stage": "stage1_4_page_context_llm",
        "source_json": str(source_json),
        "source_pdf": str(pdf_path) if pdf_path else None,
        "model": model,
        "page_count": len(data.get("contents") or []),
        "ocr_line_count": len(rows),
        "rule_candidate_count": len(rules),
        "llm_candidate_count": len(llm),
        "merged_candidate_count": len(candidates),
        "candidate_page_count": len({c["page_number"] for c in candidates}),
        "warnings": warnings,
        "note": "Candidate preparation only. No OCR text or PDF content was modified. Corrections must be decided by a later image-verification stage.",
        "candidates": candidates,
    }
    (out_dir / "suspects_stage1.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    with (out_dir / "suspects_stage1.tsv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["candidate_id", "uid", "page", "line_id", "confidence", "vertical", "origins", "text", "rule_score", "rule_reasons", "llm_severity", "llm_reason", "crop"])
        for c in candidates:
            w.writerow([
                c["candidate_id"], c["uid"], c["page_number"], c["line_id"], c["confidence"], c["is_vertical"],
                "+".join(c["origins"]), c["text"], c["rule_score"], ";".join(c["rule_reasons"]),
                c["llm_severity"] or "", c["llm_reason"] or "", c.get("crop_file") or "",
            ])

    both = sum(set(c["origins"]) == {"rule", "llm"} for c in candidates)
    llm_only = sum(c["origins"] == ["llm"] for c in candidates)
    rule_only = sum(c["origins"] == ["rule"] for c in candidates)
    summary = [
        "NDLOCR Repair - Stage 1.4",
        "",
        f"model: {model}",
        f"pages: {payload['page_count']}",
        f"ocr lines: {len(rows)}",
        f"rule candidates: {len(rules)}",
        f"LLM candidates: {len(llm)}",
        f"merged candidates: {len(candidates)}",
        f"candidate pages: {payload['candidate_page_count']}",
        f"rule only: {rule_only}",
        f"LLM only: {llm_only}",
        f"both: {both}",
        f"context crops generated: {sum(bool(c.get('crop_file')) for c in candidates)}",
        "",
        payload["note"],
    ]
    if warnings:
        summary += ["", "warnings:"] + [f"  {w}" for w in warnings[:100]]
    (out_dir / "summary.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")

    trs = []
    for c in candidates:
        crop = c.get("crop_file")
        img = f'<img src="{html.escape(crop)}" loading="lazy">' if crop else '<span class="nocrop">no crop</span>'
        origin = "+".join(c["origins"])
        rr = ", ".join(c["rule_reasons"])
        lr = c.get("llm_reason") or ""
        ctx = " / ".join(c.get("context_texts") or [])
        trs.append(f"""
<tr>
<td>{c['candidate_id']}</td><td>{html.escape(c['uid'])}</td><td>{c['page_number']}</td><td>{c['line_id']}</td>
<td>{'' if c['confidence'] is None else f'{c['confidence']:.3f}'}</td><td>{html.escape(origin)}</td>
<td class="ocr">{html.escape(c['text'])}<div class="ctx">{html.escape(ctx)}</div></td>
<td><b>rule</b>: {html.escape(rr)}<br><b>LLM</b> [{html.escape(str(c.get('llm_severity') or ''))}]: {html.escape(lr)}</td>
<td>{img}</td>
</tr>""")
    html_doc = f"""<!doctype html><html lang="ja"><head><meta charset="utf-8"><title>NDLOCR Repair Stage 1.4</title>
<style>body{{font-family:sans-serif;margin:20px;background:#fafafa;color:#222}}table{{border-collapse:collapse;width:100%;background:white}}th,td{{border:1px solid #ddd;padding:6px;vertical-align:top}}th{{position:sticky;top:0;background:#eee}}img{{max-width:520px;max-height:360px}}.ocr{{min-width:280px}}.ctx{{font-size:.82em;color:#666;margin-top:5px}}.nocrop{{color:#999}}</style></head>
<body><h1>NDLOCR Repair - Stage 1.4</h1>
<p>model: {html.escape(model)} / OCR lines: {len(rows)} / rule: {len(rules)} / LLM: {len(llm)} / merged: {len(candidates)}</p>
<p>cropは対象行だけでなく、同方向の隣接行・隣接列を含むcontext cropです。この段階では修正はしていません。</p>
<table><thead><tr><th>ID</th><th>uid</th><th>page</th><th>line</th><th>conf</th><th>source</th><th>OCR</th><th>reasons</th><th>context crop</th></tr></thead><tbody>{''.join(trs)}</tbody></table></body></html>"""
    (out_dir / "review_stage1.html").write_text(html_doc, encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="NDLOCR Stage 1.4: page-aware Qwen3-VL anomaly screening + context crops")
    ap.add_argument("--json", required=True, type=Path)
    ap.add_argument("--pdf", type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--base-url", default=os.getenv("LLM_BASE_URL", "http://127.0.0.1:1234/v1"))
    ap.add_argument("--model", default=os.getenv("LLM_MODEL", ""))
    ap.add_argument("--api-key", default=os.getenv("LLM_API_KEY", "lm-studio"))
    ap.add_argument("--batch-lines", type=int, default=int(os.getenv("LLM_BATCH_LINES", "70")))
    ap.add_argument("--timeout", type=int, default=int(os.getenv("LLM_TIMEOUT", "240")))
    ap.add_argument("--temperature", type=float, default=float(os.getenv("LLM_TEMPERATURE", "0")))
    ap.add_argument("--max-tokens", type=int, default=int(os.getenv("LLM_MAX_TOKENS", "512")))
    ap.add_argument("--batch-overlap", type=int, default=int(os.getenv("LLM_BATCH_OVERLAP", "0")))
    ap.add_argument("--retries", type=int, default=int(os.getenv("LLM_RETRIES", "1")))
    ap.add_argument("--rule-threshold", type=float, default=float(os.getenv("RULE_THRESHOLD", "2.0")))
    ap.add_argument("--crop-margin", type=int, default=int(os.getenv("CONTEXT_CROP_MARGIN", "35")))
    args = ap.parse_args()

    if args.batch_lines < 5:
        raise SystemExit("--batch-lines must be >= 5")
    data = json.loads(args.json.read_text(encoding="utf-8"))
    if not isinstance(data.get("contents"), list):
        raise SystemExit("Invalid NDLOCR JSON: missing contents[]")
    rows, _ = load_lines(data)
    rules = rule_candidates(rows, args.rule_threshold)

    args.out.mkdir(parents=True, exist_ok=True)

    # Preserve llm_raw checkpoints for resume. Clear only derived artifacts that
    # will be regenerated after the LLM scan.
    for name in ("suspects_stage1.json", "suspects_stage1.tsv", "summary.txt", "review_stage1.html"):
        q = args.out / name
        if q.exists():
            q.unlink()
    crop_dir = args.out / "context_crops"
    if crop_dir.exists():
        shutil.rmtree(crop_dir)

    cfg = LLMConfig(
        base_url=args.base_url,
        model=args.model,
        api_key=args.api_key,
        batch_lines=args.batch_lines,
        timeout=args.timeout,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        retries=args.retries,
    )
    cache_dir = os.getenv("NDLOCR_STAGE1_CACHE_DIR")
    client = OpenAICompatibleClient(cfg, Path(cache_dir) if cache_dir else args.out / "llm_raw")
    print(f"LLM endpoint: {args.base_url}")
    print(f"LLM model: {client.model}")
    print(f"OCR lines: {len(rows)} / rule seeds: {len(rules)}")
    llm, warnings = run_llm_scan(rows, client, args.batch_lines, args.batch_overlap)
    candidates = build_candidates(rows, rules, llm)

    if args.pdf:
        if not args.pdf.exists():
            raise SystemExit(f"PDF not found: {args.pdf}")
        crop_contexts(args.pdf, candidates, rows, data, args.out / "context_crops", args.crop_margin)

    write_outputs(args.out, args.json, args.pdf, data, rows, candidates, rules, llm, client.model, warnings)
    print("---")
    print(f"rule_candidates={len(rules)}")
    print(f"llm_candidates={len(llm)}")
    print(f"merged_candidates={len(candidates)}")
    print(f"candidate_pages={len({c['page_number'] for c in candidates})}")
    print(f"output={args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
