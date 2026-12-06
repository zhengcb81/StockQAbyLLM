"""Fixed native read-only execution inspection CLI; no credentials or API calls."""

import json
import sqlite3
import sys
from pathlib import Path

from src.utils.logger import (
    ObservedArgumentParser,
    cli_bootstrap,
    observed_command,
    record_execution_failure,
)
from src.utils.quick_scan_execution_inspect import (
    EXTERNAL_SEARCH_LOOKUP_REQUEST,
    EXTERNAL_SEARCH_LOOKUP_RESPONSE,
    ExternalSearchReceiptLookupUnavailable,
    inspect_executions,
    lookup_external_search_receipts,
)
from src.utils.quick_scan_result_outbox import strict_json_loads


@observed_command
def main(argv=None):
    parser = ObservedArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--request", type=Path, required=True)
    args = parser.parse_args(argv)
    receipt_lookup = False
    try:
        raw = args.request.read_bytes()
        request = strict_json_loads(raw.decode("utf-8-sig"))
        receipt_lookup = (
            isinstance(request, dict) and request.get("protocol") == EXTERNAL_SEARCH_LOOKUP_REQUEST
        )
        if receipt_lookup:
            if set(request) != {"protocol", "operation_ids"}:
                raise ValueError("external_search_receipt_lookup_invalid")
            result = lookup_external_search_receipts(args.ledger, request["operation_ids"])
        else:
            if len(raw) > 1024 * 1024:
                raise ValueError("execution_inspection_input_too_large")
            result = inspect_executions(args.ledger, request)
        sys.stdout.write(json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n")
        return 0
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        UnicodeError,
        RecursionError,
        sqlite3.Error,
    ) as error:
        stage = "external_search_receipt_lookup" if receipt_lookup else "execution_inspect"
        record_execution_failure(None, error, stage=f"owner.local.{stage}")
        if receipt_lookup:
            code = (
                "external_search_receipt_lookup_unavailable"
                if isinstance(error, ExternalSearchReceiptLookupUnavailable)
                else "external_search_receipt_lookup_invalid"
            )
            sys.stdout.write(
                json.dumps(
                    {
                        "protocol": EXTERNAL_SEARCH_LOOKUP_RESPONSE,
                        "status": "rejected",
                        "error_code": code,
                        "API_requests": 0,
                        "database_writes": 0,
                    }
                )
                + "\n"
            )
            return 2
        message = str(error)
        code = (
            message
            if message.startswith("execution_inspection_") and "\n" not in message
            else "execution_inspection_rejected"
        )
        sys.stdout.write(
            json.dumps(
                dict(
                    protocol="stockqa.execution_inspection/1.0.0",
                    status="rejected",
                    error_code=code,
                    API_requests=0,
                    database_writes=0,
                    financial_accuracy_proven=False,
                    screening_audited=False,
                )
            )
            + "\n"
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(cli_bootstrap(main))
