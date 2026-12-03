import json
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PIPELINE"))
import ndlocr_pipeline as pipeline


class OutputDirectoryTests(unittest.TestCase):
    old_key = "a" * 64
    new_key = "b" * 64

    def test_clean_output_and_same_run_use_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(pipeline.select_job_output_dir(root, "sample", self.old_key), root)
            report = root / "sample_pipeline_report.json"
            report.write_text(json.dumps({"job_key": self.old_key}))
            self.assertEqual(pipeline.select_job_output_dir(root, "sample", self.old_key), root)

    def test_new_run_uses_stable_subdirectory_without_touching_prior_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "sample_pipeline_report.json"
            report.write_text(json.dumps({"job_key": self.old_key}))
            old = report.read_bytes()
            separate = root / "sample__bbbbbbbbbbbb"
            self.assertEqual(pipeline.select_job_output_dir(root, "sample", self.new_key), separate)
            self.assertFalse(separate.exists())
            self.assertEqual(report.read_bytes(), old)
            separate.mkdir()
            (separate / report.name).write_text(json.dumps({"job_key": self.new_key}))
            self.assertEqual(pipeline.select_job_output_dir(root, "sample", self.new_key), separate)
            report.unlink()
            self.assertEqual(pipeline.select_job_output_dir(root, "sample", self.new_key), separate)

    def test_unmanaged_artifact_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / "sample_corrected.pdf"
            pdf.write_bytes(b"existing artifact")
            self.assertEqual(pipeline.select_job_output_dir(root, "sample", self.new_key),
                             root / "sample__bbbbbbbbbbbb")
            self.assertEqual(pdf.read_bytes(), b"existing artifact")

    def test_generated_subdirectory_cannot_redirect_through_a_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample__bbbbbbbbbbbb").symlink_to(root, target_is_directory=True)
            with self.assertRaises(FileExistsError):
                pipeline.select_job_output_dir(root, "sample", self.new_key)
