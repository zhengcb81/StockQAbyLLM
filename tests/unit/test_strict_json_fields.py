"""Unit tests for SQA-03 unified strict JSON decoding via loads_strict_json."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.interfaces.json_fields import (
    DuplicateJSONKeyError,
    NonFiniteJSONError,
    loads_strict_json,
    strict_search_json,
)
from src.interfaces.visible_answer_json import load_visible_answer_json
from src.providers.llm_client import canonical_http_json
from src.providers.llm_provider import final_answer_diagnostic_policy
from src.providers.llm_research_client import (
    ResearchChatSession,
    ResearchResponseValidationError,
)
from src.providers.llm_response_parser import LLMResponseParser
from src.utils.quick_scan_result_outbox import strict_json_loads
from tests.unit.test_llm_research_client import (
    TOOLS,
    budget,
    client,
    deny_network as deny_network,
    response,
    transport as transport,
)


def test_loads_strict_json_decodes_valid_str_bytes_and_bytearray() -> None:
    payload = '{"a": 1, "b": [true, false, null, 3.5], "c": {"nested": "ok"}}'
    expected = {"a": 1, "b": [True, False, None, 3.5], "c": {"nested": "ok"}}

    assert loads_strict_json(payload) == expected
    assert loads_strict_json(payload.encode("utf-8")) == expected
    assert loads_strict_json(bytearray(payload.encode("utf-8"))) == expected


@pytest.mark.parametrize(
    "raw",
    [
        '{"a": 1, "a": 2}',
        '{"a": 1, "a": 1}',
        '{"outer": {"inner": "x", "inner": "y"}}',
        '[{"k": true, "k": 1}]',
    ],
)
def test_loads_strict_json_rejects_duplicate_keys_by_default(raw: str) -> None:
    with pytest.raises(DuplicateJSONKeyError):
        loads_strict_json(raw)


def test_loads_strict_json_allow_identical_duplicates_distinguishes_bool_from_int() -> None:
    assert loads_strict_json('{"a": 1, "a": 1}', allow_identical_duplicates=True) == {"a": 1}
    with pytest.raises(DuplicateJSONKeyError):
        loads_strict_json('{"a": true, "a": 1}', allow_identical_duplicates=True)
    with pytest.raises(DuplicateJSONKeyError):
        loads_strict_json('{"a": 1, "a": 2}', allow_identical_duplicates=True)


@pytest.mark.parametrize(
    "raw",
    [
        '{"x": NaN}',
        '{"x": Infinity}',
        '{"x": -Infinity}',
        '{"nested": [1, {"v": NaN}]}',
        '{"nested": [1, {"v": Infinity}]}',
        '{"nested": [1, {"v": -Infinity}]}',
        '{"overflow": 1e400}',
        '{"overflow": -1e400}',
        "[NaN]",
        "[Infinity]",
        "[-Infinity]",
    ],
)
def test_loads_strict_json_rejects_nonfinite_numbers(raw: str) -> None:
    seen: list[str] = []
    with pytest.raises(NonFiniteJSONError) as exc_info:
        loads_strict_json(raw, on_nonfinite=seen.append)
    assert isinstance(exc_info.value, ValueError)
    assert len(seen) == 1


def test_loads_strict_json_custom_messages_and_object_hook() -> None:
    with pytest.raises(DuplicateJSONKeyError, match="custom dup"):
        loads_strict_json('{"k": 1, "k": 1}', duplicate_error="custom dup")

    with pytest.raises(DuplicateJSONKeyError) as empty_msg_exc:
        loads_strict_json('{"k": 1, "k": 1}', duplicate_error="")
    assert str(empty_msg_exc.value) == ""

    with pytest.raises(NonFiniteJSONError, match="custom nonfinite"):
        loads_strict_json('{"k": NaN}', nonfinite_error="custom nonfinite")

    def hook(obj: dict) -> dict:
        if "forbidden" in obj:
            raise ValueError("forbidden_key")
        return obj

    with pytest.raises(ValueError, match="forbidden_key"):
        loads_strict_json('{"forbidden": 1}', object_hook=hook)

    nonfinite_allowed = loads_strict_json('{"v": Infinity}', reject_nonfinite=False)
    assert nonfinite_allowed["v"] == float("inf")

    nonfinite_dup_allowed = loads_strict_json(
        '{"v": NaN, "v": NaN}',
        reject_nonfinite=False,
        allow_identical_duplicates=True,
    )
    assert math.isnan(nonfinite_dup_allowed["v"])


def test_migrated_callers_share_strict_duplicate_and_nonfinite_contracts(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="duplicate_json_key"):
        strict_search_json('{"a": 1, "a": 1}')
    with pytest.raises(ValueError, match="nonfinite_json_number"):
        strict_search_json('{"a": 1e400}')

    with pytest.raises(ValueError, match="nonfinite_visible_answer_number"):
        load_visible_answer_json('{"score": NaN}')
    with pytest.raises(ValueError, match="nonfinite_visible_answer_number"):
        load_visible_answer_json('{"score": -Infinity}')
    with pytest.raises(DuplicateJSONKeyError):
        load_visible_answer_json('{"score": 5, "score": 6}')

    with pytest.raises(ValueError, match="duplicate HTTP JSON key"):
        canonical_http_json(SimpleNamespace(content=b'{"a": 1, "a": 1}'))
    with pytest.raises(ValueError, match="nonfinite HTTP JSON"):
        canonical_http_json(SimpleNamespace(content=b'{"a": Infinity}'))

    with pytest.raises(ValueError):
        strict_json_loads('{"x": -Infinity}')
    with pytest.raises(DuplicateJSONKeyError):
        strict_json_loads('{"x": 1, "x": 2}')

    control = tmp_path / "quick_scan_final_answer_diagnostics.json"
    control.write_text(
        '{"schema_version": "1.0.0", "enabled": true, "enabled": true}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="final_answer_diagnostics_configuration_invalid"):
        final_answer_diagnostic_policy(tmp_path / "llm_apis.json")

    control.write_text(
        '{"schema_version": "1.0.0", "enabled": true, "max_final_answer_bytes": NaN}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="final_answer_diagnostics_configuration_invalid"):
        final_answer_diagnostic_policy(tmp_path / "llm_apis.json")

    parser = LLMResponseParser()
    assert parser.parse_structured_response('{"score": NaN, "description": "x"}') is None
    assert (
        parser.parse_structured_response(
            'prefix {"score": Infinity, "description": "x"} suffix', strict_json_only=True
        )
        is None
    )
    assert (
        parser.parse_structured_response(json.dumps({"score": 7, "description": "ok"})) is not None
    )


@pytest.mark.parametrize(
    "bad_arguments",
    [
        '{"key": "A", "key": "A"}',
        '{"key": "A", "key": "B"}',
        '{"key": NaN}',
        '{"key": Infinity}',
        '{"key": -Infinity}',
        '{"key": 1e400}',
    ],
)
def test_llm_research_client_tool_arguments_reject_duplicates_and_nonfinite(
    tmp_path: Path, transport, bad_arguments: str
) -> None:
    wire, _sent = transport
    wire.payloads = [response(tools=True, arguments=bad_arguments)]
    session = ResearchChatSession(client(), system_prefix="Stable question set", tools=TOOLS)
    with budget(tmp_path) as (_store, ctx):
        with pytest.raises(ResearchResponseValidationError):
            session.step(user_context="Read record A", dispatch_context=ctx)
