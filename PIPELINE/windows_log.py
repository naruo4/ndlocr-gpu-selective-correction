"""Normalize diagnostic streams before Windows subprocess output reaches a log."""

from codecs import BOM_UTF16_LE
from queue import SimpleQueue
from threading import Thread

ASCII_LOG_BYTES = b"\t\r\n\x1b" + bytes(range(32, 127))


def log_lines(stream):
    """Read UTF-8 and Windows wide log records, including BOM-less UTF-16LE."""
    pending = bytearray()
    while True:
        chunk = stream.read1(4096)
        pending.extend(chunk)
        while pending:
            # Native wide diagnostics generally begin with an ASCII timestamp,
            # escape sequence, or label. A wide newline also identifies records
            # whose first characters are Japanese.
            newline = pending.find(b"\n")
            wide = (
                pending.startswith(BOM_UTF16_LE)
                or len(pending) >= 2 and pending[0] in ASCII_LOG_BYTES and pending[1] == 0
                or newline >= 0 and newline % 2 == 0 and pending[newline + 1:newline + 2] == b"\0"
            )
            if wide:
                newline = pending.find(b"\n\x00")
                while newline >= 0 and newline % 2:
                    newline = pending.find(b"\n\x00", newline + 1)
                end = newline + 2 if newline >= 0 else 0
                encoding = "utf-16-le"
            else:
                end = newline + 1
                encoding = "utf-8"
                if chunk and end == len(pending) and newline % 2 == 0:
                    # The LF may have arrived without the high byte of a wide
                    # newline. Emit valid UTF-8 progress immediately.
                    try:
                        pending.decode("utf-8")
                    except UnicodeDecodeError:
                        break
            if not end:
                if chunk:
                    break
                end = len(pending)
            record = pending[:end].decode(encoding, errors="replace").removeprefix("\ufeff")
            del pending[:end]
            yield record.replace("\x00", r"\x00").replace("\r\n", "\n").replace("\r", "\n")
        if not chunk:
            return


def forward_output(proc, stdout, stderr):
    """Drain stdout and stderr independently, then write complete text lines."""
    messages = SimpleQueue()

    def collect(pipe, destination):
        try:
            for line in log_lines(pipe):
                messages.put((destination, line))
        except Exception as error:
            messages.put((None, error))
        finally:
            messages.put((None, None))

    readers = [Thread(target=collect, args=(pipe, target), daemon=True) for pipe, target in (
        (proc.stdout, stdout), (proc.stderr, stderr),
    )]
    for reader in readers:
        reader.start()
    remaining = len(readers)
    while remaining:
        destination, value = messages.get()
        if destination is not None:
            destination.write(value)
            destination.flush()
        elif value is None:
            remaining -= 1
        else:
            raise value
    for reader in readers:
        reader.join()
