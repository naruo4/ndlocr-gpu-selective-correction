import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PIPELINE" / "stages"))

import stage2_v2 as stage2
import stage3_v1_4 as stage3


def response(content, finish="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}]}


class Stage2RecoveryTests(unittest.TestCase):
    config = {
        "base_url": "http://127.0.0.1:1234/v1", "model": "test", "api_key": "",
        "timeout": 1, "max_tokens": 512, "retries": 0,
    }
    candidate = {"uid": "p0001_o0000", "candidate_id": 1, "page_number": 1, "text": "原文"}

    def test_truncation_retries_with_one_image_and_then_more_tokens(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            target, context = root / "target.jpg", root / "context.jpg"
            target.write_bytes(b"target")
            context.write_bytes(b"context")
            replies = [
                response("", "length"), response("", "length"),
                response('{"text":"訂正","unreadable":false}'),
            ]
            client = stage2.VisionTranscriber(**self.config)
            with (
                patch.object(stage2, "prepare_images", return_value=(target, context, "")),
                patch.object(stage2, "http_json", side_effect=replies) as api,
            ):
                decision = stage2.process_candidate(1, 1, self.candidate, root, root, client)
            self.assertEqual(decision["action"], "REPLACE")
            requests = [call.args[2] for call in api.call_args_list]
            self.assertEqual([p["max_tokens"] for p in requests], [512, 512, 1024])
            self.assertEqual([len(p["messages"][1]["content"]) for p in requests], [3, 2, 2])
            self.assertIn("画像は1枚", requests[1]["messages"][0]["content"])

    def test_unresolved_candidate_keeps_original_without_a_success_checkpoint(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            source = root / "suspects_stage1.json"
            source.write_text(json.dumps({"candidates": [self.candidate]}))
            with patch.object(stage2, "process_candidate", side_effect=stage2.TranscriptionTruncated("length")):
                stage2.process_one(source, root / "out", self.config)
            work = root / "out" / root.name
            result = json.loads((work / "corrections_stage2_v2.json").read_text())
            self.assertEqual(result["counts"]["UNRESOLVED"], 1)
            self.assertEqual(result["unresolved"][0]["uid"], self.candidate["uid"])
            self.assertEqual(result["decisions"][0]["original"], self.candidate["text"])
            self.assertFalse(list(work.glob("llm_raw/candidate_*.json")))

    def test_connection_failure_remains_fatal(self):
        with tempfile.TemporaryDirectory() as path:
            image = Path(path) / "target.jpg"
            image.write_bytes(b"target")
            client = stage2.VisionTranscriber(**self.config)
            with patch.object(stage2, "http_json", side_effect=urllib.error.URLError("offline")):
                with self.assertRaisesRegex(RuntimeError, "API failure"):
                    client.transcribe_once(self.candidate, image, None, target_only=True)


class Stage3RecoveryTests(unittest.TestCase):
    def test_separation_only_changes_overlay_coordinates_on_affected_page(self):
        a = {"text": "一行目", "boundingBox": [[262, 663], [262, 710], [494, 663], [494, 710]]}
        b = {"text": "二行目", "boundingBox": [[192, 662], [192, 710], [494, 662], [494, 710]]}
        untouched = {"text": "別の行", "boundingBox": [[153, 790], [153, 831], [1013, 790], [1013, 831]]}
        document = {"contents": [[untouched], [a, b, untouched]]}
        before = json.dumps(document)
        overlay, pages = stage3.separate_overlapping_text(document, [(2, 0)])
        self.assertEqual(pages, {1})
        self.assertEqual(json.dumps(document), before)
        first, second, other = overlay["contents"][1]
        self.assertLess(max(p[1] for p in first["boundingBox"]), min(p[1] for p in second["boundingBox"]))
        self.assertEqual((first["text"], second["text"]), (a["text"], b["text"]))
        self.assertEqual(other, untouched)
        self.assertEqual(overlay["contents"][0], document["contents"][0])

    def test_unresolved_lines_are_listed_in_validation_and_unchanged(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            source, corrections = root / "source.json", root / "corrections.json"
            doc = {"contents": [[{"text": "原文"}]]}
            source.write_text(json.dumps(doc))
            corrections.write_text(json.dumps({
                "version": stage2.VERSION,
                "decisions": [{
                    "uid": "p0001_o0000", "action": "UNRESOLVED",
                    "original": "原文", "corrected": "",
                }],
                "candidate_count": 1, "counts": {"UNRESOLVED": 1}, "replacements": [],
            }))
            applied = stage3.validate_and_apply(source, corrections)
            self.assertEqual(applied.report["status"], "APPLIED_OK")
            self.assertEqual(applied.corrected, doc)
            report = stage3.make_validation_text(applied.report, None, None)
            self.assertIn("UNRESOLVED (original OCR retained): p.1 p0001_o0000", report)


if __name__ == "__main__":
    unittest.main()
