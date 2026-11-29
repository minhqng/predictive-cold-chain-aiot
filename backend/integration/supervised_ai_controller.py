"""Experimental hybrid AI controller with shadow and supervised-active modes.

Shadow mode never creates actuator authority. Supervised-active mode is an
explicit, operator-gated integration boundary: a valid supervisor grant and a
strict ARM intent are both required before the canonical command gateway can be
used. Broker evidence and device-applied feedback remain separate throughout.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPORT_DIR = REPO_ROOT / "runtime" / "controller" / "ai-controller"
STATUS_FILE_NAME = "ai-controller-status.json"

SETPOINT_C = 22.0
TARGET_BAND_C = 0.5
DUTY_STEP_PERMILLE = 50
DUTY_MAX_CHANGE_PER_TICK = 100
START_BOOST_ERROR_C = 1.0
DUTY_TIERS = tuple(range(0, 1001, DUTY_STEP_PERMILLE))
SETPOINT_MIN_C = 5.0
SETPOINT_MAX_C = 40.0
MAX_FRAME_AGE_S = 15.0
MAX_FORECAST_AGE_S = 15.0
MAX_DOOR_AGE_S = 15.0

SUPERVISOR_GRANT_SCHEMA = "coldguard.leader.supervisor_grant.v1"
SUPERVISOR_GRANT_SOURCE = "OPERATOR_SUPERVISOR_GRANT"
SUPERVISED_PROFILE = "TEC1000"
SUPERVISED_AUTHORITY = "GATEWAY"
COMMAND_EXPIRY_S = 4.0
LEASE_TTL_MS = 3000
CONTROLLER_ID = "AI_DEMO"
POLICY_VERSION = "leader-ai-demo-v1"
STOP_REASON = "AI_DEMO_STOP"
RECOVERY_DETECT_S = 5.0
RECOVERY_COOLDOWN_WAIT_S = 65.0
MAX_RECOVERIES = 3
HARD_FAIL_OFF_REASONS = frozenset({
    "OBSERVATION_UNAVAILABLE_FAIL_OFF",
    "STALE_FAIL_OFF",
    "BOOT_MISMATCH_FAIL_OFF",
    "DOOR_UNTRUSTED_FAIL_OFF",
    "MODEL_NOT_TEMPERATURE_FORECAST",
    "FORECAST_INVALID_FAIL_OFF",
    "FEATURE_INVALID_FAIL_OFF",
})


@dataclass(frozen=True)
class AIConfig:
    setpoint_c: float = SETPOINT_C
    target_band_c: float = TARGET_BAND_C
    duty_tiers: tuple[int, ...] = DUTY_TIERS
    max_frame_age_s: float = MAX_FRAME_AGE_S
    max_forecast_age_s: float = MAX_FORECAST_AGE_S
    max_door_age_s: float = MAX_DOOR_AGE_S


@dataclass
class AIState:
    requested_duty_permille: int = 0
    stop_latched: bool = False


@dataclass
class AIObservation:
    observed_at: datetime
    boot_id: str | None = None
    expected_boot_id: str | None = None
    frame_age_s: float | None = None
    frame_fresh: bool = False
    door_state: str | None = None
    door_attested: bool = False
    door_quality: str | None = None
    door_age_s: float | None = None
    current_mean_c: float | None = None
    forecast_c: float | None = None
    slope_c_per_min: float | None = None
    forecast_status: str | None = None
    forecast_age_s: float | None = None
    model_task: str | None = None
    applied_cooling: str | None = None
    applied_duty_permille: int | None = None
    fault_latched: bool = False
    stop_latched: bool = False
    observation_error: str | None = None


@dataclass(frozen=True)
class AIDecision:
    requested_duty_permille: int
    reason: str
    attribution: str
    model_output_used: bool
    detail: str
    observed_at: datetime
    boot_id: str | None
    current_mean_c: float | None
    forecast_c: float | None
    door_state: str | None
    door_attested: bool
    applied_cooling: str | None
    applied_duty_permille: int | None
    safety_off: bool

    def as_record(self) -> dict:
        return {
            "requested_duty_permille": self.requested_duty_permille,
            "requested_duty_fraction": self.requested_duty_permille / 1000.0,
            "requested_cooling": "ON" if self.requested_duty_permille > 0 else "OFF",
            "reason": self.reason,
            "attribution": self.attribution,
            "model_output_used": self.model_output_used,
            "detail": self.detail,
            "observed_at": self.observed_at.isoformat(),
            "boot_id": self.boot_id,
            "current_mean_c": self.current_mean_c,
            "forecast_c": self.forecast_c,
            "door_state": self.door_state,
            "door_attested": self.door_attested,
            "applied_cooling": self.applied_cooling,
            "applied_duty_permille": self.applied_duty_permille,
            "safety_off": self.safety_off,
        }


def _finite(value) -> float | None:
    if type(value) not in (int, float):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _clamp_tier(value: int, tiers: tuple[int, ...]) -> int:
    if value not in tiers:
        value = min(tiers, key=lambda tier: abs(tier - value))
    return max(0, min(1000, int(value)))


def _safety_off(
    obs: AIObservation, reason: str, detail: str, *,
    attribution: str = "safety", model_used: bool = False,
) -> AIDecision:
    return AIDecision(
        requested_duty_permille=0, reason=reason, attribution=attribution,
        model_output_used=model_used, detail=detail,
        observed_at=obs.observed_at, boot_id=obs.boot_id,
        current_mean_c=obs.current_mean_c, forecast_c=obs.forecast_c,
        door_state=obs.door_state, door_attested=obs.door_attested,
        applied_cooling=obs.applied_cooling,
        applied_duty_permille=obs.applied_duty_permille, safety_off=True,
    )


def decide(obs: AIObservation, state: AIState, cfg: AIConfig | None = None) -> AIDecision:
    """Evaluate deterministic safety branches before the forecast policy."""
    cfg = cfg or AIConfig()
    if obs.observation_error:
        return _safety_off(obs, "OBSERVATION_UNAVAILABLE_FAIL_OFF", obs.observation_error)
    if state.stop_latched or obs.stop_latched:
        return _safety_off(obs, "STOP_LATCHED", "terminal STOP/fault latch; no auto restart")
    if obs.fault_latched:
        return _safety_off(obs, "FAULT_STOP", "device fault is terminal for this session")
    if (not obs.frame_fresh or obs.frame_age_s is None
            or not 0 <= obs.frame_age_s <= cfg.max_frame_age_s):
        return _safety_off(obs, "STALE_FAIL_OFF", "frame is stale, future-dated or not fresh")
    if not obs.boot_id or not obs.expected_boot_id or obs.boot_id != obs.expected_boot_id:
        return _safety_off(obs, "BOOT_MISMATCH_FAIL_OFF",
                           f"live boot {obs.boot_id} != expected {obs.expected_boot_id}")
    if (obs.door_state not in ("OPEN", "CLOSED") or not obs.door_attested
            or obs.door_quality != "VALID" or obs.door_age_s is None
            or not 0 <= obs.door_age_s <= cfg.max_door_age_s):
        return _safety_off(obs, "DOOR_UNTRUSTED_FAIL_OFF",
                           f"door state={obs.door_state} attested={obs.door_attested} "
                           f"quality={obs.door_quality} age={obs.door_age_s}")
    if obs.door_state == "OPEN":
        return _safety_off(obs, "DOOR_RULE", "door OPEN; independent safety input",
                           attribution="door_rule")
    if obs.model_task != "temperature_forecast":
        return _safety_off(obs, "MODEL_NOT_TEMPERATURE_FORECAST",
                           f"dashboard model_task={obs.model_task}")
    forecast = _finite(obs.forecast_c)
    if (forecast is None or obs.forecast_status != "OK_EXPERIMENTAL_DEMO"
            or obs.forecast_age_s is None
            or not 0 <= obs.forecast_age_s <= cfg.max_forecast_age_s):
        return _safety_off(obs, "FORECAST_INVALID_FAIL_OFF",
                           f"forecast_status={obs.forecast_status} "
                           f"age={obs.forecast_age_s} value={obs.forecast_c}")
    current = _finite(obs.current_mean_c)
    if current is None:
        return _safety_off(obs, "FEATURE_INVALID_FAIL_OFF", "current chamber mean is missing")
    error = current - cfg.setpoint_c
    if error <= -0.2:
        return _safety_off(obs, "BELOW_TARGET", "chamber is below the target",
                           attribution="temperature_target")
    forecast_delta = max(-0.35, min(0.35, forecast - current))
    trend = obs.slope_c_per_min or 0.0
    trend_delta = max(-0.35, min(0.35, trend * 0.30))
    effective_error = error + 0.5 * forecast_delta + trend_delta
    requested = max(0.0, min(1000.0, 200 + 700 * effective_error))
    desired = _clamp_tier(int(round(requested)), cfg.duty_tiers)
    reason = "XGB_RECOVERY" if desired == 1000 else "XGB_HOLD"
    if error >= START_BOOST_ERROR_C and desired >= 900:
        desired = 1000
        reason = "XGB_RECOVERY"
    elif desired > 0:
        previous = state.requested_duty_permille
        desired = max(previous - DUTY_MAX_CHANGE_PER_TICK,
                      min(previous + DUTY_MAX_CHANGE_PER_TICK, desired))
    return AIDecision(
        requested_duty_permille=desired, reason=reason, attribution="xgb_forecast",
        model_output_used=True,
        detail=f"error {error:+.2f} C, forecast change {forecast_delta:+.2f} C, duty {desired}",
        observed_at=obs.observed_at, boot_id=obs.boot_id,
        current_mean_c=current, forecast_c=forecast,
        door_state=obs.door_state, door_attested=obs.door_attested,
        applied_cooling=obs.applied_cooling,
        applied_duty_permille=obs.applied_duty_permille, safety_off=False,
    )


def observation_from_payloads(
    live: dict, xgb: dict, now: datetime | None = None, *,
    expected_boot_id: str | None = None,
) -> AIObservation:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("observation time must be timezone-aware")
    telemetry = live.get("telemetry") or {}
    door = live.get("door") or {}
    actuation = telemetry.get("actuation") or {}
    live_boot = telemetry.get("boot_id")
    model_boot = xgb.get("current_boot")
    boot = live_boot or model_boot
    errors = []
    if not isinstance(live_boot, str) or not live_boot:
        errors.append("live boot identity is missing or invalid")
    if not isinstance(model_boot, str) or not model_boot:
        errors.append("forecast boot identity is missing or invalid")
    if live_boot and model_boot and live_boot != model_boot:
        errors.append("live and forecast boot IDs disagree")
    live_seq = telemetry.get("seq")
    model_seq = xgb.get("anchor_seq")
    if type(live_seq) is not int or live_seq < 0:
        errors.append("live sequence is missing or invalid")
    if type(model_seq) is not int or model_seq < 0:
        errors.append("forecast sequence is missing or invalid")
    if type(live_seq) is int and type(model_seq) is int and live_seq != model_seq:
        errors.append("live and forecast sequence anchors disagree")
    frame_age = _finite(xgb.get("frame_age_s"))
    if frame_age is None:
        frame_age = _finite(live.get("frame_age_s"))
    if frame_age is not None and frame_age < 0:
        errors.append("frame age is negative")
    forecast_age = _finite(xgb.get("frame_age_s"))
    if forecast_age is not None and forecast_age < 0:
        errors.append("forecast age is negative")
    applied_duty = _finite(actuation.get("duty"))
    fault_code = str(telemetry.get("fault_code") or "").strip()
    if telemetry.get("tec_state") == "FAULT_LATCH":
        fault_latched = True
    elif not fault_code or fault_code.upper() == "NONE":
        fault_latched = False
    else:
        try:
            fault_latched = int(fault_code, 16) != 0
        except ValueError:
            fault_latched = True
    return AIObservation(
        observed_at=now,
        boot_id=boot,
        expected_boot_id=expected_boot_id,
        frame_age_s=frame_age,
        frame_fresh=(xgb.get("fresh") is True and frame_age is not None
                     and 0 <= frame_age <= MAX_FRAME_AGE_S),
        door_state=door.get("state"),
        door_attested=door.get("attested_this_boot") is True,
        door_quality=door.get("device_door_quality"),
        door_age_s=frame_age,
        current_mean_c=_finite(xgb.get("current_chamber_mean_c")),
        forecast_c=_finite(xgb.get("predicted_temperature_c")),
        slope_c_per_min=_finite((xgb.get("features") or {}).get(
            "past_only_slope_c_per_min_60s")),
        forecast_status=xgb.get("forecast_status"),
        forecast_age_s=forecast_age,
        model_task=xgb.get("model_task"),
        applied_cooling=actuation.get("cooling"),
        applied_duty_permille=(int(round(applied_duty * 1000))
                               if applied_duty is not None else None),
        fault_latched=fault_latched,
        observation_error="; ".join(errors) if errors else None,
    )


def _get_json(url: str, timeout: float = 5.0) -> dict:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def dashboard_observer(base_url: str, expected_boot_id: str | None):
    def observe() -> AIObservation:
        live = _get_json(base_url.rstrip("/") + "/api/leader/live")
        xgb = _get_json(base_url.rstrip("/") + "/api/leader/xgb")
        return observation_from_payloads(
            live, xgb, datetime.now(timezone.utc), expected_boot_id=expected_boot_id)
    return observe


class ShadowAIRunner:
    def __init__(
        self, observer: Callable[[], AIObservation], *,
        config: AIConfig | None = None, report_dir: Path | None = None,
        setpoint_file: Path | None = None, arm_intent_file: Path | None = None,
        expected_boot_id: str | None = None,
    ) -> None:
        self.observer = observer
        self.config = config or AIConfig()
        self.report_dir = Path(report_dir or os.environ.get(
            "CG_AI_REPORT_DIR", str(DEFAULT_REPORT_DIR)))
        self.setpoint_file = Path(setpoint_file or os.environ.get(
            "CG_SETPOINT_FILE", str(REPO_ROOT / "runtime" / "controller" / "setpoint-desired.json")))
        self.arm_intent_file = Path(arm_intent_file or os.environ.get(
            "CG_ARM_INTENT_FILE", str(REPO_ROOT / "runtime" / "controller" / "arm-intent.json")))
        self.expected_boot_id = expected_boot_id
        self.state = AIState()

    def _apply_setpoint(self) -> None:
        try:
            raw = json.loads(self.setpoint_file.read_text(encoding="utf-8"))
            value = raw.get("setpoint_c")
        except (OSError, ValueError, TypeError, AttributeError):
            return
        if type(value) not in (int, float):
            return
        value = float(value)
        if math.isfinite(value) and SETPOINT_MIN_C <= value <= SETPOINT_MAX_C:
            self.config = replace(self.config, setpoint_c=value)

    def _armed(self) -> bool:
        try:
            raw = json.loads(self.arm_intent_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return False
        return bool(
            isinstance(raw, dict)
            and raw.get("source") == "OPERATOR_INTENT"
            and raw.get("physical_authority") == "NONE"
            and type(raw.get("armed")) is bool
            and raw["armed"]
        )

    def tick(self) -> dict:
        now = datetime.now(timezone.utc)
        self._apply_setpoint()
        armed = self._armed()
        try:
            obs = self.observer()
        except Exception as exc:
            obs = AIObservation(
                observed_at=now, expected_boot_id=self.expected_boot_id,
                observation_error=f"{type(exc).__name__}: {exc}")
        obs.expected_boot_id = self.expected_boot_id
        if obs.fault_latched:
            self.state.stop_latched = True
        obs.stop_latched = obs.stop_latched or self.state.stop_latched
        decision = decide(obs, self.state, self.config)
        if not armed and not self.state.stop_latched:
            decision = AIDecision(
                requested_duty_permille=0, reason="OPERATOR_DISARMED",
                attribution="operator_gate", model_output_used=False,
                detail="strict ARM intent is absent or false; shadow demand held at zero",
                observed_at=obs.observed_at, boot_id=obs.boot_id,
                current_mean_c=obs.current_mean_c, forecast_c=obs.forecast_c,
                door_state=obs.door_state, door_attested=obs.door_attested,
                applied_cooling=obs.applied_cooling,
                applied_duty_permille=obs.applied_duty_permille, safety_off=False)
        self.state.requested_duty_permille = decision.requested_duty_permille
        record = {
            "schema": "coldguard.leader.ai_shadow_status.v1",
            "mode": "SHADOW_ONLY",
            "physical_authority": "NONE",
            "actuation": "NONE",
            "observed_at": now.isoformat(),
            "boot_id": obs.boot_id,
            "expected_boot_id": obs.expected_boot_id,
            "armed_intent": armed,
            "decision": decision.as_record(),
            "applied_cooling": obs.applied_cooling,
            "applied_duty_permille": obs.applied_duty_permille,
            "model_task": obs.model_task,
            "forecast_status": obs.forecast_status,
            "observation_error": obs.observation_error,
            "setpoint_c": self.config.setpoint_c,
            "target_band_c": self.config.target_band_c,
            "duty_tiers": list(self.config.duty_tiers),
            "stop_latched": self.state.stop_latched,
            "dispatch": {
                "action": "SHADOW_ONLY", "dispatched": False,
                "would_duty_permille": decision.requested_duty_permille,
            },
            "note": "Requested duty is a shadow decision; no command or actuator authority is created.",
        }
        self._write(record)
        return record

    def _write(self, record: dict) -> None:
        self.report_dir.mkdir(parents=True, exist_ok=True)
        status = self.report_dir / STATUS_FILE_NAME
        descriptor, temporary = tempfile.mkstemp(
            prefix=status.name + ".", suffix=".tmp", dir=self.report_dir)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(record, stream, indent=2, ensure_ascii=True)
                stream.write("\n")
            os.replace(temporary, status)
        finally:
            Path(temporary).unlink(missing_ok=True)


@dataclass(frozen=True)
class SupervisorGrant:
    grant_id: str
    boot_id: str
    profile: str
    expires_at: datetime

    def as_status(self) -> dict:
        return {
            "valid": True,
            "grant_id": self.grant_id,
            "boot_id": self.boot_id,
            "profile": self.profile,
            "expires_at": self.expires_at.isoformat(),
            "error": None,
        }


def read_supervisor_grant(
    path: Path, *, device_id: str | None, expected_boot_id: str | None,
    now: datetime | None = None,
) -> tuple[SupervisorGrant | None, str | None]:
    return _read_supervisor_grant(
        path, device_id=device_id, expected_boot_id=expected_boot_id,
        now=now or datetime.now(timezone.utc),
    )


def _read_supervisor_grant(
    path: Path, *, device_id: str | None, expected_boot_id: str | None, now: datetime,
) -> tuple[SupervisorGrant | None, str | None]:
    """Read and validate the complete v1 grant; every failure is fail-closed."""
    if type(device_id) is not str or not device_id:
        return None, "SUPERVISOR_GRANT_DEVICE_CONFIG_MISSING"
    if type(expected_boot_id) is not str or not expected_boot_id:
        return None, "SUPERVISOR_GRANT_BOOT_CONFIG_MISSING"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "SUPERVISOR_GRANT_MISSING"
    except (OSError, ValueError, TypeError):
        return None, "SUPERVISOR_GRANT_UNREADABLE"
    required = {
        "schema", "source", "device_id", "boot_id", "profile", "grant_id",
        "expires_at", "physical_authority",
    }
    if type(raw) is not dict or set(raw) != required:
        return None, "SUPERVISOR_GRANT_FIELDS"
    for key in required - {"expires_at"}:
        if type(raw[key]) is not str or not raw[key]:
            return None, f"SUPERVISOR_GRANT_{key.upper()}_INVALID"
    if raw["schema"] != SUPERVISOR_GRANT_SCHEMA:
        return None, "SUPERVISOR_GRANT_SCHEMA"
    if raw["source"] != SUPERVISOR_GRANT_SOURCE:
        return None, "SUPERVISOR_GRANT_SOURCE"
    if raw["physical_authority"] != SUPERVISED_AUTHORITY:
        return None, "SUPERVISOR_GRANT_AUTHORITY"
    if raw["device_id"] != device_id:
        return None, "SUPERVISOR_GRANT_DEVICE_MISMATCH"
    if raw["boot_id"] != expected_boot_id:
        return None, "SUPERVISOR_GRANT_BOOT_MISMATCH"
    if raw["profile"] != SUPERVISED_PROFILE:
        return None, "SUPERVISOR_GRANT_PROFILE_MISMATCH"
    if re.fullmatch(r"[0-9a-f]{32}", raw["grant_id"]) is None:
        return None, "SUPERVISOR_GRANT_ID_INVALID"
    if type(raw["expires_at"]) is not str:
        return None, "SUPERVISOR_GRANT_EXPIRY_INVALID"
    try:
        expires_at = datetime.fromisoformat(raw["expires_at"])
    except ValueError:
        return None, "SUPERVISOR_GRANT_EXPIRY_INVALID"
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        return None, "SUPERVISOR_GRANT_EXPIRY_NOT_AWARE"
    if expires_at <= now:
        return None, "SUPERVISOR_GRANT_EXPIRED"
    return SupervisorGrant(
        grant_id=raw["grant_id"], boot_id=raw["boot_id"], profile=raw["profile"],
        expires_at=expires_at,
    ), None


@dataclass
class SupervisedAIState(AIState):
    run_id: str = field(default_factory=lambda: uuid4().hex)
    seq: int = 0
    session_started: bool = False
    last_publish_at: datetime | None = None
    stop_attempted: bool = False
    stop_sent: bool = False
    dead_since: datetime | None = None
    recover_wait_until: datetime | None = None
    recovery_attempts: int = 0
    recovery_exhausted: bool = False


DispatchFn = Callable[[dict, AIObservation, SupervisedAIState], dict]


def _command_fields(
    decision: AIDecision, obs: AIObservation, state: SupervisedAIState, kind: str,
    device_id: str,
) -> dict:
    now = datetime.now(timezone.utc)
    if kind == "STOP":
        cooling, duty = "OFF", None
        reason = STOP_REASON
        prediction_id = None
    else:
        cooling = "ON"
        duty = decision.requested_duty_permille / 1000.0
        reason = f"AI_DEMO_{(obs.boot_id or 'UNKNOWN')[:8]}"
        prediction_id = f"AISEQ:{state.seq + 1}"
    return {
        "schema_version": 1,
        "command_id": str(uuid4()),
        "device_id": device_id,
        "created_at": now,
        "expires_at": now + timedelta(seconds=COMMAND_EXPIRY_S),
        "controller_id": CONTROLLER_ID,
        "policy_version": POLICY_VERSION,
        "reason_code": reason,
        "run_id": state.run_id,
        "prediction_id": prediction_id,
        "action": {"cooling": cooling, "duty": duty},
    }


def _runtime_config() -> tuple[str, str, int, str, str]:
    """Active configuration comes only from the provisioned process environment."""
    env = os.environ
    database_url = env.get("DATABASE_URL")
    host = env.get("MQTT_HOST")
    port_text = env.get("MQTT_PORT")
    password = env.get("MQTT_COMMAND_PASSWORD")
    device_id = env.get("COLDGUARD_DEVICE_ID")
    if not all((database_url, host, port_text, password, device_id)):
        raise RuntimeError("COMMAND_RUNTIME_CONFIG_MISSING")
    try:
        port = int(port_text)
    except (TypeError, ValueError):
        raise RuntimeError("COMMAND_RUNTIME_PORT_INVALID") from None
    if not 1 <= port <= 65535:
        raise RuntimeError("COMMAND_RUNTIME_PORT_INVALID")
    return database_url, host, port, password, device_id


class CanonicalDispatcher:
    """Persistent production command gateway with a non-reconnecting MQTT 5 transport."""

    def __init__(self) -> None:
        from sqlalchemy import create_engine
        from coldguard_backend.command_publisher import PahoCommandTransport
        import paho.mqtt.client as mqtt

        dsn, host, port, password, self.device_id = _runtime_config()
        self.engine = create_engine(
            dsn.replace("postgresql://", "postgresql+psycopg://", 1),
            connect_args={"connect_timeout": 4},
        )
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv5,
            reconnect_on_failure=False,
        )
        self.client.username_pw_set("backend-command", password)
        self.client.connect(host, port, keepalive=30)
        self.client.loop_start()
        self.transport = PahoCommandTransport(self.client, timeout_s=5.0)
        deadline = time.monotonic() + 5.0
        while not self.transport.is_ready() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not self.transport.is_ready():
            raise RuntimeError("COMMAND_TRANSPORT_UNAVAILABLE")

    def dispatch(self, command_fields: dict) -> dict:
        from coldguard_backend.command_authorization import AuthorizedCommandGateway
        from coldguard_backend.contracts import Command

        command = Command.model_validate({**command_fields, "device_id": self.device_id})
        key = uuid4().hex
        gateway = AuthorizedCommandGateway(
            self.engine, self.transport, backend_token=key,
            allowed_devices=frozenset({self.device_id}),
            policy_allows=lambda candidate: candidate == command,
            transport_ready=self.transport.is_ready,
        )
        return gateway.dispatch(command, backend_token=key)


_DISPATCHER: CanonicalDispatcher | None = None


def default_dispatch(
    command_fields: dict, obs: AIObservation, state: SupervisedAIState,
) -> dict:
    del obs, state
    global _DISPATCHER
    if _DISPATCHER is None:
        _DISPATCHER = CanonicalDispatcher()
    return _DISPATCHER.dispatch(command_fields)


def _gate_decision(obs: AIObservation, reason: str, detail: str) -> AIDecision:
    return AIDecision(
        requested_duty_permille=0, reason=reason, attribution="operator_gate",
        model_output_used=False, detail=detail, observed_at=obs.observed_at,
        boot_id=obs.boot_id, current_mean_c=obs.current_mean_c,
        forecast_c=obs.forecast_c, door_state=obs.door_state,
        door_attested=obs.door_attested, applied_cooling=obs.applied_cooling,
        applied_duty_permille=obs.applied_duty_permille, safety_off=True,
    )


class SupervisedAIRunner(ShadowAIRunner):
    """Owner-gated active controller; tests inject both observer and dispatcher."""

    def __init__(
        self, observer: Callable[[], AIObservation], *, dispatch_fn: DispatchFn,
        supervisor_grant_file: Path, expected_boot_id: str,
        config: AIConfig | None = None, report_dir: Path | None = None,
        setpoint_file: Path | None = None, arm_intent_file: Path | None = None,
        fault_clear_dir: Path | None = None,
    ) -> None:
        super().__init__(
            observer, config=config, report_dir=report_dir, setpoint_file=setpoint_file,
            arm_intent_file=arm_intent_file, expected_boot_id=expected_boot_id,
        )
        self.dispatch_fn = dispatch_fn
        self.supervisor_grant_file = Path(supervisor_grant_file)
        self.fault_clear_dir = Path(fault_clear_dir) if fault_clear_dir is not None else None
        self.device_id = os.environ.get("COLDGUARD_DEVICE_ID", "")
        self.armed = False
        self.state = SupervisedAIState()
        self._fresh_arm_required = False
        self._last_clear_request_id: str | None = None
        self._fault_latched_at: float | None = None

    def _apply_confirmed_clear(
        self, obs: AIObservation, armed: bool, now: datetime,
    ) -> dict:
        info = {"configured": self.fault_clear_dir is not None, "cleared": False}
        if not self.state.stop_latched:
            return info
        if armed:
            info["error"] = "DISARM_REQUIRED"
            return info
        if self.fault_clear_dir is None:
            info["error"] = "FAULT_CLEAR_NOT_CONFIGURED"
            return info
        try:
            from integration.fault_clear import status as clear_status
        except Exception as exc:  # noqa: BLE001 - optional integration fails closed
            info["error"] = f"FAULT_CLEAR_MODULE_UNAVAILABLE:{type(exc).__name__}"
            return info
        try:
            record = clear_status(self.fault_clear_dir)
        except Exception as exc:  # noqa: BLE001 - status failure cannot clear a latch
            info["error"] = f"FAULT_CLEAR_STATUS_FAILED:{type(exc).__name__}"
            return info
        if type(record) is not dict:
            info["error"] = "FAULT_CLEAR_STATUS_INVALID"
            return info
        result = record.get("last_result")
        if type(result) is not dict:
            info["error"] = "FAULT_CLEAR_NOT_CONFIRMED"
            return info
        request_id = result.get("request_id")
        completed = result.get("completed_at")
        info.update({
            "request_id": request_id if type(request_id) is str else None,
            "status": result.get("status") if type(result.get("status")) is str else None,
            "boot_id": result.get("boot_id") if type(result.get("boot_id")) is str else None,
        })
        valid = (
            record.get("reason") != "UNAVAILABLE"
            and record.get("pending_request_id") is None
            and result.get("status") == "CONFIRMED"
            and type(request_id) is str and bool(request_id)
            and request_id != self._last_clear_request_id
            and type(result.get("boot_id")) is str
            and result["boot_id"] == obs.boot_id
            and type(record.get("boot_id")) is str
            and record["boot_id"] == obs.boot_id
            and type(obs.boot_id) is str
            and obs.boot_id == self.expected_boot_id
            and obs.expected_boot_id == self.expected_boot_id
            and obs.frame_fresh
            and type(obs.frame_age_s) in (int, float)
            and math.isfinite(obs.frame_age_s)
            and 0 <= obs.frame_age_s <= self.config.max_frame_age_s
            and not obs.observation_error
            and obs.fault_latched is False
            and obs.stop_latched is False
            and obs.applied_cooling == "OFF"
            and type(obs.applied_duty_permille) is int
            and obs.applied_duty_permille == 0
            and type(completed) in (int, float)
            and math.isfinite(completed)
            and self._fault_latched_at is not None
            and self._fault_latched_at <= completed <= now.timestamp()
        )
        if not valid:
            info["error"] = "FAULT_CLEAR_NOT_CONFIRMED"
            return info
        self._last_clear_request_id = request_id
        self._fault_latched_at = None
        self.state = SupervisedAIState()
        self._fresh_arm_required = True
        info["cleared"] = True
        info["error"] = None
        return info

    @staticmethod
    def _puback(result: object) -> bool:
        return (
            type(result) is dict
            and type(result.get("outcome")) is str
            and result["outcome"].lower() == "puback"
        )

    def _latch_dispatch_failure(self) -> None:
        if not self.state.stop_latched:
            self._fault_latched_at = datetime.now(timezone.utc).timestamp()
        self.state.stop_latched = True

    def _reset_session_for_restart(self) -> None:
        self.state.session_started = False
        self.state.stop_attempted = False
        self.state.stop_sent = False
        self.state.last_publish_at = None
        self.state.dead_since = None
        self.state.run_id = uuid4().hex
        self.state.seq = 0

    def _publish(self, decision: AIDecision, obs: AIObservation, kind: str) -> dict:
        if kind == "STOP":
            self.state.stop_attempted = True
        fields = _command_fields(decision, obs, self.state, kind, self.device_id)
        try:
            result = self.dispatch_fn(fields, obs, self.state)
        except Exception as exc:  # noqa: BLE001 - ambiguous dispatch is never retried
            error = f"{type(exc).__name__}: dispatch failed"
            self._latch_dispatch_failure()
            if kind != "STOP" and self.state.session_started and not self.state.stop_attempted:
                self._publish(decision, obs, "STOP")
            return {
                "action": "DISPATCH_FAILED", "dispatched": False, "kind": kind,
                "error": error, "stop_latched": True,
            }
        if not self._puback(result):
            self._latch_dispatch_failure()
            if kind != "STOP" and self.state.session_started and not self.state.stop_attempted:
                self._publish(decision, obs, "STOP")
            return {
                "action": "DISPATCH_FAILED", "dispatched": False, "kind": kind,
                "result": result, "error": "NON_PUBACK_RESULT", "stop_latched": True,
            }
        if kind == "STOP":
            self.state.stop_sent = True
            self.state.session_started = False
        else:
            self.state.session_started = True
            self.state.seq += 1
            self.state.last_publish_at = datetime.now(timezone.utc)
        return {
            "action": "DISPATCHED", "dispatched": True, "kind": kind,
            "result": result, "seq": fields["prediction_id"],
            "reason_code": fields["reason_code"],
            "expires_at": fields["expires_at"].isoformat(),
        }

    def tick(self) -> dict:
        now = datetime.now(timezone.utc)
        self._apply_setpoint()
        was_armed = self.armed
        armed = self._armed()
        arm_edge = armed and not was_armed
        self.armed = armed
        if not armed:
            self.state.dead_since = None
            self.state.recover_wait_until = None
            self.state.recovery_attempts = 0
            self.state.recovery_exhausted = False
        effective_armed = armed
        if self._fresh_arm_required:
            if arm_edge:
                self._fresh_arm_required = False
            else:
                effective_armed = False
        grant, grant_error = _read_supervisor_grant(
            self.supervisor_grant_file, device_id=self.device_id,
            expected_boot_id=self.expected_boot_id, now=now,
        )
        try:
            obs = self.observer()
        except Exception as exc:  # noqa: BLE001 - observation failure is fail-closed
            obs = AIObservation(
                observed_at=now, expected_boot_id=self.expected_boot_id,
                observation_error=f"{type(exc).__name__}: observation failed",
            )
        # Latch bookkeeping belongs to the host, not to an observer-owned object.
        obs = replace(obs)
        obs.expected_boot_id = self.expected_boot_id
        fault_clear = self._apply_confirmed_clear(obs, effective_armed, now)
        if self.state.stop_latched:
            obs.stop_latched = True
        decision = decide(obs, self.state, self.config)
        if decision.reason in ("FAULT_STOP", "STOP_LATCHED") or obs.fault_latched or obs.stop_latched:
            if not self.state.stop_latched:
                self._fault_latched_at = now.timestamp()
            self.state.stop_latched = True
            obs.stop_latched = True
        elif grant is None:
            decision = _gate_decision(
                obs, "SUPERVISOR_GRANT_REQUIRED", grant_error or "supervisor grant refused",
            )
        elif not effective_armed:
            decision = _gate_decision(
                obs, "OPERATOR_DISARMED",
                "valid supervisor grant and strict ARM intent are both required",
            )
        self.state.requested_duty_permille = decision.requested_duty_permille

        if self.state.stop_latched:
            if self.state.session_started and not self.state.stop_attempted:
                dispatch = self._publish(decision, obs, "STOP")
            else:
                dispatch = {"action": "NONE", "dispatched": False, "why": "STOP_LATCHED"}
        elif grant is None or not effective_armed:
            if self.state.session_started and not self.state.stop_attempted:
                dispatch = self._publish(decision, obs, "STOP")
                if dispatch["action"] == "DISPATCHED":
                    self._reset_session_for_restart()
            else:
                dispatch = {
                    "action": "NONE", "dispatched": False,
                    "why": decision.reason,
                }
        elif decision.reason in HARD_FAIL_OFF_REASONS:
            if self.state.session_started and not self.state.stop_attempted:
                dispatch = self._publish(decision, obs, "STOP")
                if dispatch["action"] == "DISPATCHED":
                    self._reset_session_for_restart()
            else:
                dispatch = {"action": "NONE", "dispatched": False, "why": decision.reason}
        else:
            want_cooling = (
                decision.requested_duty_permille > 0
                and obs.boot_id == self.expected_boot_id
            )
            device_off = obs.applied_cooling == "OFF"
            if (want_cooling and device_off and self.state.session_started
                    and self.state.recover_wait_until is None):
                if self.state.dead_since is None:
                    self.state.dead_since = now
            else:
                self.state.dead_since = None

            if self.state.recovery_exhausted:
                dispatch = {"action": "NONE", "dispatched": False, "why": "RECOVERY_EXHAUSTED"}
            elif self.state.recover_wait_until is not None:
                if now < self.state.recover_wait_until:
                    dispatch = {
                        "action": "NONE", "dispatched": False,
                        "why": "RECOVERY_COOLDOWN_WAIT",
                    }
                elif decision.requested_duty_permille > 0:
                    self.state.recover_wait_until = None
                    dispatch = self._publish(decision, obs, "START")
                else:
                    self.state.recover_wait_until = None
                    dispatch = {"action": "NONE", "dispatched": False, "why": "RECOVERY_NO_DEMAND"}
            elif (self.state.dead_since is not None
                  and (now - self.state.dead_since).total_seconds() >= RECOVERY_DETECT_S):
                if self.state.recovery_attempts >= MAX_RECOVERIES:
                    self.state.recovery_exhausted = True
                    dispatch = {"action": "NONE", "dispatched": False, "why": "RECOVERY_EXHAUSTED"}
                else:
                    dispatch = self._publish(decision, obs, "STOP")
                    if dispatch["action"] == "DISPATCHED":
                        self._reset_session_for_restart()
                        self.state.recovery_attempts += 1
                        self.state.recover_wait_until = now + timedelta(seconds=RECOVERY_COOLDOWN_WAIT_S)
            elif self.state.session_started:
                dispatch = self._publish(decision, obs, "UPDATE")
            elif decision.requested_duty_permille > 0:
                dispatch = self._publish(decision, obs, "START")
            else:
                dispatch = {
                    "action": "NONE", "dispatched": False,
                    "why": "NO_SESSION_WAIT", "reason": decision.reason,
                }

        record = {
            "schema": "coldguard.leader.ai_supervised_active_status.v1",
            "classification": "EXPERIMENTAL_DEMO_ONLY",
            "mode": "SUPERVISED_ACTIVE",
            "physical_authority": SUPERVISED_AUTHORITY,
            "actuation": "COMMAND_GATEWAY",
            "observed_at": now.isoformat(),
            "boot_id": obs.boot_id,
            "expected_boot_id": obs.expected_boot_id,
            "armed_intent": armed,
            "supervisor_grant": grant.as_status() if grant else {
                "valid": False, "grant_id": None, "boot_id": None, "profile": None,
                "expires_at": None, "error": grant_error,
            },
            "decision": decision.as_record(),
            "applied_feedback": {
                "cooling": obs.applied_cooling,
                "duty_permille": obs.applied_duty_permille,
            },
            "applied_cooling": obs.applied_cooling,
            "applied_duty_permille": obs.applied_duty_permille,
            "model_task": obs.model_task,
            "forecast_status": obs.forecast_status,
            "observation_error": obs.observation_error,
            "observation_errors": [obs.observation_error] if obs.observation_error else [],
            "setpoint_c": self.config.setpoint_c,
            "target_band_c": self.config.target_band_c,
            "duty_tiers": list(self.config.duty_tiers),
            "session": {
                "run_id": self.state.run_id,
                "session_started": self.state.session_started,
                "seq": self.state.seq,
                "lease_ttl_ms": LEASE_TTL_MS,
                "command_ttl_s": COMMAND_EXPIRY_S,
                "last_publish_at": (
                    self.state.last_publish_at.isoformat()
                    if self.state.last_publish_at else None
                ),
                "stop_latched": self.state.stop_latched,
                "stop_attempted": self.state.stop_attempted,
                "stop_sent": self.state.stop_sent,
                "dead_since": self.state.dead_since.isoformat() if self.state.dead_since else None,
                "recover_wait_until": (
                    self.state.recover_wait_until.isoformat()
                    if self.state.recover_wait_until else None
                ),
                "recovery_attempts": self.state.recovery_attempts,
                "recovery_exhausted": self.state.recovery_exhausted,
            },
            "dispatch": dispatch,
            "fault_clear": fault_clear,
            "note": (
                "EXPERIMENTAL_DEMO_ONLY. PUBACK is broker evidence, not applied cooling; "
                "applied cooling/duty is separate observer feedback. Supervisor grant and "
                "strict ARM intent are independent gates."
            ),
        }
        self._write(record)
        return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Experimental ColdGuard AI controller")
    parser.add_argument("--mode", choices=("shadow-only", "supervised-active"),
                        default="shadow-only")
    parser.add_argument("--observe-url", default="http://127.0.0.1:8090")
    parser.add_argument("--expected-boot", default=None)
    parser.add_argument("--supervisor-grant-file", default=None)
    parser.add_argument("--fault-clear-dir", default=None)
    parser.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR))
    parser.add_argument("--setpoint", type=float, default=SETPOINT_C)
    parser.add_argument("--interval-s", type=float, default=0.5)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if not math.isfinite(args.setpoint) or not SETPOINT_MIN_C <= args.setpoint <= SETPOINT_MAX_C:
        parser.error("setpoint must be within 5-40 C")
    if args.interval_s <= 0:
        parser.error("interval must be positive")
    expected_boot = args.expected_boot or os.environ.get("CG_EXPECTED_BOOT_ID")
    if args.mode == "supervised-active":
        if not args.expected_boot:
            parser.error("--mode supervised-active requires --expected-boot")
        if not args.supervisor_grant_file:
            parser.error("--mode supervised-active requires --supervisor-grant-file")
        if not os.environ.get("COLDGUARD_DEVICE_ID"):
            parser.error("--mode supervised-active requires COLDGUARD_DEVICE_ID")
        if args.interval_s > 1.0:
            parser.error("supervised-active interval must be <= 1.0 s for the 3000 ms lease")
    observer = dashboard_observer(args.observe_url, expected_boot)
    if args.mode == "shadow-only":
        runner = ShadowAIRunner(
            observer, config=AIConfig(setpoint_c=args.setpoint),
            report_dir=Path(args.report_dir), expected_boot_id=expected_boot,
        )
    else:
        runner = SupervisedAIRunner(
            observer, dispatch_fn=default_dispatch,
            supervisor_grant_file=Path(args.supervisor_grant_file),
            expected_boot_id=expected_boot, config=AIConfig(setpoint_c=args.setpoint),
            report_dir=Path(args.report_dir),
            fault_clear_dir=Path(args.fault_clear_dir) if args.fault_clear_dir else None,
        )
    try:
        while True:
            record = runner.tick()
            print(json.dumps(record, ensure_ascii=True), flush=True)
            if args.once:
                return 0
            time.sleep(args.interval_s)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
