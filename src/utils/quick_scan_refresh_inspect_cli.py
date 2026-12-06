"""Fixed local inspect CLI; trusted deployment paths, no keys/model calls."""

import json
import sqlite3
import sys
from pathlib import Path

from src.storage.feedback_repo import feedback_repository
from src.storage.refresh_admission_inputs import read_inspection_json as read
from src.utils.logger import (
    ObservedArgumentParser,
    cli_bootstrap,
    observed_command,
    record_execution_failure,
)
from src.utils.quick_scan_feedback_observation import emit_refresh_observation
from src.utils.quick_scan_refresh_inspect import inspect_refresh


@observed_command
def main(argv=None):
    parser = ObservedArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument(
        "--schema-version",
        choices=("1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0", "1.6.0"),
        default="1.0.0",
    )
    parser.add_argument(
        "--admission-config",
        type=Path,
        help="Fixed owner deployment reference supplied by native owner policy1.4 only",
    )
    args = parser.parse_args(argv)
    try:
        request = read(args.request)
        policy = read(args.policy)
        result = inspect_refresh(
            args.ledger,
            request,
            policy=policy,
            schema_version=args.schema_version,
            admission_config=args.admission_config,
            budget_policy_file=args.policy,
        )
        # Optional per-question settlement sidecar. It never raises, never
        # touches the ledger and never changes the envelope printed below.
        emit_refresh_observation(result, request, args.ledger, repo=feedback_repository())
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
        record_execution_failure(None, error, stage="inspect.request")
        sys.stdout.write(
            json.dumps(
                dict(
                    protocol="stockqa.refresh_inspection/" + args.schema_version,
                    status="rejected",
                    error_code="refresh_executor_inspection_rejected",
                    API_requests=0,
                    reservation_created=False,
                )
            )
            + "\n"
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(cli_bootstrap(main))
