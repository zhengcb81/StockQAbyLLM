"""SQA-G13 locale slice: frozen plans carry RFC 5646 labels end to end.

The plan boundary validates language, script, region and variant subtags
once; Brave and the no-region adapters express them per their own vendor
fields. Baseline RED evidence (4b53ea2f): ``en-US``/``zh-CN`` passed while
``en``, ``zh-Hant-TW``, ``es-419`` and ``de-CH-1901`` all raised
``ValueError("invalid external plan locale")`` before any vendor request.
"""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.config.quick_scan_external_values import validate_external_plan
from src.config.quick_scan_search_policy import (
    SearchPolicyRejected,
    execution_query_plans,
    load_search_policy,
)
from src.core.quick_scan_locale_values import EXTERNAL_LOCALE_SCHEMA_PATTERN
from src.utils.quick_scan_work_store import SendPermit
from src.utils.quick_scan_work_transport import (
    QuickScanBudgetBinding,
    QuickScanSendAttempt,
)
from tests.unit.test_external_search_provider import ENDPOINTS, _provider, _response
from tests.unit.test_quick_scan_external_context import (
    _execution_policy_document,
    _journal,
    _journal_budget,
    _journal_plan,
)

# One no-region, one script, one numeric region and one variant label. The
# structure follows RFC 5646 section 2; no company/market whitelist.
LONG_LANGUAGE_TAG = "en-Latn-GB-u-ca-gregory-co-phonebk-x-priv1234-pref1234"
RELAXED_LOCALES = (
    "en",
    "zh-Hant-TW",
    "es-419",
    "de-CH-1901",
    "EN-us",
    "zh-hAnt-tw",
    "zh-yue-Hant-HK",
    "en-GB-oed",
    "x-research",
    LONG_LANGUAGE_TAG,
)
ILL_FORMED_LOCALES = (
    "",
    "en_us",
    "e-US",
    "en-US-",
    "-US",
    "es-419-US",
    "x",
    "en-u",
    "en-x",
    "en-US\r",
    "en-US\n",
    "en-US\x00",
    "en-US\x1f",
    " en-US",
    "en-US ",
)


def _plan_with_locale(locale):
    plan = _journal_plan()
    plan["locale"] = locale
    return plan


@pytest.mark.parametrize("version", [1, 2, 3])
def test_schema_artifact_uses_same_locale_grammar_as_the_plan(version):
    root = Path(__file__).resolve().parents[2] / "src" / "config"
    schema_file = root / f"quick_scan_search_policy_v1_{version}.schema.json"
    document = json.loads(schema_file.read_text(encoding="utf-8"))
    locale = document["properties"]["execution_plan"]["properties"]["locale"]
    assert locale == {"type": "string", "pattern": EXTERNAL_LOCALE_SCHEMA_PATTERN}


def test_plan_boundary_preserves_existing_region_labels():
    for locale in ("en-US", "zh-CN"):
        assert validate_external_plan(_plan_with_locale(locale))["locale"] == locale


def test_plan_boundary_accepts_script_numeric_region_and_variant_labels():
    for locale in RELAXED_LOCALES:
        assert validate_external_plan(_plan_with_locale(locale))["locale"] == locale


@pytest.mark.parametrize("locale", [*ILL_FORMED_LOCALES, None, 42, ["en-US"]])
def test_plan_boundary_refuses_ill_formed_or_control_labels(locale):
    with pytest.raises(ValueError, match="invalid external plan locale"):
        validate_external_plan(_plan_with_locale(locale))


def _policy_document_with_locale(locale, *, version="1.1.0"):
    document = _execution_policy_document()
    document["execution_plan"]["locale"] = locale
    if version in ("1.2.0", "1.3.0"):
        document["schema_version"] = version
        for query in document["execution_plan"]["queries"]:
            query.update(operation="search", source_operation_id=None, source_receipt_sha256=None)
    if version == "1.3.0":
        route = document["external_routes"][0]
        route.update(
            kind="zai_mcp_streamable", endpoint="https://api.z.ai/api/mcp/web_search_prime/mcp"
        )
        route["pricing"].update(unit_cost_micros=None, per_request_cap_micros=3_000_000)
        route["metering"].update(
            charge_policy="prepaid_quota", usage_unit="glm_coding_plan_credits"
        )
        route["prepaid_quota"] = dict(
            schema="stockqa.prepaid_search_quota/1.0.0",
            enabled=True,
            unit="glm_coding_plan_credits",
            account_group="synthetic_glm_account",
            max_quota_micros=2_400_000,
            search_quota_micros=1_200_000,
            source_ref="synthetic-quota-source/1",
            entitlement_ref="synthetic-test-entitlement-not-real",
            control_accounting="protocol_category_no_tool_invocation",
            unknown_usage_action="retain_reservation_and_pause",
        )
    return document


@pytest.mark.parametrize("version", ["1.1.0", "1.2.0", "1.3.0"])
@pytest.mark.parametrize("locale", RELAXED_LOCALES)
def test_all_three_policy_versions_admit_script_numeric_and_variant_labels(
    tmp_path, monkeypatch, version, locale
):
    monkeypatch.setenv("BRAVE_API_KEY", "synthetic-test-only")
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps(_policy_document_with_locale(locale, version=version)), encoding="utf-8"
    )
    policy = load_search_policy(path)
    plans = execution_query_plans(policy)
    assert plans and all(plan["locale"] == locale for plan in plans)


@pytest.mark.parametrize("locale", ["x", "en-u", "en-US-", "en-US\r", "en-US\n"])
def test_policy_versions_refuse_ill_formed_locale(tmp_path, monkeypatch, locale):
    monkeypatch.setenv("BRAVE_API_KEY", "synthetic-test-only")
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(_policy_document_with_locale(locale)), encoding="utf-8")
    with pytest.raises(SearchPolicyRejected):
        load_search_policy(path)


def _stub_session(monkeypatch, body):
    session = Mock()
    session.request.return_value = _response(body)
    monkeypatch.setattr(
        "src.utils.http_client.http_client_manager.get_metered_sync_session",
        lambda: session,
        raising=False,
    )
    return session


def _locale_permit(tmp_path, provider, *, locale):
    journal_dir = tmp_path / locale
    journal_dir.mkdir(exist_ok=True)
    store, item, lease, _ = _journal(journal_dir)
    budget = _journal_budget()
    budget["routes"][0]["provider_config_ref"] = provider.route["kind"]
    plan = _journal_plan()
    plan.update(query="Fixture", top_k=2, locale=locale)
    operation = store.begin_external_search(
        item["work_item_id"],
        lease,
        policy=budget,
        plan=plan,
        route_id=provider.route["route_id"],
        provider=provider.route["kind"],
        quota_group="search",
        adapter_version="stockqa.external_retrieval/1.0.0",
        search_policy_sha256=provider.policy_sha256,
        endpoint=provider.route["endpoint"],
    )
    permit = QuickScanSendAttempt(
        None,
        operation["budget_attempt_id"],
        SendPermit(operation["budget_attempt_id"], operation["created_at"], 0),
        budget_binding=QuickScanBudgetBinding(store, budget),
        budget_attempt_id=operation["budget_attempt_id"],
    )
    permit.external_operation_id = operation["operation_id"]
    return permit, store


def test_brave_request_keeps_established_en_us_and_zh_cn_wire_semantics(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch, "brave")
    for locale, expected in (
        ("en-US", {"q": "Fixture", "count": 2, "country": "US", "search_lang": "en"}),
        ("zh-CN", {"q": "Fixture", "count": 2, "country": "CN", "search_lang": "zh-hans"}),
    ):
        permit, store = _locale_permit(tmp_path, provider, locale=locale)
        session = _stub_session(monkeypatch, b'{"web":{"results":[]}}')
        receipt = provider.fetch(permit, query="Fixture", top_k=2, locale=locale)
        assert receipt["parse_status"] == "empty"
        assert session_params(session) == expected
        assert store.get_external_search(permit.external_operation_id)["plan"]["locale"] == locale


def test_brave_request_unrepresentable_language_is_diagnosed_without_new_gate(
    tmp_path, monkeypatch, caplog
):
    provider = _provider(tmp_path, monkeypatch, "brave")
    permit, store = _locale_permit(tmp_path, provider, locale="ga-IE")
    session = _stub_session(monkeypatch, b'{"web":{"results":[]}}')
    receipt = provider.fetch(permit, query="Fixture", top_k=2, locale="ga-IE")
    assert receipt["parse_status"] == "empty"
    assert session_params(session) == {"q": "Fixture", "count": 2, "country": "ALL"}
    assert "search language not supported by Brave" in caplog.text
    assert store.get_external_search(permit.external_operation_id)["plan"]["locale"] == "ga-IE"


def session_params(session):
    assert session.request.call_count == 1
    return session.request.call_args.kwargs["params"]


def test_brave_request_maps_script_numeric_and_variant_labels(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch, "brave")
    expected_params = {
        "zh-Hant-TW": {"q": "Fixture", "count": 2, "country": "TW", "search_lang": "zh-hant"},
        "es-419": {"q": "Fixture", "count": 2, "country": "ALL", "search_lang": "es"},
        "de-CH-1901": {"q": "Fixture", "count": 2, "country": "CH", "search_lang": "de"},
        "en": {"q": "Fixture", "count": 2, "country": "ALL", "search_lang": "en"},
    }
    expected_params.update(
        {
            "FR-Latn-sn": {"q": "Fixture", "count": 2, "country": "ALL", "search_lang": "fr"},
            "pt-PT": {"q": "Fixture", "count": 2, "country": "PT", "search_lang": "pt-pt"},
            "sr-Cyrl-RS": {"q": "Fixture", "count": 2, "country": "ALL", "search_lang": "sr"},
            LONG_LANGUAGE_TAG: {
                "q": "Fixture",
                "count": 2,
                "country": "GB",
                "search_lang": "en-gb",
            },
        }
    )
    for locale, expected in expected_params.items():
        permit, store = _locale_permit(tmp_path, provider, locale=locale)
        session = _stub_session(monkeypatch, b'{"web":{"results":[]}}')
        receipt = provider.fetch(permit, query="Fixture", top_k=2, locale=locale)
        assert receipt["parse_status"] == "empty"
        assert session_params(session) == expected
        saved = store.get_external_search(permit.external_operation_id)
        assert saved["plan"]["locale"] == locale


def test_provider_without_region_params_carries_script_and_numeric_labels(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch, "tavily")
    expected_body = {
        "query": "Fixture",
        "max_results": 2,
        "search_depth": "basic",
        "include_answer": False,
        "include_raw_content": False,
        "include_images": False,
        "include_published_date": True,
        "include_usage": True,
        "auto_parameters": False,
    }
    for locale in ("zh-Hant-TW", "es-419"):
        permit, store = _locale_permit(tmp_path, provider, locale=locale)
        session = _stub_session(monkeypatch, b'{"results":[]}')
        receipt = provider.fetch(permit, query="Fixture", top_k=2, locale=locale)
        assert receipt["parse_status"] == "empty"
        assert session.request.call_count == 1
        assert session.request.call_args.kwargs["json"] == expected_body
        assert "params" not in session.request.call_args.kwargs
        saved = store.get_external_search(permit.external_operation_id)
        assert saved["plan"]["locale"] == locale


def test_execution_policy_plan_reaches_brave_with_script_locale(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "synthetic-test-only")
    path = tmp_path / "execution-policy.json"
    path.write_text(json.dumps(_policy_document_with_locale("zh-Hant-TW")), encoding="utf-8")
    policy = load_search_policy(path)

    from src.providers.external_search_provider import ExternalSearchProvider
    from src.utils.quick_scan_external_context import (
        build_shared_external_budget_policy,
    )
    from tests.unit.test_quick_scan_budget import _policy as model_policy

    provider = ExternalSearchProvider(policy, "brave-primary")
    plan = execution_query_plans(policy)[0]
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir()
    store, item, lease, _ = _journal(journal_dir)
    budget = build_shared_external_budget_policy(model_policy(), policy)
    operation = store.begin_external_search(
        item["work_item_id"],
        lease,
        policy=budget,
        plan=plan,
        route_id="brave-primary",
        provider="brave",
        quota_group="search-brave",
        adapter_version="stockqa.external_retrieval/1.0.0",
        search_policy_sha256=policy.policy_sha256,
        endpoint=policy.routes[0]["endpoint"],
    )
    permit = QuickScanSendAttempt(
        None,
        operation["budget_attempt_id"],
        SendPermit(operation["budget_attempt_id"], operation["created_at"], 0),
        budget_binding=QuickScanBudgetBinding(store, budget),
        budget_attempt_id=operation["budget_attempt_id"],
    )
    permit.external_operation_id = operation["operation_id"]
    session = _stub_session(monkeypatch, b'{"web":{"results":[]}}')
    receipt = provider.fetch(
        permit, query=plan["query"], top_k=plan["top_k"], locale=plan["locale"]
    )
    assert receipt["parse_status"] == "empty"
    assert session_params(session) == {
        "q": plan["query"],
        "count": plan["top_k"],
        "country": "TW",
        "search_lang": "zh-hant",
    }
    saved = store.get_external_search(permit.external_operation_id)
    assert saved["plan"]["locale"] == "zh-Hant-TW"


@pytest.mark.parametrize("locale", ["", "en-US\r", "en-US\n", "en-US\x00", "en-US\x1f", None])
def test_ill_formed_or_empty_locale_never_reaches_transport(tmp_path, monkeypatch, locale):
    provider = _provider(tmp_path, monkeypatch, "brave")
    permit, store = _locale_permit(tmp_path, provider, locale="en-US")
    session = _stub_session(monkeypatch, b'{"web":{"results":[]}}')
    with pytest.raises(ValueError, match="external locale is invalid"):
        provider.fetch(permit, query="Fixture", top_k=2, locale=locale)
    session.request.assert_not_called()
    assert store.get_external_search(permit.external_operation_id)["dispatch"] is None


def test_frozen_intent_locale_cannot_be_swapped_on_a_registered_operation(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch, "brave")
    en_permit, en_store = _locale_permit(tmp_path, provider, locale="en-US")
    session = _stub_session(monkeypatch, b'{"web":{"results":[]}}')
    with pytest.raises(ValueError, match="frozen intent"):
        provider.fetch(en_permit, query="Fixture", top_k=2, locale="zh-CN")
    script_permit, script_store = _locale_permit(tmp_path, provider, locale="zh-Hant-TW")
    with pytest.raises(ValueError, match="frozen intent"):
        provider.fetch(script_permit, query="Fixture", top_k=2, locale="zh-TW")
    assert session.request.call_count == 0
    assert en_store.get_external_search(en_permit.external_operation_id)["dispatch"] is None
    assert script_store.get_external_search(script_permit.external_operation_id)["dispatch"] is None
