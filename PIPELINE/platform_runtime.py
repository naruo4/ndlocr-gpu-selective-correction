"""Operating-system boundary for the pipeline and Web UI.

Linux and WSL2 share this implementation. Keep lock and process handles here
so their lifetime and inheritance can be implemented together on another OS.
"""

from contextlib import contextmanager, suppress
import os
from pathlib import Path
import shlex
import shutil
import signal
import site
import subprocess
import tempfile
import threading

LOG_ENCODING = "utf-8"
LOG_ERRORS = "replace"


def cuda_env() -> dict[str, str]:
    env = os.environ.copy()
    # Include every CUDA 12 runtime component required by ORT's CUDA/cuDNN extras.
    # These wheels install shared libraries in separate nvidia/*/lib directories.
    cuda_components = ("cudnn", "cublas", "cuda_nvrtc", "cuda_runtime",
                       "curand", "cufft", "nvjitlink")
    candidates = [Path(p) / "nvidia" / lib / "lib" for p in site.getsitepackages()
                  for lib in cuda_components]
    for cuda_root in (Path("/usr/local/cuda-12.8"), Path("/usr/local/cuda-12.9"),
                      Path("/usr/local/cuda")):
        candidates.extend((cuda_root / "lib64", cuda_root / "targets/x86_64-linux/lib"))
    pieces = [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p]
    pieces.extend(str(p) for p in candidates if p.is_dir())
    if pieces:
        env["LD_LIBRARY_PATH"] = ":".join(dict.fromkeys(pieces))
    return env


@contextmanager
def try_file_lock(path: Path):
    """Yield a lock token, or None if another process holds the lock.

    The token is borrowed. The context owns its descriptor, and processes
    started with the token own inherited descriptors to the same open file
    description. Closing the parent's descriptor leaves the lock held until
    the last inherited descriptor closes, including after an abnormal exit.
    """
    import fcntl

    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield stream.fileno()


def inherited_lock_token(value: str) -> int:
    token = int(value)
    os.fstat(token)
    return token


def start_worker(command, *, cwd, env, log, lock_token):
    return subprocess.Popen(
        [*command, str(lock_token)], cwd=cwd, env=env,
        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True, pass_fds=(lock_token,),
    )


def start_logged_process(command, *, cwd, env, own_process_group, lock_token):
    return subprocess.Popen(
        command, cwd=cwd, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding=LOG_ENCODING, errors=LOG_ERRORS, bufsize=1,
        start_new_session=own_process_group,
        pass_fds=() if lock_token is None else (lock_token,),
    )


def wait_for_exit(proc):
    return proc.wait()


@contextmanager
def watch_process_group(proc, cancel_requested):
    """Request interrupt first, then reap the child and terminate its group."""
    finished = threading.Event()
    interrupted = threading.Event()

    def monitor():
        while not finished.wait(0.2):
            if cancel_requested():
                interrupted.set()
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGINT)
                if not finished.wait(5):
                    with suppress(ProcessLookupError):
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
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            wait_for_exit(proc)
    if interrupted.is_set():
        raise KeyboardInterrupt


def run_checked(command, *, cwd=None, env=None):
    subprocess.run(command, cwd=cwd, env=env, check=True)


def capture_text(command) -> str:
    return subprocess.check_output(command, text=True)


def format_command(command) -> str:
    return shlex.join(map(str, command))


def check_japanese_font():
    fontconfig = shutil.which("fc-match")
    if not fontconfig:
        raise RuntimeError("日本語フォントの確認に必要な fc-match がありません。")
    languages = capture_text([fontconfig, "-f", "%{lang}", ":lang=ja"])
    if "ja" not in languages.split("|"):
        raise RuntimeError("日本語フォントが見つかりません。fonts-noto-cjk を導入してください。")


def restrict_created_file_permissions():
    os.umask(0o077)


def read_log_tail(path: Path, max_bytes: int) -> tuple[int, bytes]:
    with path.open("rb") as stream:
        offset = stream.seek(max(0, os.fstat(stream.fileno()).st_size - max_bytes))
        return offset, stream.read(max_bytes)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except Exception:
        with suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
