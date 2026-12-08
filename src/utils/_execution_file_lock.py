"""Cross-process lock for append-only owner diagnostics."""

import errno
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from src.config.settings import (
    FILE_LOCK_MIN_TIMEOUT_SECONDS,
    FILE_LOCK_POLL_INTERVAL_SECONDS,
    FILE_LOCK_TIMEOUT_SECONDS,
)


@contextmanager
def owner_file_lock(path: Path, *, timeout: float = FILE_LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Serialize size, rotation and append across all writers of a daily file."""
    with path.open("a+b") as handle:
        handle.seek(0)
        deadline = time.monotonic() + max(FILE_LOCK_MIN_TIMEOUT_SECONDS, float(timeout))
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                winerr = getattr(error, "winerror", None)
                transient = error.errno in (
                    errno.EACCES,
                    errno.EAGAIN,
                    errno.EDEADLK,
                ) or winerr in (5, 32, 33)
                if not transient or time.monotonic() >= deadline:
                    raise
                time.sleep(FILE_LOCK_POLL_INTERVAL_SECONDS)
        try:
            yield
        finally:
            try:
                handle.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                # Handle close immediately below releases the OS lock regardless.
                pass
