"""Preflight for live dispatch of predictive commands.

The gateway's UTC clock controls prediction freshness because firmware
exposes a monotonic uptime without wall-clock time. The guard refuses stale
predictions before command persistence or broker I/O. Non-predictive
commands without a prediction identity still pass the ordinary dispatch
fences.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "backend" / "src"))

from coldguard_backend.prediction_store import current_prediction  # noqa: E402


PREDICTION_MAX_AGE_S = 600.0
COMMAND_MAX_FUTURE_SKEW_S = 300.0

DispatchFn = Callable[..., dict]


@dataclass(frozen=True)
class FreshnessVerdict:
    ok: bool
    reason_code: str
    detail: dict

    def as_result(self) -> dict:
        return {"outcome": "PREDICTION_FRESHNESS_REFUSED", "verdict": self.reason_code, "detail": self.detail}


class PredictiveControlRuntime:
    """Check prediction freshness before invoking command dispatch."""

    def __init__(
        self, engine, member_dispatch: DispatchFn, *,
        prediction_max_age_s: float = PREDICTION_MAX_AGE_S,
        future_skew_s: float = COMMAND_MAX_FUTURE_SKEW_S,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._engine = engine
        self._dispatch = member_dispatch
        self._max_age_s = float(prediction_max_age_s)
        self._future_skew_s = float(future_skew_s)
        self._now = now_fn or (lambda: datetime.now(timezone.utc))

    @property
    def max_age_s(self) -> float:
        return self._max_age_s

    def preflight_prediction(
        self, *, device_id: str, prediction_id: str | None, now: datetime | None = None,
    ) -> FreshnessVerdict:
        now = now or self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        with self._engine.connect() as connection:
            projection = current_prediction(connection, device_id, None)
        prediction = projection.get("prediction")
        if not isinstance(prediction, dict):
            return FreshnessVerdict(False, "PREDICTION_MISSING", {"device_id": device_id})
        if projection.get("status") != "FRESH":
            return FreshnessVerdict(False, "PREDICTION_STALE", {
                "device_id": device_id,
                "member_status": projection.get("status"),
                "fresh_until": str(prediction.get("fresh_until")),
            })
        try:
            created = datetime.fromisoformat(str(prediction["created_at"]))
        except (KeyError, TypeError, ValueError):
            return FreshnessVerdict(False, "PREDICTION_TIMESTAMP_INVALID", {"device_id": device_id})
        if created.tzinfo is None:
            return FreshnessVerdict(False, "PREDICTION_TIMESTAMP_INVALID", {"device_id": device_id})
        age_s = (now - created).total_seconds()
        if age_s < -self._future_skew_s:
            return FreshnessVerdict(False, "PREDICTION_FUTURE_DATED", {
                "created_at": created.isoformat(), "now": now.isoformat(), "age_s": age_s,
            })
        if age_s > self._max_age_s:
            return FreshnessVerdict(False, "PREDICTION_AGE_EXCEEDS_LIMIT", {
                "age_s": age_s, "max_age_s": self._max_age_s, "clock": "backend_utc",
            })
        if prediction_id and str(prediction.get("prediction_id")) != str(prediction_id):
            return FreshnessVerdict(False, "PREDICTION_ID_MISMATCH", {
                "command_prediction_id": prediction_id,
                "current_prediction_id": str(prediction.get("prediction_id")),
            })
        return FreshnessVerdict(True, "PREDICTION_FRESH", {
            "age_s": age_s,
            "max_age_s": self._max_age_s,
            "fresh_until": str(prediction.get("fresh_until")),
            "model_version": prediction.get("model_version"),
            "model_sha256": prediction.get("model_sha256"),
            "clock": "backend_utc",
        })

    def dispatch(self, command: Any, *, backend_token: str | None, approval_signature: str | None = None,
                 now: datetime | None = None) -> dict:
        """Check predictive commands before delegating dispatch."""
        is_predictive = getattr(command, "controller_id", "") == "PREDICTIVE" or getattr(command, "prediction_id", None)
        if is_predictive:
            verdict = self.preflight_prediction(
                device_id=command.device_id, prediction_id=command.prediction_id, now=now,
            )
            if not verdict.ok:
                return verdict.as_result()
        return self._dispatch(command, backend_token=backend_token, approval_signature=approval_signature)


LeaderControlRuntime = PredictiveControlRuntime
