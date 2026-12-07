"""Load Windows CUI settings and invoke the shared pipeline."""

import argparse
import os
from pathlib import Path
import sys
import tomllib

import ndlocr_pipeline as pipeline
from pipeline_console import PipelineConsole

CONFIG_NAME = "pipeline_config.windows.toml"
CONFIG_KEYS = {*pipeline.PROCESSING_DEFAULTS, "ENGINE_ROOT",
               "PIPELINE_ASSUME_LM_READY", "PIPELINE_ADOPT_VERIFIED_LEGACY_STAGE3"}


def read_config(path: Path) -> dict[str, str]:
    config = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    settings = {}
    for key, value in config.items():
        if key == "LLM_API_KEY":
            raise ValueError("Set LLM_API_KEY in the environment.")
        if key not in CONFIG_KEYS or not isinstance(value, (str, int, float)):
            raise ValueError(f"Unsupported Windows pipeline setting: {key}")
        settings[key] = str(int(value)) if isinstance(value, bool) else str(value)
    return settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--check-lm", action="store_true")
    args, pipeline_args = parser.parse_known_args(argv)
    if args.check_lm and pipeline_args:
        parser.error("--check-lm may only be combined with --config")

    try:
        config = args.config or Path(__file__).with_name(CONFIG_NAME)
        if args.config or config.exists():
            for key, value in read_config(config).items():
                os.environ.setdefault(key, value)
        # urllib on Windows can use the registry's proxy configuration.
        # Keep requests to the local API local while honoring existing exclusions.
        exclusions = os.environ.get("no_proxy") or os.environ.get("NO_PROXY", "")
        os.environ["NO_PROXY"] = ",".join(filter(None, (exclusions, "localhost", "127.0.0.1", "::1")))
        if args.check_lm:
            settings = pipeline.processing_settings()
            url, expected = settings["LLM_BASE_URL"], settings["LLM_MODEL"]
            model = pipeline.lm_preflight(url, expected)
            if expected != "auto" and model not in pipeline.loaded_vision_models(url):
                raise RuntimeError(f"LM Studio で画像入力に対応したモデルをロードしてください: {model}")
            print(f"[OK] LM Studio: {pipeline.redact(model)}")
            return 0
        return pipeline.cli(pipeline_args)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"ERROR: {pipeline.redact(str(error))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stdout = PipelineConsole(sys.stdout)
    raise SystemExit(main())
