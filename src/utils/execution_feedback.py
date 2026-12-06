"""Owner-side evidence for failed StockQA invocations, separate from paid work."""

import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from src.storage.atomic_output import atomic_write_bytes
from src.utils._execution_file_lock import owner_file_lock

OWNER = "stockqa"
_DEPLOY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_INBOX = _DEPLOY_ROOT / "logs" / ".feedback" / "observations"
DEFAULT_LOG_DIR = _DEPLOY_ROOT / "logs"
RECEIPT_MESSAGE = "execution_failure_receipt"
PHASE_MESSAGE = "execution_phase"
_ID = re.compile(r"[A-Za-z0-9_.:/@-]{1,200}")
_EVIDENCE = re.compile(r"stockqa-invocation/1/([0-9a-f]{32})")
_LOG_NAME = re.compile(r"stock_qa_\d{8}\.log(?:\.\d+)?")


_CREDENTIAL_VALUE = r"""(?:"[^"\r\n]*"?|'[^'\r\n]*'?|[^\s,;"'&]+)"""
FOLDED_AUTH_VALUE = re.compile(r"[A-Za-z0-9._~+/\-]+=*")
_AUTH_HEADER = r"""(?im)(\b(?:proxy[-_])?authorization["']?[ \t]*[:=][ \t]*)"""
# argparse and exception rendering may put the same header in a quoted
# repr. Recognize the fold in-place so independent diagnostics keep their
# original spacing and escaped representation.
_AUTH_NEWLINE = r"(?:\r?\n|(?:\\r)?\\n)"
_AUTH_INDENT = r"(?:[ \t]|\\t)"
_AUTH_FOLD_SEP = rf"(?:{_AUTH_NEWLINE}{_AUTH_INDENT}+)"
_AUTH_SCHEME = r"(?:bearer|basic|token|digest|apikey|api-key)"
_AUTH_END = rf"""(?=[ \t]*(?:\r?$|{_AUTH_NEWLINE}|["']))"""
_AUTH_FOLD = rf"(?:[ \t]*{_AUTH_NEWLINE}{_AUTH_INDENT}+{FOLDED_AUTH_VALUE.pattern}{_AUTH_END})"
_REDACTION_PATTERNS = (
    (
        re.compile(
            _AUTH_HEADER + rf"{_AUTH_SCHEME}[ \t]+{FOLDED_AUTH_VALUE.pattern}" + rf"{_AUTH_FOLD}+"
        ),
        r"\1***",
    ),
    (
        re.compile(
            _AUTH_HEADER
            + rf"{_AUTH_FOLD_SEP}{_AUTH_SCHEME}[ \t]+{FOLDED_AUTH_VALUE.pattern}"
            + rf"{_AUTH_END}{_AUTH_FOLD}*"
        ),
        r"\1***",
    ),
    (
        re.compile(
            _AUTH_HEADER
            + rf"(?:{_AUTH_SCHEME}[ \t]*{_AUTH_NEWLINE}{_AUTH_INDENT}*{FOLDED_AUTH_VALUE.pattern}"
            + rf"{_AUTH_END}{_AUTH_FOLD}*"
            + rf"|(?:{_AUTH_SCHEME}[ \t]+)?{_CREDENTIAL_VALUE})"
        ),
        r"\1***",
    ),
    (
        re.compile(r"""(?im)(\b(?:set-)?cookie["']?[ \t]*[:=][ \t]*)[^\r\n"']+"""),
        r"\1***",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"), "sk-***"),
    (re.compile(r"(?<![\w])(?:gh[pousr]_|AIza|tvly-)[A-Za-z0-9_-]{6,}"), "***"),
    (
        re.compile(
            rf"(?i)\bbearer(?:[ \t:=]+|[ \t]*{_AUTH_NEWLINE}{_AUTH_INDENT}+)"
            r"[A-Za-z0-9._~+/\-=]{6,}"
        ),
        "***",
    ),
    (
        re.compile(
            rf"(?i)\bbasic(?:[ \t:=]+|[ \t]*{_AUTH_NEWLINE}{_AUTH_INDENT}+)"
            r"(?=[A-Za-z0-9._~+/\-=]*[0-9+/=_\-]|[A-Za-z0-9._~+/\-=]{16,})"
            r"[A-Za-z0-9._~+/\-=]{6,}"
        ),
        "***",
    ),
    (
        re.compile(r"""(?i)((?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,31}://)[^/@\s"'<>]+@"""),
        r"\1***@",
    ),
    (
        re.compile(
            r"""(?i)(\b(?:[A-Za-z0-9_-]*?[_-])?(?:api[_-]?key|"""
            r"""(?:access[_-]?|refresh[_-]?|auth[_-]?)?token|"""
            r"""(?:client[_-]?|api[_-]?)?secret|password|passwd)\b"""
            r"""["']?[ \t]*[=:][ \t]*)""" + _CREDENTIAL_VALUE
        ),
        r"\1***",
    ),
)


def redact_diagnostic_content(value: str) -> str:
    """One writer-boundary policy for the human and native execution views."""
    for pattern, replacement in _REDACTION_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def public_coordinate(value: str) -> str:
    if redact_diagnostic_content(value) == value:
        return value
    return "ref-" + hashlib.sha256(value.encode("utf8", errors="replace")).hexdigest()


def _same_coordinate(left, right):
    return (
        isinstance(left, str)
        and isinstance(right, str)
        and public_coordinate(left) == public_coordinate(right)
    )


def warn_feedback_unavailable(message: str) -> None:
    """Report an unavailable diagnostic sink at the last local output boundary."""
    # If stderr is also unavailable, the caller's original outcome still owns
    # the exit status. There is no further sink to recurse into here.
    stream = sys.stderr
    if stream is None:
        return
    with suppress(OSError, ValueError):
        print(message, file=stream)


@lru_cache(maxsize=1)
def _version():
    """Read the Git revision without launching a console process."""
    root = Path(__file__).resolve().parents[2]
    git = root / ".git"
    try:
        if not git.is_dir():
            marker = git.read_text(encoding="utf-8").strip()
            if not marker.startswith("gitdir: "):
                return "unversioned"
            git = root / marker.removeprefix("gitdir: ")
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if re.fullmatch("[a-f0-9]{40,64}", head):
            return head
        ref = head.removeprefix("ref: ")
        if not head.startswith("ref: refs/") or not re.fullmatch(r"refs/[A-Za-z0-9_./-]+", ref):
            return "unversioned"
        if any(segment in {"", ".", ".."} for segment in ref.split("/")):
            return "unversioned"
        common = git / "commondir"
        shared = git / common.read_text(encoding="utf-8").strip() if common.is_file() else git
        for owner in dict.fromkeys((git, shared)):
            path = owner / ref
            if path.is_file():
                candidate = path.read_text(encoding="utf-8").strip()
                return candidate if re.fullmatch("[a-f0-9]{40,64}", candidate) else "unversioned"
            packed = owner / "packed-refs"
            if packed.is_file():
                with packed.open(encoding="utf-8") as refs:
                    for line in refs:
                        candidate, _, name = line.rstrip("\r\n").partition(" ")
                        if name == ref and re.fullmatch("[a-f0-9]{40,64}", candidate):
                            return candidate
    except (OSError, ValueError):
        return "unversioned"
    return "unversioned"


def _bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )


def resolve_log_dir(
    log_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve an explicit log root, STOCKQA_LOG_DIR env override, or deployment dir."""
    if log_dir is not None:
        return Path(log_dir)
    source = os.environ if env is None else env
    configured = source.get("STOCKQA_LOG_DIR")
    if configured:
        return Path(configured)
    return DEFAULT_LOG_DIR


def resolve_fallback_log_dir(env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve optional secondary diagnostic log dir for dual-readonly failover."""
    source = os.environ if env is None else env
    configured = source.get("STOCKQA_FALLBACK_LOG_DIR")
    return Path(configured) if configured else None


def inbox(env):
    return Path(env.get("RESEARCH_FEEDBACK_DIR") or DEFAULT_INBOX)


def observation_read_dirs(env, *, observation_dir: Path | None = None) -> tuple[Path, ...]:
    """Keep an explicitly selected native read root independent of the code directory."""
    if observation_dir is not None:
        return (observation_dir,)
    return tuple(dict.fromkeys((inbox(env), DEFAULT_INBOX)))


def public_observation(row: dict[str, str]) -> dict[str, str]:
    """Project a feedback row before it crosses any diagnostic writer boundary."""
    return {
        key: (
            public_coordinate(value)
            if key in {"run_id", "attempt_id"}
            else redact_diagnostic_content(value)
        )
        for key, value in row.items()
    }


def publish_native(directory, row, *, token=None, receipt=None):
    """Commit evidence before the marker that lets a consumer ingest the row."""
    row = public_observation(row)
    token = token or uuid4().hex
    for destination in dict.fromkeys((directory, DEFAULT_INBOX)):
        try:
            _write_native(destination, row, token, receipt)
            return
        except OSError:
            if destination == DEFAULT_INBOX:
                raise
            warn_feedback_unavailable("StockQA feedback destination unavailable, using owner inbox")


def _write_native(directory, row, token, receipt):
    directory.mkdir(parents=True, exist_ok=True)
    name = directory / ("feedback-" + token)
    if receipt is not None:
        atomic_write_bytes(name.with_suffix(".cause.json"), _bytes(receipt))
    atomic_write_bytes(name.with_suffix(".jsonl"), _bytes(row) + b"\n")
    atomic_write_bytes(
        name.with_suffix(".ready"),
        _bytes({k: row[k] for k in ("owner", "run_id", "attempt_id", "step_id")}),
    )


def write_observations(path, rows):
    """Append UTF-8 JSONL; every exported value must already be a string."""
    payload = []
    for row in rows:
        if not isinstance(row, dict) or not row:
            raise ValueError("feedback observation must be a non-empty object")
        for key, value in row.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("feedback observation fields must be strings")
        payload.append(json.dumps(public_observation(row), ensure_ascii=False) + "\n")
    if not payload:
        return
    target = Path(path)
    lock = target.with_name(target.name + ".lock")
    with owner_file_lock(lock), target.open("a+b") as stream:
        if stream.seek(0, os.SEEK_END):
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                # Preserve old partial bytes without swallowing the next complete record.
                stream.write(b"\n")
        stream.write("".join(payload).encode("utf8"))
        stream.flush()
        os.fsync(stream.fileno())


def _public_id(value):
    return public_coordinate(value) if isinstance(value, str) and _ID.fullmatch(value) else None


def execution_references(context, env):
    """Select one identity for the caller response, owner evidence and F4."""
    invocation = _public_id(context.get("invocation_id")) or "cli-invocation-" + uuid4().hex
    return {
        "invocation_id": invocation,
        "run_id": _public_id(context.get("run_id"))
        or _public_id(env.get("RESEARCH_FEEDBACK_RUN_ID"))
        or "cli-run-" + invocation.removeprefix("cli-invocation-"),
        "attempt_id": _public_id(context.get("attempt_id"))
        or _public_id(env.get("RESEARCH_FEEDBACK_ATTEMPT_ID"))
        or invocation,
    }


def execution_phase(stage, context, references, *, exit_code=None):
    result = {
        "schema": "stockqa.runtime_phase/1",
        "stage": stage,
        "entry": context.get("entry"),
        "run_id": context["run_id"],
        "attempt_id": context["attempt_id"],
        "invocation_id": context["invocation_id"],
        "version": _version(),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "references": references,
    }
    if stage == "cli.started":
        result["options"] = context.get("options", [])
    if exit_code is not None:
        result["exit_code"] = exit_code
    return result


def emit_execution_observation(diagnostic, *, context=None, environ=None, fallback=None):
    """Publish an invocation failure without opening any business state."""
    return publish(
        diagnostic,
        context or {},
        os.environ if environ is None else environ,
        write_observations,
        fallback=fallback,
    )


def publish(diagnostic, context, env, project, *, fallback=None):
    token = uuid4().hex
    directory = inbox(env)
    identity = execution_references(context, env)
    step = diagnostic["stage"] + "/" + diagnostic["references"].get("question_id", "invocation")
    # One inherited parent attempt may run the same question or CLI more than once.
    step += "/" + token
    evidence = "stockqa-invocation/1/" + token
    fingerprint = hashlib.sha256(_bytes(diagnostic)).hexdigest()
    row = {
        "schema_version": "feedback-observation/1",
        "owner": OWNER,
        "origin_owner": OWNER,
        "run_id": identity["run_id"],
        "attempt_id": identity["attempt_id"],
        "step_id": step,
        "check_id": "execution-outcome",
        "expected": "completed",
        "actual": "execution_failed",
        "disposition": "deviation",
        "version": _version(),
        "issue_key": "stockqa-execution-failed",
        "evidence_ref": evidence,
        "details_ref": "stockqa-failure-diagnostic/1/" + token + "#" + fingerprint,
    }
    if diagnostic["stage"] == "question.original_terminal":
        row.update(actual="already_terminal", expected="already_terminal", disposition="expected")
        row.pop("issue_key", None)
    if diagnostic.get("refusal_code"):
        row["refusal_code"] = diagnostic["refusal_code"]
    elif diagnostic["stage"] == "cli.arguments":
        row["refusal_code"] = "invalid_cli_arguments"
    else:
        refusal = next((node["code"] for node in diagnostic["chain"] if node.get("code")), None)
        if refusal:
            row["refusal_code"] = refusal
    local_only = diagnostic["stage"].startswith("owner.local.") or diagnostic["stage"] in {
        "cli.arguments",
        "cli.initialize",
        "inspect.request",
        "question.claim",
        "question.original_terminal",
        "spend.preflight",
    }
    receipt = {
        "observation": row,
        "diagnostic": diagnostic,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "job_status": (
            "cancelled"
            if diagnostic["stage"] in {"cli.cancelled", "provider.async.cancelled"}
            else "failed"
        ),
        "cost_state": "not_applicable" if local_only else "unknown",
    }
    if fallback is not None:
        try:
            # Keep one identical independent receipt in the rotating log even
            # when native delivery succeeds. The public reader deduplicates it.
            fallback(receipt)
        except (OSError, TypeError, ValueError):
            _warn_incomplete(row)
    if context.get("feedback_control"):
        return []
    native_error = None
    try:
        publish_native(directory, row, token=token, receipt=receipt)
    except OSError as error:
        native_error = error
    if env.get("RESEARCH_FEEDBACK_OUT"):
        try:
            project(env["RESEARCH_FEEDBACK_OUT"], [row])
        except (OSError, ValueError):
            _warn_incomplete(row)
            return [row]
    if native_error is not None and fallback is None:
        raise native_error
    if native_error is not None:
        _warn_incomplete(row)
    return [row]


def _warn_incomplete(row):
    fields = {
        key: row[key]
        for key in ("run_id", "attempt_id", "evidence_ref", "refusal_code")
        if key in row
    }
    warn_feedback_unavailable("execution failure tracking incomplete " + _bytes(fields).decode())


def _public_receipt(receipt):
    row = receipt["observation"]
    diagnostic = receipt["diagnostic"]
    refs = diagnostic.get("references", {})
    coordinates = {"run_id", "attempt_id", "invocation_id"}
    details = {
        **diagnostic,
        "references": {
            key: (
                public_coordinate(value) if key in coordinates and isinstance(value, str) else value
            )
            for key, value in refs.items()
        },
    }
    return {
        **receipt,
        "observation": {
            **row,
            "run_id": public_coordinate(row["run_id"]),
            "attempt_id": public_coordinate(row["attempt_id"]),
        },
        "diagnostic": details,
    }


def _valid_receipt(receipt, token):
    row = receipt["observation"]
    return (
        row["owner"] == OWNER
        and isinstance(receipt["recorded_at"], str)
        and receipt.get("job_status") in {"failed", "cancelled"}
        and row["evidence_ref"] == "stockqa-invocation/1/" + token
        and row["details_ref"]
        == "stockqa-failure-diagnostic/1/"
        + token
        + "#"
        + hashlib.sha256(_bytes(receipt["diagnostic"])).hexdigest()
    )


def _readable_paths(directory, pattern):
    try:
        yield from directory.glob(pattern)
    except OSError:
        return


def _native_receipts(directories, token=None):
    basename = "feedback-" + (token or "*") + ".cause.json"
    for directory in directories:
        for path in _readable_paths(directory, basename):
            try:
                receipt = json.loads(path.read_bytes())
                if _valid_receipt(receipt, path.name[9:-11]):
                    yield receipt
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                continue


def _log_records(log_dir, prefix, match):
    for path in _readable_paths(log_dir, "stock_qa_*.log*"):
        if not _LOG_NAME.fullmatch(path.name):
            continue
        try:
            with path.open(encoding="utf8", errors="replace") as stream:
                for line in stream:
                    _, found, body = line.partition(" - " + prefix + " ")
                    if found and match in body:
                        try:
                            yield json.loads(body)
                        except (ValueError, RecursionError):
                            continue
        except OSError:
            continue


def _log_receipts(log_dir, match):
    for receipt in _log_records(log_dir, RECEIPT_MESSAGE, match):
        try:
            token = _EVIDENCE.fullmatch(receipt["observation"]["evidence_ref"])
            if token and _valid_receipt(receipt, token[1]):
                yield receipt
        except (KeyError, TypeError, RecursionError):
            continue


def read_execution(observation, env, *, observation_dir: Path | None = None, log_dir=None):
    evidence = observation.get("evidence_ref")
    token = _EVIDENCE.fullmatch(evidence) if isinstance(evidence, str) else None
    if token is None:
        return None
    directories = observation_read_dirs(env, observation_dir=observation_dir)
    log_candidates = (
        ()
        if observation_dir is not None and log_dir is None
        else _log_receipts(resolve_log_dir(log_dir, env), evidence)
    )
    for candidates in (
        _native_receipts(directories, token[1]),
        log_candidates,
    ):
        for receipt in candidates:
            native = receipt["observation"]
            if all(
                (
                    _same_coordinate(observation.get(key), native.get(key))
                    if key in {"run_id", "attempt_id"}
                    else observation.get(key) == native.get(key)
                )
                for key in (
                    "owner",
                    "run_id",
                    "attempt_id",
                    "step_id",
                    "check_id",
                    "actual",
                    "expected",
                    "disposition",
                    "evidence_ref",
                    "details_ref",
                )
            ):
                return _public_receipt(receipt)
    return None


def runtime_history(run_id, attempt_id, env, *, observation_dir=None, log_dir=None):
    """Read the original attempt without opening a business ledger or appending logs."""
    if not _public_id(run_id) or not _public_id(attempt_id):
        raise ValueError("invalid runtime identity")
    directories = observation_read_dirs(env, observation_dir=observation_dir)
    log_dir = resolve_log_dir(log_dir, env)
    failures: dict[str, dict] = {}
    # An original secret-shaped ID and its safe reference must address both
    # original and newly published records, including a historical log-only copy.
    projected_run, projected_attempt = public_coordinate(run_id), public_coordinate(attempt_id)
    match = "" if projected_run != run_id or re.fullmatch(r"ref-[0-9a-f]{64}", run_id) else run_id
    for candidates in (_native_receipts(directories), _log_receipts(log_dir, match)):
        for receipt in candidates:
            row = receipt["observation"]
            if _same_coordinate(row.get("run_id"), run_id) and _same_coordinate(
                row.get("attempt_id"), attempt_id
            ):
                failures.setdefault(row["evidence_ref"], _public_receipt(receipt))
    phases = [
        {**phase, "run_id": projected_run, "attempt_id": projected_attempt}
        for phase in _log_records(log_dir, PHASE_MESSAGE, match)
        if isinstance(phase, dict)
        and phase.get("schema") == "stockqa.runtime_phase/1"
        and _same_coordinate(phase.get("run_id"), run_id)
        and _same_coordinate(phase.get("attempt_id"), attempt_id)
        and isinstance(phase.get("recorded_at"), str)
    ]
    phases.sort(key=lambda phase: phase["recorded_at"])
    outcomes = sorted(failures.values(), key=lambda entry: entry["recorded_at"])
    last_phase = phases[-1] if phases else None
    terminal = last_phase if last_phase and last_phase.get("stage") == "cli.exited" else None
    if terminal is not None:
        # One host attempt may contain multiple overlapping CLI invocations.
        # An earlier sibling exit cannot close a later orphaned dispatch.
        closed = {
            phase.get("invocation_id") for phase in phases if phase.get("stage") == "cli.exited"
        }
        if any(phase.get("invocation_id") not in closed for phase in phases):
            terminal = None
    if terminal is not None:
        status = "completed" if terminal.get("exit_code") == 0 else "failed"
    elif outcomes and (
        not phases
        or outcomes[-1]["diagnostic"].get("stage") == "spend.preflight"
        or outcomes[-1]["diagnostic"].get("stage", "").startswith("cli.")
    ):
        status = outcomes[-1]["job_status"]
    else:
        status = "outcome_unknown"
    cost = "unknown"
    if outcomes and all(event.get("cost_state") == "not_applicable" for event in outcomes):
        if not any(phase.get("stage") == "transport.intent" for phase in phases):
            cost = "not_applicable"
    return {
        "schema": "stockqa.runtime_history/1",
        "run_id": projected_run,
        "attempt_id": projected_attempt,
        "status": "available" if phases or failures else "unavailable_or_absent",
        "invocation_status": status,
        "cost_state": cost,
        "phases": phases,
        "failures": outcomes,
    }
