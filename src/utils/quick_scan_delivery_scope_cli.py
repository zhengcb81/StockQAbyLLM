"""Read the original StockQA delivery scope from an existing ledger.

The local caller supplies a trusted absolute ``--ledger`` path and a
``stockqa.delivery_scope_request/1.0.0`` JSON object on stdin. ``inspect``
reads native work; ``receivers`` and ``export`` use the same native coordinates. Stdout always uses the
``stockqa.delivery_scope_response/1.0.0`` JSON envelope after argv parsing.
"""

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from src.utils._quick_scan_owner_io import deny_network, read_request
from src.utils.logger import (
    ObservedArgumentParser,
    cli_bootstrap,
    observed_command,
    record_execution_failure,
)

REQUEST_PROTOCOL = "stockqa.delivery_scope_request/1.0.0"
RESPONSE_PROTOCOL = "stockqa.delivery_scope_response/1.0.0"


def _read_scope() -> tuple[str, dict[str, Any]]:
    request = read_request()
    if (
        set(request) != {"protocol", "operation", "scope"}
        or request["protocol"] != REQUEST_PROTOCOL
        or request["operation"] not in ("inspect", "receivers", "export")
    ):
        raise ValueError("delivery_scope_request_invalid")
    operation, scope = request["operation"], request["scope"]
    required = {"entity_id", "question_ids"}
    if (
        not isinstance(scope, dict)
        or not required
        <= scope.keys()
        <= required | {"scope_bindings", "confirmation_id", "work_item_ids"}
        or not isinstance(scope["entity_id"], str)
        or not scope["entity_id"]
        or not isinstance(scope["question_ids"], list)
        or any(not isinstance(qid, str) or not qid for qid in scope["question_ids"])
        or (
            scope.get("scope_bindings") is not None
            and not isinstance(scope["scope_bindings"], dict)
        )
    ):
        raise ValueError("delivery_scope_request_invalid")
    if "work_item_ids" in scope:
        work_ids = scope.pop("work_item_ids")
        if (
            not isinstance(work_ids, list)
            or not work_ids
            or any(not isinstance(value, str) or not value for value in work_ids)
            or len(set(work_ids)) != len(work_ids)
        ):
            raise ValueError("original_work_scope_invalid")
        scope["work_ids"] = work_ids
    if "confirmation_id" in scope:
        print("StockQA received a deprecated confirmation_id.", file=sys.stderr)
        scope["historical_registration"] = scope.pop("confirmation_id")
    if operation == "inspect":
        scope["read_only_scope"] = True
    elif operation == "receivers":
        scope["receiver_only"] = True
    return operation, scope


@observed_command
def main(argv: list[str] | None = None) -> int:
    parser = ObservedArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--ledger", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        operation, scope = _read_scope()
        if not args.ledger.is_absolute():
            raise ValueError("delivery_scope_ledger_not_absolute")
        from src.utils.quick_scan_refresh_inspect import delivery_scope_projection

        result = delivery_scope_projection(args.ledger, scope)
        response = {
            "protocol": RESPONSE_PROTOCOL,
            "operation": operation,
            "status": "ok",
            "API_requests": result.pop("API_requests"),
            "network_calls": result.pop("network_calls"),
            "result": result,
        }
        sys.stdout.write(json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n")
        return 0
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, sqlite3.Error) as error:
        record_execution_failure(None, error, stage="owner.local.delivery_scope")
        sys.stdout.write(
            json.dumps(
                {
                    "protocol": RESPONSE_PROTOCOL,
                    "status": "rejected",
                    "error_code": "original_delivery_export_rejected",
                    "API_requests": 0,
                    "network_calls": 0,
                }
            )
            + "\n"
        )
        return 2


if __name__ == "__main__":
    sys.addaudithook(deny_network)
    raise SystemExit(cli_bootstrap(main))
