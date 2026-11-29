"""Offline proofs for the recovery gate and its per-reconnect budget."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from unittest.mock import ANY

import pytest

from integration.auth_recovery import RecoveryObservation, RecoveryPolicy, RecoveryState, SessionIdentity


@pytest.fixture
def case():
    now = [100.0]
    owner = object()
    session = SessionIdentity("usb-device", "capture-1", "boot-a")
    observation = RecoveryObservation(
        epoch=1, session=session, telemetry_session=session, safety_session=session,
        connected=True, telemetry_at=99.0, safety_at=99.0, authenticated=False,
        armed=False, fault_clear_pending=False, tec_state="OFF", pwm_duty=0,
        fault_code="0x00000000", fault_status="NO_FAULT",
    )
    return RecoveryPolicy(owner, session.device, clock=lambda: now[0]), owner, observation, now


def fresh(observation, now, *, connection="capture-2", boot="boot-b", **changes):
    session = replace(observation.session, capture=connection, boot=boot)
    return replace(
        observation, session=session, telemetry_session=session, safety_session=session,
        telemetry_at=now, safety_at=now, **changes,
    )


@pytest.mark.parametrize("state", ["OFF", "COOLDOWN"])
def test_fresh_current_unarmed_zero_duty_can_request_once(case, state):
    policy, owner, observation, now = case
    request = policy.request_reset(owner, replace(observation, tec_state=state))
    assert request.session == observation.session
    assert request.epoch == observation.epoch
    assert request.deadline == now[0] + 6.0
    assert policy.request_reset(owner, observation) is None


@pytest.mark.parametrize("changes", [
    {"connected": None}, {"connected": False}, {"telemetry_at": 93.99},
    {"telemetry_at": 100.01}, {"telemetry_at": float("nan")}, {"telemetry_at": "99"},
    {"safety_at": 96.99}, {"safety_at": 100.01}, {"safety_at": float("inf")},
    {"authenticated": True}, {"authenticated": None}, {"armed": True}, {"armed": 0},
    {"fault_clear_pending": True}, {"fault_clear_pending": None},
    {"tec_state": "ON"}, {"tec_state": "FAULT_LATCH"}, {"pwm_duty": 1},
    {"pwm_duty": 0.2}, {"pwm_duty": False}, {"fault_code": "0x00000001"},
    {"fault_status": "STALE"}, {"fault_status": "PENDING"}, {"fault_status": None},
    {"epoch": True}, {"epoch": 0},
    {"telemetry_session": ANY}, {"safety_session": ANY}, {"tec_state": ANY},
    {"fault_code": ANY}, {"fault_status": ANY},
])
def test_missing_unsafe_or_malformed_observation_does_not_consume_budget(case, changes):
    policy, owner, observation, _ = case
    assert policy.request_reset(owner, replace(observation, **changes)) is None
    assert policy.request_reset(owner, observation) is not None


def test_owner_device_boot_and_capture_must_match(case):
    policy, owner, observation, _ = case
    session = observation.session
    assert policy.request_reset(object(), observation) is None
    other = replace(session, device="different-device")
    assert policy.request_reset(owner, replace(
        observation, session=other, telemetry_session=other, safety_session=other,
    )) is None
    for field in ("telemetry_session", "safety_session"):
        for identity in (replace(session, boot="earlier-boot"), replace(session, capture="old-handle"), None):
            assert policy.request_reset(owner, replace(observation, **{field: identity})) is None
    unknown = replace(session, boot="")
    assert policy.request_reset(owner, replace(
        observation, session=unknown, telemetry_session=unknown, safety_session=unknown,
    )) is None
    assert policy.request_reset(owner, observation) is not None


def test_reset_reconnect_uses_same_budget_and_requires_current_auth(case):
    policy, owner, observation, now = case
    request = policy.request_reset(owner, observation)
    assert policy.observe_result(owner, request, replace(observation, authenticated=True)) is RecoveryState.WAITING
    now[0] += 1
    after = fresh(observation, now[0], authenticated=True)
    assert policy.observe_result(owner, request, replace(
        after, safety_session=observation.session,
    )) is RecoveryState.WAITING
    assert policy.observe_result(owner, request, after) is RecoveryState.AUTH_OBSERVED
    now[0] += 20
    assert policy.request_reset(owner, fresh(observation, now[0])) is None


def test_timeout_and_cooldown_do_not_allow_retry_in_consumed_epoch(case):
    policy, owner, observation, now = case
    request = policy.request_reset(owner, observation)
    now[0] += 6
    assert policy.observe_result(owner, request) is RecoveryState.TIMED_OUT
    assert policy.request_reset(owner, fresh(observation, now[0], epoch=2)) is None
    now[0] += 4
    assert policy.request_reset(owner, fresh(observation, now[0])) is None
    assert policy.request_reset(owner, fresh(observation, now[0], epoch=2)) is not None


def test_transport_failure_is_terminal_for_the_epoch(case):
    policy, owner, observation, now = case
    request = policy.request_reset(owner, observation)
    assert policy.observe_result(object(), request, transport_failed=True) is None
    assert policy.observe_result(owner, request, transport_failed=True) is RecoveryState.TRANSPORT_FAILED
    now[0] += 11
    assert policy.request_reset(owner, fresh(observation, now[0])) is None
    assert policy.request_reset(owner, fresh(observation, now[0], epoch=2)) is not None


def test_cancel_invalidates_pending_request_and_future_epochs(case):
    policy, owner, observation, now = case
    request = policy.request_reset(owner, observation)
    policy.close(object())
    assert policy.observe_result(owner, request) is RecoveryState.WAITING
    policy.close(owner)
    assert policy.observe_result(owner, request) is None
    now[0] += 20
    assert policy.request_reset(owner, fresh(observation, now[0], epoch=2)) is None


def test_same_epoch_concurrent_ticks_issue_only_one_request(case):
    policy, owner, observation, _ = case
    ready = Barrier(2, timeout=3)

    def tick():
        ready.wait()
        return policy.request_reset(owner, observation)

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(tick) for _ in range(2)]
        assert sum(result.result(timeout=5) is not None for result in results) == 1


def test_stale_request_cannot_complete_the_new_attempt(case):
    policy, owner, observation, now = case
    old = policy.request_reset(owner, observation)
    now[0] += 11
    current = policy.request_reset(owner, fresh(observation, now[0], epoch=2))
    assert current is not None
    assert policy.observe_result(owner, old, transport_failed=True) is None
    assert policy.observe_result(owner, current) is RecoveryState.WAITING


def test_newer_epoch_fences_a_delayed_success_callback(case):
    policy, owner, observation, now = case
    request = policy.request_reset(owner, observation)
    now[0] += 1
    current = fresh(observation, now[0], epoch=2, authenticated=True)
    assert policy.observe_result(owner, request, current).name == "SUPERSEDED"
    late = fresh(observation, now[0], authenticated=True)
    assert policy.observe_result(owner, request, late) is None


def test_clock_failure_cannot_issue_or_consume_a_request(case):
    _, owner, observation, _ = case
    def fail():
        raise OSError("clock unavailable")

    policy = RecoveryPolicy(owner, observation.session.device, clock=fail)
    assert policy.request_reset(owner, observation) is None


def test_reset_ready_rechecks_every_gate_immediately_before_effect(case):
    policy, owner, observation, _ = case
    request = policy.request_reset(owner, observation)
    assert policy.reset_ready(owner, request, observation) is True
    for changes in (
        {"connected": None}, {"telemetry_at": 93.99}, {"safety_at": 96.99},
        {"authenticated": None}, {"authenticated": True},
        {"armed": None}, {"armed": True}, {"fault_clear_pending": None},
        {"fault_clear_pending": True}, {"tec_state": "ON"},
        {"pwm_duty": False}, {"pwm_duty": 1},
        {"fault_code": "0x00000001"}, {"fault_status": "PENDING"},
    ):
        assert policy.reset_ready(owner, request, replace(observation, **changes)) is False
    assert policy.reset_ready(object(), request, observation) is False
    assert policy.reset_ready(owner, object(), observation) is False


def test_reset_ready_rejects_stale_capture_boot_device_and_epoch(case):
    policy, owner, observation, _ = case
    request = policy.request_reset(owner, observation)
    for field, value in (("capture", "capture-old"), ("boot", "boot-old"), ("device", "usb-other")):
        session = replace(observation.session, **{field: value})
        changed = replace(
            observation, session=session, telemetry_session=session, safety_session=session,
        )
        assert policy.reset_ready(owner, request, changed) is False
    assert policy.reset_ready(owner, request, replace(observation, epoch=2)) is False
    policy.observe_result(owner, request, transport_failed=True)
    assert policy.reset_ready(owner, request, observation) is False
