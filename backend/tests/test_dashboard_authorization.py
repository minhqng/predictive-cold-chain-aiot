import http.server
import json
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

WORKTREE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WORKTREE / "backend"))

from integration import dashboard_server as server  # noqa: E402


@pytest.fixture
def ai_status_file(tmp_path, monkeypatch):
    path = tmp_path / "ai-controller-status.json"
    monkeypatch.setattr(server, "AI_STATUS_FILE", path)
    monkeypatch.setattr(server, "_now", lambda: datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc))
    return path


def _status(observed_at):
    return {
        "schema": "coldguard.leader.ai_shadow_status.v1",
        "mode": "SHADOW_ONLY",
        "physical_authority": "NONE",
        "actuation": "NONE",
        "observed_at": observed_at.isoformat(),
        "boot_id": "boot-1",
        "decision": {"requested_duty_permille": 500, "reason": "XGB_HOLD"},
        "dispatch": {"action": "SHADOW_ONLY", "dispatched": False},
    }


def test_ai_status_missing_is_unavailable(ai_status_file):
    result = server.ai_view()
    assert result["mode"] == "SHADOW_UNAVAILABLE"
    assert result["physical_authority"] == "NONE"
    assert result["actuation"] == "NONE"


def test_ai_status_fresh_is_read_only_controller_status(ai_status_file):
    ai_status_file.write_text(json.dumps(_status(server._now())), encoding="utf-8")
    result = server.ai_view()
    assert result["mode"] == "SHADOW_ONLY"
    assert result["source"] == "controller_status"
    assert result["status_age_s"] == 0
    assert result["physical_authority"] == "NONE"
    assert result["dispatch"]["dispatched"] is False


@pytest.mark.parametrize("offset_s", [-11, 1])
def test_ai_status_stale_or_future_does_not_expose_current_decision(ai_status_file, offset_s):
    observed = server._now() + timedelta(seconds=offset_s)
    ai_status_file.write_text(json.dumps(_status(observed)), encoding="utf-8")
    result = server.ai_view()
    assert result["mode"] == "STALE_SHADOW_RUNNER"
    assert "decision" not in result
    assert result["physical_authority"] == "NONE"


def test_ai_status_rejects_non_shadow_mode(ai_status_file):
    record = _status(server._now())
    record["mode"] = "ACTIVE"
    ai_status_file.write_text(json.dumps(record), encoding="utf-8")
    assert server.ai_view()["mode"] == "SHADOW_UNAVAILABLE"


def test_ai_status_http_route_is_read_only(ai_status_file):
    record = _status(server._now())
    ai_status_file.write_text(json.dumps(record), encoding="utf-8")
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/leader/ai", timeout=5) as response:
            assert response.status == 200
            assert json.loads(response.read())["mode"] == "SHADOW_ONLY"
        request = urllib.request.Request(
            base + "/api/leader/ai", data=b"{}", method="POST",
            headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=5)
        assert error.value.code == 405
        assert json.loads(ai_status_file.read_text(encoding="utf-8")) == record
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_active_ai_status_exposes_command_path_not_physical_proof(ai_status_file):
    record = _status(server._now())
    record.update({
        "schema": "coldguard.leader.ai_supervised_active_status.v1",
        "mode": "SUPERVISED_ACTIVE", "physical_authority": "GATEWAY",
        "actuation": "COMMAND_GATEWAY", "classification": "EXPERIMENTAL_DEMO_ONLY",
        "applied_feedback": {"cooling": "OFF", "duty_permille": 0},
        "dispatch": {"action": "DISPATCHED", "dispatched": True},
    })
    ai_status_file.write_text(json.dumps(record), encoding="utf-8")
    result = server.ai_view()
    assert result["mode"] == "SUPERVISED_ACTIVE"
    assert result["physical_authority"] == "GATEWAY"
    assert result["applied_feedback"] == {"cooling": "OFF", "duty_permille": 0}
    assert "separate device telemetry" in result["note"]


def test_clear_requires_independent_operator_token_and_fresh_boot(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(server, "CLEAR_OPERATOR_TOKEN", "clear-test-token")
    monkeypatch.setattr(server, "ARM_OPERATOR_TOKEN", "arm-test-token")
    monkeypatch.setattr(server, "CLEAR_STATE_DIR", tmp_path / "clear")
    monkeypatch.setattr(server, "_now", lambda: datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(server.STATE, "live", lambda: {
        "fresh": True, "telemetry": {"boot_id": "boot-1"},
    })
    clear_dir = tmp_path / "clear"
    clear_dir.mkdir()
    (clear_dir / "status.json").write_text(json.dumps({
        "owner_id": "owner-1", "boot_id": "boot-1", "updated_at": time.time(),
        "eligible": True, "reason": "READY",
    }), encoding="utf-8")
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}/api/leader/ai/clear"
    body = json.dumps({"expected_boot": "boot-1"}).encode()
    try:
        request = urllib.request.Request(
            base, data=body, method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer arm-test-token"})
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=5)
        assert error.value.code == 401
        request = urllib.request.Request(
            base, data=body, method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer clear-test-token"})
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 200
            assert json.loads(response.read())["ok"] is True
        assert (clear_dir / "request.json").is_file()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_dashboard_start_refuses_reused_operator_tokens(monkeypatch):
    monkeypatch.setattr(server, "OPERATOR_TOKEN", "")
    monkeypatch.setattr(server, "ARM_OPERATOR_TOKEN", "shared-fixture")
    monkeypatch.setattr(server, "CLEAR_OPERATOR_TOKEN", "shared-fixture")
    monkeypatch.setattr(server.http.server, "ThreadingHTTPServer", lambda *a: pytest.fail("bound a socket"))
    with pytest.raises(SystemExit, match="distinct operator tokens"):
        server.main([])
