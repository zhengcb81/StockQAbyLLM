"""Native StockQA entry, log and recovery acceptance for S6 Phase 2."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OWNER = ["-m", "src.utils.quick_scan_feedback_owner"]
SECONDARY = (
    "continuation_bank",
    "delivery_control",
    "delivery_scope",
    "execution_inspect",
    "model_policy",
    "refresh_admission",
    "refresh_inspect",
    "work_decision_apply",
    "work_decision_inspect",
)
ENTRYPOINTS = (
    (str(ROOT / "main.py"),),
    (str(ROOT / "main_with_llm.py"),),
    ("-m", "src.runners.basic_runner"),
    ("-m", "src.runners.llm_runner"),
    *(("-m", "src.utils.quick_scan_" + name + "_cli") for name in SECONDARY),
)


def invoke(root, command, *, body=None, reference=None, projection=None):
    scope = set(
        "PATH PATHEXT SYSTEMROOT WINDIR COMSPEC SYSTEMDRIVE HOME USERPROFILE LOCALAPPDATA "
        "APPDATA PROGRAMDATA TEMP TMP TMPDIR LANG LC_ALL".split()
    )
    env = {key: value for key, value in os.environ.items() if key.upper() in scope}
    env.update(
        PYTHONPATH=str(ROOT),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        STOCKQA_LOG_DIR=str(root / "logs"),
        RESEARCH_FEEDBACK_DIR=str(root / "inbox"),
        RESEARCH_FEEDBACK_RUN_ID="s6-stockqa-original-run",
        RESEARCH_FEEDBACK_ATTEMPT_ID="original-attempt",
    )
    if projection is not None:
        env["RESEARCH_FEEDBACK_OUT"] = str(projection)
    if reference:
        env["RESEARCH_FEEDBACK_RUN_ID"], env["RESEARCH_FEEDBACK_ATTEMPT_ID"] = reference
    stdin = {"stdin": subprocess.DEVNULL} if body is None else {"input": body}
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", *map(str, command)],
        cwd=root,
        **stdin,
        capture_output=True,
        env=env,
        timeout=25,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def history(root, run="s6-stockqa-original-run", attempt="original-attempt"):
    return invoke(
        root,
        [
            *OWNER,
            "runtime-history",
            "--log-dir",
            root / "logs",
            "--observation-dir",
            root / "inbox",
            "--run-id",
            run,
            "--attempt-id",
            attempt,
        ],
    )


def test_package_runner_exports_load_only_the_requested_canonical_owner(tmp_path):
    result = invoke(
        tmp_path,
        [
            "-c",
            "import sys; "
            "import src.runners as package; "
            "assert 'src.runners.basic_runner' not in sys.modules; "
            "assert 'src.runners.llm_runner' not in sys.modules; "
            "from src.runners import BasicRunner; "
            "from src.runners.basic_runner import BasicRunner as basic_owner; "
            "assert BasicRunner is basic_owner; "
            "assert 'src.runners.llm_runner' not in sys.modules; "
            "assert 'openai' not in sys.modules; "
            "from src.runners import LLMRunner; "
            "from src.runners.llm_runner import LLMRunner as llm_owner; "
            "assert LLMRunner is llm_owner",
        ],
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    assert not any(path.stat().st_size for path in (tmp_path / "logs").glob("*.log"))
    assert not (tmp_path / "inbox").exists()


@pytest.mark.parametrize(
    "entry", [(str(ROOT / "main_with_llm.py"),), ("-m", "src.runners.llm_runner")]
)
def test_missing_installed_llm_dependency_is_an_original_cli_failure(tmp_path, entry):
    healthy = invoke(tmp_path, [*entry, "--help"])
    assert healthy.returncode == 0 and b"usage:" in healthy.stdout
    assert b"found in sys.modules" not in healthy.stderr
    assert not any(path.stat().st_size for path in (tmp_path / "logs").glob("*.log"))
    private = "tvly-s6syntheticstartup987"
    missing = invoke(tmp_path, ["-S", *entry, "--help", "--company", private])
    assert missing.returncode == 1 and not missing.stdout
    recovered = history(tmp_path)
    assert recovered.returncode == 0 and not recovered.stderr
    report = json.loads(recovered.stdout)
    assert report["invocation_status"] == "failed"
    assert report["cost_state"] == "not_applicable"
    assert [event["stage"] for event in report["phases"]] == ["cli.started", "cli.exited"]
    assert report["phases"][-1]["exit_code"] == 1
    entry_name = "llm_runner.py" if entry[-1] == "src.runners.llm_runner" else "main_with_llm.py"
    assert report["phases"][0]["entry"] == report["phases"][1]["entry"] == entry_name
    (failure,) = report["failures"]
    assert failure["observation"]["run_id"] == "s6-stockqa-original-run"
    assert failure["observation"]["attempt_id"] == "original-attempt"
    assert failure["diagnostic"]["stage"] == "cli.initialize"
    (cause,) = failure["diagnostic"]["chain"]
    assert cause["type"] == "ModuleNotFoundError"
    assert any(frame["file"] == "async_llm_provider.py" for frame in cause["frames"])
    assert b"Traceback" not in missing.stderr
    assert b"found in sys.modules" not in missing.stderr
    assert private.encode() not in missing.stderr + recovered.stdout
    assert history(tmp_path).stdout == recovered.stdout


def test_basic_runner_help_does_not_load_optional_llm_dependencies(tmp_path):
    reply = invoke(tmp_path, ["-S", "-m", "src.runners.basic_runner", "--help"])
    assert reply.returncode == 0 and b"usage:" in reply.stdout
    assert not reply.stderr
    assert not any(path.stat().st_size for path in (tmp_path / "logs").glob("*.log"))


@pytest.mark.parametrize("entry", ENTRYPOINTS)
def test_original_native_entry_has_start_and_terminal_rejection(tmp_path, entry):
    reply = invoke(tmp_path, [*entry, "--unknown-s6-test-arg"])
    assert reply.returncode == 2 and not reply.stdout
    assert b"usage:" in reply.stderr
    lookup = history(tmp_path)
    assert lookup.returncode == 0 and not lookup.stderr
    receipt = json.loads(lookup.stdout)
    assert receipt["invocation_status"] == "failed"
    assert receipt["cost_state"] == "not_applicable"
    phases = receipt["phases"]
    assert [stage["stage"] for stage in phases] == ["cli.started", "cli.exited"]
    assert phases[1]["exit_code"] == 2
    assert phases[0]["entry"] == phases[1]["entry"] and phases[0]["version"] == phases[1]["version"]
    (failure,) = receipt["failures"]
    assert failure["observation"]["run_id"] == phases[0]["run_id"]
    assert failure["diagnostic"]["chain"][0]["type"] == "SystemExit"
    baseline = (tmp_path / "logs").exists()
    assert baseline and history(tmp_path).stdout == lookup.stdout


def test_f4_native_parser_failure_keeps_local_evidence_and_no_feedback_recursion(tmp_path):
    reply = invoke(tmp_path, [*OWNER, "--state", tmp_path / "owner.sqlite", "reconcile"], body=b"{")
    assert reply.returncode == 2 and not reply.stdout
    assert reply.stderr.splitlines() == [b"StockQA feedback action unavailable or invalid"]
    assert (
        not list((tmp_path / "inbox").glob("*.ready")) and not (tmp_path / "owner.sqlite").exists()
    )
    first = history(tmp_path)
    assert first.returncode == 0 and not first.stderr
    result = json.loads(first.stdout)
    (failure,) = result["failures"]
    assert failure["diagnostic"]["chain"][0]["type"] == "JSONDecodeError"
    assert failure["diagnostic"]["chain"][0]["frames"]
    assert result["invocation_status"] == "failed"
    assert history(tmp_path).stdout == first.stdout


def test_real_writer_keeps_stdout_machine_json_and_safe_traceback_tail(tmp_path):
    code = """
import json
from src.utils.logger import get_logger
owner = get_logger("qa.s6.native")
try:
    raise LookupError("qa-native-last-frame")
except LookupError:
    owner.exception(
        "p" * 2600 + "\\n"
        + "Authorization: Bearer synthetic-part-one\\r\\n\\tsynthetic-part-two\\n"
        + "public link https://redaction-user:redaction-pass@example.invalid/safe\\n"
        + "opaque ghp_syntheticgithub777 AIzaSYNTHETICgcp987 tvly-syntheticsearch77"
    )
print(json.dumps({"machine": "done"}))
"""
    reply = invoke(tmp_path, ["-c", code])
    assert reply.returncode == 0
    assert json.loads(reply.stdout) == {"machine": "done"}
    journal = b"".join(path.read_bytes() for path in (tmp_path / "logs").glob("*.log"))
    for rendered in (reply.stderr, journal):
        assert b"LookupError: qa-native-last-frame" in rendered
        assert b"Traceback" in rendered
        for credential in (
            b"synthetic-part-one",
            b"synthetic-part-two",
            b"redaction-user",
            b"redaction-pass",
            b"ghp_syntheticgithub777",
            b"AIzaSYNTHETICgcp987",
            b"tvly-syntheticsearch77",
        ):
            assert credential not in rendered


def test_native_unsafe_run_references_read_back_by_original_and_canonical_value(tmp_path):
    run, attempt = "sk-stockqa-run-synthetic", "tvly-stockqa-attempt-synthetic"
    actual = invoke(
        tmp_path, [str(ROOT / "main.py"), "--unknown-native-option"], reference=(run, attempt)
    )
    assert actual.returncode == 2 and not actual.stdout
    (row_path,) = (tmp_path / "inbox").glob("*.jsonl")
    row = json.loads(row_path.read_bytes())
    assert row["run_id"] != run and row["attempt_id"] != attempt
    assert all(label.encode() not in row_path.read_bytes() for label in (run, attempt))
    original = history(tmp_path, run, attempt)
    current = history(tmp_path, row["run_id"], row["attempt_id"])
    assert (original.returncode, current.returncode) == (0, 0)
    assert json.loads(original.stdout) == json.loads(current.stdout)
    readback = json.loads(current.stdout)
    assert readback["failures"][0]["observation"] == row
    assert {phase["stage"] for phase in readback["phases"]} == {"cli.started", "cli.exited"}


def test_cold_reader_recovers_original_when_native_cause_is_missing(tmp_path):
    initial = invoke(tmp_path, [str(ROOT / "main.py"), "--unknown-s6-argument"])
    assert initial.returncode == 2 and not initial.stdout
    complete = history(tmp_path)
    assert complete.returncode == 0
    original = json.loads(complete.stdout)
    assert len(original["failures"]) == 1
    (cause,) = (tmp_path / "inbox").glob("*.cause.json")
    cause.unlink()
    surviving = {path.name: path.read_bytes() for path in (tmp_path / "inbox").iterdir()}
    restored = history(tmp_path)
    assert restored.returncode == 0 and not restored.stderr
    assert json.loads(restored.stdout) == original
    assert {path.name: path.read_bytes() for path in (tmp_path / "inbox").iterdir()} == surviving


def test_native_projection_parks_old_partial_line_and_adds_each_new_observation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    projection = tmp_path / "projection.jsonl"
    old = b'{"original":"unfinished"'
    projection.write_bytes(old)

    def reject(index):
        return invoke(
            tmp_path, [str(ROOT / "main.py"), f"--unknown-s6-option-{index}"], projection=projection
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        replies = list(workers.map(reject, [1, 2]))
    assert all(result.returncode == 2 and not result.stdout for result in replies)
    content = projection.read_bytes()
    assert content.startswith(old + b"\n")
    rows = [json.loads(line) for line in content.splitlines()[1:]]
    assert len(rows) == len({row["evidence_ref"] for row in rows}) == 2
    cold = history(tmp_path)
    assert cold.returncode == 0
    assert {
        item["observation"]["evidence_ref"] for item in json.loads(cold.stdout)["failures"]
    } == {row["evidence_ref"] for row in rows}


def test_actual_argparse_redacts_reflected_folded_credential_and_keeps_reason(tmp_path):
    injected = "Authorization: Bearer s6-synthetic-initial\r\n\ts6-synthetic-continuation"
    exit_result = invoke(tmp_path, [str(ROOT / "main.py"), "--renamed-option", injected])
    assert exit_result.returncode == 2 and not exit_result.stdout
    assert b"unrecognized arguments: --renamed-option" in exit_result.stderr
    assert b"s6-synthetic-initial" not in exit_result.stderr
    assert b"s6-synthetic-continuation" not in exit_result.stderr
    journal = b"".join(path.read_bytes() for path in (tmp_path / "logs").glob("*.log"))
    assert b"s6-synthetic-initial" not in journal and b"s6-synthetic-continuation" not in journal
    check = history(tmp_path)
    assert check.returncode == 0 and not check.stderr
    (failure,) = json.loads(check.stdout)["failures"]
    assert failure["observation"]["refusal_code"] == "invalid_cli_arguments"


@pytest.mark.parametrize("indentation", ["\t", "  ", "\t "], ids=["tab", "spaces", "mixed"])
@pytest.mark.parametrize("owner_command", [False, True], ids=["main-mode", "f4-command"])
def test_native_choice_error_redacts_repr_escaped_authentication_fold(
    tmp_path, indentation, owner_command
):
    injected = (
        "Authorization: Bearer s6-synthetic-choice-first\r\n"
        + indentation
        + "s6-synthetic-choice-next\r\n  s6-synthetic-choice-last"
    )
    prefix = OWNER if owner_command else [str(ROOT / "main.py"), "--mode"]
    result = invoke(tmp_path, [*prefix, injected])
    assert result.returncode == 2 and not result.stdout
    choices = (b"runtime-history",) if owner_command else (b"basic", b"llm")
    assert b"invalid choice" in result.stderr and b"choose from" in result.stderr
    assert all(choice in result.stderr for choice in choices)
    journal = b"".join(path.read_bytes() for path in (tmp_path / "logs").glob("*.log"))
    assert b"s6-synthetic-choice-first" not in result.stderr + journal
    assert b"s6-synthetic-choice-next" not in result.stderr + journal
    assert b"s6-synthetic-choice-last" not in result.stderr + journal
    assert len(list((tmp_path / "inbox").glob("*.ready"))) == (0 if owner_command else 1)
    result = history(tmp_path)
    assert result.returncode == 0 and not result.stderr
    (failure,) = json.loads(result.stdout)["failures"]
    assert failure["observation"]["refusal_code"] == "invalid_cli_arguments"
