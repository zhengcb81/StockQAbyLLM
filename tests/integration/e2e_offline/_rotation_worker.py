"""Independent rotation worker process for the D6 multi-process race.

``run_multiprocess_rotation_race`` spawns this script as a separate operating
system process. The worker appends JSON lines through the shipped
``DurableRotatingSink``, so the cross-process file lock, the deferred rollover,
``os.fsync`` and the bounded backup shifting under test are the production
implementations and nothing is reimplemented here.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
LOG_NAME = "events.jsonl"
PAD_CHARS = 96


def _parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the worker command line used by the race harness."""
    parser = argparse.ArgumentParser(description="Append JSON lines under rotation")
    parser.add_argument("--log-dir", required=True, type=Path)
    parser.add_argument("--worker", required=True, type=int)
    parser.add_argument("--events", required=True, type=int)
    parser.add_argument("--max-bytes", type=int, default=4096)
    parser.add_argument("--backup-count", type=int, default=40)
    args = parser.parse_args(argv)
    if args.events < 1:
        parser.error("--events must be >= 1")
    if args.max_bytes < 1:
        parser.error("--max-bytes must be >= 1")
    if args.backup_count < 2:
        parser.error("--backup-count must be >= 2")
    return args


def main(argv: list[str] | None = None) -> int:
    """Write every assigned event durably; a dropped event fails the process."""
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    sys.path.insert(0, str(REPO_ROOT))
    from src.utils.logger import DurableRotatingSink

    sink = DurableRotatingSink(
        args.log_dir / LOG_NAME,
        max_bytes=args.max_bytes,
        backup_count=args.backup_count,
        line_sep="\n",
    )
    pid = os.getpid()
    for seq in range(args.events):
        record = {
            "event": "rotation_race",
            "pid": pid,
            "seq": seq,
            "pad": "p" * PAD_CHARS,
        }
        if not sink.write_json_record(record):
            print(f"worker {args.worker}: event {seq} was not persisted", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
