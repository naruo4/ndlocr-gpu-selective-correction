"""Exercise the PDF stages against a generated, non-copyrighted fixture."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PIPELINE" / "stages"))
import pdf_backend
import stage0
import stage1_v1_4 as stage1
import stage2_v2 as stage2
import stage3_v1_4 as stage3


class PDFiumV5Tests(unittest.TestCase):
    def test_pdfium_v5_render_crop_and_searchable_pdf(self):
        import pypdfium2
        from PIL import Image, ImageDraw
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen import canvas

        self.assertEqual(pypdfium2.PYPDFIUM_INFO.major, 5)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "scan.pdf"
            original = Image.new("RGB", (300, 400), "white")
            ImageDraw.Draw(original).text((30, 30), "TEST", fill="black")
            c = canvas.Canvas(str(source), pagesize=(300, 400))
            c.drawImage(ImageReader(original), 0, 0, width=300, height=400)
            c.showPage()
            c.save()

            doc = {"pdfinfo": {"render_dpi": 72}, "pages": [{"img_width": 300, "img_height": 400}],
                   "contents": [[{"id": 0, "text": "TEST", "isVertical": "false",
                                  "boundingBox": [[25, 20], [25, 55], [140, 20], [140, 55]]}]]}
            rows, _ = stage1.load_lines(doc)
            candidate = {**rows[0], "candidate_id": 1}
            stage0.crop_candidates(source, [candidate], doc, root / "stage0" / "crops", 5)
            self.assertTrue((root / "stage0" / candidate["crop_file"]).is_file())
            stage1.crop_contexts(source, [candidate], rows, doc, root / "stage1" / "context_crops", 5)
            target, context, error = stage2.prepare_images(root / "stage1", candidate, root / "stage2")
            self.assertEqual(error, "")
            self.assertTrue(target.is_file() and context.is_file())

            # The page-image inspection exercises both renamed v5 image APIs.
            info = stage3.inspect_pdf(source, doc, 0.90)
            self.assertTrue(info["is_image_only"])
            self.assertEqual(pdf_backend.page_count(source), 1)
            self.assertEqual(pdf_backend.render_page_rgb_from_path(source, 0, 72).size, (300, 400))

            output = root / "searchable.pdf"
            stage3.build_corrected_pdf_pypdf(source, doc, output)
            self.assertIn("TEST", pdf_backend.extract_text_pages(output)[0])
            report = stage3.validate_pdf(output, source, doc, [], 96)
            self.assertEqual(report["status"], "OK", report)
            self.assertEqual(report["full_line_search_hits"], 1)
            self.assertEqual(report["visual_samples"][0]["pixel_byte_diff_ratio"], 0.0)


if __name__ == "__main__":
    unittest.main()
