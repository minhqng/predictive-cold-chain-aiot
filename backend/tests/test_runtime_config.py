"""Leader portable runtime: config precedence + identity-based serial select.

ColdGuard must run unmodified on a different demo host: every endpoint is
configuration (env > portable runtime-config.json > shipped defaults) and
the device port is chosen by USB identity, never a hardcoded name.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from integration.runtime_config import (  # noqa: E402
    RuntimeConfig, resolve_runtime_config, select_serial_port,
)


def test_defaults_match_the_current_environment_ports():
    cfg = resolve_runtime_config()
    assert cfg.broker_port == 18830
    assert cfg.postgres_port == 54329
    assert cfg.backend_port == 8000
    assert cfg.device_id == "coldguard-001"
    assert cfg.require_clock_check is True


def test_env_overrides_every_default(monkeypatch):
    monkeypatch.setenv("COLDGUARD_SERIAL_PORT", "COM17")
    monkeypatch.setenv("COLDGUARD_BROKER_PORT", "28830")
    monkeypatch.setenv("COLDGUARD_DEVICE_ID", "coldguard-002")
    monkeypatch.setenv("COLDGUARD_POSTGRES_PORT", "55329")
    cfg = resolve_runtime_config()
    assert cfg.serial_port == "COM17"
    assert cfg.broker_port == 28830
    assert cfg.device_id == "coldguard-002"
    assert cfg.postgres_port == 55329


def test_config_file_between_env_and_defaults(monkeypatch, tmp_path):
    cfg_file = tmp_path / "runtime-config.json"
    cfg_file.write_text('{"broker_port": 38830, "device_id": "cg-x"}', encoding="utf-8")
    monkeypatch.setenv("COLDGUARD_RUNTIME_CONFIG", str(cfg_file))
    # env wins over the file, file wins over defaults:
    monkeypatch.delenv("COLDGUARD_BROKER_PORT", raising=False)
    monkeypatch.setenv("COLDGUARD_DEVICE_ID", "cg-env")
    cfg = resolve_runtime_config()
    assert cfg.broker_port == 38830
    assert cfg.device_id == "cg-env"


class FakePort:
    def __init__(self, device, description="", hwid="", serial_number="", manufacturer=""):
        self.device = device
        self.description = description
        self.hwid = hwid
        self.serial_number = serial_number
        self.manufacturer = manufacturer


def fake_ports(monkeypatch, ports):
    from serial.tools import list_ports as _lp

    class FakeList:
        @staticmethod
        def comports():
            return ports

    monkeypatch.setattr(_lp, "comports", FakeList.comports)


def test_serial_select_matches_the_s3_identity_not_the_port_name(monkeypatch):
    fake_ports(monkeypatch, [
        FakePort("COM10", description="Arduino Uno", hwid="USB VID:PID=2341:0043"),
        FakePort("COM7",  description="USB Serial Device (COM7)",
                 hwid="USB VID:PID=303A:1001 SER=54:32:04"),
    ])
    cfg = RuntimeConfig()  # default hint: the Espressif VID the S3 enumerates under
    assert "303A" in "USB VID:PID=303A:1001".upper()
    result = select_serial_port(cfg)
    assert result["port"] == "COM7", result


def test_serial_select_hint_matches_description(monkeypatch):
    fake_ports(monkeypatch, [
        FakePort("COM4", description="USB Serial Device (COM4)"),
    ])
    monkeypatch.setenv("COLDGUARD_SERIAL_HINT", "USB Serial")
    cfg = resolve_runtime_config()
    assert select_serial_port(cfg)["port"] == "COM4"


def test_serial_select_refuses_to_guess_among_many(monkeypatch):
    """No hint, several USB ports: it must name the conflict instead of
    picking a device that may be someone else's (a wrong port is a wrong
    device, and a wrong device must never anchor time)."""
    fake_ports(monkeypatch, [
        FakePort("COM5", description="USB Serial A"),
        FakePort("COM9", description="USB Serial B"),
    ])
    result = select_serial_port(RuntimeConfig(serial_hint="NO-SUCH-ID"))
    assert result["port"] is None
    assert result["reason"] == "IDENTITY_NOT_FOUND"
    assert "COM5" in result["candidate"] and "COM9" in result["candidate"]


def test_serial_select_explicit_name_beats_everything(monkeypatch):
    fake_ports(monkeypatch, [FakePort("COM20", description="USB X")])
    cfg = RuntimeConfig(serial_port="COM4")
    assert select_serial_port(cfg) == {"port": "COM4", "reason": "EXPLICIT",
                                       "candidate": None}


def test_usb_binding_uses_vid_pid_and_serial_not_Com_name(monkeypatch):
    from integration.runtime_config import resolve_usb_binding, usb_identity

    fake_ports(monkeypatch, [FakePort(
        "COM7", hwid="USB VID:PID=303A:1001", serial_number="54:32:04")])
    identity = usb_identity(FakePort(
        "COM7", hwid="USB VID:PID=303A:1001", serial_number="54:32:04"))
    assert identity["usb_device"] == "303a:1001:54:32:04"
    assert resolve_usb_binding("COM7")["usb_device"] == identity["usb_device"]
    assert resolve_usb_binding("COM7", identity)["port"] == "COM7"


def test_serial_select_refuses_multiple_identity_matches(monkeypatch):
    fake_ports(monkeypatch, [
        FakePort("COM7", hwid="USB VID:PID=303A:1001", serial_number="one"),
        FakePort("COM8", hwid="USB VID:PID=303A:1001", serial_number="two"),
    ])
    result = select_serial_port(RuntimeConfig())
    assert result["port"] is None
    assert result["reason"] == "IDENTITY_AMBIGUOUS"
    assert "COM7" in result["candidate"] and "COM8" in result["candidate"]


def test_usb_binding_refuses_changed_or_incomplete_identity(monkeypatch):
    from integration.runtime_config import SerialBindingError, resolve_usb_binding, usb_identity

    fake_ports(monkeypatch, [FakePort(
        "COM7", hwid="USB VID:PID=303A:1001", serial_number="54:32:04")])
    with pytest.raises(SerialBindingError, match="changed"):
        resolve_usb_binding("COM7", "303a:1001:other")
    with pytest.raises(SerialBindingError, match="serial/location"):
        usb_identity(FakePort("COM7", hwid="USB VID:PID=303A:1001"))


def test_runtime_environment_is_candidate_relative_and_has_no_demo_app_path(monkeypatch):
    from integration.runtime_config import runtime_environment

    monkeypatch.setenv("DATABASE_URL", "postgresql://disposable/test")
    monkeypatch.setenv("COLDGUARD_MQTT_DEVICE_USERNAME", "device-user")
    monkeypatch.setenv("COLDGUARD_MQTT_DEVICE_PASSWORD", "device-password")
    monkeypatch.setenv("COLDGUARD_MQTT_INGEST_USERNAME", "ingest-user")
    monkeypatch.setenv("COLDGUARD_MQTT_INGEST_PASSWORD", "ingest-password")
    env = runtime_environment(RuntimeConfig(), "gateway")
    assert "ColdGuard-Demo-Portable" not in env["PYTHONPATH"]
    assert Path(env["PYTHONPATH"].split(os.pathsep)[0]) == Path(__file__).resolve().parents[1]
    assert env["COLDGUARD_DEMO_MODE"] == "SAFE_SHADOW"
    assert env["MQTT_USERNAME"] == "device-user"
    dashboard = runtime_environment(RuntimeConfig(), "dashboard")
    assert dashboard["CG_DASHBOARD_MQTT_USERNAME"] == "ingest-user"
    assert dashboard["CG_DASHBOARD_MQTT_PASSWORD"] == "ingest-password"


@pytest.mark.parametrize(("role", "active", "allowed"), [
    ("backend", False, {"DATABASE_URL", "ingest"}),
    ("dashboard", False, {"DATABASE_URL", "ingest", "CG_OPERATOR_TOKEN", "CG_ARM_OPERATOR_TOKEN",
                          "CG_CLEAR_OPERATOR_TOKEN"}),
    ("gateway", True, {"device"}),
    ("watcher", False, set()),
    ("watcher", True, {"DATABASE_URL", "MQTT_COMMAND_PASSWORD"}),
    ("controller", False, set()),
    ("controller", True, {"DATABASE_URL", "MQTT_COMMAND_PASSWORD"}),
    ("safe-off", False, {"DATABASE_URL", "MQTT_COMMAND_PASSWORD"}),
])
def test_child_environment_only_inherits_its_credential_principals(monkeypatch, role, active, allowed):
    from integration.runtime_config import runtime_environment

    credential_values = {
        "DATABASE_URL": "DATABASE_URL",
        "COLDGUARD_MQTT_DEVICE_USERNAME": "device",
        "COLDGUARD_MQTT_DEVICE_PASSWORD": "device",
        "MQTT_INGEST_USERNAME": "ingest",
        "MQTT_INGEST_PASSWORD": "ingest",
        "MQTT_COMMAND_PASSWORD": "MQTT_COMMAND_PASSWORD",
        "CG_OPERATOR_TOKEN": "CG_OPERATOR_TOKEN",
        "CG_ARM_OPERATOR_TOKEN": "CG_ARM_OPERATOR_TOKEN",
        "CG_CLEAR_OPERATOR_TOKEN": "CG_CLEAR_OPERATOR_TOKEN",
        "MQTT_USERNAME": "generic",
        "MQTT_PASSWORD": "generic",
        "POSTGRES_PASSWORD": "unneeded-postgres-password",
        "MOSQUITTO_DEVICE_PASSWORD": "unneeded-broker-provisioning",
        "GITHUB_TOKEN": "unrelated-token",
    }
    monkeypatch.delenv("COLDGUARD_MQTT_INGEST_USERNAME", raising=False)
    monkeypatch.delenv("COLDGUARD_MQTT_INGEST_PASSWORD", raising=False)
    for name, value in credential_values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SYSTEMROOT", "fixture-windows")
    monkeypatch.setenv("PATH", "fixture-tools")
    monkeypatch.setenv("PYTHONPATH", "foreign-pythonpath")
    config = RuntimeConfig(
        demo_mode="SUPERVISED_ACTIVE" if active else "SAFE_SHADOW",
        supervised_profile="TEC1000" if active else "TEC200",
    )
    environment = runtime_environment(config, role)
    assert set(environment.values()) & set(credential_values.values()) == allowed
    assert environment["SYSTEMROOT"] == "fixture-windows"
    assert environment["PATH"] == "fixture-tools"
    assert "foreign-pythonpath" not in environment["PYTHONPATH"]


def test_active_config_requires_continuous_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("COLDGUARD_DEMO_MODE", "SUPERVISED_ACTIVE")
    monkeypatch.setenv("COLDGUARD_SUPERVISED_PROFILE", "TEC200")
    with pytest.raises(ValueError, match="TEC1000"):
        resolve_runtime_config()
