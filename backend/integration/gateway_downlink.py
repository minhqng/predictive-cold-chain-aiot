"""Translate authenticated MQTT commands into the device console protocol.

The bridge shares the gateway's MQTT and serial sessions. It correlates
device responses to canonical acknowledgements using the command identity
and the current boot. Firmware and gateway admission rules still govern
commands sent over the serial link.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from threading import Event, Lock, get_ident
from time import monotonic
from uuid import UUID, uuid4

import paho.mqtt.client as mqtt

from integration.supervised_profile import DEFAULT_PROFILE, SupervisedProfile, expected_limits
from scripts.serial_gateway import NETWORK_TIMEOUT, PublishError

log = logging.getLogger(__name__)

DEVICE_ACK_PREFIX = b"#CG CMDACK"
AUTH_PREFIX = b"#CG AUTH"
NETCMD_PREFIX = b"#CG NETCMD"
BOOT_ID_RE = re.compile(r"[0-9a-f]{8}")
LEADER_CONFIG_PREFIX = b"#CG LEADER_CONFIG "
LEADER_LIMIT_PREFIX = b"#CG LEADER_LIMIT "
AI_DEMO_CONTROLLER = "AI_DEMO"
AI_DEMO_REASON_PREFIX = "AI_DEMO_"
AI_DEMO_STOP_REASON = "AI_DEMO_STOP"
AI_LEASE_MS = 3000
AI_SEQ_RE = re.compile(r"AISEQ:([1-9][0-9]{0,19})\Z")
SUPERVISED_DUTY_PERMILLE = DEFAULT_PROFILE.duty_permille
SUPERVISED_RUN_SECONDS = DEFAULT_PROFILE.run_seconds
TEC_TRIAL_REASON_PREFIX = DEFAULT_PROFILE.reason_prefix
TEC_TRIAL_STOP_REASON = DEFAULT_PROFILE.stop_reason
TELEMETRY_MAX_AGE_S = 3  # Three periods of the device's 1 Hz telemetry.
TRIAL_GRANT_SECONDS = 60  # Time for the operator to submit the one trial command.
# The device's operator-console grammar (firmware/main/cg_tec_command.c):
# CMDTEST <label> <ON|OFF> <duty 0..1000>. The label must fit the device's
# own token form: [A-Za-z0-9_-]{1,32} (cg_tec_command.c label_is_valid and
# CG_TEC_CMD_ARG_MAX=33). A canonical id that cannot be represented in that
# form is refused, never silently mangled.
DEVICE_LABEL_RE = re.compile(r"\A[A-Za-z0-9_-]{1,32}\Z")
# Period between re-anchoring records while a session lives. The device
# drops its anchor (fail-closed) after CG_LEADER_SYNC_STALE_MS without one.
SYNC_PERIOD_S = float(os.environ.get("COLDGUARD_SYNC_PERIOD_S", "10"))


def _record_fields(frame: bytes) -> dict[str, str]:
    fields = {}
    for word in frame.decode("ascii", "replace").split()[2:]:
        key, sep, value = word.partition("=")
        if not sep or key in fields:
            return {}
        fields[key] = value
    return fields


def _complete_auth(fields: dict[str, str]) -> bool:
    ttl = fields.get("ttl_ms", "")
    return (
        fields.keys() == {"token", "ttl_ms", "clear_requires_token"}
        and BOOT_ID_RE.fullmatch(fields["token"]) is not None
        and re.fullmatch(r"[1-9][0-9]{0,9}", ttl) is not None
        and int(ttl) <= 2_147_483_647
        and fields["clear_requires_token"] == "1"
    )


@dataclass
class _PendingRun:
    command_id: str
    boot_id: str
    expires_at: datetime
    deadline: float
    accepted_uptime_ms: int | None = None
    ack_observed_at: datetime | None = None
    arm_confirmed: bool = False
    start_after_uptime_ms: int | None = None


@dataclass(frozen=True)
class _TrialGrant:
    command_id: str
    boot_id: str
    granted_at: datetime
    deadline: float


@dataclass
class _AISession:
    command_id: str
    run_id: str
    boot_id: str
    profile: SupervisedProfile
    seq: int
    duty: int
    desired_cooling: str
    # Only actual TEC results consume these, in arrival order. A serial write
    # is never evidence that the controller accepted a lease.
    pending_results: deque[dict] = field(default_factory=deque)
    # Every admitted write owns authority until its actual result or STOP.
    # A later lease must not hide an earlier refused START/lease.
    active_commands: deque[dict] = field(default_factory=deque)
    last_result_uptime_ms: int = -1


@dataclass(frozen=True)
class RecoveryTelemetry:
    # This is host receipt time, which cannot bound device-side or serial buffering.
    observed_at: float
    tec_state: str | None
    pwm_duty: int
    fault_code: str | None


@dataclass(frozen=True)
class RecoveryCapture:
    """Observed facts from one live gateway capture, with unknown authority explicit."""

    device_id: str
    capture_id: str
    boot_id: str | None
    connected: bool
    telemetry: RecoveryTelemetry | None
    auth_observed: bool | None
    armed: bool | None
    host_command_pending: bool
    # The delivered transport provides none of these authorities. The Leader
    # adapter can populate identity/epoch from its serial owner and distinguishes
    # observed absence from a still-open BOOT AUTH window.
    usb_device: str | None = None
    epoch: int | None = 0
    authenticated: bool | None = None
    fault_clear_pending: bool | None = False


def device_command_topic(device_id: str) -> str:
    return f"coldguard/{device_id}/command"


def device_command_ack_topic(device_id: str) -> str:
    return f"coldguard/{device_id}/command_ack"


def _member_translations():
    """Member C's committed ack translation and command contract, imported
    lazily so importing the adapter without them stays independent of the
    full contracts stack."""
    from coldguard_backend.ack_translation import (  # noqa: F401  (error vocabulary)
        AckTranslationError, device_ack_to_backend,
    )
    from coldguard_backend.contracts import Command
    from pydantic import ValidationError

    return device_ack_to_backend, Command, (AckTranslationError, ValidationError)


def _member_command_translation():
    """Member C's committed canonical-record renderer + its error type."""
    from coldguard_backend.command_translation import (
        CommandTranslationError, translate_command_to_device_serial,
    )

    return translate_command_to_device_serial, CommandTranslationError


def subscribe_confirmed(publisher, topic, *, supervised=False):
    """Subscribe on the delivered member ``Publisher``'s paho client and wait
    for the broker's SUBACK via the member poll loop. No member code is
    modified: the paho subscribe callback is attached from here."""
    client = publisher.client
    outcome = []

    def _on_subscribe(client_, userdata, mid, reason_codes, properties):
        outcome.append((mid, reason_codes))

    client.on_subscribe = _on_subscribe
    if supervised:
        options = mqtt.SubscribeOptions(qos=1, retainAsPublished=True, retainHandling=2)
        result = client.subscribe(topic, options=options)
    else:
        result = client.subscribe(topic, qos=1)
    if result[0] != mqtt.MQTT_ERR_SUCCESS:
        raise PublishError(f"MQTT subscribe failed: {result[0]}")
    deadline = monotonic() + NETWORK_TIMEOUT
    while not (outcome and outcome[0][0] == result[1]):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise PublishError("timed out waiting for broker subscribe acknowledgement")
        publisher.poll(min(0.2, remaining))
    codes = outcome[0][1]
    codes = codes if isinstance(codes, list) else [codes]
    refused = [code for code in codes if code.is_failure]
    if refused:
        raise PublishError(f"MQTT subscribe refused: {refused[0]}")


class CommandSerialWriter:
    """Thread-safe console-line writer sharing the pump's stream handle.

    The foreground pump owns the port. Serial writes are serialized.
    """

    def __init__(self, stream):
        self._stream = stream
        self._lock = Lock()

    def __call__(self, line: str) -> None:
        if not line.isascii() or not line.isprintable():
            raise ValueError("console line must be printable ASCII")
        data = line.encode("ascii") + b"\r\n"
        with self._lock:
            if self._stream.write(data) != len(data):
                raise OSError("incomplete console write")


class DownlinkBridge:
    """Opt-in device-directed integration bridge (Leader adapter).

    Downlink: a canonical Member C Command envelope published on
    ``coldguard/<device>/command`` is rendered in the device's own
    operator-console grammar (CMDTEST line) and written to the shared
    console stream. Uplink: the device's real ``#CG CMDACK`` records are
    translated by Member C's committed ack translation and published on
    ``coldguard/<device>/command_ack``.

    Deliberate limits:
    - The device stamps such records SOURCE_LOCAL_CONSOLE and refuses
      anything but its canonical NETWORK source (SAFETY_BLOCKED /
      SOURCE_NOT_CANONICAL). This bridge does not and must not bypass that
      provenance firewall: console bytes are not authenticated network input.
    - The backend's own Command model and the device's own validator remain
      the only admission authorities over the forwarded bytes.
    """

    def __init__(self, device_id: str, *, write_line, publisher,
                 expect_command_id=None,
                 max_future_skew_s=300.0, device_envelope=False,
                 require_verified_clock=True, auto_sync=True,
                 profile: SupervisedProfile = DEFAULT_PROFILE,
                 dashboard_ai=False, usb_identity=None, epoch=0,
                 arm_intent_file=None, supervisor_grant_validator=None):
        self.device_id = device_id
        self._owner_thread = get_ident()
        self.profile = profile
        self._profile_proof: dict | None = None
        self._continuous_at: float | None = None
        # Continuous supervised AI is an explicit dashboard mode, independent
        # of the attended one-shot TEC trial grant.
        self.dashboard_ai = dashboard_ai is True
        self._usb_device = (usb_identity.get("usb_device")
                            if isinstance(usb_identity, dict) else usb_identity)
        if not isinstance(self._usb_device, str) or not self._usb_device.strip():
            self._usb_device = None
        self.epoch = epoch if type(epoch) is int and epoch >= 0 else 0
        self._arm_intent_file = Path(arm_intent_file) if arm_intent_file is not None else None
        self._supervisor_grant_validator = supervisor_grant_validator
        self._write_line = write_line
        self._publisher = publisher
        self.expect_command_id = expect_command_id
        self.max_future_skew_s = max_future_skew_s
        # Envelope mode renders Member C's delivered flat record (the exact
        # field set the device's reserved "#CG CMD " entrypoint validates)
        # instead of the operator-console CMDTEST form. It requires the
        # device-side Leader ingress (the boot record advertises
        # "#CG NETCMD status=READY"); envelopes sent to an image without it
        # are refused by the delivered console as UNKNOWN_COMMAND, so this
        # flag is an operator-gated opt-in, never a default.
        self.device_envelope = device_envelope
        # Host→device time anchor: engaged only with the capture of a live
        # capability challenge and only while THIS host's clock verifies
        # against a trusted network source. The PC system clock is the UTC
        # authority on whatever machine runs the stack; an offline or
        # unverifiable clock never anchors device time, and the device then
        # simply stays in its delivered fail-closed EPOCH_UNSYNCHRONIZED
        # state. Any local timezone with a correct UTC is equivalent.
        self.require_verified_clock = require_verified_clock
        # The serial pump owns periodic re-anchoring and operator grants.
        self.auto_sync = auto_sync
        self.stats = {
            "commands_forwarded": 0, "commands_refused": 0,
            "commands_expired": 0, "commands_future_skew": 0,
            "acks_relayed": 0, "acks_invalid": 0, "acks_mismatched": 0,
            "sync_records_sent": 0, "sync_refused_clock": 0,
            "ai_acks_relayed": 0, "ai_acks_invalid": 0,
        }
        self._observed_boot_id: str | None = None
        self._challenge: str | None = None
        self._sync_request: tuple[str, int, float] | None = None
        self._last_sync_host_ms = 0
        self._verified_boot: str | None = None
        self._verified_predecessor: str | None = None
        self._boot_lease_window: tuple[float, float, int, int] | None = None
        self._clock_verdict: dict | None = None
        self._clock_checked_at: float | None = None
        self._sync_stop = Event()
        self._sync_lock = Lock()
        # AUTH has no boot field. Only accept it between a BOOT record and
        # that boot's first telemetry, on this session's serial stream.
        self._boot_banner_id: str | None = None
        self._boot_authorization: tuple[str, str] | None = None
        self._safe_telemetry_at: float | None = None
        self._live_telemetry_at: float | None = None
        self._live_door_closed = False
        self._live_thermal_valid = False
        self._live_electrical_valid = False
        self._recovery_telemetry: RecoveryTelemetry | None = None
        self._recovery_boot: tuple[str, int] | None = None
        self._recovery_boot_valid = False
        self._recovery_order = (0, -1)
        self._recovery_auth_pending = False
        self._recovery_auth_seen = False
        self._telemetry_seq = 0
        self._telemetry_uptime_ms = -1
        self._pending_run: _PendingRun | None = None
        self._start_result_run: _PendingRun | None = None
        self._session_id = str(uuid4())
        self._grant: _TrialGrant | None = None
        self._trial_command_id: str | None = None
        self._trial_boot_id: str | None = None
        self._arm_sent = False
        self._ai_session: _AISession | None = None
        self._last_ai_run_id: str | None = None
        self._clear_rejected_runs: set[str] = set()
        self._clear_operator_armed = None
        self._fault_clear_pending = False
        self._stop_owed = False
        self._pending_ai_stop: dict | None = None
        self._fresh_arm_required = False
        self._fresh_arm_disarmed = False
        self.poll_operator = None

    def close(self) -> None:
        """Stops the sync loop. Any live AI/trial authority is fenced locally
        before the serial stream is released; STOP itself is best effort."""
        if not self._sync_stop.is_set():
            try:
                self.abort_trial()
            except OSError:
                log.error("downlink: STOP write failed during shutdown")
            if self._stop_owed:
                try:
                    self._write_line("STOP")
                    self._stop_owed = False
                except OSError:
                    log.error("downlink: retained STOP obligation could not be completed")
        with self._sync_lock:
            self._sync_stop.set()
            self._challenge = None
        self._continuous_at = None
        self._clear_boot_authority()
        self._boot_authorization = None
        self._grant = None
        self._boot_banner_id = None
        self._start_result_run = None
        self._pending_ai_stop = None
        self._profile_proof = None
        self.invalidate_telemetry()

    def host_command_pending(self) -> bool:
        """Sole-owner fence for CLEAR: unknown or residual authority is busy."""
        if self._sync_stop.is_set():
            return False
        return bool(self._grant or self._pending_run or self._start_result_run
                    or self._arm_sent or self._ai_session or self._fault_clear_pending
                    or self._stop_owed or self._pending_ai_stop)

    def set_fault_clear_pending(self, pending: bool) -> None:
        """Fence CLEAR's serial write boundary against new host actuation."""
        self._fault_clear_pending = pending is True

    def _write_best_effort_stop(self) -> None:
        if not self._sync_stop.is_set():
            try:
                self._write_line("STOP")
                self._stop_owed = False
            except Exception:  # noqa: BLE001 - fencing must survive transport loss
                self._stop_owed = True
                log.error("downlink: local STOP write failed")

    def _queue_ai_stop(self, command_id: str, run_id: str, reason: str) -> None:
        self._pending_ai_stop = {
            "command_id": command_id, "run_id": run_id, "boot_id": self._observed_boot_id,
            "reason": reason, "after_uptime_ms": self._telemetry_uptime_ms,
        }
        self._fresh_arm_required = True
        self._fresh_arm_disarmed = False

    def _stop_ai_session(self, reason: str) -> None:
        if self._ai_session is None:
            return
        self._write_best_effort_stop()
        self._ai_session = None
        self._continuous_at = None
        log.info("downlink: AI_DEMO stopped (%s)", reason)

    def confirm_fault_clear(self, boot_id, operator_armed) -> None:
        """Reject the old AI run and require a fresh explicit ARM edge.

        CLEAR never re-arms or starts cooling. The caller supplies the strict
        operator ARM predicate; a truthy non-boolean value is unknown.
        """
        if boot_id != self._observed_boot_id:
            return
        old_run = self._ai_session.run_id if self._ai_session is not None else self._last_ai_run_id
        if old_run:
            self._clear_rejected_runs.add(old_run)
        self._stop_ai_session("fault CLEAR")
        self._continuous_at = None
        self._grant = None
        self._pending_run = None
        self._start_result_run = None
        self._arm_sent = False
        self._clear_operator_armed = None
        self._fresh_arm_required = True
        self._fresh_arm_disarmed = False

    def invalidate_telemetry(self) -> None:
        self._safe_telemetry_at = None
        self._live_telemetry_at = None
        self._live_door_closed = False
        self._live_thermal_valid = False
        self._live_electrical_valid = False
        if self._continuous_at is not None:
            self.abort_trial()
        self.invalidate_recovery_observation()
        self._grant = None
        self._pending_run = None

    def invalidate_recovery_observation(self, *, boundary_lost: bool = False) -> None:
        self._recovery_telemetry = None
        if boundary_lost:
            self._clear_boot_authority()
            if self._ai_session is not None:
                self._stop_ai_session("recovery boundary lost")
            if self.profile.continuous:
                self.abort_trial()
                self._profile_proof = None
            self._recovery_boot_valid = False
            self._recovery_auth_pending = self._recovery_auth_seen = False

    def note_invalid_telemetry(self) -> None:
        self._recovery_auth_pending = False
        self.invalidate_telemetry()

    def _note_boot(self, boot: str) -> None:
        if self._ai_session is not None and boot != self._observed_boot_id:
            self._stop_ai_session("boot changed")
        if self._continuous_at is not None and boot != self._observed_boot_id:
            self.abort_trial()
        with self._sync_lock:
            previous = self._observed_boot_id
            if boot == previous:
                return
            self._observed_boot_id = boot
            if previous is not None:
                self._challenge = None
                self._profile_proof = None
                self._continuous_at = None
        self._boot_banner_id = None
        self._boot_authorization = None
        self._grant = None
        self._ai_session = None
        self._start_result_run = None
        self._telemetry_seq = 0
        self._telemetry_uptime_ms = -1
        self.invalidate_telemetry()

    def note_telemetry(self, payload: dict, *, read_at: float) -> None:
        self._recovery_auth_pending = False
        boot = payload["boot_id"]
        self._note_boot(boot)
        self._boot_banner_id = None
        seq, uptime = payload["seq"], payload["uptime_ms"]
        if seq <= self._telemetry_seq or uptime <= self._telemetry_uptime_ms:
            self.invalidate_telemetry()
            return
        self._telemetry_seq, self._telemetry_uptime_ms = seq, uptime
        # AI cooling telemetry is live evidence too; only the one-shot TEC START
        # gate additionally requires measured OFF. Door/input freshness is
        # retained independently so a later positive lease cannot reuse an old
        # CLOSED sample.
        door_closed = payload["door"]["state"] == "CLOSED"
        thermal_valid = payload["quality"]["thermal"] == "VALID"
        electrical_valid = payload["quality"]["electrical"] == "VALID"
        self._live_telemetry_at = read_at
        self._live_door_closed = door_closed
        self._live_thermal_valid = thermal_valid
        self._live_electrical_valid = electrical_valid
        fields = {}
        framed_safe = False
        if self.profile.continuous:
            source = payload.get("serial_source") or {}
            raw = source.get("frame", "")
            fields = (_record_fields(raw.encode("ascii"))
                      if isinstance(raw, str) and raw.isascii() else {})
            # Bound every input to this capture's live recovery boot/count. A
            # stale predecessor frame cannot authorize START or renew a lease.
            framed_safe = (fields.get("fault_code") == "0x00000000"
                           and self._recovery_boot is not None
                           and fields.get("boot_count") == str(self._recovery_boot[1])
                           and fields.get("boot_id") == boot
                           and self._profile_proof_matches(self.profile))
            if framed_safe:
                # Retain independently fresh AI CLOSED/input evidence even
                # while cooling. The timed START's measured-OFF gate below is
                # recomputed separately and cannot consume this value.
                self._safe_telemetry_at = (read_at if door_closed and thermal_valid
                                           and electrical_valid else None)
            if self._continuous_at is not None and framed_safe:
                self._continuous_at = read_at
        trial_safe = bool(door_closed and thermal_valid and electrical_valid
                          and payload["actuation"] == {"cooling": "OFF", "duty": 0.0}
                          and (not self.profile.continuous or framed_safe))
        self._safe_telemetry_at = read_at if trial_safe else None
        if trial_safe:
            self._safe_telemetry_at = read_at
            run = self._live_pending_run()
            if (run and run.arm_confirmed
                    and 0 < uptime - run.accepted_uptime_ms < NETWORK_TIMEOUT * 1000):
                self._pending_run = None
                self._grant = None  # Consumed before the sole START write.
                if self.profile.continuous:
                    self._continuous_at = read_at
                self._write_line(f"START {self.profile.start_seconds}")
                run.start_after_uptime_ms = uptime
                self._start_result_run = run
                log.info("downlink: console START requested for %s", run.command_id)
        elif self._ai_session is None:
            self.invalidate_telemetry()
        self._note_recovery_telemetry(payload, read_at)
        self._stop_ai_on_fault(payload, fields if self.profile.continuous else {})

    def _stop_ai_on_fault(self, payload: dict, fields: dict[str, str]) -> None:
        """A live serial fault/STOP observation fences AI immediately."""
        if self._ai_session is None:
            return
        state = fields.get("tec_state")
        fault = fields.get("fault_code")
        fenced = (payload.get("tec_state") == "FAULT_LATCH"
                  or state == "FAULT_LATCH"
                  or (isinstance(fault, str) and re.fullmatch(r"0x[0-9A-Fa-f]{8}", fault)
                      and int(fault, 16) != 0))
        if fenced:
            self._stop_ai_session("fault/stop telemetry")

    def _note_recovery_telemetry(self, payload: dict, read_at: float) -> None:
        self._recovery_telemetry = None
        if (self._sync_stop.is_set() or not self._recovery_boot_valid
                or self._recovery_boot is None
                or payload.get("device_id") != self.device_id
                or payload.get("replay") is not False
                or payload.get("synthetic", False) is not False):
            return
        boot, boot_count = self._recovery_boot
        source = payload.get("serial_source")
        raw = source.get("frame") if isinstance(source, dict) else None
        if not isinstance(raw, str) or not raw.isascii() or not raw.startswith("#CG TELEM "):
            return
        fields = _record_fields(raw.encode("ascii"))
        seq, uptime = payload["seq"], payload["uptime_ms"]
        raw_boot = fields.get("boot_id", "")
        raw_count = fields.get("boot_count", "")
        if (raw_boot != payload.get("boot_id") or fields.get("device_id") != self.device_id
                or fields.get("seq") != str(seq) or fields.get("uptime_ms") != str(uptime)):
            return
        if raw_boot != boot or raw_count != str(boot_count):
            if (BOOT_ID_RE.fullmatch(raw_boot) and re.fullmatch(r"[1-9][0-9]{0,9}", raw_count)
                    and boot_count <= int(raw_count) <= 0xFFFFFFFF):
                # A plausible successor or contradictory same-count boot cannot
                # grant authority, but it does make the existing anchor suspect.
                self.invalidate_recovery_observation(boundary_lost=True)
            return
        prior_seq, prior_uptime = self._recovery_order
        if seq <= prior_seq or uptime <= prior_uptime:
            return
        self._recovery_order = (seq, uptime)
        duty_text = fields.get("pwm_duty", "")
        if not re.fullmatch(r"[0-9]{1,4}", duty_text):
            return
        duty = int(duty_text)
        actuation = payload["actuation"]
        if duty > 1000 or actuation["duty"] != duty / 1000 or actuation["cooling"] != fields.get("cooling_applied"):
            return
        state = fields.get("tec_state")
        if state not in ("OFF", "ARMED", "COOLING", "COOLDOWN", "FAULT_LATCH"):
            state = None
        if state in ("OFF", "ARMED", "COOLDOWN") and (duty != 0 or actuation["cooling"] != "OFF"):
            return
        fault = fields.get("fault_code", "")
        self._recovery_telemetry = RecoveryTelemetry(
            read_at, state, duty, fault if re.fullmatch(r"0x[0-9A-Fa-f]{8}", fault) else None,
        )

    def recovery_observation(self, *, now: float) -> RecoveryCapture:
        """Read on the foreground pump that owns record and callback processing."""
        connected = not self._sync_stop.is_set()
        sample = self._recovery_telemetry
        if (not connected or sample is None or not isfinite(now)
                or not 0 <= now - sample.observed_at <= 6.0):
            sample = None
        boot = self._recovery_boot[0] if sample is not None and self._recovery_boot else None
        authenticated = None
        if sample is not None:
            authenticated = (self._recovery_auth_seen is True
                             and self._boot_authorization is not None
                             and self._boot_authorization[0] == boot
                             and not self._recovery_auth_pending)
        armed = None
        if sample is not None:
            if sample.tec_state == "ARMED":
                armed = True
            elif sample.tec_state in ("OFF", "COOLDOWN", "FAULT_LATCH") and sample.pwm_duty == 0:
                armed = False
        return RecoveryCapture(
            self.device_id, self._session_id, boot, connected, sample,
            True if sample is not None and self._recovery_auth_seen else None,
            armed,
            connected and self.host_command_pending(),
            usb_device=self._usb_device, epoch=self.epoch,
            authenticated=authenticated,
            fault_clear_pending=self._fault_clear_pending,
        )

    # -- device-stream observation -------------------------------------------

    def _note_recovery_boot(self, fields: dict[str, str]) -> None:
        self._sync_request = self._boot_lease_window = None
        self._recovery_boot_valid = False
        self._recovery_auth_pending = self._recovery_auth_seen = False
        boot = fields.get("boot_id", "")
        count = fields.get("boot_count", "")
        if (fields.get("event") != "IDENTITY" or fields.get("device_id") != self.device_id
                or not BOOT_ID_RE.fullmatch(boot) or not re.fullmatch(r"[1-9][0-9]{0,9}", count)):
            return
        number = int(count)
        if number > 0xFFFFFFFF:
            return
        # The firmware counter, not the opaque boot ID or arrival time, orders
        # completed identity boundaries within this capture.
        if self._recovery_boot is not None:
            older_boot, older_count = self._recovery_boot
            if number <= older_count or boot == older_boot:
                return
        self._recovery_boot = (boot, number)
        self._recovery_boot_valid = self._recovery_auth_pending = True
        self._recovery_order = (0, -1)

    def note_frame(self, frame: bytes, *, observed_at: datetime | None = None) -> dict | None:
        """Absorbs one device stream frame (TELEM in particular) to track
        the live boot identity, and the NETCMD capability line to capture
        this boot's time-anchor challenge."""

        # The gateway routes credential-bearing lines here before translation.
        if frame == b"#CG TELEM" or frame.startswith(b"#CG TELEM "):
            self._recovery_auth_pending = False
        if frame.startswith((b"#CG BOOT", AUTH_PREFIX, b"#CG TEC")) or b"token=" in frame:
            self.invalidate_recovery_observation()
        if self._sync_stop.is_set():
            return
        if frame.startswith(NETCMD_PREFIX + b" event=SYNC "):
            self._note_sync_result(frame)
            return
        if frame.startswith(NETCMD_PREFIX) and b"status=READY" in frame:
            for token in frame.decode("ascii", "replace").split():
                if token.startswith("challenge="):
                    with self._sync_lock:
                        self._challenge = token.split("=", 1)[1]
                    break
            return
        if frame.startswith(b"#CG BOOT"):
            fields = _record_fields(frame) if frame.startswith(b"#CG BOOT ") else {}
            self._note_recovery_boot(fields if all(32 <= byte <= 126 for byte in frame) else {})
            if not frame.startswith(b"#CG BOOT "):
                return None
            boot = fields.get("boot_id", "")
            self._boot_banner_id = None
            if BOOT_ID_RE.fullmatch(boot):
                self._note_boot(boot)
                if (self._telemetry_seq == 0 and fields.get("event") == "IDENTITY"
                        and fields.get("device_id") == self.device_id):
                    self._boot_banner_id = boot
        elif frame.startswith((LEADER_CONFIG_PREFIX, LEADER_LIMIT_PREFIX)):
            self._note_profile_evidence(frame)
        elif frame.startswith(AUTH_PREFIX):
            fields = _record_fields(frame) if frame.startswith(AUTH_PREFIX + b" ") else {}
            complete = all(32 <= byte <= 126 for byte in frame) and _complete_auth(fields)
            self._recovery_auth_seen = self._recovery_auth_pending and complete
            self._recovery_auth_pending = False
            boot = self._boot_banner_id
            self._boot_banner_id = None
            if boot and self._boot_authorization is None and complete:
                self._boot_authorization = (boot, fields["token"])
                log.info("downlink: AUTH_CAPTURED for boot %s", boot)
        elif frame.startswith(b"#CG TEC "):
            return self._note_console_result(_record_fields(frame), observed_at)
        return None

    def _note_profile_evidence(self, frame: bytes) -> None:
        """Collect the running controller's immutable, boot-bound limits."""
        if not all(32 <= byte <= 126 for byte in frame):
            return
        fields = _record_fields(frame)
        boot = fields.get("boot_id")
        if (not self._recovery_boot_valid or self._recovery_boot is None
                or boot != self._recovery_boot[0] or boot != self._observed_boot_id):
            return
        proof = self._profile_proof
        if frame.startswith(LEADER_CONFIG_PREFIX):
            if proof is None:
                self._profile_proof = {"boot_id": boot, "config": fields, "limits": {}}
            elif proof["config"] != fields:
                proof["invalid"] = True
            return
        match = re.fullmatch(r"([1-6])/6", fields.get("index", ""))
        if proof is None or match is None:
            return  # Summary lines do not supply any limit.
        index = int(match.group(1))
        entry = {key: fields.get(key) for key in ("name", "state", "value", "unit")}
        previous = proof["limits"].setdefault(index, entry)
        if previous != entry:
            proof["invalid"] = True

    def _profile_proof_matches(self, profile: SupervisedProfile) -> bool:
        proof = self._profile_proof
        if (proof is None or proof.get("invalid") or not self._recovery_boot_valid
                or proof["boot_id"] != self._observed_boot_id):
            return False
        config = proof["config"]
        if config.get("requested_duty_permille") != str(profile.duty_permille):
            return False
        if any(config.get(key) != "1" for key in (
                "compiled_supervised_limits", "compiled_leader_hw",
                "compiled_output_stage", "compiled_hw_gates",
                "compiled_actuator_enable")):
            return False
        # The real profile must report that the running controller does not
        # require a cold probe; a normal build keeps the probe required.
        if config.get("cold_probe_required") != "0":
            return False
        # The boot must also prove the mode this grant is about to request:
        # TEC1000 needs the firmware continuous policy, TEC200 must not have it.
        if config.get("continuous_allowed") != ("1" if profile.continuous else "0"):
            return False
        limits = proof["limits"]
        if set(limits) != {1, 2, 3, 4, 5, 6}:
            return False
        for index, (name, unit, value) in enumerate(expected_limits(profile), start=1):
            entry = limits[index]
            if (entry.get("name"), entry.get("unit"), entry.get("state")) != (
                    name, unit, "RESOLVED"):
                return False
            try:
                actual = float(entry.get("value"))
                if not isfinite(actual) or abs(actual - value) > 1e-6:
                    return False
            except (TypeError, ValueError):
                return False
        return True

    def check_continuous_run(self, now: float) -> None:
        if self._continuous_at is not None and (
                now - self._continuous_at >= TELEMETRY_MAX_AGE_S
                or not self._profile_proof_matches(self.profile)):
            self.abort_trial()

    # -- host→device time anchor ---------------------------------------------

    def _verify_clock_once(self) -> bool:
        from integration.host_clock import recheck_interval_s, verify_host_clock

        verdict = self._clock_verdict
        fresh = (self._clock_checked_at is not None
                 and monotonic() - self._clock_checked_at < recheck_interval_s())
        if fresh:
            return verdict is not None and verdict["verdict"] == "VERIFIED"
        verdict = verify_host_clock()
        self._clock_verdict = verdict
        self._clock_checked_at = monotonic()
        if verdict["verdict"] != "VERIFIED":
            log.warning("clock: host time %s - %s; device time anchoring "
                        "stays disabled (fail-closed on the device)",
                        verdict["verdict"],
                        verdict.get("reasons") or
                        f"skew {verdict.get('skew_s')}s vs {verdict.get('source')}")
            return False
        log.info("clock: host UTC verified against %s (skew %.3fs)",
                 verdict["source"], verdict["skew_s"])
        return True

    def _clear_boot_authority(self) -> None:
        self._sync_request = self._boot_lease_window = None
        self._verified_boot = self._verified_predecessor = None

    def _note_sync_result(self, frame: bytes) -> None:
        if self._sync_request is None:
            return
        if not all(32 <= byte <= 126 for byte in frame):
            return
        fields = _record_fields(frame)
        boot, host_ms, sent_at = self._sync_request
        if fields.get("result") != "ACCEPTED" or fields.get("host") != str(host_ms):
            return
        self._sync_request = None
        now = monotonic()
        uptime = fields.get("anchor_uptime", "")
        if (not 0 <= now - sent_at < TELEMETRY_MAX_AGE_S
                or not re.fullmatch(r"[0-9]{1,20}", uptime)
                or self._observed_boot_id != boot or not self._recovery_boot_valid
                or self._recovery_boot is None or self._recovery_boot[0] != boot):
            return
        if self._verified_boot != boot:
            self._verified_predecessor = self._verified_boot
            self._verified_boot = boot
        self._boot_lease_window = (
            now, sent_at + TELEMETRY_MAX_AGE_S, self._recovery_order[0], int(uptime),
        )

    def has_boot_transition(self) -> bool:
        if get_ident() != self._owner_thread or self._boot_lease_window is None:
            return False
        now = monotonic()
        capture = self.recovery_observation(now=now)
        _, expires, seq_before_ack, anchor_uptime = self._boot_lease_window
        seq, uptime = self._recovery_order
        return (self._verified_predecessor is not None and capture.boot_id == self._verified_boot
                and not capture.host_command_pending
                and now < expires and seq > seq_before_ack
                and 0 <= uptime - anchor_uptime < TELEMETRY_MAX_AGE_S * 1000)

    @contextmanager
    def boot_transition_authority(self, device_id):
        """Lease the live SYNC proof on the thread that owns this capture."""
        if device_id != self.device_id or not self.has_boot_transition():
            yield None
            return
        from scripts.watch_gateway_session import VerifiedBootTransition

        observed, expires, _, _ = self._boot_lease_window
        self._boot_lease_window = None  # One reconciliation decision per verified SYNC.
        yield VerifiedBootTransition(device_id, self._verified_predecessor,
                                     self._verified_boot, observed, expires)

    def retire_boot_authority(self) -> None:
        self._verified_predecessor = None

    def sync_tick(self) -> bool:
        """One anchor attempt; returns True when a record was written."""
        with self._sync_lock:
            challenge = self._challenge
            boot = self._observed_boot_id
        if self.device_envelope and challenge and boot:
            if self.require_verified_clock and not self._verify_clock_once():
                self.stats["sync_refused_clock"] += 1
                return False
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            with self._sync_lock:
                if (self._sync_stop.is_set() or boot != self._observed_boot_id
                        or challenge != self._challenge):
                    return False
                if now_ms > self._last_sync_host_ms:
                    self._last_sync_host_ms = now_ms
                    self._sync_request = (boot, now_ms, monotonic())
                self._write_line(f"#CG SYNC host={now_ms} challenge={challenge} boot={boot}")
            self.stats["sync_records_sent"] += 1
            return True
        return False

    def install(self):
        """Wire this bridge onto the delivered member publisher: subscribe the
        canonical command topic on the device principal and route messages."""
        topic = device_command_topic(self.device_id)
        subscribe_confirmed(self._publisher, topic, supervised=True)
        self._publisher.client.on_message = self._on_message

    def _on_message(self, client, userdata, message) -> None:
        """paho CallbackAPI v2 seam: (client, userdata, message) -> bridge."""
        if message.retain:
            return
        self.handle_command_message(message.topic, message.payload)

    def handle_command_message(self, topic: str, payload: bytes) -> None:
        if self._sync_stop.is_set():
            return
        if topic != device_command_topic(self.device_id):
            log.warning("downlink: ignoring unexpected topic %s", topic)
            self.stats["commands_refused"] += 1
            return
        try:
            envelope = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            log.warning("downlink: undecodable command payload: %s", exc)
            self.stats["commands_refused"] += 1
            return
        _, Command, cmd_errors = _member_translations()
        try:
            command = Command.model_validate(envelope)
        except cmd_errors[1] as exc:
            log.warning("downlink: command refused by contract: %s", exc)
            self.stats["commands_refused"] += 1
            return
        if command.device_id != self.device_id:
            self.stats["commands_refused"] += 1
            return
        # Leader time gate (system UTC clock of this gateway/backend host): an
        # expired command, or one stamped implausibly far in the future, never
        # reaches the device. The device keeps its own EPOCH gating fail-closed
        # on top; this gate implements the owner-agreed split where only the
        # gateway/backend carry a wall clock.
        now = datetime.now(timezone.utc)
        if command.expires_at <= now:
            log.warning(
                "downlink: command %s expired at %s; refusing before the device",
                command.command_id, command.expires_at.isoformat(),
            )
            self.stats["commands_expired"] += 1
            self.stats["commands_refused"] += 1
            return
        if command.created_at > now + timedelta(seconds=self.max_future_skew_s):
            log.warning(
                "downlink: command %s created_at %s exceeds the %ss future "
                "skew gate; refusing before the device",
                command.command_id, command.created_at.isoformat(),
                self.max_future_skew_s,
            )
            self.stats["commands_future_skew"] += 1
            self.stats["commands_refused"] += 1
            return
        action = command.action
        duty_permille = 0 if action.duty is None else int(round(action.duty * 1000))
        if self._is_ai_command(command):
            self._handle_ai_command(command, duty_permille)
            return
        energizing = action.cooling == "ON" or duty_permille > 0
        if self._ai_session is not None and action.cooling == "OFF" and duty_permille == 0:
            self._queue_ai_stop(command.command_id, self._ai_session.run_id, command.reason_code)
            self._stop_ai_session("external canonical OFF")
            return
        if energizing and not self._allows_trial(command):
            log.warning(
                "downlink: refusing actuation-requesting command %s "
                "(physical commissioning authorization is a separate gate)",
                command.command_id,
            )
            self.stats["commands_refused"] += 1
            return
        if self.device_envelope:
            # The device's reserved canonical entrypoint: Member C's committed
            # renderer, handed to the receiving layer unchanged. The label-
            # grammar gate does not apply here - a canonical UUID is exactly
            # the identity this form must carry, and the delivered device
            # parser is the authority over what fits.
            translate, translation_error = _member_command_translation()
            try:
                record = translate(command)
            except (translation_error, UnicodeEncodeError):
                log.warning(
                    "downlink: command %s cannot be rendered as a device record", command.command_id,
                )
                self.stats["commands_refused"] += 1
                return
            if not record.isascii() or not record.isprintable():
                log.warning("downlink: refusing a command record containing non-printable bytes")
                self.stats["commands_refused"] += 1
                return
            self._write_line(f"#CG CMD {record}")
            self.stats["commands_forwarded"] += 1
            log.info("downlink: forwarded canonical envelope %s", command.command_id)
            if energizing:
                self._pending_run = _PendingRun(command.command_id, self._observed_boot_id,
                                                command.expires_at, monotonic() + NETWORK_TIMEOUT)
            elif self._trial_command_id and command.action.cooling == "OFF" and duty_permille == 0:
                self.abort_trial()
            return
        if DEVICE_LABEL_RE.match(command.command_id) is None:
            log.warning(
                "downlink: command_id %r does not fit the device label grammar; "
                "refusing to mangle it",
                command.command_id,
            )
            self.stats["commands_refused"] += 1
            return
        self._write_line(f"CMDTEST {command.command_id} {action.cooling} {duty_permille}")
        self.stats["commands_forwarded"] += 1
        log.info("downlink: forwarded %s", command.command_id)

    @staticmethod
    def _is_ai_command(command) -> bool:
        # A reason string is not authority: only the active controller contract
        # selects this path, even when another controller borrows AI wording.
        return command.controller_id == AI_DEMO_CONTROLLER

    def _has_live_telemetry(self) -> bool:
        return (self._live_telemetry_at is not None
                and 0 <= monotonic() - self._live_telemetry_at < TELEMETRY_MAX_AGE_S)

    def _refuse_ai(self, why: str) -> None:
        log.warning("downlink: AI_DEMO refused: %s", why)
        self.stats["commands_refused"] += 1

    def _ai_operator_armed(self) -> bool:
        if self._arm_intent_file is None:
            return False
        try:
            raw = json.loads(self._arm_intent_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return False
        return (type(raw) is dict and type(raw.get("armed")) is bool
                and raw["armed"] is True
                and raw.get("source") == "OPERATOR_INTENT"
                and raw.get("physical_authority") == "NONE")

    def poll_control_state(self) -> None:
        armed = self._ai_operator_armed()
        if self._fresh_arm_required:
            if not armed:
                self._fresh_arm_disarmed = True
            elif self._fresh_arm_disarmed:
                self._fresh_arm_required = False
                self._fresh_arm_disarmed = False

    def _ai_supervisor_granted(self) -> bool:
        if not callable(self._supervisor_grant_validator):
            return False
        try:
            return self._supervisor_grant_validator(self._observed_boot_id) is True
        except Exception:  # noqa: BLE001 - unknown authority fails closed
            return False

    def _ai_common_ready(self) -> bool:
        """Independently re-prove every gate before START and positive LEASE."""
        if not self.dashboard_ai or self._stop_owed or self._pending_ai_stop:
            return False
        if self._fresh_arm_required:
            return False
        if not self._ai_supervisor_granted() or not self._ai_operator_armed():
            return False
        return (self.profile.continuous and self.profile.name == "TEC1000"
                and self._profile_proof_matches(self.profile)
                and self._has_live_telemetry())

    def _has_ready_ai_boot(self) -> bool:
        return (not self._sync_stop.is_set()
                and self._boot_authorization is not None
                and self._boot_authorization[0] == self._observed_boot_id
                and self._has_live_telemetry()
                and self._profile_proof_matches(self.profile))

    def _ai_start_ready(self) -> bool:
        # START needs the candidate's ready AUTH/framing plus CLOSED inputs.
        return (self._ai_common_ready() and self._has_ready_boot()
                and self._live_door_closed and self._live_thermal_valid
                and self._live_electrical_valid)

    def _handle_ai_command(self, command, duty_permille: int) -> None:
        """Session-bound renewable leases; the host never renews autonomously."""
        if self._sync_stop.is_set() or self._fault_clear_pending:
            self._refuse_ai("gateway closed or CLEAR owns the serial boundary")
            return
        if not self.profile.continuous or self.profile.name != "TEC1000":
            self._refuse_ai("profile is not continuous TEC1000")
            return
        if not command.run_id or not re.fullmatch(r"[0-9a-f]{32}", command.run_id):
            self._refuse_ai("run_id must be 32 lowercase hex")
            return
        if command.run_id in self._clear_rejected_runs:
            self._refuse_ai("run was closed by confirmed CLEAR")
            return
        if command.action.cooling == "OFF":
            session = self._ai_session
            if duty_permille != 0 or command.reason_code != AI_DEMO_STOP_REASON:
                self._refuse_ai("OFF must be zero-duty AI_DEMO_STOP")
                return
            if session is None or (session.run_id != command.run_id
                                   or session.boot_id != self._observed_boot_id):
                self._refuse_ai("OFF does not own the live run/boot")
                return
            self._queue_ai_stop(command.command_id, command.run_id, command.reason_code)
            self._stop_ai_session(command.reason_code)
            return
        if command.action.cooling != "ON" or not 0 <= duty_permille <= 1000:
            self._refuse_ai("action/duty outside ON 0..1000")
            return
        if command.reason_code != AI_DEMO_REASON_PREFIX + str(self._observed_boot_id):
            self._refuse_ai("reason must exactly match current boot")
            return
        match = AI_SEQ_RE.fullmatch(command.prediction_id or "")
        if match is None:
            self._refuse_ai("prediction_id must be positive AISEQ:<n>")
            return
        seq = int(match.group(1))
        if seq >= 2**63:
            self._refuse_ai("AISEQ exceeds storage range")
            return
        session = self._ai_session
        if session is None:
            if duty_permille == 0:
                self._refuse_ai("first command must request positive duty; pause cannot start")
                return
            if not self._ai_start_ready():
                self._refuse_ai("START gates (mode/grant/ARM/profile/AUTH/telemetry/door) not ready")
                return
            authorization = self._boot_authorization
            if authorization is None:
                self._refuse_ai("AUTH authority disappeared")
                return
            try:
                self._write_line(f"ARM {authorization[1]}")
                self._write_line(f"AISTART {duty_permille} {seq} {AI_LEASE_MS}")
            except OSError:
                self._write_best_effort_stop()
                self._refuse_ai("START serial write failed")
                return
            self._ai_session = _AISession(command.command_id, command.run_id,
                                          str(self._observed_boot_id), self.profile,
                                          seq, duty_permille, command.action.cooling)
            pending = {
                "event": "AISTART", "command_id": command.command_id,
                "seq": seq, "duty": duty_permille, "cooling": command.action.cooling,
                "reason": command.reason_code,
                "after_uptime_ms": self._telemetry_uptime_ms,
            }
            self._ai_session.pending_results.append(pending)
            self._ai_session.active_commands.append(pending)
            self._last_ai_run_id = command.run_id
            self._grant = None
            self.stats["commands_forwarded"] += 1
            log.info("downlink: AI_DEMO started run=%s duty=%d", command.run_id, duty_permille)
            return
        if session.run_id != command.run_id or session.boot_id != self._observed_boot_id:
            self._refuse_ai("run/boot mismatch for live session")
            return
        if seq < session.seq:
            self._refuse_ai("stale sequence")
            return
        if seq == session.seq:
            if duty_permille == session.duty and command.action.cooling == session.desired_cooling:
                return  # Idempotent retry, including while authority is stale.
            self._refuse_ai("same sequence with different duty/action")
            return
        if not self._ai_common_ready():
            self._refuse_ai("lease gates not independently ready")
            return
        # Positive renewals need live AUTH/profile evidence, not measured-OFF.
        if duty_permille > 0 and not self._has_ready_ai_boot():
            self._refuse_ai("positive lease has no ready current-boot AUTH/profile")
            return
        if duty_permille > 0 and not (self._live_door_closed
                                      and self._live_thermal_valid
                                      and self._live_electrical_valid):
            self._refuse_ai("positive lease needs fresh CLOSED door and valid inputs")
            return
        try:
            self._write_line(f"AILEASE {seq} {duty_permille} {AI_LEASE_MS}")
        except OSError:
            self._stop_ai_session("lease write failed")
            self._refuse_ai("lease serial write failed")
            return
        session.command_id = command.command_id
        session.seq = seq
        session.duty = duty_permille
        session.desired_cooling = command.action.cooling
        pending = {
            "event": "AILEASE", "command_id": command.command_id,
            "seq": seq, "duty": duty_permille, "cooling": command.action.cooling,
            "reason": command.reason_code,
            "after_uptime_ms": self._telemetry_uptime_ms,
        }
        session.pending_results.append(pending)
        session.active_commands.append(pending)
        self.stats["commands_forwarded"] += 1
        log.info("downlink: AI_DEMO update seq=%d duty=%d", seq, duty_permille)

    def _has_ready_boot(self) -> bool:
        return (not self._sync_stop.is_set() and self._boot_authorization is not None
                and self._boot_authorization[0] == self._observed_boot_id
                and self._safe_telemetry_at is not None
                and monotonic() - self._safe_telemetry_at < TELEMETRY_MAX_AGE_S
                and ((not self.profile.continuous and self._profile_proof is None)
                     or self._profile_proof_matches(self.profile)))

    def grant_trial(self, command_id: str) -> str | None:
        """Called by the foreground operator console, on the serial pump thread."""
        if self._trial_command_id or not self.device_envelope or not self._has_ready_boot():
            return None
        command_id = str(UUID(command_id))
        self._trial_command_id = command_id
        self._trial_boot_id = self._observed_boot_id
        self._grant = _TrialGrant(command_id, self._observed_boot_id,
                                  datetime.now(timezone.utc), monotonic() + TRIAL_GRANT_SECONDS)
        return self._observed_boot_id

    def abort_trial(self) -> None:
        should_stop = (self._trial_boot_id == self._observed_boot_id
                       and (self._pending_run is not None or self._arm_sent))
        self._continuous_at = None
        self._grant = None
        self._pending_run = None
        self._start_result_run = None
        self._stop_ai_session("abort")
        if should_stop and not self._sync_stop.is_set():
            try:
                self._write_line("STOP")
                self._stop_owed = False
            except OSError:
                self._stop_owed = True
                raise
            if self.profile.continuous:
                self._arm_sent = False

    def _live_grant(self) -> _TrialGrant | None:
        grant = self._grant
        if grant and (monotonic() >= grant.deadline or grant.boot_id != self._observed_boot_id):
            self._grant = None
        return self._grant

    def _allows_trial(self, command) -> bool:
        grant = self._live_grant()
        return (grant is not None and self._pending_run is None and not self._arm_sent
                and self._has_ready_boot() and command.command_id == grant.command_id
                and command.run_id == UUID(grant.command_id).hex
                and command.reason_code == self.profile.reason_prefix + grant.boot_id
                and grant.granted_at <= command.created_at <= datetime.now(timezone.utc)
                and command.action.cooling == "ON"
                and command.action.duty == self.profile.duty)

    def _live_pending_run(self) -> _PendingRun | None:
        run = self._pending_run
        if run and (run.boot_id != self._observed_boot_id
                    or monotonic() >= run.deadline or datetime.now(timezone.utc) >= run.expires_at
                    or not self._live_grant() or not self._has_ready_boot()):
            self._pending_run = None
            self._grant = None
        return self._pending_run

    def _note_console_result(self, fields: dict[str, str], observed_at: datetime | None) -> dict | None:
        event = fields.get("event")
        if event in ("AISTART", "AILEASE"):
            self._note_ai_console_result(fields, observed_at)
            return None
        if event in ("STOP", "ESTOP"):
            self._stop_ai_session("console stop")
            self._publish_ai_stop_ack(fields, observed_at)
            if observed_at is None:
                return None
            return {
                "kind": "tec_console_result", "event": event, "result": fields.get("result"),
                "state": fields.get("state"), "duty_permille": fields.get("duty"),
                "device_id": self.device_id, "boot_id": self._observed_boot_id,
                "gateway_session_id": self._session_id,
                "preceding_telemetry_uptime_ms": self._telemetry_uptime_ms,
                "observed_at": observed_at.isoformat(),
            }
        if event == "ARM":
            run = self._live_pending_run()
            if run is None or run.accepted_uptime_ms is None or run.arm_confirmed:
                return None
            if fields.get("result") == "ARMED" and fields.get("state") == "ARMED":
                run.arm_confirmed = True
            else:
                self._pending_run = None
                self._grant = None
        elif event == "START":
            run = self._start_result_run
            self._start_result_run = None
            if run is None:
                return None
            if self.profile.continuous and fields.get("result") != "OK":
                self.abort_trial()
        else:
            return None
        if observed_at is None:
            return None
        return {
            "kind": "tec_console_result", "event": event, "result": fields.get("result"),
            "state": fields.get("state"), "duty_permille": fields.get("duty"),
            "remaining_ms": fields.get("remaining_ms"),
            "device_id": self.device_id, "boot_id": run.boot_id, "command_id": run.command_id,
            "gateway_session_id": self._session_id, "ack_uptime_ms": run.accepted_uptime_ms,
            "preceding_telemetry_uptime_ms": (run.start_after_uptime_ms if event == "START"
                                               else self._telemetry_uptime_ms),
            "observed_at": observed_at.isoformat(),
            "ack_observed_at": run.ack_observed_at.isoformat(),
        }

    def _tec_result_uptime(self, fields: dict[str, str], boot_id: str,
                           after_uptime_ms: int) -> int | None:
        if (fields.get("device_id") != self.device_id
                or fields.get("boot_id") != boot_id
                or self._recovery_boot is None
                or fields.get("boot_count") != str(self._recovery_boot[1])):
            return None
        text = fields.get("uptime_ms")
        if not re.fullmatch(r"[0-9]{1,20}", text or ""):
            return None
        uptime = int(text)
        return uptime if uptime >= after_uptime_ms else None

    def _publish_ai_stop_ack(self, fields: dict[str, str],
                             observed_at: datetime | None) -> None:
        pending = self._pending_ai_stop
        if pending is None:
            return
        uptime = self._tec_result_uptime(
            fields, pending["boot_id"], pending["after_uptime_ms"],
        )
        if uptime is None:
            return
        from coldguard_backend.contracts import CommandAck

        accepted = fields.get("result") == "STOPPED"
        try:
            ack = CommandAck.model_validate({
                "schema_version": 1, "command_id": pending["command_id"],
                "device_id": self.device_id, "boot_id": pending["boot_id"],
                "status": "ACCEPTED" if accepted else "REJECTED",
                "reason_code": fields.get("reason") or pending["reason"],
                "uptime_ms": uptime, "applied": None,
                "desired": {"cooling": "OFF", "duty": 0.0},
                "device_mode": fields.get("state"),
                "ack_time": observed_at or datetime.now(timezone.utc),
                "source": "GATEWAY_AI_CONSOLE",
            })
        except (ValueError, TypeError):
            self.stats["ai_acks_invalid"] += 1
            return
        self._publisher.publish(device_command_ack_topic(self.device_id),
                                ack.model_dump_json().encode("utf-8"))
        self.stats["acks_relayed"] += 1
        self.stats["ai_acks_relayed"] += 1
        self._pending_ai_stop = None

    def _note_ai_console_result(self, fields: dict[str, str], observed_at: datetime | None) -> None:
        session = self._ai_session
        event = fields.get("event")
        if session is None or event not in ("AISTART", "AILEASE"):
            return
        if self._observed_boot_id != session.boot_id or not session.pending_results:
            return
        pending = session.pending_results[0]
        uptime = self._tec_result_uptime(
            fields, session.boot_id, pending["after_uptime_ms"],
        )
        if uptime is None or uptime <= session.last_result_uptime_ms:
            return
        if (event == "AISTART" and session.active_commands
                and session.active_commands[0]["event"] != "AISTART"):
            return
        pending = session.pending_results[0]
        if pending["event"] != event:
            self.stats["ai_acks_invalid"] += 1
            return
        session.pending_results.popleft()
        for active in list(session.active_commands):
            if active is pending:
                session.active_commands.remove(active)
                break
        result = fields.get("result")
        if event == "AISTART":
            accepted = result == "OK"
        else:
            accepted = result == "APPLIED"
        if not accepted:
            self._stop_ai_session(f"{event} {result}")
        session.last_result_uptime_ms = uptime
        self._publish_ai_ack(session, pending, fields, accepted, observed_at, uptime)

    def _publish_ai_ack(self, session: _AISession, pending: dict, fields: dict[str, str],
                        accepted: bool, observed_at: datetime | None, uptime: int) -> None:
        """Publish production CommandAck from one actual TEC verdict only."""
        from coldguard_backend.contracts import CommandAck

        reason = fields.get("reason") or fields.get("reason_code") or pending["reason"]
        if not reason.strip():
            self.stats["ai_acks_invalid"] += 1
            return
        try:
            ack = CommandAck.model_validate({
                "schema_version": 1,
                "command_id": pending["command_id"],
                "device_id": self.device_id,
                "boot_id": session.boot_id,
                "status": "ACCEPTED" if accepted else "REJECTED",
                "reason_code": reason,
                "uptime_ms": uptime,
                "applied": None,
                "desired": {"cooling": pending["cooling"], "duty": pending["duty"] / 1000},
                "device_mode": fields.get("state"),
                "ack_seq": pending["seq"],
                "ack_time": observed_at or datetime.now(timezone.utc),
                "source": "GATEWAY_AI_CONSOLE",
            })
        except (ValueError, TypeError):
            self.stats["ai_acks_invalid"] += 1
            return
        self._publisher.publish(device_command_ack_topic(self.device_id),
                                ack.model_dump_json().encode("utf-8"))
        self.stats["acks_relayed"] += 1
        self.stats["ai_acks_relayed"] += 1
        log.info("uplink: relayed AI console ACK %s status=%s source=GATEWAY_AI_CONSOLE",
                 ack.command_id, ack.status)

    def relay_ack(self, line: str, *, observed_at: datetime | None = None) -> None:
        observed_at = observed_at or datetime.now(timezone.utc)
        device_ack_to_backend, _, ack_errors = _member_translations()
        try:
            envelope = device_ack_to_backend(line)
        except ack_errors[0] as exc:
            log.warning("uplink: invalid device ACK record: %s", exc)
            self.stats["acks_invalid"] += 1
            return
        if (self.expect_command_id is not None
                and envelope["command_id"] != self.expect_command_id):
            log.warning(
                "uplink: ACK command_id %r != expected %r; relaying uncorrelated "
                "(correlation stays the backend's fail-closed authority)",
                envelope["command_id"], self.expect_command_id,
            )
            self.stats["acks_mismatched"] += 1
        run = self._live_pending_run()
        self._publisher.publish(device_command_ack_topic(self.device_id),
                                json.dumps(envelope, separators=(",", ":")).encode())
        if run is not None and self.poll_operator is not None:
            self.poll_operator()
        self.stats["acks_relayed"] += 1
        log.info("uplink: relayed ACK %s status=%s", envelope["command_id"],
                 envelope["status"])
        if (run is None or self._live_pending_run() is not run or run.accepted_uptime_ms is not None
                or envelope["command_id"] != run.command_id
                or envelope["device_id"] != self.device_id or envelope["boot_id"] != run.boot_id):
            return
        if (envelope["status"] != "ACCEPTED" or _record_fields(line.encode("ascii")).get("source") != "NETWORK"
                or envelope.get("desired") != {"cooling": "ON", "duty": self.profile.duty}
                or not 0 <= envelope["uptime_ms"] - self._telemetry_uptime_ms < TELEMETRY_MAX_AGE_S * 1000):
            self._pending_run = None
            self._grant = None
            return
        self._arm_sent = True
        run.accepted_uptime_ms = envelope["uptime_ms"]
        run.ack_observed_at = observed_at
        run.deadline = monotonic() + TELEMETRY_MAX_AGE_S
        self._write_line(f"ARM {self._boot_authorization[1]}")
        log.info("downlink: console ARM requested for %s", run.command_id)
