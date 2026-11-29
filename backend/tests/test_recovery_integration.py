"""Offline evidence from the gateway's actual serial owner loop."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
from threading import Event

import pytest

from integration.auth_recovery import RecoveryResetRequested
from integration.gateway_downlink import RecoveryCapture, RecoveryTelemetry
from integration.fault_clear import FaultClearOwner
from scripts import serial_mqtt_gateway as gateway
from tests import test_serial_gateway_downlink as fixtures


def test_gateway_reports_only_observed_authority_on_its_owned_stream(monkeypatch):
    stop = Event()
    snapshots = []
    lifecycle = []
    bridge = fixtures._bridge(auto_sync=False)
    bridge.install = lambda: None
    pub = fixtures.PumpPublisher()
    telemetry = fixtures._commissioning_telemetry(
        boot_id="abcd0123", seq=101, uptime_ms=101000,
        tec_state="OFF", fault_code="0x00000000", pwm_duty=0, cooling_applied="OFF",
    )
    clock = [100.0]
    monkeypatch.setattr(gateway, "monotonic", lambda: clock[0])

    class Stream:
        chunks = iter([
            fixtures.BOOT + b"\n" + fixtures.AUTH + b"\n" + telemetry + b"\n",
            b"", b"#CG TELEM malformed\n",
        ])

        def read(self, size):
            try:
                chunk = next(self.chunks)
            except StopIteration:
                stop.set()
                return b""
            if not chunk:
                clock[0] += 7.0
            return chunk

        def write(self, data):
            pytest.fail("Observation must not write serial commands")

    stream = Stream()

    @contextmanager
    def open_serial():
        lifecycle.append("open")
        try:
            yield stream
        finally:
            assert bridge.recovery_observation(now=clock[0]).connected is False
            lifecycle.append("close")

    @contextmanager
    def connect():
        yield pub

    def make_bridge(publisher, owned_stream):
        assert owned_stream is stream and publisher is pub
        return bridge

    gateway.run_live_downlink(
        open_serial, connect, topic=fixtures.TOPIC, stop=stop,
        make_bridge=make_bridge, on_recovery_observation=snapshots.append,
    )
    current = snapshots[0]
    assert current.connected and current.boot_id == "abcd0123"
    assert current.capture_id
    assert current.auth_observed is True
    assert current.telemetry.pwm_duty == 0
    assert current.telemetry.tec_state == "OFF"
    assert current.telemetry.fault_code == "0x00000000"
    assert current.usb_device is None and current.epoch == 0
    assert current.authenticated is True and current.armed is False
    assert current.fault_clear_pending is False
    assert fixtures.AUTH.split()[2].decode().split("=")[1] not in repr(current)
    assert snapshots[1].telemetry is None
    assert snapshots[2].telemetry is None
    assert lifecycle == ["open", "close"]
    assert sum(topic == fixtures.TOPIC for topic, _ in pub.published) == 1


@pytest.mark.parametrize("next_frame", [
    b"#CG BOOT event=IDENTITY device_id=coldguard-001 boot_id=beefcafe",
    b"#CG BOOT event=IDENTITY device_id=coldguard-001 boot_id=garbage",
    b"#CG AUTH broken-record",
    b"#CG TELEM invalid",
    b"#CG TELEM " + b"x" * 4096,
])
def test_relevant_boundary_invalidates_observation_before_another_snapshot(next_frame):
    bridge = fixtures._bridge(auto_sync=False)
    telemetry = fixtures._commissioning_telemetry(
        boot_id="abcd0123", seq=101, uptime_ms=101000,
        tec_state="ARMED", fault_code="0x00000001", pwm_duty=0, cooling_applied="OFF",
    )
    samples = []
    stop = Event()

    def report(sample):
        samples.append(sample)
        if len(samples) == 2:
            stop.set()

    gateway.pump_leader(
        fixtures.ChunkStream(fixtures.BOOT + b"\n" + telemetry + b"\n", next_frame + b"\n"),
        fixtures.PumpPublisher(), topic=fixtures.TOPIC, stop=stop,
        bridge=bridge, on_recovery_observation=report,
    )
    assert samples[0].armed is True
    assert samples[0].auth_observed is None
    assert samples[0].telemetry.fault_code == "0x00000001"
    assert samples[1].telemetry is None


@pytest.mark.parametrize("metadata", [{"replay": True}, {"synthetic": True}, {"device_id": "other"}])
def test_record_from_replay_synthetic_or_wrong_device_has_no_authority(metadata):
    bridge = fixtures._bridge(auto_sync=False)
    bridge.note_frame(fixtures.BOOT)
    frame = fixtures._commissioning_telemetry(
        boot_id="abcd0123", seq=101, uptime_ms=101000,
        tec_state="OFF", fault_code="0x00000000", pwm_duty=0, cooling_applied="OFF",
    )
    data = json.loads(gateway.translate(
        frame, topic=fixtures.TOPIC, gateway_received_at=datetime.now(timezone.utc), replay=False,
    ))
    data.update(metadata)
    bridge.note_telemetry(data, read_at=100.0)
    snapshot = bridge.recovery_observation(now=100.0)
    assert snapshot.telemetry is None and snapshot.boot_id is None


def test_conflicting_off_and_nonzero_duty_is_not_recovery_evidence():
    bridge = fixtures._bridge(auto_sync=False)
    bridge.note_frame(fixtures.BOOT)
    frame = fixtures._commissioning_telemetry(
        boot_id="abcd0123", seq=101, uptime_ms=101000,
        tec_state="OFF", fault_code="0x00000000", pwm_duty=100, cooling_applied="OFF",
    )
    data = json.loads(gateway.translate(
        frame, topic=fixtures.TOPIC, gateway_received_at=datetime.now(timezone.utc), replay=False,
    ))
    bridge.note_telemetry(data, read_at=100.0)
    assert bridge.recovery_observation(now=100.0).telemetry is None


def test_transport_failure_releases_capture_before_closing_the_handle():
    stop = Event()
    bridge = fixtures._bridge(auto_sync=False)
    bridge.install = lambda: None
    snapshots = []
    transitions = []

    class BrokenStream:
        def read(self, size):
            raise OSError("transport lost")

    @contextmanager
    def serial():
        transitions.append("open")
        try:
            yield BrokenStream()
        finally:
            assert bridge.recovery_observation(now=100.0).connected is False
            transitions.append("close")

    @contextmanager
    def connect():
        yield fixtures.PumpPublisher()

    with pytest.raises(OSError, match="transport lost"):
        gateway.run_live_downlink(
            serial, connect, topic=fixtures.TOPIC, stop=stop,
            make_bridge=lambda *_: bridge, on_recovery_observation=snapshots.append,
        )
    assert transitions == ["open", "close"] and snapshots == []


def _observe_chunks(*chunks):
    bridge = fixtures._bridge(auto_sync=False)
    publisher = fixtures.PumpPublisher()
    stop = Event()
    samples = []

    def report(sample):
        samples.append(sample)
        if len(samples) == len(chunks):
            stop.set()

    gateway.pump_leader(fixtures.ChunkStream(*chunks), publisher, topic=fixtures.TOPIC,
                        stop=stop, bridge=bridge, on_recovery_observation=report)
    return samples, publisher


def _recovery_telem(boot="abcd0123", count=7, seq=101):
    return fixtures._commissioning_telemetry(
        boot_id=boot, boot_count=count, seq=seq, uptime_ms=seq * 1000,
        tec_state="OFF", fault_code="0x00000000", pwm_duty=0, cooling_applied="OFF",
    ) + b"\n"


def _identity(boot, count):
    return f"#CG BOOT event=IDENTITY device_id={fixtures.DEVICE} boot_id={boot} boot_count={count}\n".encode()


def test_retired_boot_does_not_reappear_after_confirmed_transition():
    old = _recovery_telem()
    new = _recovery_telem("1234beef", 8, 1)
    samples, publisher = _observe_chunks(
        fixtures.BOOT + b"\n" + old, _identity("1234beef", 8) + new, old,
        _recovery_telem("1234beef", 8, 2),
    )
    assert [sample.boot_id for sample in samples] == ["abcd0123", "1234beef", None, "1234beef"]
    assert sum(topic == fixtures.TOPIC for topic, _ in publisher.published) == 4


def test_partial_boot_withholds_previous_sample_and_completes_normally():
    boundary = _identity("1234beef", 8)
    samples, _ = _observe_chunks(
        fixtures.BOOT + b"\n" + _recovery_telem() + boundary[:16],
        b"", boundary[16:] + _recovery_telem("1234beef", 8, 1),
    )
    assert [sample.boot_id for sample in samples] == [None, None, "1234beef"]


@pytest.mark.parametrize("suffix", [
    b"", b" ttl_ms=120000", b" ttl_ms=bad clear_requires_token=1",
    b" ttl_ms=0 clear_requires_token=1", b" ttl_ms=120000 clear_requires_token=0",
    b" ttl_ms=120000 ttl_ms=120000 clear_requires_token=1",
])
def test_incomplete_or_contradictory_auth_has_no_authenticated_authority(suffix):
    # Use the shared synthetic wire credential without printing its contents.
    token_field = fixtures.AUTH.split()[2]
    samples, _ = _observe_chunks(
        fixtures.BOOT + b"\n" + b"#CG AUTH " + token_field + suffix + b"\n" + _recovery_telem(),
    )
    assert samples[0].telemetry is not None
    assert samples[0].auth_observed is None
    assert samples[0].authenticated is False


def test_fragmented_ordinary_telemetry_does_not_destroy_previous_sample():
    next_sample = _recovery_telem(seq=102)
    samples, _ = _observe_chunks(
        fixtures.BOOT + b"\n" + _recovery_telem() + next_sample[:16], next_sample[16:],
    )
    assert [sample.boot_id for sample in samples] == ["abcd0123", "abcd0123"]


def test_new_capture_does_not_use_previous_capture_identity():
    first, _ = _observe_chunks(fixtures.BOOT + b"\n" + _recovery_telem())
    second, _ = _observe_chunks(_recovery_telem())
    assert first[0].capture_id != second[0].capture_id
    assert second[0].telemetry is None


def test_delayed_boot_banner_cannot_roll_back_the_high_water_mark():
    samples, _ = _observe_chunks(
        fixtures.BOOT + b"\n" + _recovery_telem(),
        _identity("1234beef", 8) + _recovery_telem("1234beef", 8, 1),
        fixtures.BOOT + b"\n" + _recovery_telem(seq=102),
        _identity("0123cafe", 9) + _recovery_telem("0123cafe", 9, 1),
    )
    assert [sample.boot_id for sample in samples] == ["abcd0123", "1234beef", None, "0123cafe"]


def test_lost_framing_requires_a_new_valid_boot_boundary():
    samples, _ = _observe_chunks(
        fixtures.BOOT + b"\n" + _recovery_telem(),
        b"#CG BOOT " + b"x" * 4096 + b"\n", _recovery_telem(seq=102),
        _identity("1234beef", 8) + _recovery_telem("1234beef", 8, 1),
    )
    assert [sample.boot_id for sample in samples] == ["abcd0123", None, None, "1234beef"]


def test_completed_truncated_boot_cannot_revive_prior_boot():
    samples, _ = _observe_chunks(
        fixtures.BOOT + b"\n" + _recovery_telem() + b"#CG BO", b"\n" + _recovery_telem(seq=102),
    )
    assert all(sample.telemetry is None for sample in samples)


def test_new_identity_after_discarded_line_in_same_read_is_usable():
    samples, _ = _observe_chunks(
        fixtures.BOOT + b"\n" + _recovery_telem(),
        b"x" * 4096 + b"\n" + _identity("1234beef", 8) + _recovery_telem("1234beef", 8, 1),
    )
    assert [sample.boot_id for sample in samples] == ["abcd0123", "1234beef"]


@pytest.mark.parametrize("invalid_frame", [
    b"#CG TELEM malformed",
    b"#CG TELEM " + fixtures.AUTH.split()[2],
], ids=["malformed", "credential-bearing"])
def test_invalid_telemetry_ends_recovery_auth_window(invalid_frame):
    samples, _ = _observe_chunks(
        b"\n".join((fixtures.BOOT, invalid_frame, fixtures.AUTH, _recovery_telem())),
    )
    assert samples[0].telemetry is not None and samples[0].auth_observed is None


def test_telemetry_for_unconfirmed_successor_retires_current_authority():
    samples, _ = _observe_chunks(
        fixtures.BOOT + b"\n" + _recovery_telem(), _recovery_telem("1234beef", 8, 1),
        _recovery_telem(seq=102), _identity("1234beef", 8) + _recovery_telem("1234beef", 8, 2),
    )
    assert [sample.boot_id for sample in samples] == ["abcd0123", None, None, "1234beef"]


_USB = "303a:1001:serial-1"
_BINDING = {"port": "COM9", "usb_device": _USB, "vid": 0x303A, "pid": 0x1001, "serial": "serial-1"}


def test_usb_absence_or_mismatch_refuses_before_open(monkeypatch):
    opened = []

    def open_serial(*_):
        opened.append(True)
        pytest.fail("serial must not open without an exact stable USB binding")

    def absent(*_):
        raise gateway.SerialBindingError("absent")

    monkeypatch.setattr(gateway, "resolve_usb_binding", absent)
    with pytest.raises(gateway.SerialBindingError):
        gateway.open_bound_stream(open_serial, "COM9", 115200, _USB)
    for invalid in ({"port": "COM9"}, {**_BINDING, "usb_device": "303a:1001:other"}):
        monkeypatch.setattr(gateway, "resolve_usb_binding", lambda *_: invalid)
        with pytest.raises(gateway.SerialBindingError):
            gateway.open_bound_stream(open_serial, "COM9", 115200, _USB)
    assert opened == []


def test_usb_binding_is_checked_before_and_immediately_after_open(monkeypatch):
    calls = []

    class Stream:
        write_timeout = None
        closed = False

        def close(self):
            self.closed = True

    stream = Stream()
    monkeypatch.setattr(
        gateway, "resolve_usb_binding",
        lambda port, expected: calls.append((port, expected)) or dict(_BINDING),
    )
    opened = []
    bound, identity = gateway.open_bound_stream(
        lambda port, baud: opened.append((port, baud)) or stream,
        "COM9", 115200, _USB,
    )
    assert bound is stream and identity == _BINDING
    assert opened == [("COM9", 115200)]
    assert calls == [("COM9", _USB), ("COM9", _USB)]
    assert stream.write_timeout == gateway.NETWORK_TIMEOUT and stream.closed is False


def test_usb_identity_change_after_open_closes_stream_and_refuses(monkeypatch):
    identities = iter([_BINDING, {**_BINDING, "usb_device": "303a:1001:other"}])
    monkeypatch.setattr(gateway, "resolve_usb_binding", lambda *_: next(identities))

    class Stream:
        closed = False

        def close(self):
            self.closed = True

    stream = Stream()
    with pytest.raises(gateway.SerialBindingError):
        gateway.open_bound_stream(lambda *_: stream, "COM9", 115200, _USB)
    assert stream.closed is True


def test_session_requires_auth_and_valid_telemetry_and_never_contains_token(
    tmp_path, monkeypatch,
):
    monkeypatch.delenv("COLDGUARD_CLEAR_STATE_DIR", raising=False)
    session_file, connection_file = tmp_path / "session.json", tmp_path / "connection.json"
    bridge = fixtures._bridge(auto_sync=False, usb_identity=_USB, epoch=4)
    bridge.install = lambda: None
    telemetry = fixtures._commissioning_telemetry(
        boot_id="abcd0123", seq=101, uptime_ms=101000,
        tec_state="OFF", fault_code="0x00000000", pwm_duty=0, cooling_applied="OFF",
    )
    stop = Event()
    clock = [100.0]
    monkeypatch.setattr(gateway, "monotonic", lambda: clock[0])
    trace = {}
    original_publish, original_close = gateway.GatewayStatus.publish, gateway.GatewayStatus.close

    def publish(status, owned_bridge, *, now):
        before = status.session_file.exists()
        original_publish(status, owned_bridge, now=now)
        trace.setdefault("writes", []).append((before, status.session_file.exists()))

    def close(status):
        trace["before_close"] = json.loads(status.session_file.read_text(encoding="utf-8"))
        original_close(status)

    monkeypatch.setattr(gateway.GatewayStatus, "publish", publish)
    monkeypatch.setattr(gateway.GatewayStatus, "close", close)

    class Stream:
        chunks = iter([fixtures.BOOT + b"\n" + fixtures.AUTH + b"\n", telemetry + b"\n"])
        reads = 0

        def read(self, size):
            self.reads += 1
            if self.reads == 2:
                stop.set()
            return next(self.chunks)

        def write(self, data):
            pytest.fail("observation must not write serial commands")

    @contextmanager
    def serial():
        yield Stream()

    @contextmanager
    def connect():
        yield fixtures.PumpPublisher()

    gateway.run_live_downlink(
        serial, connect, topic=fixtures.TOPIC, stop=stop,
        make_bridge=lambda *_: bridge,
        session_file=session_file, connection_file=connection_file, epoch=4,
    )
    assert trace["writes"][:2] == [(False, False), (False, False)]
    assert trace["writes"][-1] == (False, True)
    current = trace["before_close"]
    assert current["schema"] == "coldguard.leader.gateway_session.v1"
    assert current["connected"] is True
    assert current["device_id"] == fixtures.DEVICE
    assert current["boot_id"] == "abcd0123" and current["epoch"] == 4
    assert current["capture_id"] and current["usb_device"] == _USB and current["captured_at"]
    token = fixtures.AUTH.split()[2].decode("ascii")
    assert token not in session_file.read_text(encoding="utf-8")
    assert token not in connection_file.read_text(encoding="utf-8")
    closed = json.loads(session_file.read_text(encoding="utf-8"))
    assert closed["connected"] is False
    assert json.loads(connection_file.read_text(encoding="utf-8"))["connected"] is False


def test_clear_observes_every_raw_frame_and_cannot_poll_while_host_is_pending():
    bridge = fixtures._bridge(auto_sync=False)
    observed = []

    class Owner:
        def observe(self, frame):
            observed.append(frame)

        def poll(self):
            pytest.fail("CLEAR must not poll while a host command is pending")

    stop = Event()
    publisher = fixtures.PumpPublisher()

    def report(_):
        stop.set()

    def occupy(_):
        bridge._pending_run = object()

    telemetry = _recovery_telem()
    gateway.pump_leader(
        fixtures.ChunkStream(fixtures.BOOT + b"\n" + fixtures.AUTH + b"\n" + telemetry),
        publisher, topic=fixtures.TOPIC, stop=stop, bridge=bridge,
        clear_owner=Owner(), on_recovery_observation=report,
        on_boot_transition=occupy,
    )
    assert observed == [fixtures.BOOT, fixtures.AUTH, telemetry.rstrip(b"\n")]
    assert bridge.recovery_observation(now=100.0).fault_clear_pending is False
    assert fixtures.AUTH.split()[2].decode("ascii") not in repr(publisher.published)


def test_clear_adapter_holds_bridge_fence_without_self_deadlock(tmp_path, monkeypatch):
    bridge = fixtures._bridge(auto_sync=False)
    arm = tmp_path / "arm.json"
    arm.write_text(json.dumps({
        "armed": False, "source": "OPERATOR_INTENT", "physical_authority": "NONE",
    }), encoding="utf-8")
    owner = FaultClearOwner(
        tmp_path / "clear", write_line=bridge._write_line, arm_file=arm,
        host_command_pending=bridge.host_command_pending,
    )
    owner._gateway_bridge = bridge
    sampled = []
    monkeypatch.setattr(FaultClearOwner, "poll", lambda self: sampled.append(self._host_command_pending()))
    gateway._poll_clear_owner(owner, bridge)
    assert sampled == [False]
    assert bridge.recovery_observation(now=100.0).fault_clear_pending is False
    bridge._pending_run = object()
    gateway._poll_clear_owner(owner, bridge)
    assert sampled == [False]
    owner.close()
    bridge.close()


def test_run_live_creates_configured_clear_owner_and_closes_it_before_bridge(
    tmp_path, monkeypatch,
):
    lifecycle, captured = [], {}
    arm = tmp_path / "arm.json"
    arm.write_text(json.dumps({
        "armed": True, "source": "OPERATOR_INTENT", "physical_authority": "NONE",
    }), encoding="utf-8")
    monkeypatch.setenv("COLDGUARD_CLEAR_STATE_DIR", str(tmp_path / "clear"))
    monkeypatch.setenv("CG_ARM_INTENT_FILE", str(arm))
    monkeypatch.setattr(gateway, "pump_leader", lambda *_, **__: None)

    class Owner:
        def __init__(self, directory, *, write_line, arm_file, host_command_pending, on_confirmed):
            captured.update(
                directory=directory, write_line=write_line, arm_file=arm_file,
                host_command_pending=host_command_pending, on_confirmed=on_confirmed,
            )

        def close(self):
            lifecycle.append("owner")

    class Bridge:
        def __init__(self):
            self._write_line = lambda line: None

        def install(self):
            pass

        def host_command_pending(self):
            return False

        def confirm_fault_clear(self, boot, operator_armed):
            captured["confirmed"] = (boot, operator_armed())

        def close(self):
            lifecycle.append("bridge")

    bridge = Bridge()
    monkeypatch.setattr(gateway, "FaultClearOwner", Owner)

    @contextmanager
    def serial():
        yield object()

    @contextmanager
    def connect():
        yield object()

    gateway.run_live_downlink(
        serial, connect, topic=fixtures.TOPIC, stop=Event(), make_bridge=lambda *_: bridge,
    )
    assert captured["write_line"] is bridge._write_line
    assert captured["arm_file"] == str(arm)
    assert captured["host_command_pending"]() is False
    captured["on_confirmed"]("abcd0123")
    assert captured["confirmed"] == ("abcd0123", True)
    assert lifecycle == ["owner", "bridge"]


def _recovery_capture(**changes):
    capture = RecoveryCapture(
        device_id=fixtures.DEVICE, capture_id="capture-1", boot_id="abcd0123",
        connected=True,
        telemetry=RecoveryTelemetry(100.0, "OFF", 0, "0x00000000"),
        auth_observed=False, armed=False, host_command_pending=False,
        usb_device=_USB, epoch=7, authenticated=False, fault_clear_pending=False,
    )
    return replace(capture, **changes)


class _CaptureBridge:
    def __init__(self, *captures):
        self.captures = list(captures)

    def recovery_observation(self, *, now):
        return self.captures[0] if len(self.captures) == 1 else self.captures.pop(0)


def test_recovery_executor_runs_only_for_fresh_explicit_safe_same_session_evidence():
    calls = []
    recovery = gateway.GatewayRecovery(lambda stream: calls.append(stream), clock=lambda: 100.0)
    stream = object()
    with pytest.raises(RecoveryResetRequested):
        recovery.tick(_CaptureBridge(_recovery_capture()), stream, now=100.0)
    assert calls == [stream]
    after = _recovery_capture(
        capture_id="capture-2", boot_id="1234beef", authenticated=True, auth_observed=True,
    )
    recovery.tick(_CaptureBridge(after), stream, now=100.0)
    assert calls == [stream] and recovery.request is None


@pytest.mark.parametrize("changes", [
    {"authenticated": None}, {"authenticated": True},
    {"armed": None}, {"armed": True},
    {"fault_clear_pending": None}, {"fault_clear_pending": True},
    {"host_command_pending": True}, {"connected": False},
    {"usb_device": None}, {"epoch": 0}, {"capture_id": ""}, {"boot_id": None},
    {"telemetry": None},
    {"telemetry": RecoveryTelemetry(96.99, "OFF", 0, "0x00000000")},
    {"telemetry": RecoveryTelemetry(100.0, "ARMED", 0, "0x00000000")},
    {"telemetry": RecoveryTelemetry(100.0, "OFF", 1, "0x00000000")},
    {"telemetry": RecoveryTelemetry(100.0, "FAULT_LATCH", 0, "0x00000001")},
])
def test_unknown_stale_unsafe_or_busy_authority_never_invokes_reset(changes):
    calls = []
    recovery = gateway.GatewayRecovery(lambda stream: calls.append(stream), clock=lambda: 100.0)
    recovery.tick(_CaptureBridge(_recovery_capture(**changes)), object(), now=100.0)
    assert calls == []


@pytest.mark.parametrize("latest_changes", [
    {"capture_id": "capture-old"}, {"boot_id": "deadbeef"},
    {"epoch": 8}, {"authenticated": None}, {"fault_clear_pending": True},
])
def test_reset_revalidation_rejects_changed_capture_boot_epoch_or_authority(latest_changes):
    calls = []
    recovery = gateway.GatewayRecovery(lambda stream: calls.append(stream), clock=lambda: 100.0)
    safe = _recovery_capture()
    bridge = _CaptureBridge(safe, _recovery_capture(**latest_changes))
    recovery.tick(bridge, object(), now=100.0)
    assert calls == [] and recovery.request is None
    recovery.tick(_CaptureBridge(safe), object(), now=100.0)
    assert calls == []


def test_failed_reset_executor_consumes_episode_without_retry():
    calls = []

    def fail(_):
        calls.append(True)
        raise OSError("injected reset failure")

    recovery = gateway.GatewayRecovery(fail, clock=lambda: 100.0)
    bridge = _CaptureBridge(_recovery_capture())
    recovery.tick(bridge, object(), now=100.0)
    recovery.tick(bridge, object(), now=100.0)
    assert calls == [True] and recovery.request is None


def test_reconnect_advances_epoch_only_for_ordinary_transport_loss():
    attempts, delays = [], []

    class Stop:
        waits = 0

        def is_set(self):
            return self.waits >= 4

        def wait(self, delay):
            delays.append(delay)
            self.waits += 1
            return self.is_set()

    actions = iter([OSError("lost"), RecoveryResetRequested("reset"), OSError("lost"), None])

    def session(*_, epoch, **__):
        attempts.append(epoch)
        action = next(actions)
        if action is not None:
            raise action

    gateway.run_downlink_sessions(
        lambda: None, lambda: None, topic=fixtures.TOPIC, stop=Stop(),
        make_bridge=lambda *_: None, epoch=1, reconnect=True, retry_delay=99,
        session_runner=session,
    )
    assert attempts == [1, 2, 2, 3]
    assert delays == [2.0, 2.0, 2.0]


def test_without_reconnect_preserves_one_session_behavior():
    attempts = []

    def session(*_, epoch, **__):
        attempts.append(epoch)
        raise OSError("lost")

    with pytest.raises(OSError, match="lost"):
        gateway.run_downlink_sessions(
            lambda: None, lambda: None, topic=fixtures.TOPIC, stop=Event(),
            make_bridge=lambda *_: None, reconnect=False, session_runner=session,
        )
    assert attempts == [1]


def test_main_wires_real_reset_executor_only_with_explicit_auth_recovery(monkeypatch):
    captured = {}

    def sessions(*_, **kwargs):
        captured.update(kwargs)
        kwargs["make_bridge"](object(), object(), 3)

    monkeypatch.setattr(gateway, "run_downlink_sessions", sessions)
    monkeypatch.setattr(gateway, "DownlinkBridge", lambda *_, **kwargs: captured.setdefault("bridge", kwargs))
    base = ["--serial-port", "COM9", "--device-id", fixtures.DEVICE, "--enable-downlink"]
    assert gateway.main(base) == 0
    assert captured["recovery"] is None and captured["bridge"]["epoch"] == 3
    captured.clear()
    monkeypatch.setenv("COLDGUARD_CLEAR_STATE_DIR", "runtime-clear-state")
    assert gateway.main(base + ["--auth-recovery"]) == 0
    assert captured["recovery"].reset_executor is gateway.pulse_reset_lines


def test_dashboard_ai_requires_loopback_and_validates_grant_on_every_callback(
    tmp_path, monkeypatch,
):
    from integration import supervised_ai_controller

    captured = {}
    monkeypatch.setattr(
        gateway, "run_downlink_sessions",
        lambda *_, **kwargs: kwargs["make_bridge"](object(), object(), 1),
    )
    monkeypatch.setattr(gateway, "DownlinkBridge", lambda *_, **kwargs: captured.setdefault("bridge", kwargs))
    reads = []

    def read(path, *, device_id, expected_boot_id, now=None):
        reads.append((path, device_id, expected_boot_id))
        return object(), None

    monkeypatch.setattr(supervised_ai_controller, "read_supervisor_grant", read)
    grant = tmp_path / "grant.json"
    argv = [
        "--serial-port", "COM9", "--device-id", fixtures.DEVICE, "--enable-downlink",
        "--dashboard-ai", "--trial-profile", "TEC1000", "--device-envelope",
        "--supervisor-grant-file", str(grant), "--broker-host", "127.0.0.1",
    ]
    assert gateway.main(argv) == 0
    validator = captured["bridge"]["supervisor_grant_validator"]
    assert validator("abcd0123") is True and validator("1234beef") is True
    assert reads == [(grant, fixtures.DEVICE, "abcd0123"), (grant, fixtures.DEVICE, "1234beef")]
    assert captured["bridge"]["dashboard_ai"] is True
    with pytest.raises(SystemExit):
        gateway.main([
            "--serial-port", "COM9", "--device-id", fixtures.DEVICE, "--enable-downlink",
            "--dashboard-ai", "--trial-profile", "TEC1000", "--device-envelope",
            "--supervisor-grant-file", str(grant), "--broker-host", "192.0.2.1", "--tls",
        ])
