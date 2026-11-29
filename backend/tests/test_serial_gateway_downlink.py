"""Test the opt-in serial MQTT downlink and device CMDACK relay.

Commands must map to a valid device label and satisfy the bridge's
actuation policy. CMDACK frames use the existing telemetry translation
and canonical ACK topic. The backend retains correlation authority.
The telemetry-only pump skips CMDACK frames and the downlink entrypoint
requires an explicit opt-in.
"""
from __future__ import annotations

import inspect
import json
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import UUID

import pytest

import scripts.serial_gateway as member_gateway
from integration.gateway_downlink import (
    AI_DEMO_CONTROLLER,
    AI_DEMO_REASON_PREFIX,
    AI_DEMO_STOP_REASON,
    AI_LEASE_MS,
    AI_SEQ_RE,
    DEVICE_ACK_PREFIX,
    TELEMETRY_MAX_AGE_S,
    TEC_TRIAL_REASON_PREFIX,
    TEC_TRIAL_STOP_REASON,
    CommandSerialWriter,
    DownlinkBridge,
    device_command_ack_topic,
    device_command_topic,
)
from integration.supervised_profile import TEC1000, expected_limits
from scripts.serial_mqtt_gateway import main as leader_main
from scripts.serial_mqtt_gateway import pump_leader, run_live_downlink
from scripts.serial_gateway import pump as member_pump

from tests.command_testkit import make_command

BACKEND = Path(__file__).resolve().parents[1]
FIXTURE = BACKEND.parent / "evidence/A/W05/schema-fixture.json"
DEVICE = "coldguard-001"
TOPIC = f"coldguard/{DEVICE}/telemetry"
UUID_ID = "00000000-0000-4000-8000-00000000000e"


class ChunkStream:
    """Serial stand-in: yields each chunk once, then empty forever."""

    def __init__(self, *chunks):
        self._chunks = iter(chunks)

    def read(self, n):
        try:
            return next(self._chunks)
        except StopIteration:
            return b""


class FakeWriter:
    def __init__(self):
        self.lines = []

    def __call__(self, line: str):
        self.lines.append(line)


class FakeRelayPublisher:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload):
        self.published.append((topic, payload.decode()))


class PumpPublisher:
    """Records publishes like the delivered telemetry pump expects."""

    def __init__(self):
        self.published = []

    def poll(self, timeout=0):
        pass

    def publish(self, topic, payload):
        self.published.append((topic, payload))


class StopFlag:
    def __init__(self):
        self._count = 0

    def is_set(self):
        self._count += 1
        return self._count > 3


def _envelope(command_id="cmdtest-demo-04-1", cooling="OFF", duty=0.0,
              device_id=DEVICE):
    command = make_command(command_id, device_id=device_id, cooling=cooling,
                           duty=duty)
    return json.loads(command.model_dump_json())


def _bridge(writer=None, relay=None, **overrides):
    return DownlinkBridge(DEVICE, write_line=writer or FakeWriter(),
                          publisher=relay or FakeRelayPublisher(), **overrides)


def test_safe_default_refuses_actuation_requesting_commands():
    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(writer, relay)
    bridge.handle_command_message(device_command_topic(DEVICE),
                                  json.dumps(_envelope(cooling="ON", duty=0.5)).encode())
    assert writer.lines == []
    assert bridge.stats["commands_refused"] == 1
    assert relay.published == []


def test_zero_duty_off_command_is_forwarded_as_device_cmdtest_line():
    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(writer, relay)
    bridge.handle_command_message(device_command_topic(DEVICE),
                                  json.dumps(_envelope(cooling="OFF", duty=0.0)).encode())
    assert writer.lines == ["CMDTEST cmdtest-demo-04-1 OFF 0"]
    assert bridge.stats["commands_forwarded"] == 1
    assert relay.published == []  # nothing relayed until the device answers


def test_none_duty_defaults_to_zero_permille():
    writer = FakeWriter()
    bridge = _bridge(writer)
    bridge.handle_command_message(device_command_topic(DEVICE),
                                  json.dumps(_envelope(cooling="OFF", duty=None)).encode())
    assert writer.lines == ["CMDTEST cmdtest-demo-04-1 OFF 0"]


def test_wrong_topic_is_refused():
    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(writer, relay)
    bridge.handle_command_message("coldguard/other-device/command",
                                  json.dumps(_envelope()).encode())
    assert writer.lines == []
    assert bridge.stats["commands_refused"] == 1


def test_uuid_command_id_is_refused_not_mangled():
    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(writer, relay)
    bridge.handle_command_message(device_command_topic(DEVICE),
                                  json.dumps(_envelope(command_id=UUID_ID)).encode())
    assert writer.lines == []
    assert bridge.stats["commands_refused"] == 1


def test_malformed_envelope_is_refused():
    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(writer, relay)
    env = _envelope()
    env["schema_version"] = 2
    bridge.handle_command_message(device_command_topic(DEVICE),
                                  json.dumps(env).encode())
    assert writer.lines == []
    assert bridge.stats["commands_refused"] == 1


def test_expired_command_is_refused_before_the_device():
    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(writer, relay)
    env = _envelope()
    now = datetime.now(timezone.utc)
    env["created_at"] = (now - timedelta(seconds=200)).isoformat()
    env["expires_at"] = (now - timedelta(seconds=80)).isoformat()
    bridge.handle_command_message(device_command_topic(DEVICE),
                                  json.dumps(env).encode())
    assert writer.lines == []
    assert bridge.stats["commands_expired"] == 1
    assert bridge.stats["commands_refused"] == 1


def test_future_skew_beyond_gate_is_refused_before_the_device():
    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(writer, relay)
    env = _envelope()
    now = datetime.now(timezone.utc)
    env["created_at"] = (now + timedelta(seconds=400)).isoformat()
    env["expires_at"] = (now + timedelta(seconds=460)).isoformat()
    bridge.handle_command_message(device_command_topic(DEVICE),
                                  json.dumps(env).encode())
    assert writer.lines == []
    assert bridge.stats["commands_future_skew"] == 1
    assert bridge.stats["commands_refused"] == 1


def test_real_device_ack_record_is_relayed_to_the_canonical_ack_topic():
    relay = FakeRelayPublisher()
    bridge = _bridge(relay=relay)
    # A device CMDACK in the firmware producer's wire format
    # (vocabulary per evidence/A/W06/ack-fixture.json).
    line = ("#CG CMDACK schema=1 event=ACK command_id=" + UUID_ID +
            " command_id_form=UUID source=NETWORK device_id=" + DEVICE +
            " boot_id=abcd0123 boot_count=9 uptime_ms=65432 ack_seq=42 "
            "status=ACCEPTED reason=NONE desired_cooling=ON "
            "desired_duty_permille=250 applied_cooling=OFF "
            "applied_duty_permille=0 reapplied=0 expiry_evaluable=0 "
            "time_sync_state=UNSYNCHRONIZED device_mode=OFF fault_code=0x00000000")
    bridge.relay_ack(line)
    assert len(relay.published) == 1
    topic, payload = relay.published[0]
    assert topic == device_command_ack_topic(DEVICE)
    envelope = json.loads(payload)
    assert envelope["command_id"] == UUID_ID
    assert envelope["status"] == "ACCEPTED"
    assert envelope["applied"]["cooling"] == "OFF"
    assert envelope["applied"]["duty"] == 0.0
    assert bridge.stats["acks_relayed"] == 1


def test_malformed_device_ack_is_counted_and_dropped():
    relay = FakeRelayPublisher()
    bridge = _bridge(relay=relay)
    bridge.relay_ack("garbage line without the device prefix fields")
    assert relay.published == []
    assert bridge.stats["acks_invalid"] == 1


def test_correlation_mismatch_is_counted_and_still_relayed():
    relay = FakeRelayPublisher()
    bridge = _bridge(relay=relay, expect_command_id="some-other-id")
    bridge.relay_ack("#CG CMDACK schema=1 command_id=" + UUID_ID +
                     " device_id=" + DEVICE + " boot_id=abcd0123 "
                     "status=REJECTED reason=NONE uptime_ms=1")
    assert bridge.stats["acks_mismatched"] == 1
    assert bridge.stats["acks_relayed"] == 1
    assert len(relay.published) == 1


def test_member_pump_skips_cmdack_frames_untouched():
    relay = FakeRelayPublisher()
    bridge = _bridge(relay=relay)
    pub = PumpPublisher()
    member_pump(
        ChunkStream(b"#CG CMDACK schema=1 command_id=" + UUID_ID.encode() +
                    b" device_id=" + DEVICE.encode() +
                    b" boot_id=abcd0123 status=ACCEPTED reason=NONE uptime_ms=7\n"),
        pub, topic=TOPIC, replay=False, stop=StopFlag(),
    )
    assert pub.published == []
    assert not relay.published and not bridge.stats["acks_relayed"]


def test_pump_routes_cmdack_frames_to_the_bridge():
    relay = FakeRelayPublisher()
    bridge = _bridge(relay=relay)
    pub = PumpPublisher()
    pump_leader(
        ChunkStream(b"#CG CMDACK schema=1 command_id=" + UUID_ID.encode() +
                    b" device_id=" + DEVICE.encode() +
                    b" boot_id=abcd0123 status=ACCEPTED reason=NONE uptime_ms=7\n"),
        pub, topic=TOPIC, stop=StopFlag(), bridge=bridge,
    )
    assert len(relay.published) == 1
    topic, payload = relay.published[0]
    assert topic == device_command_ack_topic(DEVICE)
    envelope = json.loads(payload)
    assert envelope["command_id"] == UUID_ID
    assert envelope["status"] == "ACCEPTED"
    assert pub.published == []  # the ACK frame took the bridge branch, not telemetry
    assert bridge.stats["acks_relayed"] == 1


def test_pump_forwards_delivered_telemetry_unchanged():
    fields = json.loads(FIXTURE.read_text(encoding="utf-8"))["fields"]
    if fields["schema"] == 2:
        for key in (
            "command_id", "desired_cooling", "desired_duty_permille",
            "last_ack_status", "last_ack_reason",
        ):
            fields.pop(key, None)
    frame = ("#CG TELEM " + " ".join(f"{key}={value}" for key, value in fields.items())).encode()
    pub = PumpPublisher()
    bridge = _bridge(relay=FakeRelayPublisher())
    pump_leader(ChunkStream(frame + b"\n"), pub, topic=TOPIC,
                stop=StopFlag(), bridge=bridge)
    assert len(pub.published) == 1
    topic, payload = pub.published[0]
    assert topic == TOPIC
    body = json.loads(payload)
    assert body["device_id"] == DEVICE
    assert body["captured_at"] is None  # clockless serial: no invented event time
    assert bridge.stats["acks_relayed"] == 0


def test_entrypoint_requires_explicit_downlink_opt_in(capsys):
    with pytest.raises(SystemExit) as excinfo:
        leader_main(["--device-id", DEVICE, "--serial-port", "COM4",
                     "--broker-port", "1883"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "--enable-downlink is required" in err


def test_cmdack_prefix_is_the_documented_device_record():
    assert DEVICE_ACK_PREFIX == b"#CG CMDACK"


def test_member_command_translations_still_accept_a_realistic_command():
    # The member source path used by the bridge is exercised as delivered:
    # a TEC-OFF test command round-trips through Command model + translation.
    command = make_command("cmdtest-demo-04-1", cooling="OFF", duty=0.0)
    assert command.action.cooling == "OFF"
    assert command.action.duty == 0.0


def test_member_gateway_module_ships_no_downlink_symbols():
    assert not hasattr(member_gateway, "DownlinkBridge")
    assert not hasattr(member_gateway, "DEVICE_ACK_PREFIX")
    assert "bridge" not in inspect.signature(member_gateway.pump).parameters
    assert "make_bridge" not in inspect.signature(member_gateway.run_live).parameters


def test_command_serial_writer_frames_the_console_line_on_the_shared_stream():
    class FakePort:
        def __init__(self):
            self.written = []

        def write(self, data):
            self.written.append(data)
            return len(data)

    port = FakePort()
    writer = CommandSerialWriter(port)
    writer("CMDTEST cmd-01 OFF 0")
    assert port.written == [b"CMDTEST cmd-01 OFF 0\r\n"]
    port.write = lambda data: len(data) - 1
    with pytest.raises(OSError, match="incomplete console write"):
        writer("CMDTEST cmd-01 OFF 0")


BOOT = b"#CG BOOT event=IDENTITY device_id=coldguard-001 boot_id=abcd0123 boot_count=7"
# Synthetic credential used only by the in-memory serial fixtures.
AUTH = b"#CG AUTH token=0123abcd ttl_ms=120000 clear_requires_token=1"
ARMED = b"#CG TEC event=ARM result=ARMED state=ARMED"
ARM = "ARM " + AUTH.split()[2].decode().split("=")[1]


def _commissioning_telemetry(**overrides):
    fields = json.loads(FIXTURE.read_text(encoding="utf-8"))["fields"]
    fields.update(door_open=0, door_status="OK")
    fields.update(overrides)
    return ("#CG TELEM " + " ".join(f"{key}={value}" for key, value in fields.items())).encode()


def _feed(bridge, *frames):
    data = b"\n".join(frames) + b"\n"
    pub = PumpPublisher()
    stop = Event()

    class Stream(ChunkStream):
        def read(self, size):
            chunk = super().read(size)
            if not chunk:
                stop.set()
            return chunk

    pump_leader(Stream(data[:53], data[53:]), pub, topic=TOPIC, stop=stop, bridge=bridge)
    return pub.published


def _dispatch_trial(bridge, *, command_id=UUID_ID, duty=0.2, cooling="ON"):
    reason = TEC_TRIAL_REASON_PREFIX + "abcd0123" if cooling == "ON" else "OPERATOR_STOP"
    command = make_command(command_id, device_id=DEVICE, cooling=cooling, duty=duty,
                           run_id=UUID(UUID_ID).hex, reason_code=reason)
    bridge.handle_command_message(device_command_topic(DEVICE), command.model_dump_json().encode())


def test_default_gateway_captures_auth_without_enabling_actuation(caplog):
    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(writer, relay, device_envelope=True, auto_sync=False)
    with caplog.at_level("INFO"):
        published = _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
        _dispatch_trial(bridge)
        _feed(bridge, _network_ack(), ARMED)
    assert bridge._boot_authorization is not None
    assert "AUTH_CAPTURED for boot abcd0123" in caplog.text
    token = ARM.split()[1]
    assert token not in caplog.text and token not in repr(published + relay.published)
    assert any(topic == TOPIC for topic, _ in published)
    assert writer.lines == []


def test_foreground_console_only_grants_after_exact_operator_input(monkeypatch, capsys):
    from scripts import serial_mqtt_gateway

    msvcrt = pytest.importorskip("msvcrt")
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True, auto_sync=False)
    _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
    keys = deque("wrong GRANT TEC200\r")
    monkeypatch.setattr(serial_mqtt_gateway.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(msvcrt, "kbhit", lambda: bool(keys))
    monkeypatch.setattr(msvcrt, "getwch", keys.popleft)
    monkeypatch.setattr(serial_mqtt_gateway, "uuid4", lambda: UUID(UUID_ID))
    poll = serial_mqtt_gateway.operator_console(bridge)
    poll()
    assert bridge._grant is None
    keys.extend("GRANT TEC200\r")
    poll()
    assert bridge._grant.command_id == UUID_ID
    assert UUID_ID in capsys.readouterr().out
    keys.extend("ABORT TEC200\r")
    poll()
    assert bridge._grant is None
    assert writer.lines == []


def test_gateway_help_describes_operator_console_and_removes_legacy_flag(capsys):
    with pytest.raises(SystemExit) as result:
        leader_main(["--help"])
    assert result.value.code == 0
    help_text = capsys.readouterr().out
    assert "--operator-console" in help_text and "observe-only" in help_text
    assert "--allow-actuation" not in help_text


def test_queued_abort_beats_start_when_serial_read_returns():
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True, auto_sync=False)
    _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
    assert bridge.grant_trial(UUID_ID) == "abcd0123"
    _dispatch_trial(bridge)
    _feed(bridge, _network_ack(), ARMED)
    stop = Event()

    class Stream:
        def read(self, size):
            stop.set()  # An abort arrives during the blocking serial read.
            return _commissioning_telemetry(seq=1001, uptime_ms=1_001_000) + b"\n"

    def poll_operator():
        if stop.is_set():
            bridge.abort_trial()

    pump_leader(Stream(), PumpPublisher(), topic=TOPIC, stop=stop, bridge=bridge,
                poll_operator=poll_operator)
    assert writer.lines[1:] == [ARM, "STOP"]


@pytest.mark.parametrize("case", ["retained", "queued", "wrong-device", "wrong-trial",
                                  "wrong-command", "wrong-duty", "timeout", "abort", "reboot", "close"])
def test_grant_rejects_unapproved_or_lost_authority(case, monkeypatch):
    from integration import gateway_downlink

    clock = 0
    monkeypatch.setattr(gateway_downlink, "monotonic", lambda: clock)
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True, auto_sync=False)
    _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
    options = {"run_id": UUID(UUID_ID).hex, "reason_code": TEC_TRIAL_REASON_PREFIX + "abcd0123"}
    command_id, device, duty = UUID_ID, DEVICE, 0.2
    if case == "queued":
        options["created_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert bridge.grant_trial(UUID_ID) == "abcd0123"
    if case == "wrong-device":
        device = "other-device"
    elif case == "wrong-trial":
        options["run_id"] = "other-run"
    elif case == "wrong-command":
        command_id = "other-command"
    elif case == "wrong-duty":
        duty = 0.1999
    elif case == "timeout":
        clock = gateway_downlink.TRIAL_GRANT_SECONDS
        _feed(bridge, _commissioning_telemetry(seq=1001, uptime_ms=1_001_000))
    elif case == "abort":
        bridge.abort_trial()
    elif case == "reboot":
        _feed(bridge, BOOT.replace(b"abcd0123", b"abcd4321"), AUTH,
              _commissioning_telemetry(boot_id="abcd4321"))
    elif case == "close":
        bridge.close()
    command = make_command(command_id, device_id=device, cooling="ON", duty=duty, **options)
    bridge._on_message(None, None, SimpleNamespace(topic=device_command_topic(DEVICE),
                       payload=command.model_dump_json().encode(), retain=case == "retained"))
    assert writer.lines == []
    assert bridge.grant_trial(UUID_ID) is None


def _network_ack(*, status="ACCEPTED", boot="abcd0123", source="NETWORK", uptime=1_000_100,
                 duty=200):
    return (f"#CG CMDACK schema=1 command_id={UUID_ID} device_id={DEVICE} boot_id={boot} "
            f"source={source} status={status} reason=NONE uptime_ms={uptime} "
            f"desired_cooling=ON desired_duty_permille={duty} applied_cooling=OFF "
            "applied_duty_permille=0 canonical_status=ACCEPTED").encode()


def test_supervised_gateway_waits_for_device_and_console_admission():
    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(writer, relay, device_envelope=True, auto_sync=False)
    published = _feed(bridge, BOOT, AUTH, _commissioning_telemetry(), b"#CG PZEM status=OK")
    assert writer.lines == []
    assert [topic.rsplit("/", 1)[-1] for topic, _ in published] == [
        "leader-diag", "telemetry", "leader-diag"]

    assert bridge.grant_trial(UUID_ID) == "abcd0123"
    _dispatch_trial(bridge)
    assert len(writer.lines) == 1 and writer.lines[0].startswith("#CG CMD ")
    _feed(bridge, ARMED, _network_ack(boot="abcd1234"))
    assert len(writer.lines) == 1
    _feed(bridge, _network_ack(), _network_ack())
    assert writer.lines[1:] == [ARM]
    ack = json.loads(relay.published[-1][1])
    assert ack["status"] == "ACCEPTED" and ack["applied"] == {"cooling": "OFF", "duty": 0.0}
    _feed(bridge, ARMED, ARMED)
    assert writer.lines[1:] == [ARM]
    _feed(bridge, _commissioning_telemetry(seq=1001, uptime_ms=1_001_000))
    _dispatch_trial(bridge)
    _feed(bridge, _network_ack(), ARMED)
    assert writer.lines[1:3] == [ARM, "START 30"]
    assert len(writer.lines) == 3


def test_gateway_emits_device_console_results_with_one_command_and_session():
    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(writer, relay, device_envelope=True, auto_sync=False)
    _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
    assert bridge.grant_trial(UUID_ID) == "abcd0123"
    _dispatch_trial(bridge)
    _feed(bridge, _network_ack())
    arm = _feed(bridge, ARMED + b" duty=0")
    _feed(bridge, _commissioning_telemetry(seq=1001, uptime_ms=1_001_000))
    start = _feed(bridge, b"#CG TEC event=START result=OK state=COOLING duty=200")
    records = [json.loads(payload) for topic, payload in arm + start
               if topic.endswith("/leader-diag") and payload.startswith("{")]
    assert [(record["event"], record["result"], record["duty_permille"]) for record in records] == [
        ("ARM", "ARMED", "0"), ("START", "OK", "200"),
    ]
    assert {record["command_id"] for record in records} == {UUID_ID}
    assert {record["device_id"] for record in records} == {DEVICE}
    assert {record["boot_id"] for record in records} == {"abcd0123"}
    assert {record["ack_uptime_ms"] for record in records} == {1_000_100}
    assert records[0]["gateway_session_id"] == records[1]["gateway_session_id"]
    assert records[1]["preceding_telemetry_uptime_ms"] == 1_001_000
    assert not any(payload.startswith("{") for _, payload in
                   _feed(bridge, b"#CG TEC event=START result=OK state=COOLING duty=200"))


def test_gateway_refuses_to_arm_for_a_different_operator_approved_boot():
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True, auto_sync=False)
    _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
    assert bridge.grant_trial(UUID_ID) == "abcd0123"
    command = make_command(UUID_ID, device_id=DEVICE, cooling="ON", duty=0.2,
                           reason_code=TEC_TRIAL_REASON_PREFIX + "abcd4567", run_id=UUID(UUID_ID).hex)
    bridge.handle_command_message(device_command_topic(DEVICE), command.model_dump_json().encode())
    _feed(bridge, _network_ack(), ARMED)
    assert writer.lines == []


def test_trial_stop_prevents_arm_from_a_late_on_delivery():
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True, auto_sync=False)
    _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
    assert bridge.grant_trial(UUID_ID) == "abcd0123"
    command = make_command("trial-stop", device_id=DEVICE, cooling="OFF", duty=None,
                           reason_code=TEC_TRIAL_STOP_REASON, run_id=UUID(UUID_ID).hex)
    bridge.handle_command_message(device_command_topic(DEVICE), command.model_dump_json().encode())
    _dispatch_trial(bridge)
    _feed(bridge, _network_ack(), ARMED)
    assert len(writer.lines) == 1 and "action_cooling=OFF" in writer.lines[0]


@pytest.mark.parametrize("frames", [
    (AUTH,),
    (BOOT, b" ".join(AUTH.split()[:3]), _commissioning_telemetry()),
    (BOOT, AUTH, _commissioning_telemetry(boot_id="abcd1234")),
    (BOOT, AUTH, _commissioning_telemetry(door_open=1)),
    (BOOT, AUTH, _commissioning_telemetry(), b"#CG TELEM malformed"),
    (BOOT, AUTH, _commissioning_telemetry(electrical_quality="INVALID")),
    (BOOT, AUTH, b"partial " + AUTH),
])
def test_supervised_gateway_rejects_missing_or_unsafe_boot_evidence(frames, monkeypatch):
    monkeypatch.setenv("COLDGUARD_SUPERVISED_ARM_TOKEN", "0123abcd")
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True, auto_sync=False)
    _feed(bridge, *frames)
    _dispatch_trial(bridge)
    _feed(bridge, _network_ack(), ARMED)
    assert writer.lines == []


@pytest.mark.parametrize("status,source", [
    ("SAFETY_BLOCKED", "NETWORK"), ("DUPLICATE_CANONICAL", "NETWORK"),
    ("ACCEPTED", "LOCAL_CONSOLE"),
])
def test_supervised_gateway_rejects_nonadmitting_ack(status, source):
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True, auto_sync=False)
    _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
    assert bridge.grant_trial(UUID_ID) == "abcd0123"
    _dispatch_trial(bridge)
    _feed(bridge, _network_ack(status=status, source=source), _network_ack(), ARMED)
    assert len(writer.lines) == 1


@pytest.mark.parametrize("interruption", ["refusal", "reboot", "stale", "stop", "duplicate", "door-open"])
def test_supervised_gateway_drops_pending_start(interruption, monkeypatch):
    from integration import gateway_downlink

    now = 0
    from scripts import serial_mqtt_gateway
    monkeypatch.setattr(gateway_downlink, "monotonic", lambda: now)
    monkeypatch.setattr(serial_mqtt_gateway, "monotonic", lambda: now)
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True, auto_sync=False)
    _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
    assert bridge.grant_trial(UUID_ID) == "abcd0123"
    _dispatch_trial(bridge)
    _feed(bridge, _network_ack())
    assert writer.lines[1:] == [ARM]
    if interruption == "refusal":
        _feed(bridge, b"#CG TEC event=ARM result=REFUSED state=ARMED")
    elif interruption == "reboot":
        _feed(bridge, BOOT.replace(b"abcd0123", b"abcd1234"))
    elif interruption == "stale":
        _feed(bridge, ARMED)
        now = 3
    elif interruption == "stop":
        _dispatch_trial(bridge, command_id="stop-trial", duty=0, cooling="OFF")
        assert writer.lines[-1] == "STOP"
    elif interruption == "duplicate":
        _feed(bridge, _commissioning_telemetry())
    else:
        _feed(bridge, _commissioning_telemetry(seq=1001, uptime_ms=1_001_000, door_open=1))
    _feed(bridge, ARMED, _commissioning_telemetry(seq=1002, uptime_ms=1_002_000))
    assert not any(line.startswith("START ") for line in writer.lines)


def test_supervised_transport_failure_cleans_up_without_reopening_serial():
    events = []

    class DisconnectedPublisher:
        def poll(self):
            raise member_gateway.PublishError("broker disconnected")

    @contextmanager
    def connect():
        try:
            yield DisconnectedPublisher()
        finally:
            events.append("mqtt closed")

    @contextmanager
    def open_serial():
        events.append("serial opened")
        try:
            yield object()  # No reset or read methods before the broker poll fails.
        finally:
            assert bridge._sync_stop.is_set()
            events.append("serial closed")

    bridge = _bridge(device_envelope=True, auto_sync=False)
    bridge.install = lambda: None  # Broker is unavailable after subscribing.
    with pytest.raises(member_gateway.PublishError, match="broker disconnected"):
        run_live_downlink(open_serial, connect, topic=TOPIC, stop=Event(),
                          make_bridge=lambda *_: bridge)
    assert events == ["serial opened", "serial closed", "mqtt closed"]


@pytest.mark.parametrize("reason", ["X\nESTOP\nX", "X\tY", "µ"])
def test_gateway_drops_non_printable_command_records(reason):
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True)
    command = make_command(UUID_ID, cooling="OFF", duty=0, reason_code=reason)
    bridge.handle_command_message(device_command_topic(DEVICE), command.model_dump_json().encode())
    assert writer.lines == []
    assert bridge.stats["commands_refused"] == 1


def test_supervised_gateway_rejects_device_ack_after_buffered_telemetry():
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True, auto_sync=False)
    _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
    assert bridge.grant_trial(UUID_ID) == "abcd0123"
    _dispatch_trial(bridge)
    _feed(bridge, _network_ack(uptime=1_005_000), ARMED)
    assert len(writer.lines) == 1


def _continuous_profile_frames():
    boot = "abcd0123"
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


@pytest.mark.parametrize("invalid", ["missing", "wrong-mode", "nonfinite", "contradiction", "reconnect"])
def test_continuous_grant_requires_current_matching_firmware_limits(invalid):
    writer = FakeWriter()
    bridge = _bridge(writer, device_envelope=True, auto_sync=False, profile=TEC1000)
    frames = _continuous_profile_frames()
    if invalid == "missing":
        frames.pop()
    elif invalid == "wrong-mode":
        frames[0] = frames[0].replace(b"continuous_allowed=1", b"continuous_allowed=0")
    elif invalid == "nonfinite":
        frames[1] = frames[1].replace(b"value=10.0", b"value=nan")
    elif invalid == "contradiction":
        frames += [frames[1].replace(b"value=10.0", b"value=11.0"), *frames]
    _feed(bridge, BOOT, AUTH, *frames, _commissioning_telemetry())
    if invalid == "reconnect":
        assert bridge.grant_trial(UUID_ID) == "abcd0123"
        bridge.close()
        bridge = _bridge(writer, device_envelope=True, auto_sync=False, profile=TEC1000)
        _feed(bridge, BOOT, AUTH, _commissioning_telemetry())
    assert bridge.grant_trial(UUID_ID) is None
    assert writer.lines == []


@pytest.mark.parametrize("stop_cause", ["fault", "timeout", "shutdown", "shutdown-during-read", "short-stop-write"])
def test_continuous_profile_preserves_command_ack_lifecycle_and_stops(stop_cause, monkeypatch):
    from integration import gateway_downlink
    from scripts import serial_mqtt_gateway

    clock = [100.0]
    monkeypatch.setattr(gateway_downlink, "monotonic", lambda: clock[0])
    monkeypatch.setattr(serial_mqtt_gateway, "monotonic", lambda: clock[0])
    class Writer(FakeWriter):
        stop_attempts = 0

        def __call__(self, line):
            if line == "STOP":
                self.stop_attempts += 1
                if stop_cause == "short-stop-write" and self.stop_attempts == 1:
                    raise OSError("incomplete console write")
            super().__call__(line)

    writer, relay = Writer(), FakeRelayPublisher()
    bridge = _bridge(writer, relay, device_envelope=True, auto_sync=False, profile=TEC1000)
    _feed(bridge, BOOT, AUTH, *_continuous_profile_frames(), _commissioning_telemetry())
    assert bridge.grant_trial(UUID_ID) == "abcd0123"
    command = make_command(UUID_ID, device_id=DEVICE, cooling="ON", duty=TEC1000.duty,
                           reason_code=TEC1000.reason_prefix + "abcd0123", run_id=UUID(UUID_ID).hex)
    bridge.handle_command_message(device_command_topic(DEVICE), command.model_dump_json().encode())
    _feed(bridge, _network_ack(duty=1000), ARMED)
    next_sample = _commissioning_telemetry(seq=2, uptime_ms=1_001_000)
    if stop_cause == "shutdown-during-read":
        stop = Event()

        class Stream:
            def read(self, size):
                stop.set()
                return next_sample + b"\n"

        pump_leader(Stream(), PumpPublisher(), topic=TOPIC, stop=stop, bridge=bridge)
        bridge.close()
        assert writer.lines[1:] == [ARM, "STOP"]
        return
    _feed(bridge, next_sample)
    assert writer.lines[0].startswith("#CG CMD ")
    assert writer.lines[1:] == [ARM, "START 0"]
    assert json.loads(relay.published[-1][1])["desired"]["duty"] == 1.0

    fault = _commissioning_telemetry(seq=3, uptime_ms=1_002_000,
                                     fault_code="0x00000001", tec_state="FAULT_LATCH")
    if stop_cause == "short-stop-write":
        @contextmanager
        def open_fake():
            yield ChunkStream(fault + b"\n")
            pytest.fail("transport failure did not propagate")

        @contextmanager
        def connect_fake():
            yield PumpPublisher()

        monkeypatch.setattr(bridge, "install", lambda: None)
        with pytest.raises(OSError, match="incomplete console write"):
            run_live_downlink(open_fake, connect_fake, topic=TOPIC, stop=Event(),
                              make_bridge=lambda publisher, stream: bridge)
        assert writer.stop_attempts == 2
    elif stop_cause == "fault":
        _feed(bridge, fault)
    elif stop_cause == "timeout":
        clock[0] += gateway_downlink.TELEMETRY_MAX_AGE_S
        _feed(bridge, _commissioning_telemetry(seq=3, uptime_ms=1_002_000))
    bridge.close()
    assert writer.lines[1:] == [ARM, "START 0", "STOP"]
    assert bridge.grant_trial(UUID_ID) is None


def test_continuous_profile_cannot_start_without_attended_console():
    with pytest.raises(SystemExit) as result:
        leader_main(["--serial-port", "FAKE", "--device-id", DEVICE,
                     "--enable-downlink", "--device-envelope", "--trial-profile", "TEC1000"])
    assert result.value.code == 2


# -- explicit, continuously supervised AI_DEMO session ------------------------

AI_BOOT = "abcd0123"
AI_RUN = "a" * 32


def _write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def _ai_command(command_id, seq, duty, *, cooling="ON", reason=None,
                run_id=AI_RUN, controller_id=AI_DEMO_CONTROLLER):
    return make_command(
        command_id, device_id=DEVICE, cooling=cooling, duty=duty,
        controller_id=controller_id, policy_version="leader-ai-demo-v1",
        reason_code=reason or (AI_DEMO_STOP_REASON if cooling == "OFF"
                               else AI_DEMO_REASON_PREFIX + AI_BOOT),
        run_id=run_id, prediction_id=f"AISEQ:{seq}",
    )


def _ai_command_id(seq):
    return f"00000000-0000-4000-8000-{seq:012d}"


def _ai_bridge(tmp_path, monkeypatch, *, dashboard_ai=True, grant=True,
               arm_intent=None, usb_identity="USB-test-identity", epoch=17,
               telemetry=None):
    """Strict grant validator + strict ARM file + live TEC1000 framing."""
    from integration import gateway_downlink
    from scripts import serial_mqtt_gateway

    clock = [100.0]
    monkeypatch.setattr(gateway_downlink, "monotonic", lambda: clock[0])
    monkeypatch.setattr(serial_mqtt_gateway, "monotonic", lambda: clock[0])
    grant_path = tmp_path / "supervisor-grant.json"
    arm_path = tmp_path / "arm-intent.json"
    _write_json(grant_path, {
        "schema": "coldguard.leader.supervisor_grant.v1",
        "source": "OPERATOR_SUPERVISOR_GRANT",
        "device_id": DEVICE, "boot_id": AI_BOOT, "profile": "TEC1000",
        "grant_id": "b" * 32,
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "physical_authority": "GATEWAY",
    })
    arm = {"armed": True, "source": "OPERATOR_INTENT", "physical_authority": "NONE"}
    _write_json(arm_path, arm if arm_intent is None else arm_intent)

    def current_grant(boot_id):
        if not grant:
            return False
        try:
            record = json.loads(grant_path.read_text(encoding="utf-8"))
            expiry = datetime.fromisoformat(record["expires_at"])
        except (OSError, ValueError, TypeError, KeyError):
            return False
        return (record.get("boot_id") == boot_id
                and record.get("device_id") == DEVICE
                and record.get("profile") == "TEC1000"
                and expiry > datetime.now(timezone.utc))

    writer, relay = FakeWriter(), FakeRelayPublisher()
    bridge = _bridge(
        writer, relay, device_envelope=True, auto_sync=False, profile=TEC1000,
        dashboard_ai=dashboard_ai, usb_identity=usb_identity, epoch=epoch,
        arm_intent_file=arm_path, supervisor_grant_validator=current_grant,
    )
    _feed(bridge, BOOT, AUTH, *_continuous_profile_frames(),
          telemetry or _commissioning_telemetry())
    return SimpleNamespace(bridge=bridge, writer=writer, relay=relay, clock=clock,
                           grant_path=grant_path, arm_path=arm_path)


def _dispatch_ai(bridge, seq, duty, **overrides):
    command = _ai_command(_ai_command_id(seq), seq, duty, **overrides)
    bridge.handle_command_message(device_command_topic(DEVICE),
                                  command.model_dump_json().encode())


def test_ai_constants_are_the_active_controller_contract():
    assert AI_DEMO_CONTROLLER == "AI_DEMO"
    assert AI_DEMO_REASON_PREFIX == "AI_DEMO_"
    assert AI_DEMO_STOP_REASON == "AI_DEMO_STOP"
    assert AI_LEASE_MS == 3000
    assert AI_SEQ_RE.fullmatch("AISEQ:1")
    assert not AI_SEQ_RE.fullmatch("AISEQ:0")


def test_ai_start_lease_pause_duplicate_stale_and_stop(tmp_path, monkeypatch, caplog):
    rig = _ai_bridge(tmp_path, monkeypatch)
    bridge, writer = rig.bridge, rig.writer
    _dispatch_ai(bridge, 1, 0.25)
    assert writer.lines == [ARM, "AISTART 250 1 3000"]
    session = bridge._ai_session
    assert (session.command_id, session.run_id, session.boot_id, session.profile,
            session.seq, session.duty) == (
                _ai_command_id(1), AI_RUN, AI_BOOT, TEC1000, 1, 250)
    assert bridge.host_command_pending() is True

    _dispatch_ai(bridge, 2, 0.75)
    assert writer.lines[-1] == "AILEASE 2 750 3000"
    before = list(writer.lines)
    _dispatch_ai(bridge, 2, 0.75)
    _dispatch_ai(bridge, 1, 0.25)
    _dispatch_ai(bridge, 2, 0.5)
    assert writer.lines == before
    assert bridge.stats["commands_refused"] == 2

    # Cooling telemetry is not discarded by the one-shot measured-OFF gate.
    rig.clock[0] = 101.0
    _feed(bridge, _commissioning_telemetry(
        seq=2, uptime_ms=1_001_000, tec_state="COOLING",
        pwm_duty=750, cooling_applied="ON"))
    assert rig.bridge._recovery_telemetry is not None
    _dispatch_ai(bridge, 3, 0.0)
    assert rig.bridge._live_telemetry_at == 101.0
    assert writer.lines[-1] == "AILEASE 3 0 3000", caplog.text
    _dispatch_ai(bridge, 4, None, cooling="OFF")
    assert writer.lines[-1] == "STOP"
    assert writer.lines.count("STOP") == 1
    assert bridge._ai_session is None
    bridge.note_frame(
        b"#CG TEC event=STOP result=STOPPED state=COOLDOWN device_id=coldguard-001 "
        b"boot_id=abcd0123 boot_count=7 uptime_ms=1001100 duty=0")
    assert bridge.host_command_pending() is False


@pytest.mark.parametrize("case", [
    "mode", "grant-missing", "grant-false", "grant-unknown", "grant-raises",
    "arm-missing", "arm-false", "arm-nonbool", "arm-source", "arm-authority",
    "auth", "profile", "freshness", "door", "thermal", "electrical",
])
def test_ai_start_fails_closed_on_each_independent_gate(tmp_path, monkeypatch, case):
    arm = {"armed": True, "source": "OPERATOR_INTENT", "physical_authority": "NONE"}
    telemetry = None
    dashboard, grant = True, True
    if case.startswith("arm-"):
        arm.update({"armed": False} if case == "arm-false" else {})
        if case == "arm-nonbool":
            arm["armed"] = 1
        elif case == "arm-source":
            arm["source"] = "AI_CONTROLLER"
        elif case == "arm-authority":
            arm["physical_authority"] = "OPERATOR"
    elif case == "door":
        telemetry = _commissioning_telemetry(door_open=1)
    elif case == "thermal":
        telemetry = _commissioning_telemetry(thermal_quality="INVALID")
    elif case == "electrical":
        telemetry = _commissioning_telemetry(electrical_quality="INVALID")
    elif case == "mode":
        dashboard = False
    elif case == "grant-false":
        grant = False
    rig = _ai_bridge(tmp_path, monkeypatch, dashboard_ai=dashboard, grant=grant,
                     arm_intent=arm, telemetry=telemetry)
    if case == "arm-missing":
        rig.arm_path.unlink()
    elif case == "grant-missing":
        rig.grant_path.unlink()
    elif case == "grant-unknown":
        rig.bridge._supervisor_grant_validator = lambda boot: None
    elif case == "grant-raises":
        def broken(boot):
            raise OSError("grant unavailable")
        rig.bridge._supervisor_grant_validator = broken
    elif case == "auth":
        bridge = _bridge(rig.writer, device_envelope=True, profile=TEC1000,
                         dashboard_ai=True, arm_intent_file=rig.arm_path,
                         supervisor_grant_validator=lambda boot: True)
        _feed(bridge, BOOT, *_continuous_profile_frames(), _commissioning_telemetry())
        rig.bridge = bridge
    elif case == "profile":
        bridge = _bridge(rig.writer, device_envelope=True, profile=TEC1000,
                         dashboard_ai=True, arm_intent_file=rig.arm_path,
                         supervisor_grant_validator=lambda boot: True)
        _feed(bridge, BOOT, AUTH, *_continuous_profile_frames()[:-1],
              _commissioning_telemetry())
        rig.bridge = bridge
    elif case == "freshness":
        rig.clock[0] += TELEMETRY_MAX_AGE_S
    _dispatch_ai(rig.bridge, 1, 0.25)
    assert rig.writer.lines == []
    assert rig.bridge._ai_session is None
    assert rig.bridge.stats["commands_refused"] == 1


def test_ai_zero_first_sequence_and_identity_validation(tmp_path, monkeypatch):
    rig = _ai_bridge(tmp_path, monkeypatch)
    for seq, duty in ((1, 0.0), (0, 0.5)):
        _dispatch_ai(rig.bridge, seq, duty)
    _dispatch_ai(rig.bridge, 1, 0.5, reason=AI_DEMO_REASON_PREFIX + "deadbeef")
    _dispatch_ai(rig.bridge, 1, 0.5, run_id="A" * 32)
    _dispatch_ai(rig.bridge, 1, None, cooling="OFF")
    assert rig.writer.lines == []
    assert rig.bridge._ai_session is None
    assert rig.bridge.stats["commands_refused"] == 5


def test_ai_reason_prefix_does_not_classify_another_controller(tmp_path, monkeypatch):
    rig = _ai_bridge(tmp_path, monkeypatch, dashboard_ai=False)
    # A borrowed AI reason with positive duty must not bypass the ordinary
    # physical-commissioning gate.
    command = _ai_command(_ai_command_id(1), 1, 0.5, controller_id="REACTIVE")
    rig.bridge.handle_command_message(device_command_topic(DEVICE),
                                      command.model_dump_json().encode())
    assert rig.writer.lines == []
    assert rig.bridge.stats["commands_refused"] == 1
    assert rig.bridge._ai_session is None


def test_ai_positive_lease_rechecks_all_gates_and_zero_pause_needs_no_closed_door(
        tmp_path, monkeypatch):
    rig = _ai_bridge(tmp_path, monkeypatch)
    bridge = rig.bridge
    _dispatch_ai(bridge, 1, 0.5)
    for case in ("mode", "grant", "arm", "auth", "profile", "door"):
        if case == "mode":
            bridge.dashboard_ai = False
        elif case == "grant":
            rig.grant_path.unlink()
        elif case == "arm":
            _write_json(rig.arm_path, {"armed": False, "source": "OPERATOR_INTENT",
                                       "physical_authority": "NONE"})
        elif case == "auth":
            bridge._boot_authorization = None
        elif case == "profile":
            bridge._profile_proof["invalid"] = True
        else:
            _feed(bridge, _commissioning_telemetry(
                seq=2, uptime_ms=1_001_000, door_open=1))
        before = list(rig.writer.lines)
        _dispatch_ai(bridge, 2, 0.5)
        assert rig.writer.lines == before, case
        if case == "mode":
            bridge.dashboard_ai = True
        elif case == "auth":
            # Positive renewals re-prove ready current-boot AUTH.
            assert bridge._has_ready_boot() is False
            bridge._boot_authorization = (AI_BOOT, "0123abcd")
        elif case == "profile":
            bridge._profile_proof["invalid"] = False
        # Reconstruct only the missing file gate; all other mutations restore
        # the exact previous proof without manufacturing a new session.
        if case == "grant":
            _write_json(rig.grant_path, {
                "schema": "coldguard.leader.supervisor_grant.v1",
                "source": "OPERATOR_SUPERVISOR_GRANT", "device_id": DEVICE,
                "boot_id": AI_BOOT, "profile": "TEC1000", "grant_id": "b" * 32,
                "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                "physical_authority": "GATEWAY",
            })
        elif case == "arm":
            _write_json(rig.arm_path, {"armed": True, "source": "OPERATOR_INTENT",
                                       "physical_authority": "NONE"})
        elif case == "door":
            _feed(bridge, _commissioning_telemetry(seq=3, uptime_ms=1_002_000))
        # Reset sequence expectations for the next independent probe.
        bridge._ai_session.seq = 1
        bridge._ai_session.duty = 500
    # A missing grant/ARM/profile/door blocks positive renewal, not the
    # fail-closed zero-duty pause. Those gates are proven independently above.
    _dispatch_ai(bridge, 2, 0.0)
    assert rig.writer.lines[-1] == "AILEASE 2 0 3000"


def test_ai_stale_lease_is_refused_then_fresh_retry_is_accepted(tmp_path, monkeypatch):
    rig = _ai_bridge(tmp_path, monkeypatch)
    _dispatch_ai(rig.bridge, 1, 0.5)
    rig.clock[0] += TELEMETRY_MAX_AGE_S
    _dispatch_ai(rig.bridge, 2, 0.5)
    assert rig.writer.lines[-1] == "AISTART 500 1 3000"
    rig.clock[0] -= TELEMETRY_MAX_AGE_S
    _feed(rig.bridge, _commissioning_telemetry(
        seq=2, uptime_ms=1_001_000, tec_state="COOLING",
        cooling_applied="ON", pwm_duty=500))
    _dispatch_ai(rig.bridge, 2, 0.5)
    assert rig.writer.lines[-1] == "AILEASE 2 500 3000"


def test_ai_ack_is_derived_only_from_actual_tec_result(tmp_path, monkeypatch):
    rig = _ai_bridge(tmp_path, monkeypatch)
    bridge = rig.bridge
    _dispatch_ai(bridge, 1, 0.25)
    assert rig.relay.published == []
    bridge.note_frame(b"#CG TEC event=AISTART result=OK reason=AI_DEMO state=COOLING "
                      b"device_id=coldguard-001 boot_id=abcd0123 boot_count=7 "
                      b"uptime_ms=1000100 duty=250")
    assert len(rig.relay.published) == 1
    topic, payload = rig.relay.published[0]
    ack = json.loads(payload)
    from coldguard_backend.contracts import CommandAck
    assert isinstance(CommandAck.model_validate(ack), CommandAck)
    assert topic == device_command_ack_topic(DEVICE)
    assert ack["command_id"] == _ai_command_id(1)
    assert ack["status"] == "ACCEPTED" and ack["reason_code"] == "AI_DEMO"
    assert ack["boot_id"] == AI_BOOT and ack["uptime_ms"] == 1_000_100
    assert ack["desired"] == {"cooling": "ON", "duty": 0.25}
    assert ack["applied"] is None and ack["ack_seq"] == 1
    assert ack["source"] == "GATEWAY_AI_CONSOLE"

    _dispatch_ai(bridge, 2, 0.75)
    bridge.note_frame(b"#CG TEC event=AILEASE result=APPLIED uptime_ms=1000200")
    assert len(rig.relay.published) == 1
    bridge.note_frame(b"#CG TEC event=AILEASE result=APPLIED reason=AI_DEMO "
                      b"state=COOLING device_id=coldguard-001 boot_id=abcd0123 "
                      b"boot_count=7 uptime_ms=1000200")
    assert json.loads(rig.relay.published[-1][1])["command_id"] == _ai_command_id(2)
    _dispatch_ai(bridge, 3, 0.5)
    bridge.note_frame(b"#CG TEC event=AILEASE result=REFUSED reason=AI_DEMO_INTERLOCK_OPEN "
                      b"state=FAULT_LATCH device_id=coldguard-001 boot_id=abcd0123 "
                      b"boot_count=7 uptime_ms=1000300")
    rejected = json.loads(rig.relay.published[-1][1])
    assert rejected["status"] == "REJECTED"
    assert rejected["reason_code"] == "AI_DEMO_INTERLOCK_OPEN"
    assert rejected["applied"] is None
    assert bridge._ai_session is None
    assert rig.writer.lines[-1] == "STOP"


def test_ai_console_results_correlate_fifo_and_reject_wrong_identity(tmp_path, monkeypatch):
    rig = _ai_bridge(tmp_path, monkeypatch)
    bridge = rig.bridge
    _dispatch_ai(bridge, 1, 0.5)
    _dispatch_ai(bridge, 2, 0.6)
    bridge.note_frame(b"#CG TEC event=AILEASE result=APPLIED device_id=coldguard-001 "
                      b"boot_id=abcd0123 boot_count=7 uptime_ms=1000101")
    assert rig.relay.published == []  # START result must precede lease result.
    bridge.note_frame(b"#CG TEC event=AISTART result=OK device_id=coldguard-001 "
                      b"boot_id=abcd0123 boot_count=7 uptime_ms=1000100")
    bridge.note_frame(b"#CG TEC event=AILEASE result=APPLIED device_id=coldguard-001 "
                      b"boot_id=abcd0123 boot_count=7 uptime_ms=1000101")
    assert [json.loads(payload)["command_id"] for _, payload in rig.relay.published] == [
        _ai_command_id(1), _ai_command_id(2)]
    _dispatch_ai(bridge, 3, 0.4)
    bridge.note_frame(b"#CG TEC event=AILEASE result=APPLIED device_id=other "
                      b"boot_id=abcd0123 boot_count=7 uptime_ms=1000102")
    bridge.note_frame(b"#CG TEC event=AILEASE result=APPLIED device_id=coldguard-001 "
                      b"boot_id=deadbeef boot_count=7 uptime_ms=1000102")
    assert len(rig.relay.published) == 2
    bridge.note_frame(b"#CG TEC event=AILEASE result=APPLIED device_id=coldguard-001 "
                      b"boot_id=abcd0123 boot_count=7 uptime_ms=1000102")
    assert json.loads(rig.relay.published[-1][1])["command_id"] == _ai_command_id(3)


@pytest.mark.parametrize("cause", ["fault", "disconnect", "abort", "close", "boot"])
def test_ai_authority_loss_writes_one_best_effort_stop(tmp_path, monkeypatch, cause):
    rig = _ai_bridge(tmp_path, monkeypatch)
    bridge = rig.bridge
    _dispatch_ai(bridge, 1, 0.5)
    if cause == "fault":
        _feed(bridge, _commissioning_telemetry(
            seq=2, uptime_ms=1_001_000, fault_code="0x00000001",
            tec_state="FAULT_LATCH", pwm_duty=0, cooling_applied="OFF"))
    elif cause == "disconnect":
        bridge.invalidate_recovery_observation(boundary_lost=True)
    elif cause == "abort":
        bridge.abort_trial()
    elif cause == "close":
        bridge.close()
    else:
        _feed(bridge, BOOT.replace(b"abcd0123", b"deadbeef"))
    assert rig.writer.lines[-1] == "STOP"
    assert rig.writer.lines.count("STOP") == 1
    assert bridge._ai_session is None
    assert bridge.host_command_pending() is False
    bridge.close()
    assert rig.writer.lines.count("STOP") == 1


def test_ai_stop_failure_still_fences_authority(tmp_path, monkeypatch):
    rig = _ai_bridge(tmp_path, monkeypatch)
    _dispatch_ai(rig.bridge, 1, 0.5)
    def fail_stop(line):
        if line == "STOP":
            raise OSError("serial lost")
        rig.writer.lines.append(line)
    rig.bridge._write_line = fail_stop
    rig.bridge.close()
    assert rig.bridge._ai_session is None
    assert rig.bridge.host_command_pending() is False


def test_external_safe_off_closes_live_ai_session(tmp_path, monkeypatch):
    rig = _ai_bridge(tmp_path, monkeypatch)
    _dispatch_ai(rig.bridge, 1, 0.5)
    command = make_command(
        "00000000-0000-4000-8000-000000000099", device_id=DEVICE,
        cooling="OFF", duty=0, controller_id="REACTIVE",
        reason_code="PORTABLE_STOP_SAFE_OFF",
    )
    rig.bridge.handle_command_message(device_command_topic(DEVICE), command.model_dump_json().encode())
    assert rig.writer.lines[-1] == "STOP"
    assert rig.bridge._ai_session is None
    bridge = rig.bridge
    bridge.note_frame(
        b"#CG TEC event=STOP result=STOPPED state=COOLDOWN device_id=coldguard-001 "
        b"boot_id=abcd0123 boot_count=7 uptime_ms=1000100 duty=0")
    ack = json.loads(rig.relay.published[-1][1])
    assert ack["command_id"] == command.command_id and ack["status"] == "ACCEPTED"
    before = list(rig.writer.lines)
    _dispatch_ai(bridge, 2, 0.5)
    assert rig.writer.lines == before
    _write_json(rig.arm_path, {"armed": False, "source": "OPERATOR_INTENT",
                               "physical_authority": "NONE"})
    bridge.poll_control_state()
    _write_json(rig.arm_path, {"armed": True, "source": "OPERATOR_INTENT",
                               "physical_authority": "NONE"})
    bridge.poll_control_state()
    _dispatch_ai(bridge, 2, 0.5)
    assert bridge._ai_session is not None


def test_fault_clear_rejects_old_run_and_requires_fresh_arm(tmp_path, monkeypatch):
    rig = _ai_bridge(tmp_path, monkeypatch)
    bridge = rig.bridge
    _dispatch_ai(bridge, 1, 0.5)
    bridge.confirm_fault_clear(AI_BOOT, lambda: False)
    assert bridge._ai_session is None
    assert rig.writer.lines[-1] == "STOP"
    _write_json(rig.arm_path, {"armed": False, "source": "OPERATOR_INTENT",
                               "physical_authority": "NONE"})
    bridge.poll_control_state()
    _dispatch_ai(bridge, 2, 0.5)
    assert sum(line.startswith("AISTART ") for line in rig.writer.lines) == 1
    _write_json(rig.arm_path, {"armed": True, "source": "OPERATOR_INTENT",
                               "physical_authority": "NONE"})
    bridge.poll_control_state()
    _dispatch_ai(bridge, 2, 0.5, run_id="c" * 32)
    assert rig.writer.lines[-2:] == ["ARM 0123abcd", "AISTART 500 2 3000"]
    assert sum(line.startswith("AISTART ") for line in rig.writer.lines) == 2
    _dispatch_ai(bridge, 3, 0.5, run_id="c" * 32)
    assert rig.writer.lines[-1] == "AILEASE 3 500 3000"
    assert bridge.host_command_pending() is True
    bridge.set_fault_clear_pending(True)
    assert bridge.host_command_pending() is True
    before = list(rig.writer.lines)
    _dispatch_ai(bridge, 4, 0.5, run_id="c" * 32)
    assert rig.writer.lines == before
    bridge.set_fault_clear_pending(False)
    assert bridge.recovery_observation(now=rig.clock[0]).fault_clear_pending is False


def test_recovery_observation_populates_identity_epoch_auth_and_armed(tmp_path, monkeypatch):
    rig = _ai_bridge(tmp_path, monkeypatch, telemetry=_commissioning_telemetry(
        tec_state="ARMED", pwm_duty=0, cooling_applied="OFF"))
    capture = rig.bridge.recovery_observation(now=rig.clock[0])
    assert capture.usb_device == "USB-test-identity" and capture.epoch == 17
    assert capture.authenticated is True and capture.armed is True

    bridge = _bridge(usb_identity="USB-no-auth")
    _feed(bridge, BOOT, _commissioning_telemetry(
        tec_state="OFF", pwm_duty=0, cooling_applied="OFF"))
    assert bridge.recovery_observation(now=100.0).authenticated is False
    assert bridge.recovery_observation(now=100.0).armed is False

    bridge = _bridge()
    bridge.note_frame(BOOT)
    assert bridge.recovery_observation(now=100.0).authenticated is None
    bridge.note_frame(AUTH)
    assert bridge.recovery_observation(now=100.0).authenticated is None
    _feed(bridge, _commissioning_telemetry(
        tec_state="COOLING", pwm_duty=200, cooling_applied="ON"))
    capture = bridge.recovery_observation(now=100.0)
    assert capture.authenticated is True and capture.armed is None
