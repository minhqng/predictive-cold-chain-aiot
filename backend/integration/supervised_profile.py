"""Attended TEC profiles and the effective limits reported by firmware."""

from __future__ import annotations

from dataclasses import dataclass

# Firmware reason_code field capacity (cg_leader_ingress / device grammar).
MAX_REASON_CODE_LEN = 23


@dataclass(frozen=True)
class SupervisedProfile:
    """One explicitly selected supervised demo envelope."""

    name: str                 # "TEC200" / "TEC1000" (typed grant token)
    duty_permille: int
    run_seconds: int          # timed command cap (ignored when continuous)
    continuous: bool          # True: run until operator STOP/fault/disconnect
    stop_current_a: float
    stop_hot_c: float
    voltage_min_v: float
    voltage_max_v: float
    reason_prefix: str        # firmware reason_code prefix, e.g. TEC1000_BOOT_
    stop_reason: str
    console_token: str        # exactly what the operator types after GRANT

    @property
    def duty(self) -> float:
        return self.duty_permille / 1000

    @property
    def start_seconds(self) -> int:
        """Console START argument: 0 is the explicit continuous request."""
        return 0 if self.continuous else self.run_seconds


TEC200 = SupervisedProfile(
    name="TEC200",
    duty_permille=200,
    run_seconds=30,
    continuous=False,
    stop_current_a=5.0,
    stop_hot_c=40.0,
    voltage_min_v=10.0,
    voltage_max_v=13.2,
    reason_prefix="TEC200_BOOT_",
    stop_reason="TEC200_STOP",
    console_token="TEC200",
)

TEC1000 = SupervisedProfile(
    name="TEC1000",
    duty_permille=1000,
    run_seconds=30,          # timed-command cap only; the demo is continuous
    continuous=True,
    stop_current_a=10.0,
    stop_hot_c=40.0,
    voltage_min_v=10.0,
    voltage_max_v=13.2,
    reason_prefix="TEC1000_BOOT_",
    stop_reason="TEC1000_STOP",
    console_token="TEC1000",
)

PROFILES_BY_NAME = {TEC200.name: TEC200, TEC1000.name: TEC1000}
DEFAULT_PROFILE = TEC200


assert len(TEC200.reason_prefix + "deadbeef") <= MAX_REASON_CODE_LEN
assert len(TEC1000.reason_prefix + "deadbeef") <= MAX_REASON_CODE_LEN


def resolve_name(name: str) -> SupervisedProfile:
    """Select a profile by its typed CLI/console name; no aliases."""
    try:
        return PROFILES_BY_NAME[name]
    except (KeyError, TypeError):
        raise ValueError(
            f"unsupported supervised profile {name!r}; "
            f"expected one of {sorted(PROFILES_BY_NAME)}"
        ) from None


def expected_limits(profile: SupervisedProfile) -> tuple[tuple[str, str, float], ...]:
    """(name, unit, value) the device's six LEADER_LIMIT entries must report."""
    return (
        ("current_max_a", "A", profile.stop_current_a),
        ("voltage_max_v", "V", profile.voltage_max_v),
        ("voltage_min_v", "V", profile.voltage_min_v),
        ("hot_side_max_c", "C", profile.stop_hot_c),
        ("duty_max_permille", "permille", float(profile.duty_permille)),
        ("on_time_max_ms", "ms", float(profile.run_seconds * 1000)),
    )
