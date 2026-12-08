"""Atomic publication of complete StockQA results and owner metadata."""

from __future__ import annotations

import logging
import math
import os
import stat
import tempfile
import time
from pathlib import Path

from src.config.settings import (
    ATOMIC_REPLACE_BASE_DELAY_SECONDS,
    ATOMIC_REPLACE_MAX_DELAY_SECONDS,
    resolve_atomic_replace_max_attempts_from_env,
)

logger = logging.getLogger(__name__)

_WINDOWS_TRANSIENT_REPLACE_WINERRORS = frozenset({5, 32, 33})


def _validate_retry_bounds(
    max_attempts: int,
    base_delay: float,
    max_delay: float,
) -> tuple[int, float, float]:
    """Validate retry parameters strictly before touching the filesystem."""
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError(
            f"max_attempts must be an int >= 1 (bool is not allowed), got {max_attempts!r}"
        )
    if isinstance(base_delay, bool) or not isinstance(base_delay, (int, float)):
        raise ValueError(
            f"base_delay must be a finite number > 0 (bool is not allowed), got {base_delay!r}"
        )
    try:
        base = float(base_delay)
    except OverflowError as exc:
        raise ValueError(f"base_delay must be finite, got {base_delay!r}") from exc
    if not math.isfinite(base) or base <= 0.0:
        raise ValueError(f"base_delay must be finite and > 0, got {base_delay!r}")

    if isinstance(max_delay, bool) or not isinstance(max_delay, (int, float)):
        raise ValueError(
            f"max_delay must be a finite number >= base_delay (bool is not allowed), "
            f"got {max_delay!r}"
        )
    try:
        ceiling = float(max_delay)
    except OverflowError as exc:
        raise ValueError(f"max_delay must be finite, got {max_delay!r}") from exc
    if not math.isfinite(ceiling) or ceiling < base:
        raise ValueError(f"max_delay must be finite and >= base_delay ({base}), got {max_delay!r}")
    return max_attempts, base, ceiling


def _is_existing_directory_no_follow(target: Path) -> bool:
    """Return True iff ``target`` itself (without following symlinks) is a directory."""
    try:
        return stat.S_ISDIR(os.lstat(target).st_mode)
    except OSError:
        return False


def _is_transient_windows_replace_error(error: OSError, target: Path) -> bool:
    """Return True strictly for Windows transient sharing/lock errors on non-directory targets.

    Intentionally inspects ``error.winerror`` regardless of host OS so Linux CI
    unit tests attaching synthetic ``.winerror`` values exercise the exact same
    decision branch as Windows. Uses ``os.lstat`` so symlinks are never followed.
    """
    winerror = getattr(error, "winerror", None)
    if winerror not in _WINDOWS_TRANSIENT_REPLACE_WINERRORS:
        return False
    if winerror == 5 and _is_existing_directory_no_follow(target):
        return False
    return True


def _replace_with_retry(
    source: Path,
    target: Path,
    *,
    max_attempts: int | None = None,
    base_delay: float = ATOMIC_REPLACE_BASE_DELAY_SECONDS,
    max_delay: float = ATOMIC_REPLACE_MAX_DELAY_SECONDS,
) -> None:
    """Replace ``target`` with ``source``, retrying only bounded Windows sharing/lock errors."""
    resolved_attempts = (
        resolve_atomic_replace_max_attempts_from_env() if max_attempts is None else max_attempts
    )
    attempts, delay, ceiling = _validate_retry_bounds(resolved_attempts, base_delay, max_delay)
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except OSError as error:
            if not _is_transient_windows_replace_error(error, target):
                raise
            if attempt >= attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2.0, ceiling)


def atomic_write_bytes(
    path: Path,
    body: bytes,
    *,
    max_attempts: int | None = None,
    base_delay: float = ATOMIC_REPLACE_BASE_DELAY_SECONDS,
    max_delay: float = ATOMIC_REPLACE_MAX_DELAY_SECONDS,
) -> None:
    """Publish a synced sibling file, leaving the old destination on failure."""
    resolved_attempts = (
        resolve_atomic_replace_max_attempts_from_env() if max_attempts is None else max_attempts
    )
    attempts, base, ceiling = _validate_retry_bounds(resolved_attempts, base_delay, max_delay)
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
        _replace_with_retry(
            temporary,
            target,
            max_attempts=attempts,
            base_delay=base,
            max_delay=ceiling,
        )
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


def atomic_write_text(
    path: Path,
    body: str,
    *,
    newline: str | None = None,
    max_attempts: int | None = None,
    base_delay: float = ATOMIC_REPLACE_BASE_DELAY_SECONDS,
    max_delay: float = ATOMIC_REPLACE_MAX_DELAY_SECONDS,
) -> None:
    """Publish UTF-8 with the caller's existing text newline rule."""
    separator = os.linesep if newline is None else newline
    atomic_write_bytes(
        path,
        body.replace("\n", separator).encode("utf-8"),
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
    )
