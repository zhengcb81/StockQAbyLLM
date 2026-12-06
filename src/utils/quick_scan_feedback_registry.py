"""Private lookup of native ledgers captured by StockQA's own feedback producer."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol, Sequence

from src.utils.execution_feedback import OWNER, public_coordinate
from src.utils.quick_scan_result_outbox import strict_json_loads

_REFUSAL_CODE = re.compile(r"[a-z][a-z0-9_-]{0,80}")
_READY_MARKER = re.compile(r"feedback-[0-9a-f]{32}\.ready")
_MARKER_SCOPE = ("owner", "run_id", "attempt_id", "step_id")
_OBSERVATION_REQUIRED = (*_MARKER_SCOPE, "check_id", "expected", "actual")
_OBSERVATION_OPTIONAL = (
    "version",
    "issue_key",
    "evidence_ref",
    "details_ref",
    "parent_step_id",
    "original_occurrence_id",
    "terminal_check_id",
)


class FeedbackBindingWriter(Protocol):
    """Narrow storage port that commits evidence-to-ledger binding rows."""

    def is_storage_error(self, error: BaseException) -> bool: ...

    def bind_ledger_rows(
        self,
        state: Path,
        ledger_location: str,
        bindings: Sequence[tuple[str, str, str]],
        observed: Sequence[tuple[str, str, str, str, str]],
    ) -> None: ...


class FeedbackBindingRepo(FeedbackBindingWriter, Protocol):
    """Narrow storage port for feedback ledger binding rows."""

    def ledger_binding_paths(self, state: Path, evidence: str, attempt_key: str) -> list[str]: ...

    def observed_ledger_rows(
        self, state: Path, evidence: str, attempt_key: str
    ) -> list[tuple[str, str, str]]: ...


def separate_feedback_state(state: Path, ledger: Path) -> None:
    if state.resolve() == ledger.resolve() or (
        state.exists() and ledger.exists() and state.samefile(ledger)
    ):
        raise ValueError("feedback state must differ from work ledger")


def bind_feedback_ledger(
    state: Path, ledger: Path, rows: list[dict], *, repo: FeedbackBindingWriter
) -> None:
    location = str(ledger.resolve())
    bindings = {
        (row["evidence_ref"], row["details_ref"], location)
        for row in rows
        if row.get("details_ref")
    }
    if not bindings:
        return
    separate_feedback_state(state, ledger)
    state.parent.mkdir(parents=True, exist_ok=True)
    observed = {
        (
            row["evidence_ref"],
            row["details_ref"],
            location,
            public_coordinate(row["run_id"]),
            public_coordinate(row["attempt_id"]),
        )
        for row in rows
        if row.get("details_ref")
        and isinstance(row.get("run_id"), str)
        and isinstance(row.get("attempt_id"), str)
    }
    repo.bind_ledger_rows(state, location, sorted(bindings), sorted(observed))


def feedback_ledger(
    state: Path,
    evidence: str,
    attempt: str,
    *,
    origin: tuple[str, str] | None = None,
    repo: FeedbackBindingRepo,
) -> Path | None:
    if not state.is_file():
        return None
    key = "qa-attempt/1/" + attempt
    try:
        if origin is None:
            rows = [(path,) for path in repo.ledger_binding_paths(state, evidence, key)]
        else:
            match = tuple(map(public_coordinate, origin))
            rows = list(
                dict.fromkeys(
                    (path,)
                    for path, run, host_attempt in repo.observed_ledger_rows(state, evidence, key)
                    if isinstance(run, str)
                    and isinstance(host_attempt, str)
                    and (public_coordinate(run), public_coordinate(host_attempt)) == match
                )
            )
    except OSError:
        return None
    except Exception as error:
        if repo.is_storage_error(error):
            return None
        raise
    if len(rows) == 1:
        return Path(rows[0][0])
    return None


def _legacy_scope(ready: dict, origin: tuple[str, str]) -> bool:
    return (
        ready.get("owner") == OWNER
        and "host_process" not in ready
        and ready.get("schema_version") != "feedback-delivery-ready/1"
        and "occurrence_id" not in ready
        and all(
            isinstance(ready.get(field), str) and ready[field].strip() for field in _MARKER_SCOPE
        )
        and tuple(public_coordinate(ready[field]) for field in ("run_id", "attempt_id"))
        == tuple(map(public_coordinate, origin))
    )


def _legacy_row(line: bytes, ready: dict) -> dict | None:
    value = strict_json_loads(line.decode("utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != "feedback-observation/1":
        return None
    if any(
        not isinstance(value.get(field), str) or not value[field].strip()
        for field in _OBSERVATION_REQUIRED
    ):
        return None
    if any(value.get(field) != ready[field] for field in _MARKER_SCOPE):
        return None
    if value.get("origin_owner") not in (None, OWNER):
        return None
    row = {field: value[field] for field in _OBSERVATION_REQUIRED}
    row["origin_owner"] = OWNER
    for field in _OBSERVATION_OPTIONAL:
        item = value.get(field)
        if item is not None:
            if not isinstance(item, str) or not item.strip():
                return None
            row[field] = item
    if any(field in ready and ready[field] != row[field] for field in ("origin_owner", "check_id")):
        return None
    disposition = value.get("disposition")
    if disposition is None:
        disposition = (
            "unknown"
            if "unknown" in (row["expected"], row["actual"])
            else "expected" if row["expected"] == row["actual"] else "deviation"
        )
    if disposition not in ("expected", "deviation", "unknown"):
        return None
    code = value.get("refusal_code")
    if isinstance(code, str) and _REFUSAL_CODE.fullmatch(code):
        row["refusal_code"] = code
    return {**row, "disposition": disposition}


def _legacy_records(marker: Path, origin: tuple[str, str]) -> tuple[dict, ...]:
    ready = strict_json_loads(marker.read_bytes())
    if not isinstance(ready, dict) or not _legacy_scope(ready, origin):
        return ()
    rows: dict[str, dict[str, str]] = {}
    with marker.with_suffix(".jsonl").open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                return ()
            if not line.strip():
                continue
            row = _legacy_row(line, ready)
            if row is None or rows.setdefault(row["check_id"], row) != row:
                return ()
    # Complete the whole packet before making any row evidence of the origin.
    return tuple(rows.values())


def native_observation_retained(
    directory: Path, evidence: str, attempt: str, origin: tuple[str, str]
) -> bool:
    """Read only an intact pre-binding native receipt from the original owner."""
    try:
        markers = tuple(directory.glob("feedback-*.ready"))
    except OSError:
        return False
    details = "qa-attempt/1/" + attempt
    for marker in markers:
        if not _READY_MARKER.fullmatch(marker.name):
            continue
        try:
            rows = _legacy_records(marker, origin)
        except (OSError, ValueError, RecursionError):
            continue
        if any(
            (row.get("evidence_ref"), row.get("details_ref")) == (evidence, details) for row in rows
        ):
            return True
    return False
