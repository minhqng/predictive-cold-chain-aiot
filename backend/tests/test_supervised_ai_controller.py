import json
import re
import sys
import time
import types
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

WORKTREE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WORKTREE / "backend"))

from integration import supervised_ai_controller as controller  # noqa: E402

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def payloads():
    live = {
        "telemetry": {
            "boot_id": "boot-1", "seq": 10,
            "actuation": {"cooling": "OFF", "duty": 0.0},
            "fault_code": "0x0", "tec_state": "OFF",
        },
        "door": {
            "state": "CLOSED", "attested_this_boot": True,
            "device_door_quality": "VALID",
        },
        "frame_age_s": 0.5,
    }
    xgb = {
        "current_boot": "boot-1", "anchor_seq": 10,
        "fresh": True, "frame_age_s": 0.5,
        "model_task": "temperature_forecast",
        "forecast_status": "OK_EXPERIMENTAL_DEMO",
        "current_chamber_mean_c": 24.0,
        "predicted_temperature_c": 24.2,
        "features": {"past_only_slope_c_per_min_60s": 0.1},
    }
    return live, xgb


def observation(**overrides):
    live, xgb = payloads()
    value = controller.observation_from_payloads(
        live, xgb, NOW, expected_boot_id="boot-1")
    return replace(value, **overrides)


def test_positive_forecast_decision_is_bounded_and_shadow_only():
    decision = controller.decide(observation(), controller.AIState())
    assert decision.safety_off is False
    assert decision.model_output_used is True
    assert 0 < decision.requested_duty_permille <= 1000
    assert decision.requested_duty_permille % controller.DUTY_STEP_PERMILLE == 0


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"observation_error": "bad input"}, "OBSERVATION_UNAVAILABLE_FAIL_OFF"),
        ({"stop_latched": True}, "STOP_LATCHED"),
        ({"fault_latched": True}, "FAULT_STOP"),
        ({"frame_fresh": False}, "STALE_FAIL_OFF"),
        ({"frame_age_s": -1.0}, "STALE_FAIL_OFF"),
        ({"expected_boot_id": "boot-2"}, "BOOT_MISMATCH_FAIL_OFF"),
        ({"door_attested": False}, "DOOR_UNTRUSTED_FAIL_OFF"),
        ({"door_age_s": -1.0}, "DOOR_UNTRUSTED_FAIL_OFF"),
        ({"door_state": "OPEN"}, "DOOR_RULE"),
        ({"model_task": "risk_score"}, "MODEL_NOT_TEMPERATURE_FORECAST"),
        ({"forecast_status": "STALE_NO_FORECAST"}, "FORECAST_INVALID_FAIL_OFF"),
        ({"forecast_age_s": -1.0}, "FORECAST_INVALID_FAIL_OFF"),
        ({"forecast_c": None}, "FORECAST_INVALID_FAIL_OFF"),
        ({"current_mean_c": None}, "FEATURE_INVALID_FAIL_OFF"),
        ({"current_mean_c": 20.0}, "BELOW_TARGET"),
    ],
)
def test_safety_and_contract_branches_fail_off(overrides, reason):
    decision = controller.decide(observation(**overrides), controller.AIState())
    assert decision.requested_duty_permille == 0
    assert decision.safety_off is True
    assert decision.reason == reason


def test_observer_requires_explicit_expected_boot():
    live, xgb = payloads()
    obs = controller.observation_from_payloads(live, xgb, NOW)
    decision = controller.decide(obs, controller.AIState())
    assert decision.reason == "BOOT_MISMATCH_FAIL_OFF"
    assert decision.requested_duty_permille == 0


def test_observer_rejects_incoherent_or_future_payloads():
    live, xgb = payloads()
    xgb["current_boot"] = "boot-2"
    obs = controller.observation_from_payloads(live, xgb, NOW, expected_boot_id="boot-1")
    assert obs.observation_error
    assert controller.decide(obs, controller.AIState()).requested_duty_permille == 0

    live, xgb = payloads()
    xgb["anchor_seq"] = 11
    obs = controller.observation_from_payloads(live, xgb, NOW, expected_boot_id="boot-1")
    assert "sequence" in obs.observation_error

    live, xgb = payloads()
    xgb["frame_age_s"] = -0.1
    obs = controller.observation_from_payloads(live, xgb, NOW, expected_boot_id="boot-1")
    assert "negative" in obs.observation_error


@pytest.mark.parametrize(
    ("target", "key", "value"),
    [
        ("model", "current_boot", None),
        ("model", "current_boot", 7),
        ("live", "boot_id", None),
        ("live", "boot_id", 7),
        ("model", "anchor_seq", None),
        ("live", "seq", None),
        ("model", "anchor_seq", "10"),
        ("live", "seq", "10"),
        ("model", "anchor_seq", -1),
    ],
)
def test_observer_rejects_missing_or_mistyped_identity(target, key, value):
    live, xgb = payloads()
    payload = live["telemetry"] if target == "live" else xgb
    payload[key] = value
    obs = controller.observation_from_payloads(live, xgb, NOW, expected_boot_id="boot-1")
    assert obs.observation_error
    assert controller.decide(obs, controller.AIState()).requested_duty_permille == 0


def test_shadow_runner_overrides_observer_expected_boot(tmp_path):
    obs = replace(observation(), expected_boot_id="boot-2", boot_id="boot-2")
    arm = tmp_path / "arm.json"
    arm.write_text(json.dumps({
        "armed": True, "source": "OPERATOR_INTENT", "physical_authority": "NONE",
    }), encoding="utf-8")
    runner = controller.ShadowAIRunner(
        lambda: obs, report_dir=tmp_path / "status",
        setpoint_file=tmp_path / "missing.json", arm_intent_file=arm,
        expected_boot_id="boot-1",
    )
    result = runner.tick()
    assert result["expected_boot_id"] == "boot-1"
    assert result["decision"]["reason"] == "BOOT_MISMATCH_FAIL_OFF"
    assert result["dispatch"]["dispatched"] is False


def test_shadow_runner_consumes_strict_candidate_intent_without_dispatch(tmp_path):
    setpoint = tmp_path / "setpoint.json"
    arm = tmp_path / "arm.json"
    setpoint.write_text(json.dumps({"setpoint_c": 23.0}), encoding="utf-8")
    arm.write_text(json.dumps({
        "armed": True, "source": "OPERATOR_INTENT", "physical_authority": "NONE",
        "actuation": "NONE",
    }), encoding="utf-8")
    runner = controller.ShadowAIRunner(
        lambda: observation(), report_dir=tmp_path / "status",
        setpoint_file=setpoint, arm_intent_file=arm, expected_boot_id="boot-1",
    )
    record = runner.tick()
    assert record["mode"] == "SHADOW_ONLY"
    assert record["physical_authority"] == "NONE"
    assert record["actuation"] == "NONE"
    assert record["armed_intent"] is True
    assert record["setpoint_c"] == 23.0
    assert record["dispatch"]["action"] == "SHADOW_ONLY"
    assert record["dispatch"]["dispatched"] is False
    status = tmp_path / "status" / controller.STATUS_FILE_NAME
    assert json.loads(status.read_text(encoding="utf-8")) == record


@pytest.mark.parametrize("armed", [None, "false", 1])
def test_shadow_runner_rejects_non_boolean_arm_intent(tmp_path, armed):
    arm = tmp_path / "arm.json"
    record = {"source": "OPERATOR_INTENT", "physical_authority": "NONE"}
    if armed is not None:
        record["armed"] = armed
    arm.write_text(json.dumps(record), encoding="utf-8")
    runner = controller.ShadowAIRunner(
        lambda: observation(), report_dir=tmp_path / "status",
        setpoint_file=tmp_path / "missing.json", arm_intent_file=arm,
        expected_boot_id="boot-1",
    )
    result = runner.tick()
    assert result["armed_intent"] is False
    assert result["decision"]["reason"] == "OPERATOR_DISARMED"
    assert result["dispatch"]["would_duty_permille"] == 0


def test_shadow_runner_observer_failure_is_explicit_and_off(tmp_path):
    def broken():
        raise RuntimeError("dashboard unavailable")

    runner = controller.ShadowAIRunner(
        broken, report_dir=tmp_path / "status",
        setpoint_file=tmp_path / "missing.json", arm_intent_file=tmp_path / "missing-arm.json",
        expected_boot_id="boot-1",
    )
    result = runner.tick()
    assert result["decision"]["reason"] == "OPERATOR_DISARMED"
    assert "dashboard unavailable" in result["observation_error"]
    assert result["dispatch"]["dispatched"] is False
    assert result["physical_authority"] == "NONE"


GRANT_ID = "0123456789abcdef0123456789abcdef"


def grant_data(**overrides):
    record = {
        "schema": "coldguard.leader.supervisor_grant.v1",
        "source": "OPERATOR_SUPERVISOR_GRANT",
        "device_id": "coldguard-test",
        "boot_id": "boot-1",
        "profile": "TEC1000",
        "grant_id": GRANT_ID,
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "physical_authority": "GATEWAY",
    }
    record.update(overrides)
    return record


def arm_data(**overrides):
    record = {
        "source": "OPERATOR_INTENT",
        "physical_authority": "NONE",
        "armed": True,
    }
    record.update(overrides)
    return record


def active_runner(
    tmp_path, monkeypatch, *, obs=None, calls=None, armed=True, grant=None,
    grant_missing=False, fault_clear_dir=None,
):
    monkeypatch.setenv("COLDGUARD_DEVICE_ID", "coldguard-test")
    arm_path = tmp_path / "arm.json"
    grant_path = tmp_path / "grant.json"
    if armed is not None:
        arm_path.write_text(json.dumps(armed if isinstance(armed, dict) else arm_data()),
                            encoding="utf-8")
    if not grant_missing:
        grant_path.write_text(json.dumps(grant or grant_data()), encoding="utf-8")
    if calls is None:
        calls = []

    def dispatch(fields, observation, state):
        calls.append(fields)
        return {"outcome": "puback", "status": "PUBLISHED"}

    runner = controller.SupervisedAIRunner(
        obs or observation, dispatch_fn=dispatch,
        supervisor_grant_file=grant_path, expected_boot_id="boot-1",
        report_dir=tmp_path / "status", setpoint_file=tmp_path / "missing-setpoint.json",
        arm_intent_file=arm_path, fault_clear_dir=fault_clear_dir,
    )
    return runner, calls, arm_path, grant_path


def test_cli_defaults_to_shadow_without_dispatch(tmp_path, monkeypatch):
    arm = tmp_path / "arm.json"
    arm.write_text(json.dumps(arm_data()), encoding="utf-8")
    monkeypatch.setenv("CG_ARM_INTENT_FILE", str(arm))
    monkeypatch.setenv("CG_SETPOINT_FILE", str(tmp_path / "missing-setpoint.json"))
    monkeypatch.setenv("CG_EXPECTED_BOOT_ID", "boot-1")
    monkeypatch.setattr(
        controller, "dashboard_observer",
        lambda base_url, expected_boot: lambda: observation(),
    )
    assert controller.main(["--once", "--report-dir", str(tmp_path)]) == 0
    record = json.loads((tmp_path / controller.STATUS_FILE_NAME).read_text(encoding="utf-8"))
    assert record["mode"] == "SHADOW_ONLY"
    assert record["dispatch"] == {
        "action": "SHADOW_ONLY", "dispatched": False,
        "would_duty_permille": record["decision"]["requested_duty_permille"],
    }


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("missing", "SUPERVISOR_GRANT_MISSING"),
        ("expired", "SUPERVISOR_GRANT_EXPIRED"),
        ("boot", "SUPERVISOR_GRANT_BOOT_MISMATCH"),
        ("device", "SUPERVISOR_GRANT_DEVICE_MISMATCH"),
        ("profile", "SUPERVISOR_GRANT_PROFILE_MISMATCH"),
        ("source", "SUPERVISOR_GRANT_SOURCE"),
        ("authority", "SUPERVISOR_GRANT_AUTHORITY"),
        ("schema", "SUPERVISOR_GRANT_SCHEMA"),
        ("grant_id", "SUPERVISOR_GRANT_ID_INVALID"),
        ("naive_expiry", "SUPERVISOR_GRANT_EXPIRY_NOT_AWARE"),
        ("extra_field", "SUPERVISOR_GRANT_FIELDS"),
    ],
)
def test_active_refuses_missing_invalid_or_expired_grant(tmp_path, monkeypatch, case, error):
    grant = grant_data()
    if case == "expired":
        grant["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    elif case == "boot":
        grant["boot_id"] = "boot-2"
    elif case == "device":
        grant["device_id"] = "coldguard-other"
    elif case == "profile":
        grant["profile"] = "TEC2000"
    elif case == "source":
        grant["source"] = "OPERATOR_INTENT"
    elif case == "authority":
        grant["physical_authority"] = "NONE"
    elif case == "schema":
        grant["schema"] = "coldguard.leader.supervisor_grant.v2"
    elif case == "grant_id":
        grant["grant_id"] = GRANT_ID.upper()
    elif case == "naive_expiry":
        grant["expires_at"] = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(
            tzinfo=None).isoformat()
    elif case == "extra_field":
        grant["unexpected"] = "value"
    runner, calls, _, _ = active_runner(
        tmp_path, monkeypatch, grant=grant, grant_missing=case == "missing",
    )
    record = runner.tick()
    assert calls == []
    assert record["mode"] == "SUPERVISED_ACTIVE"
    assert record["physical_authority"] == "GATEWAY"
    assert record["supervisor_grant"]["valid"] is False
    assert record["supervisor_grant"]["error"] == error
    assert record["decision"]["requested_duty_permille"] == 0
    assert record["dispatch"]["dispatched"] is False


@pytest.mark.parametrize(
    ("key", "value"),
    [("grant_id", 7), ("boot_id", True), ("expires_at", 7), ("profile", None)],
)
def test_active_grant_requires_exact_field_types(tmp_path, monkeypatch, key, value):
    runner, calls, _, _ = active_runner(tmp_path, monkeypatch, grant=grant_data(**{key: value}))
    record = runner.tick()
    assert calls == []
    assert record["supervisor_grant"]["valid"] is False
    assert "INVALID" in record["supervisor_grant"]["error"]


@pytest.mark.parametrize(
    "intent",
    [
        None,
        arm_data(armed="true"),
        arm_data(source="OTHER"),
        arm_data(physical_authority="GATEWAY"),
    ],
)
def test_active_requires_strict_arm_independently_of_grant(tmp_path, monkeypatch, intent):
    runner, calls, arm, _ = active_runner(tmp_path, monkeypatch, armed=intent)
    record = runner.tick()
    assert calls == []
    assert record["supervisor_grant"]["valid"] is True
    assert record["armed_intent"] is False
    assert record["decision"]["reason"] == "OPERATOR_DISARMED"
    arm.write_text(json.dumps(arm_data()), encoding="utf-8")
    assert runner.tick()["dispatch"]["kind"] == "START"
    assert len(calls) == 1


def test_active_canonical_start_update_and_stop_fields(tmp_path, monkeypatch):
    current = [observation()]
    monkeypatch.setenv("MQTT_COMMAND_PASSWORD", "must-not-appear-in-status")
    runner, calls, arm, _ = active_runner(tmp_path, monkeypatch, obs=lambda: current[0])
    first = runner.tick()
    start = calls[0]
    assert first["classification"] == "EXPERIMENTAL_DEMO_ONLY"
    assert "EXPERIMENTAL_DEMO_ONLY" in first["note"]
    assert first["supervisor_grant"]["grant_id"] == GRANT_ID
    assert first["supervisor_grant"]["boot_id"] == "boot-1"
    assert first["supervisor_grant"]["profile"] == "TEC1000"
    assert first["session"]["lease_ttl_ms"] == 3000
    assert first["session"]["command_ttl_s"] == 4.0
    assert re.fullmatch(r"[0-9a-f]{32}", start["run_id"])
    assert start["schema_version"] == 1
    assert start["device_id"] == "coldguard-test"
    assert start["controller_id"] == "AI_DEMO"
    assert start["policy_version"] == "leader-ai-demo-v1"
    assert start["reason_code"] == "AI_DEMO_boot-1"
    assert start["prediction_id"] == "AISEQ:1"
    assert start["action"] == {
        "cooling": "ON",
        "duty": first["decision"]["requested_duty_permille"] / 1000.0,
    }
    assert start["created_at"].tzinfo is not None
    assert start["expires_at"] - start["created_at"] == timedelta(seconds=4)
    assert first["applied_feedback"] == {"cooling": "OFF", "duty_permille": 0}
    assert "must-not-appear-in-status" not in json.dumps(first)

    current[0] = replace(observation(), door_state="OPEN")
    update_record = runner.tick()
    update = calls[1]
    assert update_record["dispatch"]["kind"] == "UPDATE"
    assert update["action"] == {"cooling": "ON", "duty": 0.0}
    assert update["prediction_id"] == "AISEQ:2"
    assert update["run_id"] == start["run_id"]

    arm.write_text(json.dumps(arm_data(armed=False)), encoding="utf-8")
    stop_record = runner.tick()
    stop = calls[2]
    assert stop_record["dispatch"]["kind"] == "STOP"
    assert stop["action"] == {"cooling": "OFF", "duty": None}
    assert stop["reason_code"] == "AI_DEMO_STOP"
    assert stop["prediction_id"] is None
    assert stop["run_id"] == start["run_id"]
    assert stop["command_id"] != start["command_id"]
    assert stop_record["session"]["session_started"] is False


@pytest.mark.parametrize(
    "overrides",
    [{"door_state": "OPEN"}, {"current_mean_c": 20.0}],
)
def test_active_does_not_start_without_positive_safe_decision(tmp_path, monkeypatch, overrides):
    current = [replace(observation(), **overrides)]
    runner, calls, _, _ = active_runner(tmp_path, monkeypatch, obs=lambda: current[0])
    held = runner.tick()
    assert calls == []
    assert held["decision"]["requested_duty_permille"] == 0
    assert held["session"]["session_started"] is False
    current[0] = observation()
    assert runner.tick()["dispatch"]["kind"] == "START"


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"frame_fresh": False, "frame_age_s": 20.0}, "STALE_FAIL_OFF"),
        ({"boot_id": "boot-2"}, "BOOT_MISMATCH_FAIL_OFF"),
    ],
)
def test_active_stale_or_wrong_boot_stops_started_session(
    tmp_path, monkeypatch, overrides, reason,
):
    current = [observation()]
    runner, calls, _, _ = active_runner(tmp_path, monkeypatch, obs=lambda: current[0])
    runner.tick()
    current[0] = replace(observation(), **overrides)
    record = runner.tick()
    assert [fields["prediction_id"] for fields in calls] == ["AISEQ:1", None]
    assert calls[1]["action"] == {"cooling": "OFF", "duty": None}
    assert record["decision"]["reason"] == reason
    assert record["session"]["session_started"] is False
    assert record["session"]["stop_latched"] is False


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [({"fault_latched": True}, "FAULT_STOP"), ({"stop_latched": True}, "STOP_LATCHED")],
)
def test_active_terminal_fault_or_stop_sends_one_stop_and_never_retries(
    tmp_path, monkeypatch, overrides, reason,
):
    current = [observation()]
    runner, calls, _, _ = active_runner(tmp_path, monkeypatch, obs=lambda: current[0])
    runner.tick()
    current[0] = replace(observation(), **overrides)
    terminal_record = runner.tick()
    assert terminal_record["decision"]["reason"] == reason
    assert terminal_record["session"]["stop_latched"] is True
    assert terminal_record["session"]["stop_sent"] is True
    assert [field["action"]["cooling"] for field in calls] == ["ON", "OFF"]
    current[0] = observation()
    later = runner.tick()
    assert len(calls) == 2
    assert later["dispatch"]["why"] == "STOP_LATCHED"
    assert later["session"]["stop_latched"] is True


def test_active_grant_removal_stops_started_session(tmp_path, monkeypatch):
    runner, calls, _, grant = active_runner(tmp_path, monkeypatch)
    runner.tick()
    grant.unlink()
    stopped = runner.tick()
    assert stopped["supervisor_grant"]["error"] == "SUPERVISOR_GRANT_MISSING"
    assert stopped["dispatch"]["kind"] == "STOP"
    assert [field["action"]["cooling"] for field in calls] == ["ON", "OFF"]
    assert stopped["session"]["session_started"] is False


def test_active_ambiguous_update_latches_without_retry(tmp_path, monkeypatch):
    outcomes = iter(["puback", "unknown", "timeout"])

    def dispatch(fields, observation, state):
        calls.append(fields)
        return {"outcome": next(outcomes)}

    calls = []
    runner, _, _, _ = active_runner(tmp_path, monkeypatch, calls=calls)
    runner.dispatch_fn = dispatch
    runner.tick()
    failed = runner.tick()
    assert failed["dispatch"]["action"] == "DISPATCH_FAILED"
    assert failed["session"]["stop_latched"] is True
    assert failed["session"]["stop_attempted"] is True
    assert failed["session"]["stop_sent"] is False
    assert [field["prediction_id"] for field in calls] == ["AISEQ:1", "AISEQ:2", None]
    assert len({field["command_id"] for field in calls}) == 3
    runner.tick()
    assert len(calls) == 3


def test_active_ambiguous_start_is_not_retried(tmp_path, monkeypatch):
    calls = []

    def dispatch(fields, observation, state):
        calls.append(fields)
        return {"outcome": "unknown"}

    runner, _, _, _ = active_runner(tmp_path, monkeypatch, calls=calls)
    runner.dispatch_fn = dispatch
    assert runner.tick()["session"]["stop_latched"] is True
    runner.tick()
    assert len(calls) == 1


def install_clear_module(monkeypatch, record):
    module = types.ModuleType("integration.fault_clear")
    module.status = lambda directory: record
    monkeypatch.setitem(sys.modules, "integration.fault_clear", module)


def confirmed_clear_record(completed_at, **overrides):
    record = {
        "reason": "NO_FAULT",
        "pending_request_id": None,
        "boot_id": "boot-1",
        "last_result": {
            "request_id": "clear-request-1",
            "status": "CONFIRMED",
            "boot_id": "boot-1",
            "completed_at": completed_at,
        },
    }
    record.update(overrides)
    return record


def test_active_confirmed_clear_requires_disarm_then_fresh_arm(tmp_path, monkeypatch):
    clock = [NOW]

    class ControlledDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    monkeypatch.setattr(controller, "datetime", ControlledDatetime)
    current = [replace(observation(), fault_latched=True)]
    runner, calls, arm, _ = active_runner(
        tmp_path, monkeypatch, obs=lambda: current[0], fault_clear_dir=tmp_path / "clear",
        grant=grant_data(expires_at=(NOW + timedelta(hours=1)).isoformat()),
    )
    fault_record = runner.tick()
    assert fault_record["session"]["stop_latched"] is True
    completed_at = NOW + timedelta(seconds=1)
    clear_record = confirmed_clear_record(completed_at.timestamp())
    install_clear_module(monkeypatch, clear_record)

    clock[0] = completed_at + timedelta(seconds=1)
    current[0] = observation()
    armed_clear = runner.tick()
    assert armed_clear["fault_clear"]["error"] == "DISARM_REQUIRED"
    assert armed_clear["session"]["stop_latched"] is True
    assert calls == []

    arm.write_text(json.dumps(arm_data(armed=False)), encoding="utf-8")
    cleared = runner.tick()
    assert cleared["fault_clear"]["cleared"] is True
    assert cleared["session"]["stop_latched"] is False
    assert cleared["decision"]["reason"] == "OPERATOR_DISARMED"
    assert calls == []

    arm.write_text(json.dumps(arm_data()), encoding="utf-8")
    restarted = runner.tick()
    assert restarted["dispatch"]["kind"] == "START"
    assert len(calls) == 1


@pytest.mark.parametrize("unsafe", ["wrong_boot", "device_on", "device_duty", "pending", "unconfirmed"])
def test_active_rejects_unsafe_clear_evidence(tmp_path, monkeypatch, unsafe):
    current = [replace(observation(), fault_latched=True)]
    runner, calls, arm, _ = active_runner(
        tmp_path, monkeypatch, obs=lambda: current[0], fault_clear_dir=tmp_path / "clear",
    )
    runner.tick()
    current[0] = observation()
    arm.write_text(json.dumps(arm_data(armed=False)), encoding="utf-8")
    record = confirmed_clear_record(time.time())
    if unsafe == "wrong_boot":
        record["last_result"]["boot_id"] = "boot-2"
    elif unsafe == "device_on":
        current[0] = replace(current[0], applied_cooling="ON")
    elif unsafe == "device_duty":
        current[0] = replace(current[0], applied_duty_permille=100)
    elif unsafe == "pending":
        record["pending_request_id"] = "another-request"
    else:
        record["last_result"]["status"] = "TIMEOUT"
    install_clear_module(monkeypatch, record)
    refused = runner.tick()
    assert refused["fault_clear"]["cleared"] is False
    assert refused["session"]["stop_latched"] is True
    assert calls == []


def test_active_missing_clear_module_fails_closed(tmp_path, monkeypatch):
    current = [replace(observation(), fault_latched=True)]
    runner, calls, arm, _ = active_runner(
        tmp_path, monkeypatch, obs=lambda: current[0], fault_clear_dir=tmp_path / "clear",
    )
    runner.tick()
    current[0] = observation()
    arm.write_text(json.dumps(arm_data(armed=False)), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "integration.fault_clear", None)
    record = runner.tick()
    assert "FAULT_CLEAR_MODULE_UNAVAILABLE" in record["fault_clear"]["error"]
    assert record["session"]["stop_latched"] is True
    assert calls == []


def test_active_observer_failure_is_explicit_and_off(tmp_path, monkeypatch):
    def broken():
        raise RuntimeError("dashboard unavailable")

    runner, calls, _, _ = active_runner(tmp_path, monkeypatch, obs=broken)
    record = runner.tick()
    assert calls == []
    assert record["decision"]["reason"] == "OBSERVATION_UNAVAILABLE_FAIL_OFF"
    assert "RuntimeError" in record["observation_error"]
    assert record["observation_errors"] == [record["observation_error"]]
    assert record["dispatch"]["dispatched"] is False


@pytest.mark.parametrize(
    "arguments",
    [
        ["--mode", "supervised-active", "--once"],
        ["--mode", "supervised-active", "--expected-boot", "boot-1", "--once"],
    ],
)
def test_active_cli_requires_explicit_boot_and_grant(arguments):
    with pytest.raises(SystemExit) as error:
        controller.main(arguments)
    assert error.value.code == 2


def test_active_cli_enforces_lease_interval(tmp_path, monkeypatch):
    monkeypatch.setenv("COLDGUARD_DEVICE_ID", "coldguard-test")
    with pytest.raises(SystemExit) as error:
        controller.main([
            "--mode", "supervised-active", "--expected-boot", "boot-1",
            "--supervisor-grant-file", str(tmp_path / "grant.json"),
            "--interval-s", "1.1", "--once",
        ])
    assert error.value.code == 2
