"""Production constructors for canonical ColdGuard commands."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from coldguard_backend.contracts import Command


def build_safe_off_command(
    device_id: str,
    *,
    command_id: str | None = None,
    created_at: datetime | None = None,
    ttl_s: int | float = 120,
    controller_id: str = "REACTIVE",
    policy_version: str = "portable-stop-safe-1",
    reason_code: str = "PORTABLE_STOP_SAFE_OFF",
    run_id: str | None = None,
) -> Command:
    if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)):
        raise ValueError("ttl_s must be a positive number")
    if not math.isfinite(ttl_s) or ttl_s <= 0:
        raise ValueError("ttl_s must be a positive number")
    created = created_at or datetime.now(timezone.utc)
    identity = command_id if command_id is not None else f"portable-stop-off-{uuid4().hex[:8]}"
    return Command(
        schema_version=1,
        command_id=identity,
        device_id=device_id,
        created_at=created,
        expires_at=created + timedelta(seconds=ttl_s),
        controller_id=controller_id,
        policy_version=policy_version,
        reason_code=reason_code,
        action={"cooling": "OFF", "duty": None},
        prediction_id=None,
        run_id=run_id,
        expected_twin_version=None,
    )
