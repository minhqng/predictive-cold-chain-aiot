from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from coldguard_backend.command_factory import build_safe_off_command
from coldguard_backend.command_store import canonical_command_bytes
from coldguard_backend.command_translation import translate_command_to_device_serial


def test_safe_off_factory_preserves_portable_envelope_contract():
    created = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    command = build_safe_off_command(
        "coldguard-001", command_id="portable-stop-off-deadbeef", created_at=created,
    )

    assert command.schema_version == 1
    assert command.command_id == "portable-stop-off-deadbeef"
    assert command.device_id == "coldguard-001"
    assert command.created_at == created
    assert command.expires_at == created + timedelta(seconds=120)
    assert command.controller_id == "REACTIVE"
    assert command.policy_version == "portable-stop-safe-1"
    assert command.reason_code == "PORTABLE_STOP_SAFE_OFF"
    assert command.action.cooling == "OFF"
    assert command.action.duty is None
    assert command.prediction_id is None
    assert command.run_id is None
    assert command.expected_twin_version is None


def test_safe_off_factory_generates_a_portable_identity():
    command = build_safe_off_command("coldguard-001")
    assert command.command_id.startswith("portable-stop-off-")
    assert len(command.command_id) == len("portable-stop-off-") + 8


def test_safe_off_factory_supports_explicit_session_and_ttl():
    created = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    command = build_safe_off_command(
        "coldguard-001", command_id="stop-1", created_at=created, ttl_s=15,
        controller_id="REACTIVE", policy_version="leader-tec200",
        reason_code="TEC200_STOP", run_id="run-1",
    )
    assert command.expires_at == created + timedelta(seconds=15)
    assert command.policy_version == "leader-tec200"
    assert command.reason_code == "TEC200_STOP"
    assert command.run_id == "run-1"


@pytest.mark.parametrize("ttl_s", [0, -1, True, float("nan"), float("inf"), "120"])
def test_safe_off_factory_rejects_invalid_ttl(ttl_s):
    with pytest.raises(ValueError):
        build_safe_off_command("coldguard-001", ttl_s=ttl_s)


def test_safe_off_factory_rejects_naive_creation_time():
    with pytest.raises(ValidationError):
        build_safe_off_command(
            "coldguard-001", created_at=datetime(2026, 11, 29, 12, 0),
        )


def test_safe_off_factory_uses_canonical_bytes_and_zero_device_duty():
    command = build_safe_off_command(
        "coldguard-001", command_id="portable-stop-off-deadbeef",
        created_at=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
    )
    first = canonical_command_bytes(command)
    second = canonical_command_bytes(command)
    assert first == second
    assert b'"action":{"cooling":"OFF","duty":null}' in first
    record = translate_command_to_device_serial(command)
    assert "action_cooling=OFF" in record
    assert "action_duty_permille=0" in record
    assert "prediction_id=" not in record
    assert "run_id=" not in record
    assert "expected_twin_version=" not in record
