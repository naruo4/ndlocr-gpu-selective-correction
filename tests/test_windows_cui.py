from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import errno
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

PIPELINE = Path(__file__).resolve().parents[1] / "PIPELINE"
sys.path.insert(0, str(PIPELINE))
import pipeline_windows as launcher
import platform_runtime as runtime
import windows_cui_runtime as windows


class WindowsLauncherTests(unittest.TestCase):
    def test_bom_config_and_environment_precedence_with_unicode_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "設定.toml"
            config.write_text('LLM_MODEL = "fixture"\nPDF_DPI = 240\nPIPELINE_ASSUME_LM_READY = true\n',
                              encoding="utf-8-sig")

            def process(args):
                self.assertEqual(args, ["--output-dir", "校正 結果", "--", "元 資料.pdf"])
                self.assertEqual(os.environ["LLM_MODEL"], "override")
                self.assertEqual(os.environ["PDF_DPI"], "240")
                self.assertEqual(os.environ["PIPELINE_ASSUME_LM_READY"], "1")
                self.assertIn("127.0.0.1", os.environ["NO_PROXY"].split(","))
                self.assertIn("example.test", os.environ["NO_PROXY"].split(","))
                return 7

            with (patch.dict(os.environ, {"LLM_MODEL": "override", "NO_PROXY": "example.test"}, clear=True),
                  patch.object(launcher.pipeline, "cli", side_effect=process)):
                self.assertEqual(launcher.main([
                    "--config", str(config), "--output-dir", "校正 結果", "--", "元 資料.pdf",
                ]), 7)

    def test_config_rejects_unknown_keys_and_api_key_storage(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            for key in ("PYTHONPATH", "LLM_API_KEY"):
                with self.subTest(key=key):
                    config.write_text(f'{key} = "value"\n', encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, key):
                        launcher.read_config(config)

    def test_lm_studio_check_uses_requested_model_without_starting_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text('LLM_MODEL = "fixture"\n', encoding="utf-8")
            with (patch.dict(os.environ, {}, clear=True),
                  patch.object(launcher.pipeline, "cli") as run,
                  patch.object(launcher.pipeline, "lm_preflight", return_value="fixture") as probe,
                  patch.object(launcher.pipeline, "loaded_vision_models", return_value={"fixture"})):
                self.assertEqual(launcher.main(["--config", str(config), "--check-lm"]), 0)
            probe.assert_called_once_with("http://127.0.0.1:1234/v1", "fixture")
            run.assert_not_called()


class WindowsRuntimeTests(unittest.TestCase):
    def test_byte_lock_exits_only_on_contention_and_unlocks_at_offset_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".ndlocr.lock"
            binding = SimpleNamespace(
                LK_NBLCK=2, LK_UNLCK=0,
                locking=Mock(side_effect=[OSError(errno.EACCES, "busy"), None, None, OSError(errno.EIO, "disk")]),
            )
            with patch.dict(sys.modules, {"msvcrt": binding}):
                with windows.try_file_lock(path) as token:
                    self.assertIsNone(token)
                with windows.try_file_lock(path) as token:
                    self.assertIsInstance(token, int)
                with self.assertRaisesRegex(OSError, "disk"):
                    with windows.try_file_lock(path):
                        self.fail("Unexpected lock")
            self.assertEqual([item.args[1:] for item in binding.locking.call_args_list], [(2, 1), (2, 1), (0, 1), (2, 1)])
            self.assertTrue(path.is_file())

    def test_publication_defers_ctrl_c_and_restores_handler(self):
        previous = signal.getsignal(signal.SIGINT)
        events = []
        with self.assertRaises(KeyboardInterrupt):
            with windows.defer_interrupt():
                signal.raise_signal(signal.SIGINT)
                events.append("report published")
        self.assertEqual(events, ["report published"])
        self.assertEqual(signal.getsignal(signal.SIGINT), previous)

    def test_windows_filename_protection_keeps_normal_unicode_names(self):
        with patch.object(runtime.sys, "platform", "win32"):
            runtime.check_input_name(Path("報告 資料.pdf"))
            for name in ("NUL.pdf", "COM1.chapter.pdf", "book .pdf", "book:alternate.pdf"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    runtime.check_input_name(Path(name))

    def test_windows_path_check_rejects_junction_ancestors(self):
        root = Path("work")
        junction = root / ".cache"
        with (patch.object(runtime.sys, "platform", "win32"),
              patch.object(Path, "is_junction", new=lambda path: path == junction)):
            with self.assertRaisesRegex(FileExistsError, "junction"):
                runtime.check_managed_path(root, junction / "stage2" / "file.json")

    def test_japanese_charset_is_an_unsigned_win32_byte(self):
        self.assertEqual(windows.LogFont(charset=windows.SHIFTJIS_CHARSET).charset, 128)

    def test_managed_child_joins_job_before_start_and_is_reaped_after_interrupt(self):
        events = []
        proc = Mock(pid=42)
        proc.stdout = io.StringIO("日本語\n")
        proc.stdin.write.side_effect = lambda value: events.append(("start", value))
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("fixture", 5), 1]
        proc.send_signal.side_effect = lambda value: events.append(("signal", value))

        @contextmanager
        def job():
            try:
                yield lambda pid: events.append(("assign", pid))
            finally:
                events.append(("close", None))

        with (patch.object(windows, "process_job", side_effect=job),
              patch.object(windows.subprocess, "Popen", return_value=proc) as launch,
              patch.object(windows.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True),
              patch.object(windows.signal, "CTRL_BREAK_EVENT", 1, create=True)):
            with self.assertRaises(KeyboardInterrupt):
                with windows.logged_process(["python.exe", "-u", "stage.py"], cwd=None, env={},
                                            encoding="utf-8", errors="replace") as (child, lines):
                    self.assertIs(child, proc)
                    self.assertEqual(list(lines), ["日本語\n"])
                    raise KeyboardInterrupt
        self.assertEqual(launch.call_args.args[0][-3:], ["python.exe", "-u", "stage.py"])
        self.assertEqual(launch.call_args.kwargs["env"]["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(events, [("assign", 42), ("start", "1"), ("signal", 1), ("close", None)])
        self.assertEqual(proc.wait.call_args_list, [call(timeout=5), call()])


@unittest.skipUnless(sys.platform == "win32", "requires native Windows")
class NativeWindowsCuiTests(unittest.TestCase):
    def test_lock_denies_another_process_and_is_reusable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".ndlocr.lock"
            command = [sys.executable, "-c",
                       "import sys; from pathlib import Path; from platform_runtime import try_file_lock\n"
                       "with try_file_lock(Path(sys.argv[1])) as token:\n"
                       "    raise SystemExit(0 if token is not None else 9)",
                       str(path)]
            with runtime.try_file_lock(path) as token:
                self.assertIsNotNone(token)
                self.assertEqual(subprocess.run(command, cwd=PIPELINE, timeout=15).returncode, 9)
            self.assertEqual(subprocess.run(command, cwd=PIPELINE, timeout=15).returncode, 0)

    def test_windows_job_captures_utf8_child_and_reaps_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            command = [sys.executable, "-c", "import sys; print(sys.argv[1])", "資料 A"]
            with runtime.logged_process(command, cwd=Path(tmp), env=os.environ.copy(),
                                        own_process_group=False, lock_token=None) as (proc, lines):
                self.assertEqual(list(lines), ["資料 A\n"])
                self.assertEqual(runtime.wait_for_exit(proc), 0)

    def test_closing_job_terminates_the_stage_process(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = windows.win_function(kernel, "OpenProcess", wintypes.HANDLE,
                                            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        wait = windows.win_function(kernel, "WaitForSingleObject", wintypes.DWORD,
                                    wintypes.HANDLE, wintypes.DWORD)
        close = windows.win_function(kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
        command = [sys.executable, "-c", "import os,time; print(os.getpid()); time.sleep(60)"]
        handle = None
        try:
            with runtime.logged_process(command, cwd=None, env=os.environ.copy(),
                                        own_process_group=False, lock_token=None) as (_, lines):
                handle = open_process(0x00100000, False, int(next(lines)))
                self.assertTrue(handle)
            self.assertEqual(wait(handle, 5000), 0)
        finally:
            if handle:
                close(handle)

    def test_windows_publication_cannot_replace_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "成果物.txt"
            target.write_text("original", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                runtime.atomic_write_bytes(target, b"overwrite", new_file=True)
            self.assertEqual(target.read_bytes(), b"original")
            self.assertEqual(list(target.parent.iterdir()), [target])


if __name__ == "__main__":
    unittest.main()
