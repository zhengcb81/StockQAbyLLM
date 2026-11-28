"""Cross-process lock for append-only owner diagnostics."""

import errno
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def owner_file_lock(path: Path) -> Iterator[None]:
    """Serialize size, rotation and append across all writers of a daily file."""
    with path.open("a+b") as handle:
        handle.seek(0)
        deadline = time.monotonic() + 2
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
                if error.errno not in (errno.EACCES, errno.EAGAIN) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        # Closing the descriptor releases the lock, including on process exit.
        yield
