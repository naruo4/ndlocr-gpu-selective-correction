import ctypes
from ctypes import wintypes
import os
from pathlib import Path
from queue import SimpleQueue
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "WEBUI"))
import server
from worker import RunControl, pipeline, runtime
import windows_cui_runtime as windows


class WindowsWebUITests(unittest.TestCase):
    def test_worker_handle_is_exclusively_opened_and_closed_on_contention(self):
        conflict = OSError("sharing violation")
        conflict.winerror = windows.ERROR_SHARING_VIOLATION
        path = Path("gpu.lock")
        with (patch.object(windows, "open_file_handle", side_effect=[42, conflict]) as open_file,
              patch.object(windows, "close_handle") as close):
            with windows.try_worker_lock(path) as token:
                self.assertEqual(token, 42)
                with windows.try_worker_lock(path) as contender:
                    self.assertIsNone(contender)
                close.assert_not_called()
        close.assert_called_once_with(42)
        self.assertEqual(open_file.call_args_list, [
            call(path, windows.GENERIC_READ | windows.GENERIC_WRITE, 0, windows.OPEN_ALWAYS),
        ] * 2)

    def test_launch_only_inherits_the_gpu_handle_and_restores_it_on_error(self):
        with (patch.object(windows.os, "get_handle_inheritable", create=True, return_value=False),
              patch.object(windows.os, "set_handle_inheritable", create=True) as inherit,
              patch.object(windows.subprocess, "STARTUPINFO", create=True, side_effect=SimpleNamespace),
              patch.object(windows.subprocess, "Popen", side_effect=OSError("spawn failed")) as launch):
            with self.assertRaisesRegex(OSError, "spawn failed"):
                windows.popen(["python", "worker.py"], lock_token=47)
        self.assertEqual(inherit.call_args_list, [call(47, True), call(47, False)])
        self.assertEqual(launch.call_args.kwargs["startupinfo"].lpAttributeList, {"handle_list": [47]})
        self.assertTrue(launch.call_args.kwargs["close_fds"])

    def test_detached_supervisor_receives_worker_command_and_handle(self):
        with patch.object(windows, "popen") as launch:
            windows.start_worker(["python", "-u", "worker.py", "ジョブ"], cwd=ROOT, env={},
                                 log=Mock(), lock_token=47)
        args = launch.call_args.args[0]
        self.assertEqual(args[3:], ["worker", "47", "python", "-u", "worker.py", "ジョブ", "47"])
        self.assertEqual(launch.call_args.kwargs["lock_token"], 47)
        self.assertEqual(launch.call_args.kwargs["creationflags"], windows.DETACHED_PROCESS)
        self.assertEqual(launch.call_args.kwargs["env"]["PYTHONIOENCODING"], "utf-8")

    def test_venv_redirector_is_bypassed_without_losing_the_virtual_environment(self):
        with (patch.object(windows.sys, "executable", "venv/python.exe"),
              patch.object(windows.sys, "_base_executable", "python312/python.exe"),
              patch.object(windows.subprocess, "Popen") as launch):
            windows.popen(["venv/python.exe", "-u", "worker.py"], env={"PYTHONUTF8": "1"})
        launch.assert_called_once_with(["python312/python.exe", "-u", "worker.py"], env={
            "PYTHONUTF8": "1", "__PYVENV_LAUNCHER__": "venv/python.exe",
        })

    def test_silent_stage_honors_cancel_but_stage3_keeps_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            pipeline.atomic_json(directory / "state.json", {"status": "ocr", "results": []})
            control = RunControl(directory)
            control.cancel.touch()
            messages = SimpleQueue()
            with self.assertRaises(KeyboardInterrupt):
                next(windows.stream_lines(messages, control.child_cancel_requested))
            control.state["status"] = "stage3"
            messages.put("PDF validation\n")
            messages.put(None)
            self.assertEqual(list(windows.stream_lines(messages, control.child_cancel_requested)), ["PDF validation\n"])

    def test_direct_history_read_recovers_only_after_gpu_lock_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = server.Jobs(Path(tmp))
            job_id = "a" * 32
            state_path = jobs.runs / job_id / "state.json"
            pipeline.atomic_json(state_path, {
                "id": job_id, "status": "ocr", "check": False, "created": pipeline.now_iso(), "results": [],
            })
            with patch.object(server, "sys", SimpleNamespace(platform="win32")):
                with jobs.worker_lock() as token:
                    self.assertIsNotNone(token)
                    self.assertEqual(jobs.state(job_id)["status"], "ocr")
                self.assertEqual(jobs.state(job_id)["status"], "failed")

    def test_windows_rejects_reserved_upload_names_and_output_folders(self):
        with patch.object(runtime.sys, "platform", "win32"):
            self.assertEqual(server.pdf_name("日本語 ファイル.pdf"), "日本語 ファイル.pdf")
            for name in ("NUL.pdf", "com1.chapter.pdf", "scan:stream.pdf", "book .pdf"):
                with self.subTest(name=name), self.assertRaises(server.RequestError):
                    server.pdf_name(name)
            for folder in ("AUX", "out.", "folder:stream"):
                with self.subTest(folder=folder), self.assertRaises(server.RequestError):
                    server.output_directory(Path("OUTPUT"), folder)

    def test_metadata_replace_retries_sharing_conflicts_but_not_other_errors(self):
        busy = OSError("busy")
        busy.winerror = windows.ERROR_SHARING_VIOLATION
        with (patch.object(windows.os, "replace", side_effect=[busy, None]) as replace,
              patch.object(windows.time, "sleep") as wait):
            windows.replace_with_retry("tmp", "state.json")
        self.assertEqual(replace.call_count, 2)
        wait.assert_called_once()
        with patch.object(windows.os, "replace", side_effect=FileNotFoundError()) as replace:
            with self.assertRaises(FileNotFoundError):
                windows.replace_with_retry("tmp", "state.json")
        replace.assert_called_once()

    def test_browser_assets_have_explicit_mime_types(self):
        handler = Mock(server=SimpleNamespace(jobs=None))
        for path, expected in (("/app.js", "text/javascript"), ("/style.css", "text/css")):
            with self.subTest(asset=path):
                server.Handler.get(handler, path)
                self.assertEqual(handler.send_data.call_args.args[1], expected + "; charset=utf-8")


@unittest.skipUnless(sys.platform == "win32", "requires native Windows")
class NativeWindowsWebUITests(unittest.TestCase):
    def test_metadata_can_be_replaced_while_a_reader_is_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("\"待機\"", encoding="utf-8")
            with runtime.open_shared_text(path) as old:
                # Python's Windows rename may require earlier readers to close,
                # even when they allow delete sharing. Exercise the retry path.
                self.assertEqual(old.read(), '"待機"')
                thread = threading.Timer(0.05, old.close)
                thread.start()
                try:
                    runtime.atomic_write_bytes(path, '"校正"'.encode("utf-8"))
                finally:
                    thread.join()
            self.assertEqual(pipeline.load_json(path), "校正")

    def test_gpu_lock_survives_launcher_close_and_worker_tree_is_reaped(self):
        child = "from pathlib import Path; import os, time; Path('child.pid').write_text(str(os.getpid())); time.sleep(60)"
        worker = (
            "from pathlib import Path\nimport os, sys, time\n"
            "from windows_cui_runtime import popen\n"
            "child = popen([sys.executable, '-c', sys.argv[1]], lock_token=int(sys.argv[-1]))\n"
            "while not Path('crash').exists() and child.poll() is None:\n"
            "    time.sleep(0.02)\n"
            "os._exit(19)\n"
        )
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = windows.win_function(kernel, "OpenProcess", wintypes.HANDLE,
                                            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        wait = windows.win_function(kernel, "WaitForSingleObject", wintypes.DWORD,
                                    wintypes.HANDLE, wintypes.DWORD)
        for fault in ("worker", "supervisor"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                lock_path = directory / "gpu.lock"
                log_path = directory / "worker.log"
                env = {**os.environ, "PYTHONPATH": str(ROOT / "PIPELINE")}
                with runtime.try_worker_lock(lock_path) as token, log_path.open("wb") as log:
                    self.assertIsNotNone(token)
                    proc = runtime.start_worker([sys.executable, "-c", worker, child], cwd=directory,
                                                env=env, log=log, lock_token=token)
                handle = None
                try:
                    deadline = time.monotonic() + 10
                    pid = directory / "child.pid"
                    while not pid.is_file() or not pid.stat().st_size:
                        self.assertIsNone(proc.poll(), log_path.read_bytes())
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.02)
                    handle = open_process(0x00100000, False, int(pid.read_text()))
                    self.assertTrue(handle)
                    with runtime.try_worker_lock(lock_path) as contender:
                        self.assertIsNone(contender)
                    if fault == "worker":
                        (directory / "crash").touch()
                        self.assertEqual(proc.wait(timeout=10), 19)
                    else:
                        proc.kill()
                        proc.wait(timeout=10)
                    self.assertEqual(wait(handle, 5000), 0)
                    deadline = time.monotonic() + 5
                    while True:
                        with runtime.try_worker_lock(lock_path) as next_owner:
                            if next_owner is not None:
                                break
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.02)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=10)
                    if handle:
                        windows.close_handle(handle)


if __name__ == "__main__":
    unittest.main()
