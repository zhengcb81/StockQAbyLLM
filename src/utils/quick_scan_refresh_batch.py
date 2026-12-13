"""Atomic composition of original Q13 create_or_attach, never a second queue.

This is an internal storage primitive, NOT user authentication or a public
refresh-admission endpoint. Its trusted caller must bind verified native owner
consent, the current route and exact manifest/subject scope before supplying
specifications. Rechecks may raise but cannot grant authority via JSON flags.
No lease, HTTP attempt, budget reservation or schema migration happens here.
"""

import copy

from src.interfaces.refresh_admission_values import SPEC_FIELDS as SPEC_FIELDS
from src.storage.refresh_admission_repo import run_owner_refresh_batch_transaction
from src.utils.quick_scan_result_outbox import canonical_bytes

from . import quick_scan_refresh_admission_journal as journal
from .quick_scan_owner_budget_continuation import register_cells

MAX_BATCH_BYTES = 64 * 1024 * 1024


def _validated_specs(specifications):
    if (
        not isinstance(specifications, list)
        or not 1 <= len(specifications) <= 20000
        or len(canonical_bytes(specifications)) > MAX_BATCH_BYTES
    ):
        raise ValueError("refresh_batch_invalid")
    specs = copy.deepcopy(specifications)
    keys = set()
    for spec in specs:
        if not isinstance(spec, dict) or not SPEC_FIELDS.issubset(spec):
            raise ValueError("refresh_batch_spec_invalid")
        key = tuple(spec[k] for k in ("entity_id", "question_id", "scope", "scope_id"))
        if any(not isinstance(k, str) for k in key):
            raise ValueError("refresh_batch_scope_invalid")
        if key in keys:
            raise ValueError("refresh_batch_duplicate_question_scope")
        keys.add(key)
        binding = spec["owner_refresh_binding"]
        if (
            not isinstance(binding, dict)
            or binding.get("protocol")
            not in {
                "stockqa.owner_refresh_binding/2.0.0",
                "stockqa.owner_refresh_binding/3.0.0",
                "stockqa.owner_refresh_binding/4.0.0",
                "stockqa.owner_refresh_binding/5.0.0",
            }
            or binding.get("subject_context_schema")
            != "stockqa.quick_scan_observation_context/2.0.0"
        ):
            raise ValueError("refresh_batch_subject_context_required")
    return specs


def _attach_validated_specs(store, specs, *, run_id, scan_id):
    items = []
    for spec in specs:
        # The native WorkStore owns the outer transaction. Its nested
        # work-item repository uses that same connection and a savepoint.
        # Project known SPEC_FIELDS so additive producer keys never break kwargs.
        projected = {key: spec[key] for key in SPEC_FIELDS}
        row = store.create_or_attach(**projected, run_id=run_id, scan_id=scan_id)
        items.append(
            dict(
                work_item_id=row["work_item_id"],
                entity_id=row["entity_id"],
                question_id=row["question_id"],
                generation=row["generation"],
                scope=row["scope"],
                scope_id=row["scope_id"],
            )
        )
    return items


def attach_owner_refresh_batch(store, specifications, *, run_id, scan_id, recheck, tx_runner=None):
    if not callable(recheck):
        raise ValueError("refresh_batch_invalid")
    specs = _validated_specs(specifications)
    runner = run_owner_refresh_batch_transaction if tx_runner is None else tx_runner

    def _run(_connection):
        recheck()
        items = _attach_validated_specs(store, specs, run_id=run_id, scan_id=scan_id)
        recheck()
        return items

    items = runner(
        store,
        schema_error="refresh_batch_executor_schema_unavailable",
        body=_run,
    )
    return dict(
        protocol="stockqa.refresh_batch_registration/1.0.0",
        items=items,
        run_id=run_id,
        scan_id=scan_id,
        dispatch_started=False,
        API_requests=0,
        permission_authenticated=False,
    )


def register_refresh_action(
    store,
    specifications,
    *,
    action,
    run_id,
    scan_id,
    recheck,
    references=None,
    continuation=None,
    tx_runner=None,
    journal_repo=None,
):
    """Internal atomic action registration, never an authentication endpoint.

    The first fresh recheck happens before writes. Following writes we check
    stable current permissions without reading our uncommitted ledger through
    another process. Q13's write transaction fences concurrent budget writers.
    Durable replay always rechecks permissions and never creates another work.
    """
    if not callable(recheck):
        raise ValueError("refresh_admission_recheck_required")
    value = journal.inputs(action, specifications, run_id, scan_id, references)
    confirmation_id = value["action"]["confirmation_id"]
    original_specs = value["specifications"]
    runner = run_owner_refresh_batch_transaction if tx_runner is None else tx_runner
    repo_kwargs = {} if journal_repo is None else {"repo": journal_repo}

    def _run(connection):
        existing = journal.read_record(connection, confirmation_id, **repo_kwargs)
        if existing is not None:
            if existing["inputs"] != value:
                raise ValueError("refresh_admission_idempotency_conflict")
            recheck("current_permissions")
            if continuation is not None:
                register_cells(
                    connection,
                    continuation["proof"],
                    existing["receipt"]["items"],
                    original_specs,
                    continuation["bundles"],
                    ledger_path=store.path,
                    now=store.now(),
                )
                recheck("current_permissions")
            return existing["receipt"]
        recheck("fresh_registration")
        items = (
            _attach_validated_specs(
                store, _validated_specs(original_specs), run_id=run_id, scan_id=scan_id
            )
            if original_specs
            else []
        )
        receipt = journal.publish(
            connection, value, items, registered_at=store.now(), **repo_kwargs
        )
        if continuation is not None:
            register_cells(
                connection,
                continuation["proof"],
                items,
                original_specs,
                continuation["bundles"],
                ledger_path=store.path,
                now=store.now(),
            )
        recheck("current_permissions")
        return receipt

    return runner(
        store,
        schema_error="refresh_admission_executor_schema_unavailable",
        body=_run,
    )
