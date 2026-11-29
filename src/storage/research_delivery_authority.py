"""Verify the original publisher of a saved native checkpoint at delivery time."""

from typing import Callable

from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.research_checkpoint_repo import reject_saved_research
from src.utils.quick_scan_known_outcome_journal import (
    api_known_outcome_journal_authorize as authorize_saved_work_decision,
)
from src.utils.quick_scan_result_outbox import canonical_sha256, strict_json_loads


def require_checkpoint_publisher(
    connection: SQLiteReadConnection,
    work_item_id: str,
    authority: object,
    *,
    clock: Callable[[], float],
    preauthorized_grant: dict | None = None,
) -> dict | None:
    row = connection.execute(
        "SELECT payload_json,checkpoint_schema_version FROM answer_checkpoint WHERE work_item_id=?",
        (work_item_id,),
    ).fetchone()
    if row is None or row["checkpoint_schema_version"] != 3:
        return None
    payload = strict_json_loads(row["payload_json"])
    return require_saved_publication_authority(
        payload["publication"],
        authority,
        clock=clock,
        preauthorized_grant=preauthorized_grant,
    )


def require_saved_publication_authority(
    publication: dict,
    authority: object,
    *,
    clock: Callable[[], float],
    preauthorized_grant: dict | None = None,
) -> dict:
    """Check the owner grant of a previously validated original publication."""
    request: dict = publication["request"]
    if preauthorized_grant is not None:
        # Inside the publishing transaction the publisher was already authorized
        # for this exact request. A fresh owner round-trip here would spawn a
        # reader while this connection holds the write lock, so compare against
        # the grant that is being committed instead.
        stored = publication["grant"]
        if preauthorized_grant != stored or stored.get("request_sha256") != canonical_sha256(
            request
        ):
            reject_saved_research("current_publisher_authority_changed")
        confirmation = getattr(authority, "confirmation_id", None)
        if confirmation is not None and stored.get("confirmation_id") != confirmation:
            reject_saved_research("current_publisher_authority_changed")
        return request
    grant = authorize_saved_work_decision(authority, request, clock())
    if grant != publication["grant"]:
        reject_saved_research("current_publisher_authority_changed")
    return request
