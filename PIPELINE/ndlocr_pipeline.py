#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack, nullcontext
from contextvars import ContextVar
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

import platform_runtime as runtime
from platform_runtime import cuda_env

# A dedicated GUI worker sets this for its run. The CUI uses the default.
RUN_CONTROL: ContextVar[Any | None] = ContextVar("run_control", default=None)

VERSION = "full-pipeline-v1.4-pdfium"
APP_ROOT = Path(__file__).resolve().parent.parent
LLM_BASE_URL_DEFAULT = "http://127.0.0.1:1234/v1"
LLM_MODEL_DEFAULT = "auto"
PROCESSING_DEFAULTS = {
    "PDF_DPI": "300",
    "LLM_BASE_URL": LLM_BASE_URL_DEFAULT,
    "LLM_MODEL": LLM_MODEL_DEFAULT,
    "LLM_REASONING_EFFORT": "",
    "LLM_BATCH_LINES": "70",
    "LLM_BATCH_OVERLAP": "0",
    "LLM_TIMEOUT": "120",
    "LLM_RETRIES": "1",
    "LLM_TEMPERATURE": "0",
    "LLM_MAX_TOKENS": "512",
    "RULE_THRESHOLD": "2.0",
    "CONTEXT_CROP_MARGIN": "35",
    "LLM_MAX_TOKENS_STAGE2_V2": "512",
    "LLM_TIMEOUT_STAGE2": "180",
    "LLM_RETRIES_STAGE2_V2": "1",
    "STAGE3_DOMINANT_IMAGE_COVERAGE": "0.90",
    "STAGE3_VISUAL_SAMPLE_DPI": "96",
}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_json(path: Path, obj: Any, *, new_file: bool = False) -> None:
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    runtime.atomic_write_bytes(path, data, new_file=new_file)


def load_json(path: Path) -> Any:
    with runtime.open_shared_text(path) as f:
        return json.load(f)


def natural_key(p: Path) -> list[Any]:
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", p.name)]


def bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def redact(text: str, key: str | None = None) -> str:
    if key is None:
        key = os.getenv("LLM_API_KEY", "")
    return text.replace(key, "[redacted]") if key else text


def notify_phase(phase: str, **details: Any) -> None:
    if control := RUN_CONTROL.get():
        control.phase(phase, **details)


def notify_result(pdf: Path, report: dict[str, Any] | None = None, error: str = "") -> None:
    if control := RUN_CONTROL.get():
        control.result(pdf, report, error)


def run_logged(cmd: list[str], log_path: Path, env: dict[str, str], cwd: Path | None = None) -> None:
    key = env.get("LLM_API_KEY", "")
    display = redact(runtime.format_command(cmd), key)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    runtime.check_managed_path(log_path.parent, log_path)
    print(f"$ {display}", flush=True)
    control = RUN_CONTROL.get()
    cancel_requested = control.child_cancel_requested if control and sys.platform == "win32" else None
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"\n[{now_iso()}] $ {display}\n")
        log.flush()
        with runtime.logged_process(
            control.child_command(cmd) if control else cmd, cwd=cwd, env=env,
            own_process_group=control is not None,
            lock_token=control.lock_token if control else None,
            cancel_requested=cancel_requested,
        ) as (proc, lines), (control.watch_child(proc) if control else nullcontext()):
            for line in lines:
                line = redact(line, key)
                print(line, end="", flush=True)
                log.write(line)
            rc = runtime.wait_for_exit(proc, cancel_requested=cancel_requested)
        log.write(f"[{now_iso()}] exit={rc}\n")
        log.flush()
    if rc != 0:
        raise subprocess.CalledProcessError(rc, display)


def read_json_maybe(path: Path) -> dict[str, Any] | None:
    try:
        obj = load_json(path)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def inspect_pdf_pages(py: Path, pdf: Path) -> int:
    code = "import pypdfium2 as pdfium,sys; d=pdfium.PdfDocument(sys.argv[1]); print(len(d)); d.close()"
    out = runtime.capture_text([str(py), "-c", code, str(pdf)]).strip()
    return int(out)


def verify_ndlocr_outputs(py: Path, input_pdf: Path, json_path: Path, text_pdf: Path) -> dict[str, Any]:
    if not json_path.is_file() or not text_pdf.is_file():
        return {"ok": False, "reason": "missing_json_or_text_pdf"}
    try:
        obj = load_json(json_path)
        contents = obj.get("contents")
        if not isinstance(contents, list):
            return {"ok": False, "reason": "json_missing_contents"}
        src_pages = inspect_pdf_pages(py, input_pdf)
        text_pages = inspect_pdf_pages(py, text_pdf)
        json_pages = len(contents)
        lines = sum(len(p) for p in contents if isinstance(p, list))
        ok = src_pages == json_pages == text_pages
        return {
            "ok": ok,
            "input_pages": src_pages,
            "json_pages": json_pages,
            "searchable_pdf_pages": text_pages,
            "ocr_lines": lines,
            "reason": None if ok else "page_count_mismatch",
        }
    except Exception as exc:
        return {"ok": False, "reason": f"verification_error:{exc}"}


def lm_models_document(url: str, *, api_key=None, open_url=None) -> dict[str, Any]:
    key = os.getenv("LLM_API_KEY", "lm-studio") if api_key is None else api_key
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"} if key else {})
    try:
        with (open_url or urllib.request.urlopen)(req, timeout=8) as response:
            data = json.load(response)
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(redact(f"モデル一覧を取得できません: {url}: {exc}", key)) from None
    if not isinstance(data, dict):
        raise RuntimeError(f"モデル一覧のレスポンス形式が不正です: {url}")
    return data


def loaded_vision_models(base_url: str, *, api_key=None, open_url=None) -> set[str]:
    # /v1/models may include downloaded models that are not loaded.
    url = base_url.removesuffix("/v1") + "/api/v1/models"
    models = lm_models_document(url, api_key=api_key, open_url=open_url).get("models")
    if not isinstance(models, list):
        raise RuntimeError("自動選択にはLM Studioの /api/v1/models が必要です。")
    ids = set()
    for model in models:
        if not isinstance(model, dict) or (model.get("capabilities") or {}).get("vision") is not True:
            continue
        for instance in model.get("loaded_instances") or []:
            if isinstance(instance, dict) and isinstance(instance.get("id"), str) and instance["id"]:
                ids.add(instance["id"])
    return ids


def loaded_vision_model(base_url: str, *, api_key=None, open_url=None) -> str:
    ids = loaded_vision_models(base_url, api_key=api_key, open_url=open_url)
    if not ids:
        raise RuntimeError("LM Studioで画像入力対応のモデルを1つロードしてください。")
    if len(ids) != 1:
        raise RuntimeError(redact(f"画像対応モデルが複数ロードされています。使うモデルを1つだけ残してください: {', '.join(sorted(ids))}", api_key))
    return next(iter(ids))


def lm_preflight(base_url: str, expected_model: str, *, api_key=None, open_url=None) -> str:
    if expected_model == "auto":
        return loaded_vision_model(base_url, api_key=api_key, open_url=open_url)
    obj = lm_models_document(base_url + "/models", api_key=api_key, open_url=open_url)
    ids = {str(x["id"]) for x in obj.get("data", []) if isinstance(x, dict) and x.get("id")}
    if expected_model not in ids:
        raise RuntimeError(redact(f"指定モデル {expected_model!r} がAPIにありません。available={sorted(ids)}", api_key))
    return expected_model


def fingerprint(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def ocr_dependency_versions() -> dict[str, str]:
    # Track PDF/XML, OCR configuration, reading order, progress and image-processing dependencies.
    # Use installed versions, not just the requirements file, to identify caches.
    return {name: package_version(name) for name in (
        "pypdf", "Pillow", "lxml", "reportlab", "PyYAML", "networkx", "tqdm",
        "numpy", "opencv-python-headless",
    )}


def ocr_cache_fingerprint(pdf_dpi: str, model_defs: Any, engine_hashes: dict[str, str],
                          pdfium_versions: str, dependencies: dict[str, str]) -> str:
    return fingerprint("ocr-v3", pdf_dpi, model_defs, engine_hashes, pdfium_versions, dependencies)


def bind_llm_model(preflight: dict[str, Any], model: str) -> dict[str, Any]:
    settings = {**preflight["settings"], "LLM_MODEL": model}
    code = preflight["stage_code_hashes"]
    stage1 = fingerprint("stage1-v1", preflight["ocr_fingerprint"], code["stage1"], {
        key: settings[key] for key in (
            "LLM_BASE_URL", "LLM_MODEL", "LLM_REASONING_EFFORT", "LLM_BATCH_LINES",
            "LLM_BATCH_OVERLAP", "LLM_TIMEOUT", "LLM_RETRIES", "LLM_TEMPERATURE",
            "LLM_MAX_TOKENS", "RULE_THRESHOLD", "CONTEXT_CROP_MARGIN",
        )
    })
    stage2 = fingerprint("stage2-v1", stage1, code["stage2"], {
        key: settings[key] for key in (
            "LLM_MAX_TOKENS_STAGE2_V2", "LLM_TIMEOUT_STAGE2", "LLM_RETRIES_STAGE2_V2",
        )
    })
    final = fingerprint("stage3-v1", stage2, code["stage3"], {
        key: settings[key] for key in ("STAGE3_DOMINANT_IMAGE_COVERAGE", "STAGE3_VISUAL_SAMPLE_DPI")
    })
    return {
        **preflight, "settings": settings, "fingerprint": final,
        "stage1_fingerprint": stage1, "stage2_fingerprint": stage2,
    }


def bind_ocr_result(preflight: dict[str, Any], ocr: dict[str, Any]) -> dict[str, Any]:
    # Bind downstream results to the actual OCR bytes, as well as engine/model settings.
    return {
        **preflight,
        "ocr_result": ocr,
        "fingerprint": fingerprint(preflight["fingerprint"], ocr["json_sha256"], ocr["raw_txt_sha256"]),
        "stage1_fingerprint": fingerprint(preflight["stage1_fingerprint"], ocr["json_sha256"]),
        "stage2_fingerprint": fingerprint(preflight["stage2_fingerprint"], ocr["json_sha256"]),
    }


def processing_settings() -> dict[str, str]:
    settings = {name: os.getenv(name, default) for name, default in PROCESSING_DEFAULTS.items()}
    settings["LLM_MODEL"] = settings["LLM_MODEL"].strip() or LLM_MODEL_DEFAULT
    settings["LLM_BASE_URL"] = settings["LLM_BASE_URL"].rstrip("/")
    url = urllib.parse.urlsplit(settings["LLM_BASE_URL"])
    if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None or url.query or url.fragment:
        raise ValueError("LLM_BASE_URL must be an HTTP(S) API base URL without credentials, query or fragment.")
    if url.path.endswith(("/chat/completions", "/models")):
        raise ValueError("LLM_BASE_URL must end at the API base, for example http://127.0.0.1:1234/v1.")
    return settings


def system_preflight(engine_root: Path, pipeline_dir: Path) -> dict[str, Any]:
    py = sys.executable
    ocr = engine_root / "src/ocr.py"
    if not ocr.is_file():
        raise RuntimeError(f"NDLOCR本体がありません: {ocr}")
    stages = [
        pipeline_dir / "stages/stage0.py",
        pipeline_dir / "stages/stage1_v1_4.py",
        pipeline_dir / "stages/stage2_v2.py",
        pipeline_dir / "stages/stage3_v1_4.py",
        pipeline_dir / "stages/pdf_backend.py",
        pipeline_dir / "stages/llm_response.py",
    ]
    missing = [str(p) for p in stages if not p.is_file()]
    if missing:
        raise RuntimeError(f"pipeline stage files missing: {missing}")

    module_check = "import onnxruntime,pypdfium2,PIL,reportlab,pypdf,cv2,lxml,networkx,yaml,tqdm"
    runtime.run_checked([str(py), "-c", module_check])
    pdfium_versions = runtime.capture_text(
        [str(py), "-c", (
            "import pypdfium2 as p; "
            "print(str(p.PYPDFIUM_INFO), str(p.PDFIUM_INFO))"
        )],
    ).strip()
    if not pdfium_versions.startswith("5."):
        raise RuntimeError(
            f"pypdfium2 v5 is required (installed: {pdfium_versions}). "
            "Install PIPELINE/requirements-pipeline.txt and rerun scripts/setup_engine.sh."
        )
    print(f"PDFium : {pdfium_versions}")
    dependency_versions = ocr_dependency_versions()
    print("OCR deps: " + ", ".join(f"{name}={value}" for name, value in dependency_versions.items()))
    providers = runtime.capture_text(
        [str(py), "-c", "import onnxruntime as o;print(','.join(o.get_available_providers()))"],
    ).strip()
    if "CUDAExecutionProvider" not in providers:
        raise RuntimeError(f"CUDAExecutionProviderがありません: {providers}")

    model_defs = verify_engine_models(ocr)

    settings = processing_settings()
    engine_files = [
        *ocr.parent.glob("*.py"),
        *(ocr.parent / "config").glob("*"),
        *(ocr.parent / "reading_order").rglob("*.py"),
    ]
    engine_hashes = {
        path.relative_to(ocr.parent).as_posix(): sha256_file(path)
        for path in engine_files if path.is_file()
    }
    stage_hashes = {path.name: sha256_file(path) for path in stages}
    preflight = {
        "python": py, "ocr": ocr, "engine_root": engine_root, "providers": providers,
        "settings": settings,
        "ocr_fingerprint": ocr_cache_fingerprint(
            settings["PDF_DPI"], model_defs, engine_hashes, pdfium_versions, dependency_versions,
        ),
        "stage_code_hashes": {
            "stage1": [stage_hashes[name] for name in (
                "stage0.py", "stage1_v1_4.py", "pdf_backend.py", "llm_response.py",
            )],
            "stage2": [stage_hashes[name] for name in ("stage2_v2.py", "pdf_backend.py", "llm_response.py")],
            "stage3": [stage_hashes["stage3_v1_4.py"]],
        },
    }
    return bind_llm_model(preflight, settings["LLM_MODEL"])


def verify_engine_models(ocr: Path) -> dict:
    model_defs = runpy.run_path(str(ocr.with_name("model_download.py")))["MODELS"]
    for name, expected in model_defs.values():
        model = ocr.parent / "model" / name
        if not model.is_file() or sha256_file(model) != expected:
            raise RuntimeError(f"OCRモデルが見つからないか、SHA-256が一致しません: {model}")
    return model_defs


def wait_for_lm_handoff(base_url: str, expected: str) -> str:
    print("\n" + "=" * 68)
    print(" NDLOCR GPU phase complete")
    print("=" * 68)
    print("NDLOCRプロセスは終了しており、NDLOCR側のGPUコンテキストは解放済みです。")
    if control := RUN_CONTROL.get():
        model = control.wait_for_lm(base_url, expected)
        print(f"[OK] 校正API ready: {redact(model)}")
        return model
    auto = bool_env("PIPELINE_ASSUME_LM_READY", False)
    interactive = sys.stdin.isatty() and not auto

    while True:
        try:
            model = lm_preflight(base_url, expected)
            print(f"[OK] LM Studio ready: {model}")
            return model
        except RuntimeError as exc:
            if not interactive:
                raise
            print(f"[WAIT] {exc}")

        if expected == "auto":
            print("LM Studioで使いたい画像入力対応のモデルを1つだけロードしてください。")
        else:
            print(f"LM Studioでモデル {expected} をロードしてください。")
        try:
            input("\nLM Studioでモデルをロードできたら Enter で再開します... ")
        except EOFError:
            interactive = False


def job_key(input_pdf: Path, input_hash: str, fingerprint: str) -> str:
    identity = json.dumps([input_pdf.name, input_hash, fingerprint])
    return hashlib.sha256(identity.encode()).hexdigest()


def select_job_output_dir(output_dir: Path, stem: str, key: str) -> Path:
    """Choose a stable directory without replacing another run's files."""
    report_path = output_dir / f"{stem}_pipeline_report.json"
    runtime.check_managed_path(output_dir, report_path)
    report = read_json_maybe(report_path)
    if report and report.get("job_key") == key:
        return output_dir

    separate = output_dir / f"{stem}__{key[:12]}"
    suffixes = ("_raw.txt", "_corrected.json", "_corrected.txt", "_corrected.pdf", "_validation_report.txt")
    occupied = report_path.exists() or any((output_dir / f"{stem}{suffix}").exists() for suffix in suffixes)
    if runtime.is_redirected_path(separate):
        raise FileExistsError(f"The run output directory is a symlink or junction: {separate}")
    return separate if occupied or separate.exists() else output_dir


def lock_directory(directory: Path, locks: ExitStack) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / ".ndlocr.lock"
    runtime.check_managed_path(directory, lock_path)
    token = locks.enter_context(runtime.try_file_lock(lock_path))
    if token is None:
        raise RuntimeError(f"別のパイプラインが使用中です: {directory}")


def processing_cache_dir(preflight: dict[str, Any], stage: str, input_pdf: Path, input_hash: str) -> Path:
    key = job_key(input_pdf, input_hash, preflight[f"{stage}_fingerprint"])
    work_dir = preflight["work_dir"]
    cache_dir = work_dir / ".cache" / stage / key
    runtime.check_managed_path(work_dir, cache_dir)
    return cache_dir


def prepare_ndlocr_one(input_pdf: Path, input_hash: str, preflight: dict[str, Any]) -> dict[str, Any]:
    """Cache raw OCR independently of the LLM, PDF export and output directories."""
    work_root = processing_cache_dir(preflight, "ocr", input_pdf, input_hash)
    stem = input_pdf.stem
    state_path = work_root / "checkpoint.json"
    out = work_root / "NDLOCR" / "output"
    runtime.check_managed_path(work_root, state_path)
    runtime.check_managed_path(work_root, out)
    runtime.check_managed_path(work_root, work_root / "logs")
    ndl_json = out / f"{stem}.json"
    ndl_text_pdf = out / f"{stem}_text.pdf"
    raw_txt = out / f"{stem}.txt"
    artifacts = {"json": ndl_json, "searchable_pdf": ndl_text_pdf, "raw_txt": raw_txt}
    for path in artifacts.values():
        runtime.check_managed_path(out, path)
    previous = read_json_maybe(state_path) or {}
    if (
        previous.get("status") == "OK"
        and previous.get("input_sha256") == input_hash
        and previous.get("ocr_fingerprint") == preflight["ocr_fingerprint"]
        and all(path.is_file() and sha256_file(path) == previous.get(f"{name}_sha256")
                for name, path in artifacts.items())
    ):
        print(f"[RESUME] NDLOCR verified: {input_pdf.name}")
        return {**previous, **{name: str(path) for name, path in artifacts.items()}}

    # OCR writes several files non-atomically. Promote the directory only after validation.
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ocr-", dir=out.parent) as tmp:
        staging = Path(tmp)
        print(f"\n=== NDLOCR CUDA: {input_pdf.name} ===")
        ocr_args = [
            "--sourcepdf", str(input_pdf),
            "--output", str(staging), "--device", "cuda", "--require-cuda",
            "--no-pdf-page-output", "--pdf-dpi", preflight["settings"]["PDF_DPI"],
        ]
        command = runtime.cuda_ocr_command(preflight["python"], preflight["ocr"], ocr_args)
        run_logged(command, work_root / "logs/00_ndlocr.log", cuda_env(), cwd=preflight["engine_root"])
        check = verify_ndlocr_outputs(Path(preflight["python"]), input_pdf, staging / ndl_json.name, staging / ndl_text_pdf.name)
        if not check.get("ok") or not (staging / raw_txt.name).is_file():
            raise RuntimeError(f"NDLOCR output validation failed: {check}")
        # Stage 3 writes a final newline after joining all pages with blank lines.
        with (staging / raw_txt.name).open("a", encoding="utf-8") as raw:
            raw.write("\n")
        if sha256_file(input_pdf) != input_hash:
            raise RuntimeError(f"Input PDF changed while OCR was running: {input_pdf}")
        out.mkdir(exist_ok=True)
        for path in staging.iterdir():
            target = out / path.name
            runtime.check_managed_path(out, target)
            path.replace(target)

    checkpoint = {
        "status": "OK", "at": now_iso(), "input_sha256": input_hash, "verification": check,
        "ocr_fingerprint": preflight["ocr_fingerprint"],
        **{name: str(path) for name, path in artifacts.items()},
        **{f"{name}_sha256": sha256_file(path) for name, path in artifacts.items()},
    }
    atomic_json(state_path, checkpoint)
    return checkpoint


def is_supported_stage3_version(version: Any) -> bool:
    """Accept known legacy versions and all compatible Stage3 v1.4 PDFium patch builds."""
    if version in {"stage3-v1.1", "stage3-v1.2", "stage3-v1.3"}:
        return True
    return isinstance(version, str) and version.startswith("stage3-v1.4-pdfium")


def stage3_verification_issues(stage3_dir: Path, input_pdf: Path, input_hash: str) -> list[str]:
    required = [
        stage3_dir / f"{input_pdf.stem}_corrected.json",
        stage3_dir / f"{input_pdf.stem}_corrected.txt",
        stage3_dir / f"{input_pdf.stem}_corrected.pdf",
        stage3_dir / "pdf_validation.json",
        stage3_dir / "pdf_inspection.json",
        stage3_dir / "apply_report.json",
        stage3_dir / "validation_report.txt",
    ]
    issues: list[str] = []
    missing = [p.name for p in required if not p.is_file()]
    if missing:
        return [f"missing Stage3 artifacts: {', '.join(missing)}"]

    validation = read_json_maybe(stage3_dir / "pdf_validation.json") or {}
    if validation.get("status") != "OK":
        issues.append(f"pdf_validation status={validation.get('status')!r}, expected 'OK'")

    inspection = read_json_maybe(stage3_dir / "pdf_inspection.json") or {}
    inspection_version = inspection.get("version")
    if not is_supported_stage3_version(inspection_version):
        issues.append(f"unsupported pdf_inspection version={inspection_version!r}")
    candidates = inspection.get("candidates") or []
    if not any(isinstance(c, dict) and c.get("sha256") == input_hash for c in candidates):
        issues.append("pdf_inspection does not contain the current INPUT SHA-256")

    apply = read_json_maybe(stage3_dir / "apply_report.json") or {}
    apply_version = apply.get("version")
    if not is_supported_stage3_version(apply_version):
        issues.append(f"unsupported apply_report version={apply_version!r}")
    if apply.get("status") != "APPLIED_OK":
        issues.append(f"apply_report status={apply.get('status')!r}, expected 'APPLIED_OK'")

    # Verify final artifact hashes when reports provide them.
    pdf_hash = validation.get("published_pdf_sha256")
    if pdf_hash and sha256_file(required[2]) != pdf_hash:
        issues.append("corrected PDF SHA-256 differs from pdf_validation.json")
    cj_hash = apply.get("corrected_json_sha256")
    ct_hash = apply.get("corrected_txt_sha256")
    if cj_hash and sha256_file(required[0]) != cj_hash:
        issues.append("corrected JSON SHA-256 differs from apply_report.json")
    if ct_hash and sha256_file(required[1]) != ct_hash:
        issues.append("corrected TXT SHA-256 differs from apply_report.json")
    return issues


def stage3_complete_for_input(stage3_dir: Path, input_pdf: Path, input_hash: str) -> bool:
    return not stage3_verification_issues(stage3_dir, input_pdf, input_hash)


def precheck_publish(pairs: list[tuple[Path, Path]]) -> None:
    for src, dst in pairs:
        if not src.is_file():
            raise FileNotFoundError(f"publish source missing: {src}")
        if dst.exists() and sha256_file(src) != sha256_file(dst):
            raise FileExistsError(
                f"OUTPUTに同名の別内容ファイルがあります。上書きしません: {dst}\n"
                "既存OUTPUTを退避するか、入力PDF名を変更してください。"
            )


def atomic_publish(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        if sha256_file(src) == sha256_file(dst):
            print(f"[SKIP] same output exists: {dst}")
            return
        raise FileExistsError(f"Refusing overwrite: {dst}")
    fd, tmp = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        if sha256_file(src) != sha256_file(Path(tmp)):
            raise RuntimeError(f"copy hash mismatch: {src} -> {dst}")
        runtime.publish_new_file(Path(tmp), dst)
    except Exception:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def publish_stage3(stage3_dir: Path, output_dir: Path, stem: str, report: dict[str, Any], raw_txt: Path | None = None) -> dict[str, str]:
    src_json = stage3_dir / f"{stem}_corrected.json"
    src_txt = stage3_dir / f"{stem}_corrected.txt"
    src_pdf = stage3_dir / f"{stem}_corrected.pdf"
    src_validation = stage3_dir / "validation_report.txt"
    dst_json = output_dir / f"{stem}_corrected.json"
    dst_txt = output_dir / f"{stem}_corrected.txt"
    dst_pdf = output_dir / f"{stem}_corrected.pdf"
    dst_validation = output_dir / f"{stem}_validation_report.txt"
    pairs = [(src_json, dst_json), (src_txt, dst_txt), (src_pdf, dst_pdf), (src_validation, dst_validation)]
    if raw_txt is not None:
        pairs.append((raw_txt, output_dir / f"{stem}_raw.txt"))
    for _, dest in pairs:
        runtime.check_managed_path(output_dir, dest)
    precheck_publish(pairs)
    for src, dst in pairs:
        atomic_publish(src, dst)
    outputs = {
        "corrected_json": str(dst_json),
        "corrected_txt": str(dst_txt),
        "corrected_pdf": str(dst_pdf),
        "validation_report": str(dst_validation),
    }
    if raw_txt is not None:
        outputs["raw_txt"] = str(output_dir / f"{stem}_raw.txt")
    report["outputs"] = {k: {"path": v, "sha256": sha256_file(Path(v))} for k, v in outputs.items()}
    return outputs


def record_completion(
    stage3_dir: Path,
    output_dir: Path,
    stem: str,
    report: dict[str, Any],
    state_path: Path,
    state: dict[str, Any],
    raw_txt: Path | None = None,
) -> dict[str, Any]:
    if raw_txt is not None:
        expected = state.get("stages", {}).get("ndlocr", {}).get("raw_txt_sha256")
        if not raw_txt.is_file() or sha256_file(raw_txt) != expected:
            raise RuntimeError(f"The raw OCR text is missing or changed: {raw_txt}")
    stage2 = state.get("stages", {}).get("stage2_v2_0")
    if stage2:
        unresolved = stage2.get("unresolved", [])
        report["correction_status"] = "PARTIAL" if unresolved else "COMPLETE"
        report["unresolved"] = unresolved
    with runtime.protect_publication():
        publish_stage3(stage3_dir, output_dir, stem, report, raw_txt)
        report_path = output_dir / f"{stem}_pipeline_report.json"
        if not report_path.exists():
            atomic_json(report_path, report, new_file=True)
        state.update(status="COMPLETE", completed_at=now_iso(), outputs=report["outputs"])
        atomic_json(state_path, state)
    return report


def process_one(input_pdf: Path, base: Path, pipeline_dir: Path, preflight: dict[str, Any], expected_hash: str) -> dict[str, Any]:
    input_pdf = input_pdf.resolve()
    stem = input_pdf.stem
    input_hash = sha256_file(input_pdf)
    if input_hash != expected_hash:
        raise RuntimeError(f"Input PDF changed after the OCR phase: {input_pdf}")
    key = job_key(input_pdf, input_hash, preflight["fingerprint"])
    work_dir = preflight["work_dir"]
    work_root = work_dir / key
    logs = work_root / "logs"
    state_path = work_root / "pipeline_state.json"
    for path in (state_path, logs, work_root / "STAGE0", work_root / "STAGE1" / stem,
                 work_root / "STAGE2" / stem, work_root / "STAGE3" / stem):
        runtime.check_managed_path(work_dir, path)
    output_dir = preflight["output_dir"]
    report_path = output_dir / f"{stem}_pipeline_report.json"
    runtime.check_managed_path(output_dir, report_path)
    if report_path.exists():
        old = read_json_maybe(report_path)
        if not old or old.get("job_key") != key:
            raise FileExistsError(f"OUTPUT already contains a different run: {report_path}. Use --output-dir.")
    py = Path(preflight["python"])
    settings = preflight["settings"]
    ocr = preflight.get("ocr_result")
    raw_txt = Path(ocr["raw_txt"]) if ocr else None
    stage0 = pipeline_dir / "stages/stage0.py"
    stage1 = pipeline_dir / "stages/stage1_v1_4.py"
    stage2 = pipeline_dir / "stages/stage2_v2.py"
    stage3 = pipeline_dir / "stages/stage3_v1_4.py"

    state = read_json_maybe(state_path) or {
        "pipeline_version": VERSION,
        "input_pdf": str(input_pdf),
        "input_sha256": input_hash,
        "started_at": now_iso(),
        "status": "RUNNING",
        "stages": {},
    }
    if state.get("input_sha256") != input_hash:
        raise RuntimeError(f"work state hash mismatch: {state_path}")
    if ocr:
        state["stages"]["ndlocr"] = ocr
    work_root.mkdir(parents=True, exist_ok=True)
    state["status"] = "RUNNING"
    state["last_started_at"] = now_iso()
    atomic_json(state_path, state)

    # Fast path for a previously completed integrated job. Validate against the
    # exact current INPUT hash before trusting any existing final artifact.
    integrated_stage3 = work_root / "STAGE3" / stem
    if stage3_complete_for_input(integrated_stage3, input_pdf, input_hash):
        print(f"[RESUME] verified completed integrated Stage3: {integrated_stage3}")
        report = {
            "pipeline_version": VERSION,
            "status": "COMPLETE",
            "input_pdf": str(input_pdf),
            "input_sha256": input_hash,
            "job_key": key,
            "fingerprint": preflight["fingerprint"],
            "work_root": str(work_root),
            "completed_at": now_iso(),
            "source": "verified_integrated_stage3",
            "llm_model": settings["LLM_MODEL"],
            "stage3_dir": str(integrated_stage3),
            "stages": state.get("stages", {}),
        }
        notify_phase("validating", pdf=input_pdf)
        return record_completion(integrated_stage3, output_dir, stem, report, state_path, state, raw_txt)

    # Safe adoption of a previously completed manual Stage3 v1.1/v1.3 run.
    legacy_stage3 = base / "LLM/STAGE3" / stem
    if bool_env("PIPELINE_ADOPT_VERIFIED_LEGACY_STAGE3") and stage3_complete_for_input(legacy_stage3, input_pdf, input_hash):
        print(f"[OK] verified legacy Stage3 found: {legacy_stage3}")
        report = {
            "pipeline_version": VERSION,
            "status": "COMPLETE",
            "input_pdf": str(input_pdf),
            "input_sha256": input_hash,
            "completed_at": now_iso(),
            "job_key": key,
            "fingerprint": preflight["fingerprint"],
            "source": "verified_legacy_stage3",
            "stage3_dir": str(legacy_stage3),
        }
        state["adopted_legacy_stage3"] = str(legacy_stage3)
        notify_phase("validating", pdf=input_pdf)
        return record_completion(legacy_stage3, output_dir, stem, report, state_path, state)

    if not ocr or ocr.get("status") != "OK":
        raise RuntimeError("NDLOCR checkpoint is missing. Run the OCR phase again.")
    ndl_json = Path(ocr["json"])

    # Stage 0 - kept as an explicit audit stage. Stage1.4 intentionally contains
    # the same verified rule heuristics when forming its union; we do not alter
    # Stage1.4's accepted implementation just to pass a file between them.
    notify_phase("stage0", pdf=input_pdf)
    print("\n=== Stage 0 ===")
    s0_dir = work_root / "STAGE0"
    cmd = [
        str(py), str(stage0), "--json", str(ndl_json), "--pdf", str(input_pdf),
        "--out", str(s0_dir), "--threshold", settings["RULE_THRESHOLD"],
    ]
    run_logged(cmd, logs / "10_stage0.log", os.environ.copy())
    s0 = read_json_maybe(s0_dir / "suspects.json")
    if not s0:
        raise RuntimeError("Stage0 suspects.json missing/invalid")
    state["stages"]["stage0"] = {"status": "OK", "at": now_iso(), "candidates": s0.get("candidate_count"), "dir": str(s0_dir)}
    atomic_json(state_path, state)

    notify_phase("stage1", pdf=input_pdf)
    print("\n=== Stage 1.4 ===")
    s1_dir = work_root / "STAGE1" / stem
    cmd = [
        str(py), str(stage1),
        "--json", str(ndl_json), "--pdf", str(input_pdf), "--out", str(s1_dir),
        "--base-url", settings["LLM_BASE_URL"],
        "--model", settings["LLM_MODEL"],
        "--batch-lines", settings["LLM_BATCH_LINES"],
        "--timeout", settings["LLM_TIMEOUT"],
        "--temperature", settings["LLM_TEMPERATURE"],
        "--max-tokens", settings["LLM_MAX_TOKENS"],
        "--batch-overlap", settings["LLM_BATCH_OVERLAP"],
        "--retries", settings["LLM_RETRIES"],
        "--rule-threshold", settings["RULE_THRESHOLD"],
        "--crop-margin", settings["CONTEXT_CROP_MARGIN"],
    ]
    cache = processing_cache_dir(preflight, "stage1", input_pdf, input_hash)
    run_logged(cmd, logs / "20_stage1.log", {**os.environ, "NDLOCR_STAGE1_CACHE_DIR": str(cache)})
    s1 = read_json_maybe(s1_dir / "suspects_stage1.json")
    if not s1:
        raise RuntimeError("Stage1 suspects_stage1.json missing/invalid")
    # Stage1.4 intentionally recomputes the accepted Stage0-compatible rule set.
    # Verify exact UID parity so Stage0 is not merely ceremonial in the integrated flow.
    s0_rule_uids = {
        f"p{int(c.get('page_number')):04d}_o{int(c.get('line_order')):04d}"
        for c in (s0.get("candidates") or [])
        if c.get("page_number") is not None and c.get("line_order") is not None
    }
    s1_rule_uids = {
        str(c.get("uid"))
        for c in (s1.get("candidates") or [])
        if "rule" in (c.get("origins") or [])
    }
    if s0_rule_uids != s1_rule_uids:
        missing = sorted(s0_rule_uids - s1_rule_uids)[:20]
        extra = sorted(s1_rule_uids - s0_rule_uids)[:20]
        raise RuntimeError(f"Stage0/Stage1 rule-set mismatch: missing={missing} extra={extra}")
    state["stages"]["stage1_v1_4"] = {
        "status": "OK", "at": now_iso(), "candidates": s1.get("merged_candidate_count"),
        "dir": str(s1_dir), "stage0_rule_uid_parity": True,
    }
    atomic_json(state_path, state)

    notify_phase("stage2", pdf=input_pdf)
    print("\n=== Stage 2 v2.0 ===")
    s2_root = work_root / "STAGE2"
    s2_dir = s2_root / stem
    cmd = [
        str(py), str(stage2), str(s1_dir),
        "--stage1-root", str(s1_dir.parent), "--out-root", str(s2_root),
        "--base-url", settings["LLM_BASE_URL"],
        "--model", settings["LLM_MODEL"],
        "--timeout", settings["LLM_TIMEOUT_STAGE2"],
        "--max-tokens", settings["LLM_MAX_TOKENS_STAGE2_V2"],
        "--retries", settings["LLM_RETRIES_STAGE2_V2"],
    ]
    cache = processing_cache_dir(preflight, "stage2", input_pdf, input_hash)
    run_logged(cmd, logs / "30_stage2.log", {**os.environ, "NDLOCR_STAGE2_CACHE_DIR": str(cache)})
    s2 = read_json_maybe(s2_dir / "corrections_stage2_v2.json")
    if not s2 or s2.get("version") != "stage2-v2.0":
        raise RuntimeError("Stage2 corrections_stage2_v2.json missing/invalid")
    actions = {}
    for d in s2.get("decisions", []):
        a = str(d.get("action"))
        actions[a] = actions.get(a, 0) + 1
    unresolved = s2.get("unresolved", [])
    if len(unresolved) != actions.get("UNRESOLVED", 0):
        raise RuntimeError("Stage2 unresolved list does not match its decisions.")
    state["stages"]["stage2_v2_0"] = {
        "status": "PARTIAL" if unresolved else "OK",
        "at": now_iso(), "actions": actions, "dir": str(s2_dir), "unresolved": unresolved,
    }
    atomic_json(state_path, state)

    with runtime.protect_publication():
        notify_phase("stage3", pdf=input_pdf)
        print("\n=== Stage 3 v1.4 (PDFium) ===")
        s3_dir = work_root / "STAGE3" / stem
        # If a previous integrated attempt already completed Stage3, verify it against
        # the exact INPUT hash and skip calling Stage3 again (Stage3 intentionally refuses
        # to overwrite a completed corrected PDF).
        if stage3_complete_for_input(s3_dir, input_pdf, input_hash):
            print(f"[RESUME] verified completed Stage3: {s3_dir}")
        else:
            if (s3_dir / f"{stem}_corrected.pdf").exists():
                raise RuntimeError(
                    f"Stage3 corrected PDF exists but could not be verified for this input: {s3_dir}. "
                    "Safety stop; work directory is not modified."
                )
            cmd = [
                str(py), str(stage3), str(s2_dir),
                "--stage2-root", str(s2_root),
                "--stage3-root", str(s3_dir.parent),
                "--source-json", str(ndl_json),
                "--source-pdf", str(input_pdf),
                "--output-dir", str(s3_dir),
                "--mode", "all",
                "--dominant-image-coverage", settings["STAGE3_DOMINANT_IMAGE_COVERAGE"],
                "--visual-sample-dpi", settings["STAGE3_VISUAL_SAMPLE_DPI"],
            ]
            try:
                run_logged(cmd, logs / "40_stage3.log", os.environ.copy())
            except subprocess.CalledProcessError as exc:
                pv_failed = read_json_maybe(s3_dir / "pdf_validation.json") or {}
                if exc.returncode == 3 and pv_failed.get("status") == "FAILED":
                    print("\n[Stage3 PDF validation FAILED]")
                    for err in pv_failed.get("errors", []):
                        print(f"  - {err}")
                    print(f"  report: {s3_dir / 'pdf_validation.json'}")
                    print(f"  log   : {logs / '40_stage3.log'}")
                    print("  Stage0-2 checkpointは保持されています。修正版Pipelineの再実行で再利用できます。")
                raise
            notify_phase("validating", pdf=input_pdf)
            if not stage3_complete_for_input(s3_dir, input_pdf, input_hash):
                issues = stage3_verification_issues(s3_dir, input_pdf, input_hash)
                detail = "; ".join(issues) if issues else "unknown verification mismatch"
                raise RuntimeError(f"Stage3 finished but final validation could not be verified: {detail}")

        if sha256_file(input_pdf) != input_hash:
            raise RuntimeError(f"Input PDF changed during correction: {input_pdf}")
        pv = read_json_maybe(s3_dir / "pdf_validation.json") or {}
        state["stages"]["stage3_v1_4"] = {
            "status": "OK", "at": now_iso(), "dir": str(s3_dir),
            "replacement_search": f"{pv.get('replacement_search_hits')}/{pv.get('replacement_search_total')}",
            "full_line_search": f"{pv.get('full_line_search_hits')}/{pv.get('full_line_search_total')}",
        }
        atomic_json(state_path, state)

        report = {
            "pipeline_version": VERSION,
            "status": "COMPLETE",
            "input_pdf": str(input_pdf),
            "input_sha256": input_hash,
            "job_key": key,
            "fingerprint": preflight["fingerprint"],
            "work_root": str(work_root),
            "completed_at": now_iso(),
            "llm_model": settings["LLM_MODEL"],
            "stages": state["stages"],
        }
        return record_completion(s3_dir, output_dir, stem, report, state_path, state, raw_txt)


def find_inputs(base: Path, explicit: list[str]) -> list[Path]:
    if explicit:
        paths = [Path(x).expanduser().resolve() for x in explicit]
        bad = [str(p) for p in paths if not p.is_file() or p.suffix.lower() != ".pdf"]
        if bad:
            raise FileNotFoundError(f"PDF input invalid: {bad}")
        return sorted(paths, key=natural_key)
    input_dir = base / "INPUT"
    input_dir.mkdir(parents=True, exist_ok=True)
    pdfs = [p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf" and not p.name.startswith(".")]
    return sorted(pdfs, key=natural_key)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="NDLOCR full pipeline: INPUT PDF -> corrected JSON/TXT/searchable PDF")
    ap.add_argument("inputs", nargs="*", help="Explicit PDFs. Defaults to INPUT/*.pdf")
    ap.add_argument("--check", action="store_true", help="Check dependencies, models and actual CUDA sessions without contacting the LLM")
    ap.add_argument("--work-dir", type=Path, help="Directory for restartable intermediate files")
    ap.add_argument("--output-dir", type=Path, help="Directory for verified results")
    args = ap.parse_args(argv)

    base = Path(os.getenv("NDLOCR_ROOT", str(APP_ROOT))).expanduser().resolve()
    pipeline_dir = base / "PIPELINE"
    managed_engine = base / ".engine/ndlocr-lite"
    default_engine = managed_engine if managed_engine.is_dir() else base
    engine_root = Path(os.getenv("ENGINE_ROOT", str(default_engine))).expanduser().resolve()
    output_dir = (args.output_dir or base / "OUTPUT").expanduser().resolve()
    work_dir = (args.work_dir or pipeline_dir / "work").expanduser().resolve()

    print("=" * 68)
    print(f" NDLOCR Full Pipeline {VERSION}")
    print(f" INPUT : {base / 'INPUT'}")
    print(f" OUTPUT: {output_dir}")
    print(f" WORK  : {work_dir}")
    print(" FLOW  : NDLOCR -> Stage0 -> Stage1.4 -> Stage2 v2.0 -> Stage3 v1.4 (PDFium)")
    print("=" * 68)

    print("\n[Preflight: NDLOCR phase]")
    notify_phase("checking")
    if sys.platform == "win32" and RUN_CONTROL.get() is None:
        runtime.check_japanese_font()
        print("[OK] 日本語フォントを確認しました。")
    pf = system_preflight(engine_root, pipeline_dir)
    pf.update(work_dir=work_dir, output_dir=output_dir)
    print(f"Python : {pf['python']}")
    print(f"CUDA   : {pf['providers']}")
    print("LM     : deferred until NDLOCR completes (model may stay unloaded now)")
    if args.check:
        ocr_args = ["--output", str(output_dir), "--device", "cuda", "--require-cuda", "--check-device"]
        command = runtime.cuda_ocr_command(pf["python"], pf["ocr"], ocr_args)
        control = RUN_CONTROL.get()
        if sys.platform == "win32":
            with ExitStack() as locks:
                for directory in sorted({work_dir, output_dir}):
                    lock_directory(directory, locks)
                log = control.check_log if control else work_dir / "cuda-check.log"
                run_logged(command, log, cuda_env(), cwd=engine_root)
        elif control:
            run_logged(command, control.check_log, cuda_env(), cwd=engine_root)
        else:
            runtime.run_checked(command, cwd=engine_root, env=cuda_env())
        print("[OK] Dependencies, weights and all four CUDA model sessions verified")
        print("LM StudioはNDLOCR完了後のハンドオフ時に確認します。")
        return 0

    inputs = find_inputs(base, args.inputs)
    if not inputs:
        print("\nINPUTにPDFがありません。")
        return 0

    for pdf in inputs:
        runtime.check_input_name(pdf)

    with ExitStack() as locks:
        for directory in sorted({work_dir, output_dir}):
            lock_directory(directory, locks)
        return run_jobs(inputs, base, pipeline_dir, pf)


def run_jobs(inputs: list[Path], base: Path, pipeline_dir: Path, pf: dict[str, Any]) -> int:
    print(f"\nPDF {len(inputs)} 件を処理します。元PDFは削除・上書きしません。")
    print("\n[Phase A] LM Studioモデルはアンロードしたまま、NDLOCRだけ先に実行します。")
    phase_a_failures: list[tuple[str, str]] = []
    needs_lm = False
    ready_inputs: list[tuple[Path, str, dict[str, Any] | None, bool]] = []
    for i, pdf in enumerate(inputs, 1):
        notify_phase("ocr", pdf=pdf, current=i, total=len(inputs))
        print("\n" + "#" * 68)
        print(f"[NDLOCR {i}/{len(inputs)}] {pdf.name}")
        print("#" * 68)
        try:
            input_hash = sha256_file(pdf)
            legacy = base / "LLM/STAGE3" / pdf.stem
            if bool_env("PIPELINE_ADOPT_VERIFIED_LEGACY_STAGE3") and stage3_complete_for_input(legacy, pdf, input_hash):
                print(f"[SKIP] completed legacy Stage3 already verified: {pdf.name}")
                ocr = None
                needs_correction = False
            else:
                ocr = prepare_ndlocr_one(pdf, input_hash, pf)
                bound = bind_ocr_result(pf, ocr)
                key = job_key(pdf, input_hash, bound["fingerprint"])
                stage3_dir = pf["work_dir"] / key / "STAGE3" / pdf.stem
                runtime.check_managed_path(pf["work_dir"], stage3_dir)
                needs_correction = (
                    pf["settings"]["LLM_MODEL"] == "auto"
                    or not stage3_complete_for_input(stage3_dir, pdf, input_hash)
                )
            notify_phase("ocr_ready", pdf=pdf)
            ready_inputs.append((pdf, input_hash, ocr, needs_correction))
            needs_lm = needs_lm or needs_correction
        except KeyboardInterrupt:
            print("\n[CANCELLED] Ctrl+C. NDLOCR中間成果物は保持されています。", file=sys.stderr)
            return 130
        except Exception as exc:
            phase_a_failures.append((str(pdf), redact(str(exc))))
            notify_result(pdf, error=redact(str(exc)))
            print(f"[FAILED: NDLOCR] {pdf.name}: {redact(str(exc))}", file=sys.stderr)

    correction_pf = pf
    if needs_lm:
        print("\n[GPU handoff] 全NDLOCR処理が終了しました。")
        model = wait_for_lm_handoff(pf["settings"]["LLM_BASE_URL"], pf["settings"]["LLM_MODEL"])
        if pf["settings"]["LLM_MODEL"] == "auto":
            correction_pf = bind_llm_model(pf, model)
    else:
        print("\n[GPU handoff] LM処理が必要な未完了ジョブはありません。")

    print("\n[Phase B] Stage 0 -> Stage 1.4 -> Stage 2 v2.0 -> Stage 3 v1.4 (PDFium)")
    failures: list[tuple[str, str]] = list(phase_a_failures)
    completed = 0
    partial = 0
    for i, (pdf, input_hash, ocr, needs_correction) in enumerate(ready_inputs, 1):
        notify_phase("correcting", pdf=pdf, current=i, total=len(ready_inputs))
        print("\n" + "#" * 68)
        print(f"[PIPELINE {i}/{len(ready_inputs)}] {pdf.name}")
        print("#" * 68)
        job_preflight = correction_pf if needs_correction else pf
        if ocr:
            job_preflight = bind_ocr_result(job_preflight, ocr)
        try:
            output_dir = job_preflight["output_dir"]
            key = job_key(pdf, input_hash, job_preflight["fingerprint"])
            selected_output = select_job_output_dir(output_dir, pdf.stem, key)
            with ExitStack() as locks:
                if selected_output != output_dir:
                    if selected_output != job_preflight["work_dir"]:
                        lock_directory(selected_output, locks)
                    print(f"[OUTPUT] 既存のファイルを保持し、別フォルダに出力します: {selected_output}")
                report = process_one(pdf, base, pipeline_dir, {**job_preflight, "output_dir": selected_output}, input_hash)
            notify_result(pdf, report=report)
            completed += 1
            if report.get("correction_status") == "PARTIAL":
                partial += 1
                print(f"\n[PARTIAL] {pdf.name}: 未判定の{len(report['unresolved'])}行は元のOCRテキストを保持しました。")
            else:
                print(f"\n[COMPLETE] {pdf.name}")
            for k, v in (report.get("outputs") or {}).items():
                print(f"  {k}: {v.get('path')}")
        except KeyboardInterrupt:
            print("\n[CANCELLED] Ctrl+C. 中間checkpointは保持されています。", file=sys.stderr)
            return 130
        except Exception as exc:
            failures.append((pdf.name, redact(str(exc))))
            notify_result(pdf, error=redact(str(exc)))
            print(f"\n[FAILED] {pdf.name}: {redact(str(exc))}", file=sys.stderr)
            # Save failure state if the job directory can be determined from hash.
            try:
                key = job_key(pdf, input_hash, job_preflight["fingerprint"])
                state_path = job_preflight["work_dir"] / key / "pipeline_state.json"
                st = read_json_maybe(state_path)
                if st is not None:
                    st.update({"status": "FAILED", "failed_at": now_iso(), "error": redact(str(exc))})
                    atomic_json(state_path, st)
            except Exception:
                pass
            # Continue with other independent PDFs.
            continue

    print("\n" + "=" * 68)
    print(f"PDF出力: {completed} / {len(inputs)}")
    if partial:
        print(f"うち未判定行を含むPDF: {partial}（行IDは検証レポートを参照）")
    if failures:
        print(f"失敗: {len(failures)}")
        for name, err in failures:
            print(f"  - {name}: {err}")
        print(f"中間データ: {pf['work_dir']}。同じ設定で再実行するとcheckpointを利用します。")
        return 1
    if not partial:
        print("すべて正常終了しました。")
    return 0


def cli(argv: list[str] | None = None) -> int:
    try:
        return main(argv)
    except KeyboardInterrupt:
        print("中断しました。中間データは保持されています。", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {redact(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(cli())
