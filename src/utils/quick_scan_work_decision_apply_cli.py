"""Apply an actual native owner decision; never send a question or reset budget."""

import json
import sqlite3
from pathlib import Path

from src.utils.logger import (
    ObservedArgumentParser,
    native_cli_exit,
    observed_command,
    record_execution_failure,
)

from .quick_scan_owner_refresh import OwnerRefreshRejected
from .quick_scan_refresh_consent import OwnerConsentEndpoint
from .quick_scan_work_decision_authority import StockWikiWorkDecisionAuthority
from .quick_scan_work_store import Lease, QuickScanWorkStore


def _apply_confirmed_decision(args):
    if any(
        value is None
        for value in (
            args.policy,
            args.owner_code_root,
            args.owner_workspace,
            args.iqs_code_root,
            args.iqs_release_root,
            args.consumer_id,
            args.confirmation_id,
        )
    ):
        raise ValueError("owner_decision_configuration_missing")
    config = dict(
        stockwiki_code_root=str(args.owner_code_root.resolve()),
        stockwiki_workspace_root=str(args.owner_workspace.resolve()),
        iqs_code_root=str(args.iqs_code_root.resolve()),
        iqs_release_root=str(args.iqs_release_root.resolve()),
    )
    authority = StockWikiWorkDecisionAuthority(
        OwnerConsentEndpoint(config),
        work_store=args.ledger,
        budget_policy_file=args.policy,
        consumer_id=args.consumer_id,
        confirmation_id=args.confirmation_id,
        refresh_schema_version=args.refresh_schema_version,
    )
    # Authenticate scope/principal/current proof before opening a mutating
    # handle. Rejection cannot even initialize an empty DB or migrate one.
    inspected = authority.inspect_confirmation()
    request = inspected["request"]["decision_request"]
    store = QuickScanWorkStore(args.ledger)
    if request["kind"] == "publish_saved_research":
        from .quick_scan_c06_authority import load_c06_authority
        from .quick_scan_saved_research_publication import publish_saved_research

        cap = inspected["publication_capability"]
        result = publish_saved_research(
            store,
            Path(cap["task_bundle"]["path"]).read_bytes(),
            sdk_id=cap["native_sdk_id"],
            idempotency_key=request["idempotency_key"],
            owner_authority=authority,
            c06_authority=load_c06_authority(cap["c06_authority"]["path"]),
        )
    elif request["kind"] == "known_response_resolution":
        proof = request["physical"]
        result = store.resolve_known_response(
            request["work_item_id"],
            attempt_id=request["attempt_id"],
            expected_lease=Lease(proof["lease_token"], proof["lease_epoch"]),
            receipt_sha256=proof["receipt_sha256"],
            request_payload_sha256=proof["request_payload_sha256"],
            reason=request["reason"],
            diagnostic=request["diagnostic"],
            owner_authority=authority,
            idempotency_key=request["idempotency_key"],
        )
    else:
        result = store.record_owner_retry_decision(
            request["work_item_id"],
            purpose=request["purpose"],
            retry_after_seconds=request["retry_after_seconds"],
            owner_authority=authority,
            idempotency_key=request["idempotency_key"],
            comparison_controls=request["comparison_controls"],
        )
    return result


@observed_command
def main(argv=None):
    parser = ObservedArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--owner-code-root", type=Path)
    parser.add_argument("--owner-workspace", type=Path)
    parser.add_argument("--iqs-code-root", type=Path)
    parser.add_argument("--iqs-release-root", type=Path)
    parser.add_argument("--consumer-id")
    parser.add_argument("--confirmation-id")
    parser.add_argument(
        "--refresh-schema-version",
        help="Optional exact pin on the inspected owner policy dialect.",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--intent", type=Path)
    source.add_argument("--request", type=Path, help="Original StockWiki saved-research inspection")
    parser.add_argument("--saved-research-task", type=Path)
    parser.add_argument("--saved-research-deployment", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.request:
            from .quick_scan_saved_research_publication import (
                apply_saved_research_inspection,
            )

            if args.saved_research_task or args.saved_research_deployment:
                raise ValueError("publication_source_cannot_be_overridden")
            result = apply_saved_research_inspection(
                args.ledger, args.request, args.owner_workspace
            )
        elif args.intent or args.saved_research_task or args.saved_research_deployment:
            from .quick_scan_saved_research_publication import (
                apply_saved_research_intent,
            )

            result = apply_saved_research_intent(
                args.ledger,
                args.intent,
                args.saved_research_task,
                args.saved_research_deployment,
            )
        else:
            result = _apply_confirmed_decision(args)
        print(
            json.dumps(
                dict(
                    protocol="stockqa.work_decision_apply/1.0.0",
                    status="recorded",
                    decision=result,
                    API_requests=0,
                    dispatch_started=False,
                ),
                ensure_ascii=False,
                allow_nan=False,
            )
        )
        return 0
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        UnicodeError,
        ImportError,
        RecursionError,
        sqlite3.Error,
        RuntimeError,
        OwnerRefreshRejected,
    ) as error:
        record_execution_failure(None, error, stage="owner.local.work_decision_apply")
        print(
            json.dumps(
                dict(
                    protocol="stockqa.work_decision_apply/1.0.0",
                    status="rejected",
                    error_code="owner_work_apply_rejected",
                    API_requests=0,
                    dispatch_started=False,
                )
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(native_cli_exit(main))
