"""ColdGuard candidate runtime: setup, ordered start, Safe OFF and shutdown."""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import time
import urllib.request

from integration.runtime_config import (
    atomic_json, mqtt_role_credentials, resolve_runtime_config, runtime_environment, runtime_paths,
    select_serial_port,
)

SERVICE_SCRIPTS = {
    "backend": "launch_backend.py",
    "gateway": "launch_gateway.py",
    "dashboard": "launch_dashboard.py",
    "watcher": "launch_session_watcher.py",
}
GATEWAY_START_TIMEOUT_S = 45


def log(message: str) -> None:
    print(message, flush=True)


def listening(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def http_ok(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def wait_for(predicate, timeout_s: float, interval_s: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return False


def _check_running(processes: dict[str, subprocess.Popen]) -> None:
    for role, process in processes.items():
        exit_code = process.poll()
        if exit_code is not None:
            raise RuntimeError(f"{role} exited during startup (code {exit_code})")


def _wait_until_ready(processes, predicate, timeout_s: float, requirement: str) -> None:
    def ready():
        _check_running(processes)
        return predicate()

    if not wait_for(ready, timeout_s):
        _check_running(processes)
        raise RuntimeError(f"{requirement} timeout")
    _check_running(processes)


def _gateway_ready(session_path: Path, device_id: str, started_at: datetime) -> bool:
    from scripts.watch_gateway_session import read_gateway_session

    session = read_gateway_session(session_path, device_id)
    if session is None or type(session.get("captured_at")) is not str:
        return False
    try:
        captured_at = datetime.fromisoformat(session["captured_at"])
    except ValueError:
        return False
    return captured_at.tzinfo is not None and started_at <= captured_at <= datetime.now(timezone.utc)


def _spawn(script: str, config, role: str, extra: list[str] | None = None) -> subprocess.Popen:
    paths = runtime_paths()
    paths["logs"].mkdir(parents=True, exist_ok=True)
    stdout = (paths["logs"] / f"{role}-stdout.log").open("ab")
    stderr = (paths["logs"] / f"{role}-stderr.log").open("ab")
    try:
        return subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name(script)), *(extra or [])],
            env=runtime_environment(config, role), stdin=subprocess.DEVNULL,
            stdout=stdout, stderr=stderr,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    finally:
        stdout.close()
        stderr.close()


def _process_command(pid: int) -> str | None:
    """Return the command line or None when the recorded PID is absent."""
    if os.name != "nt":
        raise OSError("recorded process inspection requires Windows")
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "$ErrorActionPreference='Stop'; "
         f"$process=Get-CimInstance Win32_Process -Filter 'ProcessId={pid}'; "
         "if ($null -eq $process) { '[absent]' } else { $process.CommandLine }"],
        capture_output=True, text=True, timeout=10,
    )
    command = result.stdout.strip()
    if result.returncode != 0 or not command:
        raise OSError("could not inspect recorded process")
    return None if command == "[absent]" else command


def _matches_service(record: dict) -> bool:
    pid = record.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    script = record.get("script")
    if script not in SERVICE_SCRIPTS.values():
        return False
    command = _process_command(pid)
    if command is None:
        return False
    try:
        argv = shlex.split(command, posix=False)
    except ValueError:
        return False
    expected_path = str(Path(__file__).resolve().with_name(script))
    return len(argv) > 1 and argv[1].strip('"').casefold() == expected_path.casefold()


def _terminate(record: dict) -> bool:
    try:
        if not _matches_service(record):
            # The PID disappeared or was reused. Leave the current process alone.
            return True
        process = subprocess.Popen(["taskkill", "/PID", str(record["pid"]), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return process.wait(timeout=10) == 0 or not _matches_service(record)
    except (OSError, subprocess.TimeoutExpired):
        return False


def _load_pids() -> dict:
    try:
        value = json.loads(runtime_paths()["pids"].read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _stop_records(records: dict, processes: dict | None = None) -> list[str]:
    warnings: list[str] = []
    for role in ("watcher", "gateway", "dashboard", "backend"):
        record = records.get(role)
        process = processes.get(role) if processes is not None else None
        if process is not None and process.poll() is not None:
            continue
        if isinstance(record, dict) and not _terminate(record):
            warnings.append(role)
    return warnings


def _record_cleanup(paths: dict, records: dict, pending: list[str]) -> bool:
    try:
        if "gateway" in records and "gateway" not in pending:
            paths["session"].unlink(missing_ok=True)
            paths["connection"].unlink(missing_ok=True)
        if pending:
            atomic_json(paths["pids"], {role: records[role] for role in pending})
        else:
            paths["pids"].unlink(missing_ok=True)
    except OSError as exc:
        log(f"Runtime state cleanup failed: {type(exc).__name__}")
        return False
    return True


def _missing_runtime_credentials(*, gateway: bool) -> list[str]:
    missing = []
    if not os.environ.get("DATABASE_URL", "").strip():
        missing.append("DATABASE_URL")
    roles = [("INGEST", "backend-ingest")]
    if gateway:
        roles.append(("DEVICE", "device-coldguard-001"))
        if not os.environ.get("MQTT_COMMAND_PASSWORD"):
            missing.append("MQTT_COMMAND_PASSWORD")
    for role, expected_user in roles:
        user, password = mqtt_role_credentials(os.environ, role)
        if user != expected_user or not password:
            missing.append(f"COLDGUARD_MQTT_{role}_USERNAME/PASSWORD for {expected_user}")
    return missing


def cmd_setup(config) -> int:
    paths = runtime_paths()
    paths["logs"].mkdir(parents=True, exist_ok=True)
    paths["ai"].mkdir(parents=True, exist_ok=True)
    paths["clear"].mkdir(parents=True, exist_ok=True)
    if not paths["arm"].exists():
        atomic_json(paths["arm"], {
            "armed": False, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": "OPERATOR_INTENT", "actor": "OPERATOR",
            "physical_authority": "NONE", "actuation": "NONE",
        })
    if not paths["setpoint"].exists():
        atomic_json(paths["setpoint"], {
            "setpoint_c": 22.0, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": "OPERATOR_DESIRED",
        })
    missing = _missing_runtime_credentials(gateway=True)
    if missing:
        log("SETUP_INCOMPLETE — missing environment: " + ", ".join(missing))
        return 2
    log("SETUP COMPLETE — runtime paths initialized; no serial or device command was opened")
    return 0


def cmd_start(config, *, no_gateway: bool = False, auth_recovery: bool = False) -> int:
    paths = runtime_paths()
    if config.demo_mode == "SUPERVISED_ACTIVE" and config.supervised_profile != "TEC1000":
        log("BLOCKED: SUPERVISED_ACTIVE requires the continuous TEC1000 profile")
        return 2
    missing = _missing_runtime_credentials(gateway=not no_gateway)
    if missing:
        log("BLOCKED: missing or invalid environment: " + ", ".join(missing))
        return 2
    try:
        if any(isinstance(record, dict) and _matches_service(record)
               for record in _load_pids().values()):
            log("BLOCKED: a recorded runtime process is still running; stop it before starting")
            return 1
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"BLOCKED: recorded runtime process inspection failed: {type(exc).__name__}")
        return 1
    for name, port in (("backend", config.backend_port), ("dashboard", config.dashboard_port)):
        if listening(port):
            log(f"BLOCKED: {name} port {port} is already in use")
            return 1
    for name, port in (("postgres", config.postgres_port), ("broker", config.broker_port)):
        if not listening(port):
            log(f"BLOCKED: disposable/provisioned {name} is not listening on {port}")
            return 1
    if not no_gateway:
        selection = select_serial_port(config)
        if not selection.get("port"):
            log(f"BLOCKED: serial identity selection failed: {selection['reason']}")
            return 1
        config.serial_port = selection["port"]
    records: dict = {}
    processes: dict[str, subprocess.Popen] = {}

    def spawn(role: str, *, child_config=config, extra=None) -> None:
        script = SERVICE_SCRIPTS[role]
        process = _spawn(script, child_config, role, extra)
        processes[role] = process
        records[role] = {"pid": process.pid, "script": script}

    try:
        spawn("backend")
        _wait_until_ready(processes, lambda: http_ok(f"http://127.0.0.1:{config.backend_port}/health"),
                          45, "backend health")
        if not no_gateway:
            extra = ["--reconnect"]
            if config.demo_mode == "SUPERVISED_ACTIVE":
                extra += ["--dashboard-ai", "--supervisor-grant-file", str(paths["grant"])]
            if auth_recovery:
                extra.append("--auth-recovery")
            gateway_started_at = datetime.now(timezone.utc)
            spawn("gateway", extra=extra)
        spawn("dashboard")
        _wait_until_ready(processes, lambda: http_ok(f"http://127.0.0.1:{config.dashboard_port}/"),
                          30, "dashboard health")
        if no_gateway:
            spawn("watcher", child_config=replace(config, demo_mode="SAFE_SHADOW"),
                  extra=["--monitor-only"])
        else:
            _wait_until_ready(
                processes, lambda: _gateway_ready(paths["session"], config.device_id, gateway_started_at),
                GATEWAY_START_TIMEOUT_S, "gateway authenticated session readiness",
            )
            spawn("watcher")
        _check_running(processes)
        atomic_json(paths["pids"], records)
    except (Exception, KeyboardInterrupt) as exc:
        pending = _stop_records(records, processes)
        _record_cleanup(paths, records, pending)
        log(f"START FAILED: {type(exc).__name__}: {exc}")
        if pending:
            log("START CLEANUP INCOMPLETE — " + ", ".join(pending))
        return 1
    log(f"START COMPLETE — mode={config.demo_mode}; dashboard=http://127.0.0.1:{config.dashboard_port}/")
    return 0


def cmd_stop(config) -> int:
    paths = runtime_paths()
    records = _load_pids()
    # Stop the controller owner before requesting OFF so it cannot renew an AI lease.
    warnings = _stop_records({"watcher": records["watcher"]}) if "watcher" in records else []
    electrically_verified = None
    if isinstance(records.get("gateway"), dict):
        try:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("launch_safe_off.py"))],
                env=runtime_environment(config, "safe-off"), capture_output=True, text=True, timeout=60,
            )
            if result.stdout.strip():
                log(result.stdout.strip())
            electrically_verified = result.returncode == 0
        except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            electrically_verified = False
            log(f"SAFE OFF unavailable: {type(exc).__name__}")
    warnings += _stop_records({role: record for role, record in records.items() if role != "watcher"})
    cleanup_ok = _record_cleanup(paths, records, warnings)
    if warnings or not cleanup_ok:
        suffix = ", ".join(warnings) if warnings else "runtime state"
        log("STOP INCOMPLETE — " + suffix)
    if electrically_verified is False:
        log("Electrical OFF NOT VERIFIED — treat the device as live until fresh current is zero")
        return 2
    if warnings or not cleanup_ok:
        return 1
    if electrically_verified is None:
        log("STOP COMPLETE — runtime processes stopped; no gateway was launched")
    else:
        log("STOP COMPLETE — Safe OFF electrically verified and runtime processes stopped")
    return 0


def cmd_status(config) -> int:
    records = _load_pids()
    for name, port in (("postgres", config.postgres_port), ("broker", config.broker_port),
                       ("backend", config.backend_port), ("dashboard", config.dashboard_port)):
        log(f"{name}: {'LISTENING' if listening(port) else 'down'} ({port})")
    for role, record in records.items():
        if isinstance(record, dict):
            log(f"{role}: pid={record.get('pid')} script={record.get('script')}")
    session = runtime_paths()["session"]
    if session.is_file():
        from scripts.watch_gateway_session import read_gateway_session

        value = read_gateway_session(session, config.device_id)
        if value is not None:
            log(f"session: connected={value.get('connected')} boot={value.get('boot_id')} epoch={value.get('epoch')}")
        else:
            log("session: no fresh authenticated gateway capture")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("setup", "start", "stop", "status"))
    parser.add_argument("--mode", choices=("SAFE_SHADOW", "SUPERVISED_ACTIVE"))
    parser.add_argument("--no-gateway", action="store_true")
    parser.add_argument("--auth-recovery", action="store_true")
    args = parser.parse_args(argv)
    config = resolve_runtime_config()
    if args.mode:
        config.demo_mode = args.mode
        if config.demo_mode == "SUPERVISED_ACTIVE":
            config.supervised_profile = "TEC1000"
    if args.action == "setup":
        return cmd_setup(config)
    if args.action == "start":
        return cmd_start(config, no_gateway=args.no_gateway, auth_recovery=args.auth_recovery)
    if args.action == "stop":
        return cmd_stop(config)
    return cmd_status(config)


if __name__ == "__main__":
    raise SystemExit(main())
