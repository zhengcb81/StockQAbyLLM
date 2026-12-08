"""Atomic publication of complete StockQA results and owner metadata."""

from __future__ import annotations

import logging
import os
import tempfile
import time
from pathlib import Path

from src.config.settings import (
    ATOMIC_REPLACE_BASE_DELAY_SECONDS,
    ATOMIC_REPLACE_MAX_ATTEMPTS,
    ATOMIC_REPLACE_MAX_DELAY_SECONDS,
)

logger = logging.getLogger(__name__)

_WINDOWS_TRANSIENT_REPLACE_WINERRORS = frozenset({5, 32, 33})


def _is_transient_windows_replace_error(error: OSError, target: Path) -> bool:
    """Return True strictly for Windows transient sharing/lock errors on non-directory targets.

    Intentionally inspects ``error.winerror`` regardless of host OS so Linux CI
    unit tests attaching synthetic ``.winerror`` values exercise the exact same
    decision branch as Windows.
    """
    winerror = getattr(error, "winerror", None)
    if winerror not in _WINDOWS_TRANSIENT_REPLACE_WINERRORS:
        return False
    if winerror == 5 and os.path.isdir(target):
        return False
    return True


def _replace_with_retry(
    source: Path,
    target: Path,
    *,
    max_attempts: int = ATOMIC_REPLACE_MAX_ATTEMPTS,
    base_delay: float = ATOMIC_REPLACE_BASE_DELAY_SECONDS,
    max_delay: float = ATOMIC_REPLACE_MAX_DELAY_SECONDS,
) -> None:
    """Replace ``target`` with ``source``, retrying only bounded Windows sharing/lock errors."""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except OSError as error:
            if not _is_transient_windows_replace_error(error, target):
                raise
            if attempt >= attempts - 1:
                raise
            delay = min(base_delay * (2**attempt), max_delay)
            time.sleep(delay)


def atomic_write_bytes(path: Path, body: bytes) -> None:
    """Publish a synced sibling file, leaving the old destination on failure."""
    target = Path(path)
    temporary: Path | None = None
    replaced = False
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".stockqa-", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        _replace_with_retry(temporary, target)
        replaced = True
    finally:
        if temporary is not None and not replaced:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "Failed to remove temporary file %s after aborted atomic write",
                    temporary,
                    exc_info=True,
                )


def atomic_write_text(path: Path, body: str, *, newline: str | None = None) -> None:
    """Publish UTF-8 with the caller's existing text newline rule."""
    separator = os.linesep if newline is None else newline
    atomic_write_bytes(path, body.replace("\n", separator).encode("utf-8"))
