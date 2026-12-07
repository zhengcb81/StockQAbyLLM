"""Native work-history queries and the read-only ledger capability."""

from __future__ import annotations

import time
from contextlib import closing, contextmanager
from typing import Callable, Iterator, Optional, Sequence

from src.interfaces.execution_evidence import ExecutionEvidenceSnapshot
from src.interfaces.quick_scan_work_values import WorkConflictError
from src.interfaces.quick_scan_work_values import validate_safe_identifier as _safe
from src.interfaces.sqlite_reader import CloseableSQLiteReader, SQLiteReadConnection
from src.storage import research_output_repo
from src.storage.attempt_repo import (
    read_attempt_response,
    read_final_checkpoint_response,
    resolution_record,
    response_record,
)
from src.storage.budget_journal import attempt_failure_is_settled, company_request_count
from src.storage.budget_ledger_repo import read_budget_status
from src.storage.c06_observation_repo import (
    assert_complete_observation_binding,
    read_observation_context,
    read_subject_dispatch_receipt,
)
from src.storage.checkpoint_repo import read_external_checkpoint_projection
from src.storage.delivery_outbox_repo import read_delivery_events, read_result_delivery
from src.storage.execution_evidence_repo import execution_snapshot
from src.storage.owner_decision_history_repo import (
    projected_checkpoint_successor,
)
from src.storage.owner_decision_history_repo import (
    read_original_binding as read_owner_binding,
)
from src.storage.owner_decision_history_repo import (
    read_owner_retry_projection,
)
from src.storage.question_pack_repo import read_question_pack
from src.storage.refresh_admission_repo import read_admission_record as read_record
from src.storage.research_intent_repo import ResearchIntentQueries
from src.storage.sqlite_engine import ReadOnlySQLiteEngine
from src.storage.work_archive_repo import WorkArchiveQueries
from src.storage.work_checkpoint_query import (
    read_answer_checkpoint,
    read_verified_checkpoint,
)
from src.storage.work_item_repo import read_work_item
from src.storage.work_record_audit import verify_work_ledger_records
from src.storage.work_schema_program import validate_read_only_layout


class WorkLedgerReadQueries:
    """Work, budget and receipt queries over a connection capability.

    Both adapters use the same query code and schema. Only QuickScanWorkStore
    retains initialization, migrations, mutation and writer transactions.
    """

    def __init__(
        self,
        open_query_connection: Callable[[], CloseableSQLiteReader],
        open_snapshot_connection: Callable[[], CloseableSQLiteReader],
    ) -> None:
        self.__open_query_connection = open_query_connection
        self.__open_snapshot_connection = open_snapshot_connection
        self.__research_intent_queries = ResearchIntentQueries(open_snapshot_connection)
        self.__archive = WorkArchiveQueries(open_snapshot_connection, self.checkpoint_record)

    def company_scan_progress(self, work_item_ids: list[str] | tuple[str, ...]) -> dict:
        """Original native rows and physical request count; detached, read-only."""
        if (
            not isinstance(work_item_ids, (list, tuple))
            or not work_item_ids
            or len(set(work_item_ids)) != len(work_item_ids)
        ):
            raise ValueError("company_scan_exact_work_scope_required")
        rows = []
        with closing(self.__open_snapshot_connection()) as connection:
            for wid in work_item_ids:
                item = read_work_item(connection, wid)
                last = connection.execute(
                    "SELECT * FROM attempt WHERE work_item_id=? " "ORDER BY ordinal DESC LIMIT 1",
                    (wid,),
                ).fetchone()
                checkpoint = connection.execute(
                    "SELECT checkpoint_id FROM answer_checkpoint " "WHERE work_item_id=?", (wid,)
                ).fetchone()
                attempt = None if last is None else dict(last)
                if attempt is not None:
                    attempt["settled"] = attempt_failure_is_settled(connection, last["attempt_id"])
                rows.append(
                    dict(
                        question_id=item["question_id"],
                        checkpoint_id=None if checkpoint is None else checkpoint[0],
                        latest_attempt=attempt,
                    )
                )
            count = company_request_count(connection, work_item_ids)
        return dict(rows=rows, model_requests=count)

    def get_standard_answer(self, work_item_id: str) -> Optional[dict]:
        return self.__archive.get_standard_answer(work_item_id)

    def get_attempt_transmission(self, attempt_id: str) -> dict:
        return self.__archive.get_attempt_transmission(attempt_id)

    def list_delivery_revisions(self, work_item_id: str) -> list[dict]:
        return self.__archive.list_delivery_revisions(work_item_id)

    def list_result_ready_without_delivery(self, *, limit: int = 100) -> list[str]:
        return self.__archive.list_result_ready_without_delivery(limit=limit)

    def list_result_seal_candidates(self) -> list[str]:
        return self.__archive.list_result_seal_candidates()

    def list_result_deliveries(
        self, *, states: Optional[Sequence[str]] = None, limit: int = 100
    ) -> list[dict]:
        return self.__archive.list_result_deliveries(states=states, limit=limit)

    def list_run_items(
        self, run_id: str, scan_id: str, *, include_checkpoints: bool = True
    ) -> list[dict]:
        return self.__archive.list_run_items(
            run_id, scan_id, include_checkpoints=include_checkpoints
        )

    def list_run_refs(self, work_item_id: str) -> list[dict]:
        return self.__archive.list_run_refs(work_item_id)

    def list_attempts(self, work_item_id: str) -> list[dict]:
        return self.__archive.list_attempts(work_item_id)

    def list_events(self, work_item_id: str) -> list[dict]:
        return self.__archive.list_events(work_item_id)

    def find_work_items(
        self,
        *,
        entity_id: str,
        question_ids: Sequence[str],
        limit: int = 1000,
    ) -> dict[str, list[dict]]:
        return self.__archive.find_work_items(
            entity_id=entity_id, question_ids=question_ids, limit=limit
        )

    def read_committed_question_pack(self, pack_id: str) -> dict | None:
        """Read a stable original pack using the current query capability."""
        _safe(pack_id, "pack_id")
        with closing(self.__open_snapshot_connection()) as connection:
            result: dict | None = read_question_pack(connection, pack_id)
            return result

    def research_intents(self) -> ResearchIntentQueries:
        return self.__research_intent_queries

    _response_record = staticmethod(response_record)
    _resolution_record = staticmethod(resolution_record)

    _validate_schema = staticmethod(verify_work_ledger_records)

    def get_attempt_response(self, attempt_id: str) -> Optional[dict]:
        with closing(self.__open_query_connection()) as connection:
            return read_attempt_response(connection, attempt_id)

    def read_external_checkpoint_search(
        self, attempt_id: str, original_receipt: dict, proof: dict
    ) -> dict | None:
        """Verify the physical response and external-use proof in the owner."""
        with closing(self.__open_snapshot_connection()) as connection:
            original = read_attempt_response(connection, attempt_id)
            if original is None or original["receipt"] != original_receipt:
                raise WorkConflictError(
                    "external projection differs from the actual final response"
                )
            return read_external_checkpoint_projection(
                connection, attempt_id, proof, original_receipt=original["receipt"]
            )

    def get_research_visible_output(self, reference: str) -> Optional[dict]:
        """Verify a visible-only original by native physical or SDK attempt ref.

        Absence is unavailable, never permission to resend. A corrupt or
        ambiguous record raises instead of returning replay-safe content.
        """
        with closing(self.__open_snapshot_connection()) as connection:
            return research_output_repo.read_visible_output(connection, reference)

    def get_quick_scan_budget_status(
        self, policy_id: str, *, include_isolation: bool = False
    ) -> dict:
        with closing(self.__open_snapshot_connection()) as connection:
            return read_budget_status(
                connection,
                policy_id,
                validate_legacy_schema=self._validate_schema,
                include_isolation=include_isolation,
            )

    checkpoint_record = staticmethod(read_verified_checkpoint)

    def get_answer_checkpoint(
        self, work_item_id: str, *, allow_research: bool = False, for_recovery: bool = False
    ) -> Optional[dict]:
        with closing(self.__open_query_connection()) as connection:
            return read_answer_checkpoint(
                connection, work_item_id, allow_research=allow_research, for_recovery=for_recovery
            )

    def get_subject_dispatch_receipt(self, attempt_id: str) -> Optional[dict]:
        with closing(self.__open_query_connection()) as connection:
            return read_subject_dispatch_receipt(connection, attempt_id)

    def get_observation_context(self, work_item_id: str) -> Optional[dict]:
        """The frozen context this task was bound to, or None if it predates v6."""
        _safe(work_item_id, "work_item_id")
        with closing(self.__open_query_connection()) as connection:
            return read_observation_context(connection, work_item_id)

    def get_result_delivery(self, work_item_id: str) -> Optional[dict]:
        with closing(self.__open_query_connection()) as connection:
            return read_result_delivery(connection, work_item_id)

    def list_result_delivery_events(self, work_item_id: str) -> list[dict]:
        with closing(self.__open_query_connection()) as connection:
            return read_delivery_events(connection, work_item_id)

    def get_item(self, work_item_id: str) -> dict:
        with closing(self.__open_query_connection()) as connection:
            return dict(read_work_item(connection, work_item_id))

    def get_owner_refresh_binding(self, work_item_id: str) -> Optional[dict]:
        with closing(self.__open_query_connection()) as connection:
            return read_owner_binding(connection, work_item_id)

    def owner_refresh_projection(
        self,
        *,
        entity_id: str,
        question_ids: Sequence[str],
        scope_bindings: dict[str, dict[str, str]],
        include_owner_decisions: bool = False,
    ) -> dict[str, dict]:
        """Self-owned complete projection; never trust a caller's generation map."""
        _safe(entity_id, "entity_id")
        if type(include_owner_decisions) is not bool:
            raise ValueError("owner_refresh_projection_invalid")
        if (
            not question_ids
            or len(question_ids) > 500
            or len(set(question_ids)) != len(question_ids)
        ):
            raise ValueError("owner_refresh_projection_invalid")
        result = {}
        with closing(self.__open_snapshot_connection()) as connection:
            for qid in question_ids:
                _safe(qid, "question_id")
                binding = scope_bindings[qid]
                rows = connection.execute(
                    "SELECT * FROM work_item WHERE entity_id=? AND question_id=? AND scope=? AND scope_id=? ORDER BY generation DESC,created_at DESC,work_item_id",
                    (entity_id, qid, binding["scope"], binding["scope_id"]),
                ).fetchall()

                unresolved = [
                    row
                    for row in rows
                    if row["status"] in {"pending", "leased", "uncertain", "result_ready"}
                    and projected_checkpoint_successor(connection, row) is None
                ]
                row = (unresolved or rows or [None])[0]
                if row is not None:
                    result[qid] = {
                        "work_item_id": row["work_item_id"],
                        "generation": row["generation"],
                        "status": row["status"],
                    }
                    if (
                        include_owner_decisions
                        and connection.execute("PRAGMA user_version").fetchone()[0] >= 19
                    ):
                        decision = read_owner_retry_projection(connection, row["work_item_id"])
                        if decision is not None:
                            result[qid].update(
                                next_retry_at=decision["next_retry_at"],
                                retry_decision_id=decision["decision_id"],
                                retry_purpose=decision["request"]["purpose"],
                                target_generation=decision["request"]["target_generation"],
                                delivery_required=decision["request"]["requires_prior_delivery"]
                                and row["status"] == "result_ready",
                                comparison_controls=decision["request"]["comparison_controls"],
                            )
        return result

    # Public query contracts also used by the original write owner.
    validate_schema = staticmethod(verify_work_ledger_records)
    item_in_transaction = staticmethod(read_work_item)
    response_record = staticmethod(response_record)
    response_for_checkpoint = staticmethod(read_final_checkpoint_response)


READ_ONLY_VIEW_API_METHODS = frozenset(
    {
        "assert_complete_observation_binding",
        "checkpoint_record",
        "connect",
        "continuation_binding_snapshot",
        "current_time",
        "from_transaction",
        "get_answer_checkpoint",
        "company_scan_progress",
        "get_attempt_response",
        "get_quick_scan_budget_status",
        "get_owner_refresh_binding",
        "get_item",
        "get_observation_context",
        "get_registered_refresh_action",
        "get_question_pack",
        "get_research_visible_output",
        "get_result_delivery",
        "read_committed_question_pack",
        "read_external_checkpoint_search",
        "research_intents",
        "list_result_delivery_events",
        "get_standard_answer",
        "get_attempt_transmission",
        "list_delivery_revisions",
        "list_result_ready_without_delivery",
        "list_result_seal_candidates",
        "list_result_deliveries",
        "list_run_items",
        "list_run_refs",
        "list_attempts",
        "list_events",
        "find_work_items",
        "get_subject_dispatch_receipt",
        "inspection_transaction",
        "item_in_transaction",
        "owner_refresh_projection",
        "response_for_checkpoint",
        "response_record",
        "snapshot",
        "validate_schema",
    }
)


class ReadOnlyWorkView(WorkLedgerReadQueries):
    """Compose the owner queries with SQLite's native read-only connection."""

    def __init__(self, path, *, clock: Callable[[], float] = time.time):
        self.__engine = ReadOnlySQLiteEngine(path, validate_read_only_layout)
        self.path = self.__engine.path
        self._clock = clock
        super().__init__(self.__engine.connect, self.__engine.connect_snapshot)

    def connect(self):
        return self.__engine.connect()

    @contextmanager
    def inspection_transaction(self) -> Iterator[SQLiteReadConnection]:
        """Expose only the typed read port for a consistent native snapshot."""
        with self.__engine.snapshot() as connection:
            yield connection

    @property
    def ledger_ref(self) -> str:
        return str(self.path)

    @contextmanager
    def snapshot(self) -> Iterator[ExecutionEvidenceSnapshot]:
        """Read exported execution evidence without passing a connection to the caller."""
        with execution_snapshot(self.__engine) as evidence:
            yield evidence

    @classmethod
    def from_transaction(cls, path, connection):
        """Bind read methods to a caller-owned transaction without taking ownership."""
        view = cls(path)
        view.__engine.borrow_transaction(connection)
        return view

    def current_time(self) -> float:
        return self._clock()

    def assert_complete_observation_binding(self, *args, **kwargs):
        return assert_complete_observation_binding(*args, **kwargs)

    def get_question_pack(self, pack_id: str) -> dict | None:
        """Read the original pack without acquiring the writer's lock."""
        return self.read_committed_question_pack(pack_id)

    def get_registered_refresh_action(self, confirmation_id: str) -> dict | None:
        """Read the original immutable action through its native journal reader."""
        with closing(self.connect()) as connection:
            result: dict | None = read_record(connection, confirmation_id)
            return result

    def continuation_binding_snapshot(
        self, *, entity_id, question_ids, scope_bindings, comparison_refs=()
    ):
        """Read continuation rows and bindings atomically from the original ledger."""
        refs = set(comparison_refs)
        snapshot = ReadOnlyWorkView(self.path, clock=self._clock)
        with snapshot.inspection_transaction():
            rows = snapshot.owner_refresh_projection(
                entity_id=entity_id,
                question_ids=question_ids,
                scope_bindings=scope_bindings,
                include_owner_decisions=bool(refs),
            )
            result = {}
            for qid, row in rows.items():
                comparison = (
                    row["status"] == "delivered"
                    and row.get("retry_purpose") == "comparison"
                    and (row["work_item_id"], row.get("retry_decision_id")) in refs
                )
                if (
                    row["status"] not in {"pending", "leased", "uncertain", "result_ready"}
                    and not comparison
                ):
                    continue
                result[qid] = {
                    "work": row,
                    "binding_record": snapshot.get_owner_refresh_binding(row["work_item_id"]),
                }
            return result
