"""Windows file locking, process lifetime and font checks for the CUI."""

from contextlib import contextmanager, suppress
import ctypes
from ctypes import wintypes
import errno
from pathlib import Path
from queue import Empty, SimpleQueue
import signal
import subprocess
import sys
import threading

JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
SHIFTJIS_CHARSET = 128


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
    """Keep the kill-on-close Job handle in the CUI parent only."""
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


def stream_lines(messages):
    # Wait in bounded intervals so the main thread can receive Ctrl+C when the
    # child is silent and the Windows pipe reader is blocked in ReadFile.
    while True:
        try:
            item = messages.get(timeout=0.2)
        except Empty:
            continue
        if item is None:
            return
        if isinstance(item, Exception):
            raise item
        yield item


@contextmanager
def logged_process(command, *, cwd, env, encoding, errors):
    reader = None
    proc = None
    assigned = False
    child_env = {**env, "PYTHONUTF8": "1", "PYTHONIOENCODING": encoding, "PYTHONUNBUFFERED": "1"}
    try:
        with process_job() as assign:
            proc = subprocess.Popen(
                [sys.executable, "-B", str(Path(__file__).resolve()), *command],
                cwd=cwd, env=child_env, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding=encoding, errors=errors, bufsize=1,
            )
            assign(proc.pid)
            assigned = True
            # The child cannot start the stage until it has joined this job.
            proc.stdin.write("1")
            proc.stdin.close()
            messages = SimpleQueue()

            def read_output():
                try:
                    for line in proc.stdout:
                        messages.put(line)
                except OSError as error:
                    messages.put(error)
                finally:
                    messages.put(None)

            reader = threading.Thread(target=read_output)
            reader.start()
            try:
                yield proc, stream_lines(messages)
            except KeyboardInterrupt:
                if proc.poll() is None:
                    with suppress(OSError):
                        proc.send_signal(signal.CTRL_BREAK_EVENT)
                    with suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=5)
                raise
        # Closing the job terminates any descendants which outlived its leader.
    finally:
        if proc is not None:
            if not assigned and proc.poll() is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            with suppress(BrokenPipeError):
                proc.stdin.close()
            proc.wait()
            if reader is not None:
                reader.join()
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
    finally:
        delete_dc(dc)
    if not found:
        raise RuntimeError("日本語フォントが見つかりません。Windows の「日本語補助フォント」を追加してください。")


if __name__ == "__main__":
    # EOF means the parent exited before assigning the process to its job.
    if sys.stdin.read(1) != "1":
        raise SystemExit(1)
    try:
        raise SystemExit(subprocess.run(sys.argv[1:], stdin=subprocess.DEVNULL).returncode)
    except KeyboardInterrupt:
        raise SystemExit(130) from None
