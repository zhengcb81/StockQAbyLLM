"""Scan the published owner source and keep the standalone inventory and v2 contracts intact."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "tests/contract"

MACHINE_ENTRIES = (
    "src/cli/entrypoints.py",
    "src/utils/quick_scan_continuation_bank_cli.py",
    "src/utils/quick_scan_delivery_control_cli.py",
    "src/utils/quick_scan_delivery_scope_cli.py",
    "src/utils/quick_scan_execution_inspect_cli.py",
    "src/utils/quick_scan_feedback_owner.py",
    "src/utils/quick_scan_ledger_doctor.py",
    "src/utils/quick_scan_model_policy_cli.py",
    "src/utils/quick_scan_refresh_admission_cli.py",
    "src/utils/quick_scan_refresh_inspect_cli.py",
    "src/utils/quick_scan_work_decision_apply_cli.py",
    "src/utils/quick_scan_work_decision_inspect_cli.py",
)
LOG_SINKS = (
    "warn_feedback_unavailable",
    "log_caught_failure",
    "record_execution_failure",
)
BOOTSTRAP_FNS = (
    "cli_bootstrap",
    "run_public_command",
    "observed_command",
)


def test_anti_trick_gate_spec_manifest_is_valid_v2():
    from tools.anti_trick_gate_spec.evidence import verify_manifest

    errors = verify_manifest(ROOT / "tools/anti_trick_gate_spec", expected_version="2.0.0")
    assert not errors, errors


@pytest.mark.skipif(sys.version_info < (3, 11), reason="S6 source scanner requires Python 3.11")
def test_runtime_scan_has_no_new_slack_or_zero_rule_violations():
    from tools.anti_trick_gate_spec.evidence import (
        baseline,
        changed_inventory,
        compare,
        cycle_metrics_mismatch,
        renamed_waivers,
        slack,
        stale_sources,
        unregistered_sources,
        zero_rule_violations,
    )
    from tools.anti_trick_gate_spec.static_scan import scan

    result = scan(
        ROOT,
        ("src", "main.py", "main_with_llm.py", "scripts"),
        ("src/storage", "src/utils/quick_scan_work_store.py"),
        MACHINE_ENTRIES,
        ("src/utils/logger.py:_FAILURE_CONTEXT",),
        pyproject=ROOT / "pyproject.toml",
        log_sinks=LOG_SINKS,
        bootstrap_fns=BOOTSTRAP_FNS,
        root_logger=("src",),
        enforce_entrypoints=True,
        ruleset="2",
    )
    previous = json.loads((CONTRACT / "ratchet_baseline.json").read_bytes())
    assert previous["schema"] == "s6-static-baseline/2"
    assert result.internal_import_edges > 0
    assert result.cycle_metrics == {
        "scc_count": 0,
        "cycle_node_count": 0,
        "cycle_edge_count": 0,
    }
    current = {
        **baseline(result.findings, cycle_metrics=result.cycle_metrics),
        "constant_shapes": result.constant_shapes,
    }
    assert not changed_inventory(result, previous, ROOT)
    assert not unregistered_sources(result, previous)
    assert not stale_sources(result, previous)
    assert not compare(current, previous)
    assert not slack(current, previous)
    assert not renamed_waivers(current, previous)
    assert cycle_metrics_mismatch(current, previous) is None
    assert not zero_rule_violations(result.findings, ("AT-11", "AT-13", "AT-14"))


def test_ci_contract_passes_v2_static_and_compliance_gates():
    from tools.anti_trick_gate_spec.ci_contract import check_ci_contract

    config = json.loads((ROOT / "ci_contract.json").read_bytes())
    report = check_ci_contract(ROOT, config)
    assert report["valid"] is True, report["errors"]


def test_canonical_collection_roots_cover_all_standalone_test_directories(pytestconfig):
    from tools.anti_trick_gate_spec.evidence import repo_coverage_findings

    tests_root = ROOT / "tests"
    external = {"live", "composition"}
    all_roots = {
        path.relative_to(ROOT).as_posix()
        for path in tests_root.iterdir()
        if path.is_dir() and path.name not in external and any(path.rglob("test_*.py"))
    }
    assert all_roots == set(pytestconfig.getini("testpaths"))
    assert not tuple(
        tests_root.glob("test_*.py")
    ), "root-level tests must use an owned test directory"
    policy_doc = json.loads((CONTRACT / "test_policy.json").read_bytes())
    assert policy_doc["schema"] == "s6-test-policy/2"
    assert set(policy_doc["required_platforms"]) == {"linux", "windows"}
    assert set(policy_doc["platforms"]) == {"linux", "windows"}
    for entry in policy_doc["platforms"].values():
        assert set(entry["roots"]) == all_roots
        assert "not live" in entry["markexpr"]
        assert "not owner_composition" in entry["markexpr"]
        assert entry["max_runtime_skips"] == 0
    assert repo_coverage_findings(ROOT, policy_doc) == ()
