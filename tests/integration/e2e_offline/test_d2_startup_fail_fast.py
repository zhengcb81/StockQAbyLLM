"""D2: startup and bad-configuration fail-fast before the first paid request.

Each test pins one refusal boundary of the shipped command: an input that cannot
be read, or a bootstrap value that cannot be parsed, must stop the run before
the loopback provider records an HTTP request, so a misconfigured deployment
never pays for a model call. The refused run still publishes a redacted failure
diagnostic into the rotating log, and it never creates anything under the real
user profile.

Two measured facts about the numeric ``STOCKQA_*`` variables are recorded here
as they actually behave. ``STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS`` is consumed at
publication time and ``STOCKQA_EXTERNAL_SEARCH_TIMEOUT`` at external-search send
time, so neither is a CLI-bootstrap gate: a hostile value cannot stop dispatch
on this path. Their gate is the strict parser, so the parser is asserted
directly while a live provider stays at zero requests.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src.config.settings import (
    resolve_atomic_replace_max_attempts_from_env,
    resolve_external_search_timeout_from_env,
    resolve_fallback_log_dir_from_env,
    resolve_log_dir_from_env,
)
from tests.integration.e2e_offline.harness import (
    QUESTIONS,
    ChildWorkspace,
    assert_no_secret_leak,
    default_responder,
    read_log_text,
    serving,
)

pytestmark = pytest.mark.e2e_offline

PROVIDER_KEY = "offline-e2e-fixture-key"
BACKUP_KEY = "offline-e2e-backup-key"


def _question_ids() -> list[str]:
    return [item["question_id"] for item in QUESTIONS]


def _budget_rows(database: Path) -> list[tuple]:
    """Every booked budget attempt row, whatever its state."""
    with sqlite3.connect(database) as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT status, in_flight FROM quick_scan_budget_attempt ORDER BY created_at"
            )
        ]


def _log_text(root: Path) -> str:
    """Read the rotating log segments the CLI wrote into ``root/logs``."""
    directory = root / "logs"
    if not directory.is_dir():
        return ""
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(directory.glob("stock_qa_*"))
        if path.is_file() and path.suffix != ".lock"
    )


def _assert_refusal_is_isolated(workspace: ChildWorkspace, combined: str) -> None:
    """Assert a refused run created nothing under the real user profile.

    The guard denies every write outside the isolated run root, so a profile
    write would either surface as a denial in the diagnostics or, if it
    succeeded, as a recorded home path that no longer exists on disk.
    """
    assert (workspace.root / "guard" / "sitecustomize.py").is_file(), "the guard is not installed"
    created = [
        row["path"] for row in workspace.real_home_accesses if not Path(row["path"]).exists()
    ]
    assert created == [], "the child created a path under the real user profile"
    assert "outside the E2E run root" not in combined
    assert workspace.network_attempts == []
    assert workspace.child_spawns == []


def test_missing_questions_config_refuses_before_any_provider_request(tmp_path):
    """A deleted ``questions.json`` stops the run with the provider untouched."""
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        (workspace.root / "questions.json").unlink()
        workspace.install_guard(allow_port=endpoint.port, real_home=Path.home())

        result = workspace.run(env=workspace.env(STOCKQA_LOG_DIR=str(workspace.root / "logs")))

        assert result.returncode != 0, result.stdout[-3000:] + result.stderr[-3000:]
        assert endpoint.request_count == 0, "a missing question config must never be paid for"
        assert endpoint.requests == []
        assert not workspace.output_path.exists()
        assert not workspace.database.exists()

        log_text = _log_text(workspace.root)
        assert log_text != "", "the refused run must leave a rotating log behind"
        assert "ProjectFileNotFoundError" in log_text
        assert all(path.is_relative_to(workspace.root) for path in workspace.logs)

        combined = result.stdout + result.stderr + read_log_text(workspace.root)
        assert "ProjectFileNotFoundError" in result.stderr
        assert_no_secret_leak(combined, [PROVIDER_KEY, BACKUP_KEY])
        _assert_refusal_is_isolated(workspace, combined)


def test_bad_questions_json_refuses_before_any_provider_request(tmp_path):
    """A truncated ``questions.json`` is a decode failure, not a dispatch."""
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.write_text("questions.json", "{")
        workspace.install_guard(allow_port=endpoint.port, real_home=Path.home())

        result = workspace.run(env=workspace.env(STOCKQA_LOG_DIR=str(workspace.root / "logs")))

        assert result.returncode != 0, result.stdout[-3000:] + result.stderr[-3000:]
        assert endpoint.request_count == 0
        assert not workspace.output_path.exists()
        assert not workspace.database.exists()
        assert "JSONDecodeError" in result.stderr

        log_text = _log_text(workspace.root)
        assert "JSONDecodeError" in log_text
        assert '"frames"' in log_text, "the log must carry a stack tail"
        assert "execution_cause" in log_text
        combined = result.stdout + result.stderr + read_log_text(workspace.root)
        assert_no_secret_leak(combined, [PROVIDER_KEY, BACKUP_KEY])
        _assert_refusal_is_isolated(workspace, combined)


def test_bad_llm_config_json_never_dispatches_and_books_no_budget(tmp_path):
    """A truncated ``llm_apis.json`` refuses every question without a request."""
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.write_text("llm_apis.json", '{"providers": {"primary": ')
        workspace.install_guard(allow_port=endpoint.port, real_home=Path.home())

        result = workspace.run(env=workspace.env(STOCKQA_LOG_DIR=str(workspace.root / "logs")))

        assert result.returncode != 0, result.stdout[-3000:] + result.stderr[-3000:]
        assert endpoint.request_count == 0, "a bad provider config must never be paid for"
        assert not workspace.database.exists() or _budget_rows(workspace.database) == []
        if workspace.output_path.exists():
            document = json.loads(workspace.output_path.read_text(encoding="utf-8"))
            assert set(document["answers"]) == set(_question_ids())
            for answer in document["answers"].values():
                assert answer["status"] != "scored"
                assert answer["score"] is None
                assert answer["check_level"] == "unverified_model_output"

        log_text = _log_text(workspace.root)
        assert '"frames"' in log_text, "the log must carry a stack tail"
        combined = result.stdout + result.stderr + read_log_text(workspace.root)
        assert_no_secret_leak(combined, [PROVIDER_KEY, BACKUP_KEY])
        _assert_refusal_is_isolated(workspace, combined)


def test_broken_primary_log_dir_fails_over_and_still_records_the_stack_tail(tmp_path):
    """A primary log path that is a regular file fails over to the fallback dir."""
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.write_text("broken-log-target", "plain file\n")
        (workspace.root / "questions.json").unlink()
        workspace.install_guard(allow_port=endpoint.port, real_home=Path.home())

        result = workspace.run(
            env=workspace.env(
                STOCKQA_LOG_DIR=str(workspace.root / "broken-log-target"),
                STOCKQA_FALLBACK_LOG_DIR=str(workspace.root / "logs"),
            )
        )

        assert result.returncode != 0, result.stdout[-3000:] + result.stderr[-3000:]
        assert endpoint.request_count == 0
        broken = workspace.root / "broken-log-target"
        assert broken.is_file(), "a refused run must not turn the bad path into a directory"
        assert broken.read_text(encoding="utf-8") == "plain file\n"

        log_text = _log_text(workspace.root)
        assert "ProjectFileNotFoundError" in log_text
        assert "execution_cause" in log_text
        assert '"frames"' in log_text
        assert_no_secret_leak(log_text, [PROVIDER_KEY, BACKUP_KEY])
        combined = result.stdout + result.stderr + read_log_text(workspace.root)
        _assert_refusal_is_isolated(workspace, combined)


def test_broken_log_dir_cannot_mask_the_refusal(tmp_path):
    """Without a fallback dir the refusal still exits non-zero and stays unpaid."""
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.write_text("broken-log-target", "plain file\n")
        (workspace.root / "questions.json").unlink()
        workspace.install_guard(allow_port=endpoint.port, real_home=Path.home())

        result = workspace.run(
            env=workspace.env(STOCKQA_LOG_DIR=str(workspace.root / "broken-log-target"))
        )

        assert result.returncode != 0, result.stdout[-3000:] + result.stderr[-3000:]
        assert endpoint.request_count == 0
        assert "ProjectFileNotFoundError" in result.stderr
        assert workspace.logs == [], "no log file may be written below the broken target"
        assert (workspace.root / "broken-log-target").is_file()
        assert not workspace.output_path.exists()
        assert not workspace.database.exists()
        combined = result.stdout + result.stderr + read_log_text(workspace.root)
        assert_no_secret_leak(combined, [PROVIDER_KEY, BACKUP_KEY])
        _assert_refusal_is_isolated(workspace, combined)


def test_invalid_log_dir_env_is_rejected_by_the_strict_parser(tmp_path):
    """Blank and control-character log paths are refused before any filesystem use."""
    default_dir = resolve_log_dir_from_env({})
    with serving(default_responder) as endpoint:
        for hostile in ("   ", "\t", "bad\x01path"):
            with pytest.raises(ValueError, match="must be a non-blank path"):
                resolve_log_dir_from_env({"STOCKQA_LOG_DIR": hostile})
            with pytest.raises(ValueError, match="STOCKQA_FALLBACK_LOG_DIR"):
                resolve_fallback_log_dir_from_env({"STOCKQA_FALLBACK_LOG_DIR": hostile})

        assert resolve_log_dir_from_env({"STOCKQA_LOG_DIR": ""}) == default_dir
        assert resolve_fallback_log_dir_from_env({"STOCKQA_FALLBACK_LOG_DIR": ""}) is None
        assert resolve_fallback_log_dir_from_env({}) is None

        target = tmp_path / "custom-logs"
        assert resolve_log_dir_from_env({"STOCKQA_LOG_DIR": str(target)}) == target
        assert not target.exists(), "resolving a log path must not create the directory"
        assert endpoint.request_count == 0
        assert endpoint.requests == []


def test_invalid_atomic_replace_attempts_is_rejected_by_the_strict_parser():
    """An unusable retry count is refused by the parser, not silently coerced."""
    default_attempts = resolve_atomic_replace_max_attempts_from_env({})
    assert isinstance(default_attempts, int) and default_attempts >= 1
    with serving(default_responder) as endpoint:
        for hostile in ("   ", "0", "-1", "abc", "10**400", "1e400", "nan", "inf"):
            with pytest.raises(ValueError, match="STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS"):
                resolve_atomic_replace_max_attempts_from_env(
                    {"STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS": hostile}
                )

        with pytest.raises(ValueError, match="ASCII integer string"):
            resolve_atomic_replace_max_attempts_from_env(
                {"STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS": "10**400"}
            )
        assert (
            resolve_atomic_replace_max_attempts_from_env(
                {"STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS": ""}
            )
            == default_attempts
        )
        assert (
            resolve_atomic_replace_max_attempts_from_env(
                {"STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS": "3"}
            )
            == 3
        )
        assert endpoint.request_count == 0


def test_invalid_external_search_timeout_is_rejected_by_the_strict_parser():
    """Zero, non-finite and huge-magnitude timeouts never reach a request."""
    default_timeout = resolve_external_search_timeout_from_env({})
    assert default_timeout > 0.0
    with serving(default_responder) as endpoint:
        for hostile in ("   ", "0", "-1", "abc", "10**400", "1e400", "nan", "inf"):
            with pytest.raises(ValueError, match="STOCKQA_EXTERNAL_SEARCH_TIMEOUT"):
                resolve_external_search_timeout_from_env(
                    {"STOCKQA_EXTERNAL_SEARCH_TIMEOUT": hostile}
                )

        with pytest.raises(ValueError, match="must be finite"):
            resolve_external_search_timeout_from_env({"STOCKQA_EXTERNAL_SEARCH_TIMEOUT": "1e400"})
        unset = resolve_external_search_timeout_from_env({"STOCKQA_EXTERNAL_SEARCH_TIMEOUT": ""})
        assert unset == default_timeout
        explicit = resolve_external_search_timeout_from_env(
            {"STOCKQA_EXTERNAL_SEARCH_TIMEOUT": "2"}
        )
        assert explicit == 2.0
        assert endpoint.request_count == 0
