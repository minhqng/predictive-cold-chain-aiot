"""Reconcile the reported Twin under a trusted boot-transition lease."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from math import isfinite
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic, sleep

from sqlalchemy import select
from sqlalchemy.engine import Engine
from coldguard_backend.twin_store import TwinBootConflict, device_twin, reconcile_reported_boot
from integration.runtime_config import resolve_runtime_config, runtime_environment


@dataclass(frozen=True)
class VerifiedBootTransition:
    """An in-process boot owner's assertion, never deserialized from telemetry."""

    device_id: str
    previous_boot: str
    successor_boot: str
    observed_at: float
    valid_until: float


BootAuthority = Callable[[str], AbstractContextManager[VerifiedBootTransition | None]]


class _ExpiredTransition(Exception):
    """Roll back a promotion when its authority expires before completion."""


def _valid_transition(device_id: str, transition: object) -> bool:
    if type(transition) is not VerifiedBootTransition:
        return False
    return (
        type(device_id) is str and bool(device_id) and type(transition.device_id) is str
        and transition.device_id == device_id
        and all(type(boot) is str and re.fullmatch(r"[a-f0-9]{8}", boot)
                for boot in (transition.previous_boot, transition.successor_boot))
        and transition.previous_boot != transition.successor_boot
        and all(type(stamp) is float and isfinite(stamp)
                for stamp in (transition.observed_at, transition.valid_until))
    )


def _fresh(transition: VerifiedBootTransition) -> bool:
    return transition.observed_at <= monotonic() < transition.valid_until


def promote_twin(engine: Engine, device_id: str, authority: BootAuthority) -> dict:
    """Reconcile only a verified transition held current through the transaction.

    The trusted producer acquires its device authority before the Twin lock and
    holds it until commit or rollback. It owns source validation and the
    monotonic deadline, and must not acquire database locks in its lease.
    """
    if not callable(authority):
        return {"verdict": "TRUSTED_BOOT_AUTHORITY_REQUIRED"}
    with authority(device_id) as transition:
        if not _valid_transition(device_id, transition):
            return {"verdict": "TRUSTED_BOOT_AUTHORITY_REQUIRED"}
        if not _fresh(transition):
            return {"verdict": "BOOT_AUTHORITY_STALE"}
        try:
            with engine.begin() as conn:
                current = conn.scalar(
                    select(device_twin.c.last_boot_id)
                    .where(device_twin.c.device_id == device_id)
                    .with_for_update()
                )
                if not _fresh(transition):
                    return {"verdict": "BOOT_AUTHORITY_STALE"}
                if current is None:
                    return {"verdict": "INITIAL_TWIN_NOT_INGESTED"}
                if current == transition.successor_boot:
                    return {"verdict": "ALREADY_CURRENT", "boot": current}
                version = reconcile_reported_boot(
                    conn, device_id=device_id, expected_boot_id=transition.previous_boot,
                    new_boot_id=transition.successor_boot,
                )
                if not _fresh(transition):
                    raise _ExpiredTransition
                return {"verdict": "PROMOTED", "boot": transition.successor_boot, "twin_version": version}
        except _ExpiredTransition:
            return {"verdict": "BOOT_AUTHORITY_STALE"}
        except TwinBootConflict:
            return {"verdict": "BOOT_CONFLICT"}


def read_gateway_session(path: Path, device_id: str) -> dict | None:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if (type(value) is not dict
            or value.get("schema") != "coldguard.leader.gateway_session.v1"
            or value.get("connected") is not True
            or value.get("authenticated") is not True
            or value.get("device_id") != device_id
            or type(value.get("boot_id")) is not str or not value["boot_id"]
            or type(value.get("capture_id")) is not str or not value["capture_id"]
            or type(value.get("epoch")) is not int or value["epoch"] <= 0
            or type(value.get("usb_device")) is not str or not value["usb_device"]
            or type(value.get("updated_at")) is not str):
        return None
    try:
        updated = datetime.fromisoformat(value["updated_at"])
    except ValueError:
        return None
    if updated.tzinfo is None:
        return None
    age = (datetime.now(timezone.utc) - updated).total_seconds()
    if not 0 <= age <= 6:
        return None
    return value


class ControllerSupervisor:
    """Own one controller process bound to a gateway-issued session."""

    def __init__(
        self, *, controller_script: Path, session_file: Path, device_id: str,
        dashboard_url: str, report_dir: Path, grant_file: Path, clear_dir: Path,
        active: bool, interval_s: float = 0.5, monitor_only: bool = False,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    ) -> None:
        self.controller_script = Path(controller_script)
        self.session_file = Path(session_file)
        self.device_id = device_id
        self.dashboard_url = dashboard_url
        self.report_dir = Path(report_dir)
        self.grant_file = Path(grant_file)
        self.clear_dir = Path(clear_dir)
        self.active = active is True
        self.monitor_only = monitor_only
        self.interval_s = interval_s
        self._popen = popen
        self._child: subprocess.Popen | None = None
        self._session_key: tuple | None = ("UNINITIALIZED",)
        self._failed_session: tuple | None = None
        self._child_exit_code: int | None = None

    def _stop_child(self) -> None:
        child, self._child = self._child, None
        if child is None:
            return
        if child.poll() is not None:
            return
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)

    def _start(self, session: dict) -> None:
        mode = "supervised-active" if self.active else "shadow-only"
        argv = [
            sys.executable, str(self.controller_script), "--mode", mode,
            "--observe-url", self.dashboard_url,
            "--expected-boot", session["boot_id"],
            "--report-dir", str(self.report_dir),
            "--interval-s", str(self.interval_s),
            "--fault-clear-dir", str(self.clear_dir),
        ]
        if self.active:
            argv += ["--supervisor-grant-file", str(self.grant_file)]
        self._child = self._popen(
            argv, stdin=subprocess.DEVNULL,
            env=runtime_environment(resolve_runtime_config(), "controller", controller_active=self.active),
        )

    def tick(self) -> dict:
        if self.monitor_only:
            return {"action": "MONITOR_ONLY", "session": None}
        session = read_gateway_session(self.session_file, self.device_id)
        key = ((session["capture_id"], session["epoch"], session["boot_id"])
               if session is not None else None)
        if self._child is not None and (exit_code := self._child.poll()) is not None:
            self._failed_session = self._session_key
            self._child_exit_code = exit_code
            self._child = None
        if key is not None and self._failed_session is not None and (
            key == self._failed_session or (self.active and key[2] == self._failed_session[2])
        ):
            # A reconnect in the same boot can still see the failed worker's grant and ARM.
            return {"action": "CONTROLLER_EXITED", "session": key,
                    "exit_code": self._child_exit_code}
        if key == self._session_key:
            return {"action": "UNCHANGED", "session": key}
        self._stop_child()
        self._session_key = key
        if session is None:
            return {"action": "CONTROLLER_STOPPED", "session": None}
        self._start(session)
        self._failed_session = None
        self._child_exit_code = None
        return {"action": "CONTROLLER_STARTED", "session": key,
                "mode": "SUPERVISED_ACTIVE" if self.active else "SHADOW_ONLY"}

    def close(self) -> None:
        self._stop_child()
        self._session_key = None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dashboard-url", default="http://127.0.0.1:8090")
    parser.add_argument("--device-id", default="coldguard-001")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--active", action="store_true")
    parser.add_argument("--monitor-only", action="store_true")
    parser.add_argument("--controller-script", type=Path)
    parser.add_argument("--session-file", type=Path)
    parser.add_argument("--report-dir", type=Path)
    parser.add_argument("--grant-file", type=Path)
    parser.add_argument("--clear-dir", type=Path)
    parser.add_argument("--interval-s", type=float, default=0.5)
    args = parser.parse_args(argv)
    if not args.watch:
        # The dashboard is display data and cannot implement the trusted lease.
        print(json.dumps({"verdict": "TRUSTED_BOOT_AUTHORITY_REQUIRED"}))
        return 1
    required = (args.controller_script, args.session_file, args.report_dir,
                args.grant_file, args.clear_dir)
    if any(value is None for value in required):
        parser.error("--watch requires controller/session/report/grant/clear paths")
    if args.interval_s <= 0:
        parser.error("--interval-s must be positive")
    supervisor = ControllerSupervisor(
        controller_script=args.controller_script, session_file=args.session_file,
        device_id=args.device_id, dashboard_url=args.dashboard_url,
        report_dir=args.report_dir, grant_file=args.grant_file,
        clear_dir=args.clear_dir, active=args.active, interval_s=args.interval_s,
        monitor_only=args.monitor_only,
    )
    try:
        while True:
            print(json.dumps(supervisor.tick()), flush=True)
            sleep(args.interval_s)
    except KeyboardInterrupt:
        return 0
    finally:
        supervisor.close()


if __name__ == "__main__":
    raise SystemExit(main())
