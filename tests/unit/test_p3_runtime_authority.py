"""Ownership regressions for the live company runtime and refresh capabilities."""

import gc
import sys
import weakref

import pytest

from src.utils.quick_scan_company_api import create_company_research_runtime
from src.utils.quick_scan_owner_refresh_api import adapt_owner_refresh
from src.utils.quick_scan_owner_research import OwnerResearchServices
from tests.unit import company_agent_public_fake
from tests.unit.test_llm_research_client import client
from tests.unit.test_quick_scan_owner_refresh_port import _approved_owner


class CallbackOwnerServices(OwnerResearchServices):
    """A native owner's minimal contract. The provider is constructed but unused."""

    def __init__(self):
        self.task_contract = {"contract_sha256": "a" * 64, "owner_binding": {"id": "owner-1"}}
        self.client = client()
        self.native_search = False

    def bind_task_owner_binding(self, binding):
        assert binding == self.task_contract["owner_binding"]

    def client_for(self, envelope):
        assert envelope == {"job": "native"}
        return self.client


@pytest.fixture(autouse=True)
def public_company_api(monkeypatch):
    monkeypatch.setitem(sys.modules, "iqs_company_agent_lab.api", company_agent_public_fake)


def test_company_runtime_releases_a_native_service_and_its_callback_cycle():
    def issue_runtime():
        service = CallbackOwnerServices()
        runtime = create_company_research_runtime(service, task_contract=service.task_contract)
        # An owner callback can capture the public capability. The owner and
        # callback are both unreachable when the consuming run ends.
        service.feedback_callback = runtime.describe
        assert runtime.describe()["task_contract_sha256"] == "a" * 64
        return weakref.ref(service), weakref.ref(runtime)

    service, runtime = issue_runtime()
    gc.collect()
    assert service() is None
    assert runtime() is None


def test_refresh_port_and_native_session_cycle_can_be_collected():
    def issue_refresh_port():
        owner = _approved_owner(object())
        port = adapt_owner_refresh(owner)
        owner.feedback_callback = port.runtime_projection
        assert port.runtime_projection().requested_question_ids == ("Q1",)
        return weakref.ref(owner), weakref.ref(port)

    owner, port = issue_refresh_port()
    gc.collect()
    assert owner() is None
    assert port() is None


def test_research_session_capability_has_one_owner_and_expires_on_close():
    first = create_company_research_runtime(CallbackOwnerServices())
    foreign = create_company_research_runtime(CallbackOwnerServices())
    handle = first.create_session(
        {"job": "native"},
        dict(
            system_prefix="fixture",
            tools=[],
            max_output_tokens=1024,
            session_input_tokens=4096,
            session_output_tokens=4096,
            wall_seconds=10,
            response_channel="final_json",
        ),
    )
    with pytest.raises(ValueError, match="runtime_session_handle_owner_mismatch"):
        foreign.step_session(handle, {})
    # Closing through a foreign runtime must leave the real owner's handle active.
    foreign.close_session(handle)
    with pytest.raises(ValueError, match="runtime_session_step_request_invalid"):
        first.step_session(handle, {"unknown": True})
    first.close_session(handle)
    first.close_session(handle)
    with pytest.raises(RuntimeError, match="company runtime session is unavailable"):
        first.step_session(handle, {})


def test_private_refresh_handle_type_cannot_authorize_a_foreign_owner():
    handle_type = type(adapt_owner_refresh(_approved_owner(object())))
    with pytest.raises((ValueError, TypeError)):
        handle_type(object())


def test_research_runtime_rejects_an_unissued_handle_subtype():
    runtime = create_company_research_runtime(CallbackOwnerServices())
    handle = runtime.create_session(
        {"job": "native"},
        dict(
            system_prefix="fixture",
            tools=[],
            max_output_tokens=1024,
            session_input_tokens=4096,
            session_output_tokens=4096,
            wall_seconds=10,
            response_channel="final_json",
        ),
    )
    issued_type = type(handle)

    class ForgedHandle(issued_type):
        def session_for(self, token):
            pytest.fail("unissued handle must not see the native runtime token")

    with pytest.raises(RuntimeError, match="company runtime session is unavailable"):
        runtime.step_session(object.__new__(ForgedHandle), {})
