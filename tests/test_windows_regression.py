from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from verify_windows_regression import compare_ocr, digest, ocr_txt_content, reference_with_ocr_txt_content


class WindowsRegressionComparisonTests(unittest.TestCase):
    def setUp(self):
        self.linux = {
            "pages": 20,
            "lines": 376,
            "json": "ocr-json",
            "txt": digest("見出し\n\n本文\n"),
            "txt_content": ocr_txt_content("見出し\n\n本文\n"),
            "pdf_sha256": "initial-pdf",
            "pdf_text_per_page": "linux-extraction",
        }

    def test_terminal_newline_and_extractor_noise_on_identical_pdf(self):
        windows = {**self.linux, "txt": digest("見出し\n\n本文"),
                   "txt_content": ocr_txt_content("見出し\n\n本文"), "pdf_text_per_page": "windows-extraction"}
        same, diagnostics = compare_ocr(windows, self.linux)
        self.assertTrue(same)
        self.assertEqual(diagnostics, {
            "ocr_txt_with_terminal_newline_equal": False,
            "ocr_pdf_bytes_equal": True,
            "ocr_pdf_extracted_text_equal": False,
        })

    def test_txt_comparison_preserves_interior_whitespace_and_extra_final_blank_lines(self):
        for changed in ("見出し\n本文\n", "見出し\n\n本 文\n", "見出し\n\n本文\n\n", "見出し\n\n本文。\n"):
            with self.subTest(changed=changed):
                actual = {**self.linux, "txt": digest(changed), "txt_content": ocr_txt_content(changed)}
                self.assertFalse(compare_ocr(actual, self.linux)[0])

    def test_different_pdf_bytes_require_extraction_match(self):
        actual = {**self.linux, "pdf_sha256": "different-initial-pdf"}
        self.assertTrue(compare_ocr(actual, self.linux)[0])
        actual["pdf_text_per_page"] = "different-extraction"
        self.assertFalse(compare_ocr(actual, self.linux)[0])

    def test_identical_pdf_does_not_hide_ocr_data_differences(self):
        for key, actual in (("pages", 19), ("lines", 375), ("json", "changed-content")):
            with self.subTest(key=key):
                self.assertFalse(compare_ocr({**self.linux, key: actual}, self.linux)[0])

    def test_old_report_uses_verified_fixture_text_and_normalizes_crlf(self):
        legacy_ocr = {key: value for key, value in self.linux.items() if key != "txt_content"}
        reference = {"ocr": legacy_ocr}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ocr.txt"
            path.write_bytes("見出し\r\n\r\n本文\r\n".encode("utf-8"))
            self.assertEqual(reference_with_ocr_txt_content(reference, path), {"ocr": self.linux})
            self.assertNotIn("txt_content", reference["ocr"])
            path.write_text("別の本文", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "saved Linux reference"):
                reference_with_ocr_txt_content(reference, path)
