"""Standalone test directory and simplified CI/pre-commit hygiene contracts."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_canonical_collection_roots_cover_all_standalone_test_directories(pytestconfig):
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


def test_ci_workflow_is_single_pass_without_anti_trick_or_duplicate_static_checks():
    ci_text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_text)
    checks_job = ci["jobs"]["checks"]
    run_blocks = "\n".join(step.get("run", "") for step in checks_job["steps"])

    assert "ruff check" in run_blocks
    assert "mypy" in run_blocks
    assert "detect-secrets==1.5.0" in run_blocks
    assert "detect_secrets" in run_blocks
    assert "git', 'ls-files', '-z']" in run_blocks
    assert "pytest" in run_blocks
    assert "tools.anti_trick_gate_spec" not in ci_text
    assert "ci-contract" not in ci_text
    assert "stockqa_release_tests" not in ci_text
    assert "checks.py --static-only" not in run_blocks
    assert "verify-manifest" not in ci_text


def test_pre_commit_keeps_detect_secrets_and_fast_ruff_without_duplicate_hooks():
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    hook_ids = [
        hook["id"]
        for repo in config["repos"]
        for hook in repo.get("hooks", [])
    ]
    assert "detect-secrets" in hook_ids
    assert "ruff" in hook_ids
    for removed in ("black", "isort", "mypy"):
        assert removed not in hook_ids
