"""Run telemetry and optional command downlink through one serial owner.

The downlink and telemetry pump share the framing, serial handle and MQTT
session. The telemetry-only gateway is available in `scripts.serial_gateway`.
This entrypoint activates downlink only with `--enable-downlink`.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import sys
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from threading import Event
from time import monotonic
from uuid import uuid4

# Support direct script invocation from the repository.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from integration.auth_recovery import (
    RecoveryObservation, RecoveryPolicy, RecoveryResetRequested, RecoveryState,
    SessionIdentity, pulse_reset_lines,
)
from integration.gateway_downlink import (
    AUTH_PREFIX, DEVICE_ACK_PREFIX, SYNC_PERIOD_S, CommandSerialWriter, DownlinkBridge,
    RecoveryCapture, RecoveryTelemetry,
)
from integration.fault_clear import FaultClearOwner
from integration.runtime_config import (
    SerialBindingError, atomic_json, resolve_usb_binding,
)
from integration.supervised_profile import DEFAULT_PROFILE, PROFILES_BY_NAME, resolve_name
from scripts.serial_gateway import (
    NETWORK_TIMEOUT, Publisher, SerialFramer, TelemetryError,
    open_serial_port, translate,
)

log = logging.getLogger(__name__)


def operator_console(bridge):
    """Read the foreground Windows console without blocking the serial pump."""
    if os.name != "nt" or not sys.stdin.isatty():
        return None
    import msvcrt

    line = ""
    overflow = False
    token = bridge.profile.console_token
    print(f"Observe only. After operator GO, type GRANT {token}. Type ABORT {token} to stop.", flush=True)

    def poll():
        nonlocal line, overflow
        for _ in range(32):
            if not msvcrt.kbhit():
                break
            char = msvcrt.getwch()
            if char == "\r":
                print(flush=True)
                if not overflow and line == f"GRANT {token}":
                    command = str(uuid4())
                    boot = bridge.grant_trial(command)
                    if boot:
                        print(f"Trial grant: device={bridge.device_id} boot={boot} command={command}", flush=True)
                    else:
                        print("Grant refused: requires a ready current boot and an unused session.", flush=True)
                elif not overflow and line == f"ABORT {token}":
                    bridge.abort_trial()
                    print("Trial authority revoked. Verify final OFF/0.", flush=True)
                line = ""
                overflow = False
            elif char == "\b":
                line = line[:-1]
            elif len(line) < 32:
                line += char
            else:
                overflow = True

    return poll


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _strict_arm_intent(path) -> bool:
    if path is None:
        return False
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    return (
        type(raw) is dict
        and raw.get("armed") is True
        and raw.get("source") == "OPERATOR_INTENT"
        and raw.get("physical_authority") == "NONE"
    )


def _validated_usb_binding(binding, expected=None) -> dict:
    if type(binding) is not dict:
        raise SerialBindingError("USB binding is unavailable")
    device = binding.get("usb_device")
    serial = binding.get("serial")
    vid, pid = binding.get("vid"), binding.get("pid")
    if (
        type(device) is not str or not device.strip()
        or type(serial) is not str or not serial.strip()
        or type(vid) is not int or not 0 <= vid <= 0xFFFF
        or type(pid) is not int or not 0 <= pid <= 0xFFFF
        or type(binding.get("port")) is not str or not binding["port"].strip()
    ):
        raise SerialBindingError("stable USB identity requires VID/PID and serial/location")
    if expected is not None and device != expected:
        raise SerialBindingError("USB identity changed on the selected serial port")
    return dict(binding)


def open_bound_stream(open_serial, port_name, baud, expected=None):
    """Bind stable USB identity before opening and again immediately after."""
    before = _validated_usb_binding(
        resolve_usb_binding(port_name, expected), expected,
    )
    stream = open_serial(port_name, baud)
    try:
        after = _validated_usb_binding(
            resolve_usb_binding(port_name, before["usb_device"]), before["usb_device"],
        )
        if after["usb_device"] != before["usb_device"]:
            raise SerialBindingError("USB identity changed while the serial port opened")
        stream.write_timeout = NETWORK_TIMEOUT
    except BaseException:
        stream.close()
        raise
    return stream, after


def _recovery_observation(capture, now: float) -> RecoveryObservation | None:
    """Convert only complete, explicit current-capture authority."""
    if (
        type(capture) is not RecoveryCapture
        or type(capture.telemetry) is not RecoveryTelemetry
        or capture.connected is not True
        or capture.host_command_pending is not False
        or type(capture.usb_device) is not str or not capture.usb_device.strip()
        or type(capture.epoch) is not int or capture.epoch <= 0
        or type(capture.capture_id) is not str or not capture.capture_id.strip()
        or type(capture.boot_id) is not str or not capture.boot_id.strip()
        or type(capture.authenticated) is not bool
        or type(capture.armed) is not bool
        or type(capture.fault_clear_pending) is not bool
    ):
        return None
    sample = capture.telemetry
    if (
        type(sample.observed_at) not in (int, float) or not isfinite(sample.observed_at)
        or type(sample.tec_state) is not str
        or type(sample.pwm_duty) is not int
        or type(sample.fault_code) is not str
    ):
        return None
    fault_status = (
        "NO_FAULT"
        if sample.fault_code == "0x00000000" and sample.tec_state != "FAULT_LATCH"
        else "FAULT"
    )
    session = SessionIdentity(capture.usb_device, capture.capture_id, capture.boot_id)
    return RecoveryObservation(
        epoch=capture.epoch,
        session=session,
        telemetry_session=session,
        safety_session=session,
        connected=True,
        telemetry_at=sample.observed_at,
        safety_at=sample.observed_at,
        authenticated=capture.authenticated,
        armed=capture.armed,
        fault_clear_pending=capture.fault_clear_pending,
        tec_state=sample.tec_state,
        pwm_duty=sample.pwm_duty,
        fault_code=sample.fault_code,
        fault_status=fault_status,
    )


class GatewayRecovery:
    """One process-owner recovery budget across supervised serial sessions."""

    def __init__(self, reset_executor, *, clock=monotonic, owner=None):
        if not callable(reset_executor):
            raise ValueError("a reset executor is required")
        self.owner = owner if owner is not None else object()
        self.clock = clock
        self.reset_executor = reset_executor
        self.policy: RecoveryPolicy | None = None
        self.device: str | None = None
        self.request = None

    def _policy_for(self, capture) -> RecoveryPolicy | None:
        if type(capture) is not RecoveryCapture or type(capture.usb_device) is not str:
            return self.policy
        if self.policy is None:
            self.device = capture.usb_device
            self.policy = RecoveryPolicy(self.owner, self.device, clock=self.clock)
        return self.policy if capture.usb_device == self.device else None

    def tick(self, bridge, stream, *, now: float) -> None:
        capture = bridge.recovery_observation(now=now)
        observation = _recovery_observation(capture, now)
        policy = self._policy_for(capture)
        if self.request is not None and policy is not None:
            state = policy.observe_result(self.owner, self.request, observation)
            if state is not RecoveryState.WAITING:
                self.request = None
        if observation is None or policy is None:
            return

        # Observe any prior reset result before asking for this episode's one request.
        request = policy.request_reset(self.owner, observation)
        if request is None:
            return
        self.request = request

        # Re-read after admission: no stale callback or reused capture may effect a reset.
        try:
            latest_now = self.clock()
            latest = bridge.recovery_observation(now=latest_now)
        except Exception:
            latest = None
            latest_now = now
        current = _recovery_observation(latest, latest_now) if latest is not None else None
        if (
            type(latest) is not RecoveryCapture
            or latest.capture_id != capture.capture_id
            or latest.epoch != capture.epoch
            or current is None
            or not policy.reset_ready(self.owner, request, current)
        ):
            policy.observe_result(self.owner, request, transport_failed=True)
            self.request = None
            return
        try:
            self.reset_executor(stream)
        except RecoveryResetRequested:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed effect is consumed, never retried
            policy.observe_result(self.owner, request, transport_failed=True)
            self.request = None
            log.warning("AUTH recovery reset failed (%s); episode consumed", type(exc).__name__)
            return
        raise RecoveryResetRequested("AUTH recovery reset completed")


class GatewayStatus:
    """Atomic token-free session and connection records for the current owner."""

    def __init__(self, device_id, *, epoch=1, session_file=None, connection_file=None):
        self.device_id = device_id
        self.epoch = epoch
        self.session_file = Path(session_file) if session_file is not None else None
        self.connection_file = Path(connection_file) if connection_file is not None else None
        self._session_written = False
        self._captured_at = None
        self._last = {
            "device_id": device_id, "capture_id": None, "boot_id": None,
            "epoch": epoch, "usb_device": None,
        }
        self._closed = False
        self._remove_session()
        if self.connection_file is not None:
            atomic_json(self.connection_file, self._connection(False))

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _remove_session(self):
        if self.session_file is not None:
            self.session_file.unlink(missing_ok=True)

    def _connection(self, connected: bool) -> dict:
        return {
            "schema": "coldguard.leader.gateway_connection.v1",
            **self._last,
            "connected": connected,
            "updated_at": self._now(),
        }

    def _session(self, capture, connected: bool) -> dict:
        if self._captured_at is None:
            self._captured_at = self._now()
        return {
            "schema": "coldguard.leader.gateway_session.v1",
            "connected": connected,
            "device_id": capture.device_id,
            "capture_id": capture.capture_id,
            "boot_id": capture.boot_id,
            "epoch": capture.epoch,
            "usb_device": capture.usb_device,
            "authenticated": True,
            "captured_at": self._captured_at,
            "updated_at": self._now(),
        }

    def publish(self, bridge, *, now: float) -> None:
        capture = bridge.recovery_observation(now=now)
        self._last = {
            "device_id": capture.device_id,
            "capture_id": capture.capture_id,
            "boot_id": capture.boot_id,
            "epoch": capture.epoch,
            "usb_device": capture.usb_device,
        }
        if (
            self.session_file is not None
            and capture.connected is True
            and capture.auth_observed is True
            and capture.authenticated is True
            and capture.telemetry is not None
            and type(capture.boot_id) is str and capture.boot_id
            and type(capture.capture_id) is str and capture.capture_id
            and type(capture.epoch) is int and capture.epoch > 0
            and type(capture.usb_device) is str and capture.usb_device
        ):
            atomic_json(self.session_file, self._session(capture, True))
            self._session_written = True
        elif self.session_file is not None and self._session_written:
            self._remove_session()
            self._session_written = False
        if self.connection_file is not None:
            atomic_json(self.connection_file, self._connection(capture.connected is True))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.connection_file is not None:
                atomic_json(self.connection_file, self._connection(False))
            if self.session_file is not None:
                if self._session_written:
                    atomic_json(self.session_file, {**self._last_session, "connected": False})
                else:
                    self._remove_session()
        except OSError as exc:
            log.warning("gateway status close failed (%s)", type(exc).__name__)

    @property
    def _last_session(self) -> dict:
        return {
            "schema": "coldguard.leader.gateway_session.v1",
            "device_id": self._last["device_id"],
            "capture_id": self._last["capture_id"],
            "boot_id": self._last["boot_id"],
            "epoch": self._last["epoch"],
            "usb_device": self._last["usb_device"],
            "authenticated": True,
            "captured_at": self._captured_at,
            "updated_at": self._now(),
        }


def _poll_clear_owner(clear_owner, bridge) -> None:
    if getattr(clear_owner, "_gateway_bridge", None) is bridge:
        # FaultClearOwner checks the callback again immediately before CLEAR.
        # The bridge's public fence includes its own CLEAR bit, so give the
        # mailbox the pre-fence authority snapshot while the bit is held.
        host_pending = bridge.host_command_pending()
        original = clear_owner._host_command_pending
        clear_owner._host_command_pending = lambda: host_pending
        try:
            bridge.set_fault_clear_pending(True)
            if not host_pending:
                clear_owner.poll()
        finally:
            clear_owner._host_command_pending = original
            bridge.set_fault_clear_pending(False)
        return
    try:
        bridge.set_fault_clear_pending(True)
        if not bridge.host_command_pending():
            clear_owner.poll()
    finally:
        bridge.set_fault_clear_pending(False)


_RECOVERY_BOUNDARIES = (b"#CG BOOT", AUTH_PREFIX, b"#CG TEC")


def _framed_records(framer, chunk):
    """Yield a loss marker in stream order through the existing bounded framer."""
    *lines, tail = chunk.split(b"\n")
    for line in lines:
        frames = list(framer.feed(line + b"\n"))
        yield frames[0] if frames else None
    yield from framer.feed(tail)
    if framer.discard:
        yield None


def pump_leader(stream, publisher, *, topic, stop, bridge, poll_operator=None,
                on_recovery_observation=None, on_boot_transition=None,
                clear_owner=None, status=None, recovery=None):
    """The delivered Member C telemetry loop, hosted by this Leader
    entrypoint so CMDACK frames can take the opt-in bridge branch. Member
    semantics (framing, translation, provenance retention, discards) run
    through the member's own code paths, called unchanged.

    Leader addition: the member pump discards non-TELEM/CMDACK #CG frames
    (SAMPLE/PZEM/BOOT and other source records) because they carry their own
    contracts. Those same frames are the device's own hardware-health
    evidence (BME280 state/reason, PZEM Modbus discovery, boot provenance),
    so while the member contract stays untouched, this entrypoint mirrors
    each discarded frame verbatim to the device's .../leader-diag topic for
    out-of-band inspection on a Leader-owned runtime topic.
    """
    framer = SerialFramer()
    bridge.poll_operator = poll_operator
    diag_topic = topic.rsplit("/", 1)[0] + "/leader-diag"
    next_sync_at = 0.0
    while not stop.is_set():
        bridge.poll_control_state()
        if poll_operator is not None:
            poll_operator()
        publisher.poll()
        chunk = stream.read(512)
        if bridge.profile.continuous and stop.is_set():
            break
        read_at = monotonic()
        bridge.check_continuous_run(read_at)
        received_at = datetime.now(timezone.utc)
        for frame in _framed_records(framer, chunk):
            if frame is None:
                bridge.invalidate_recovery_observation(boundary_lost=True)
                continue
            is_telemetry = frame == b"#CG TELEM" or frame.startswith(b"#CG TELEM ")
            if clear_owner is not None and not is_telemetry:
                clear_owner.observe(frame)
            if frame and any(prefix.startswith(frame) for prefix in _RECOVERY_BOUNDARIES):
                bridge.invalidate_recovery_observation(boundary_lost=True)
            if poll_operator is not None:
                poll_operator()
            if AUTH_PREFIX in frame or b"token=" in frame:
                # A partial serial line may be joined to AUTH. Keep the
                # credential out of diagnostics and parser error messages.
                bridge.note_frame(frame)
                if status is not None:
                    status.publish(bridge, now=monotonic())
                continue
            if frame.startswith(DEVICE_ACK_PREFIX):
                try:
                    bridge.relay_ack(frame.decode("ascii"), observed_at=received_at)
                except UnicodeDecodeError as exc:
                    log.warning("uplink: non-ASCII device ACK discarded: %s", exc)
                    bridge.stats["acks_invalid"] += 1
                continue  # relayed by the opt-in bridge above; no telemetry contract
            if frame != b"#CG TELEM" and not frame.startswith(b"#CG TELEM "):
                result = bridge.note_frame(frame, observed_at=received_at)
                if result is not None:
                    publisher.publish(diag_topic, json.dumps(result, separators=(",", ":")))
                if frame.startswith(b"#CG "):
                    publisher.publish(diag_topic, frame.decode("ascii", "replace").rstrip("\n"))
                continue  # SAMPLE/PZEM/BOOT and other source records have their own contracts.
            try:
                payload = translate(
                    frame, topic=topic, gateway_received_at=received_at, replay=False,
                )
            except TelemetryError as exc:
                bridge.note_invalid_telemetry()
                log.warning("discarding invalid telemetry frame: %s", exc)
                continue
            bridge.note_telemetry(json.loads(payload), read_at=read_at)
            if clear_owner is not None:
                clear_owner.observe(frame)
            publisher.publish(topic, payload)
        pending = bytes(framer.pending)
        if pending and any(
            prefix.startswith(pending) or pending.startswith(prefix)
            for prefix in _RECOVERY_BOUNDARIES
        ):
            bridge.invalidate_recovery_observation()
        bridge.check_continuous_run(monotonic())
        if on_boot_transition is not None and not stop.is_set():
            on_boot_transition(bridge)
        if bridge.auto_sync and monotonic() >= next_sync_at:
            bridge.sync_tick()
            next_sync_at = monotonic() + SYNC_PERIOD_S
        if clear_owner is not None:
            _poll_clear_owner(clear_owner, bridge)
        if on_recovery_observation is not None and not stop.is_set():
            on_recovery_observation(bridge.recovery_observation(now=monotonic()))
        if recovery is not None and not stop.is_set():
            recovery.tick(bridge, stream, now=monotonic())
        if status is not None:
            status.publish(bridge, now=monotonic())


def run_live_downlink(open_serial, connect, *, topic, stop, make_bridge, console=None,
                      on_recovery_observation=None, on_boot_transition=None,
                      recovery=None, session_file=None, connection_file=None, epoch=1):
    """Own one serial session. Transport loss ends all authority and capture."""
    status = GatewayStatus(
        topic.split("/", 2)[1], epoch=epoch,
        session_file=session_file, connection_file=connection_file,
    )
    bridge = None
    owner = None
    try:
        if stop.is_set():
            return
        with connect() as publisher, open_serial() as stream:
            bridge = make_bridge(publisher, stream)
            try:
                clear_dir = os.environ.get("COLDGUARD_CLEAR_STATE_DIR")
                if clear_dir:
                    arm_file = (
                        os.environ.get("CG_ARM_INTENT_FILE")
                        or os.environ.get("COLDGUARD_ARM_INTENT_FILE")
                    )
                    if not arm_file:
                        raise ValueError("CLEAR requires CG_ARM_INTENT_FILE or COLDGUARD_ARM_INTENT_FILE")
                    owner = FaultClearOwner(
                        clear_dir,
                        write_line=bridge._write_line,
                        arm_file=arm_file,
                        host_command_pending=bridge.host_command_pending,
                        on_confirmed=lambda boot: bridge.confirm_fault_clear(
                            boot, lambda: _strict_arm_intent(arm_file),
                        ),
                    )
                    try:
                        owner._gateway_bridge = bridge
                    except (AttributeError, TypeError):
                        pass
                bridge.install()
                pump_leader(
                    stream, publisher, topic=topic, stop=stop, bridge=bridge,
                    poll_operator=console(bridge) if console else None,
                    on_recovery_observation=on_recovery_observation,
                    on_boot_transition=on_boot_transition,
                    clear_owner=owner, status=status, recovery=recovery,
                )
            except KeyboardInterrupt:
                bridge.abort_trial()
                raise
            finally:
                try:
                    if owner is not None:
                        owner.close()
                finally:
                    bridge.close()
    finally:
        status.close()


def run_downlink_sessions(open_serial, connect, *, topic, stop, make_bridge,
                          epoch=1, reconnect=False, retry_delay=2.0,
                          session_runner=None, **session_options):
    """Supervise captures without carrying authority across transport loss."""
    if type(epoch) is not int or epoch <= 0:
        raise ValueError("epoch must be a positive integer")
    runner = session_runner if session_runner is not None else run_live_downlink
    current_epoch = epoch
    while not stop.is_set():
        try:
            runner(
                open_serial, connect, topic=topic, stop=stop,
                make_bridge=lambda publisher, stream: make_bridge(
                    publisher, stream, current_epoch,
                ),
                epoch=current_epoch, **session_options,
            )
            return
        except RecoveryResetRequested:
            if not reconnect:
                raise
            # A recovery reset is a new capture in the same authority epoch.
        except OSError:
            if not reconnect:
                raise
            current_epoch += 1
        if stop.is_set():
            break
        delay = retry_delay if type(retry_delay) in (int, float) and isfinite(retry_delay) else 2.0
        stop.wait(min(2.0, max(0.0, delay)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--serial-port")
    inputs.add_argument("--replay-file", type=Path)
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--topic")
    parser.add_argument("--broker-host", default="localhost")
    parser.add_argument("--broker-port", type=int)
    parser.add_argument("--client-id")
    parser.add_argument("--tls", action="store_true")
    parser.add_argument("--ca-file")
    parser.add_argument("--enable-downlink", action="store_true",
                        help="install the device-directed command bridge "
                        "(downlink subscription + CMDACK relay). Required on "
                        "this Leader entrypoint; telemetry-only sessions are "
                        "served by the delivered scripts/serial_gateway.py.")
    parser.add_argument("--operator-console", action="store_true",
                        help="enable local trial confirmation on a foreground Windows console. "
                             "Starts in observe-only mode and captures BOOT/AUTH. "
                             "A trial needs a separate typed operator grant.")
    parser.add_argument("--trial-profile", choices=PROFILES_BY_NAME, default=DEFAULT_PROFILE.name)
    parser.add_argument("--reconcile-boots", action="store_true",
                        help="reconcile PostgreSQL using the gateway's live boot-transition proof")
    parser.add_argument("--expect-command-id",
                        help="with --enable-downlink: log ACK correlation "
                        "against this command id (correlation itself stays "
                        "the backend's fail-closed authority)")
    parser.add_argument("--device-envelope", action="store_true",
                        help="with --enable-downlink: deliver commands as "
                        "the device's reserved '#CG CMD <record>' canonical "
                        "envelope instead of the operator-console CMDTEST "
                        "form. Requires a device image whose boot record "
                        "advertises '#CG NETCMD status=READY' (the "
                        "Leader-owned cg_leader_ingress component); on an "
                        "image without it the delivered console refuses "
                        "envelopes as UNKNOWN_COMMAND.")
    parser.add_argument("--dashboard-ai", action="store_true",
                        help="enable the boot-bound supervised TEC1000 dashboard path")
    parser.add_argument("--supervisor-grant-file", type=Path,
                        default=os.environ.get("COLDGUARD_SUPERVISOR_GRANT_FILE"))
    parser.add_argument("--expected-usb-id",
                        help="exact VID:PID:serial/location identity required on every open")
    parser.add_argument("--epoch", type=int, default=1)
    parser.add_argument("--session-file", type=Path,
                        default=os.environ.get("COLDGUARD_SESSION_FILE"))
    parser.add_argument("--connection-file", type=Path,
                        default=os.environ.get("COLDGUARD_CONNECTION_FILE"))
    parser.add_argument("--auth-recovery", action="store_true",
                        help="allow one policy-gated AUTH recovery reset per epoch")
    parser.add_argument("--reconnect", action="store_true",
                        help="supervise serial sessions with a bounded reconnect delay")
    args = parser.parse_args(argv)
    canonical_topic = f"coldguard/{args.device_id}/telemetry"
    if not args.device_id.strip() or any(c in args.device_id for c in "/+#\0"):
        parser.error("invalid device ID")
    if args.topic and args.topic != canonical_topic:
        parser.error("--topic must be the configured device's canonical telemetry topic")
    if args.baud <= 0 or (args.broker_port is not None and not 1 <= args.broker_port <= 65535):
        parser.error("baud must be positive and broker port must be in 1..65535")
    if not args.enable_downlink:
        parser.error("--enable-downlink is required on the Leader entrypoint; "
                     "telemetry-only operation belongs to scripts/serial_gateway.py")
    if args.replay_file:
        parser.error("--enable-downlink requires a live serial port, not replay")
    if args.operator_console and not (args.device_envelope and os.name == "nt" and sys.stdin.isatty()):
        parser.error("--operator-console requires --device-envelope and a foreground Windows console")
    if args.trial_profile != DEFAULT_PROFILE.name and not (args.operator_console or args.dashboard_ai):
        parser.error("the continuous profile requires an attended console or explicit dashboard AI mode")
    if args.epoch <= 0:
        parser.error("--epoch must be a positive integer")
    if args.auth_recovery and not os.environ.get("COLDGUARD_CLEAR_STATE_DIR"):
        parser.error("--auth-recovery requires the gateway-owned CLEAR state directory")
    if args.dashboard_ai:
        if not _is_loopback_host(args.broker_host):
            parser.error("--dashboard-ai requires a loopback MQTT broker")
        if args.trial_profile != "TEC1000":
            parser.error("--dashboard-ai requires the TEC1000 profile")
        if not args.device_envelope:
            parser.error("--dashboard-ai requires --device-envelope")
        if args.operator_console:
            parser.error("--dashboard-ai cannot be combined with --operator-console")
        if args.supervisor_grant_file is None:
            parser.error("--dashboard-ai requires --supervisor-grant-file")
    username, password = os.environ.get("MQTT_USERNAME"), os.environ.get("MQTT_PASSWORD")
    tls = args.tls or args.ca_file is not None
    if password is not None and not username:
        parser.error("MQTT_PASSWORD requires MQTT_USERNAME")
    if not tls and not _is_loopback_host(args.broker_host):
        parser.error("non-loopback MQTT requires TLS")

    def connect():
        return Publisher(
            host=args.broker_host, port=args.broker_port or (8883 if tls else 1883),
            client_id=args.client_id or f"serial-{args.device_id}",
            username=username, password=password, tls=tls, ca=args.ca_file,
        ).session()

    binding = {"identity": None, "expected": args.expected_usb_id}

    def open_stream():
        stream, identity = open_bound_stream(
            open_serial_port, args.serial_port, args.baud, binding["expected"],
        )
        binding["identity"] = identity
        binding["expected"] = identity["usb_device"]
        return stream

    def supervisor_granted(boot_id):
        from integration.supervised_ai_controller import read_supervisor_grant

        grant, _ = read_supervisor_grant(
            args.supervisor_grant_file,
            device_id=args.device_id,
            expected_boot_id=boot_id,
        )
        return grant is not None

    arm_intent_file = (
        os.environ.get("CG_ARM_INTENT_FILE")
        or os.environ.get("COLDGUARD_ARM_INTENT_FILE")
    )
    recovery = GatewayRecovery(pulse_reset_lines, clock=monotonic) if args.auth_recovery else None

    engine = reconcile_boot = None
    if args.reconcile_boots:
        if not args.device_envelope or not os.environ.get("DATABASE_URL"):
            parser.error("--reconcile-boots requires --device-envelope and DATABASE_URL")
        from sqlalchemy import create_engine
        from sqlalchemy.exc import SQLAlchemyError
        from scripts.watch_gateway_session import promote_twin

        engine = create_engine(
            os.environ["DATABASE_URL"],
            connect_args={"connect_timeout": 2, "options": "-c statement_timeout=1500 -c lock_timeout=1000"},
            hide_parameters=True,
        )

        def reconcile_boot(bridge):
            if not bridge.has_boot_transition():
                return
            try:
                result = promote_twin(engine, bridge.device_id, bridge.boot_transition_authority)
            except SQLAlchemyError as exc:
                log.warning("Twin reconciliation database error: %s", type(exc).__name__)
                return
            if result["verdict"] in {"PROMOTED", "ALREADY_CURRENT"}:
                bridge.retire_boot_authority()
            log.info("Twin reconciliation: %s", result["verdict"])

    logging.basicConfig(level=logging.INFO)
    stop = Event()
    try:
        run_downlink_sessions(
            open_stream, connect,
            topic=canonical_topic, stop=stop,
            console=operator_console if args.operator_console else None,
            on_boot_transition=reconcile_boot,
            reconnect=args.reconnect,
            recovery=recovery,
            session_file=args.session_file,
            connection_file=args.connection_file,
            make_bridge=lambda publisher, stream, epoch: DownlinkBridge(
                args.device_id,
                write_line=CommandSerialWriter(stream),
                publisher=publisher,
                expect_command_id=args.expect_command_id,
                device_envelope=args.device_envelope,
                profile=resolve_name(args.trial_profile),
                dashboard_ai=args.dashboard_ai,
                usb_identity=binding["identity"],
                epoch=epoch,
                arm_intent_file=arm_intent_file,
                supervisor_grant_validator=supervisor_granted if args.dashboard_ai else None,
            ),
        )
    except KeyboardInterrupt:
        return 0
    except RecoveryResetRequested:
        return 0
    except OSError as exc:
        log.error("gateway stopped: %s", exc)
        return 1
    finally:
        if engine is not None:
            engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
