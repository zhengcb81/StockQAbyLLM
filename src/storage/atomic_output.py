"""Atomic publication of complete StockQA results and owner metadata."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def atomic_write_bytes(path: Path, body: bytes) -> None:
    """Publish a synced sibling file, leaving the old destination on failure."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".stockqa-", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_write_text(path: Path, body: str, *, newline: str | None = None) -> None:
    """Publish UTF-8 with the caller's existing text newline rule."""
    separator = os.linesep if newline is None else newline
    atomic_write_bytes(path, body.replace("\n", separator).encode("utf-8"))
