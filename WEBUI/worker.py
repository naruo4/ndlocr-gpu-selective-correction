"""Run one pipeline invocation independently of HTTP requests."""

import contextlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time

from api_transport import opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "PIPELINE"))
import ndlocr_pipeline as pipeline
from pipeline_console import PipelineConsole


def ready_model(base_url, expected, *, api_key=None, external=False):
    options = {"api_key": api_key, "open_url": opener().open}
    model = pipeline.lm_preflight(base_url, expected, **options)
    if not external and expected != "auto" and model not in pipeline.loaded_vision_models(base_url, **options):
        raise RuntimeError("指定した画像入力対応モデルをLM Studioでロードしてください。")
    return model


WORKFLOW_PHASE = {"ocr": 0, "stage0": 1, "stage1": 1, "stage2": 2, "stage3": 3, "validating": 3}


class RunControl:
    def __init__(self, directory, lock_fd=None):
        self.child_fds = (lock_fd,) if lock_fd is not None else ()
        self.state_file = directory / "state.json"
        self.state = pipeline.load_json(self.state_file)
        self.cancel = directory / "cancel"
        self.resume = directory / "resume"
        self.check_log = directory / "cuda-check.log"
        self.worker_log = directory / "worker.log"
        self.finished = [set() for _ in range(4)]

    def update(self, **values):
        self.state.update(values)
        pipeline.atomic_json(self.state_file, self.state)

    def phase(self, phase, **details):
        if phase != "validating" and self.cancel.exists():
            raise KeyboardInterrupt
        pdf = details.pop("pdf", None)
        if pdf:
            details["file"] = pdf.name
        elif phase == "waiting_for_llm":
            details.update(file=None, current=None, total=None)
        if phase == "ocr_ready":
            self.finished[0].add(pdf)
            self.update(workflow=self.workflow())
            return
        step = WORKFLOW_PHASE.get(phase)
        if pdf and step is not None and step >= 2:
            for previous in self.finished[1:step]:
                previous.add(pdf)
        self.update(status=phase, message="", workflow=self.workflow(step), **details)

    def workflow(self, step=None):
        return {
            "done": [len(files) for files in self.finished],
            "step": step,
            "log_start": self.worker_log.stat().st_size if self.worker_log.is_file() else 0,
        }

    def result(self, pdf, report, error):
        if report:
            self.finished[3].add(pdf)
            outputs = {name: artifact["path"] for name, artifact in report["outputs"].items()}
            report_file = Path(outputs["corrected_pdf"]).with_name(f"{pdf.stem}_pipeline_report.json")
            outputs["pipeline_report"] = str(report_file)
            result = {
                "status": "partial" if report.get("correction_status") == "PARTIAL" else "completed",
                "unresolved": len(report.get("unresolved", [])),
                "outputs": outputs,
            }
        else:
            result = {"status": "failed", "message": error, "outputs": {}}
        self.state["results"].append({"file": pdf.name, **result})
        self.update(workflow=self.workflow())

    def child_command(self, command):
        stages = {ROOT / "PIPELINE/stages/stage1_v1_4.py", ROOT / "PIPELINE/stages/stage2_v2.py"}
        if len(command) > 1 and Path(command[1]) in stages:
            return [command[0], str(Path(__file__).with_name("api_transport.py")), *command[1:]]
        return command

    def wait_for_lm(self, base_url, expected):
        self.phase("waiting_for_llm")
        external = self.state.get("api_mode") == "external"
        probe = external
        if not external:
            self.update(message="LM Studioで画像入力対応モデルをロードし、「再開」を押してください。")
        while not self.cancel.exists():
            if not probe and not self.resume.exists():
                time.sleep(0.2)
                continue
            probe = False
            self.resume.unlink(missing_ok=True)
            self.update(status="checking_llm", message="")
            try:
                return ready_model(base_url, expected, external=external)
            except RuntimeError as exc:
                self.update(status="waiting_for_llm", message=pipeline.redact(str(exc)))
        raise KeyboardInterrupt

    @contextlib.contextmanager
    def watch_child(self, proc):
        # Stage 3 commits several verified files. Let that stage finish as a unit.
        if self.state["status"] == "stage3":
            yield
            return
        finished = threading.Event()
        interrupted = threading.Event()

        def monitor():
            while not finished.wait(0.2):
                if self.cancel.exists():
                    interrupted.set()
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGINT)
                    if not finished.wait(5):
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
                    return

        thread = threading.Thread(target=monitor, daemon=True)
        thread.start()
        try:
            yield
        finally:
            finished.set()
            thread.join()
            if proc.poll() is None or interrupted.is_set():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        if interrupted.is_set():
            raise KeyboardInterrupt


def check_font():
    fontconfig = shutil.which("fc-match")
    if not fontconfig:
        raise RuntimeError("日本語フォントの確認に必要な fc-match がありません。")
    languages = subprocess.check_output([fontconfig, "-f", "%{lang}", ":lang=ja"], text=True)
    if "ja" not in languages.split("|"):
        raise RuntimeError("日本語フォントが見つかりません。fonts-noto-cjk を導入してください。")
    print("[OK] 日本語フォントを確認しました。")


def run(directory, lock_fd):
    control = RunControl(directory, lock_fd)
    token = pipeline.RUN_CONTROL.set(control)
    try:
        job = pipeline.load_json(directory / "job.json")
        control.phase("checking")
        check_font()
        args = ["--work-dir", str(ROOT / "PIPELINE/work"), "--output-dir", job["output"]]
        args += ["--check"] if job["check"] else ["--", *job["inputs"]]
        code = pipeline.main(args)
        results = control.state["results"]
        if code == 130 or (job["check"] and control.cancel.exists()):
            control.update(status="cancelled", message="中断しました。")
        elif code:
            has_output = any(result["outputs"] for result in results)
            control.update(status="partial" if has_output else "failed",
                           message="処理に失敗したPDFがあります。ログを確認してください。")
        else:
            partial = any(result["status"] == "partial" for result in results)
            control.update(status="partial" if partial else "completed", message="")
    except KeyboardInterrupt:
        control.update(status="cancelled", message="中断しました。")
    except Exception as exc:
        message = pipeline.redact(str(exc))
        print(message, file=sys.stderr)
        control.update(status="failed", message=message)
    finally:
        pipeline.RUN_CONTROL.reset(token)


if __name__ == "__main__":
    # The inherited descriptor holds the GPU lock until this worker exits.
    lock_fd = int(sys.argv[2])
    os.fstat(lock_fd)
    sys.stdout = PipelineConsole(sys.stdout)
    run(Path(sys.argv[1]), lock_fd)
