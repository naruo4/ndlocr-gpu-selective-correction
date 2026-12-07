"""Operating-system boundary for the pipeline and Web UI.

Linux and WSL2 share the POSIX process and lock implementation. Windows CUI
management is separate from CUDA DLL configuration in the OCR child.
"""

from contextlib import ExitStack, contextmanager, nullcontext, suppress
import os
from pathlib import Path, PureWindowsPath
import runpy
import shlex
import shutil
import signal
import site
import subprocess
import sys
import tempfile
import threading

LOG_ENCODING = "utf-8"
LOG_ERRORS = "replace"


def cuda_env() -> dict[str, str]:
    env = os.environ.copy()
    if sys.platform == "win32":
        return env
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


def cuda_ocr_command(
    python: str, script: Path, script_args: list[str], *, python_options: tuple[str, ...] = (),
) -> list[str]:
    command = [python, *python_options]
    if sys.platform == "win32":
        command.append(str(Path(__file__).resolve()))
    return [*command, str(script), *script_args]


WINDOWS_CUDA_DLLS = {
    "cuda_runtime": ("cudart64_12.dll",),
    "nvjitlink": ("nvJitLink_120_0.dll",),
    "cuda_nvrtc": ("nvrtc-builtins64_129.dll", "nvrtc64_120_0.dll"),
    "cublas": ("cublasLt64_12.dll", "cublas64_12.dll"),
    "cufft": ("cufft64_11.dll",),
    "curand": ("curand64_10.dll",),
    "cudnn": (
        "cudnn_engines_runtime_compiled64_9.dll", "cudnn_engines_precompiled64_9.dll",
        "cudnn_heuristic64_9.dll", "cudnn_ops64_9.dll", "cudnn_adv64_9.dll",
        "cudnn_graph64_9.dll", "cudnn64_9.dll",
    ),
}


def windows_cuda_dlls() -> list[Path]:
    roots = [Path(path) / "nvidia" for path in site.getsitepackages()]
    libraries = []
    missing = []
    for component, filenames in WINDOWS_CUDA_DLLS.items():
        for name in filenames:
            path = next((root / component / "bin" / name for root in roots
                         if (root / component / "bin" / name).is_file()), None)
            if path is None:
                missing.append(f"{component}/bin/{name}")
            else:
                libraries.append(path.resolve())
    if missing:
        raise RuntimeError(
            "Missing CUDA 12/cuDNN 9 DLLs in this Python environment: "
            + ", ".join(missing)
            + ". Install PIPELINE/requirements-windows.txt in the Windows venv."
        )
    return libraries


def load_windows_cuda(libraries: list[Path], stack: ExitStack) -> list:
    import ctypes

    # Native dependencies that call LoadLibrary also need the user DLL directories.
    # The setting lasts only for the dedicated OCR process.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    load_library_search_default_dirs = 0x00001000
    if not kernel32.SetDefaultDllDirectories(load_library_search_default_dirs):
        raise ctypes.WinError(ctypes.get_last_error())
    for directory in dict.fromkeys(path.parent for path in libraries):
        stack.enter_context(os.add_dll_directory(str(directory)))

    handles = []
    for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"):
        try:
            handles.append(ctypes.WinDLL(name))
        except OSError as error:
            raise RuntimeError(f"Cannot load {name}. Install the Microsoft Visual C++ v14 x64 Redistributable: {error}") from error

    for path in libraries:
        try:
            handles.append(ctypes.WinDLL(str(path)))
        except OSError as error:
            raise RuntimeError(f"Cannot load CUDA/cuDNN DLL {path}: {error}") from error

    try:
        import onnxruntime as ort
    except (ImportError, OSError) as error:
        raise RuntimeError(f"Cannot import ONNX Runtime GPU in this Windows venv: {error}") from error
    if (getattr(ort, "cuda_version", "") or "").split(".")[0] != "12":
        raise RuntimeError("Expected the Windows ONNX Runtime GPU build for CUDA 12.")
    # ORT can report preload failures without raising. The explicit loads above
    # and the engine's four actual CUDA sessions are the checks for success.
    ort.preload_dlls(directory="", msvc=False)
    return handles


def run_windows_cuda_ocr(args: list[str]) -> int:
    if sys.platform != "win32" or not args:
        raise RuntimeError("This entry point is for the Windows CUDA OCR child process.")
    script = Path(args[0]).resolve()
    with ExitStack() as stack:
        handles = load_windows_cuda(windows_cuda_dlls(), stack)
        sys.argv = [str(script), *args[1:]]
        sys.path.insert(0, str(script.parent))
        try:
            runpy.run_path(str(script), run_name="__main__")
        finally:
            handles.clear()
    return 0


@contextmanager
def try_file_lock(path: Path):
    """Yield a lock token, or None if another process holds the lock.

    The token is borrowed. On POSIX, subprocesses started with the token
    inherit the same open file description. On Windows, the CUI owns the
    byte-range lock while it runs and contains its stages in a Job Object.
    """
    if sys.platform == "win32":
        from windows_cui_runtime import try_file_lock as windows_lock

        with windows_lock(path) as token:
            yield token
        return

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
    if sys.platform == "win32":
        os.get_handle_inheritable(token)  # Validate the inherited native handle.
    else:
        os.fstat(token)
    return token


def try_worker_lock(path: Path):
    if sys.platform == "win32":
        from windows_cui_runtime import try_worker_lock as windows_worker_lock

        return windows_worker_lock(path)
    return try_file_lock(path)


def start_worker(command, *, cwd, env, log, lock_token):
    if sys.platform == "win32":
        from windows_cui_runtime import start_worker as windows_start_worker

        return windows_start_worker(command, cwd=cwd, env=env, log=log, lock_token=lock_token)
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


@contextmanager
def logged_process(command, *, cwd, env, own_process_group, lock_token, cancel_requested=None):
    if sys.platform == "win32":
        from windows_cui_runtime import logged_process as windows_process

        with windows_process(command, cwd=cwd, env=env, encoding=LOG_ENCODING, errors=LOG_ERRORS,
                              lock_token=lock_token, cancel_requested=cancel_requested) as child:
            yield child
        return

    proc = start_logged_process(command, cwd=cwd, env=env,
                                own_process_group=own_process_group, lock_token=lock_token)
    with proc.stdout:
        yield proc, proc.stdout


def wait_for_exit(proc, *, cancel_requested=None):
    if sys.platform == "win32":
        while True:
            if cancel_requested and cancel_requested():
                raise KeyboardInterrupt
            try:
                return proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                continue
    return proc.wait()


def protect_publication():
    if sys.platform == "win32":
        from windows_cui_runtime import defer_interrupt

        return defer_interrupt()
    return nullcontext()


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
    if sys.platform == "win32":
        from windows_cui_runtime import run_checked as windows_checked

        windows_checked(command, cwd=cwd, env=env)
    else:
        subprocess.run(command, cwd=cwd, env=env, check=True)


def capture_text(command) -> str:
    if sys.platform == "win32":
        from windows_cui_runtime import run_checked as windows_checked

        return windows_checked(command, capture=True)
    return subprocess.check_output(command, text=True)


def format_command(command) -> str:
    return shlex.join(map(str, command))


def check_japanese_font():
    if sys.platform == "win32":
        from windows_cui_runtime import check_japanese_font as windows_check_font

        windows_check_font()
        return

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


def open_shared_text(path: Path):
    if sys.platform == "win32":
        from windows_cui_runtime import open_shared_read

        return open_shared_read(path, encoding=LOG_ENCODING)
    return path.open("r", encoding=LOG_ENCODING)


def is_redirected_path(path: Path) -> bool:
    return path.is_symlink() or (sys.platform == "win32" and path.is_junction())


def check_managed_path(root: Path, path: Path) -> None:
    if sys.platform == "win32":
        current = root
        for name in path.relative_to(root).parts:
            current /= name
            if is_redirected_path(current):
                raise FileExistsError(f"Managed path is a symlink or junction: {current}")


def check_windows_component(name: str) -> None:
    if sys.platform == "win32":
        if (not name or name.endswith((" ", ".")) or PureWindowsPath(name).is_reserved()
                or any(char in '<>:"/\\|?*' or ord(char) < 32 for char in name)):
            raise ValueError(f"Cannot use this name in Windows output: {name}")


def check_input_name(path: Path) -> None:
    check_windows_component(path.stem)


def publish_new_file(staging: Path, target: Path) -> None:
    if sys.platform == "win32":
        staging.rename(target)  # Windows rename does not replace an existing destination.
    else:
        staging.replace(target)


def atomic_write_bytes(path: Path, data: bytes, *, new_file: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if new_file:
            publish_new_file(Path(tmp), path)
        elif sys.platform == "win32":
            from windows_cui_runtime import replace_with_retry

            replace_with_retry(tmp, path)
        else:
            os.replace(tmp, path)
    except Exception:
        with suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


if __name__ == "__main__":
    try:
        raise SystemExit(run_windows_cuda_ocr(sys.argv[1:]))
    except (OSError, RuntimeError) as error:
        print(f"Windows CUDA OCR failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
