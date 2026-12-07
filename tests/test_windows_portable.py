import hashlib
import io
import os
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "WEBUI"))
import build_windows_portable as portable
import server
import windows_cui_runtime as windows


def fixture_zip(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as bundle:
        for name, value in files.items():
            bundle.writestr(name, value)
    stream.seek(0)
    return stream


class WindowsPortableTests(unittest.TestCase):
    def test_offline_inputs_require_exact_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            path = cache / "fixture.whl"
            item = {"file": path.name, "sha256": hashlib.sha256(b"locked").hexdigest()}
            with self.assertRaises(FileNotFoundError):
                portable.stage_input(item, cache, offline=True)
            path.write_bytes(b"locked")
            self.assertEqual(portable.stage_input(item, cache, offline=True), path)
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                portable.stage_input(item, cache, offline=True)

    def test_cuda_wheel_keeps_runtime_and_license(self):
        dll = "nvidia/cudnn/bin/cudnn_ops64_9.dll"
        license_file = "cudnn.dist-info/licenses/License.txt"
        archive = fixture_zip({dll: b"DLL", license_file: b"License",
                               "nvidia/cudnn/include/cudnn.h": b"source",
                               "cudnn.dist-info/RECORD": b"unsafe to reuse"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            portable.extract(archive, root, cuda=True)
            self.assertEqual((root / dll).read_bytes(), b"DLL")
            self.assertEqual((root / license_file).read_bytes(), b"License")
            self.assertFalse((root / "nvidia/cudnn/include").exists())
            self.assertFalse((root / "cudnn.dist-info/RECORD").exists())

    def test_archive_rejects_windows_escapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("../escape", "C:/escape", r"site\..\escape", "output.txt:stream"):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "archive entry"):
                    portable.extract(fixture_zip({name: b"x"}), Path(tmp))

    def test_crt_is_app_local_and_x64(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "redist"
            source.mkdir()
            python = root / "python"
            python.mkdir()
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                portable.stage_crt(source, python)

            dll = bytearray(70)
            dll[:2] = b"MZ"
            struct.pack_into("<I", dll, 60, 64)
            dll[64:] = b"PE\0\0\x64\x86"
            for name in portable.CRT_REQUIRED:
                (source / name).write_bytes(dll)
            (source / "msvcp140.dll").write_bytes(b"invalid")
            with self.assertRaisesRegex(ValueError, "Windows x64"):
                portable.stage_crt(source, python)
            (source / "msvcp140.dll").write_bytes(dll)
            hashes = portable.stage_crt(source, python)
            self.assertEqual(set(hashes), portable.CRT_REQUIRED)
            self.assertEqual({path.name for path in python.iterdir()}, portable.CRT_REQUIRED)

    def test_zip_bytes_are_independent_of_input_file_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            outputs = []
            for name in ("first", "second"):
                stage = path / name
                stage.mkdir()
                (stage / "relative.txt").write_bytes(b"content")
                target = path / f"{name}.zip"
                portable.write_zip(stage, target)
                outputs.append(target.read_bytes())
            self.assertEqual(*outputs)

    def test_embedded_child_receives_explicit_utf8_and_unbuffered_flags(self):
        executable = r"C:\NDLOCR Portable\python\python.exe"
        fake_sys = SimpleNamespace(executable=executable, _base_executable=executable,
                                   flags=SimpleNamespace(ignore_environment=1))
        with patch.object(windows, "sys", fake_sys), patch.object(windows.subprocess, "Popen") as spawn:
            windows.popen([executable, "-u", "script.py", "--arg"])
        spawn.assert_called_once_with(
            [executable, "-I", "-B", "-X", "utf8", "-u", "-u", "script.py", "--arg"]
        )

    def test_browser_launch_uses_the_bound_loopback_port(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(server, "ROOT", Path(tmp)),
              patch.dict(os.environ),
              patch.object(sys, "argv", ["server.py", "--open-browser", "--port", "0"]),
              patch.object(server, "ThreadingHTTPServer") as http_server,
              patch("webbrowser.open", return_value=True) as browser):
            bound = http_server.return_value.__enter__.return_value
            bound.server_port = 48834
            server.main()
        http_server.assert_called_once_with(("127.0.0.1", 0), server.Handler)
        browser.assert_called_once_with("http://127.0.0.1:48834/")
        bound.serve_forever.assert_called_once()



if __name__ == "__main__":
    unittest.main()
