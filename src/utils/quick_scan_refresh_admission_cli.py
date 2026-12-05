"""Locate frozen execution inputs or register a native Q13 confirmation."""

import json
import sys

from src.utils.logger import (
    ObservedArgumentParser,
    cli_bootstrap,
    observed_command,
    record_execution_failure,
)

from .quick_scan_refresh_execution import prepare_execution


@observed_command
def main(argv=None):
    parser = ObservedArgumentParser(allow_abbrev=False)
    parser.add_argument("--config", required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--native-task-bundle")
    action.add_argument("--question-manifest")
    parser.add_argument("--confirmation-id", help="Historical registered work locator")
    parser.add_argument(
        "--native-work-selection", help="Original manifest question IDs to register"
    )
    action.add_argument(
        "--input-locations",
        action="store_true",
        help="Read subject refs from stdin and project their input paths",
    )
    args = parser.parse_args(argv)
    # Original JSONConfigManager initializes stdout log handlers at import.
    # Import AND execute under the stderr boundary; stdout is one JSON object.
    from .quick_scan_refresh_admission import (
        AdmissionRejected,
        RefreshAdmissionService,
        execution_input_paths,
        safe_read,
    )

    try:
        if args.native_work_selection is not None and args.question_manifest is None:
            raise AdmissionRejected("native_work_selection_manifest_required")
        if args.input_locations:
            root = safe_read(args.config).get("execution_inputs_root")
            refs = json.load(sys.stdin)
            if (
                not isinstance(root, str)
                or not isinstance(refs, list)
                or not all(isinstance(ref, dict) for ref in refs)
            ):
                raise ValueError("invalid execution input location request")
            result = {
                "locations": [
                    {role: str(path) for role, path in execution_input_paths(root, ref).items()}
                    for ref in refs
                ],
                "API_requests": 0,
            }
        elif args.native_task_bundle or args.question_manifest:
            if args.confirmation_id is not None:
                print("StockQA received a deprecated confirmation_id.", file=sys.stderr)
            session = prepare_execution(
                args.config,
                None,
                task_bundle=args.native_task_bundle,
                input_paths={"manifest.json": args.question_manifest},
                **(
                    {
                        "native_work_selection": args.native_work_selection,
                        "selection_registration": True,
                    }
                    if args.native_work_selection is not None
                    else {}
                ),
            )
            result = {
                "protocol": "stockqa.refresh_admission/1.0.0",
                "status": "accepted",
                "registered_with_executor": True,
                "permission_authenticated": False,
                "dispatch_started": False,
                "API_requests": 0,
                "registration": {
                    "run_id": session.record["inputs"]["run_id"],
                    "scan_id": session.record["inputs"]["scan_id"],
                    "items": [
                        {
                            "question_id": qid,
                            "work_item_id": entry.get("work_item_id"),
                            "subject_ref": entry["item"]["subject_ref"],
                            **(
                                {
                                    "reference": {
                                        key: entry["reference"][key]
                                        for key in ("observation_id", "payload_sha256")
                                    }
                                }
                                if args.native_work_selection is not None
                                and entry["kind"] == "reference"
                                else {}
                            ),
                        }
                        for qid, entry in session.entries.items()
                    ],
                },
            }
        elif args.confirmation_id:
            result = RefreshAdmissionService(args.config).admit(args.confirmation_id)
        else:
            raise AdmissionRejected("original_task_or_manifest_required")
        code = 0
    except (AdmissionRejected, ValueError) as error:
        record_execution_failure(None, error, stage="owner.local.refresh_admission")
        result = dict(
            protocol="stockqa.refresh_admission/1.0.0",
            status="rejected",
            reason=getattr(error, "reason", "refresh_admission_rejected"),
            handoff_status="rejected",
            permission_authenticated=False,
            registered_with_executor=False,
            dispatch_started=False,
            API_requests=0,
        )
        code = 2
    sys.stdout.write(json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(cli_bootstrap(main))
