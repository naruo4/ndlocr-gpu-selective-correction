import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PIPELINE = ROOT / "PIPELINE"
sys.path[:0] = [str(ROOT / "WEBUI"), str(PIPELINE)]

from server import Jobs
from windows_log import log_lines
from worker import RunControl, pipeline, runtime


WIDE_WARNING = "\x1b[0;93m2026-12-07 [W:onnxruntime:default] CUDA の警告\x1b[m"
CHILD = (
    "import os\n"
    "os.write(2, (" + repr(WIDE_WARNING) + " + '\\r\\n').encode('utf-16-le'))\n"
    "os.write(1, '[INFO] OCR PDF page 4/20: 日本語.pdf\\r\\n'.encode('utf-8'))\n"
    "os.write(2, 'Python 診断\\n'.encode('utf-8'))\n"
)


class SmallReads(io.BytesIO):
    def read1(self, size):
        return super().read1(min(size, 1))


class WindowsLogTests(unittest.TestCase):
    def test_split_chunks_with_bom_and_bomless_wide_diagnostics_then_narrow_text(self):
        data = (
            "開始 日本語\r\n".encode()
            + (WIDE_WARNING + "\r\n").encode("utf-16-le")
            + "UTF-8に戻る\n".encode()
            + "日本語の診断\n".encode("utf-16")
            + "末尾".encode()
        )
        self.assertEqual(list(log_lines(SmallReads(data))), [
            "開始 日本語\n", WIDE_WARNING + "\n", "UTF-8に戻る\n", "日本語の診断\n", "末尾",
        ])

    def test_narrow_progress_is_emitted_while_the_child_pipe_is_open(self):
        class StillOpen:
            reads = 0

            def read1(self, size):
                self.reads += 1
                if self.reads != 1:
                    raise AssertionError("Waiting for another write delayed a complete progress line")
                return b"[INFO] OCR PDF page 4/20: scan.pdf\n"

        self.assertEqual(next(log_lines(StillOpen())), "[INFO] OCR PDF page 4/20: scan.pdf\n")

    def test_stage_gate_normalizes_native_output_before_worker_log_and_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp))
            job_id = "a" * 32
            directory = jobs.runs / job_id
            pipeline.atomic_json(directory / "state.json", {"status": "queued", "check": False,
                                                            "files": ["日本語.pdf"], "results": []})
            log = directory / "worker.log"
            log.write_text("[INFO] OCR PDF page 20/20: previous.pdf\n", encoding="utf-8")
            RunControl(directory).phase("ocr", pdf=Path("日本語.pdf"))

            with log.open("ab") as stream:
                subprocess.run([
                    sys.executable, str(PIPELINE / "windows_cui_runtime.py"),
                    "stage", "-", sys.executable, "-c", CHILD,
                ], input=b"1", stdout=stream, stderr=subprocess.STDOUT, check=True, timeout=10)
            raw = log.read_bytes()
            self.assertNotIn(b"\0", raw)
            self.assertIn(WIDE_WARNING, raw.decode("utf-8", errors="strict"))
            state = jobs.state(job_id, log=True)
            self.assertIn("CUDA の警告", state["log"])
            self.assertIn("Python 診断", state["log"])
            self.assertEqual(state["progress"]["counter"], {"done": 3, "total": 20, "unit": "ページ"})


@unittest.skipUnless(sys.platform == "win32", "requires native Windows")
class NativeWindowsLogTests(unittest.TestCase):
    def test_redirected_worker_log_contains_utf8_preflight_and_stage_output(self):
        worker = (
            "import os, sys\nimport platform_runtime as runtime\n"
            "command = [sys.executable, '-c', sys.argv[1]]\n"
            "runtime.run_checked(command)\n"
            "with runtime.logged_process(command, cwd=None, env=os.environ.copy(),\n"
            "                            own_process_group=True, lock_token=int(sys.argv[2])) as (proc, lines):\n"
            "    for line in lines:\n"
            "        print(line, end='', flush=True)\n"
            "    raise SystemExit(runtime.wait_for_exit(proc))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "worker.log"
            with runtime.try_worker_lock(root / "gpu.lock") as lock, log.open("wb") as stream:
                self.assertIsNotNone(lock)
                proc = runtime.start_worker(
                    [sys.executable, "-c", worker, CHILD], cwd=root, log=stream, lock_token=lock,
                    env={**os.environ, "PYTHONPATH": str(PIPELINE)},
                )
            try:
                self.assertEqual(proc.wait(timeout=15), 0, log.read_bytes())
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            raw = log.read_bytes()
            self.assertNotIn(b"\0", raw)
            text = raw.decode("utf-8", errors="strict")
            self.assertEqual(text.count("CUDA の警告"), 2)
            self.assertEqual(text.count("[INFO] OCR PDF page 4/20: 日本語.pdf"), 2)
            self.assertEqual(text.count("Python 診断"), 2)


if __name__ == "__main__":
    unittest.main()
