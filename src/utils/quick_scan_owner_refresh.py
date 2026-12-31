"""Optional W15/Q13 owner bridge through a configured first-party OS CLI.

Never imports another repository, accepts a supplied refresh-plan file, or
rewrites old observations. Owner transport is trusted configuration; hashes
alone are not authentication. All financial data still needs its accuracy gate.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Protocol, cast

from src.core.models import Answer, QABatchResult, QAResult
from src.storage.owner_refresh_binding_repo import ordered_targets
from src.storage.refresh_owner_wire import (
    OwnerRefreshRejected as OwnerRefreshRejected,
    read_owner_response,
)
from src.storage.subject_dispatch_repo import validate_receipt
from src.utils import quick_scan_subject_owner
from src.utils.logger import get_package_logger, log_native_refusal
from src.utils.quick_scan_observation_context import validate_context_document
from src.utils.quick_scan_owner_process_env import (
    consent_subprocess_env,
    route_subprocess_env,
    run_owner_subprocess,
)
from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_subject_context import CONTEXT_SCHEMA
from src.utils.quick_scan_work_store import QuickScanWorkStore

_logger = get_package_logger(__name__)

_CONFIG_KEYS = {
    "protocol",
    "stockwiki_code_root",
    "stockwiki_workspace_root",
    "iqs_code_root",
    "iqs_release_root",
    "subject_key",
    "scope",
    "scope_id",
    "ttl_hours",
    "runs_dir",
}
_CURRENT_KEYS = ("expected_decision_id", "anchor_version", "owner_source_binding_refs")
_SNAPSHOT_KEYS = (
    "decision_id",
    "subject_key",
    "entity_id",
    "identity_revision",
    "perimeter_sha256",
    "scope",
    "scope_id",
    "route_raw_sha256",
    "manifest_raw_sha256",
    "module_locks",
    "module_package_id",
    "module_release_id",
    "subject_binding",
)


def _validate_schema(value: dict, name: str) -> None:
    from jsonschema import Draft202012Validator, ValidationError

    schema = read_owner_response(
        (Path(__file__).resolve().parents[1] / "config" / name).read_bytes()
    )
    try:
        Draft202012Validator(schema).validate(value)
    except ValidationError as error:
        raise OwnerRefreshRejected("owner_refresh_schema_mismatch") from error


def _validate_owner_wire(value: dict, code_root: Path) -> None:
    """Read the configured IQS wire contracts without cross-repo imports.

    Only these three local resources resolve. No network/schema retrieval is
    enabled, and passing this structure gate never authenticates its origin.
    """
    from jsonschema import Draft202012Validator, FormatChecker, ValidationError
    from referencing import Registry, Resource
    from referencing.exceptions import Unresolvable

    resources = []
    for name in (
        "route-store-cli.schema.json",
        "module-refresh.schema.json",
        "route-store-validation.schema.json",
    ):
        schema = read_owner_response((Path(code_root) / "schemas/quick_scan" / name).read_bytes())
        resources.append((schema["$id"], Resource.from_contents(schema)))
    try:
        Draft202012Validator(
            resources[0][1].contents,
            registry=Registry[Any]().with_resources(resources),
            format_checker=FormatChecker(),
        ).validate(value)
    except (ValidationError, Unresolvable) as error:
        raise OwnerRefreshRejected("owner_refresh_wire_schema_mismatch") from error


class OwnerRefreshClient:
    """Explicit trusted configuration selects code/workspace, never JSON commands."""

    def __init__(self, config_path: Path, *, process_env: dict[str, str] | None = None):
        self.config = read_owner_response(Path(config_path).read_bytes())
        _validate_schema(self.config, "quick_scan_owner_refresh_config.schema.json")
        config = self.config
        if (
            set(config) != _CONFIG_KEYS
            or config["protocol"] != "stockqa.owner_refresh_config/1.0.0"
            or config["scope"] not in {"entity", "segment"}
            or type(config["ttl_hours"]) is not int
            or config["ttl_hours"] < 1
            or any(
                not isinstance(config[k], str) or not config[k]
                for k in _CONFIG_KEYS - {"ttl_hours"}
            )
        ):
            raise OwnerRefreshRejected("owner_refresh_config_invalid")
        for key in (
            "stockwiki_code_root",
            "stockwiki_workspace_root",
            "iqs_code_root",
            "iqs_release_root",
            "runs_dir",
        ):
            if not Path(config[key]).is_absolute():
                raise OwnerRefreshRejected("owner_refresh_config_absolute_paths_required")
        if not (
            Path(config["stockwiki_code_root"]) / "stockwiki/quick_scan_routes_cli.py"
        ).is_file():
            raise OwnerRefreshRejected("owner_refresh_cli_unavailable")
        self._process_env = process_env
        self._subject_dispatch_session = quick_scan_subject_owner.SubjectDispatchSession(
            self.config, process_env=self._process_env
        )

    def subprocess_env(self) -> dict[str, str]:
        return route_subprocess_env(self.config["stockwiki_code_root"], self._process_env)

    def consent_subprocess_env(self, python_path: str | None = None) -> dict[str, str]:
        return consent_subprocess_env(
            self.config["stockwiki_code_root"], self._process_env, python_path
        )

    def register_subject_dispatch(self, current: dict, request: dict) -> dict:
        return self._subject_dispatch_session.register(current, request)

    def _call(self, operation: str, extra: list[str]) -> dict:
        c = self.config
        command = [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-m",
            "stockwiki.quick_scan_routes_cli",
            "--root",
            c["stockwiki_workspace_root"],
            "quick-scan-route-" + operation,
            "--iqs-code-root",
            c["iqs_code_root"],
            "--iqs-release-root",
            c["iqs_release_root"],
            "--subject-key",
            c["subject_key"],
            "--scope",
            c["scope"],
            "--scope-id",
            c["scope_id"],
            *extra,
        ]
        completed = run_owner_subprocess(
            command,
            cwd=c["stockwiki_code_root"],
            env=self.subprocess_env(),
            timeout=120,
            failure_code="owner_refresh_transport_rejected",
            logger=_logger,
            unavailable_exc=OwnerRefreshRejected,
            unavailable_code="owner_refresh_transport_unavailable",
        )
        receipt = read_owner_response(completed.stdout)
        _validate_owner_wire(receipt, Path(c["iqs_code_root"]))
        if (
            completed.returncode != 0
            or receipt.get("protocol") != "stockwiki.route_store_cli/1.0.0"
            or receipt.get("schema_version") != "1.0.0"
            or receipt.get("status") != "ok"
            or receipt.get("action") != operation
            or receipt.get("paid_dispatch_started") is not False
            or not isinstance(receipt.get("payload"), dict)
        ):
            if completed.returncode == 0:
                log_native_refusal(
                    _logger,
                    "owner_refresh_transport_rejected",
                    completed.returncode,
                    completed.stderr,
                )
            raise OwnerRefreshRejected("owner_refresh_transport_rejected")
        return dict(receipt["payload"])

    def current(self, now: str) -> dict:
        return self._call("current", ["--now-utc", now, "--include-raw-bundle"])

    @staticmethod
    def current_key(current: dict) -> dict:
        try:
            return {
                **{k: current[k] for k in _CURRENT_KEYS},
                "snapshot": {k: current["snapshot"][k] for k in _SNAPSHOT_KEYS},
            }
        except (KeyError, TypeError) as error:
            raise OwnerRefreshRejected("owner_refresh_current_invalid") from error

    def assert_current(self, current: dict, now: str) -> None:
        anchor = self._call("anchor", ["--now-utc", now])
        if self.current_key(anchor) != self.current_key(current):
            raise OwnerRefreshRejected("owner_refresh_current_changed")

    def prepare(
        self,
        manifest: dict,
        store: QuickScanWorkStore,
        *,
        identity: dict,
        provider: str,
        model: str,
        now: str,
        observation_context: dict | None = None,
        recovery_entries: dict | None = None,
        ordered_route_targets: list[dict] | None = None,
        cache_clock: str = "information_as_of",
    ) -> "OwnerRefreshSession":
        if recovery_entries is not None:
            return self._prepare_received_view(
                manifest,
                store,
                identity=identity,
                provider=provider,
                model=model,
                now=now,
                observation_context=observation_context,
                entries=recovery_entries,
                ordered_route_targets=ordered_route_targets,
            )
        if cache_clock not in {"information_as_of", "successful_scan"}:
            raise OwnerRefreshRejected("owner_refresh_cache_clock_invalid")
        if ordered_route_targets is not None:
            ordered_route_targets = ordered_targets(
                ordered_route_targets, provider=provider, model=model
            )
        current = self.current(now)
        snap = current.get("snapshot", {})
        c = self.config
        try:
            raw = base64.b64decode(snap["manifest_raw_base64"], validate=True)
            route_raw = base64.b64decode(snap["route_raw_base64"], validate=True)
            frozen = read_owner_response(raw)
            route = read_owner_response(route_raw)
            binding = snap["subject_binding"]
            if (
                hashlib.sha256(raw).hexdigest() != manifest["manifest_sha256"]
                or hashlib.sha256(raw).hexdigest() != snap["manifest_raw_sha256"]
                or hashlib.sha256(route_raw).hexdigest() != snap["route_raw_sha256"]
                or snap["subject_key"] != c["subject_key"]
                or snap["scope"] != c["scope"]
                or snap["scope_id"] != c["scope_id"]
                or snap["entity_id"] != identity["entity_id"]
                or snap["identity_revision"] != identity["identity_revision"]
                or identity.get("identity_state") != "verified"
                or sorted(identity.get("source_binding_refs", []))
                != current.get("owner_source_binding_refs")
                or identity.get("source_binding_ref")
                not in current.get("owner_source_binding_refs", [])
                or current["expected_decision_id"] != route["decision_id"]
                or snap["decision_id"] != route["decision_id"]
                or binding["route_identity_ref"] != route["identity_ref"]
                or binding["subject_key"] != snap["subject_key"]
                or binding["perimeter_sha256"] != snap["perimeter_sha256"]
                or frozen["module_locks"] != snap["module_locks"]
            ):
                raise OwnerRefreshRejected("owner_refresh_manifest_identity_mismatch")
        except (KeyError, TypeError, ValueError) as error:
            if isinstance(error, OwnerRefreshRejected):
                raise
            raise OwnerRefreshRejected("owner_refresh_current_invalid") from error
        subject_context_active = False
        if observation_context is not None:
            validate_context_document(
                observation_context,
                expected_sha256=canonical_sha256(observation_context),
            )
            subject_context_active = observation_context["schema"] == CONTEXT_SCHEMA
            for row in (
                observation_context["questions"].values() if subject_context_active else ()
            ):
                ref = row["subject_binding"]["subject_ref"]
                subject = binding["subject"]
                if (
                    any(
                        ref[k] != subject[k]
                        for k in (
                            "analysis_subject_id",
                            "analysis_subject_revision",
                            "primary_issuer_id",
                        )
                    )
                    or ref["perimeter_sha256"] != binding["perimeter_sha256"]
                    or ref["entity_id"] != binding["entity_id"]
                    or row["subject_binding"]["identity_revision"] != binding["identity_revision"]
                ):
                    raise OwnerRefreshRejected("owner_refresh_subject_context_mismatch")
        scopes = {}
        for q in frozen["questions"]:
            effective_scope = (
                "segment"
                if route.get("scope") == "segment" and q["scope"] == "entity"
                else q["scope"]
            )
            sid = (
                snap["entity_id"]
                if effective_scope == "entity"
                else (
                    route.get("profile_context", {}).get("security_id")
                    if effective_scope == "security"
                    else route.get("segment_id")
                )
            )
            scopes[q["id"]] = {
                "scope": effective_scope if sid else "unbound",
                "scope_id": sid or "",
            }
        projection = store.owner_refresh_projection(
            entity_id=snap["entity_id"],
            question_ids=[q["id"] for q in frozen["questions"]],
            scope_bindings=scopes,
        )
        runs = Path(c["runs_dir"])
        runs.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="owner-refresh-", dir=runs) as temporary:
            path = Path(temporary) / "work-projection.json"
            path.write_text(
                json.dumps(projection, ensure_ascii=False, allow_nan=False),
                encoding="utf-8",
            )
            ordered_options = []
            if ordered_route_targets is not None:
                targets_path = Path(temporary) / "ordered-route-targets.json"
                targets_path.write_text(
                    json.dumps(ordered_route_targets, ensure_ascii=False, allow_nan=False),
                    encoding="utf-8",
                )
                ordered_options = ["--ordered-route-targets", str(targets_path)]
            if cache_clock != "information_as_of":
                ordered_options += ["--cache-clock", cache_clock]
            plan = self._call(
                "refresh",
                [
                    "--now-utc",
                    now,
                    "--provider",
                    provider,
                    "--model",
                    model,
                    "--ttl-hours",
                    str(c["ttl_hours"]),
                    "--work-projection",
                    str(path),
                ]
                + ordered_options
                + (["--c06-subject-bound"] if subject_context_active else []),
            )
        for k, value in (
            ("subject_key", c["subject_key"]),
            ("scope", c["scope"]),
            ("scope_id", c["scope_id"]),
            ("provider", provider),
            ("model", model),
            ("now", now),
            ("ttl_hours", c["ttl_hours"]),
            ("decision_id", current["expected_decision_id"]),
            ("anchor_version", current["anchor_version"]),
            ("manifest_raw_sha256", snap["manifest_raw_sha256"]),
            ("identity_revision", snap["identity_revision"]),
            ("perimeter_sha256", snap["perimeter_sha256"]),
            ("module_locks", frozen["module_locks"]),
            ("module_package_id", frozen["module_package_id"]),
            ("module_release_id", frozen["module_release_id"]),
            ("information_cutoff", route["as_of"]),
            ("cutoff_policy", "exact_period"),
            ("protocol", "stockwiki.module_refresh_plan/1.0.0"),
            ("model_API_requests", 0),
            ("dispatch_started", False),
        ):
            if plan.get(k) != value or type(plan.get(k)) is not type(value):
                raise OwnerRefreshRejected("owner_refresh_plan_binding_mismatch")
        if plan.get("cache_clock", "information_as_of") != cache_clock:
            raise OwnerRefreshRejected("owner_refresh_plan_cache_clock_mismatch")
        fields = plan.get("fields")
        if (
            not isinstance(fields, list)
            or len(fields) != len(frozen["questions"])
            or {f.get("field_id") for f in fields} != {q["id"] for q in frozen["questions"]}
        ):
            raise OwnerRefreshRejected("owner_refresh_plan_question_mismatch")
        if "refresh_" + canonical_sha256(
            {k: v for k, v in plan.items() if k not in {"refresh_id", "reused_observations"}}
        ) != plan.get("refresh_id"):
            raise OwnerRefreshRejected("owner_refresh_plan_hash_mismatch")
        return OwnerRefreshSession(
            self,
            current,
            plan,
            scopes,
            projection,
            identity,
            store,
            observation_context=observation_context if subject_context_active else None,
            ordered_route_targets=ordered_route_targets,
        )

    def _prepare_received_view(
        self,
        manifest,
        store,
        *,
        identity,
        provider,
        model,
        now,
        observation_context,
        entries,
        ordered_route_targets,
    ) -> "OwnerRefreshSession":
        """Original registered history, without a current anchor or a send plan."""
        questions = {row["id"]: row for row in manifest["questions"]}
        if not entries or set(entries) - set(questions):
            raise OwnerRefreshRejected("paid_recovery_registered_scope_required")
        bindings, scopes, projection = [], {}, {}
        for qid, entry in entries.items():
            if entry.get("kind") != "work":
                raise OwnerRefreshRejected("paid_recovery_registered_work_required")
            spec, wid = entry["specification"], entry["work_item_id"]
            binding = spec["owner_refresh_binding"]
            actual, original = store.get_item(wid), store.get_owner_refresh_binding(wid)
            expected = dict(
                subject_key=self.config["subject_key"],
                manifest_raw_sha256=manifest["manifest_sha256"],
                entity_id=identity["entity_id"],
                identity_revision=identity["identity_revision"],
                provider=provider,
                model=model,
                question_id=qid,
                scope=spec.get("scope", binding["scope"]),
                scope_id=spec.get("scope_id", binding["scope_id"]),
                target_generation=spec["generation"],
            )
            if (
                original is None
                or original["binding"] != binding
                or any(binding.get(k) != v for k, v in expected.items())
                or any(
                    actual.get(k) != spec.get(k, binding.get(k))
                    for k in ("entity_id", "question_id", "generation", "scope", "scope_id")
                )
            ):
                raise OwnerRefreshRejected("paid_recovery_original_binding_mismatch")
            bindings.append(binding)
            scopes[qid] = {"scope": binding["scope"], "scope_id": binding["scope_id"]}
            projection[qid] = actual
        first = bindings[0]
        shared = (
            "subject_key",
            "decision_id",
            "manifest_raw_sha256",
            "identity_revision",
            "perimeter_sha256",
            "provider",
            "model",
            "information_cutoff",
        )
        if any(any(b[k] != first[k] for k in shared) for b in bindings):
            raise OwnerRefreshRejected("paid_recovery_original_scope_mismatch")
        targets = first.get("ordered_route_targets")
        if ordered_route_targets is not None and ordered_route_targets != targets:
            raise OwnerRefreshRejected("paid_recovery_original_route_mismatch")
        if observation_context is not None:
            for qid in entries:
                row = observation_context["questions"][qid]["subject_binding"]
                ref = row["subject_ref"]
                if (
                    ref["entity_id"] != identity["entity_id"]
                    or ref["perimeter_sha256"] != first["perimeter_sha256"]
                    or row["identity_revision"] != identity["identity_revision"]
                    or ref["analysis_subject_id"] + "@" + str(ref["analysis_subject_revision"])
                    != first["subject_key"]
                ):
                    raise OwnerRefreshRejected("paid_recovery_original_subject_mismatch")
        fields = [
            dict(
                field_id=qid,
                decision="resume_existing_work" if qid in entries else "defer",
                generation=entries[qid]["specification"]["generation"] if qid in entries else None,
                reuse_observation_id=None,
                request_identity_key=(
                    entries[qid]["specification"]["owner_refresh_binding"]["request_identity_key"]
                    if qid in entries
                    else None
                ),
            )
            for qid in questions
        ]
        plan = dict(
            protocol="stockqa.registered_response_recovery_view/1.0.0",
            **{k: copy.deepcopy(first[k]) for k in shared},
            anchor_version=max(b["anchor_version"] for b in bindings),
            scope=self.config["scope"],
            scope_id=self.config["scope_id"],
            module_package_id=manifest["module_package_id"],
            module_release_id=manifest["module_release_id"],
            module_locks=copy.deepcopy(manifest["module_locks"]),
            cutoff_policy="exact_period",
            refresh_id=first.get("refresh_id"),
            now=now,
            ttl_hours=self.config["ttl_hours"],
            fields=fields,
            reused_observations={},
            new_execution_authorized=False,
            dispatch_started=False,
            model_API_requests=0,
        )
        # No object pretending to be today's current anchor is constructed.
        return OwnerRefreshSession(
            self,
            None,
            plan,
            scopes,
            projection,
            identity,
            store,
            observation_context=observation_context,
            recovery_only=True,
            ordered_route_targets=targets,
        )


class OwnerRefreshSession:
    def __init__(
        self,
        client: OwnerRefreshClient,
        current: dict | None,
        plan: dict,
        scopes: dict,
        projection: dict,
        identity: dict,
        store: QuickScanWorkStore,
        observation_context: dict | None = None,
        recovery_only: bool = False,
        ordered_route_targets: list[dict] | None = None,
    ):
        self.recovery_only = recovery_only
        self.client, self.current, self.plan = (
            client,
            copy.deepcopy(current),
            copy.deepcopy(plan),
        )
        self.scope_bindings, self.projection, self.identity, self.store = (
            scopes,
            projection,
            identity,
            store,
        )
        self.fields = {f["field_id"]: f for f in self.plan["fields"]}
        self.observation_context = copy.deepcopy(observation_context)
        self.ordered_route_targets = copy.deepcopy(ordered_route_targets)

    def validate_session(self) -> None:
        """Validate the loaded session locally; no current send permission is implied."""
        if not self.recovery_only and not isinstance(self.current, dict):
            raise OwnerRefreshRejected("owner_refresh_current_invalid")

    def check(self) -> None:
        """Validate the loaded scope. The native dispatch receipt identifies the actual send."""
        self.validate_session()

    def register_subject_dispatch(self, request: dict) -> dict:
        if getattr(self, "recovery_only", False):
            raise OwnerRefreshRejected("paid_recovery_cannot_dispatch")
        self.validate_session()
        return self.client.register_subject_dispatch(cast(dict, self.current), request)

    def _delivered_work_matches_current_plan(self, projected: dict) -> bool:
        """Return True when a delivered work item belongs to the exact current plan scope/cutoff/model."""
        wid = projected.get("work_item_id")
        if not isinstance(wid, str) or not wid or self.store is None:
            return True
        saved = self.store.get_owner_refresh_binding(wid)
        if not isinstance(saved, dict) or not isinstance(saved.get("binding"), dict):
            return True
        prev = saved["binding"]
        for key in (
            "subject_key",
            "perimeter_sha256",
            "identity_revision",
            "manifest_raw_sha256",
            "information_cutoff",
        ):
            if prev.get(key) != self.plan.get(key):
                return False
        ordered = getattr(self, "ordered_route_targets", None)
        if ordered:
            allowed_models = {
                (t.get("provider"), t.get("model")) for t in ordered if isinstance(t, dict)
            }
            prev_targets = prev.get("ordered_route_targets")
            if isinstance(prev_targets, list) and prev_targets:
                prev_models = {
                    (t.get("provider"), t.get("model"))
                    for t in prev_targets
                    if isinstance(t, dict)
                }
                if prev_models.isdisjoint(allowed_models):
                    return False
            elif (prev.get("provider"), prev.get("model")) not in allowed_models:
                return False
        elif (prev.get("provider"), prev.get("model")) != (
            self.plan.get("provider"),
            self.plan.get("model"),
        ):
            return False
        return True

    def binding(self, qid: str, *, owner_control: dict | None = None) -> dict | None:
        if getattr(self, "recovery_only", False):
            raise OwnerRefreshRejected("paid_recovery_cannot_dispatch")
        ordered = getattr(self, "ordered_route_targets", None)
        if ordered is not None and (owner_control is not None or self.observation_context is None):
            raise OwnerRefreshRejected("owner_refresh_ordered_context_required")
        row = self.fields[qid]
        if owner_control is not None:
            if self.observation_context is None:
                raise OwnerRefreshRejected("owner_refresh_control_requires_context2")
            row = dict(
                row,
                decision="dispatch_new_generation",
                generation=owner_control["target_generation"],
                request_identity_key=canonical_sha256(
                    dict(
                        ordinary_request_identity_key=row["request_identity_key"],
                        owner_control=owner_control,
                    )
                ),
            )
        if row["decision"] not in {"dispatch_new_work", "dispatch_new_generation"}:
            return None
        projected = self.projection.get(qid)
        if (
            projected is not None
            and owner_control is None
            and row.get("freshness_status") == "absent"
            and projected["status"] == "delivered"
            and self._delivered_work_matches_current_plan(projected)
        ):
            raise OwnerRefreshRejected("owner_refresh_ack_observation_missing")
        scope = self.scope_bindings[qid]
        binding = dict(
            protocol=(
                "stockqa.owner_refresh_binding/5.0.0"
                if ordered is not None
                else (
                    "stockqa.owner_refresh_binding/4.0.0"
                    if owner_control is not None
                    and owner_control.get("comparison_target") is not None
                    else (
                        "stockqa.owner_refresh_binding/3.0.0"
                        if owner_control is not None
                        else (
                            "stockqa.owner_refresh_binding/2.0.0"
                            if self.observation_context is not None
                            else "stockqa.owner_refresh_binding/1.0.0"
                        )
                    )
                )
            ),
            subject_key=self.plan["subject_key"],
            perimeter_sha256=self.plan["perimeter_sha256"],
            decision_id=self.plan["decision_id"],
            anchor_version=self.plan["anchor_version"],
            manifest_raw_sha256=self.plan["manifest_raw_sha256"],
            provider=self.plan["provider"],
            model=self.plan["model"],
            information_cutoff=self.plan["information_cutoff"],
            request_identity_key=row["request_identity_key"],
            target_generation=row["generation"],
            question_id=qid,
            scope=scope["scope"],
            scope_id=scope["scope_id"],
            entity_id=self.identity["entity_id"],
            identity_revision=self.identity["identity_revision"],
        )
        if self.observation_context is not None:
            binding["subject_context_schema"] = self.observation_context["schema"]
        if owner_control is not None:
            binding["owner_control"] = copy.deepcopy(owner_control)
        if ordered is not None:
            binding["ordered_route_targets"] = copy.deepcopy(ordered)
        return binding

    def existing_work(self, qid: str) -> dict | None:
        if self.fields[qid]["decision"] != "resume_existing_work":
            return None
        projected = self.projection.get(qid)
        if not projected:
            raise OwnerRefreshRejected("owner_refresh_existing_work_missing")
        item = self.store.get_item(projected["work_item_id"])
        binding = self.store.get_owner_refresh_binding(item["work_item_id"])
        if binding is not None and binding["binding"]["protocol"] in {
            "stockqa.owner_refresh_binding/3.0.0",
            "stockqa.owner_refresh_binding/4.0.0",
        }:
            raise OwnerRefreshRejected("owner_refresh_controlled_admission_required")
        return item

    def reference(self, question):
        qid = question.question_id
        row = self.fields[qid]
        if row["decision"] != "reuse":
            return None
        self.validate_session()
        original = self.plan.get("reused_observations", {}).get(row["reuse_observation_id"])
        if (
            not isinstance(original, dict)
            or original.get("observation_id") != row["reuse_observation_id"]
            or canonical_sha256(original["payload"]) != original.get("payload_sha256")
        ):
            raise OwnerRefreshRejected("owner_refresh_reuse_corrupted")
        payload = original["payload"]
        scope = self.scope_bindings[qid]
        frozen = read_owner_response(
            base64.b64decode(
                cast(dict, self.current)["snapshot"]["manifest_raw_base64"], validate=True
            )
        )
        question_meta = next(q for q in frozen["questions"] if q["id"] == qid)
        subject_matches = (
            payload.get("identity_revision") == self.identity["identity_revision"]
            and payload.get("analysis_subject")
            == cast(dict, self.current)["snapshot"]["subject_binding"]["subject"]
        )
        if self.observation_context is not None:
            try:
                descriptor = original["reuse_subject_binding"]
                sidecar = descriptor["binding"]
                pre = descriptor["dispatch_receipt"]
                request = pre["dispatch_request"]
                expected = self.observation_context["questions"][qid]["subject_binding"]
                validate_receipt(pre, request, received_at=datetime.now(timezone.utc).timestamp())
                execution = payload["execution"]
                if payload.get("schema_version") == "1.2.0":
                    profile_matches = (
                        sidecar["protocol"] == "stockwiki.observation_subject_binding/1.1.0"
                        and request["protocol"] == "stockwiki.subject_dispatch_request/1.2.0"
                        and sidecar["execution_profile"] == request["execution_profile"]
                        and request["execution_profile"]["observation_schema_version"] == "1.2.0"
                        and request["execution_profile"]["observation_schema_sha256"]
                        == self.observation_context["observation_schema_sha256"]
                        and all(
                            sidecar[side] == execution[field]
                            for side, field in (
                                ("execution_response_id", "response_id"),
                                (
                                    "execution_request_payload_sha256",
                                    "request_payload_sha256",
                                ),
                                ("execution_response_sha256", "response_sha256"),
                                ("execution_receipt_sha256", "receipt_sha256"),
                            )
                        )
                    )
                else:
                    profile_matches = (
                        payload.get("schema_version") == "1.1.0"
                        and sidecar["protocol"] == "stockwiki.observation_subject_binding/1.0.0"
                        and request["protocol"]
                        in {
                            "stockwiki.subject_dispatch_request/1.0.0",
                            "stockwiki.subject_dispatch_request/1.1.0",
                        }
                    )
                subject_matches = (
                    descriptor["protocol"] == "stockwiki.owner_reuse_subject/1.0.0"
                    and profile_matches
                    and sidecar["subject_ref"] == expected["subject_ref"] == request["subject_ref"]
                    and request["identity_revision"]
                    == expected["identity_revision"]
                    == self.identity["identity_revision"]
                    and sidecar["observation_id"]
                    == payload["observation_id"]
                    == original["observation_id"]
                    and sidecar["payload_sha256"] == original["payload_sha256"]
                    and sidecar["recorded_before_send_at"] == pre["registered_at"]
                    and sidecar["execution_request_id"] == execution["request_id"]
                    and sidecar["execution_attempt_id"]
                    == execution["attempt_id"]
                    == request["execution_attempt_id"]
                    and sidecar["dispatch_identity_snapshot_sha256"]
                    == request["dispatch_identity_snapshot_sha256"]
                    and sidecar["dispatch_manifest_sha256"] == request["dispatch_manifest_sha256"]
                    and all(
                        request[k] == payload[k]
                        for k in (
                            "question_id",
                            "field_id",
                            "question_definition_sha256",
                            "question_semantic_sha256",
                            "information_cutoff",
                        )
                    )
                    and request["provider"] == execution["provider"]
                    and request["model_requested"] == execution["model_requested"]
                    and request["dispatch_prompt_sha256"] == execution["prompt_sha256"]
                )
            except (KeyError, TypeError, ValueError) as error:
                raise OwnerRefreshRejected("owner_refresh_reuse_subject_invalid") from error
        if (
            payload.get("question_id") != qid
            or payload.get("entity_id") != self.identity["entity_id"]
            or payload.get("scope") != scope["scope"]
            or payload.get("information_cutoff") != self.plan["information_cutoff"]
            or not subject_matches
            or payload.get("question_semantic_sha256") != question_meta["semantic_sha256"]
            or payload.get("question_definition_sha256") != question_meta["definition_sha256"]
            or payload.get("question_version") != question_meta["rubric_version"]
            or payload.get("security_id")
            != (scope["scope_id"] if scope["scope"] == "security" else None)
            or payload.get("segment_id")
            != (scope["scope_id"] if scope["scope"] == "segment" else None)
            or (
                payload.get("execution", {}).get("provider"),
                payload.get("execution", {}).get("model_resolved"),
            )
            not in (
                {
                    (target["provider"], target["model"])
                    for target in (self.ordered_route_targets or [])
                }
                if getattr(self, "ordered_route_targets", None) is not None
                else {(self.plan["provider"], self.plan["model"])}
            )
        ):
            raise OwnerRefreshRejected("owner_refresh_reuse_binding_mismatch")
        answer, execution = payload["answer"], payload["execution"]
        metadata = {
            "actual_model": execution["model_resolved"],
            "actual_provider": execution["provider"],
            "execution": copy.deepcopy(execution),
            "owner_observation_reference": copy.deepcopy(original),
        }
        if answer["status"] not in {"scored", "answered", "not_applicable"}:
            raise OwnerRefreshRejected("owner_refresh_reference_status_unsupported")
        observed = datetime.fromisoformat(payload["observed_at"].replace("Z", "+00:00"))
        if self.plan.get("cache_clock", "information_as_of") == "successful_scan":
            try:
                answered = datetime.fromisoformat(execution["answered_at"].replace("Z", "+00:00"))
                valid_until = observed + timedelta(hours=self.plan["ttl_hours"])
                declared = datetime.fromisoformat(row["cache_valid_until"].replace("Z", "+00:00"))
                if (
                    answered != observed
                    or row.get("cache_clock") != "successful_scan"
                    or datetime.fromisoformat(row["cache_started_at"].replace("Z", "+00:00"))
                    != observed
                    or declared not in {valid_until, valid_until.replace(microsecond=0)}
                    or execution.get("search_status") != "executed"
                    or not isinstance(execution.get("search_receipt_id"), str)
                    or not execution["search_receipt_id"].strip()
                    or observed > datetime.now(timezone.utc)
                ):
                    raise ValueError("successful scan clock mismatch")
            except (KeyError, TypeError, ValueError) as error:
                raise OwnerRefreshRejected("owner_refresh_reuse_scan_clock_invalid") from error
        else:
            info = answer["information_as_of"]
            stamp = info if "T" in info else info + "T00:00:00Z"
            valid_until = min(
                observed, datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            ) + timedelta(hours=self.plan["ttl_hours"])
        if datetime.now(timezone.utc) >= valid_until:
            raise OwnerRefreshRejected("owner_refresh_reuse_expired")
        return QAResult(
            question=question,
            answer=Answer(
                text=answer["summary"],
                score=answer["score"],
                status=answer["status"],
                source="stockwiki_observation_reference",
                metadata=metadata,
                created_at=datetime.fromisoformat(payload["observed_at"].replace("Z", "+00:00")),
            ),
            metadata={
                "owner_observation_reference": {
                    "observation_id": original["observation_id"],
                    "payload_sha256": original["payload_sha256"],
                    "original_payload_retained": True,
                    "new_work_created": False,
                    "new_C06_package_created": False,
                }
            },
        )


def routing_fingerprints(session):
    """The original runner's per-question identity; reused by admission."""
    return {
        qid: canonical_sha256(
            {
                "subject_key": session.plan["subject_key"],
                "request_identity_key": row["request_identity_key"],
            }
        )
        for qid, row in session.fields.items()
        if row.get("request_identity_key")
    }


def public_observation_reference(original: dict) -> dict:
    """The existing public descriptor, retaining original payload/time/model."""
    return {
        "observation_id": original["observation_id"],
        "payload_sha256": original["payload_sha256"],
        "original_observation": copy.deepcopy(original["payload"]),
        "original_qualification_status": original.get("qualification_status"),
        "new_observation_created": False,
    }


class _RefreshResultSource(Protocol):
    @property
    def plan(self) -> dict: ...

    @property
    def fields(self) -> dict: ...


def build_refresh_result(batch, session: _RefreshResultSource, quick_scan_context: dict) -> dict:
    """Do not repackage an old answer as a current-manifest provider response."""
    references = {}
    dispatch = QABatchResult(total_questions=0)
    for result in batch.results:
        reference = result.metadata.get("owner_observation_reference")
        if reference is None:
            dispatch.add_result(result)
            continue
        qid = result.question.question_id
        original = session.plan.get("reused_observations", {}).get(reference["observation_id"])
        if (
            session.fields[qid]["decision"] != "reuse"
            or original is None
            or reference["observation_id"] != session.fields[qid]["reuse_observation_id"]
            or reference["payload_sha256"] != original["payload_sha256"]
            or canonical_sha256(original["payload"]) != reference["payload_sha256"]
        ):
            raise OwnerRefreshRejected("owner_refresh_output_reference_mismatch")
        references[qid] = public_observation_reference(original)
    dispatch.total_questions = len(dispatch.results)
    result = {
        "schema_version": "stockqa.owner_refresh_result/1.0.0",
        "subject_key": session.plan["subject_key"],
        "decision_id": session.plan["decision_id"],
        "anchor_version": session.plan["anchor_version"],
        "manifest_raw_sha256": session.plan["manifest_raw_sha256"],
        "refresh_id": session.plan.get("refresh_id"),
        "observation_references": references,
        "question_actions": copy.deepcopy(session.plan["fields"]),
        "dispatched_result": (
            dispatch.to_quick_scan_dict(**quick_scan_context) if dispatch.results else None
        ),
        "original_observations_resealed": False,
    }
    _validate_schema(result, "quick_scan_owner_refresh_result.schema.json")
    return result


# Additive, versioned owner exports for cross-module consumers.
api_owner_refresh_read = read_owner_response
MODULE_API_PROTOCOL = "stockqa.utils-quick_scan_owner_refresh-module/1.0.0"
MODULE_API_EXPORTS = frozenset(
    set(globals().get("MODULE_API_EXPORTS", ())) | {"api_owner_refresh_read"}
)
