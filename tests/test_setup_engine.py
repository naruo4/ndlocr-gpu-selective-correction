import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import setup_engine as setup


class EngineSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.upstream = self.directory / "upstream"
        self.upstream.mkdir()
        setup.git(self.upstream, "init", "--quiet")
        self.source = self.upstream / setup.OCR_SOURCE
        self.source.parent.mkdir()
        self.clean = b"line one\nline two\n"
        self.cuda = b"line cuda\nline two\n"
        self.pdfium = b"line cuda\nline pdfium\n"
        self.source.write_bytes(self.clean)
        (self.source.parent / "model_download.py").write_text(
            """
from hashlib import sha256
from pathlib import Path
import os
MODEL = b"test model"
MODELS = {"test": ("model.onnx", sha256(MODEL).hexdigest())}
def _sha256(path):
    return sha256(path.read_bytes()).hexdigest()
def get_model_path(name, expected, bundled):
    variable = "LOCALAPPDATA" if os.name == "nt" else "XDG_CACHE_HOME"
    path = Path(os.environ[variable]) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MODEL)
    return path
""",
            encoding="utf-8",
        )
        commit = self.commit_source()
        self.patches = [self.build_patch("cuda", self.cuda), self.build_patch("pdfium", self.pdfium)]
        settings = patch.multiple(setup, UPSTREAM=str(self.upstream), COMMIT=commit, PATCHES=self.patches)
        settings.start()
        self.addCleanup(settings.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        self.engine = self.directory / "日本語 setup" / "engine"

    def commit_source(self):
        setup.git(self.upstream, "add", ".")
        setup.git(self.upstream, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                  "commit", "--quiet", "-m", "Fixture")
        return setup.git(self.upstream, "rev-parse", "HEAD")

    def build_patch(self, name, content):
        self.source.write_bytes(content)
        diff = setup.git(self.upstream, "diff", "--full-index", "--", setup.OCR_SOURCE.as_posix())
        path = self.directory / f"{name}.patch"
        path.write_bytes((diff + "\n").encode().replace(b"\n", b"\r\n"))
        self.commit_source()
        return path

    def test_checkout_patches_and_model_are_reusable(self):
        args = ["--engine-root", str(self.engine)]
        self.assertEqual(setup.main(args), 0)
        self.assertEqual((self.engine / setup.OCR_SOURCE).read_bytes(), self.pdfium)
        self.assertEqual(setup.git(self.engine, "config", "--local", "core.autocrlf"), "false")
        model = self.engine / "src/model/model.onnx"
        self.assertEqual(model.read_bytes(), b"test model")
        self.assertEqual(setup.main(args), 0)
        model.write_bytes(b"user content")
        with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
            setup.install_models(self.engine)
        self.assertEqual(model.read_bytes(), b"user content")

    def test_resumes_known_intermediate_crlf_checkout(self):
        setup.checkout_engine(self.engine)
        source = self.engine / setup.OCR_SOURCE
        source.write_bytes(self.cuda.replace(b"\n", b"\r\n"))
        setup.patch_engine(self.engine)
        self.assertEqual(source.read_bytes(), self.pdfium)

    def test_bad_patch_result_preserves_original_source(self):
        setup.checkout_engine(self.engine)
        source = self.engine / setup.OCR_SOURCE
        data = self.patches[-1].read_bytes().replace(b"+line pdfium", b"+bad content")
        self.patches[-1].write_bytes(data)
        with self.assertRaisesRegex(RuntimeError, "Unexpected Git blob after patching"):
            setup.patch_engine(self.engine)
        self.assertEqual(source.read_bytes(), self.clean)

    def test_preserves_local_source_changes(self):
        setup.checkout_engine(self.engine)
        source = self.engine / setup.OCR_SOURCE
        source.write_bytes(b"local changes\n")
        with self.assertRaisesRegex(RuntimeError, "Unexpected changes"):
            setup.patch_engine(self.engine)
        self.assertEqual(source.read_bytes(), b"local changes\n")


if __name__ == "__main__":
    unittest.main()
