import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from integration import safe_off

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
PUBLISHED_AT = NOW - timedelta(seconds=2)
DEVICE = "coldguard-001"
BOOT = "aabbccdd"
SESSION = {
    "device_id": DEVICE, "boot_id": BOOT, "capture_id": "capture-1", "epoch": 1,
    "captured_at": (NOW - timedelta(seconds=30)).isoformat(),
}
FRESH_EVIDENCE = {
    "at": NOW.isoformat(), "gateway_received_at": (NOW - timedelta(seconds=1)).isoformat(),
    "device_id": DEVICE, "boot_id": BOOT, "seq": 42, "current_a": 0.0,
    "cooling": "OFF", "duty": 0, "electrical_quality": "VALID", "twin_eligible": True,
}
ACCEPTED_ACK = {
    "device_status": "ACCEPTED", "backend_received_at": (NOW - timedelta(seconds=1)).isoformat(),
}


def stub_stop(monkeypatch, *, evidence, ack=None, dispatched=True, session=SESSION,
              current_session=SESSION, published_at=PUBLISHED_AT):
    monkeypatch.setattr(safe_off, "request_safe_off", lambda cfg: {
        "dispatched": dispatched, "device_ack": ack, "gateway_session": session,
        "published_at": published_at.isoformat() if published_at is not None else None,
    })
    monkeypatch.setattr(safe_off, "latest_evidence", lambda cfg: evidence)
    monkeypatch.setattr(safe_off, "_gateway_session", lambda cfg: current_session)


def test_safe_off_import_does_not_import_tests():
    backend = Path(__file__).resolve().parents[1]
    code = """
import sys
from pathlib import Path
backend = Path(sys.argv[1])
sys.path[:0] = [str(backend / 'src'), str(backend)]
class BlockTests:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'tests' or fullname.startswith('tests.'):
            raise AssertionError('production Safe OFF imported tests')
sys.meta_path.insert(0, BlockTests())
import integration.safe_off
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(backend)],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("outcome", ["puback", "policy_fence_rejected", "failed", "timeout"])
def test_request_safe_off_uses_production_factory_and_existing_gateway(monkeypatch, outcome):
    captured = {}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.connected = True

        def username_pw_set(self, username, password):
            captured["username"] = username
            captured["password"] = password

        def connect(self, host, port, keepalive):
            captured["connect"] = (host, port, keepalive)

        def loop_start(self):
            pass

        def loop_stop(self):
            captured["loop_stopped"] = True

        def disconnect(self):
            captured["disconnected"] = True

        def is_connected(self):
            return self.connected

    class FakeTransport:
        def __init__(self, client):
            self.client = client

        def is_ready(self):
            return True

        def __call__(self, topic, payload, qos, retain):
            captured["publication"] = topic, payload, qos, retain

    class FakeGateway:
        def __init__(self, engine, transport, **kwargs):
            captured["gateway"] = kwargs
            self.transport = transport

        def dispatch(self, command, *, backend_token):
            captured["command"] = command
            captured["backend_token"] = backend_token
            if outcome != "policy_fence_rejected":
                self.transport("coldguard/coldguard-001/command", b"test", 1, False)
            return {"outcome": outcome, "status": "PUBLISHED"}

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement, params):
            captured["ack_query"] = (statement, params)
            return self

        def fetchone(self):
            return ("ACCEPTED", "NONE", "DISABLED", datetime.now(timezone.utc))

    import paho.mqtt.client as mqtt
    import sqlalchemy

    monkeypatch.setattr(mqtt, "Client", FakeClient)
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda url: captured.setdefault("db_url", url))
    monkeypatch.setattr(safe_off, "PahoCommandTransport", FakeTransport)
    monkeypatch.setattr(safe_off, "AuthorizedCommandGateway", FakeGateway)
    monkeypatch.setattr(safe_off, "psycopg_connect", lambda url: FakeConnection())
    monkeypatch.setattr(safe_off, "_gateway_session", lambda cfg: SESSION)

    cfg = {
        "device_id": "coldguard-001",
        "database_url": "postgresql+psycopg://test/test",
        "backend_command_password": "not-a-real-secret",
        "broker_host": "127.0.0.1",
        "broker_port": 1883,
        "backend_port": 8000,
    }
    result = safe_off.request_safe_off(cfg)

    command = captured["command"]
    assert command.action.cooling == "OFF"
    assert command.action.duty is None
    assert command.expires_at - command.created_at == timedelta(seconds=120)
    assert command.policy_version == "portable-stop-safe-1"
    assert command.reason_code == "PORTABLE_STOP_SAFE_OFF"
    assert captured["gateway"]["allowed_devices"] == frozenset({"coldguard-001"})
    assert captured["gateway"]["policy_allows"](command) is True
    assert len(captured["backend_token"]) == 48
    assert result["dispatched"] is (outcome in {"puback", "timeout"})
    assert result["command_id"] == command.command_id
    assert result["dispatch"]["outcome"] == outcome
    if result["dispatched"]:
        statement, params = captured["ack_query"]
        assert "validity='VALID'" in statement
        assert params[:4] == (command.command_id, DEVICE, DEVICE, BOOT)
        assert params[4].isoformat() == result["published_at"]
        assert params[5] >= params[4]
        assert result["device_ack"]["device_status"] == "ACCEPTED"
    else:
        assert result["device_ack"] is None
        assert "ack_query" not in captured
    assert captured["loop_stopped"] is True
    assert captured["disconnected"] is True


@pytest.mark.parametrize(
    ("evidence", "verdict", "verified"),
    [
        ({"at": NOW.isoformat(), "current_a": 0.0, "electrical_quality": "VALID", "twin_eligible": True},
         "SAFE_OFF_VERIFIED", True),
        ({"at": (NOW - timedelta(seconds=15)).isoformat(), "current_a": 0.05,
          "electrical_quality": "VALID", "twin_eligible": True}, "SAFE_OFF_VERIFIED", True),
        ({"at": (NOW - timedelta(seconds=15.001)).isoformat(), "current_a": 0.0,
          "electrical_quality": "VALID", "twin_eligible": True}, "SAFE_OFF_REQUESTED_NO_FRESH_EVIDENCE", False),
        ({"at": (NOW + timedelta(seconds=1)).isoformat(), "current_a": 0.0,
          "electrical_quality": "VALID", "twin_eligible": True}, "SAFE_OFF_REQUESTED_NO_FRESH_EVIDENCE", False),
        ({"at": NOW.isoformat(), "current_a": 0.1, "electrical_quality": "VALID", "twin_eligible": True},
         "SAFE_OFF_REQUESTED_EVIDENCE_NOT_OFF", False),
        ({"at": NOW.isoformat(), "current_a": -0.1}, "SAFE_OFF_REQUESTED_NO_EVIDENCE", False),
        ({"at": NOW.isoformat(), "current_a": True}, "SAFE_OFF_REQUESTED_NO_EVIDENCE", False),
        ({"at": NOW.isoformat(), "current_a": float("nan")},
         "SAFE_OFF_REQUESTED_NO_EVIDENCE", False),
        ({"at": NOW.isoformat(), "current_a": 0.0},
         "SAFE_OFF_REQUESTED_NO_EVIDENCE", False),
        ({"at": NOW.isoformat(), "current_a": 0.0, "electrical_quality": None},
         "SAFE_OFF_REQUESTED_NO_EVIDENCE", False),
        ({"at": NOW.isoformat(), "current_a": 0.0, "electrical_quality": "INVALID"},
         "SAFE_OFF_REQUESTED_NO_EVIDENCE", False),
        ({"at": NOW.isoformat(), "current_a": 0.0,
          "electrical_quality": "VALID", "twin_eligible": False},
         "SAFE_OFF_REQUESTED_NO_EVIDENCE", False),
        ({"at": NOW.isoformat(), "current_a": 0.0, "electrical_quality": "VALID"},
         "SAFE_OFF_REQUESTED_NO_EVIDENCE", False),
        ({"current_a": 0.0, "electrical_quality": "VALID", "twin_eligible": True},
         "SAFE_OFF_REQUESTED_NO_FRESH_EVIDENCE", False),
        ({"at": "2026-11-29T12:00:00", "current_a": 0.0,
          "electrical_quality": "VALID", "twin_eligible": True}, "SAFE_OFF_REQUESTED_NO_FRESH_EVIDENCE", False),
    ],
)
def test_electrical_off_requires_fresh_valid_evidence(evidence, verdict, verified):
    result = safe_off.assess_electrical_off(evidence, now=NOW)
    assert result["verdict"] == verdict
    assert result["electrical_off_verified"] is verified


def test_gateway_session_uses_the_authenticated_local_authority_record(tmp_path):
    updated = datetime.now(timezone.utc)
    record = {
        **SESSION, "schema": "coldguard.leader.gateway_session.v1", "connected": True,
        "authenticated": True, "usb_device": "303a:0001:test",
        "captured_at": (updated - timedelta(seconds=1)).isoformat(),
        "updated_at": updated.isoformat(),
    }
    session_file = tmp_path / "session.json"
    cfg = {"device_id": DEVICE, "session_file": session_file}
    session_file.write_text(json.dumps(record), encoding="utf-8")
    assert safe_off._gateway_session(cfg) == {**SESSION, "captured_at": record["captured_at"]}
    for invalid in (
        {"authenticated": False}, {"connected": False}, {"device_id": "other"},
        {"updated_at": (updated - timedelta(seconds=7)).isoformat()},
        {"updated_at": (updated + timedelta(seconds=7)).isoformat()},
        {"captured_at": "bad"}, {"captured_at": (updated + timedelta(seconds=1)).isoformat()},
    ):
        session_file.write_text(json.dumps({**record, **invalid}), encoding="utf-8")
        assert safe_off._gateway_session(cfg) is None


def test_database_evidence_preserves_serial_identity_and_false_twin_eligibility(monkeypatch):
    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement, params):
            assert "serial_source ->> 'gateway_received_at'" in statement
            assert params == (DEVICE,)
            return self

        def fetchone(self):
            return (NOW, 0.0, "OFF", 0.0, "VALID", False, DEVICE, BOOT, 42, NOW.isoformat())

    monkeypatch.setattr(safe_off, "psycopg_connect", lambda url: Connection())
    cfg = {
        "device_id": DEVICE, "database_url": "postgresql://test/test",
    }
    evidence = safe_off.latest_evidence(cfg)
    assert evidence["twin_eligible"] is False
    assert evidence["device_id"] == DEVICE
    assert evidence["boot_id"] == BOOT
    assert evidence["seq"] == 42
    assert evidence["gateway_received_at"] == NOW.isoformat()
    result = safe_off.assess_electrical_off(evidence, now=NOW)
    assert result["verdict"] == "SAFE_OFF_REQUESTED_NO_EVIDENCE"
    assert result["electrical_off_verified"] is False


def test_evidence_before_stop_request_is_not_fresh_verification():
    evidence = {"at": (NOW - timedelta(seconds=1)).isoformat(), "current_a": 0.0,
                "electrical_quality": "VALID", "twin_eligible": True}
    result = safe_off.assess_electrical_off(evidence, now=NOW, requested_at=NOW)
    assert result["verdict"] == "SAFE_OFF_REQUESTED_NO_FRESH_EVIDENCE"
    assert result["electrical_off_verified"] is False


@pytest.mark.parametrize("invalid", [
    {"at": (PUBLISHED_AT - timedelta(seconds=1)).isoformat()},
    {"at": (NOW + timedelta(seconds=1)).isoformat()},
    {"at": None},
    {"at": "2026-11-29T12:00:00"},
    {"gateway_received_at": (PUBLISHED_AT - timedelta(seconds=1)).isoformat()},
    {"gateway_received_at": PUBLISHED_AT.isoformat()},
    {"gateway_received_at": (NOW + timedelta(seconds=1)).isoformat()},
    {"gateway_received_at": None},
    {"boot_id": "deadbeef"},
    {"device_id": "other"},
    {"seq": True},
    {"twin_eligible": False},
    {"duty": False},
    {"duty": None},
    {"cooling": None},
])
def test_stale_or_invalid_off_telemetry_does_not_prove_new_stop_applied(monkeypatch, invalid):
    stub_stop(monkeypatch, evidence={**FRESH_EVIDENCE, **invalid}, ack=ACCEPTED_ACK)
    result, exit_code = safe_off.run_safe_off({}, now=NOW)
    assert result["stop_requested"] is True
    assert result["stop_accepted"] is True
    assert result["stop_applied"] is False
    assert result["electrical_off_verified"] is False
    assert exit_code == 2


def test_accepted_ack_without_fresh_evidence_remains_unverified(monkeypatch):
    stub_stop(monkeypatch, evidence=None, ack=ACCEPTED_ACK)
    result, exit_code = safe_off.run_safe_off({}, now=NOW)
    assert result["safe_off"]["device_ack"]["device_status"] == "ACCEPTED"
    assert result["verdict"] == "SAFE_OFF_REQUESTED_NO_FRESH_EVIDENCE"
    assert result["electrical_off_verified"] is False
    assert exit_code == 2


def test_fresh_zero_current_after_request_verifies_electrical_off(monkeypatch):
    stub_stop(monkeypatch, evidence=FRESH_EVIDENCE)
    result, exit_code = safe_off.run_safe_off({}, now=NOW)
    assert result["stop_accepted"] is False
    assert result["stop_applied"] is True
    assert result["verdict"] == "SAFE_OFF_VERIFIED"
    assert result["electrical_off_verified"] is True
    assert exit_code == 0


def test_safe_off_distinguishes_request_ack_applied_and_electrical(monkeypatch):
    stub_stop(monkeypatch, evidence=FRESH_EVIDENCE, ack=ACCEPTED_ACK)
    result, exit_code = safe_off.run_safe_off({}, now=NOW)
    assert result["stop_requested"] is True
    assert result["stop_accepted"] is True
    assert result["stop_applied"] is True
    assert result["electrical_off_verified"] is True
    assert exit_code == 0


def test_accepted_ack_without_applied_state_is_not_electrical_off(monkeypatch):
    stub_stop(monkeypatch, evidence={**FRESH_EVIDENCE, "cooling": "ON", "duty": 0.5}, ack=ACCEPTED_ACK)
    result, exit_code = safe_off.run_safe_off({}, now=NOW)
    assert result["stop_accepted"] is True
    assert result["stop_applied"] is False
    assert result["electrical_off_verified"] is False
    assert exit_code == 2


@pytest.mark.parametrize("current_session", [None, {**SESSION, "epoch": 2, "capture_id": "capture-2"}])
def test_new_or_missing_gateway_session_cannot_prove_stop(monkeypatch, current_session):
    stub_stop(monkeypatch, evidence=FRESH_EVIDENCE, ack=ACCEPTED_ACK, current_session=current_session)
    result, exit_code = safe_off.run_safe_off({}, now=NOW)
    assert result["stop_requested"] is True
    assert result["stop_accepted"] is False
    assert result["stop_applied"] is False
    assert result["electrical_off_verified"] is False
    assert exit_code == 2


def test_failed_publication_cannot_verify_stop_despite_fresh_off(monkeypatch):
    stub_stop(monkeypatch, evidence=FRESH_EVIDENCE, ack=ACCEPTED_ACK, dispatched=False)
    result, exit_code = safe_off.run_safe_off({}, now=NOW)
    assert result["stop_requested"] is False
    assert result["stop_accepted"] is False
    assert result["stop_applied"] is False
    assert result["electrical_off_verified"] is False
    assert exit_code == 2


@pytest.mark.parametrize("ack_at", [
    (PUBLISHED_AT - timedelta(seconds=1)).isoformat(), (NOW + timedelta(seconds=1)).isoformat(), "bad",
])
def test_stale_future_or_invalid_ack_cannot_report_acceptance(monkeypatch, ack_at):
    stub_stop(monkeypatch, evidence=FRESH_EVIDENCE, ack={**ACCEPTED_ACK, "backend_received_at": ack_at})
    result, exit_code = safe_off.run_safe_off({}, now=NOW)
    assert result["stop_requested"] is True
    assert result["stop_accepted"] is False
    assert result["stop_applied"] is True
    assert result["electrical_off_verified"] is True
    assert exit_code == 0


def test_safe_off_waits_for_the_next_telemetry_sample(monkeypatch):
    now = datetime.now(timezone.utc)
    published_at = now - timedelta(seconds=2)
    session = {**SESSION, "captured_at": (now - timedelta(seconds=3)).isoformat()}
    fresh = {**FRESH_EVIDENCE, "at": now.isoformat(),
             "gateway_received_at": (now - timedelta(seconds=1)).isoformat()}
    stale = {**fresh, "gateway_received_at": published_at.isoformat()}
    stub_stop(monkeypatch, evidence=stale, published_at=published_at, session=session, current_session=session)
    readings = iter([stale, fresh])
    monkeypatch.setattr(safe_off, "latest_evidence", lambda cfg: next(readings))
    result, exit_code = safe_off.run_safe_off({})
    assert result["stop_applied"] is True
    assert result["electrical_off_verified"] is True
    assert exit_code == 0


@pytest.mark.parametrize("electrical", [
    {"electrical_quality": "INVALID"}, {"current_a": 0.1}, {"current_a": float("nan")},
])
def test_fresh_applied_stop_does_not_imply_electrical_off(monkeypatch, electrical):
    stub_stop(monkeypatch, evidence={**FRESH_EVIDENCE, **electrical}, ack=ACCEPTED_ACK)
    result, exit_code = safe_off.run_safe_off({}, now=NOW)
    assert result["stop_applied"] is True
    assert result["electrical_off_verified"] is False
    assert exit_code == 2
