"""Q10 residual glue: settle a Q07 answer checkpoint into a C06 delivery.

One direction only — checkpoint -> sealed package, or a durable block record.
Nothing here re-asks a question, replaces a sealed package, or invents an
authority/execution field. Restart recovery re-runs the SAME function with
zero model calls (JOB-07 / DB-07).

Authority 1.0.0 keeps its historical compact behaviour unchanged. Authority
2.0.0 seals ONLY a complete Observation assembled from the durable frozen
context, the durable full standard answer and the original attempt instants;
anything missing is a durable block, and a historical package that cannot be
improved stays exactly as it was written.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from src.utils.logger import get_logger, log_caught_failure
from src.utils.quick_scan_c06_adapter import (
    MissingC06Fields,
    build_c06_package,
    build_complete_c06_package,
)
from src.utils.quick_scan_c06_authority import (
    AUTHORITY_SCHEMA_VERSION_V2,
    authority_adapter_input,
)
from src.utils.quick_scan_observation_context import (
    bind_context_to_work_item,
    validate_resumed_context_compatibility,
)
from src.utils.quick_scan_work_store import (
    LeaseFencedError,
    QuickScanWorkStore,
    WorkConflictError,
    unmapped_run_scan_pairs,
)

logger = get_logger(__name__)

BLOCK_AUTHORITY = "c06_authority_unavailable"
BLOCK_ADAPTER = "c06_adapter_missing_fields"
BLOCK_CONTEXT = "c06_observation_context_unavailable"
BLOCK_CONTEXT_CONFLICT = "c06_observation_context_conflict"
BLOCK_RUN_SCAN = "c06_run_scan_unbound"
BLOCK_STANDARD_ANSWER = "c06_standard_answer_unavailable"
BLOCK_ATTEMPT = "c06_attempt_send_intent_unavailable"
BLOCK_RECEIPT = "c06_durable_response_unavailable"
HISTORICAL_READONLY = "historical_package_readonly"

__all__ = [
    "AUTHORITY_SCHEMA_VERSION_V2",
    "BLOCK_ADAPTER",
    "BLOCK_ATTEMPT",
    "BLOCK_AUTHORITY",
    "BLOCK_CONTEXT",
    "BLOCK_CONTEXT_CONFLICT",
    "BLOCK_RUN_SCAN",
    "BLOCK_RECEIPT",
    "BLOCK_STANDARD_ANSWER",
    "HISTORICAL_READONLY",
    "get_matching_sealed_delivery",
    "seal_pending_deliveries",
    "seal_result_delivery",
]


def _send_intent_iso(epoch: Any, *, preserve_precision: bool = False) -> str | None:
    """The original dispatch instant as UTC ISO-8601, never a clock read now."""
    if epoch is None:
        return None
    try:
        instant = datetime.fromtimestamp(float(epoch), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return instant.isoformat(timespec="auto" if preserve_precision else "seconds").replace(
        "+00:00", "Z"
    )


def _complete_package(
    store: QuickScanWorkStore,
    work_item_id: str,
    authority: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Build the complete package for one checkpoint, or name the missing input."""
    checkpoint = store.get_answer_checkpoint(work_item_id, allow_research=True)
    if checkpoint is None:
        return None, BLOCK_ADAPTER
    stored = store.get_observation_context(work_item_id)
    if stored is None:
        return None, BLOCK_CONTEXT
    if stored["context_sha256"] != authority.get("observation_context_sha256"):
        current_context = authority.get("observation_context")
        current_sha256 = authority.get("observation_context_sha256")
        if not isinstance(current_context, dict) or not isinstance(current_sha256, str):
            return None, BLOCK_CONTEXT_CONFLICT
        try:
            validate_resumed_context_compatibility(
                stored["context"],
                current_context,
                original_sha256=stored["context_sha256"],
                current_sha256=current_sha256,
            )
        except ValueError:
            return None, BLOCK_CONTEXT_CONFLICT
    standard = store.get_standard_answer(work_item_id)
    if standard is None:
        return None, BLOCK_STANDARD_ANSWER
    item = store.get_item(work_item_id)
    try:
        bound = bind_context_to_work_item(
            stored["context"], work_item=item, question_id=item["question_id"]
        )
    except ValueError as error:
        log_caught_failure(logger, error, 30, "封存上下文绑定拒绝（%s）：%s", work_item_id, error)
        return None, BLOCK_CONTEXT
    # QR2B shared gate: the frozen run/scan labels of this context must be
    # part of the durable mapping this work item's actual attempts were
    # recorded under — verified here, never re-labelled to fit. The exact
    # same rule guards prepare/supersede in the work store.
    run_refs = {(row["run_id"], row["scan_id"]) for row in store.list_run_refs(work_item_id)}
    if unmapped_run_scan_pairs(stored["context"], run_refs):
        logger.warning(
            "封存 run/scan 绑定拒绝（%s）：冻结 run/scan 未映射到该 work 的实际执行",
            work_item_id,
        )
        return None, BLOCK_RUN_SCAN
    try:
        transmission = store.get_attempt_transmission(checkpoint["attempt_id"])
    except KeyError:
        return None, BLOCK_ATTEMPT
    started_at = _send_intent_iso(
        transmission.get("send_intent_at"),
        preserve_precision=stored["context"]["schema"]
        == "stockqa.quick_scan_observation_context/2.0.0",
    )
    if started_at is None:
        return None, BLOCK_ATTEMPT
    durable_response = None
    if bound["metadata"]["schema_version"] == "1.2.0":
        try:
            durable_response = store.get_attempt_response(checkpoint["attempt_id"])
        except ValueError:
            return None, BLOCK_RECEIPT
        if durable_response is None:
            return None, BLOCK_RECEIPT
    provenance = checkpoint["payload"]["provenance"]
    # get_answer_checkpoint has revalidated this summary against its actual intent.
    answer_sources = list(
        dict.fromkeys(
            list(provenance.get("source_urls") or [])
            + [r["source_url"] for r in provenance.get("provided_context_sources", [])]
        )
    )
    try:
        package = build_complete_c06_package(
            checkpoint["payload"],
            authority=authority_adapter_input(authority),
            context=bound,
            standard_answer=standard["answer"],
            started_at=started_at,
            durable_response=durable_response,
            answer_source_urls=answer_sources,
        )
    except MissingC06Fields as error:
        log_caught_failure(logger, error, 30, "完整 C06 封存拒绝（%s）：%s", work_item_id, error)
        return None, BLOCK_ADAPTER
    return package, None


def _block(store: QuickScanWorkStore, work_item_id: str, reason_code: str) -> dict[str, Any]:
    record = store.mark_result_delivery_blocked(work_item_id, reason_code)
    logger.warning("C06 封存阻断（%s）：%s", work_item_id, reason_code)
    return {
        "action": "blocked",
        "work_item_id": work_item_id,
        "state": record["state"],
        "block_code": reason_code,
    }


def _sealed_outcome(work_item_id: str, record: dict[str, Any], action: str) -> dict[str, Any]:
    return {
        "action": action,
        "work_item_id": work_item_id,
        "state": record["state"],
        "package_id": record["package_id"],
        "item_id": record.get("item_id"),
        "observation_id": record.get("observation_id"),
        "payload_sha256": record.get("payload_sha256"),
        "delivery_key": record.get("delivery_key"),
    }


def seal_result_delivery(
    store: QuickScanWorkStore,
    work_item_id: str,
    *,
    authority: dict[str, Any] | None,
    publisher_authority: object = None,
) -> dict[str, Any]:
    """Seal the checkpoint of one result-ready work item, or durably block it.

    Returns a bounded action record: ``already_sealed`` / ``sealed`` /
    ``superseded`` / ``blocked`` / ``left_in_flight``. A missing or invalid
    authority and any field the adapter refuses to derive both become a durable
    block while the work item stays ``result_ready`` — the answer is never
    re-asked.
    """
    from src.utils.quick_scan_result_outbox import canonical_bytes

    checkpoint = store.get_answer_checkpoint(work_item_id, allow_research=True)
    if checkpoint is not None and checkpoint["checkpoint_schema_version"] == 3:
        from .quick_scan_saved_research_publication import (
            require_saved_publication_authority,
        )

        require_saved_publication_authority(
            checkpoint["payload"]["publication"], publisher_authority, clock=store.now
        )
    existing = store.get_result_delivery(work_item_id)
    sealed = existing is not None and existing.get("package") is not None

    if isinstance(authority, dict) and authority.get("schema_version") in {
        AUTHORITY_SCHEMA_VERSION_V2,
        "3.0.0",
    }:
        package, missing = _complete_package(store, work_item_id, authority)
        if package is None or missing is not None:
            reason = missing or BLOCK_ADAPTER
            if not sealed or existing is None:
                return _block(store, work_item_id, reason)
            # A historical sealed package is read-only: it is neither downgraded
            # to a block nor silently upgraded from its compact body.
            return {
                "action": "left_in_flight",
                "work_item_id": work_item_id,
                "state": existing["state"],
                "reason": HISTORICAL_READONLY,
                "block_code": reason,
            }
        if sealed and existing is not None:
            if existing["package_bytes"] == canonical_bytes(package):
                return {
                    "action": "already_sealed",
                    "work_item_id": work_item_id,
                    "state": existing["state"],
                    "package_id": existing["package_id"],
                }
            if existing["state"] != "ready":
                # send_uncertain must be reconciled first, and a terminal
                # delivery is never reopened or re-dispatched.
                return {
                    "action": "left_in_flight",
                    "work_item_id": work_item_id,
                    "state": existing["state"],
                    "reason": (
                        "reconcile_before_supersede"
                        if existing["state"] == "send_uncertain"
                        else "terminal_delivery_readonly"
                    ),
                }
            superseded = store.supersede_result_delivery(work_item_id, package)
            logger.info(
                "C06 新修订已封存（%s）→ revision %s（supersedes %s）",
                work_item_id,
                superseded.get("revision"),
                superseded.get("supersedes_revision"),
            )
            return {
                **_sealed_outcome(work_item_id, superseded, "superseded"),
                "revision": superseded.get("revision"),
                "supersedes_revision": superseded.get("supersedes_revision"),
                "supersedes_package_id": superseded.get("supersedes_package_id"),
            }
        record = store.prepare_result_delivery(
            work_item_id, package, publisher_authority=publisher_authority
        )
        logger.info("C06 完整包已封存（%s）→ %s", work_item_id, record["package_id"])
        revisions = store.list_delivery_revisions(work_item_id)
        return {
            **_sealed_outcome(work_item_id, record, "sealed"),
            "revision": revisions[-1]["revision"] if revisions else None,
        }

    if sealed and existing is not None:
        return {
            "action": "already_sealed",
            "work_item_id": work_item_id,
            "state": existing["state"],
            "package_id": existing["package_id"],
        }
    if existing is not None and existing["state"] != "blocked":
        # ready / send_uncertain / terminal: the immutable package exists
        # (or the delivery is mid-flight); never rebuild or replace it.
        return {
            "action": "left_in_flight",
            "work_item_id": work_item_id,
            "state": existing["state"],
        }

    checkpoint = store.get_answer_checkpoint(work_item_id, allow_research=True)
    if checkpoint is None:
        raise ValueError("result-ready work item has no answer checkpoint")

    try:
        adapter_input = authority_adapter_input(authority)
    except MissingC06Fields as error:
        log_caught_failure(logger, error, 30, "C06 封存阻断（%s）：%s", work_item_id, error)
        return _block(store, work_item_id, BLOCK_AUTHORITY)

    try:
        compact = build_c06_package(checkpoint["payload"], authority=adapter_input)
    except MissingC06Fields as error:
        log_caught_failure(logger, error, 30, "C06 封存阻断（%s）：%s", work_item_id, error)
        return _block(store, work_item_id, BLOCK_ADAPTER)

    record = store.prepare_result_delivery(work_item_id, compact)
    logger.info("C06 包已封存（%s）→ %s", work_item_id, record["package_id"])
    return _sealed_outcome(work_item_id, record, "sealed")


def get_matching_sealed_delivery(
    store: QuickScanWorkStore, work_item_id: str, *, authority: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Read an existing ready/terminal package only if it meets this seal target.

    This reuses the native complete-package interpretation on ambiguous outcomes;
    it is not a new grant, dispatch, or attempt to upgrade an old sealed head.
    """
    from src.utils.quick_scan_result_outbox import canonical_bytes

    current = store.get_result_delivery(work_item_id)
    if current is None or current["state"] not in {"ready", "delivered"}:
        return None
    if isinstance(authority, dict) and authority.get("schema_version") in {
        AUTHORITY_SCHEMA_VERSION_V2,
        "3.0.0",
    }:
        try:
            expected, missing = _complete_package(store, work_item_id, authority)
        except (ValueError, WorkConflictError, LeaseFencedError):
            return None
        if (
            expected is None
            or missing is not None
            or current["package_bytes"] != canonical_bytes(expected)
        ):
            return None
    return current


def seal_pending_deliveries(
    store: QuickScanWorkStore,
    *,
    authority: dict[str, Any] | None,
    limit: int = 100,
) -> dict[str, Any]:
    """Finish up to ``limit`` new seals/revisions with LLM=0.

    A finite ID snapshot includes checkpoints without a delivery, blocked rows,
    then ready unsent rows. Already matching rows and work-local failures do
    not consume useful progress, so they cannot starve later paid answers.
    Mid-flight and terminal deliveries remain immutable. Diagnostics retain
    their original lists, sampled at ``limit`` with explicit total counts.
    """
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("delivery candidate limit must be from 1 to 1000")
    sealed: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    already: list[dict[str, Any]] = []
    untouched: list[dict[str, Any]] = []
    diagnostics = {"blocked": blocked, "already_sealed": already, "untouched": untouched}
    counts = dict.fromkeys(diagnostics, 0)
    completed = 0
    processed = 0
    candidates = store.list_result_seal_candidates()

    def record_diagnostic(kind: str, outcome: dict[str, Any]) -> None:
        counts[kind] += 1
        if len(diagnostics[kind]) < limit:
            diagnostics[kind].append(outcome)

    for work_item_id in candidates:
        if completed >= limit:
            break
        processed += 1
        before = None
        try:
            before = store.get_result_delivery(work_item_id)
            outcome = seal_result_delivery(store, work_item_id, authority=authority)
        except (ValueError, WorkConflictError, LeaseFencedError) as error:
            # A diagnostic can fail after its durable commit. Count a newly
            # completed target, preserving the old already-sealed report shape.
            current = get_matching_sealed_delivery(store, work_item_id, authority=authority)
            if current is not None:
                record_diagnostic(
                    "already_sealed", _sealed_outcome(work_item_id, current, "already_sealed")
                )
                if before is None or before.get("package_bytes") != current.get("package_bytes"):
                    completed += 1
            else:
                log_caught_failure(logger, error, 40, "封存跳过 %s：%s", work_item_id, error)
                record_diagnostic("untouched", {"work_item_id": work_item_id, "reason": str(error)})
            continue
        if outcome["action"] in {"sealed", "superseded"}:
            sealed.append(outcome)
            completed += 1
        elif outcome["action"] == "blocked":
            record_diagnostic("blocked", outcome)
        elif outcome["action"] == "already_sealed":
            record_diagnostic("already_sealed", outcome)
        else:
            record_diagnostic("untouched", outcome)

    return {
        "sealed": sealed,
        "blocked": blocked,
        "already_sealed": already,
        "untouched": untouched,
        "model_calls": 0,
        "newly_sealed_count": completed,
        "candidate_count": len(candidates),
        "processed_count": processed,
        "diagnostic_counts": counts,
        "diagnostics_truncated": any(
            counts[kind] > len(rows) for kind, rows in diagnostics.items()
        ),
    }


# Additive, versioned owner exports for cross-module consumers.
MODULE_API_PROTOCOL = "stockqa.utils-quick_scan_delivery_seal-module/1.0.0"
api_delivery_seal_complete_package = _complete_package
api_delivery_seal_send_intent_iso = _send_intent_iso
MODULE_API_EXPORTS = frozenset(
    set(globals().get("MODULE_API_EXPORTS", ()))
    | {"api_delivery_seal_complete_package", "api_delivery_seal_send_intent_iso"}
)
