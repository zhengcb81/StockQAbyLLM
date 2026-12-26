"""A native refresh owner's detached subject, inputs and original semantics."""

from __future__ import annotations

import copy
import hashlib
import importlib
import inspect
import json
from pathlib import Path
from typing import Any, Mapping

from src.utils.quick_scan_component_api import supports_public_api
from src.utils.quick_scan_result_outbox import canonical_sha256, strict_json_loads


class OwnerInputSources:
    """Read only the frozen inputs and semantic resources of the exact owner."""

    __slots__ = ("__owner", "__approved")

    def __init__(self, owner: Any, *, approved: bool):
        self.__owner = owner
        self.__approved = approved

    def __reduce__(self):
        raise TypeError("owner input capability cannot be serialized")

    def analysis_subject(self) -> dict | None:
        owner = self.__owner
        native = owner.native if self.__approved else owner
        current = getattr(native, "current", None)
        snapshot = current.get("snapshot", {}) if isinstance(current, dict) else {}
        binding = snapshot.get("subject_binding", {})
        subject = binding.get("subject") if isinstance(binding, dict) else None
        return copy.deepcopy(subject) if isinstance(subject, dict) else None

    def identity_payload(self) -> dict:
        owner = self.__owner
        inputs = getattr(owner, "input_raw", None)
        raw = inputs.get("identity.json") if isinstance(inputs, dict) else None
        if not isinstance(raw, bytes):
            raise ValueError("owner_refresh_identity_snapshot_unavailable")
        document = strict_json_loads(raw.decode("utf-8"))
        payload = document.get("payload") if isinstance(document, dict) else None
        if not isinstance(payload, dict):
            raise ValueError("owner_refresh_identity_payload_invalid")
        return copy.deepcopy(payload)

    def native_input_references(self) -> dict:
        """Expose stable hashes of original input bytes, never the bytes themselves."""
        owner = self.__owner
        inputs = getattr(owner, "input_raw", None)
        expected = {
            "manifest.json",
            "identity.json",
            "authority.json",
            "owner-config.json",
            "questions.json",
        }
        if (
            not isinstance(inputs, dict)
            or not expected.issubset(inputs)
            or any(not isinstance(inputs[name], bytes) for name in expected)
        ):
            raise ValueError("owner_refresh_native_inputs_unavailable")
        return {
            name: {
                "path": "native-input/" + name,
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
            for name, raw in inputs.items()
            if name in expected
        }

    def original_semantic_resources(self, context: Mapping[str, Any]) -> dict:
        """Resolve frozen answer semantics through the original owner release.

        Filesystem roots remain inside this owner operation. The only returned
        value is the IQS answer-validation DTO, which contains detached JSON
        resources and their digests rather than paths or source bytes.
        The historical context and release authenticate this read; current
        dispatch permission is checked at the claim and transport boundaries.
        """
        owner = self.__owner
        if not self.__approved:
            raise ValueError("approved_owner_semantic_resources_required")
        native = owner.native
        original_context = getattr(native, "observation_context", None)
        if (
            not isinstance(context, dict)
            or not isinstance(original_context, dict)
            or canonical_sha256(context) != canonical_sha256(original_context)
        ):
            raise ValueError("original_semantic_context_mismatch")
        client = getattr(native, "client", None)
        config = getattr(client, "config", None)
        code_root_value = config.get("iqs_code_root") if isinstance(config, dict) else None
        release_root_value = config.get("iqs_release_root") if isinstance(config, dict) else None
        if not isinstance(code_root_value, str) or not isinstance(release_root_value, str):
            raise ValueError("original_semantic_owner_config_unavailable")
        code_root = Path(code_root_value).resolve()
        release_root = Path(release_root_value).resolve()
        api_path = (code_root / "scripts" / "answer_validation.py").resolve()
        try:
            api = importlib.import_module("answer_validation")
            api_origin = Path(inspect.getfile(api)).resolve()
            if api_origin != api_path:
                raise ValueError("original_semantic_api_origin_mismatch")
            if not supports_public_api(
                getattr(api, "API_PROTOCOL", None), "iqs.answer-validation-api", (1, 1, 0)
            ) or "project_original_semantic_resources" not in getattr(
                api, "PUBLIC_API_EXPORTS", frozenset()
            ):
                raise ValueError("original_semantic_api_version_unsupported")
            project = getattr(api, "project_original_semantic_resources", None)
            if not callable(project):
                raise ValueError("original_semantic_api_operation_missing")
            projection = project(context, release_root=release_root)
            encoded = json.dumps(projection, ensure_ascii=False, sort_keys=True, allow_nan=False)
            if str(code_root) in encoded or str(release_root) in encoded:
                raise ValueError("original_semantic_resource_path_leak")
            return dict(copy.deepcopy(projection))
        except (ImportError, OSError, TypeError, KeyError, ValueError) as error:
            reason = str(error)
            if reason in {
                "original_semantic_context_mismatch",
                "original_semantic_owner_config_unavailable",
                "original_semantic_api_origin_mismatch",
                "original_semantic_api_version_unsupported",
                "original_semantic_api_operation_missing",
                "original_semantic_resource_path_leak",
            }:
                raise
            raise ValueError("original_semantic_resources_unavailable") from error
