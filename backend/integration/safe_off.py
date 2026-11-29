"""Request one canonical STOP and require fresh electrical OFF evidence."""

from __future__ import annotations

import argparse
import json
import math
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

from coldguard_backend.command_authorization import AuthorizedCommandGateway
from coldguard_backend.command_factory import build_safe_off_command
from coldguard_backend.command_publisher import PahoCommandTransport

CURRENT_OFF_THRESHOLD_A = 0.1
FRESH_WINDOW_S = 15.0
BROKER_CONNECT_TIMEOUT_S = 5.0
ACK_TIMEOUT_S = 12.0
EVIDENCE_TIMEOUT_S = 3.0
DB_CONNECT_TIMEOUT_S = 4.0
SAFE_OFF_COMMAND_TTL_S = 120


def _psycopg_url(url: str) -> str:
    return url.replace("postgresql+psycopg", "postgresql")


def _sqlalchemy_url(url: str) -> str:
    return url.replace("postgresql://", "postgresql+psycopg://")


def latest_evidence(cfg: dict) -> dict | None:
    # The telemetry REST projection omits the persisted twin admission decision.
    try:
        with psycopg_connect(cfg["database_url"]) as connection:
            row = connection.execute(
                "SELECT backend_received_at, cooling_current_a, applied_cooling, "
                "applied_duty, electrical_quality, twin_eligible, device_id, boot_id, seq, "
                "serial_source ->> 'gateway_received_at' FROM telemetry "
                "WHERE device_id=%s ORDER BY id DESC LIMIT 1",
                (cfg["device_id"],),
            ).fetchone()
        if row:
            return {
                "source": "database",
                "at": row[0].isoformat() if row[0] else None,
                "current_a": row[1],
                "cooling": row[2],
                "duty": row[3],
                "electrical_quality": row[4],
                "twin_eligible": row[5],
                "device_id": row[6],
                "boot_id": row[7],
                "seq": row[8],
                "gateway_received_at": row[9],
            }
    except Exception:
        pass
    return None


def _gateway_session(cfg: dict) -> dict | None:
    from scripts.watch_gateway_session import read_gateway_session

    path = cfg.get("session_file")
    session = read_gateway_session(Path(path), cfg["device_id"]) if path else None
    if session is None:
        return None
    captured_at = _aware(session.get("captured_at"))
    updated_at = _aware(session.get("updated_at"))
    if captured_at is None or updated_at is None or captured_at > updated_at:
        return None
    return {key: session[key] for key in ("device_id", "boot_id", "capture_id", "epoch", "captured_at")}


def request_safe_off(cfg: dict) -> dict:
    import paho.mqtt.client as mqtt
    from sqlalchemy import create_engine

    database_url = cfg.get("database_url")
    password = cfg.get("backend_command_password")
    if not database_url or not password:
        return {"dispatched": False, "reason": "command database or broker principal is not configured"}
    token = secrets.token_hex(24)
    command = build_safe_off_command(
        cfg["device_id"], ttl_s=SAFE_OFF_COMMAND_TTL_S,
        policy_version="portable-stop-safe-1", reason_code="PORTABLE_STOP_SAFE_OFF",
    )
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv5)
    client.reconnect_on_failure = False
    client._reconnect_on_failure = False
    client.username_pw_set("backend-command", password)
    client.connect(cfg["broker_host"], int(cfg["broker_port"]), keepalive=30)
    client.loop_start()
    try:
        deadline = time.monotonic() + BROKER_CONNECT_TIMEOUT_S
        while not client.is_connected() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not client.is_connected():
            return {"dispatched": False, "reason": "broker CONNECT failed"}
        transport = PahoCommandTransport(client)
        published_at = None
        session = None

        def publish_stop(topic, payload, qos, retain):
            nonlocal published_at, session
            session = _gateway_session(cfg)
            published_at = datetime.now(timezone.utc)
            return transport(topic, payload, qos, retain)

        gateway = AuthorizedCommandGateway(
            create_engine(_sqlalchemy_url(_psycopg_url(database_url))),
            publish_stop,
            backend_token=token,
            allowed_devices=frozenset({cfg["device_id"]}),
            policy_allows=lambda item: item.action.cooling == "OFF" and item.action.duty is None,
            transport_ready=transport.is_ready,
        )
        outcome = gateway.dispatch(command, backend_token=token)
        dispatched = published_at is not None and outcome.get("outcome") in {"puback", "unknown", "timeout"}
        ack = None
        deadline = time.monotonic() + ACK_TIMEOUT_S
        while dispatched and session is not None and time.monotonic() < deadline:
            try:
                with psycopg_connect(database_url) as connection:
                    row = connection.execute(
                        "SELECT device_status, reason_code, output_stage, backend_received_at "
                        "FROM command_acks WHERE command_id=%s AND topic_device_id=%s "
                        "AND payload_device_id=%s AND boot_id=%s AND validity='VALID' "
                        "AND backend_received_at >= %s AND backend_received_at <= %s "
                        "ORDER BY id DESC LIMIT 1",
                        (command.command_id, cfg["device_id"], cfg["device_id"],
                         session["boot_id"], published_at, datetime.now(timezone.utc)),
                    ).fetchone()
            except Exception:
                # Preserve the publication result even if the ACK store is unavailable.
                break
            if row:
                ack = {
                    "device_status": row[0], "reason_code": row[1], "output_stage": row[2],
                    "backend_received_at": row[3].isoformat(),
                }
                break
            time.sleep(0.5)
        return {
            "dispatched": dispatched,
            "command_id": command.command_id,
            "dispatch": {key: str(value) for key, value in outcome.items() if key != "command"},
            "device_ack": ack,
            "published_at": published_at.isoformat() if published_at is not None else None,
            "gateway_session": session,
        }
    finally:
        client.loop_stop()
        client.disconnect()


def psycopg_connect(database_url: str):
    import psycopg

    return psycopg.connect(_psycopg_url(database_url), connect_timeout=DB_CONNECT_TIMEOUT_S)


def _aware(value) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.utcoffset() is not None else None


def _timestamp_failure(
    stamp: datetime | None, *, now: datetime, requested_at: datetime | None,
) -> str | None:
    if stamp is None:
        return "evidence timestamp is missing or not timezone-aware"
    if not 0 <= (now - stamp).total_seconds() <= FRESH_WINDOW_S:
        return "evidence is stale or future-dated"
    if requested_at is not None and stamp < requested_at:
        return "evidence predates the STOP request"
    return None


def assess_electrical_off(
    evidence: dict | None,
    *,
    now: datetime | None = None,
    requested_at: datetime | None = None,
) -> dict:
    current = evidence.get("current_a") if isinstance(evidence, dict) else None
    if (type(current) not in (int, float) or current < 0
            or (type(current) is float and not math.isfinite(current))):
        return {"verdict": "SAFE_OFF_REQUESTED_NO_EVIDENCE", "electrical_off_verified": False,
                "reason": "current measurement is missing or invalid"}
    if (evidence.get("electrical_quality") != "VALID"
            or evidence.get("twin_eligible") is not True):
        return {"verdict": "SAFE_OFF_REQUESTED_NO_EVIDENCE", "electrical_off_verified": False,
                "reason": "electrical evidence is not validated or twin-eligible"}
    current_time = _aware(now) if now is not None else datetime.now(timezone.utc)
    request_time = _aware(requested_at) if requested_at is not None else None
    if current_time is None or request_time is None and requested_at is not None:
        return {"verdict": "SAFE_OFF_REQUESTED_NO_FRESH_EVIDENCE", "electrical_off_verified": False,
                "reason": "evidence timestamp is missing or not timezone-aware"}
    if failure := _timestamp_failure(_aware(evidence.get("at")), now=current_time, requested_at=request_time):
        return {"verdict": "SAFE_OFF_REQUESTED_NO_FRESH_EVIDENCE", "electrical_off_verified": False,
                "reason": failure}
    if (("cooling" in evidence and evidence.get("cooling") != "OFF")
            or ("duty" in evidence and evidence.get("duty") != 0)):
        return {"verdict": "SAFE_OFF_REQUESTED_EVIDENCE_NOT_OFF", "electrical_off_verified": False,
                "reason": "applied state contradicts electrical OFF"}
    if current < CURRENT_OFF_THRESHOLD_A:
        return {"verdict": "SAFE_OFF_VERIFIED", "electrical_off_verified": True,
                "reason": "fresh current is below the configured OFF threshold"}
    return {"verdict": "SAFE_OFF_REQUESTED_EVIDENCE_NOT_OFF", "electrical_off_verified": False,
            "reason": "fresh current is not below the configured OFF threshold"}


def assess_applied_off(evidence: dict | None) -> dict:
    if not isinstance(evidence, dict):
        return {"stop_applied": False, "reason": "applied state is unavailable"}
    duty = evidence.get("duty")
    if evidence.get("cooling") != "OFF" or type(duty) not in (int, float) or duty != 0:
        return {"stop_applied": False, "reason": "fresh applied state is not OFF/0"}
    return {"stop_applied": True, "reason": "device reports fresh post-request applied OFF/0"}


def _evidence_failure(
    evidence: dict | None, *, session: dict, published_at: datetime, now: datetime,
) -> str | None:
    if not isinstance(evidence, dict) or evidence.get("twin_eligible") is not True:
        return "telemetry is missing or not twin-eligible"
    if (evidence.get("device_id") != session["device_id"]
            or evidence.get("boot_id") != session["boot_id"]
            or type(evidence.get("seq")) is not int or evidence["seq"] < 0):
        return "telemetry identity does not match the STOP gateway session"
    received_at = _aware(evidence.get("at"))
    if failure := _timestamp_failure(received_at, now=now, requested_at=published_at):
        return failure
    observed_at = _aware(evidence.get("gateway_received_at"))
    captured_at = _aware(session["captured_at"])
    if (observed_at is None or captured_at is None or not (
            captured_at <= published_at < observed_at <= received_at
            and (now - observed_at).total_seconds() <= FRESH_WINDOW_S)):
        return "gateway observation is not fresh post-publication evidence in the STOP session"
    return None


def run_safe_off(cfg: dict, *, now: datetime | None = None) -> tuple[dict, int]:
    requested_at = _aware(now) if now is not None else datetime.now(timezone.utc)
    if requested_at is None:
        raise ValueError("now must be timezone-aware")
    result: dict = {"requested_at": requested_at.isoformat()}
    try:
        result["safe_off"] = request_safe_off(cfg)
    except Exception as exc:
        result["safe_off"] = {"dispatched": False, "reason": type(exc).__name__}
    request = result["safe_off"]
    result["stop_requested"] = request.get("dispatched") is True
    session = request.get("gateway_session")
    published_at = _aware(request.get("published_at"))
    deadline = time.monotonic() + (EVIDENCE_TIMEOUT_S if now is None else 0.0)
    while True:
        evidence = latest_evidence(cfg)
        assessment_now = requested_at if now is not None else datetime.now(timezone.utc)
        valid_publication = (
            result["stop_requested"] and published_at is not None and published_at <= assessment_now
        )
        same_session = isinstance(session, dict) and session == _gateway_session(cfg)
        if not valid_publication:
            failure = "STOP publication was not established"
            break
        if not same_session:
            failure = "STOP gateway session is unavailable or changed"
            break
        failure = _evidence_failure(evidence, session=session, published_at=published_at, now=assessment_now)
        if failure is None or time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    result["electrical_evidence"] = evidence
    ack = request.get("device_ack")
    ack_at = _aware(ack.get("backend_received_at")) if isinstance(ack, dict) else None
    result["stop_accepted"] = bool(
        valid_publication and same_session and ack_at is not None
        and published_at <= ack_at <= assessment_now and ack.get("device_status") == "ACCEPTED"
    )
    if failure:
        result.update({
            "stop_applied": False, "reason": failure, "electrical_off_verified": False,
            "verdict": "SAFE_OFF_REQUESTED_NO_FRESH_EVIDENCE",
        })
    else:
        applied = assess_applied_off(evidence)
        result["stop_applied"] = applied["stop_applied"]
        if applied["stop_applied"]:
            result.update(assess_electrical_off(evidence, now=assessment_now, requested_at=published_at))
        else:
            result.update({
                "reason": applied["reason"], "electrical_off_verified": False,
                "verdict": "SAFE_OFF_REQUESTED_EVIDENCE_NOT_OFF",
            })
    return result, 0 if result["electrical_off_verified"] else 2


def _runtime_config() -> dict:
    from integration.runtime_config import resolve_runtime_config, runtime_paths

    config = resolve_runtime_config()
    database_url = os.environ.get("DATABASE_URL")
    password = os.environ.get("MQTT_COMMAND_PASSWORD")
    if not database_url or not password:
        raise RuntimeError("SAFE_OFF_RUNTIME_CONFIG_MISSING")
    return {
        "device_id": config.device_id,
        "database_url": database_url,
        "backend_command_password": password,
        "broker_host": config.broker_host,
        "broker_port": config.broker_port,
        "session_file": runtime_paths()["session"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Request canonical STOP and verify electrical OFF")
    parser.parse_args(argv)
    try:
        cfg = _runtime_config()
    except Exception as exc:
        print(json.dumps({"verdict": "SAFE_OFF_CONFIG_UNAVAILABLE", "error": type(exc).__name__}))
        return 2
    result, exit_code = run_safe_off(cfg)
    print(json.dumps(result, indent=2, ensure_ascii=True, default=str))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
