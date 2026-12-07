from contextlib import ExitStack, contextmanager
import ctypes
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

PIPELINE = Path(__file__).resolve().parents[1] / "PIPELINE"
sys.path.insert(0, str(PIPELINE))
import ocr_cuda
import platform_runtime as runtime


class WindowsCudaTests(unittest.TestCase):
    def test_windows_wraps_the_ocr_command_and_preserves_environment(self):
        script = Path("日本語/ocr.py")
        args = ["--check-device"]
        with (patch.object(runtime.sys, "platform", "win32"),
              patch.dict(os.environ, {"PATH": "original"}, clear=True)):
            wrapped = runtime.cuda_ocr_command("python.exe", script, args, python_options=("-u", "-X", "utf8"))
            self.assertEqual(wrapped, [
                "python.exe", "-u", "-X", "utf8", str(PIPELINE / "platform_runtime.py"), str(script), *args,
            ])
            self.assertEqual(runtime.cuda_env(), {"PATH": "original"})

    def test_linux_launches_engine_directly_with_python_options(self):
        script = Path("日本語/ocr.py")
        with patch.object(runtime.sys, "platform", "linux"):
            command = runtime.cuda_ocr_command("python", script, ["--check-device"], python_options=("-u",))
        self.assertEqual(command, ["python", "-u", str(script), "--check-device"])

    def test_windows_probe_check_passes_ocr_path_after_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = Path(tmp).resolve()
            ocr = engine / "src/ocr.py"
            ocr.parent.mkdir()
            ocr.touch()
            with (patch.object(runtime.sys, "platform", "win32"),
                  patch.object(ocr_cuda, "verify_engine_models"),
                  patch.object(runtime, "run_checked") as launch):
                self.assertEqual(ocr_cuda.main(["--engine-root", str(engine), "--check"]), 0)
            self.assertEqual(launch.call_args.args[0], [
                sys.executable, "-u", str(PIPELINE / "platform_runtime.py"), str(ocr),
                "--device", "cuda", "--require-cuda", "--output", str(engine), "--check-device",
            ])

    def test_missing_pinned_dll_is_reported_by_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            for component, names in runtime.WINDOWS_CUDA_DLLS.items():
                folder = Path(tmp) / "nvidia" / component / "bin"
                folder.mkdir(parents=True)
                for name in names:
                    (folder / name).touch()
            missing = Path(tmp) / "nvidia/cudnn/bin/cudnn64_9.dll"
            with patch.object(runtime.site, "getsitepackages", return_value=[tmp]):
                self.assertIn(missing, runtime.windows_cuda_dlls())
                missing.unlink()
                with self.assertRaisesRegex(RuntimeError, "Missing CUDA 12/cuDNN 9.*cudnn64_9.dll"):
                    runtime.windows_cuda_dlls()

    def test_absolute_wheel_dlls_are_loaded_and_ort_uses_wheel_search(self):
        paths = [Path.cwd() / "nvidia/cublas/bin" / name for name in runtime.WINDOWS_CUDA_DLLS["cublas"]]
        ort = SimpleNamespace(cuda_version="12.8", preload_dlls=Mock())
        kernel = SimpleNamespace(SetDefaultDllDirectories=Mock(return_value=1))

        @contextmanager
        def add_directory(name):
            self.assertEqual(name, str(paths[0].parent))
            yield

        with (patch.object(ctypes, "WinDLL", create=True, side_effect=[kernel, *[object() for _ in range(5)]]) as load,
              patch.object(runtime.os, "add_dll_directory", create=True, side_effect=add_directory) as register,
              patch.dict(sys.modules, {"onnxruntime": ort}),
              ExitStack() as stack):
            handles = runtime.load_windows_cuda(paths, stack)
        self.assertEqual(len(handles), 5)
        register.assert_called_once_with(str(paths[0].parent))
        self.assertEqual([call.args[0] for call in load.call_args_list], [
            "kernel32", "vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", *map(str, paths),
        ])
        ort.preload_dlls.assert_called_once_with(directory="", msvc=False)

    def test_child_initializes_dlls_before_running_engine_with_its_argv(self):
        script = Path.cwd() / "engine/src/ocr.py"
        events = []

        def execute(path, run_name):
            self.assertEqual((path, run_name), (str(script), "__main__"))
            self.assertEqual(sys.path[0], str(script.parent))
            self.assertEqual(sys.argv, [str(script), "--require-cuda", "--check-device"])
            events.append("engine")

        with (patch.object(runtime.sys, "platform", "win32"),
              patch.object(sys, "argv", sys.argv.copy()), patch.object(sys, "path", sys.path.copy()),
              patch.object(runtime, "windows_cuda_dlls", return_value=[]),
              patch.object(runtime, "load_windows_cuda", side_effect=lambda *_: events.append("DLLs") or []),
              patch.object(runtime.runpy, "run_path", side_effect=execute)):
            self.assertEqual(runtime.run_windows_cuda_ocr([str(script), "--require-cuda", "--check-device"]), 0)
        self.assertEqual(events, ["DLLs", "engine"])

    def test_probe_refuses_existing_output_without_starting_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ocr = root / "src/ocr.py"
            ocr.parent.mkdir()
            ocr.touch()
            source = root / "日本語.pdf"
            source.write_bytes(b"%PDF-")
            output = root / "results"
            output.mkdir()
            with (patch.object(ocr_cuda, "verify_engine_models"), patch.object(runtime, "run_checked") as launch):
                with self.assertRaises(FileExistsError):
                    ocr_cuda.main(["--engine-root", tmp, "--pdf", str(source), "--output-dir", str(output)])
            launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
