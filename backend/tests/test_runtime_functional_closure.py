"""Provider-gated runtime closure proof with real DB/MQTT and a fake serial device."""

from __future__ import annotations

from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from queue import Queue
import threading
import time
from uuid import uuid4

import paho.mqtt.client as mqtt
import pytest
from sqlalchemy import delete, select

from coldguard_backend import command_store as cs
from coldguard_backend.ack_consumer import AckConsumer
from coldguard_backend.ingest import ingest_message
from coldguard_backend.normalized_store import telemetry
from coldguard_backend.raw_store import telemetry_raw
from coldguard_backend.twin_store import device_twin
from integration import supervised_ai_controller as controller
from integration import dashboard_server as dashboard
from integration import gateway_downlink as downlink
from integration import live_inference as inference
from integration.supervised_profile import TEC1000, expected_limits
from scripts import serial_mqtt_gateway as gateway
from tests.command_testkit import cleanup_commands, db_engine  # noqa: F401
from tests.mqtt_testkit import command_password, has_test_db, has_test_mqtt, make_test_config, mqtt_params, wait_for
from tests.test_live_inference import complete_unit_row
from tests.test_serial_gateway_downlink import (
    AUTH, BOOT, FakeWriter, _commissioning_telemetry, _continuous_profile_frames,
)

WORKTREE = Path(__file__).resolve().parents[2]
MODEL_DIR = WORKTREE / "ml" / "models" / "temperature-forecast-60s-demo"
BOOT_ID = "abcd0123"
CAPTURE_TOKEN = "0123abcd"
needs_providers = pytest.mark.skipif(
    not (has_test_db() and has_test_mqtt()),
    reason="requires disposable PostgreSQL and Mosquitto",
)


def _json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def _client(user: str, password: str, client_id: str) -> tuple[mqtt.Client, threading.Event]:
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id,
                         protocol=mqtt.MQTTv5, reconnect_on_failure=False)
    client.username_pw_set(user, password)
    connected = threading.Event()
    client.on_connect = lambda *args: connected.set()
    params = mqtt_params()
    client.connect(params["host"], params["port"], keepalive=30)
    client.loop_start()
    assert connected.wait(10), "MQTT connect timeout"
    return client, connected


class RelayPublisher:
    def __init__(self, client: mqtt.Client):
        self.client = client

    def publish(self, topic: str, payload: bytes) -> None:
        info = self.client.publish(topic, payload, qos=1, retain=False)
        info.wait_for_publish(timeout=10)
        assert info.is_published()


class FakeSerialDevice(FakeWriter):
    def __init__(self):
        super().__init__()
        self.results = deque()

    def __call__(self, line: str) -> None:
        super().__call__(line)
        if line.startswith("AISTART "):
            duty = line.split()[1]
            self.results.append(
                f"#CG TEC event=AISTART result=OK reason=AI_DEMO state=COOLING "
                f"device_id={self.device_id} boot_id={BOOT_ID} boot_count=7 "
                f"uptime_ms=2000100 duty={duty}".encode()
            )
        elif line.startswith("AILEASE "):
            _, seq, duty, _lease = line.split()
            self.results.append(
                f"#CG TEC event=AILEASE result=APPLIED reason=AI_DEMO state=COOLING "
                f"device_id={self.device_id} boot_id={BOOT_ID} boot_count=7 "
                f"uptime_ms=2000200 duty={duty}".encode()
            )
        elif line == "STOP":
            self.results.append(
                f"#CG TEC event=STOP result=STOPPED state=COOLDOWN device_id={self.device_id} "
                f"boot_id={BOOT_ID} boot_count=7 uptime_ms=2000300 duty=0".encode()
            )

    def drain(self, bridge) -> None:
        while self.results:
            bridge.note_frame(self.results.popleft(), observed_at=datetime.now(timezone.utc))


def _profile_frames(device: str) -> list[bytes]:
    boot = BOOT_ID
    config = (
        f"#CG LEADER_CONFIG boot_id={boot} requested_duty_permille=1000 "
        "compiled_supervised_limits=1 compiled_leader_hw=1 compiled_output_stage=1 "
        "compiled_hw_gates=1 compiled_actuator_enable=1 cold_probe_required=0 continuous_allowed=1"
    ).encode()
    limits = [
        (f"#CG LEADER_LIMIT boot_id={boot} index={index}/6 name={name} "
         f"state=RESOLVED value={value} unit={unit}").encode()
        for index, (name, unit, value) in enumerate(expected_limits(TEC1000), 1)
    ]
    return [config, *limits]


def _telemetry_payload(device: str, seq: int, *, cooling: str, duty: int,
                       state: str, current: float = 0.0) -> bytes:
    frame = _commissioning_telemetry(
        device_id=device, boot_id=BOOT_ID, boot_count=7, seq=seq,
        uptime_ms=1_000_000 + seq * 1000, tec_state=state,
        cooling_applied=cooling, pwm_duty=duty, current_a=current,
        voltage_v=11.9, power_w=round(11.9 * current, 3),
        fault_code="0x00000000", thermal_quality="VALID", electrical_quality="VALID",
    )
    return gateway.translate(
        frame, topic=f"coldguard/{device}/telemetry",
        gateway_received_at=datetime.now(timezone.utc), replay=False,
    )


def _command_status(engine, command_id: str) -> str:
    with engine.connect() as connection:
        row = cs.get_command(connection, command_id)
        return row["status"] if row else "MISSING"


@needs_providers
def test_real_model_command_mqtt_gateway_ack_ingestion_twin_dashboard(db_engine, monkeypatch, tmp_path):
    device = "coldguard-001"
    topic = f"coldguard/{device}/telemetry"
    params = mqtt_params()
    cleanup_commands(db_engine, device)
    try:
        with db_engine.begin() as connection:
            connection.execute(telemetry.delete().where(telemetry.c.device_id == device))
            connection.execute(telemetry_raw.delete().where(telemetry_raw.c.device_id == device))
            connection.execute(device_twin.delete().where(device_twin.c.device_id == device))

        rows = [complete_unit_row(float(t), boot_id=BOOT_ID, t1_c=25.0,
                                  t3_c=24.0, seq=index)
                for index, t in enumerate(range(90), 1)]
        rows[-1] = replace(rows[-1], seq=10)
        prediction = inference.live_prediction(
            device, rows=rows, now=rows[-1].received_at, model_dir=MODEL_DIR,
            expected_boot_id=BOOT_ID, source="UNIT_FIXTURE",
        )
        assert prediction["forecast_status"] == "OK_EXPERIMENTAL_DEMO", prediction
        assert prediction["release_eligibility"] == "EXPERIMENTAL_DEMO_ONLY"

        for name, value in {
            "DATABASE_URL": os.environ["COLDGUARD_TEST_DATABASE_URL"],
            "MQTT_HOST": params["host"], "MQTT_PORT": str(params["port"]),
            "MQTT_COMMAND_PASSWORD": command_password(), "COLDGUARD_DEVICE_ID": device,
        }.items():
            monkeypatch.setenv(name, value)

        consumer = AckConsumer.from_config(make_test_config(
            mqtt_user=params["backend_user"], mqtt_password=params["backend_password"]))
        consumer.start()
        command_client, _ = _client(params["device_user"], params["device_password"],
                                    f"runtime-gateway-{uuid4().hex[:8]}")
        commands: Queue[bytes] = Queue()
        subscribed = threading.Event()

        def on_message(_client, _userdata, message):
            commands.put(message.payload)

        command_client.on_message = on_message
        command_client.subscribe(f"coldguard/{device}/command", qos=1)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if command_client.is_connected():
                break
            time.sleep(0.05)
        time.sleep(0.2)

        dispatcher = controller.CanonicalDispatcher()
        writer = FakeSerialDevice()
        writer.device_id = device
        bridge = downlink.DownlinkBridge(
            device, write_line=writer, publisher=RelayPublisher(command_client),
            device_envelope=True, auto_sync=False, profile=TEC1000,
            dashboard_ai=True, usb_identity="303a:1001:runtime-fake", epoch=1,
            arm_intent_file=tmp_path / "arm.json", supervisor_grant_validator=lambda boot: boot == BOOT_ID,
        )
        boot = BOOT.replace(b"coldguard-001", device.encode()).replace(b"boot_count=7", b"boot_count=7")
        auth = AUTH
        bridge.note_frame(boot)
        bridge.note_frame(auth)
        for frame in _profile_frames(device):
            bridge.note_frame(frame)
        initial = _telemetry_payload(device, 10, cooling="OFF", duty=0, state="OFF")
        bridge.note_telemetry(json.loads(initial), read_at=time.monotonic())

        grant = tmp_path / "grant.json"
        arm = tmp_path / "arm.json"
        _json(grant, {
            "schema": controller.SUPERVISOR_GRANT_SCHEMA,
            "source": controller.SUPERVISOR_GRANT_SOURCE,
            "device_id": device, "boot_id": BOOT_ID, "profile": "TEC1000",
            "grant_id": "b" * 32,
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "physical_authority": "GATEWAY",
        })
        _json(arm, {"armed": True, "source": "OPERATOR_INTENT", "physical_authority": "NONE"})
        applied = {"cooling": "OFF", "duty_permille": 0}
        live_seq = 10

        def observe():
            return controller.observation_from_payloads(
                {
                    "telemetry": {"boot_id": BOOT_ID, "seq": live_seq,
                                  "actuation": {"cooling": applied["cooling"],
                                                "duty": applied["duty_permille"] / 1000},
                                  "fault_code": "0x00000000", "tec_state": applied["cooling"]},
                    "door": {"state": "CLOSED", "attested_this_boot": True,
                             "device_door_quality": "VALID"},
                    "frame_age_s": 0.1,
                },
                {**prediction, "anchor_seq": live_seq, "frame_age_s": 0.1, "fresh": True},
                expected_boot_id=BOOT_ID,
            )

        runner = controller.SupervisedAIRunner(
            observe, dispatch_fn=lambda fields, _obs, _state: dispatcher.dispatch(fields),
            supervisor_grant_file=grant, expected_boot_id=BOOT_ID,
            report_dir=tmp_path / "ai", setpoint_file=tmp_path / "missing-setpoint.json",
            arm_intent_file=arm,
        )
        try:
            first = runner.tick()
            assert first["dispatch"]["kind"] == "START", first
            payload = commands.get(timeout=10)
            command = json.loads(payload)
            expected_duty = int(round(command["action"]["duty"] * 1000))
            bridge.handle_command_message(f"coldguard/{device}/command", payload)
            assert writer.lines[:2] == [f"ARM {CAPTURE_TOKEN}", f"AISTART {expected_duty} 1 3000"]
            writer.drain(bridge)
            first_id = command["command_id"]
            assert wait_for(lambda: _command_status(db_engine, first_id) == cs.ACK_ACCEPTED,
                            timeout_s=10, interval_s=0.05)

            duty = int(writer.lines[1].split()[1]) if writer.lines[1].startswith("AISTART ") else 500
            applied = {"cooling": "ON", "duty_permille": duty}
            live_seq = 11
            measured = _telemetry_payload(device, live_seq, cooling="ON", duty=duty,
                                          state="COOLING", current=1.0)
            outcome = ingest_message(db_engine, topic=topic, payload=measured)
            assert outcome["normalized"]["outcome"] == "inserted"
            monkeypatch.setattr(dashboard, "DEVICE", device)
            dashboard.STATE.on_telemetry(json.loads(measured))
            with db_engine.connect() as connection:
                twin = connection.execute(select(device_twin.c.reported_state).where(
                    device_twin.c.device_id == device)).scalar_one()
            assert twin["applied_cooling"] == "ON"
            assert twin["applied_duty"] == duty / 1000
            assert dashboard.STATE.live()["telemetry"]["actuation"] == {
                "cooling": "ON", "duty": duty / 1000}

            second = runner.tick()
            assert second["dispatch"]["kind"] == "UPDATE", second
            payload = commands.get(timeout=10)
            bridge.handle_command_message(f"coldguard/{device}/command", payload)
            assert writer.lines[-1].startswith("AILEASE 2 ")
            writer.drain(bridge)
            second_id = json.loads(payload)["command_id"]
            assert wait_for(lambda: _command_status(db_engine, second_id) == cs.ACK_ACCEPTED,
                            timeout_s=10, interval_s=0.05)

            _json(arm, {"armed": False, "source": "OPERATOR_INTENT", "physical_authority": "NONE"})
            stopped = runner.tick()
            assert stopped["dispatch"]["kind"] == "STOP", stopped
            payload = commands.get(timeout=10)
            bridge.handle_command_message(f"coldguard/{device}/command", payload)
            assert writer.lines[-1] == "STOP"
            writer.drain(bridge)
            applied = {"cooling": "OFF", "duty_permille": 0}
            live_seq = 12
            off = _telemetry_payload(device, live_seq, cooling="OFF", duty=0,
                                     state="OFF", current=0.0)
            ingest_message(db_engine, topic=topic, payload=off)
            dashboard.STATE.on_telemetry(json.loads(off))
            assert dashboard.STATE.live()["telemetry"]["actuation"] == {"cooling": "OFF", "duty": 0.0}
        finally:
            runner.state.stop_latched = True
            bridge.close()
            dispatcher.client.loop_stop()
            dispatcher.client.disconnect()
            command_client.loop_stop()
            command_client.disconnect()
            consumer.stop()
    finally:
        cleanup_commands(db_engine, device)
        with db_engine.begin() as connection:
            connection.execute(telemetry.delete().where(telemetry.c.device_id == device))
            connection.execute(telemetry_raw.delete().where(telemetry_raw.c.device_id == device))
            connection.execute(device_twin.delete().where(device_twin.c.device_id == device))
