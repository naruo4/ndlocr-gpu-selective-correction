"""Windows file locking, process lifetime and font checks."""

from contextlib import contextmanager, suppress
import ctypes
from ctypes import wintypes
import errno
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import signal
import subprocess
import sys
import threading
import time

from windows_log import forward_output

JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
SHIFTJIS_CHARSET = 128
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_ALL = 0x7
OPEN_EXISTING = 3
OPEN_ALWAYS = 4
FILE_ATTRIBUTE_NORMAL = 0x80
ERROR_SHARING_VIOLATION = 32
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
DETACHED_PROCESS = 0x8
CREATE_NO_WINDOW = 0x08000000
HANDLE_INHERITANCE_LOCK = threading.Lock()


@contextmanager
def try_file_lock(path: Path):
    import msvcrt

    # A stable file and a byte range at offset zero avoid unlink/recreate races.
    with path.open("a+b") as stream:
        stream.seek(0)
        fd = stream.fileno()
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if error.errno != errno.EACCES:
                raise
            yield None
        else:
            try:
                yield fd
            finally:
                stream.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


class BasicJobLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class JobIoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class ExtendedJobLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", BasicJobLimits),
        ("IoInfo", JobIoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def win_function(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


@contextmanager
def process_job():
    """Keep the kill-on-close Job handle in the process supervising its child."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = win_function(kernel, "CreateJobObjectW", wintypes.HANDLE, ctypes.c_void_p, wintypes.LPCWSTR)
    close = win_function(kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    configure = win_function(kernel, "SetInformationJobObject", wintypes.BOOL, wintypes.HANDLE,
                             ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    open_process = win_function(kernel, "OpenProcess", wintypes.HANDLE,
                                wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    assign = win_function(kernel, "AssignProcessToJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE)
    job = create(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedJobLimits()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not configure(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

        def assign_process(pid):
            process = open_process(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
            if not process:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not assign(job, process):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                close(process)

        yield assign_process
    finally:
        close(job)


def open_file_handle(path, access, sharing, disposition):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = win_function(kernel, "CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR,
                          wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    handle = create(str(path), access, sharing, None, disposition, FILE_ATTRIBUTE_NORMAL, None)
    if handle == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def close_handle(handle):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    win_function(kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)(handle)


@contextmanager
def try_worker_lock(path):
    # Unlike a Windows byte-range lock, the exclusive sharing mode continues
    # to protect this file across inherited copies of the same open handle.
    try:
        handle = open_file_handle(path, GENERIC_READ | GENERIC_WRITE, 0, OPEN_ALWAYS)
    except OSError as error:
        if getattr(error, "winerror", None) != ERROR_SHARING_VIOLATION:
            raise
        yield None
    else:
        try:
            yield handle
        finally:
            close_handle(handle)


def open_shared_read(path, *, encoding):
    import msvcrt

    handle = open_file_handle(path, GENERIC_READ, FILE_SHARE_ALL, OPEN_EXISTING)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except (OSError, ValueError, OverflowError):
        close_handle(handle)
        raise
    try:
        return os.fdopen(fd, "r", encoding=encoding)
    except BaseException:
        os.close(fd)
        raise


def replace_with_retry(source, target):
    # Windows can briefly deny replacement while a reader or scanner has
    # the old metadata open. Preserve the original if the conflict persists.
    for attempt in range(6):
        try:
            os.replace(source, target)
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in {5, ERROR_SHARING_VIOLATION, 33} or attempt == 5:
                raise
            time.sleep(0.05)


def popen(command, *, lock_token=None, env=None, **kwargs):
    # Windows venv's python.exe launches another process. Bypass the redirector
    # so Job assignment applies to the interpreter itself before the gate opens.
    # Preserve the venv using the same mechanism as CPython multiprocessing.
    if os.path.normcase(command[0]) == os.path.normcase(sys.executable):
        if os.path.normcase(sys.executable) != os.path.normcase(sys._base_executable):
            command = [sys._base_executable, *command[1:]]
            env = {**(os.environ if env is None else env), "__PYVENV_LAUNCHER__": sys.executable}
        elif sys.flags.ignore_environment:
            # The embeddable ._pth ignores PYTHON* settings. Keep user site off.
            command = [command[0], "-I", "-B", "-X", "utf8", "-u", *command[1:]]
    if env is not None:
        kwargs["env"] = env

    if lock_token is None:
        return subprocess.Popen(command, **kwargs)

    # Only explicitly listed native handles are passed to the child.
    with HANDLE_INHERITANCE_LOCK:
        original = os.get_handle_inheritable(lock_token)
        os.set_handle_inheritable(lock_token, True)
        try:
            startup = subprocess.STARTUPINFO()
            startup.lpAttributeList = {"handle_list": [lock_token]}
            return subprocess.Popen(command, startupinfo=startup, close_fds=True, **kwargs)
        finally:
            os.set_handle_inheritable(lock_token, original)


def utf8_environment(env, encoding="utf-8"):
    return {**env, "PYTHONUTF8": "1", "PYTHONIOENCODING": encoding, "PYTHONUNBUFFERED": "1"}


def start_worker(command, *, cwd, env, log, lock_token):
    # The supervisor survives HTTP server shutdown. It owns the worker's
    # Job Object and keeps the GPU lock until the worker tree is gone.
    supervisor = [sys.executable, "-B", str(Path(__file__).resolve()), "worker",
                  str(lock_token), *command, str(lock_token)]
    return popen(supervisor, lock_token=lock_token, cwd=cwd, env=utf8_environment(env),
                 creationflags=DETACHED_PROCESS, stdin=subprocess.DEVNULL,
                 stdout=log, stderr=subprocess.STDOUT)


@contextmanager
def managed_process(command, *, lock_token=None, forward_worker=False, stderr=subprocess.STDOUT, **kwargs):
    proc = None
    assigned = False
    handle_arg = str(lock_token) if lock_token is not None else "-"
    mode = "worker-entry" if forward_worker else "stage"
    gate = [sys.executable, "-B", str(Path(__file__).resolve()), mode, handle_arg, *command]
    flags = subprocess.CREATE_NEW_PROCESS_GROUP
    if lock_token is not None:
        flags |= CREATE_NO_WINDOW
    try:
        with process_job() as assign:
            proc = popen(gate, lock_token=lock_token, stdin=subprocess.PIPE, stderr=stderr,
                         creationflags=flags, text=True, **kwargs)
            assign(proc.pid)
            assigned = True
            # EOF without this byte prevents startup if assignment fails or
            # the supervising process exits before the child is contained.
            proc.stdin.write("1")
            proc.stdin.close()
            yield proc
        # Closing the job terminates any descendants which outlived its leader.
    finally:
        if proc is not None:
            if not assigned and proc.poll() is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            with suppress(BrokenPipeError):
                proc.stdin.close()
            proc.wait()


def stream_lines(messages, cancel_requested=None):
    # Wait in bounded intervals so Ctrl+C or a GUI request can be noticed
    # even while the Windows pipe reader is blocked in ReadFile.
    while True:
        if cancel_requested and cancel_requested():
            raise KeyboardInterrupt
        try:
            item = messages.get(timeout=0.2)
        except Empty:
            continue
        if item is None:
            return
        if isinstance(item, Exception):
            raise item
        yield item


def run_checked(command, *, cwd=None, env=None, capture=False):
    stdout = subprocess.PIPE if capture else None
    with managed_process(command, cwd=cwd, env=utf8_environment(os.environ if env is None else env),
                         stdout=stdout, stderr=None, encoding="utf-8", errors="replace") as proc:
        output, _ = proc.communicate()
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, command, output=output)
    return output


@contextmanager
def logged_process(command, *, cwd, env, encoding, errors, lock_token=None, cancel_requested=None):
    reader = None
    proc = None
    try:
        with managed_process(command, lock_token=lock_token, cwd=cwd, env=utf8_environment(env, encoding),
                             stdout=subprocess.PIPE, encoding=encoding, errors=errors, bufsize=1) as proc:
            messages = SimpleQueue()

            def read_output():
                try:
                    for line in proc.stdout:
                        messages.put(line)
                except Exception as error:
                    messages.put(error)
                finally:
                    messages.put(None)

            reader = threading.Thread(target=read_output)
            reader.start()
            try:
                yield proc, stream_lines(messages, cancel_requested)
            except KeyboardInterrupt:
                if lock_token is None and proc.poll() is None:
                    try:
                        proc.send_signal(signal.CTRL_BREAK_EVENT)
                    except OSError:
                        pass  # Closing the job also works without a console.
                    else:
                        with suppress(subprocess.TimeoutExpired):
                            proc.wait(timeout=5)
                raise
    finally:
        if reader is not None:
            reader.join()
        if proc is not None:
            proc.stdout.close()


@contextmanager
def defer_interrupt():
    """Finish verified publication before honoring Ctrl+C."""
    requested = False

    def remember_interrupt(*_):
        nonlocal requested
        requested = True

    previous = signal.signal(signal.SIGINT, remember_interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
    if requested:
        raise KeyboardInterrupt


class LogFont(ctypes.Structure):
    _fields_ = [
        *[(name, wintypes.LONG) for name in ("height", "width", "escapement", "orientation", "weight")],
        *[(name, ctypes.c_ubyte) for name in (
            "italic", "underline", "strikeout", "charset", "out_precision",
            "clip_precision", "quality", "pitch_and_family",
        )],
        ("face_name", wintypes.WCHAR * 32),
    ]


def check_japanese_font():
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    create_dc = win_function(gdi, "CreateCompatibleDC", wintypes.HDC, wintypes.HDC)
    delete_dc = win_function(gdi, "DeleteDC", wintypes.BOOL, wintypes.HDC)
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.POINTER(LogFont), ctypes.c_void_p,
                                       wintypes.DWORD, ctypes.c_ssize_t)
    enumerate_fonts = win_function(gdi, "EnumFontFamiliesExW", ctypes.c_int, wintypes.HDC,
                                   ctypes.POINTER(LogFont), callback_type, ctypes.c_ssize_t, wintypes.DWORD)
    dc = create_dc(None)
    if not dc:
        raise ctypes.WinError(ctypes.get_last_error())
    found = False

    @callback_type
    def font_match(font, *_):
        nonlocal found
        found = font.contents.charset == SHIFTJIS_CHARSET
        return int(not found)

    try:
        query = LogFont(charset=SHIFTJIS_CHARSET)
        enumerate_fonts(dc, ctypes.byref(query), font_match, 0, 0)
        if not found:
            # GDI can omit private fonts from a wildcard enumeration.
            query.face_name = "Noto Sans CJK JP"
            enumerate_fonts(dc, ctypes.byref(query), font_match, 0, 0)
    finally:
        delete_dc(dc)
    if not found:
        raise RuntimeError("日本語フォントが見つかりません。Windows の「日本語補助フォント」を追加してください。")


def run_child(mode, handle_arg, *command):
    lock_token = None if handle_arg == "-" else int(handle_arg)
    if mode == "worker":
        # Python's UTF-8 worker logs go straight to the file so its recorded
        # byte offsets stay in sync with the bytes visible to the HTTP server.
        with managed_process(command, lock_token=lock_token, forward_worker=True) as proc:
            return proc.wait()
    if mode not in {"stage", "worker-entry"} or sys.stdin.read(1) != "1":
        return 1
    flags = CREATE_NO_WINDOW if lock_token is not None else 0
    if mode == "worker-entry":
        with popen(command, lock_token=lock_token, stdin=subprocess.DEVNULL,
                   creationflags=flags) as proc:
            return proc.wait()
    # ORT and other native code can bypass PYTHONIOENCODING. Keep raw
    # stdout/stderr separate and normalize both before forwarding to the worker.
    proc = popen(command, lock_token=lock_token, stdin=subprocess.DEVNULL, creationflags=flags,
                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        forward_output(proc, sys.stdout, sys.stderr)
    except BaseException:
        if proc.poll() is None:
            with suppress(ProcessLookupError):
                proc.kill()
        proc.wait()
        raise
    proc.stdout.close()
    proc.stderr.close()
    return proc.wait()


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        raise SystemExit(run_child(*sys.argv[1:]))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
