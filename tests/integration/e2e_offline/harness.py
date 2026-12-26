"""Real-subprocess, real-socket harness for the P5-01 seven-dimension E2E suite.

Every dimension in this package drives the *installed behaviour* of StockQA the
way an operator does:

* the command runs in its own operating-system process (never ``runpy`` in the
  pytest process),
* the model provider is a real ``ThreadingHTTPServer`` bound to
  ``127.0.0.1:0`` and reached over a real TLS socket, so the production
  transport, URL resolution, receipt parsing, budget ledger and SQLite writes
  are all the shipped implementations,
* all filesystem state lives under one isolated ``tmp_path`` run root,
* a ``sitecustomize`` guard inherited through ``PYTHONPATH`` records every
  attempt to leave that boundary (external sockets, writes outside the run
  root, reads of the real user home) and fails the child closed.

The TLS certificate under ``tests/fixtures/e2e_offline`` is a self-signed
fixture for ``127.0.0.1``/``localhost`` only; children trust it explicitly via
``REQUESTS_CA_BUNDLE`` and every other destination is denied by the guard, so
the suite performs zero external network calls and zero paid provider calls.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator

from tests.integration.e2e_offline._tls_material import CERT_PEM, KEY_PEM

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parents[2]


def _materialize_tls_material() -> tuple[Path, Path]:
    """Write the tracked fixture material to a stable temp pair of files.

    ``.gitignore`` excludes every certificate extension, so the PEM text lives
    in ``_tls_material`` and is materialized here instead of being committed as
    an easily-forgotten untracked file.
    """
    directory = Path(tempfile.gettempdir()) / "stockqa-e2e-offline-tls"
    directory.mkdir(parents=True, exist_ok=True)
    cert = directory / "loopback-cert.pem"
    key = directory / "loopback-key.pem"
    for path, text in ((cert, CERT_PEM), (key, KEY_PEM)):
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8", newline="\n")
    return cert, key


TLS_CERT, TLS_KEY = _materialize_tls_material()
FIXTURE_DIR = TLS_CERT.parent

ENTITY_ID = "ENT_e2e_offline_fixture"
COMPANY = "Offline Fixture Corp"
PRIMARY_MODEL = "primary-model"
BACKUP_MODEL = "backup-model"
PRICING_REF = "fixture-e2e-rate-card-v1"
POLICY_ID = "quick-scan-e2e-policy"
QUESTIONS = (
    {"question_id": "E2E_01", "text": "What did the offline fixture prove for E2E_01?"},
    {"question_id": "E2E_02", "text": "What did the offline fixture prove for E2E_02?"},
)

#: System variables a child needs to start Python at all. Everything else
#: (HOME, TEMP, provider keys, proxies) is replaced or dropped per run.
SYSTEM_VARIABLES = frozenset(
    {
        "COMSPEC",
        "PATH",
        "PATHEXT",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "TMPDIR",
        "WINDIR",
    }
)

PLAN_PREFIX = '{"contract_id": "stockqa.consumes_iqs_question_manifest'
_SECRET_PATTERN = re.compile(r"(sk-|Bearer\s+[A-Za-z0-9._-]{8,})")


# ---------------------------------------------------------------------------
# Recorded provider requests
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecordedRequest:
    """One HTTP request the loopback provider actually received."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes
    sequence: int
    received_at: float

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    @property
    def prompt_text(self) -> str:
        """The dispatch text this request carried, if any."""
        try:
            payload = self.json()
        except (ValueError, UnicodeError):
            return ""
        return json.dumps(payload, ensure_ascii=False)

    @property
    def question_id(self) -> str | None:
        match = re.search(r"Target question_id: ([A-Za-z0-9_.]+)\.", self.prompt_text)
        return match.group(1) if match else None


@dataclass(frozen=True)
class ResponsePlan:
    """How the loopback provider should answer one request."""

    kind: str = "json"
    payload: Any = None
    status: int = 200
    body: bytes = b""
    headers: tuple[tuple[str, str], ...] = ()
    #: Longest time a blocking plan waits before it stops holding the socket.
    block_seconds: float = 0.0


def json_plan(
    payload: Any,
    *,
    status: int = 200,
    headers: tuple[tuple[str, str], ...] = (),
) -> ResponsePlan:
    return ResponsePlan(kind="json", payload=payload, status=status, headers=headers)


def raw_plan(body: bytes, *, status: int = 200) -> ResponsePlan:
    return ResponsePlan(kind="raw", body=body, status=status)


def drop_plan() -> ResponsePlan:
    """Answer 200 with headers, then close the connection without the body."""
    return ResponsePlan(kind="drop")


def truncated_plan() -> ResponsePlan:
    """Promise a long body, deliver a partial one, then close."""
    return ResponsePlan(kind="truncate")


def invalid_utf8_plan() -> ResponsePlan:
    return ResponsePlan(kind="invalid_utf8")


def oversize_plan(payload: bytes) -> ResponsePlan:
    return ResponsePlan(kind="raw", body=payload, status=200)


class _LoopbackServer(ThreadingHTTPServer):
    """Loopback server that tolerates clients that hang up mid-response."""

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A killed child closes its socket; that is the fixture working, not a fault.
        return


class LoopbackEndpoint:
    """Real HTTPS ``127.0.0.1:0`` provider with authoritative request counting."""

    def __init__(
        self,
        responder: Callable[[RecordedRequest], ResponsePlan] | None = None,
        *,
        cert: Path = TLS_CERT,
        key: Path = TLS_KEY,
    ) -> None:
        self._responder = responder or (lambda request: json_plan({}))
        self._cert = cert
        self._key = key
        self._lock = threading.Lock()
        self._requests: list[RecordedRequest] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.release = threading.Event()
        self.received = threading.Event()

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self) -> LoopbackEndpoint:
        endpoint = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                record = endpoint._record(self, body)
                plan = endpoint._responder(record)
                if plan.kind == "drop":
                    self.send_response(plan.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "1024")
                    self.end_headers()
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if plan.kind == "truncate":
                    self.send_response(plan.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "4096")
                    self.end_headers()
                    self.wfile.write(b'{"partial": true')
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if plan.kind == "invalid_utf8":
                    payload = b'\xff\xfe{"id": "resp\x80_broken"}'
                elif plan.kind == "json":
                    payload = json.dumps(plan.payload, ensure_ascii=False).encode("utf-8")
                else:
                    payload = plan.body
                self.send_response(plan.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                for name, value in plan.headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
                self._serve()

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
                self._serve()

        server = _LoopbackServer(("127.0.0.1", 0), _Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(self._cert), str(self._key))
        server.socket = context.wrap_socket(server.socket, server_side=True)
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.release.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=10.0)
            self._thread = None

    # -- observations ------------------------------------------------------
    def _record(self, handler: BaseHTTPRequestHandler, body: bytes) -> RecordedRequest:
        with self._lock:
            record = RecordedRequest(
                method=handler.command,
                path=handler.path,
                headers={name.lower(): value for name, value in handler.headers.items()},
                body=body,
                sequence=len(self._requests) + 1,
                received_at=__import__("time").monotonic(),
            )
            self._requests.append(record)
        self.received.set()
        return record

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("loopback endpoint is not running")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    @property
    def requests(self) -> list[RecordedRequest]:
        with self._lock:
            return list(self._requests)

    @property
    def request_count(self) -> int:
        with self._lock:
            return len(self._requests)

    def wait_for_first_request(self, timeout: float = 90.0) -> RecordedRequest | None:
        if not self.received.wait(timeout):
            return None
        return self.requests[0]


# ---------------------------------------------------------------------------
# Child-process guard
# ---------------------------------------------------------------------------

_GUARD_SOURCE = '''"""E2E child guard: no external network, no writes outside the run root."""

import json
import os
import sys
from pathlib import Path

OWNED = Path(os.environ["STOCKQA_E2E_OWNED"]).resolve()
ALLOW_PORT = int(os.environ.get("STOCKQA_E2E_ALLOW_PORT") or "0")
_real_home = os.environ.get("STOCKQA_E2E_REAL_HOME") or ""
REAL_HOME = Path(_real_home).resolve() if _real_home else None
_repo_root = os.environ.get("STOCKQA_E2E_REPO_ROOT") or ""
REPO_ROOT_GUARD = Path(_repo_root).resolve() if _repo_root else None
_pair_sockets = []


def _append(name, payload):
    with (OWNED / name).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\\n")


def _inside(raw):
    if isinstance(raw, int):
        return True
    path = Path(os.fsdecode(raw))
    if str(path) == os.devnull:
        return True
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return resolved.is_relative_to(OWNED)


def _note_home(raw):
    if REAL_HOME is None or isinstance(raw, int):
        return
    try:
        resolved = Path(os.fsdecode(raw)).resolve()
    except OSError:
        return
    if REPO_ROOT_GUARD is not None and resolved.is_relative_to(REPO_ROOT_GUARD):
        return
    if resolved.is_relative_to(REAL_HOME):
        _append("real-home-access.jsonl", {"path": str(resolved)})


def audit(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.bind", "socket.sendto"}:
        loopback = ("127.0.0.1", ALLOW_PORT)
        if ALLOW_PORT and (
            (event == "socket.getaddrinfo" and tuple(args[:2]) == loopback)
            or (event == "socket.connect" and tuple(args[1]) == loopback)
        ):
            return
        if event == "socket.bind" and args[1] in {("127.0.0.1", 0), ("::1", 0)}:
            _pair_sockets.append(args[0])
            return
        if event == "socket.connect":
            for sock in _pair_sockets:
                try:
                    if sock.getsockname() == args[1]:
                        return
                except OSError:
                    pass
        _append("network-attempts.jsonl", {"event": event, "target": repr(args)[:240]})
        raise PermissionError("external network is forbidden inside the E2E run root")
    if event == "open":
        mode, flags = args[1], args[2]
        writing = (isinstance(mode, str) and any(ch in mode for ch in "wax+")) or (
            isinstance(flags, int)
            and bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
        )
        if writing:
            if not _inside(args[0]):
                raise PermissionError("write outside the E2E run root")
        else:
            _note_home(args[0])
    if event in {"os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.utime"}:
        if not _inside(args[0]):
            raise PermissionError("filesystem change outside the E2E run root")
    if event in {"os.rename", "os.replace", "os.link", "os.symlink"}:
        if not (_inside(args[0]) and _inside(args[1])):
            raise PermissionError("filesystem move outside the E2E run root")
    if event in {"os.system", "os.exec", "os.posix_spawn"}:
        raise PermissionError("shell execution is forbidden inside the E2E run root")
    if event == "subprocess.Popen":
        executable, argv = args[0], args[1]
        _append("child-spawns.jsonl", {"executable": str(executable), "argv": repr(argv)[:240]})
        same_python = bool(executable) and Path(str(executable)).name.lower().startswith(
            Path(sys.executable).name.lower().split(".")[0]
        )
        if not same_python:
            raise PermissionError("only Python child processes are allowed")


sys.addaudithook(audit)
'''


# ---------------------------------------------------------------------------
# Isolated run root
# ---------------------------------------------------------------------------


def _manifest_document(questions: tuple[dict[str, str], ...]) -> dict[str, Any]:
    import hashlib

    entries = []
    for item in questions:
        text = item["text"]
        entries.append(
            {
                "id": item["question_id"],
                "module_id": "common",
                "scope": "entity",
                "prompt": text,
                "prompt_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "semantic_sha256": hashlib.sha256(
                    ("sem:" + item["question_id"]).encode()
                ).hexdigest(),
                "definition_sha256": hashlib.sha256(
                    ("def:" + item["question_id"]).encode()
                ).hexdigest(),
                "metric_contract": {"question_id": item["question_id"], "replacement_for": None},
            }
        )
    return {
        "schema_version": "3.1.0",
        "template_version": "3.2.0",
        "question_count": len(entries),
        "questions": entries,
        "modules": ["common"],
        "module_locks": [{"module_id": "common", "version": "3.0.0"}],
        "replacements": {},
        "module_package_id": "pkg_" + "b" * 64,
    }


def _authority_document() -> dict[str, Any]:
    return {
        "schema_version": "1.0.0",
        "contract_versions": {
            "identity_schema": "2.1.0",
            "answer_schema": "quick-scan-answer-v1",
            "observation_schema": "1.0.0",
            "question_catalog": "iqs-2026-10",
            "model_policy_schema": "2.0.0",
        },
        "capabilities": [
            "entity_security_identity_v1",
            "standard_observation_v1",
            "score_v1",
        ],
        "producer": {"component_version": "1.0.0", "build_id": "stockqa-e2e-offline"},
    }


def policy_document(*, max_requests: int = 100) -> dict[str, Any]:
    """A v2 quick-scan policy whose two routes both point at the fixture provider."""
    return {
        "schema_version": "2.0.0",
        "policy_id": POLICY_ID,
        "execution_owner": "StockQAbyLLM",
        "configured": True,
        "dispatch": {
            "max_in_flight_total": 4,
            "max_questions_per_pack": 32,
            "one_entity_per_pack": True,
            "separate_score_and_fact_packs": True,
            "required_capabilities": ["web_search", "structured_output"],
            "on_preferred_capacity_full": "wait",
            "speculative_racing": False,
        },
        "budget": {
            "currency": "USD",
            "max_cost": 100,
            "max_requests": max_requests,
            "max_cost_per_attempt": 10,
            "reset_on_restart": False,
        },
        "cost_policy": {
            "pricing_basis": "verified_rate_card",
            "pricing_ref": PRICING_REF,
            "include_search_charges": True,
            "include_failed_attempts": True,
            "reserve_before_dispatch": True,
            "unknown_actual_cost_action": "retain_reservation_and_pause",
        },
        "quota_groups": [
            {
                "id": "account-primary",
                "max_in_flight": 1,
                "window_seconds_hint": None,
                "unknown_reset_cooldown_seconds": 18000,
                "half_open_probe_limit": 1,
            },
            {
                "id": "account-backup",
                "max_in_flight": 1,
                "window_seconds_hint": None,
                "unknown_reset_cooldown_seconds": 18000,
                "half_open_probe_limit": 1,
            },
        ],
        "fallback": {
            "on_quota_exhausted": "cooldown_group_then_next",
            "on_rate_limit": "respect_retry_after_then_next",
            "on_server_error": "bounded_retry_then_next",
            "on_auth_error": "disable_route_then_next",
            "on_invalid_request": "stop_without_fallback",
            "on_malformed_response": "bounded_retry_then_next",
            "on_missing_capability": "skip_before_dispatch",
            "on_timeout": "reconcile_receipt_before_retry",
            "on_low_score": "accept",
            "on_unknown_answer": "accept_with_gap",
            "on_fallback_success": "stop_dispatch_keep_primary_health",
            "max_attempts_per_dispatch_round": 1,
        },
        "comparison": {
            "enabled": False,
            "max_models_per_question": 2,
            "max_cost": 0,
            "max_requests": 0,
            "same_input_and_cutoff_required": True,
            "separate_from_primary_fallback": True,
        },
        "resume": {
            "success_checkpoint": "per_question",
            "replay_outbox_before_dispatch": True,
            "preserve_uncertain_requests": True,
            "persist_cooldowns_and_budget": True,
        },
        "models": [
            {
                "id": "primary-route",
                "enabled": True,
                "provider_config_ref": "openai",
                "model": PRIMARY_MODEL,
                "quota_group": "account-primary",
                "max_in_flight": 1,
            },
            {
                "id": "backup-route",
                "enabled": True,
                "provider_config_ref": "openai_backup",
                "model": BACKUP_MODEL,
                "quota_group": "account-backup",
                "max_in_flight": 1,
            },
        ],
    }


def rate_card_document() -> dict[str, Any]:
    return {
        "schema_version": "1.0.0",
        "rate_cards": [
            {
                "pricing_ref": PRICING_REF,
                "provider": "openai",
                "model": model,
                "currency": "USD",
                "source_ref": "offline-e2e-fixture-rate-card",
                "source_checked_at": "2026-10-07",
                "rates": {
                    "input_per_million_tokens": 2,
                    "cached_input_per_million_tokens": 1,
                    "cache_creation_input_per_million_tokens": 4,
                    "output_per_million_tokens": 10,
                    "search_tool_call": 0.25,
                },
            }
            for model in (PRIMARY_MODEL, BACKUP_MODEL)
        ],
    }


def provider_answer(question_id: str, *, score: int = 8, description: str | None = None) -> str:
    """The answer text a fixture model returns for one question."""
    body = {
        "entity_id": ENTITY_ID,
        "company_name": COMPANY,
        "question_id": question_id,
        "score": score,
        "description": description or "Synthetic offline answer backed by the fixture source.",
    }
    return json.dumps(body, ensure_ascii=False)


def response_payload(
    question_id: str,
    *,
    content: str | None = None,
    model: str = PRIMARY_MODEL,
    sources: tuple[str, ...] = ("https://example.com/offline-source",),
    usage: dict[str, Any] | None = None,
    status: str = "completed",
) -> dict[str, Any]:
    """A Responses-API payload with one completed web search and one message."""
    text = content if content is not None else provider_answer(question_id)
    output: list[dict[str, Any]] = [
        {
            "type": "web_search_call",
            "id": "ws_" + question_id,
            "status": "completed",
            "action": {
                "type": "search",
                "sources": [{"type": "url", "url": url} for url in sources],
            },
        },
        {
            "type": "message",
            "content": [{"type": "output_text", "text": text}],
        },
    ]
    payload: dict[str, Any] = {
        "id": "resp_" + question_id,
        "status": status,
        "model": model,
        "output": output,
    }
    payload["usage"] = usage if usage is not None else {"input_tokens": 100, "output_tokens": 50}
    return payload


def receipt_plan(question_id: str, **kwargs: Any) -> ResponsePlan:
    """A well-formed receipt answer, including the provider request-id header."""
    return json_plan(
        response_payload(question_id, **kwargs),
        headers=(("x-request-id", "req_" + question_id),),
    )


def default_responder(request: RecordedRequest) -> ResponsePlan:
    """Answer with a well-formed receipt for whichever question was dispatched."""
    question_id = request.question_id or QUESTIONS[0]["question_id"]
    return receipt_plan(question_id)


@dataclass
class ChildWorkspace:
    """One isolated run root plus the argv/env contract of the public CLI."""

    root: Path
    base_url: str
    entry: str = "main_with_llm.py"
    questions: tuple[dict[str, str], ...] = QUESTIONS
    provider: str = "openai"
    extra_config: dict[str, Any] = field(default_factory=dict)
    files: dict[str, Path] = field(default_factory=dict)

    # -- construction ------------------------------------------------------
    def materialize(
        self,
        *,
        policy: dict[str, Any] | None = None,
        rate_cards: dict[str, Any] | None = None,
        provider_block: dict[str, Any] | None = None,
        questions_payload: dict[str, Any] | None = None,
        manifest_payload: dict[str, Any] | None = None,
        write_rate_cards: bool = True,
        write_policy: bool = True,
    ) -> ChildWorkspace:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "logs").mkdir(exist_ok=True)
        question_doc = questions_payload or {
            "categories": [{"category": "quality", "questions": list(self.questions)}]
        }
        self._write_json("questions.json", question_doc)
        self._write_json("manifest.json", manifest_payload or _manifest_document(self.questions))
        self._write_json(
            "snapshot.json",
            {
                "object_type": "entity",
                "schema_version": "2.2.0",
                "payload": {
                    "entity_id": ENTITY_ID,
                    "identity_revision": 1,
                    "identity_state": "verified",
                    "listings": [{"source_binding_ref": "BND_e2e_offline"}],
                },
            },
        )
        self._write_json("quick_scan_c06_authority.json", _authority_document())
        self._write_json(
            "spend_authorization.json",
            {
                "schema_version": "1.0.0",
                "currency": "USD",
                "hard_cap": 25,
                "pricing_snapshot_ref": "fixture-pricing-snapshot",
                "authorized_at": "2026-10-06T00:00:00Z",
            },
        )
        if write_rate_cards:
            self._write_json("quick_scan_rate_cards.json", rate_cards or rate_card_document())
        config = self.llm_config_document(policy=policy, provider_block=provider_block)
        config.update(self.extra_config)
        if write_policy:
            self._write_json("llm_apis.json", config)
        return self

    def llm_config_document(
        self,
        *,
        policy: dict[str, Any] | None = None,
        provider_block: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        default_block = {
            "enabled": True,
            "api_key": "offline-e2e-fixture-key",
            "model": PRIMARY_MODEL,
            "base_url": self.base_url + "/v1/responses",
            "protocol": "responses",
            "capabilities": {"web_search": True, "structured_output": True},
            "max_retries": 1,
            "format_repair_budget": 0,
        }
        secondary = dict(default_block)
        secondary["model"] = BACKUP_MODEL
        secondary["api_key"] = "offline-e2e-backup-key"
        providers = {
            "openai": dict(provider_block or default_block),
            "openai_backup": dict(secondary),
        }
        return {
            "default_provider": self.provider,
            "providers": providers,
            "quick_scan_model_policy": policy if policy is not None else policy_document(),
        }

    def _write_json(self, name: str, payload: Any) -> Path:
        path = self.root / name
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        self.files[name] = path
        return path

    def write_text(self, name: str, text: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        self.files[name] = path
        return path

    # -- child contract ----------------------------------------------------
    def install_guard(self, *, allow_port: int, real_home: Path | None = None) -> None:
        guard = self.root / "guard"
        guard.mkdir(parents=True, exist_ok=True)
        (guard / "sitecustomize.py").write_text(
            _GUARD_SOURCE + "\nGUARD_READY = True\n", encoding="utf-8", newline="\n"
        )
        self._guard_home = real_home
        self._guard_port = allow_port

    def env(self, **extra: str) -> dict[str, str]:
        child = {
            name: value for name, value in os.environ.items() if name.upper() in SYSTEM_VARIABLES
        }
        temp = self.root / "temp"
        temp.mkdir(exist_ok=True)
        child.update(
            PYTHONUTF8="1",
            PYTHONIOENCODING="utf-8",
            PYTHONDONTWRITEBYTECODE="1",
            NO_PROXY="*",
            REQUESTS_CA_BUNDLE=str(TLS_CERT),
            SSL_CERT_FILE=str(TLS_CERT),
            HOME=str(self.root),
            USERPROFILE=str(self.root),
            APPDATA=str(self.root),
            LOCALAPPDATA=str(self.root),
            TEMP=str(temp),
            TMP=str(temp),
            TMPDIR=str(temp),
            STOCKQA_RUN_LIVE_E2E="0",
            RESEARCH_FEEDBACK_DIR=str(self.root / "feedback"),
            STOCKQA_E2E_OWNED=str(self.root),
            STOCKQA_E2E_ALLOW_PORT=str(getattr(self, "_guard_port", 0)),
            STOCKQA_E2E_REAL_HOME=str(getattr(self, "_guard_home", "") or ""),
            STOCKQA_E2E_REPO_ROOT=str(REPO_ROOT),
        )
        guard = self.root / "guard"
        if guard.is_dir():
            child["PYTHONPATH"] = str(guard)
        child.update({name: str(value) for name, value in extra.items()})
        return child

    def argv(self, *extra: str) -> list[str]:
        argv = [
            sys.executable,
            "-B",
            str(REPO_ROOT / self.entry),
            "--company",
            COMPANY,
            "--entity-id",
            ENTITY_ID,
            "--provider",
            self.provider,
            "--config",
            str(self.files.get("questions.json", self.root / "questions.json")),
            "--output",
            str(self.output_path),
            "--require-search",
            "--identity-snapshot",
            str(self.root / "snapshot.json"),
            "--spend-authorization",
            str(self.root / "spend_authorization.json"),
            "--question-manifest",
            str(self.root / "manifest.json"),
            "--c06-authority",
            str(self.root / "quick_scan_c06_authority.json"),
        ]
        argv.extend(extra)
        return argv

    @property
    def output_path(self) -> Path:
        return self.root / "result.json"

    def run(
        self,
        *extra: str,
        env: dict[str, str] | None = None,
        timeout: float = 240.0,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.argv(*extra),
            cwd=str(cwd or self.root),
            env=env or self.env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def start(
        self,
        *extra: str,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.Popen[str]:
        return subprocess.Popen(
            self.argv(*extra),
            cwd=str(cwd or self.root),
            env=env or self.env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    # -- guard ledgers -----------------------------------------------------
    def _ledger(self, name: str) -> list[dict[str, Any]]:
        path = self.root / name
        if not path.exists():
            return []
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
        return rows

    @property
    def network_attempts(self) -> list[dict[str, Any]]:
        return self._ledger("network-attempts.jsonl")

    @property
    def real_home_accesses(self) -> list[dict[str, Any]]:
        return self._ledger("real-home-access.jsonl")

    @property
    def child_spawns(self) -> list[dict[str, Any]]:
        return self._ledger("child-spawns.jsonl")

    @property
    def database(self) -> Path:
        return self.root / "quick_scan_work.sqlite"

    @property
    def logs(self) -> list[Path]:
        directory = self.root / "logs"
        if not directory.is_dir():
            return []
        return sorted(path for path in directory.rglob("*") if path.is_file())


# ---------------------------------------------------------------------------
# Assertions shared by several dimensions
# ---------------------------------------------------------------------------


def plan_lines(stdout: str) -> list[dict[str, Any]]:
    """Parse the machine JSON plan lines the CLI emits on stdout."""
    plans = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith(PLAN_PREFIX):
            plans.append(json.loads(stripped))
    return plans


def machine_json_lines(stdout: str) -> list[Any]:
    """Parse every complete JSON document printed on stdout, in order."""
    documents: list[Any] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            documents.append(json.loads(stripped))
        except json.JSONDecodeError:
            continue
    return documents


def assert_no_secret_leak(text: str, secrets: Iterator[str] | list[str]) -> None:
    for secret in secrets:
        assert secret not in text, "credential material leaked into diagnostics"


def read_log_text(root: Path) -> str:
    """Concatenate every rotated log file under a run root."""
    chunks: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix in {".log", ".jsonl"}:
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


@contextmanager
def serving(
    responder: Callable[[RecordedRequest], ResponsePlan] | None = None,
) -> Iterator[LoopbackEndpoint]:
    """Run the real HTTPS provider for the duration of a block."""
    with LoopbackEndpoint(responder or default_responder) as endpoint:
        yield endpoint
