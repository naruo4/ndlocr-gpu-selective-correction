"""Loopback web UI for the existing CUDA OCR pipeline."""

import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address, ip_network
import json
import os
from pathlib import Path
import re
import shutil
import sys
import threading
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4

from worker import ROOT, WORKFLOW_PHASE, pipeline, ready_model
import platform_runtime as runtime

STATIC = Path(__file__).with_name("static")
STATIC_FILES = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}
TERMINAL = {"completed", "partial", "failed", "cancelled"}
MAX_UPLOAD = 4 * 1024**3
MAX_FILES = 100
MAX_LOG = 48 * 1024
PRIVATE_LM_NETWORKS = tuple(ip_network(network) for network in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))


WORK_COUNTERS = {
    "ocr": (r"^\[INFO\] OCR PDF page (\d+)/(\d+): ", "ページ", "\n[NDLOCR "),
    "stage1": (r"^LLM batch (\d+)/(\d+)  pages ", "バッチ", "\n=== Stage 1.4 ==="),
    "stage2": (r"^Vision (\d+)/(\d+)  page \d+  ", "候補", "\n=== Stage 2 v2.0 ==="),
}


def job_progress(state, log, log_start):
    total = len(state.get("files", []))
    if not total or state["check"]:
        return None
    status = state["status"]
    workflow = state.get("workflow")
    step = workflow["step"] if workflow else WORKFLOW_PHASE.get(status)
    if workflow:
        done = workflow["done"]
    else:
        # Jobs created before workflow tracking still have verified per-PDF results.
        completed = sum(bool(item["outputs"]) for item in state["results"])
        done = [completed] * 4
        if total == 1 and status not in TERMINAL:
            previous = step if step is not None else int(status in {"waiting_for_llm", "checking_llm", "correcting"})
            done = [max(count, int(index < previous)) for index, count in enumerate(done)]
    if status in TERMINAL:
        step = None
    counter = None
    if step is not None and status in WORK_COUNTERS:
        pattern, unit, heading = WORK_COUNTERS[status]
        if workflow:
            scoped = log[max(0, workflow["log_start"] - log_start):].decode("utf-8", errors="replace")
        else:
            scoped = log.decode("utf-8", errors="replace").rsplit(heading, 1)[-1]
        for match in re.finditer(pattern, scoped, re.MULTILINE):
            current, count = map(int, match.groups())
            if 1 <= current <= count:
                # Each line announces work about to start, including the current item.
                counter = {"done": current - 1, "total": count, "unit": unit}
    fraction = counter["done"] / counter["total"] if counter else 0
    percent = int(100 * (sum(done) + fraction) / (4 * total))
    return {"done": done, "total": total, "step": step, "counter": counter, "percent": min(100, percent)}


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise RequestError(404, "指定のデータが見つかりません。")
    return value


def pdf_name(value):
    name = Path(value)
    if (name.name != value or not name.stem or name.suffix.lower() != ".pdf"
            or value.startswith(".") or "\\" in value
            or len(value.encode("utf-8")) > 175
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise RequestError(400, "使用できないPDFファイル名です。")
    try:
        runtime.check_input_name(name)
    except ValueError:
        raise RequestError(400, "使用できないPDFファイル名です。") from None
    return value


def output_directory(root, value):
    if not isinstance(value, str):
        raise RequestError(400, "保存先はOUTPUT内のフォルダ名を指定してください。")
    value = value.strip()
    if not value:
        return root
    parts = Path(value).parts
    if (len(parts) != 1 or parts[0].startswith(".") or parts[0] != value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or "\\" in value or len(value.encode("utf-8")) > 175):
        raise RequestError(400, "保存先はOUTPUT内のフォルダ名を指定してください。")
    output = root / value
    try:
        runtime.check_windows_component(value)
    except ValueError:
        raise RequestError(400, "指定の保存先を使用できません。") from None
    if runtime.is_redirected_path(output) or (output.exists() and not output.is_dir()):
        raise RequestError(400, "指定の保存先を使用できません。")
    return output


def api_key_from(values):
    key = values.get("api_key", "")
    if not isinstance(key, str):
        raise RequestError(400, "APIキーを確認してください。")
    key = key.strip()
    if key and not re.fullmatch(r"[!-~]{1,4096}", key):
        raise RequestError(400, "APIキーを確認してください。")
    return key or None


def processing_settings(values):
    external = values.get("api_mode") == "external"
    url = values.get("base_url", pipeline.LLM_BASE_URL_DEFAULT)
    model = values.get("model", pipeline.LLM_MODEL_DEFAULT)
    dpi = values.get("dpi", 300)
    if type(dpi) is not int or not 72 <= dpi <= 600:
        raise RequestError(400, "OCR解像度は72〜600 DPIで指定してください。")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_./:@-]{1,200}", model):
        raise RequestError(400, "モデルIDを確認してください。")
    if external and model == "auto":
        raise RequestError(400, "外部APIでは画像入力対応のモデルIDを指定してください。")
    try:
        url = url.strip().rstrip("/")
        if re.search(r"[\s\x00-\x1f\x7f]", url) or any(char in url for char in ("?", "#", "\\")):
            raise ValueError
        target = urlsplit(url)
        port = target.port
        if not target.hostname or target.username is not None or port == 0:
            raise ValueError
        if external:
            if target.scheme != "https" or target.path.endswith(("/models", "/chat/completions")):
                raise ValueError
        else:
            if target.scheme != "http" or target.path != "/v1" or "%" in target.hostname:
                raise ValueError
            host = "127.0.0.1" if target.hostname == "localhost" else target.hostname
            address = ip_address(host)
            if not address.is_loopback and not any(address in network for network in PRIVATE_LM_NETWORKS):
                raise ValueError
            host = f"[{address}]" if address.version == 6 else str(address)
            url = f"http://{host}:{80 if port is None else port}/v1"
    except (AttributeError, ValueError):
        message = ("外部APIのHTTPSベースURLを指定してください（例 https://api.example.com/v1）。"
                   if external else "LM StudioのローカルまたはプライベートIPのURLを指定してください（例 http://192.168.122.209:1234/v1）。")
        raise RequestError(400, message) from None
    return {"LLM_BASE_URL": url, "LLM_MODEL": model, "PDF_DPI": str(dpi)}


class Jobs:
    def __init__(self, root):
        self.root = root
        self.data = root / ".webui"
        self.uploads = self.data / "uploads"
        self.runs = self.data / "jobs"
        self.output = root / "OUTPUT"
        for directory in (self.uploads, self.runs, self.output):
            runtime.check_managed_path(self.root, directory)
            directory.mkdir(parents=True, exist_ok=True)
        if self.output.is_symlink():
            raise RuntimeError("OUTPUTは専用チェックアウト内のディレクトリにしてください。")

    def save_upload(self, name, stream, size):
        name = pdf_name(name)
        if not 0 < size <= MAX_UPLOAD:
            raise RequestError(413, "PDFは1ファイルあたり最大4 GiBです。")
        upload_id = uuid4().hex
        directory = self.uploads / upload_id
        directory.mkdir()
        try:
            header = stream.read(min(size, 1024))
            if b"%PDF-" not in header:
                raise RequestError(400, "PDFヘッダーを確認できません。")
            with (directory / "upload.tmp").open("xb") as out:
                out.write(header)
                remaining = size - len(header)
                while remaining:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise RequestError(400, "PDFの受信が途中で終了しました。")
                    out.write(chunk)
                    remaining -= len(chunk)
            (directory / "upload.tmp").rename(directory / name)
        except BaseException:
            shutil.rmtree(directory)
            raise
        return {"id": upload_id, "name": name}

    def directory(self, job_id):
        directory = self.runs / identifier(job_id)
        state = directory / "state.json"
        try:
            runtime.check_managed_path(self.runs, state)
        except FileExistsError:
            raise RequestError(404, "ジョブが見つかりません。") from None
        if not state.is_file():
            raise RequestError(404, "ジョブが見つかりません。")
        return directory

    def launch(self, data, *, check=False):
        settings = processing_settings(data)
        api_mode = "external" if data.get("api_mode") == "external" else "local"
        if not check and api_mode == "external" and data.get("allow_external") is not True:
            raise RequestError(400, "外部APIへ送るデータを確認してください。")
        api_key = api_key_from(data)
        output = output_directory(self.output, data.get("output", ""))
        uploads = data.get("uploads", [])
        if not check and (not isinstance(uploads, list) or not 1 <= len(uploads) <= MAX_FILES):
            raise RequestError(400, "PDFを1〜100件選択してください。")
        inputs = []
        if not check:
            for upload_id in dict.fromkeys(map(identifier, uploads)):
                directory = self.uploads / upload_id
                runtime.check_managed_path(self.uploads, directory)
                entries = [path for path in directory.glob("*") if path.suffix.lower() == ".pdf"]
                if len(entries) != 1 or not entries[0].is_file():
                    raise RequestError(404, "アップロード済みのPDFが見つかりません。")
                runtime.check_managed_path(self.uploads, entries[0])
                inputs.append(str(entries[0]))
        return self.start({
            "check": check, "inputs": inputs, "uploads": uploads if not check else [],
            "settings": settings, "output": str(output), "api_mode": api_mode,
            "requires_api_key": api_key is not None,
        }, api_key=api_key)

    def start(self, job, *, api_key=None):
        output = Path(job["output"])
        runtime.check_managed_path(self.output, output)
        for source in job["inputs"]:
            runtime.check_managed_path(self.uploads, Path(source))
        with self.worker_lock() as lock_token:
            if lock_token is None:
                raise RequestError(409, "別のGUIジョブが動作中です。")
            if sys.platform == "win32":
                self.history(worker_running=False)
            job_id = uuid4().hex
            directory = self.runs / job_id
            directory.mkdir()
            state = {
                "id": job_id, "created": pipeline.now_iso(), "status": "queued",
                "check": job["check"], "files": [Path(path).name for path in job["inputs"]],
                "settings": job["settings"], "output": str(output.relative_to(self.output)),
                "results": [], "message": "", "api_mode": job.get("api_mode", "local"),
                "requires_api_key": job.get("requires_api_key", False),
            }
            pipeline.atomic_json(directory / "job.json", job)
            pipeline.atomic_json(directory / "state.json", state)
            external = state["api_mode"] == "external"
            env = {**os.environ, **pipeline.PROCESSING_DEFAULTS,
                   "LLM_REASONING_EFFORT": "" if external else "none",
                   **job["settings"], "NDLOCR_ROOT": str(self.root),
                   "ENGINE_ROOT": str(self.root / ".engine/ndlocr-lite"),
                   "PIPELINE_ADOPT_VERIFIED_LEGACY_STAGE3": "0", "PYTHONUNBUFFERED": "1",
                   "NO_PROXY": "*", "no_proxy": "*"}
            if api_key is not None or external:
                env["LLM_API_KEY"] = api_key or ""
            try:
                with (directory / "worker.log").open("wb") as log:
                    proc = runtime.start_worker(
                        [sys.executable, "-u", str(Path(__file__).with_name("worker.py")), str(directory)],
                        cwd=self.root, env=env, log=log, lock_token=lock_token,
                    )
            except OSError:
                pipeline.atomic_json(directory / "state.json", {
                    **state, "status": "failed", "message": "処理プロセスを起動できませんでした。",
                })
                raise
            threading.Thread(target=self.reap, args=(proc, directory), daemon=True).start()
        return state

    def worker_lock(self):
        path = self.data / "gpu.lock"
        runtime.check_managed_path(self.root, path)
        return runtime.try_worker_lock(path)

    @staticmethod
    def reap(proc, directory):
        code = runtime.wait_for_exit(proc)
        path = directory / "state.json"
        state = pipeline.load_json(path)
        if state["status"] not in TERMINAL:
            pipeline.atomic_json(path, {**state, "status": "failed",
                                       "message": f"処理プロセスが終了しました（コード {code}）。"})

    def history(self, *, worker_running):
        states = []
        for path in self.runs.glob("*/state.json"):
            try:
                runtime.check_managed_path(self.runs, path)
            except FileExistsError:
                continue
            state = pipeline.read_json_maybe(path)
            if not state:
                continue
            if not worker_running:
                self.recover_state(path, state)
            states.append(state)
        return sorted(states, key=lambda state: (state["created"], state["id"]), reverse=True)

    def states(self):
        with self.worker_lock() as lock_token:
            return self.history(worker_running=lock_token is None)

    @staticmethod
    def recover_state(path, state):
        if state["status"] not in TERMINAL:
            state.update(status="failed", message="処理プロセスが終了しました。同じ設定で再実行できます。")
            pipeline.atomic_json(path, state)

    def read_state(self, directory):
        path = directory / "state.json"
        state = pipeline.load_json(path)
        if sys.platform == "win32" and state["status"] not in TERMINAL:
            with self.worker_lock() as lock_token:
                if lock_token is not None:
                    state = pipeline.load_json(path)
                    self.recover_state(path, state)
        return state

    def state(self, job_id, log=False):
        directory = self.directory(job_id)
        state = self.read_state(directory)
        state["cancel_requested"] = state["status"] not in TERMINAL and (directory / "cancel").exists()
        raw = b""
        log_start = 0
        if log and (path := directory / "worker.log").is_file():
            runtime.check_managed_path(self.runs, path)
            log_start, raw = runtime.read_log_tail(path, MAX_LOG)
            state["log"] = re.sub(r"\x1b\[[0-9;]*m", "", raw.decode(runtime.LOG_ENCODING, runtime.LOG_ERRORS))
        state["progress"] = job_progress(state, raw, log_start)
        state.pop("workflow", None)
        for index, result in enumerate(state["results"]):
            result["outputs"] = {
                name: f"/api/jobs/{job_id}/files/{index}/{name}" for name in result["outputs"]
            }
        return state

    def command(self, job_id, action, *, api_key=None):
        directory = self.directory(job_id)
        state = self.read_state(directory)
        if action == "retry":
            if state["status"] not in TERMINAL or state["check"]:
                raise RequestError(409, "終了済みのPDFジョブを選択してください。")
            path = directory / "job.json"
            runtime.check_managed_path(self.runs, path)
            job = pipeline.load_json(path)
            if job.get("requires_api_key") and api_key is None:
                raise RequestError(400, "再実行するには、このジョブのAPIキーを入力してください。")
            return self.start({**job, "requires_api_key": api_key is not None}, api_key=api_key)
        if (action == "resume" and state["status"] != "waiting_for_llm"
                or state["status"] in TERMINAL or (directory / "cancel").exists()):
            raise RequestError(409, "現在のジョブ状態では操作できません。")
        marker = directory / action
        runtime.check_managed_path(self.runs, marker)
        marker.touch()
        return {"accepted": True}

    def artifact(self, job_id, index, name):
        state = pipeline.load_json(self.directory(job_id) / "state.json")
        try:
            path = Path(state["results"][index]["outputs"][name])
            if not path.resolve().is_relative_to(self.output) or not path.is_file():
                raise KeyError
            runtime.check_managed_path(self.output, path)
        except (IndexError, KeyError, ValueError, FileExistsError):
            raise RequestError(404, "成果物が見つかりません。") from None
        return path


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, format, *args):
        # File names and upload parameters are private to the local job.
        pass

    def send_data(self, data, content_type, status=200, filename=None, length=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data) if length is None else length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        if filename:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename)}")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, values, status=200):
        self.send_data(json.dumps(values, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", status)

    def read_length(self, limit):
        value = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,12}", value):
            raise RequestError(411, "リクエストのサイズを確認できません。")
        length = int(value)
        if length > limit:
            raise RequestError(413, "リクエストが大きすぎます。")
        return length

    def read_json(self):
        try:
            data = json.loads(self.rfile.read(self.read_length(32 * 1024)))
            if not isinstance(data, dict):
                raise ValueError
        except (UnicodeError, ValueError):
            raise RequestError(400, "設定の形式が不正です。") from None
        return data

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch(write=True)

    def dispatch(self, write=False):
        try:
            host = self.headers.get("Host")
            origin = self.headers.get("Origin")
            if host not in self.server.allowed_hosts or (origin is not None and origin != f"http://{host}"):
                raise RequestError(403, "ローカルの画面からアクセスしてください。")
            if write and self.headers.get("X-NDLOCR") != "1":
                raise RequestError(403, "操作元を確認できません。")
            requested = urlsplit(self.path)
            if write:
                self.post(requested)
            else:
                self.get(requested.path)
        except RequestError as exc:
            self.send_json({"error": str(exc)}, exc.status)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except OSError:
            self.send_json({"error": "ファイルを処理できません。保存先と空き容量を確認してください。"}, 500)

    def get(self, path):
        jobs = self.server.jobs
        if path in STATIC_FILES:
            filename, content_type = STATIC_FILES[path]
            self.send_data((STATIC / filename).read_bytes(), content_type + "; charset=utf-8")
        elif path == "/api/jobs":
            self.send_json([{
                "id": state["id"], "status": state["status"], "created": state["created"],
                "files": state["files"], "check": state["check"], "api_mode": state.get("api_mode", "local"),
            } for state in jobs.states()])
        elif match := re.fullmatch(r"/api/jobs/([a-f0-9]{32})", path):
            self.send_json(jobs.state(match[1], log=True))
        elif match := re.fullmatch(r"/api/jobs/([a-f0-9]{32})/files/([0-9]{1,3})/([a-z_]+)", path):
            file = jobs.artifact(match[1], int(match[2]), match[3])
            with file.open("rb") as stream:
                self.send_data(b"", "application/octet-stream", filename=file.name,
                               length=os.fstat(stream.fileno()).st_size)
                shutil.copyfileobj(stream, self.wfile, length=1024 * 1024)
        else:
            raise RequestError(404, "ページが見つかりません。")

    def post(self, requested):
        jobs = self.server.jobs
        if requested.path == "/api/uploads":
            name = parse_qs(requested.query).get("name", [""])[0]
            self.send_json(jobs.save_upload(name, self.rfile, self.read_length(MAX_UPLOAD)), 201)
        elif requested.path == "/api/lm":
            data = self.read_json()
            settings = processing_settings(data)
            external = data.get("api_mode") == "external"
            key = api_key_from(data)
            if external and key is None:
                key = ""
            try:
                model = ready_model(settings["LLM_BASE_URL"], settings["LLM_MODEL"], api_key=key, external=external)
            except RuntimeError as exc:
                raise RequestError(409, pipeline.redact(str(exc), key)) from None
            self.send_json({"model": pipeline.redact(model, key)})
        elif requested.path in {"/api/jobs", "/api/check"}:
            self.send_json(jobs.launch(self.read_json(), check=requested.path == "/api/check"), 202)
        elif match := re.fullmatch(r"/api/jobs/([a-f0-9]{32})/(resume|cancel|retry)", requested.path):
            key = api_key_from(self.read_json()) if match[2] == "retry" else None
            self.send_json(jobs.command(match[1], match[2], api_key=key), 202)
        else:
            raise RequestError(404, "操作が見つかりません。")


def main():
    parser = argparse.ArgumentParser(description="NDLOCRローカルWeb UI")
    parser.add_argument("--port", type=int, default=7861)
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port は0〜65535で指定してください")
    runtime.restrict_created_file_permissions()
    os.environ.update(NO_PROXY="*", no_proxy="*")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        port = server.server_port
        server.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        server.jobs = Jobs(ROOT)
        url = f"http://127.0.0.1:{port}/"
        print(f"NDLOCR Web UI: {url}", flush=True)
        if args.open_browser:
            import webbrowser

            if not webbrowser.open(url):
                print("ブラウザーで上に表示された URL を開いてください。", flush=True)
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()


if __name__ == "__main__":
    main()
