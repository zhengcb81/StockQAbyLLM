"""Original SDK/SQLite intent joins. Synthetic fixtures, no actual owner grant."""

import dataclasses

import pytest

from src.interfaces.dispatch_context import WorkBinding
from src.providers.llm_research_client import ResearchChatSession
from src.storage.sqlite_engine import WriteSQLiteEngine
from src.utils.quick_scan_refresh_inspect import ReadOnlyWorkView
from src.utils.quick_scan_research_intent import (
    build_intent_binding,
    get_intent_response,
)
from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.unit.test_llm_research_client import TOOLS, budget, client
from tests.unit.test_llm_research_client import deny_network as deny_network
from tests.unit.test_llm_research_client import response
from tests.unit.test_llm_research_client import transport as transport
from tests.unit.test_quick_scan_question_pack_store import _members
from tests.unit.test_quick_scan_question_pack_transport import _bindings
from tests.unit.test_quick_scan_question_pack_transport import pack as pack


def test_received_work_response_native_intent_join_prevents_second_post(
    tmp_path, transport, monkeypatch
):
    wire, sent = transport
    wire.payloads = [response(), response()]
    with budget(tmp_path) as (store, base_ctx):
        member = _members(store, count=1)[0]
        ctx = dataclasses.replace(
            base_ctx,
            work=WorkBinding(store, member["work_item_id"], member["lease"]),
            research_intent=build_intent_binding(
                store, "a" * 64, "b" * 64, [member["work_item_id"]]
            ),
        )
        for repeat in range(2):
            session = ResearchChatSession(client(), system_prefix="stable", tools=TOOLS)
            if repeat:
                with pytest.raises(ValueError, match="already_sent_inspect_original"):
                    session.step(user_context="one", dispatch_context=ctx)
            else:
                first = session.step(user_context="one", dispatch_context=ctx)
        reopened = QuickScanWorkStore(store.path)

        def no_writer(_engine):
            pytest.fail("original paid intent replay must not open a writer")

        with monkeypatch.context() as scoped:
            scoped.setattr(WriteSQLiteEngine, "connect", no_writer)
            original = get_intent_response(reopened, "a" * 64, "b" * 64)
            assert get_intent_response(ReadOnlyWorkView(store.path), "a" * 64, "b" * 64) == original
        assert original["native_receipt"]["attempt_id"] == first["receipt"]["attempt_id"]
        assert original["visible_output"]["visible_output"]["content"] == first["content"]
        assert original["work_item_ids"] == [member["work_item_id"]]
        assert store.get_quick_scan_budget_status("research-test")["requests"] == 1
    assert len(sent) == 1


def test_native_paid_receipt_persists_opaque_endpoint_without_raw_url(tmp_path, transport):
    import json

    from src.utils.quick_scan_research_intent import endpoint_profile_id

    wire, sent = transport
    wire.payloads = [response()]
    current = client()
    current.base_url = "https://api.deepseek.com/chat/completions"
    profile = endpoint_profile_id(
        current.base_url,
        route_id="route-original",
        provider_config_ref="provider-config-original",
        provider=current.provider_name,
        model=current.model,
    )
    with budget(tmp_path) as (store, base_ctx):
        member = _members(store, count=1)[0]
        with pytest.raises(ValueError, match="native_endpoint_profile_binding_invalid"):
            build_intent_binding(
                store,
                "a" * 64,
                "f" * 64,
                [member["work_item_id"]],
                endpoint_profile_id=current.base_url,
            )
        ctx = dataclasses.replace(
            base_ctx,
            work=WorkBinding(store, member["work_item_id"], member["lease"]),
            research_intent=build_intent_binding(
                store,
                "a" * 64,
                "d" * 64,
                [member["work_item_id"]],
                endpoint_profile_id=profile,
            ),
        )
        session = ResearchChatSession(current, system_prefix="stable", tools=TOOLS)
        session.step(user_context="one", dispatch_context=ctx)
        original = get_intent_response(store, "a" * 64, "d" * 64)
        receipt = original["native_receipt"]
        assert receipt["endpoint_profile_id"] == profile
        assert receipt["research_intent_binding_sha256"]
        serialized = json.dumps(receipt, sort_keys=True)
        assert current.base_url not in serialized
        assert current.api_key not in serialized
        assert len(store.list_attempts(member["work_item_id"])) == 1
    assert len(sent) == 1


def test_rehashed_join_cannot_substitute_original_native_members(tmp_path, transport):
    import sqlite3

    from src.utils.quick_scan_research_intent import encode_intent, hash_intent

    transport[0].payloads = [response()]
    with budget(tmp_path) as (store, base_ctx):
        member = _members(store, count=1)[0]
        ctx = dataclasses.replace(
            base_ctx,
            work=WorkBinding(store, member["work_item_id"], member["lease"]),
            research_intent=build_intent_binding(
                store, "a" * 64, "b" * 64, [member["work_item_id"]]
            ),
        )
        ResearchChatSession(client(), system_prefix="stable", tools=TOOLS).step(
            user_context="one", dispatch_context=ctx
        )
        original = get_intent_response(store, "a" * 64, "b" * 64)
        forged = {
            key: original[key]
            for key in (
                "task_sha256",
                "intent_sha256",
                "native_attempt_id",
                "request_payload_sha256",
            )
        }
        forged["work_item_ids"] = ["WORK_foreign"]
        with sqlite3.connect(store.path) as connection:
            connection.execute("DROP TRIGGER quick_scan_research_intent_no_update")
            connection.execute(
                "UPDATE quick_scan_research_intent SET work_item_ids_json=?,binding_sha256=?",
                (encode_intent(forged["work_item_ids"]), hash_intent(forged)),
            )
        with pytest.raises(ValueError, match="original_members_mismatch"):
            get_intent_response(store, "a" * 64, "b" * 64)


def test_original_pack_response_native_intent_join_survives_reopen(pack, transport, monkeypatch):
    from src.providers import llm_research_client as module

    monkeypatch.setattr(module, "utc_now", lambda: "2027-01-15T08:00:00Z")
    store, members, _ = pack
    workids = [work_id for work_id, _lease in members]
    wire, sent = transport
    wire.payloads = [response(actual_model="mimo-v2.6-flash")]
    current = client()
    current.model = "mimo-v2.6-flash"
    current.provider_name = "mimo"
    current.base_url = "https://api.xiaomimimo.com/v1/chat/completions"
    ctx = _bindings(pack, research_intent=build_intent_binding(store, "a" * 64, "c" * 64, workids))
    first = ResearchChatSession(current, system_prefix="stable", tools=TOOLS).step(
        user_context="pack", dispatch_context=ctx
    )
    reopened = QuickScanWorkStore(store.path)

    def no_writer(_engine):
        pytest.fail("original question-pack replay must not open a writer")

    with monkeypatch.context() as scoped:
        scoped.setattr(WriteSQLiteEngine, "connect", no_writer)
        original = get_intent_response(reopened, "a" * 64, "c" * 64)
        assert get_intent_response(ReadOnlyWorkView(store.path), "a" * 64, "c" * 64) == original
    assert original["native_attempt_id"] == first["receipt"]["work_attempt_id"]
    assert sorted(original["work_item_ids"]) == sorted(workids)
    assert original["visible_output"]["provider_attempt_id"] == first["receipt"]["attempt_id"]
    assert len(sent) == 1


def test_unknown_native_intent_is_inspected_without_retry(tmp_path, transport):
    wire, sent = transport
    wire.payloads = [TimeoutError("post outcome unknown"), response()]
    with budget(tmp_path) as (store, base_ctx):
        member = _members(store, count=1)[0]
        ctx = dataclasses.replace(
            base_ctx,
            work=WorkBinding(store, member["work_item_id"], member["lease"]),
            research_intent=build_intent_binding(
                store, "a" * 64, "b" * 64, [member["work_item_id"]]
            ),
        )
        with pytest.raises(Exception):
            ResearchChatSession(client(), system_prefix="stable", tools=TOOLS).step(
                user_context="one", dispatch_context=ctx
            )
        original = get_intent_response(store, "a" * 64, "b" * 64)
        assert original is not None and original["visible_output"] is None
        with pytest.raises(ValueError, match="already_sent_inspect_original"):
            ResearchChatSession(client(), system_prefix="stable", tools=TOOLS).step(
                user_context="one", dispatch_context=ctx
            )
    assert len(sent) == 1


def test_foreign_intent_work_rejected_before_native_reservation(tmp_path, transport):
    with budget(tmp_path) as (store, base_ctx):
        member = _members(store, count=1)[0]
        ctx = dataclasses.replace(
            base_ctx,
            work=WorkBinding(store, member["work_item_id"], member["lease"]),
            research_intent=build_intent_binding(store, "a" * 64, "b" * 64, ["WORK_foreign"]),
        )
        with pytest.raises(ValueError, match="active_work_mismatch"):
            ResearchChatSession(client(), system_prefix="stable", tools=TOOLS).step(
                user_context="one", dispatch_context=ctx
            )
        assert store.get_quick_scan_budget_status("research-test")["requests"] == 0
    assert not transport[1]


def test_cold_v25_research_proof_preserves_old_paid_attempt(tmp_path, transport):
    import json
    import sqlite3
    import subprocess
    import sys
    from contextlib import closing

    wire, sent = transport
    wire.payloads = [response()]
    with budget(tmp_path) as (store, base_ctx):
        member = _members(store, count=1)[0]
        ctx = dataclasses.replace(
            base_ctx,
            work=WorkBinding(store, member["work_item_id"], member["lease"]),
            research_intent=build_intent_binding(
                store, "a" * 64, "b" * 64, [member["work_item_id"]]
            ),
        )
        first = ResearchChatSession(client(), system_prefix="stable", tools=TOOLS).step(
            user_context="one", dispatch_context=ctx
        )
    before_budget = store.get_quick_scan_budget_status("research-test")
    assert before_budget["requests"] == 1 and before_budget["spent_micros"] == 1000
    original = get_intent_response(store, "a" * 64, "b" * 64)
    with closing(sqlite3.connect(store.path)) as connection:
        # v25 predates the provided-context field and v27 recovery table.
        from tests.c06_legacy_fixture import remove_c06_additions

        remove_c06_additions(connection, after_version=25)
        connection.execute("PRAGMA user_version=25")
        connection.commit()
    baseline = store.path.read_bytes()

    program = """
import importlib.abc
import json
import socket
import sqlite3
import sys

class NoSender(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {
            'src.utils.quick_scan_research_intent',
            'src.utils.quick_scan_work_transport',
            'src.utils.quick_scan_work_store',
        } or fullname.startswith('src.providers'):
            raise AssertionError('original proof loaded sender: ' + fullname)

connect = sqlite3.connect
def read_only(database, *args, **kwargs):
    if database != ':memory:':
        assert kwargs.get('uri') and str(database).endswith('?mode=ro'), database
    return connect(database, *args, **kwargs)

def no_send(*args, **kwargs):
    raise AssertionError('original proof cannot dispatch or construct a writer')

sys.meta_path.insert(0, NoSender())
sqlite3.connect = read_only
socket.create_connection = no_send
from src.storage.sqlite_engine import WriteSQLiteEngine
WriteSQLiteEngine.__init__ = no_send

from src.storage.work_ledger_queries import ReadOnlyWorkView
view = ReadOnlyWorkView(sys.argv[1])
proof = view.research_intents().response('a' * 64, 'b' * 64)
print(json.dumps([proof, view.get_quick_scan_budget_status('research-test')]))
"""
    completed = subprocess.run(
        [sys.executable, "-B", "-c", program, str(store.path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, completed.stderr
    proof, budget_after = json.loads(completed.stdout)
    assert proof == original
    assert proof["native_receipt"]["attempt_id"] == first["receipt"]["attempt_id"]
    assert proof["work_item_ids"] == [member["work_item_id"]]
    assert budget_after == before_budget
    assert store.path.read_bytes() == baseline
    assert len(sent) == 1
