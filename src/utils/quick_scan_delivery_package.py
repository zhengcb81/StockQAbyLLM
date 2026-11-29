"""Build a complete C06 package from its original checkpoint evidence."""

from typing import Any, Protocol

from src.interfaces.quick_scan_work_values import send_intent_iso as _send_intent_iso
from src.interfaces.quick_scan_work_values import unmapped_run_scan_pairs
from src.utils.logger import get_logger, log_caught_failure
from src.utils.quick_scan_c06_adapter import (
    MissingC06Fields,
    build_complete_c06_package,
)
from src.utils.quick_scan_c06_authority import authority_adapter_input
from src.utils.quick_scan_observation_context import (
    bind_context_to_work_item,
    validate_resumed_context_compatibility,
)

BLOCK_ADAPTER = "c06_adapter_missing_fields"
BLOCK_CONTEXT = "c06_observation_context_unavailable"
BLOCK_CONTEXT_CONFLICT = "c06_observation_context_conflict"
BLOCK_RUN_SCAN = "c06_run_scan_unbound"
BLOCK_STANDARD_ANSWER = "c06_standard_answer_unavailable"
BLOCK_ATTEMPT = "c06_attempt_send_intent_unavailable"
BLOCK_RECEIPT = "c06_durable_response_unavailable"

logger = get_logger(__name__)


class CheckpointPackageReader(Protocol):
    def get_answer_checkpoint(
        self, work_item_id: str, *, allow_research: bool = False
    ) -> dict | None: ...
    def get_observation_context(self, work_item_id: str) -> dict | None: ...
    def get_standard_answer(self, work_item_id: str) -> dict | None: ...
    def get_item(self, work_item_id: str) -> dict: ...
    def list_run_refs(self, work_item_id: str) -> list[dict]: ...
    def get_attempt_transmission(self, attempt_id: str) -> dict: ...
    def get_attempt_response(self, attempt_id: str) -> dict | None: ...


def build_complete_checkpoint_package(
    store: CheckpointPackageReader,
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
