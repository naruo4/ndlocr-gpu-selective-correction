import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PIPELINE"))
import ndlocr_pipeline as pipeline


class StageCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.preflight = {
            "settings": pipeline.PROCESSING_DEFAULTS.copy(),
            "ocr_fingerprint": "engine-and-render-settings",
            "stage_code_hashes": {"stage1": ["screening"], "stage2": ["vision"], "stage3": ["pdf"]},
        }
        self.ocr = {"json_sha256": "recognition-json", "raw_txt_sha256": "recognition-text"}

    def keys(self, model="test-model", ocr=None, **settings):
        preflight = {**self.preflight, "settings": {**self.preflight["settings"], **settings}}
        bound = pipeline.bind_ocr_result(
            pipeline.bind_llm_model(preflight, model),
            self.ocr if ocr is None else ocr,
        )
        return tuple(bound[key] for key in (
            "ocr_fingerprint", "stage1_fingerprint", "stage2_fingerprint", "fingerprint",
        ))

    def test_invalidation_follows_stage_dependencies(self):
        initial = self.keys()
        for changed, first_difference in (
            (self.keys(STAGE3_VISUAL_SAMPLE_DPI="110"), 3),
            (self.keys(LLM_MAX_TOKENS_STAGE2_V2="768"), 2),
            (self.keys(LLM_REASONING_EFFORT="none"), 1),
            (self.keys(model="another-model"), 1),
            (self.keys(ocr={**self.ocr, "json_sha256": "different-recognition"}), 1),
        ):
            with self.subTest(first_difference=first_difference):
                self.assertEqual(initial[:first_difference], changed[:first_difference])
                self.assertTrue(all(a != b for a, b in zip(
                    initial[first_difference:], changed[first_difference:],
                )))

    def test_dependency_updates_invalidate_ocr_and_downstream_caches(self):
        dependencies = {
            "pypdf": "7.2.0", "Pillow": "13.0.0", "lxml": "6.2.1", "reportlab": "5.1.3",
            "PyYAML": "6.0.1", "networkx": "3.3", "tqdm": "4.66.4",
            "numpy": "2.2.2", "opencv-python-headless": "4.11.0.86",
        }

        def keys(versions):
            ocr_key = pipeline.ocr_cache_fingerprint("300", {}, {}, "5.15.2 159", versions)
            bound = pipeline.bind_llm_model({**self.preflight, "ocr_fingerprint": ocr_key}, "test-model")
            return tuple(bound[key] for key in (
                "ocr_fingerprint", "stage1_fingerprint", "stage2_fingerprint", "fingerprint",
            ))

        before = keys(dependencies)
        for name in dependencies:
            with self.subTest(name=name):
                self.assertTrue(all(a != b for a, b in zip(before, keys({**dependencies, name: "updated"}))))
        self.assertEqual(before, keys(dict(reversed(list(dependencies.items())))))

    def test_ocr_dependency_versions_reports_installed_versions(self):
        with patch.object(pipeline, "package_version", side_effect=lambda name: f"{name}-installed"):
            self.assertEqual(pipeline.ocr_dependency_versions(), {
                name: f"{name}-installed" for name in (
                    "pypdf", "Pillow", "lxml", "reportlab", "PyYAML", "networkx", "tqdm",
                    "numpy", "opencv-python-headless",
                )
            })

    def test_verified_ocr_is_reused_across_model_and_export_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf = root / "scan.pdf"
            pdf.write_bytes(b"synthetic input")
            input_hash = pipeline.sha256_file(pdf)
            base = {**self.preflight, "work_dir": root, "python": sys.executable,
                    "ocr": root / "fake_ocr.py", "engine_root": root}
            first = pipeline.bind_llm_model(base, "first")
            changed = pipeline.bind_llm_model({
                **base, "settings": {**base["settings"], "STAGE3_VISUAL_SAMPLE_DPI": "110"},
            }, "second")

            def write_ocr(command, log, env, cwd):
                output = Path(command[command.index("--output") + 1])
                for filename in ("scan.json", "scan_text.pdf", "scan.txt"):
                    (output / filename).write_bytes(b"synthetic OCR artifact")

            with (patch.object(pipeline, "run_logged", side_effect=write_ocr) as run,
                  patch.object(pipeline, "verify_ndlocr_outputs", return_value={"ok": True})):
                checkpoint = pipeline.prepare_ndlocr_one(pdf, input_hash, first)
                self.assertEqual(pipeline.prepare_ndlocr_one(pdf, input_hash, changed), checkpoint)
                self.assertEqual(run.call_count, 1)

                Path(checkpoint["raw_txt"]).write_bytes(b"corrupt artifact")
                rebuilt = pipeline.prepare_ndlocr_one(pdf, input_hash, changed)
                self.assertEqual(rebuilt["raw_txt_sha256"], checkpoint["raw_txt_sha256"])
                self.assertEqual(run.call_count, 2)

                pdf.write_bytes(b"changed input")
                new_input = pipeline.prepare_ndlocr_one(pdf, pipeline.sha256_file(pdf), changed)
                self.assertNotEqual(new_input["json"], checkpoint["json"])
                self.assertEqual(run.call_count, 3)
