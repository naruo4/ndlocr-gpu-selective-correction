import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

PIPELINE = Path(__file__).resolve().parents[1] / "PIPELINE"
sys.path.insert(0, str(PIPELINE))
import platform_runtime as runtime


class FileLockTests(unittest.TestCase):
    def test_releasing_a_contended_probe_does_not_unlock_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "検証.lock"
            with runtime.try_file_lock(path) as owner:
                self.assertIsNotNone(owner)
                for _ in range(2):
                    with runtime.try_file_lock(path) as contender:
                        self.assertIsNone(contender)
            with runtime.try_file_lock(path) as next_owner:
                self.assertIsNotNone(next_owner)

    def test_child_holds_lock_after_launcher_closes_and_worker_exits_abnormally(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            lock_path = directory / "gpu.lock"
            worker_path = directory / "worker.py"
            worker_path.write_text(
                """
import os
from pathlib import Path
import sys
import time
import platform_runtime as runtime

token = runtime.inherited_lock_token(sys.argv[1])
child_code = '''
from pathlib import Path
import time
Path("child-ready").touch()
deadline = time.monotonic() + 10
while not Path("release-child").exists() and time.monotonic() < deadline:
    time.sleep(0.01)
'''
runtime.start_logged_process(
    [sys.executable, "-c", child_code], cwd=Path.cwd(), env=os.environ.copy(),
    own_process_group=True, lock_token=token,
)
deadline = time.monotonic() + 10
while not Path("exit-worker").exists() and time.monotonic() < deadline:
    time.sleep(0.01)
os._exit(19)
""",
                encoding="utf-8",
            )
            env = {**os.environ, "PYTHONPATH": str(PIPELINE)}
            with runtime.try_file_lock(lock_path) as token, (directory / "worker.log").open("wb") as log:
                worker = runtime.start_worker([sys.executable, str(worker_path)], cwd=directory,
                                              env=env, log=log, lock_token=token)
            with worker:
                try:
                    deadline = time.monotonic() + 5
                    while not (directory / "child-ready").exists():
                        self.assertIsNone(worker.poll(), (directory / "worker.log").read_text())
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)
                    with runtime.try_file_lock(lock_path) as contender:
                        self.assertIsNone(contender)
                    (directory / "exit-worker").touch()
                    self.assertEqual(worker.wait(timeout=5), 19)
                    with runtime.try_file_lock(lock_path) as contender:
                        self.assertIsNone(contender)
                finally:
                    (directory / "exit-worker").touch()
                    (directory / "release-child").touch()
                deadline = time.monotonic() + 5
                while True:
                    with runtime.try_file_lock(lock_path) as next_owner:
                        if next_owner is not None:
                            break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)


class ProcessTests(unittest.TestCase):
    def test_cancel_forces_and_reaps_a_child_that_ignores_interrupt(self):
        command = [
            sys.executable, "-u", "-c",
            "import signal, time; signal.signal(signal.SIGINT, signal.SIG_IGN); "
            "print('ready'); time.sleep(20)",
        ]
        with runtime.start_logged_process(
            command, cwd=None, env=os.environ.copy(),
            own_process_group=True, lock_token=None,
        ) as proc:
            try:
                self.assertEqual(proc.stdout.readline(), "ready\n")
                with self.assertRaises(KeyboardInterrupt):
                    with runtime.watch_process_group(proc, lambda: True):
                        proc.wait(timeout=10)
                self.assertEqual(proc.returncode, -signal.SIGKILL)
            finally:
                if proc.poll() is None:
                    proc.kill()


class RuntimeIOTests(unittest.TestCase):
    def test_logged_process_passes_unicode_path_and_decodes_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "日本語の ファイル.pdf"
            code = "import os, sys; os.write(1, sys.argv[1].encode('utf-8') + bytes([255]))"
            with runtime.start_logged_process(
                [sys.executable, "-c", code, str(path)], cwd=path.parent,
                env=os.environ.copy(), own_process_group=False, lock_token=None,
            ) as proc:
                self.assertEqual(proc.stdout.read(), f"{path}\ufffd")
                self.assertEqual(runtime.wait_for_exit(proc), 0)

    def test_failed_atomic_replace_keeps_existing_bytes_and_removes_temporary_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "状態.json"
            runtime.atomic_write_bytes(path, b"old")
            with patch.object(runtime.os, "replace", side_effect=PermissionError("busy")):
                with self.assertRaises(PermissionError):
                    runtime.atomic_write_bytes(path, b"new")
            self.assertEqual(path.read_bytes(), b"old")
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_font_probe_requires_japanese_support(self):
        with patch.object(runtime.shutil, "which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "fc-match"):
                runtime.check_japanese_font()
        with (patch.object(runtime.shutil, "which", return_value="/usr/bin/fc-match"),
              patch.object(runtime, "capture_text", side_effect=["en|ja", "en"]) as probe):
            runtime.check_japanese_font()
            probe.assert_called_with(["/usr/bin/fc-match", "-f", "%{lang}", ":lang=ja"])
            with self.assertRaisesRegex(RuntimeError, "fonts-noto-cjk"):
                runtime.check_japanese_font()


if __name__ == "__main__":
    unittest.main()
