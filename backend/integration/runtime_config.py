"""Repository-relative runtime configuration and stable USB serial binding."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_ROOT = REPO_ROOT / "runtime" / "controller"
DEFAULT_SERIAL_HINT = "303A"
DEFAULTS = {
    "serial_port": "",
    "serial_hint": DEFAULT_SERIAL_HINT,
    "broker_host": "127.0.0.1",
    "broker_port": 18830,
    "backend_port": 8000,
    "dashboard_port": 8090,
    "postgres_port": 54329,
    "device_id": "coldguard-001",
    "require_clock_check": True,
    "demo_mode": "SAFE_SHADOW",
    "supervised_profile": "TEC200",
}


class SerialBindingError(OSError):
    pass


@dataclass
class RuntimeConfig:
    serial_port: str = ""
    serial_hint: str = DEFAULT_SERIAL_HINT
    broker_host: str = "127.0.0.1"
    broker_port: int = 18830
    backend_port: int = 8000
    dashboard_port: int = 8090
    postgres_port: int = 54329
    device_id: str = "coldguard-001"
    require_clock_check: bool = True
    demo_mode: str = "SAFE_SHADOW"
    supervised_profile: str = "TEC200"
    sources: dict = field(default_factory=dict)


def _config_paths() -> list[Path]:
    paths: list[Path] = []
    override = os.environ.get("COLDGUARD_RUNTIME_CONFIG")
    if override:
        paths.append(Path(override))
    paths.append(REPO_ROOT / "runtime-config.json")
    return paths


def _apply_file(config: RuntimeConfig, sources: dict) -> None:
    for path in _config_paths():
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            sources["file"] = f"unreadable: {path}"
            break
        if data:
            if type(data) is not dict:
                sources["file"] = f"invalid: {path}"
                break
            _apply_mapping(config, data, "file", sources)
            sources["file_path"] = str(path)
            break


def _apply_mapping(config: RuntimeConfig, data: dict, source: str, sources: dict) -> None:
    for key in ("serial_port", "serial_hint", "broker_host", "device_id",
                "demo_mode", "supervised_profile"):
        if data.get(key):
            setattr(config, key, str(data[key]))
            sources.setdefault(source, []).append(key)
    for key in ("broker_port", "backend_port", "dashboard_port", "postgres_port"):
        if data.get(key) is not None:
            setattr(config, key, int(data[key]))
            sources.setdefault(source, []).append(key)
    if data.get("require_clock_check") is not None:
        config.require_clock_check = bool(data["require_clock_check"])
        sources.setdefault(source, []).append("require_clock_check")


def _apply_env(config: RuntimeConfig, sources: dict) -> None:
    mapping = (
        ("COLDGUARD_SERIAL_PORT", "serial_port"),
        ("COLDGUARD_SERIAL_HINT", "serial_hint"),
        ("COLDGUARD_BROKER_HOST", "broker_host"),
        ("COLDGUARD_DEVICE_ID", "device_id"),
        ("COLDGUARD_DEMO_MODE", "demo_mode"),
        ("COLDGUARD_SUPERVISED_PROFILE", "supervised_profile"),
        ("COLDGUARD_BROKER_PORT", "broker_port"),
        ("COLDGUARD_BACKEND_PORT", "backend_port"),
        ("COLDGUARD_DASHBOARD_PORT", "dashboard_port"),
        ("COLDGUARD_POSTGRES_PORT", "postgres_port"),
    )
    for env_key, attr in mapping:
        value = os.environ.get(env_key)
        if value:
            setattr(config, attr, type(getattr(config, attr))(value))
            sources.setdefault("env", []).append(env_key)


def resolve_runtime_config() -> RuntimeConfig:
    config = RuntimeConfig()
    _apply_file(config, config.sources)
    _apply_env(config, config.sources)
    mode = config.demo_mode.upper()
    if mode not in ("SAFE_SHADOW", "SUPERVISED_ACTIVE"):
        raise ValueError("demo_mode must be SAFE_SHADOW or SUPERVISED_ACTIVE")
    config.demo_mode = mode
    if config.supervised_profile not in ("TEC200", "TEC1000"):
        raise ValueError("supervised_profile must be TEC200 or TEC1000")
    if config.demo_mode == "SUPERVISED_ACTIVE" and config.supervised_profile != "TEC1000":
        raise ValueError("SUPERVISED_ACTIVE requires the continuous TEC1000 profile")
    for name in ("broker_port", "backend_port", "dashboard_port", "postgres_port"):
        if not 1 <= getattr(config, name) <= 65535:
            raise ValueError(f"{name} must be within 1..65535")
    return config


def select_serial_port(config: RuntimeConfig | None = None) -> dict:
    """Identity-based device selection. Returns
    ``{'port': name|None, 'reason': token, 'candidate': description|None}``."""
    cfg = config or resolve_runtime_config()
    if cfg.serial_port:
        return {"port": cfg.serial_port, "reason": "EXPLICIT", "candidate": None}
    try:
        from serial.tools import list_ports
    except ImportError:  # pyserial is a backend dependency; never arrive here live
        return {"port": None, "reason": "PYserial_MISSING", "candidate": None}
    ports = [p for p in list_ports.comports()]
    usb_ports = [p for p in ports if "USB" in (p.hwid or "").upper()
                 or "COM" in (p.device or "").upper()]
    hint = (cfg.serial_hint or DEFAULT_SERIAL_HINT).upper()
    matches = []
    for port in ports:
        haystack = " ".join(filter(None, [port.description, port.serial_number,
                                          port.hwid, port.manufacturer])).upper()
        if hint in haystack:
            matches.append(port)
    if len(matches) == 1:
        return {"port": matches[0].device, "reason": "IDENTITY_MATCH",
                "candidate": matches[0].description}
    if len(matches) > 1:
        names = ", ".join(sorted({port.device for port in matches}))
        return {"port": None, "reason": "IDENTITY_AMBIGUOUS", "candidate": names}
    if len(usb_ports) == 1:
        return {"port": usb_ports[0].device, "reason": "ONLY_USB",
                "candidate": usb_ports[0].description}
    # Fail PRECISELY instead of guessing: a wrong serial port is a wrong
    # device, and a wrong device must never anchor time or accept commands.
    names = ", ".join(sorted({p.device for p in ports})) or "none"
    return {"port": None, "reason": "IDENTITY_NOT_FOUND", "candidate": names}


def _vid_pid(port) -> tuple[int, int] | None:
    vid, pid = getattr(port, "vid", None), getattr(port, "pid", None)
    if type(vid) is int and type(pid) is int:
        return vid, pid
    match = re.search(r"VID:PID=([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})", port.hwid or "")
    return (int(match.group(1), 16), int(match.group(2), 16)) if match else None


def usb_identity(port) -> dict:
    pair = _vid_pid(port)
    serial = getattr(port, "serial_number", None) or getattr(port, "location", None)
    if pair is None or type(serial) is not str or not serial.strip():
        raise SerialBindingError("stable USB identity requires VID/PID and serial/location")
    vid, pid = pair
    stable = f"{vid:04x}:{pid:04x}:{serial.strip()}"
    return {"usb_device": stable, "vid": vid, "pid": pid, "serial": serial.strip()}


def resolve_usb_binding(port_name: str, expected: str | dict | None = None) -> dict:
    """Resolve and optionally fence the USB identity currently attached to a COM name."""
    if type(port_name) is not str or not port_name.strip():
        raise SerialBindingError("serial port is required")
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise SerialBindingError("pyserial is required for USB binding") from exc
    matches = [p for p in list_ports.comports() if p.device.lower() == port_name.lower()]
    if len(matches) != 1:
        raise SerialBindingError(f"serial port {port_name!r} is absent or ambiguous")
    identity = usb_identity(matches[0])
    expected_value = expected.get("usb_device") if isinstance(expected, dict) else expected
    if expected_value is not None and expected_value != identity["usb_device"]:
        raise SerialBindingError("USB identity changed on the selected serial port")
    return {"port": matches[0].device, **identity, "reason": "USB_BOUND"}


def runtime_paths() -> dict[str, Path]:
    return {
        "root": RUNTIME_ROOT,
        "logs": RUNTIME_ROOT / "logs",
        "session": RUNTIME_ROOT / "session.json",
        "connection": RUNTIME_ROOT / "gateway-connection.json",
        "pids": RUNTIME_ROOT / "stack-pids.json",
        "arm": RUNTIME_ROOT / "arm-intent.json",
        "setpoint": RUNTIME_ROOT / "setpoint-desired.json",
        "grant": RUNTIME_ROOT / "supervisor-grant.json",
        "clear": RUNTIME_ROOT / "fault-clear",
        "ai": RUNTIME_ROOT / "ai-controller",
    }


def atomic_json(path: Path, value: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=True)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def mqtt_role_credentials(env: Mapping[str, str], role: str) -> tuple[str, str]:
    """Keep each role's username and password from the same configuration source."""
    for prefix in (f"COLDGUARD_MQTT_{role}", f"MQTT_{role}"):
        username = env.get(f"{prefix}_USERNAME", "")
        password = env.get(f"{prefix}_PASSWORD", "")
        if username or password:
            return username, password
    return "", ""


_PLATFORM_ENV = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "VIRTUAL_ENV",
    "PYTHONUTF8", "PYTHONIOENCODING", "PYTHONUNBUFFERED", "PYTHONLEGACYWINDOWSSTDIO",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
})
_DATABASE_ENV = {"DATABASE_URL", "PGSSLCERT", "PGSSLKEY", "PGSSLROOTCERT"}
_ROLE_ENV = {
    "backend": _DATABASE_ENV | {
        "COLDGUARD_PROFILE", "COLDGUARD_MQTT_STARTUP_RETRIES",
        "COLDGUARD_MQTT_STARTUP_RETRY_S", "MQTT_TLS_CA",
    },
    "dashboard": _DATABASE_ENV | {
        "CG_OPERATOR_TOKEN", "CG_ARM_OPERATOR_TOKEN", "CG_CLEAR_OPERATOR_TOKEN",
        "CG_EVENTS_FILE", "CG_INTERLOCK_LABEL",
        "COLDGUARD_DEMO_MODEL_DIR", "COLDGUARD_DEMO_MODEL_VERSION",
    },
    "gateway": {
        "COLDGUARD_SYNC_PERIOD_S", "COLDGUARD_NTP_HOSTS",
        "COLDGUARD_HOST_CLOCK_TOLERANCE_S", "COLDGUARD_CLOCK_RECHECK_S",
    },
    "watcher": set(),
    "controller": {"CG_EXPECTED_BOOT_ID"},
    "safe-off": _DATABASE_ENV | {"MQTT_COMMAND_PASSWORD"},
}


def runtime_environment(
    config: RuntimeConfig, role: str, *, controller_active: bool | None = None,
) -> dict[str, str]:
    """Build only the platform, configuration and credentials a child consumes."""
    if controller_active is None:
        controller_active = config.demo_mode == "SUPERVISED_ACTIVE"
    passthrough = _PLATFORM_ENV | _ROLE_ENV[role]
    if role in {"watcher", "controller"} and controller_active:
        # The watcher delegates these inputs to its supervised controller.
        passthrough |= _DATABASE_ENV | {"MQTT_COMMAND_PASSWORD"}
    env = {key: value for key, value in os.environ.items() if key.upper() in passthrough}
    paths = runtime_paths()
    env.update({
        "COLDGUARD_RUNTIME_ROOT": str(paths["root"]),
        "COLDGUARD_SESSION_FILE": str(paths["session"]),
        "COLDGUARD_CONNECTION_FILE": str(paths["connection"]),
        "COLDGUARD_ARM_INTENT_FILE": str(paths["arm"]),
        "COLDGUARD_SETPOINT_FILE": str(paths["setpoint"]),
        "COLDGUARD_SUPERVISOR_GRANT_FILE": str(paths["grant"]),
        "COLDGUARD_CLEAR_STATE_DIR": str(paths["clear"]),
        "COLDGUARD_AI_REPORT_DIR": str(paths["ai"]),
        "COLDGUARD_DEVICE_ID": config.device_id,
        "COLDGUARD_BROKER_HOST": config.broker_host,
        "COLDGUARD_BROKER_PORT": str(config.broker_port),
        "COLDGUARD_BACKEND_PORT": str(config.backend_port),
        "COLDGUARD_DASHBOARD_PORT": str(config.dashboard_port),
        "COLDGUARD_POSTGRES_PORT": str(config.postgres_port),
        "COLDGUARD_DEMO_MODE": config.demo_mode,
        "COLDGUARD_SUPERVISED_PROFILE": config.supervised_profile,
        "CG_BACKEND_URL": f"http://127.0.0.1:{config.backend_port}",
        "CG_DASHBOARD_PORT": str(config.dashboard_port),
        "CG_DEVICE_ID": config.device_id,
        "CG_AI_STATUS_FILE": str(paths["ai"] / "ai-controller-status.json"),
        "CG_SETPOINT_FILE": str(paths["setpoint"]),
        "CG_ARM_INTENT_FILE": str(paths["arm"]),
        "CG_CLEAR_STATE_DIR": str(paths["clear"]),
        "MQTT_HOST": config.broker_host,
        "MQTT_PORT": str(config.broker_port),
        "PYTHONPATH": os.pathsep.join([
            str(REPO_ROOT / "backend"),
            str(REPO_ROOT / "backend" / "src"),
            str(REPO_ROOT / "backend" / "scripts"),
        ]),
    })
    if role == "gateway":
        env["COLDGUARD_SERIAL_PORT"] = config.serial_port
        env["COLDGUARD_SERIAL_HINT"] = config.serial_hint
    if role in {"backend", "dashboard", "gateway"}:
        principal = "DEVICE" if role == "gateway" else "INGEST"
        username, password = mqtt_role_credentials(os.environ, principal)
        # Keep this principal's alias for the second resolution inside the launcher.
        env[f"COLDGUARD_MQTT_{principal}_USERNAME"] = username
        env[f"COLDGUARD_MQTT_{principal}_PASSWORD"] = password
        prefix = "CG_DASHBOARD_MQTT" if role == "dashboard" else "MQTT"
        env[f"{prefix}_USERNAME"] = username
        env[f"{prefix}_PASSWORD"] = password
    if role == "backend":
        env.update(
            COLDGUARD_MQTT_INGEST="true",
            COLDGUARD_MQTT_ACK_INGEST="true",
            COLDGUARD_RECONCILE_COMMANDS="true",
        )
    return env
