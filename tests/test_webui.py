import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "WEBUI"))
from server import Jobs, RequestError, job_progress, output_directory, processing_settings
from worker import RunControl, pipeline, ready_model


class WebUIStorageTests(unittest.TestCase):
    def test_pdf_names_and_upload_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp))
            content = b"%PDF-1.4\n" + b" " * (2 * 1024 * 1024)
            name = "同じ名前.PDF"
            first = jobs.save_upload(name, io.BytesIO(content), len(content))
            second = jobs.save_upload(name, io.BytesIO(content), len(content))
            self.assertNotEqual(first["id"], second["id"])
            self.assertEqual((jobs.uploads / second["id"] / name).read_bytes(), content)
            with patch.object(jobs, "start", side_effect=lambda job, **kwargs: job):
                batch = jobs.launch({"uploads": [first["id"], second["id"]], "output": "校正済み"})
                self.assertEqual([Path(path).name for path in batch["inputs"]], [name, name])
                self.assertEqual(Path(batch["output"]), jobs.output / "校正済み")

    def test_invalid_paths_and_incomplete_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp))
            with self.assertRaises(RequestError):
                jobs.save_upload("../source.pdf", io.BytesIO(b"%PDF-1.4"), 8)
            with self.assertRaises(RequestError):
                jobs.save_upload("source.pdf", io.BytesIO(b"%PDF-1.4"), 20)
            self.assertEqual(list(jobs.uploads.iterdir()), [])
            link = jobs.output / "link"
            link.symlink_to(jobs.root)
            for folder in (str(jobs.root), "../elsewhere", "link"):
                with self.subTest(folder=folder), self.assertRaises(RequestError):
                    output_directory(jobs.output, folder)

    def test_settings_limit_external_destinations(self):
        settings = processing_settings({"base_url": "http://localhost:1234/v1/"})
        self.assertEqual(settings, {
            "PDF_DPI": "300", "LLM_MODEL": "auto", "LLM_BASE_URL": "http://127.0.0.1:1234/v1",
        })
        for url in ("http://8.8.8.8:1234/v1", "http://169.254.169.254/v1", "http://laptop.lan/v1",
                    "http://name@localhost/v1", "http://localhost:0/v1"):
            with self.subTest(url=url), self.assertRaises(RequestError):
                processing_settings({"base_url": url})

    def test_lm_studio_settings_allow_private_networks(self):
        for url in ("http://192.168.122.209:1234/v1", "http://10.2.3.4:1234/v1",
                    "http://172.31.1.2:1234/v1", "http://[fd12::2]:1234/v1", "http://[::1]:1234/v1"):
            with self.subTest(url=url):
                self.assertEqual(processing_settings({"base_url": url})["LLM_BASE_URL"], url)

    def test_external_mode_requires_consent_and_explicit_model(self):
        data = {"api_mode": "external", "base_url": "https://api.example.test/api/v1", "model": "org/vision"}
        self.assertEqual(processing_settings(data)["LLM_BASE_URL"], data["base_url"])
        for changes in ({"model": "auto"}, {"base_url": "http://api.example.test/v1"},
                        {"base_url": "https://api.example.test/v1?key=secret"}):
            with self.subTest(changes=changes), self.assertRaises(RequestError):
                processing_settings({**data, **changes})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RequestError, "送るデータ"):
                Jobs(Path(tmp)).launch(data)

    def test_job_key_is_passed_to_worker_and_excluded_from_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp))
            content = b"%PDF-1.4"
            upload = jobs.save_upload("scan.pdf", io.BytesIO(content), len(content))
            data = {"uploads": [upload["id"]], "api_key": "example-token"}
            with (patch("server.runtime.start_worker") as launch, patch("server.threading.Thread")):
                state = jobs.launch(data)
                self.assertEqual(launch.call_args.kwargs["env"]["LLM_API_KEY"], data["api_key"])
            self.assertTrue(state["requires_api_key"])
            directory = jobs.directory(state["id"])
            for name in ("job.json", "state.json", "worker.log"):
                self.assertNotIn(data["api_key"], (directory / name).read_text())
            pipeline.atomic_json(directory / "state.json", {**state, "status": "failed"})
            with self.assertRaisesRegex(RequestError, "APIキー"):
                jobs.command(state["id"], "retry")

    def test_history_recovers_after_worker_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp))
            job_id = "a" * 32
            directory = jobs.runs / job_id
            pipeline.atomic_json(directory / "state.json", {
                "id": job_id, "status": "ocr", "created": pipeline.now_iso(), "results": [],
            })
            other_server = Jobs(Path(tmp))
            self.assertEqual(other_server.states()[0]["status"], "failed")
            self.assertEqual(jobs.state(job_id)["status"], "failed")


class WebUIProgressTests(unittest.TestCase):
    def test_candidate_counter_is_scoped_to_the_current_document(self):
        previous = b"Vision 100/100  page 17  p0017_o0000\n"
        state = {
            "check": False, "files": ["first.pdf", "second.pdf"], "status": "stage2",
            "workflow": {"done": [2, 2, 1, 1], "step": 2, "log_start": len(previous)},
        }
        progress = job_progress(state, previous, 0)
        self.assertIsNone(progress["counter"])
        self.assertEqual(progress["percent"], 75)
        log = previous + b"Vision 14/20  page 3  p0003_o0001\n"
        progress = job_progress(state, log, 0)
        self.assertEqual(progress["counter"], {"done": 13, "total": 20, "unit": "候補"})
        self.assertEqual(progress["percent"], 83)

    def test_page_and_batch_start_lines_count_only_finished_items(self):
        cases = [
            ("ocr", 0, [0, 0, 0, 0], b"[INFO] OCR PDF page 5/20: one.pdf\n", "ページ", 5),
            ("stage1", 1, [1, 0, 0, 0], b"LLM batch 5/20  pages 5 / rows 8\n", "バッチ", 30),
        ]
        for status, step, done, log, unit, percent in cases:
            with self.subTest(status=status):
                state = {
                    "check": False, "files": ["one.pdf"], "status": status,
                    "workflow": {"done": done, "step": step, "log_start": 0},
                }
                progress = job_progress(state, log, 0)
                self.assertEqual(progress["counter"], {"done": 4, "total": 20, "unit": unit})
                self.assertEqual(progress["percent"], percent)

    def test_previous_completed_jobs_show_all_verified_steps(self):
        progress = job_progress({
            "check": False, "files": ["verified.pdf"], "status": "completed",
            "results": [{"outputs": {"corrected_pdf": "verified.pdf"}}],
        }, b"", 0)
        self.assertEqual(progress["percent"], 100)
        self.assertEqual(progress["done"], [1, 1, 1, 1])
        self.assertIsNone(progress["step"])


class WebUIWorkerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        pipeline.atomic_json(self.root / "state.json", {"status": "queued", "results": []})
        self.control = RunControl(self.root)

    def wait_until(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def test_wait_reprobes_only_when_resumed(self):
        result = []
        with patch("worker.ready_model", side_effect=[RuntimeError("まだ準備中"), "local-model"]) as probe:
            thread = threading.Thread(target=lambda: result.append(self.control.wait_for_lm("http://localhost/v1", "auto")))
            thread.start()
            try:
                self.wait_until(lambda: self.control.state.get("status") == "waiting_for_llm")
                self.assertEqual(probe.call_count, 0)
                self.control.resume.touch()
                self.wait_until(lambda: self.control.state.get("message") == "まだ準備中")
                self.assertEqual(probe.call_count, 1)
                self.control.resume.touch()
                self.wait_until(lambda: bool(result))
            finally:
                self.control.cancel.touch()
                thread.join(5)
            self.assertEqual(result, ["local-model"])

    def test_named_lm_model_must_be_loaded(self):
        with (patch.object(pipeline, "lm_preflight", return_value="picked"),
              patch.object(pipeline, "loaded_vision_models", return_value={"other"})):
            with self.assertRaisesRegex(RuntimeError, "ロード"):
                ready_model("http://localhost/v1", "picked")

    def test_external_model_check_skips_lm_studio_specific_api(self):
        with (patch.object(pipeline, "lm_preflight", return_value="org/vision") as preflight,
              patch.object(pipeline, "loaded_vision_models") as native):
            self.assertEqual(ready_model("https://api.example.test/v1", "org/vision",
                                         api_key="example-token", external=True), "org/vision")
            self.assertEqual(preflight.call_args.kwargs["api_key"], "example-token")
            native.assert_not_called()

    def test_cancel_terminates_child_and_preserves_stage3(self):
        self.control.phase("ocr")
        token = pipeline.RUN_CONTROL.set(self.control)
        try:
            self.control.cancel.touch()
            with self.assertRaises(KeyboardInterrupt):
                pipeline.run_logged([sys.executable, "-c", "import time; time.sleep(30)"],
                                    self.root / "run.log", os.environ.copy())
            self.control.cancel.unlink()
            self.control.phase("stage3")
            self.control.cancel.touch()
            with subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True) as proc:
                with self.control.watch_child(proc):
                    self.assertEqual(proc.wait(timeout=5), 0)
            self.control.phase("validating")
            with self.assertRaises(KeyboardInterrupt):
                self.control.phase("correcting")
        finally:
            pipeline.RUN_CONTROL.reset(token)

    def test_verified_resume_tracks_completed_steps(self):
        pdf = Path("same.pdf")
        self.control.phase("ocr", pdf=pdf)
        self.control.phase("ocr_ready", pdf=pdf)
        self.control.phase("waiting_for_llm")
        self.assertEqual(self.control.state["workflow"]["done"], [1, 0, 0, 0])
        self.control.phase("validating", pdf=pdf)
        self.assertEqual(self.control.state["workflow"]["done"], [1, 1, 1, 0])
        self.control.result(pdf, {
            "outputs": {"corrected_pdf": {"path": str(self.root / "same_corrected.pdf")}},
        }, "")
        self.assertEqual(self.control.state["workflow"]["done"], [1, 1, 1, 1])

    def test_partial_and_failed_results_are_distinct(self):
        self.control.result(Path("scan.pdf"), {
            "outputs": {"corrected_pdf": {"path": str(self.root / "scan_corrected.pdf")}},
            "correction_status": "PARTIAL", "unresolved": ["p0001_o0000"],
        }, "")
        self.control.result(Path("failed.pdf"), None, "PDF validation failed")
        report = pipeline.load_json(self.root / "state.json")
        self.assertEqual([item["status"] for item in report["results"]], ["partial", "failed"])
        self.assertEqual(report["results"][0]["unresolved"], 1)
        self.assertEqual(report["results"][1]["outputs"], {})


if __name__ == "__main__":
    unittest.main()
