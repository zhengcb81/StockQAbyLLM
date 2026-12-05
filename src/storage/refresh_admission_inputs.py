"""Read exact frozen deployment files for native permissions and admission."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from src.interfaces.quick_scan_work_values import AdmissionRejected as AdmissionRejected
from src.utils.quick_scan_result_outbox import strict_json_loads

MAX_BYTES = 64 * 1024 * 1024
ROOT_KEYS = {
    "stockwiki_code_root",
    "stockwiki_workspace_root",
    "iqs_code_root",
    "iqs_release_root",
}
PATH_KEYS = ROOT_KEYS | {
    "execution_inputs_root",
    "work_store",
    "budget_policy_file",
    "runs_dir",
}
CONFIG_KEYS = PATH_KEYS | {"protocol", "consumer_id"}


def read_inspection_json(path: Path):
    """Read the JSON document shared by the refresh inspection and publication CLIs."""
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("refresh_input_too_large")
    return strict_json_loads(raw.decode("utf-8-sig"))


def verified_admission_path(path: Path | str, *, directory: bool = False) -> Path:
    """Check before resolve/open, including Windows junction ancestors."""
    path = Path(path).absolute()
    try:
        for current in (path, *path.parents):
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise AdmissionRejected("refresh_admission_link_forbidden")
        if directory:
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise AdmissionRejected("refresh_admission_directory_required")
        else:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise AdmissionRejected("refresh_admission_regular_input_required")
    except OSError as error:
        raise AdmissionRejected("refresh_admission_input_unavailable") from error
    return path


def read_admission_snapshot(path: Path | str) -> tuple[dict, bytes]:
    path = verified_admission_path(path)
    try:
        before = path.lstat()
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            raw = stream.read(MAX_BYTES + 1)
        after = path.lstat()
        keys = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_nlink")
        if (
            len(raw) > MAX_BYTES
            or len(raw) != before.st_size
            or any(
                getattr(before, k) != getattr(opened, k) or getattr(before, k) != getattr(after, k)
                for k in keys
            )
            or getattr(after, "st_file_attributes", 0) & 0x400
        ):
            raise AdmissionRejected("refresh_admission_input_changed_or_too_large")
        document = strict_json_loads(raw.decode("utf-8"))
        if not isinstance(document, dict):
            raise AdmissionRejected("refresh_admission_object_required")
        return document, raw
    except (OSError, UnicodeError, ValueError) as error:
        if isinstance(error, AdmissionRejected):
            raise
        raise AdmissionRejected("refresh_admission_strict_input_required") from error


def safe_read(path: Path | str) -> dict:
    return read_admission_snapshot(path)[0]
