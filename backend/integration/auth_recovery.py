"""Admission policy for a host-owned, one-shot AUTH recovery request."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from math import isfinite
from threading import Lock

_TELEMETRY_FRESH_S = 6.0
_SAFETY_FRESH_S = 3.0
_AUTH_SETTLE_S = 6.0
_RESET_COOLDOWN_S = 10.0


class RecoveryResetRequested(RuntimeError):
    """The sole serial owner completed one authorized AUTH-recovery reset."""


def pulse_reset_lines(stream) -> None:
    """Perform the portable guarded DTR/RTS pulse on an already-owned stream.

    The caller must hold the recovery, transport, ARM, OFF and CLEAR fences.
    This low-level production helper never opens a port or decides authority;
    both lines are left deasserted even when a line operation fails.
    """
    if stream is None or getattr(stream, "is_open", True) is not True:
        raise OSError("reset stream is not open")
    if not hasattr(stream, "dtr") or not hasattr(stream, "rts"):
        raise OSError("reset stream does not expose DTR/RTS")
    try:
        stream.dtr = True
        stream.rts = True
        time.sleep(0.10)
    finally:
        try:
            stream.dtr = False
        finally:
            stream.rts = False
    time.sleep(0.10)


@dataclass(frozen=True)
class SessionIdentity:
    """Stable USB device identity, unique serial capture, and observed firmware boot."""

    device: str
    capture: str
    boot: str


@dataclass(frozen=True)
class RecoveryObservation:
    """Snapshot from the serial owner and the current ARM/fault authority.

    Times share the policy's monotonic clock. An epoch advances only after an
    independently observed transport reconnect. A recovery-induced reconnect
    uses a new capture identity where applicable but retains the same epoch.
    """

    epoch: int
    session: SessionIdentity
    telemetry_session: SessionIdentity
    safety_session: SessionIdentity
    connected: bool
    telemetry_at: float
    safety_at: float
    authenticated: bool
    armed: bool
    fault_clear_pending: bool
    tec_state: str
    pwm_duty: int
    fault_code: str
    fault_status: str


@dataclass(frozen=True)
class ResetRequest:
    """One consumed attempt, bound to the original capture and boot.

    A request is data. A transport owner must revalidate its current ownership
    and safety evidence before any physical effect.
    """

    epoch: int
    session: SessionIdentity
    deadline: float


class RecoveryState(Enum):
    WAITING = auto()
    AUTH_OBSERVED = auto()
    SUPERSEDED = auto()
    TIMED_OUT = auto()
    TRANSPORT_FAILED = auto()


def _finite_time(value: object) -> bool:
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def _fresh(now: float, seen_at: float, limit: float) -> bool:
    return _finite_time(seen_at) and 0 <= now - seen_at <= limit


class RecoveryPolicy:
    """One policy for the lifetime of a gateway's exclusive serial owner.

    The owner supplies the transport epoch and a coherent live snapshot while
    it holds the transport and safety fence. This class never opens a port,
    replays AUTH, restores ARM, or performs a reset.
    """

    def __init__(self, owner: object, device: str, *, clock: Callable[[], float]):
        if owner is None or type(device) is not str or not device.strip():
            raise ValueError("a serial owner and stable device identity are required")
        self._owner = owner
        self._device = device
        self._clock = clock
        self._lock = Lock()
        self._closed = False
        self._latest_epoch = 0
        self._attempted_epoch = 0
        self._attempt_at: float | None = None
        self._active: ResetRequest | None = None

    def _now(self) -> float | None:
        try:
            now = self._clock()
        except Exception:
            return None
        return now if _finite_time(now) else None

    def _bound(self, observation: RecoveryObservation | None) -> bool:
        if type(observation) is not RecoveryObservation:
            return False
        session = observation.session
        for identity in (session, observation.telemetry_session, observation.safety_session):
            if type(identity) is not SessionIdentity or not all(
                type(value) is str and value.strip()
                for value in (identity.device, identity.capture, identity.boot)
            ):
                return False
        return (
            type(observation.epoch) is int and observation.epoch > 0
            and session.device == self._device
            and session == observation.telemetry_session == observation.safety_session
        )

    def _reset_safe(self, observation: RecoveryObservation, now: float) -> bool:
        return (
            observation.connected is True
            and _fresh(now, observation.telemetry_at, _TELEMETRY_FRESH_S)
            and _fresh(now, observation.safety_at, _SAFETY_FRESH_S)
            and observation.authenticated is False
            and observation.armed is False
            and observation.fault_clear_pending is False
            and type(observation.tec_state) is str and observation.tec_state in ("OFF", "COOLDOWN")
            and type(observation.pwm_duty) is int and observation.pwm_duty == 0
            and type(observation.fault_code) is str and observation.fault_code == "0x00000000"
            and type(observation.fault_status) is str and observation.fault_status == "NO_FAULT"
        )

    def request_reset(self, owner: object, observation: RecoveryObservation) -> ResetRequest | None:
        with self._lock:
            if self._closed or owner is not self._owner or not self._bound(observation):
                return None
            if observation.epoch < self._latest_epoch:
                return None
            if observation.epoch > self._latest_epoch:
                self._latest_epoch = observation.epoch
                self._active = None
            if observation.epoch == self._attempted_epoch:
                return None
            now = self._now()
            if now is None or (
                self._attempt_at is not None and now - self._attempt_at < _RESET_COOLDOWN_S
            ):
                return None
            if not self._reset_safe(observation, now):
                return None

            request = ResetRequest(observation.epoch, observation.session, now + _AUTH_SETTLE_S)
            # Consume before exposing the request: even a partial or failed effect is not retried.
            self._attempted_epoch = observation.epoch
            self._attempt_at = now
            self._active = request
            return request

    def reset_ready(
        self, owner: object, request: ResetRequest,
        observation: RecoveryObservation | None,
    ) -> bool:
        """Revalidate the consumed request immediately before a physical effect."""
        with self._lock:
            if (
                self._closed or owner is not self._owner or self._active is not request
                or not self._bound(observation)
            ):
                return False
            now = self._now()
            return (
                now is not None
                and observation.epoch == request.epoch == self._latest_epoch
                and observation.session == request.session
                and self._reset_safe(observation, now)
            )

    def observe_result(
        self, owner: object, request: ResetRequest,
        observation: RecoveryObservation | None = None, *, transport_failed: bool = False,
    ) -> RecoveryState | None:
        """Check the current attempt without interfering with transport ownership."""
        with self._lock:
            if self._closed or owner is not self._owner or self._active is None or request is not self._active:
                return None
            bound = self._bound(observation)
            if bound and observation.epoch > self._latest_epoch:
                self._latest_epoch = observation.epoch
                self._active = None
                return RecoveryState.SUPERSEDED
            now = self._now()
            if transport_failed is True:
                result = RecoveryState.TRANSPORT_FAILED
            elif now is None or now >= request.deadline:
                result = RecoveryState.TIMED_OUT
            elif (
                bound
                and observation.epoch == request.epoch == self._latest_epoch
                and observation.session.boot != request.session.boot
                and observation.connected is True
                and observation.authenticated is True
                and _fresh(now, observation.telemetry_at, _TELEMETRY_FRESH_S)
                and _fresh(now, observation.safety_at, _SAFETY_FRESH_S)
                and min(observation.telemetry_at, observation.safety_at) >= self._attempt_at
            ):
                result = RecoveryState.AUTH_OBSERVED
            else:
                return RecoveryState.WAITING
            self._active = None
            return result

    def close(self, owner: object) -> None:
        with self._lock:
            if owner is self._owner:
                self._closed = True
                self._active = None
