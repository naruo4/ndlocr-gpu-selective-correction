#!/usr/bin/env python3
"""
NDLOCR Repair Stage 2 v2.0
===========================

Stage 1.4 candidates are verified one-by-one with Qwen3-VL.

Key design change from v1:
  - NO contact sheets.
  - One candidate = one Vision request.
  - Image 1 TARGET: exact OCR bbox, tiny padding, enlarged.
  - Image 2 CONTEXT: Stage 1 context crop with target bbox marked.
  - The model only transcribes TARGET. It does not decide KEEP/REPLACE.
  - Python compares transcription with original OCR.

Actions:
  KEEP       : transcription matches original (whitespace differences ignored)
  REPLACE    : image clearly transcribes to a different string
  UNREADABLE : model/image is ambiguous or verification disagrees
  UNRESOLVED : no usable response after recovery; retain original OCR

Safety:
  Source NDLOCR JSON/TXT/PDF are never modified in Stage 2.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import html
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import time
import unicodedata
import urllib.request
from typing import Any

from llm_response import redact_api_key

VERSION = "stage2-v2.0"
UNREADABLE_TOKEN = "<<UNREADABLE>>"
ACTIONS = ("KEEP", "REPLACE", "UNREADABLE", "UNRESOLVED")

SYSTEM_PROMPT = f"""あなたは日本語書籍のOCR画像転記器です。

画像は2枚です。
1枚目 TARGET: 転記対象そのものだけを大きく切り出した画像。
2枚目 CONTEXT: 前後の文脈。枠で囲まれた部分がTARGETに対応します。

仕事は「TARGET画像に実際に書かれている文字列を、そのまま転記する」ことだけです。

厳守:
- 正解はTARGET画像です。CONTEXTは字形確認の補助にしか使いません。
- CONTEXT内の隣の行・列の文章を答えてはいけません。
- 一般知識や意味から文字を補ってはいけません。
- 誤字に見えても画像どおり転記してください。
- 旧字体・異体字・英数字・記号・句読点・括弧を勝手に正規化しないでください。
- 数字、人名、会社名、英字は特に推測禁止です。
- TARGETが途中で切れた行・列なら、画像に見えている範囲だけ転記してください。
- 判読できない文字が1文字でもあり、確実な転記ができない場合は unreadable=true。
- unreadable=true の text は空文字。
- 説明・理由・校正は不要です。
"""


def safe_float(v: Any) -> float | None:
    try:
        return float(v)
    except Exception:
        return None


def bbox_rect(points: list) -> tuple[float, float, float, float]:
    xs, ys = [], []
    for p in points or []:
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            try:
                xs.append(float(p[0]))
                ys.append(float(p[1]))
            except Exception:
                pass
    if not xs:
        return 0.0, 0.0, 0.0, 0.0
    return min(xs), min(ys), max(xs), max(ys)


def load_stage1(path: Path) -> dict:
    obj = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(obj, dict) or not isinstance(obj.get("candidates"), list):
        raise ValueError(f"Not a Stage 1 suspects JSON: {path}")
    return obj


def normalize_for_compare(s: str) -> str:
    # Comparison only. The replacement text itself is never normalized.
    s = unicodedata.normalize("NFC", str(s))
    s = s.replace("\u3000", " ")
    return re.sub(r"\s+", "", s)


def visible_len(s: str) -> int:
    return len(normalize_for_compare(s))


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def discover_model(base_url: str, api_key: str) -> str:
    url = base_url.rstrip("/") + "/models"
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        obj = json.loads(resp.read().decode("utf-8"))
    ids = [str(x.get("id", "")) for x in obj.get("data", []) if isinstance(x, dict)]
    for mid in ids:
        if "qwen3-vl" in mid.lower():
            return mid
    return ids[0] if ids else ""


def http_json(method: str, url: str, payload: dict | None, api_key: str, timeout: int) -> dict:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return redact_api_key(json.load(resp), api_key)


def image_data_url(path: Path) -> str:
    mime = "image/jpeg" if path.suffix.lower() in {".jpg", ".jpeg"} else "image/png"
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def target_local_rect(cand: dict, image_size: tuple[int, int]) -> tuple[int, int, int, int] | None:
    target = bbox_rect(cand.get("bounding_box") or [])
    rendered_page = cand.get("rendered_page_size") or []
    rendered_crop = cand.get("rendered_crop_rect") or []
    src_w = safe_float(cand.get("page_image_width"))
    src_h = safe_float(cand.get("page_image_height"))

    if not (
        len(rendered_page) >= 2
        and len(rendered_crop) >= 4
        and src_w and src_h and src_w > 0 and src_h > 0
    ):
        return None

    page_w, page_h = float(rendered_page[0]), float(rendered_page[1])
    sx, sy = page_w / src_w, page_h / src_h
    x0, y0, x1, y1 = target
    px0, py0, px1, py1 = x0 * sx, y0 * sy, x1 * sx, y1 * sy
    cx0, cy0, _, _ = map(float, rendered_crop[:4])

    ix0 = int(round(px0 - cx0))
    iy0 = int(round(py0 - cy0))
    ix1 = int(round(px1 - cx0))
    iy1 = int(round(py1 - cy0))

    w, h = image_size
    ix0, iy0 = max(0, ix0), max(0, iy0)
    ix1, iy1 = min(w, ix1), min(h, iy1)
    if ix1 - ix0 < 2 or iy1 - iy0 < 2:
        return None
    return ix0, iy0, ix1, iy1


def prepare_images(stage1_dir: Path, cand: dict, out_dir: Path) -> tuple[Path | None, Path | None, str]:
    from PIL import Image, ImageDraw

    crop_rel = cand.get("crop_file")
    if not crop_rel:
        return None, None, "missing_crop_file"
    src = stage1_dir / str(crop_rel)
    if not src.exists():
        return None, None, f"missing_crop:{src}"

    img = Image.open(src).convert("RGB")
    rect = target_local_rect(cand, img.size)
    if rect is None:
        return None, None, "target_bbox_mapping_failed"

    x0, y0, x1, y1 = rect
    bw, bh = x1 - x0, y1 - y0

    # TARGET: tiny padding only. Do not include neighboring text unless bbox
    # touches it already. Padding is capped to avoid pulling in adjacent columns.
    pad_x = max(4, min(18, round(bw * 0.06)))
    pad_y = max(4, min(18, round(bh * 0.035)))
    tx0 = max(0, x0 - pad_x)
    ty0 = max(0, y0 - pad_y)
    tx1 = min(img.width, x1 + pad_x)
    ty1 = min(img.height, y1 + pad_y)

    target = img.crop((tx0, ty0, tx1, ty1))

    # Enlarge to a useful Vision size without creating an enormous image.
    longest = max(target.width, target.height)
    if longest < 1400:
        scale = min(4.0, 1400 / max(1, longest))
        target = target.resize(
            (max(1, round(target.width * scale)), max(1, round(target.height * scale))),
            Image.Resampling.LANCZOS,
        )

    target_dir = out_dir / "target_images"
    context_dir = out_dir / "context_images"
    target_dir.mkdir(parents=True, exist_ok=True)
    context_dir.mkdir(parents=True, exist_ok=True)

    cid = int(cand.get("candidate_id", 0))
    uid = str(cand.get("uid", "unknown"))
    target_path = target_dir / f"c{cid:04d}_{uid}_target.jpg"
    context_path = context_dir / f"c{cid:04d}_{uid}_context.jpg"

    target.save(target_path, format="JPEG", quality=96, subsampling=0)

    # CONTEXT: mark exact target with a high-contrast rectangle.
    context = img.copy()
    d = ImageDraw.Draw(context)
    width = max(4, min(10, round(min(context.width, context.height) / 100)))
    d.rectangle((x0, y0, x1, y1), outline=(0, 0, 0), width=width + 3)
    if x0 + 2 < x1 and y0 + 2 < y1:
        d.rectangle((x0 + 2, y0 + 2, x1 - 2, y1 - 2), outline=(255, 255, 255), width=max(2, width // 2))
    context.save(context_path, format="JPEG", quality=92, subsampling=0)

    return target_path, context_path, ""


class TranscriptionResponseError(RuntimeError):
    """The API replied but did not provide a usable transcription."""


class TranscriptionTruncated(TranscriptionResponseError):
    """The response ended at its token limit."""


class VisionTranscriber:
    def __init__(self, base_url: str, model: str, api_key: str, timeout: int, max_tokens: int, retries: int):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.reasoning_effort = os.getenv("LLM_REASONING_EFFORT", "").strip()
        self.retries = retries
        self.model = model.strip() or discover_model(self.base_url, api_key)
        if not self.model:
            raise RuntimeError("No model found. Load Qwen3-VL in LM Studio or set LLM_MODEL.")

    @staticmethod
    def _parse_response(content: str) -> tuple[str, bool]:
        s = content.strip()
        # Strict JSON first.
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                unreadable = obj.get("unreadable")
                text = obj.get("text")
                if unreadable is True:
                    return "", True
                if unreadable is False and isinstance(text, str) and text.strip():
                    return text, False
        except Exception:
            pass

        # Recover fields from malformed JSON.
        um = re.search(r'"unreadable"\s*:\s*(true|false)', s, flags=re.I)
        tm = re.search(r'"text"\s*:\s*"((?:\\.|[^"\\])*)"', s, flags=re.S)
        if um:
            u = um.group(1).lower() == "true"
            if u:
                return "", True
            if tm:
                try:
                    t = json.loads('"' + tm.group(1) + '"')
                except Exception:
                    t = ""
                if t.strip():
                    return t, False

        # Last conservative fallback: exact sentinel.
        if s == UNREADABLE_TOKEN:
            return "", True

        raise ValueError("Could not parse transcription response")

    def _payload(self, cand: dict, target_path: Path, context_path: Path | None, target_only: bool) -> dict:
        meta = {
            "uid": cand.get("uid"),
            "original_ocr": cand.get("text"),
            "vertical": bool(cand.get("is_vertical")),
        }
        instruction = (
            "TARGET画像に見えている文字だけを忠実に転記してください。"
            "original_ocrは比較参考であり、正解としてコピーしてはいけません。"
            "確実に読めない場合は unreadable=true にしてください。\n"
            + json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
        )

        content = [
            {"type": "text", "text": instruction},
            {"type": "image_url", "image_url": {"url": image_data_url(target_path)}},
        ]
        if not target_only and context_path is not None:
            content.append({"type": "image_url", "image_url": {"url": image_data_url(context_path)}})

        return {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "TARGET画像は1枚です。対象行の文字だけを見たまま転記してください。"
                        "画像にない文字は補わず、判読できなければ unreadable=true、"
                        "text は空文字にしてください。説明は不要です。"
                        if target_only else SYSTEM_PROMPT
                    ),
                },
                {"role": "user", "content": content},
            ],
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "ocr_target_transcription",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "unreadable": {"type": "boolean"},
                        },
                        "required": ["text", "unreadable"],
                        "additionalProperties": False,
                    },
                },
            },
            "temperature": 0,
            "top_p": 0.8,
            "max_tokens": self.max_tokens,
            "stream": False,
        }

    def transcribe_once(
        self, cand: dict, target_path: Path, context_path: Path | None, target_only: bool,
        *, max_tokens: int | None = None,
    ) -> tuple[str, bool, dict]:
        payload = self._payload(cand, target_path, context_path, target_only)
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        url = self.base_url + "/chat/completions"
        last_err = None

        for attempt in range(1, self.retries + 2):
            try:
                obj = http_json("POST", url, payload, self.api_key, self.timeout)
                choice = obj["choices"][0]
                msg = choice["message"]
                if choice.get("finish_reason") == "length":
                    # Repeating the same request does not remove its token limit.
                    last_err = TranscriptionTruncated("output reached max_tokens")
                    break
                content = msg.get("content")
                if not isinstance(content, str):
                    raise ValueError("missing text content")
                text, unreadable = self._parse_response(content)
                return text, unreadable, {
                    "attempt": attempt,
                    "target_only": target_only,
                    "finish_reason": choice.get("finish_reason"),
                    "usage": obj.get("usage", {}),
                    "max_tokens": payload["max_tokens"],
                    "content": content,
                }
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                last_err = TranscriptionResponseError("invalid transcription response")
            except (OSError, HTTPException) as exc:
                last_err = exc
            if attempt <= self.retries:
                print(f"[Vision retry] {cand['uid']} ({attempt}/{self.retries})", flush=True)
                time.sleep(min(0.7 * attempt, 1.5))

        scope = "target only" if target_only else "with context"
        if isinstance(last_err, TranscriptionResponseError):
            raise type(last_err)(f"{cand['uid']} ({scope}): {last_err}")
        status = getattr(last_err, "code", None)
        detail = f"HTTP {status}" if status is not None else type(last_err).__name__
        raise RuntimeError(
            f"Stage 2 API failure for {cand['uid']} ({scope}): {detail}. "
            "Check the API and retry. Completed candidate checkpoints are retained."
        )


def suspicious_difference(original: str, transcribed: str) -> bool:
    """Heuristic trigger for a target-only second look.

    We do not reject a genuine correction by this heuristic; it only causes
    another Vision call without the context image.
    """
    a = visible_len(original)
    b = visible_len(transcribed)
    if a == 0 or b == 0:
        return True
    ratio = b / a
    if ratio < 0.55 or ratio > 1.65:
        return True

    # A very long changed result is also worth a target-only confirmation.
    if a >= 16 and normalize_for_compare(original) != normalize_for_compare(transcribed):
        # Large edit distance approximation: common prefix/suffix are tiny.
        oa = normalize_for_compare(original)
        tb = normalize_for_compare(transcribed)
        prefix = 0
        for x, y in zip(oa, tb):
            if x != y:
                break
            prefix += 1
        suffix = 0
        for x, y in zip(reversed(oa), reversed(tb)):
            if x != y:
                break
            suffix += 1
        if prefix + suffix < min(len(oa), len(tb)) * 0.20:
            return True
    return False


def decide_candidate(original: str, t1: str, u1: bool, t2: str | None = None, u2: bool | None = None) -> tuple[str, str, str]:
    if u1:
        if t2 is None:
            return "UNREADABLE", "", "vision_unreadable"
        if u2:
            return "UNREADABLE", "", "vision_unreadable_both"
        chosen = t2
    elif t2 is not None:
        if u2:
            return "UNREADABLE", "", "target_only_unreadable"
        # For a suspicious first pass, require exact agreement between both
        # transcriptions after whitespace normalization. Otherwise do not guess.
        if normalize_for_compare(t1) != normalize_for_compare(t2):
            return "UNREADABLE", "", "context_and_target_disagree"
        chosen = t2
    else:
        chosen = t1

    if normalize_for_compare(original) == normalize_for_compare(chosen):
        return "KEEP", "", "same_after_whitespace_normalization"
    return "REPLACE", chosen, "target_transcription_differs"


def candidate_signature(
    cand: dict, target_path: Path, context_path: Path, model: str, reasoning_effort: str = "",
) -> str:
    obj = {
        "version": VERSION,
        "model": model,
        "uid": cand.get("uid"),
        "original": cand.get("text"),
        "bbox": cand.get("bounding_box"),
        "target_sha256": sha256_bytes(target_path.read_bytes()),
        "context_sha256": sha256_bytes(context_path.read_bytes()),
    }
    if reasoning_effort:
        obj["reasoning_effort"] = reasoning_effort
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def process_candidate(
    idx: int,
    total: int,
    cand: dict,
    stage1_dir: Path,
    out_dir: Path,
    client: VisionTranscriber,
) -> dict:
    uid = str(cand["uid"])
    cid = int(cand.get("candidate_id", idx))
    cache_dir = os.getenv("NDLOCR_STAGE2_CACHE_DIR")
    checkpoint_dir = Path(cache_dir) if cache_dir else out_dir / "llm_raw"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    checkpoint = checkpoint_dir / f"candidate_{cid:04d}_{uid}.json"

    target_path, context_path, prep_error = prepare_images(stage1_dir, cand, out_dir)
    if prep_error:
        raise RuntimeError(f"Stage 2 could not prepare images for {uid}: {prep_error}")

    assert target_path is not None and context_path is not None
    signature = candidate_signature(cand, target_path, context_path, client.model, client.reasoning_effort)

    if checkpoint.exists():
        try:
            old = json.loads(checkpoint.read_text(encoding="utf-8"))
            if (
                old.get("status") == "ok"
                and old.get("version") == VERSION
                and old.get("signature") == signature
                and isinstance(old.get("decision"), dict)
            ):
                d = old["decision"]
                if not any(call.get("error") for call in d.get("vision_calls", [])):
                    d["resumed"] = True
                    return d
        except Exception:
            pass

    print(f"Vision {idx}/{total}  page {cand['page_number']}  {uid}", flush=True)

    try:
        t1, u1, raw1 = client.transcribe_once(cand, target_path, context_path, target_only=False)
    except TranscriptionResponseError as exc:
        print(f"[Vision retry] {exc}. Retrying with the target image only.", flush=True)
        t1, u1 = "", True
        raw1 = {"target_only": False, "response_failure": str(exc)}
    calls = [raw1]
    t2 = None
    u2 = None

    # Retry target-only when the first result is unreadable or looks like it may
    # have drifted into neighboring context.
    if u1 or (not u1 and suspicious_difference(str(cand["text"]), t1)):
        try:
            t2, u2, raw2 = client.transcribe_once(cand, target_path, None, target_only=True)
        except TranscriptionTruncated as exc:
            extended = min(2048, client.max_tokens * 2)
            if extended <= client.max_tokens:
                raise
            calls.append({"target_only": True, "response_failure": str(exc)})
            print(f"[Vision retry] {uid}: target only with {extended} output tokens.", flush=True)
            t2, u2, raw2 = client.transcribe_once(cand, target_path, None, target_only=True, max_tokens=extended)
            length = visible_len(str(cand["text"]))
            if u1 and not u2 and not max(1, length * 0.55) <= visible_len(t2) <= max(10, length * 1.65):
                raise TranscriptionResponseError(f"{uid}: target-only recovery returned an implausible length")
        calls.append(raw2)

    action, corrected, reason = decide_candidate(str(cand["text"]), t1, u1, t2, u2)

    decision = {
        "candidate_id": cid,
        "uid": uid,
        "page_number": cand["page_number"],
        "original": cand["text"],
        "action": action,
        "corrected": corrected,
        "reason": reason,
        "transcription_context": "" if u1 else t1,
        "transcription_target_only": "" if (t2 is None or u2) else t2,
        "target_file": str(target_path.relative_to(out_dir)),
        "context_file": str(context_path.relative_to(out_dir)),
        "vision_calls": calls,
        "resumed": False,
    }
    checkpoint.write_text(
        json.dumps(
            {
                "status": "ok",
                "version": VERSION,
                "signature": signature,
                "model": client.model,
                "decision": decision,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return decision


def write_progress(out_dir: Path, total: int, decisions: list[dict]) -> None:
    counts = {action: sum(d["action"] == action for d in decisions) for action in ACTIONS}
    obj = {
        "version": VERSION,
        "candidates_total": total,
        "candidates_done": len(decisions) - counts["UNRESOLVED"],
        "unresolved_uids": [d["uid"] for d in decisions if d["action"] == "UNRESOLVED"],
        **counts,
    }
    (out_dir / "progress.json").write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def write_outputs(out_dir: Path, stage1_json: Path, stage1_obj: dict, model: str, decisions: list[dict]) -> None:
    by_uid = {d["uid"]: d for d in decisions}
    rows = []
    for c in stage1_obj["candidates"]:
        d = dict(by_uid[c["uid"]])
        d["origins"] = c.get("origins") or []
        d["confidence"] = c.get("confidence")
        d["stage1_context_texts"] = c.get("context_texts") or []
        rows.append(d)

    counts = {action: sum(r["action"] == action for r in rows) for action in ACTIONS}
    unresolved = [
        {"uid": row["uid"], "page": row["page_number"], "disposition": "original_ocr_retained"}
        for row in rows if row["action"] == "UNRESOLVED"
    ]
    payload = {
        "stage": "stage2_v2_target_transcription",
        "version": VERSION,
        "source_stage1_json": str(stage1_json),
        "source_json": stage1_obj.get("source_json"),
        "source_pdf": stage1_obj.get("source_pdf"),
        "model": model,
        "candidate_count": len(rows),
        "counts": counts,
        "unresolved": unresolved,
        "note": "One-target Vision transcription only. Source OCR JSON/TXT/PDF were not modified.",
        "decisions": rows,
        "replacements": [r for r in rows if r["action"] == "REPLACE"],
    }
    (out_dir / "corrections_stage2_v2.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    with (out_dir / "corrections_stage2_v2.tsv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow([
            "candidate_id", "uid", "page", "action", "original", "corrected",
            "reason", "origins", "confidence", "target_file", "context_file"
        ])
        for r in rows:
            w.writerow([
                r.get("candidate_id"), r["uid"], r["page_number"], r["action"],
                r["original"], r["corrected"], r.get("reason", ""),
                "+".join(r.get("origins") or []), r.get("confidence"),
                r.get("target_file", ""), r.get("context_file", "")
            ])

    summary = [
        "NDLOCR Repair - Stage 2 v2",
        "",
        f"model: {model}",
        f"candidates: {len(rows)}",
        f"KEEP: {counts['KEEP']}",
        f"REPLACE: {counts['REPLACE']}",
        f"UNREADABLE: {counts['UNREADABLE']}",
        f"UNRESOLVED (original OCR retained): {counts['UNRESOLVED']}",
        "",
        payload["note"],
    ]
    (out_dir / "summary.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")

    trs = []
    for r in rows:
        target = r.get("target_file") or ""
        context = r.get("context_file") or ""
        ti = f'<img src="{html.escape(target)}" loading="lazy">' if target else ""
        ci = f'<img src="{html.escape(context)}" loading="lazy">' if context else ""
        cls = r["action"].lower()
        trs.append(
            f"<tr class='{cls}'>"
            f"<td>{r.get('candidate_id','')}</td>"
            f"<td>{html.escape(r['uid'])}</td>"
            f"<td>{r['page_number']}</td>"
            f"<td>{html.escape(r['action'])}</td>"
            f"<td class='ocr'>{html.escape(r['original'])}</td>"
            f"<td class='ocr'>{html.escape(r['corrected'])}</td>"
            f"<td>{html.escape(r.get('reason',''))}</td>"
            f"<td>{ti}</td><td>{ci}</td></tr>"
        )

    doc = f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<title>NDLOCR Repair Stage 2 v2</title>
<style>
body{{font-family:sans-serif;margin:20px;background:#fafafa;color:#222}}
table{{border-collapse:collapse;width:100%;background:white}}
th,td{{border:1px solid #ddd;padding:6px;vertical-align:top}}
th{{position:sticky;top:0;background:#eee}}
img{{max-width:420px;max-height:520px}}
.ocr{{min-width:220px}}
.replace{{background:#fff6dc}}
.unreadable{{background:#f2f2f2}}
.keep{{color:#555}}
</style></head><body>
<h1>NDLOCR Repair - Stage 2 v2</h1>
<p>KEEP={counts['KEEP']} / REPLACE={counts['REPLACE']} / UNREADABLE={counts['UNREADABLE']} / UNRESOLVED={counts['UNRESOLVED']}</p>
<p>1候補=1 Vision判定。TARGET画像の転記結果をPythonで比較。元JSON/TXT/PDFは未変更。</p>
<table><thead><tr>
<th>ID</th><th>uid</th><th>page</th><th>action</th><th>OCR</th><th>corrected</th>
<th>reason</th><th>TARGET</th><th>CONTEXT</th>
</tr></thead><tbody>{''.join(trs)}</tbody></table></body></html>"""
    (out_dir / "review_stage2_v2.html").write_text(doc, encoding="utf-8")


def resolve_inputs(inputs: list[str], stage1_root: Path | None) -> list[Path]:
    found = []
    for s in inputs:
        p = Path(s).expanduser().resolve()
        if p.is_file() and p.name == "suspects_stage1.json":
            found.append(p)
        elif p.is_dir() and (p / "suspects_stage1.json").exists():
            found.append(p / "suspects_stage1.json")
        else:
            raise FileNotFoundError(f"Stage 1 suspects JSON not found: {p}")
    if found:
        return found

    if stage1_root is None:
        raise ValueError("Specify a Stage 1 result or --stage1-root.")
    all_json = list(stage1_root.glob("*/suspects_stage1.json"))
    if not all_json:
        raise FileNotFoundError(f"No suspects_stage1.json under {stage1_root}")
    return [max(all_json, key=lambda p: p.stat().st_mtime)]


def process_one(stage1_json: Path, out_root: Path, cfg: dict) -> None:
    stage1_dir = stage1_json.parent
    obj = load_stage1(stage1_json)
    candidates = obj["candidates"]
    book = stage1_dir.name
    out_dir = out_root / book
    out_dir.mkdir(parents=True, exist_ok=True)

    # Keep candidate checkpoints. Regenerate derived files/images.
    for name in (
        "corrections_stage2_v2.json", "corrections_stage2_v2.tsv",
        "summary.txt", "review_stage2_v2.html", "progress.json"
    ):
        q = out_dir / name
        if q.exists():
            q.unlink()
    for name in ("target_images", "context_images"):
        q = out_dir / name
        if q.exists():
            shutil.rmtree(q)

    client = VisionTranscriber(**cfg)

    print("=" * 60)
    print(f"Stage 2 v2: {book}")
    print(f"Stage1: {stage1_json}")
    print(f"Candidates: {len(candidates)}")
    print(f"LLM endpoint: {client.base_url}")
    print(f"LLM model: {client.model}")
    print(f"OUT: {out_dir}")
    print("=" * 60)

    decisions = []
    total = len(candidates)
    for i, candidate in enumerate(candidates, 1):
        try:
            decision = process_candidate(i, total, candidate, stage1_dir, out_dir, client)
        except TranscriptionResponseError as exc:
            print(f"[Vision unresolved] {exc}. Retaining the original OCR text.", flush=True)
            decision = {
                "candidate_id": int(candidate.get("candidate_id", i)),
                "uid": candidate["uid"],
                "page_number": candidate["page_number"],
                "original": candidate["text"],
                "action": "UNRESOLVED",
                "corrected": "",
                "reason": str(exc),
                "vision_calls": [],
            }
        decisions.append(decision)
        write_progress(out_dir, total, decisions)

    write_outputs(out_dir, stage1_json, obj, client.model, decisions)

    print("---")
    for action in ACTIONS:
        print(f"{action}={sum(d['action'] == action for d in decisions)}")
    print(f"output={out_dir}")


def main() -> int:
    ap = argparse.ArgumentParser(description="NDLOCR Repair Stage 2 v2: one-target Qwen3-VL transcription")
    ap.add_argument("inputs", nargs="*", help="suspects_stage1.json or Stage1 result directory")
    ap.add_argument("--stage1-root", type=Path, default=os.getenv("STAGE1_ROOT"))
    ap.add_argument("--out-root", type=Path, default=os.getenv("STAGE2_V2_ROOT"), required=not os.getenv("STAGE2_V2_ROOT"))
    ap.add_argument("--base-url", default=os.getenv("LLM_BASE_URL", "http://127.0.0.1:1234/v1"))
    ap.add_argument("--model", default=os.getenv("LLM_MODEL", "qwen/qwen3-vl-8b"))
    ap.add_argument("--api-key", default=os.getenv("LLM_API_KEY", "lm-studio"))
    ap.add_argument("--timeout", type=int, default=int(os.getenv("LLM_TIMEOUT", "180")))
    ap.add_argument("--max-tokens", type=int, default=int(os.getenv("LLM_MAX_TOKENS_STAGE2_V2", "512")))
    ap.add_argument("--retries", type=int, default=int(os.getenv("LLM_RETRIES_STAGE2_V2", "1")))
    args = ap.parse_args()

    cfg = {
        "base_url": args.base_url,
        "model": args.model,
        "api_key": args.api_key,
        "timeout": args.timeout,
        "max_tokens": args.max_tokens,
        "retries": args.retries,
    }
    for p in resolve_inputs(args.inputs, args.stage1_root):
        process_one(p, args.out_root, cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
