"""Native reader of the detached, byte-addressed StockWiki identity export."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def load_identity_snapshot(path: str, *, expected_entity_id: str | None = None) -> dict[str, Any]:
    """Read a detached snapshot once, keeping its exact bytes for projection."""
    return parse_identity_snapshot(Path(path).read_bytes(), expected_entity_id=expected_entity_id)


def parse_identity_snapshot(raw: bytes, *, expected_entity_id: str | None = None) -> dict[str, Any]:
    """Project original StockWiki identity without loading execution services."""
    package = json.loads(raw.decode("utf-8"))
    if package.get("object_type") != "entity" or package.get("schema_version") != "2.2.0":
        raise ValueError("identity snapshot: unsupported package type/version")
    payload = package.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("identity snapshot: missing payload")
    entity_id = payload.get("entity_id")
    if not isinstance(entity_id, str) or not entity_id.strip():
        raise ValueError("identity snapshot: missing payload entity_id")
    if expected_entity_id is not None and entity_id != expected_entity_id:
        raise ValueError(
            f"identity snapshot entity {entity_id} does not match --entity-id {expected_entity_id}"
        )
    listings = payload.get("listings") or []
    refs: list[str] = []
    for listing in listings:
        ref = listing.get("source_binding_ref")
        if isinstance(ref, str) and ref and ref not in refs:
            refs.append(ref)
    if not refs:
        raise ValueError("identity snapshot: no source binding refs")
    identity_revision = payload.get("identity_revision")
    identity_state = payload.get("identity_state")
    if type(identity_revision) is not int or identity_revision < 1:
        raise ValueError("identity snapshot: invalid identity_revision")
    if identity_state not in {"provisional", "verified"}:
        raise ValueError("identity snapshot: invalid identity_state")
    if identity_state == "provisional" and len(refs) != 1:
        # r1 P1-3: fail fast here instead of per-question refusals at the store
        # (provisional identity requires exactly one source binding).
        raise ValueError(
            "identity snapshot: provisional identity requires exactly one source binding"
        )
    return {
        "entity_id": entity_id,
        "identity_revision": identity_revision,
        "source_binding_version": 1,
        "identity_state": identity_state,
        "source_binding_ref": refs[0],
        "source_binding_refs": refs,
        "identity_snapshot_sha256": hashlib.sha256(raw).hexdigest(),
    }
