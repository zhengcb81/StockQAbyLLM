"""Native consent -> exact frozen producer inputs -> original Q13 action.

Consumer input is ONE confirmation ID. No consumer work specifications,
commands, confirmation flags, model calls, leases or budget reservations.
This service only registers work; the original runner still owns execution.
"""

import copy
import hashlib
import re
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from src.storage.identity_snapshot import parse_identity_snapshot
from src.storage.refresh_admission_inputs import (
    CONFIG_KEYS,
)
from src.storage.refresh_admission_inputs import MAX_BYTES as MAX_BYTES
from src.storage.refresh_admission_inputs import (
    PATH_KEYS,
    ROOT_KEYS,
)
from src.storage.refresh_admission_inputs import AdmissionRejected as AdmissionRejected
from src.storage.refresh_admission_inputs import read_admission_snapshot
from src.storage.refresh_admission_inputs import (
    read_admission_snapshot as api_refresh_admission_snapshot,
)
from src.storage.refresh_admission_inputs import safe_read as safe_read
from src.storage.refresh_admission_inputs import verified_admission_path
from src.storage.refresh_admission_inputs import (
    verified_admission_path as api_refresh_admission_plain_path,
)

from . import quick_scan_refresh_admission_journal as journal
from .quick_scan_owner_refresh import OwnerRefreshClient
from .quick_scan_refresh_batch import register_refresh_action
from .quick_scan_refresh_consent import OwnerConsentEndpoint, RefreshConsentClient
from .quick_scan_result_outbox import (
    canonical_bytes,
    canonical_sha256,
    strict_json_loads,
)
from .quick_scan_work_store import SCHEMA_VERSION, QuickScanWorkStore

_INPUT_FILENAMES = {
    "manifest": "manifest.json",
    "identity_snapshot": "identity.json",
    "c06_authority": "authority.json",
    "owner_config": "owner-config.json",
    "questions": "questions.json",
}
BUNDLE_FILES = tuple(_INPUT_FILENAMES.values())


def execution_input_paths(inputs_root, subject_ref):
    """Return the original admission input locations for a frozen subject."""
    directory = Path(inputs_root) / ("subject_" + canonical_sha256(subject_ref))
    return {role: directory / filename for role, filename in _INPUT_FILENAMES.items()}


def locate_execution_inputs(deployment, *, manifest=None, task_bundle=None):
    """Locate owner files in the configured input store for an original task or manifest."""
    root = verified_admission_path(deployment["execution_inputs_root"], directory=True)
    task = None
    if task_bundle is not None:
        task = read_admission_snapshot(task_bundle)[0]
        raw = task["raw"]
        binding = raw["owner_binding"]
        subject = binding["subject_ref"]
        references = raw["native_inputs"]
        if (
            canonical_sha256(raw) != task["task_sha256"]
            or canonical_sha256(references) != binding["original_inputs_sha256"]
            or binding["native_scope"] != {k: subject[k] for k in ("scope", "scope_id")}
            or references.get("authority.json") != binding["authority_ref"]
            or set(references) != set(BUNDLE_FILES)
        ):
            raise AdmissionRejected("original_task_source_mismatch")
        paths = execution_input_paths(root, subject)
    else:
        if manifest is None:
            raise AdmissionRejected("original_task_or_manifest_required")
        directory = verified_admission_path(manifest).parent
        if directory.parent != root:
            raise AdmissionRejected("original_task_inputs_outside_deployment")
        # The original context supplies the subject. An attached file cannot
        # select executable code, a ledger or an unrelated subject directory.
        context = read_admission_snapshot(directory / "authority.json")[0]["observation_context"]
        subjects = {
            canonical_sha256(row["subject_binding"]["subject_ref"]): row["subject_binding"][
                "subject_ref"
            ]
            for row in context["questions"].values()
        }
        matches = [ref for digest, ref in subjects.items() if directory.name == "subject_" + digest]
        if len(matches) != 1:
            raise AdmissionRejected("original_subject_input_location_mismatch")
        subject = matches[0]
        paths = execution_input_paths(root, subject)
    originals = {path.name: read_admission_snapshot(path)[1] for path in paths.values()}
    if manifest is not None and read_admission_snapshot(manifest)[1] != originals["manifest.json"]:
        raise AdmissionRejected("original_execution_manifest_mismatch")
    if task is not None:
        for name, data in originals.items():
            claimed = references[name]
            if claimed.get("sha256") != hashlib.sha256(data).hexdigest() or claimed.get(
                "bytes"
            ) != len(data):
                raise AdmissionRejected("original_task_source_mismatch")
    owner = strict_json_loads(originals["owner-config.json"].decode("utf8"))
    if any(Path(owner[key]).resolve() != Path(deployment[key]).resolve() for key in ROOT_KEYS):
        raise AdmissionRejected("refresh_admission_owner_deployment_mismatch")
    return subject, paths, originals, task


def match_question(item, bundle, *, information_cutoff):
    """Exact SubjectRef and question metadata, after original producer validation."""
    try:
        authority = bundle["authority"]
        context = authority["observation_context"]
        if (
            authority["schema_version"] != "3.0.0"
            or context["schema"] != "stockqa.quick_scan_observation_context/2.0.0"
        ):
            raise ValueError("contract")
        qid = item["question_id"]
        rows = [row for row in bundle["manifest"]["questions"] if row["id"] == qid]
        if len(rows) != 1:
            raise ValueError("question")
        row = context["questions"][qid]
        binding = row["subject_binding"]
        if (
            canonical_bytes(binding["subject_ref"]) != canonical_bytes(item["subject_ref"])
            or binding["identity_revision"] != bundle["identity"]["identity_revision"]
            or item["subject_ref"]["entity_id"] != bundle["identity"]["entity_id"]
            or row["metadata"]["field_id"] != item["field_id"]
            or (rows[0].get("field_id") or rows[0].get("metric_id")) != item["field_id"]
            or row["metadata"]["information_cutoff"] != information_cutoff
        ):
            raise ValueError("scope")
        return copy.deepcopy(row)
    except (KeyError, TypeError, ValueError) as error:
        raise AdmissionRejected("refresh_admission_subject_question_mismatch") from error


class RefreshAdmissionService:
    def __init__(
        self,
        config_path,
        *,
        process_env=None,
        recovery_only=False,
        allow_unknown_only=False,
        native_execution=False,
    ):
        self.recovery_only = recovery_only
        self.allow_unknown_only = allow_unknown_only
        self.recovery_work_item_ids, self.remaining_work_item_ids = [], []
        self.config_path = Path(config_path).absolute()
        self.config, self.config_raw = read_admission_snapshot(self.config_path)
        c = self.config
        if (
            set(c) != CONFIG_KEYS
            or c["protocol"] != "stockqa.refresh_admission_config/1.0.0"
            or not isinstance(c["consumer_id"], str)
            or not re.fullmatch("[A-Za-z0-9_.-]{1,160}", c["consumer_id"])
            or any(not isinstance(c[k], str) or not Path(c[k]).is_absolute() for k in PATH_KEYS)
        ):
            raise AdmissionRejected("refresh_admission_deployment_invalid")
        for key in PATH_KEYS - {"work_store", "budget_policy_file"}:
            if key != "runs_dir" or not recovery_only:
                verified_admission_path(c[key], directory=True)
        verified_admission_path(c["work_store"])
        # Historical received data does not spend today's budget.
        self.budget: dict | None
        self.budget_raw: bytes | None
        self.budget, self.budget_raw = (
            (None, None) if recovery_only else read_admission_snapshot(c["budget_policy_file"])
        )
        self.environment = process_env
        self.store = QuickScanWorkStore.for_existing_ledger(Path(c["work_store"]))
        if not native_execution:
            self.endpoint = OwnerConsentEndpoint(
                {k: c[k] for k in ROOT_KEYS}, process_env=process_env
            )
            self.bridge = RefreshConsentClient(
                self.endpoint,
                work_store=c["work_store"],
                budget_policy_file=c["budget_policy_file"],
                consumer_id=c["consumer_id"],
            )
            self._ledger_ready()

    def _ledger_ready(self):
        path = verified_admission_path(self.store.path)
        # A live SQLite writer legitimately retains WAL/SHM. Read committed
        # state through SQLite's own snapshot/locking, never immutable=1 or a
        # copied main file that silently omits the WAL. Path guards still apply.
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(path) + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                verified_admission_path(sidecar)
        try:
            with closing(
                sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)
            ) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only=ON")
                connection.execute("BEGIN")
                if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                    raise AdmissionRejected("refresh_admission_explicit_setup_required")
                # Operations validate their current scope, work and budget;
                # readiness does not re-audit unrelated historical payloads.
                self.store.validate_schema(
                    connection, schema_version=SCHEMA_VERSION, audit_records=False
                )
        except (OSError, sqlite3.Error) as error:
            raise AdmissionRejected("refresh_admission_ledger_unavailable") from error
        except ValueError as error:
            if isinstance(error, AdmissionRejected):
                raise
            raise AdmissionRejected("refresh_admission_ledger_invalid") from error

    def read_registration(self, confirmation_id: str) -> dict | None:
        """Read the original persisted registration by its confirmation ID."""
        with closing(self.store.connect()) as connection:
            return cast(dict | None, journal.read_record(connection, confirmation_id))

    def _bundle(self, ref, policy=None, *, originals=None):
        from src.config.json_config_manager import JSONConfigManager

        from .quick_scan_c06_authority import load_c06_authority
        from .quick_scan_question_manifest import (
            bind_manifest_to_questions,
            load_question_manifest,
        )

        paths = execution_input_paths(self.config["execution_inputs_root"], ref)
        directory = paths["manifest"].parent
        verified_admission_path(directory, directory=True)
        snapshots = {
            path.name: (
                read_admission_snapshot(path) if originals is None else (None, originals[path.name])
            )
            for path in paths.values()
        }
        identity_filename = paths["identity_snapshot"].name
        identity = parse_identity_snapshot(
            snapshots[identity_filename][1], expected_entity_id=ref["entity_id"]
        )
        # The remaining path-only loaders receive copies of frozen input bytes.
        with tempfile.TemporaryDirectory(
            prefix="admission-", dir=None if self.recovery_only else self.config["runs_dir"]
        ) as temporary:
            frozen = Path(temporary)
            for name, (_, raw) in snapshots.items():
                if name != identity_filename:
                    (frozen / name).write_bytes(raw)
            manifest = load_question_manifest(frozen / "manifest.json")
            questions = JSONConfigManager(str(frozen / "questions.json")).load_question_items()
            bind_manifest_to_questions(manifest, questions)
            authority = load_c06_authority(
                frozen / "authority.json",
                manifest=manifest,
                identity_snapshot_sha256=identity["identity_snapshot_sha256"],
            )
            owner = OwnerRefreshClient(frozen / "owner-config.json", process_env=self.environment)
        expected = {k: self.config[k] for k in ROOT_KEYS}
        if (
            any(Path(owner.config[k]).resolve() != Path(v).resolve() for k, v in expected.items())
            or owner.config["subject_key"]
            != ref["analysis_subject_id"] + "@" + str(ref["analysis_subject_revision"])
            or owner.config["scope"] != ("segment" if ref["scope"] == "segment" else "entity")
            or owner.config["scope_id"]
            != (ref["scope_id"] if ref["scope"] == "segment" else ref["entity_id"])
            or policy is not None
            and owner.config["ttl_hours"] != policy["ttl_hours"]
        ):
            raise AdmissionRejected("refresh_admission_owner_deployment_mismatch")
        return dict(
            identity=identity,
            manifest=manifest,
            questions={q.question_id: q for q in questions},
            authority=authority,
            owner=owner,
            snapshots=snapshots,
            directory=directory,
        )

    def _inputs_unchanged(self, bundles):
        if not getattr(self, "recovery_only", False) and (
            read_admission_snapshot(self.config_path)[1] != self.config_raw
            or read_admission_snapshot(self.config["budget_policy_file"])[1] != self.budget_raw
        ):
            raise AdmissionRejected("refresh_admission_deployment_changed")
        for bundle in bundles.values():
            for name, (_, raw) in bundle["snapshots"].items():
                if read_admission_snapshot(bundle["directory"] / name)[1] != raw:
                    raise AdmissionRejected("refresh_admission_execution_input_changed")

    def _proof_inputs(self, proof):
        bundles = {}
        for item in proof["preview"]["items"]:
            key = canonical_sha256(item["subject_ref"])
            if key not in bundles:
                bundles[key] = self._bundle(item["subject_ref"], proof["owner_policy"])
            match_question(
                item,
                bundles[key],
                information_cutoff=proof["request"]["source_query"]["payload"][
                    "information_cutoff"
                ],
            )
        return bundles

    def _action_binding(self, proof, bundles):
        preview = proof["preview"]
        budget_raw = self.budget_raw
        if budget_raw is None:
            raise AdmissionRejected("paid_recovery_cannot_dispatch")
        input_sha = canonical_sha256(
            dict(
                config_raw_sha256=hashlib.sha256(self.config_raw).hexdigest(),
                budget_raw_sha256=hashlib.sha256(budget_raw).hexdigest(),
                bundles={
                    key: {
                        name: hashlib.sha256(raw).hexdigest()
                        for name, (_, raw) in bundle["snapshots"].items()
                    }
                    for key, bundle in bundles.items()
                },
            )
        )
        return dict(
            confirmation_id=proof["confirmation"]["confirmation_id"],
            confirmation_sha256=canonical_sha256(proof["confirmation"]),
            preview_id=preview["preview_id"],
            scope_sha256=preview["scope_sha256"],
            policy_sha256=preview["policy_sha256"],
            execution_inputs_sha256=input_sha,
        )

    def _assert_received_response_scope(self, record, *, allow_unknown_only=False):
        """Read the original registered responses; never permit a new send."""
        items = record["receipt"]["items"]
        if not items:
            raise AdmissionRejected("paid_recovery_registered_work_required")
        received, remaining = [], []
        for original in items:
            work_id = original["work_item_id"]
            work = self.store.get_item(work_id)
            if any(
                work.get(key) != original[key]
                for key in ("entity_id", "question_id", "generation", "scope", "scope_id")
            ):
                raise AdmissionRejected("paid_recovery_original_scope_changed")
            attempts = self.store.list_attempts(work_id)
            if (
                work["status"] in {"leased", "failed", "result_ready", "delivered"}
                and attempts
                and attempts[-1]["phase"] == "response_available"
                and self.store.get_attempt_response(attempts[-1]["attempt_id"]) is not None
            ):
                received.append(work_id)
            else:
                remaining.append(work_id)
        if not received and not allow_unknown_only:
            raise AdmissionRejected("paid_recovery_original_response_required")
        # An unknown send outcome remains inside the original registered scope.
        # Only the shared-company read-only recovery path may admit this empty
        # received set so it can inspect the original intent/receipt and pause.
        self.recovery_work_item_ids, self.remaining_work_item_ids = received, remaining
        return received

    def read_registered(self, confirmation_id, *, recovery_only=False):
        """Authenticate an existing action; never register from a replay read."""
        if not isinstance(confirmation_id, str) or not re.fullmatch(
            "rc[12]_[a-f0-9]{64}", confirmation_id
        ):
            raise AdmissionRejected("refresh_admission_confirmation_id_invalid")
        self._ledger_ready()
        record = self.read_registration(confirmation_id)
        if record is None:
            raise AdmissionRejected("refresh_execution_registered_action_required")
        proof = self.bridge.inspect(
            confirmation_id,
            mode=("paid_response_recovery" if recovery_only else "current_permissions"),
        )
        bundle_proof = copy.deepcopy(proof)
        if recovery_only:
            # This local input-validation projection is not a historical policy.
            bundle_proof["owner_policy"]["ttl_hours"] = proof["owner_state"]["ttl_hours"]
        bundles = self._proof_inputs(bundle_proof)
        original_action = record["inputs"]["action"]
        if recovery_only:
            # The original journal owns its historical input hash. Re-reading a
            # modified current budget/deployment cannot invalidate a paid answer.
            expected_action = dict(
                confirmation_id=proof["confirmation"]["confirmation_id"],
                confirmation_sha256=canonical_sha256(proof["confirmation"]),
                preview_id=proof["preview"]["preview_id"],
                scope_sha256=proof["preview"]["scope_sha256"],
                policy_sha256=proof["preview"]["policy_sha256"],
                execution_inputs_sha256=original_action["execution_inputs_sha256"],
            )
        else:
            expected_action = self._action_binding(proof, bundles)
        if canonical_bytes(original_action) != canonical_bytes(expected_action):
            raise AdmissionRejected("refresh_admission_idempotency_conflict")
        if recovery_only:
            self._assert_received_response_scope(record, allow_unknown_only=self.allow_unknown_only)
        return proof, bundles, record

    def admit(self, confirmation_id):
        if getattr(self, "recovery_only", False):
            raise AdmissionRejected("paid_recovery_cannot_dispatch")
        if not isinstance(confirmation_id, str) or not re.fullmatch(
            "rc[12]_[a-f0-9]{64}", confirmation_id
        ):
            raise AdmissionRejected("refresh_admission_confirmation_id_invalid")
        try:
            self._ledger_ready()
            existing = self.read_registration(confirmation_id)
            proof = self.bridge.inspect(
                confirmation_id,
                mode="current_permissions" if existing else "fresh_registration",
            )
            preview, policy = proof["preview"], proof["owner_policy"]
            bundles = self._proof_inputs(proof)
            action = self._action_binding(proof, bundles)
            sessions = []
            if existing:
                value = existing["inputs"]
                if canonical_bytes(value["action"]) != canonical_bytes(action):
                    raise AdmissionRejected("refresh_admission_idempotency_conflict")
                specifications, references = value["specifications"], value.get("references")
                run_id, scan_id = value["run_id"], value["scan_id"]
                # Do not replan the old action against its own new pending work.
                for bundle in bundles.values():
                    bundle["owner"].current(
                        datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    )
            else:
                specifications, references = [], []
                for bundle in bundles.values():
                    ordered_options = {}
                    if proof["request"]["protocol"] == "iqs.refresh_request/1.6.0":
                        ordered_options = dict(
                            ordered_route_targets=copy.deepcopy(preview["ordered_route_targets"]),
                            cache_clock=policy.get("cache_clock", "information_as_of"),
                        )
                    bundle["session"] = bundle["owner"].prepare(
                        bundle["manifest"],
                        self.store,
                        identity=bundle["identity"],
                        provider=preview["provider"],
                        model=preview["model"],
                        now=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        observation_context=bundle["authority"]["observation_context"],
                        **ordered_options,
                    )
                    sessions.append(bundle["session"])
                for item in preview["items"]:
                    bundle = bundles[canonical_sha256(item["subject_ref"])]
                    session, qid = bundle["session"], item["question_id"]
                    planned = session.fields[qid]
                    controlled_binding = None
                    if proof["request"]["protocol"] in {
                        "iqs.refresh_request/1.2.0",
                        "iqs.refresh_request/1.3.0",
                    }:
                        from .quick_scan_owner_refresh_journal import (
                            api_owner_refresh_journal_native_control as native_control,
                        )

                        control = item["owner_control"]
                        if control["cohort_id"] != proof["request"]["cohort_id"]:
                            raise AdmissionRejected("refresh_admission_control_cohort_mismatch")
                        controlled_binding = session.binding(qid, owner_control=control)
                        synthetic_target = dict(
                            entity_id=item["subject_ref"]["entity_id"],
                            question_id=qid,
                            scope=item["subject_ref"]["scope"],
                            scope_id=item["subject_ref"]["scope_id"],
                            identity_revision=bundle["identity"]["identity_revision"],
                            generation=control["target_generation"],
                        )
                        with closing(self.store.connect()) as connection:
                            source = native_control(
                                connection,
                                synthetic_target,
                                controlled_binding,
                                now=self.store.now(),
                                require_ready=True,
                            )
                        planned = dict(
                            planned,
                            decision="dispatch_new_generation",
                            generation=control["target_generation"],
                            reuse_observation_id=None,
                            existing_work_status=source["status"],
                        )
                    for key in ("decision", "generation", "reuse_observation_id"):
                        if planned.get(key) != item.get(key):
                            raise AdmissionRejected(
                                "refresh_admission_plan_changed:"
                                + key
                                + ":"
                                + str(planned.get(key))
                                + "!="
                                + str(item.get(key))
                            )
                    # existing_work_status is a preview-time snapshot, not an
                    # authority input: the same dispatch decision can observe a
                    # different freshness status after the preview (for example
                    # when an observation import or cleanup lands in between).
                    if item["decision"] == "reuse":
                        result = session.reference(bundle["questions"][qid])
                        if result is None:
                            raise AdmissionRejected("refresh_admission_reference_unavailable")
                        original = result.metadata["owner_observation_reference"]
                        references.append(
                            dict(
                                subject_ref=copy.deepcopy(item["subject_ref"]),
                                question_id=qid,
                                field_id=item["field_id"],
                                observation_id=original["observation_id"],
                                payload_sha256=original["payload_sha256"],
                            )
                        )
                        continue
                    if item["decision"] in {
                        "dispatch_new_work",
                        "dispatch_new_generation",
                    }:
                        binding = (
                            controlled_binding
                            if controlled_binding is not None
                            else session.binding(qid)
                        )
                    elif item["decision"] == "resume_existing_work":
                        work = session.existing_work(qid)
                        if work is None:
                            raise AdmissionRejected("refresh_admission_existing_work_missing")
                        record = self.store.get_owner_refresh_binding(work["work_item_id"])
                        if record is None:
                            raise AdmissionRejected("refresh_admission_existing_binding_missing")
                        binding = record["binding"]
                    else:
                        raise AdmissionRejected("refresh_admission_deferred_scope")
                    scope = session.scope_bindings[qid]
                    specifications.append(
                        dict(
                            bundle["identity"],
                            question_id=qid,
                            generation=item["generation"],
                            scope=scope["scope"],
                            scope_id=scope["scope_id"],
                            question_fingerprint=hashlib.sha256(
                                bundle["questions"][qid].text.strip().encode("utf-8")
                            ).hexdigest(),
                            routing_fingerprint=canonical_sha256(
                                dict(
                                    subject_key=binding["subject_key"],
                                    request_identity_key=binding["request_identity_key"],
                                )
                            ),
                            owner_refresh_binding=binding,
                        )
                    )
                token = confirmation_id[4:]
                run_id, scan_id = "refresh-run-" + token, "refresh-scan-" + token

            def recheck(mode):
                self._inputs_unchanged(bundles)
                current = self.bridge.inspect(confirmation_id, mode=mode)
                if any(
                    canonical_bytes(current[key]) != canonical_bytes(proof[key])
                    for key in ("confirmation", "preview", "owner_policy")
                ):
                    raise AdmissionRejected("refresh_admission_native_scope_changed")
                for session in sessions:
                    session.check()

            receipt = register_refresh_action(
                self.store,
                specifications,
                action=action,
                run_id=run_id,
                scan_id=scan_id,
                recheck=recheck,
                references=references,
                continuation=(
                    {"proof": proof, "bundles": bundles}
                    if proof["request"]["protocol"]
                    in {"iqs.refresh_request/1.4.0", "iqs.refresh_request/1.5.0"}
                    else None
                ),
            )
            committed = self.read_registration(confirmation_id)
            if committed is None or canonical_bytes(committed["receipt"]) != canonical_bytes(
                receipt
            ):
                raise AdmissionRejected("refresh_admission_commit_unavailable")
            # Registration is already durable. Claim and transport check
            # current permission independently before any model dispatch.
            return dict(
                protocol="stockqa.refresh_admission/1.0.0",
                status="already_registered" if existing else "accepted",
                handoff_status="accepted",
                permission_authenticated=True,
                registered_with_executor=True,
                dispatch_started=False,
                API_requests=0,
                registration=copy.deepcopy(receipt),
            )
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as error:
            if isinstance(error, AdmissionRejected):
                raise
            raise AdmissionRejected("refresh_admission_native_or_producer_rejected") from error


# Additive, versioned owner exports for cross-module consumers.
MODULE_API_PROTOCOL = "stockqa.utils-quick_scan_refresh_admission-module/1.0.0"
MODULE_API_EXPORTS = frozenset(
    {"api_refresh_admission_plain_path", "api_refresh_admission_snapshot"}
)
