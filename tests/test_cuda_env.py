"""Check that NVIDIA runtime wheels are found in a clean shell."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PIPELINE"))
import ndlocr_pipeline as pipeline


class CudaEnvTests(unittest.TestCase):
    def test_all_runtime_wheel_library_directories_are_added(self):
        with tempfile.TemporaryDirectory() as td:
            site_dir = Path(td) / "site-packages"
            components = ("cudnn", "cublas", "cuda_nvrtc", "cuda_runtime",
                          "curand", "cufft", "nvjitlink")
            paths = [site_dir / "nvidia" / component / "lib" for component in components]
            for path in paths:
                path.mkdir(parents=True)
            with patch.object(pipeline.site, "getsitepackages", return_value=[str(site_dir)]):
                with patch.dict(os.environ, {}, clear=True):
                    env = pipeline.cuda_env()
                self.assertTrue(set(map(str, paths)).issubset(env["LD_LIBRARY_PATH"].split(":")))

    def test_existing_user_search_path_is_preserved_without_duplicates(self):
        with tempfile.TemporaryDirectory() as td:
            lib = Path(td) / "nvidia" / "curand" / "lib"
            lib.mkdir(parents=True)
            with patch.object(pipeline.site, "getsitepackages", return_value=[td]):
                with patch.dict(os.environ, {"LD_LIBRARY_PATH": f"/custom/cuda:{lib}"}, clear=True):
                    parts = pipeline.cuda_env()["LD_LIBRARY_PATH"].split(":")
            self.assertEqual(parts[0], "/custom/cuda")
            self.assertEqual(parts.count(str(lib)), 1)


if __name__ == "__main__":
    unittest.main()
