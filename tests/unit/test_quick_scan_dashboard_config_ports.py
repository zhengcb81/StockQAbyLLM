"""Exercise fixed configuration owner commands with temporary local inputs only."""

import json
import subprocess
import sys
from pathlib import Path

from tests.unit.test_llm_config import _llm_config_content, _quick_scan_policy

ROOT = Path(__file__).resolve().parents[2]


def _invoke(module, path, request, *, flag="--config"):
    process = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", f"src.utils.{module}", flag, str(path)],
        cwd=ROOT,
        input=json.dumps(request),
        capture_output=True,
        encoding="utf-8",
        timeout=45,
        check=False,
    )
    assert process.stdout, process.stderr
    return process.returncode, json.loads(process.stdout)


def test_policy_command_preserves_private_config_and_rejects_stale_revision(tmp_path):
    path = tmp_path / "llm_apis.json"
    path.write_text(json.dumps(_llm_config_content(_quick_scan_policy())), encoding="utf-8")
    before = path.read_bytes()
    request = {"protocol": "stockqa.model_policy_request/1.0.0", "operation": "read"}
    code, response = _invoke("quick_scan_model_policy_cli", path, request)
    assert code == 0
    assert response["protocol"] == "stockqa.model_policy_response/1.0.0"
    assert response["operation"] == "read"
    assert response["provider_config_refs"] == ["backup", "primary"]
    assert "fixture-primary-key" not in json.dumps(response)
    assert response["API_requests"] == response["network_calls"] == 0
    assert path.read_bytes() == before

    request.update(
        operation="save",
        revision_sha256=response["revision_sha256"],
        policy=_quick_scan_policy(("backup", "primary")),
    )
    code, response = _invoke("quick_scan_model_policy_cli", path, request)
    assert code == 0 and response["policy"] == request["policy"]
    assert response["effective"] == "next_run"
    assert json.loads(before)["providers"] == json.loads(path.read_bytes())["providers"]
    after = path.read_bytes()
    code, response = _invoke("quick_scan_model_policy_cli", path, request)
    assert code == 2 and response["error_code"] == "settings_changed"
    assert path.read_bytes() == after
