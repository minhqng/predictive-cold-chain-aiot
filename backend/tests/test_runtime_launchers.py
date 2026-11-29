from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from integration import launch_runtime as runtime
from integration.runtime_config import RuntimeConfig


@pytest.fixture
def credentials(monkeypatch):
    for name, value in {
        "DATABASE_URL": "postgresql+psycopg://fixture@127.0.0.1/disposable",
        "COLDGUARD_MQTT_INGEST_USERNAME": "backend-ingest",
        "COLDGUARD_MQTT_INGEST_PASSWORD": "fixture-ingest",
        "COLDGUARD_MQTT_DEVICE_USERNAME": "device-coldguard-001",
        "COLDGUARD_MQTT_DEVICE_PASSWORD": "fixture-device",
        "MQTT_COMMAND_PASSWORD": "fixture-command",
    }.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def paths(tmp_path, monkeypatch):
    value = {
        "root": tmp_path,
        "logs": tmp_path / "logs",
        "session": tmp_path / "session.json",
        "connection": tmp_path / "connection.json",
        "pids": tmp_path / "pids.json",
        "arm": tmp_path / "arm.json",
        "setpoint": tmp_path / "setpoint.json",
        "grant": tmp_path / "grant.json",
        "clear": tmp_path / "clear",
        "ai": tmp_path / "ai",
    }
    monkeypatch.setattr(runtime, "runtime_paths", lambda: value)
    return value


def test_setup_initializes_disarmed_repository_relative_state(paths, monkeypatch):
    for name in ("DATABASE_URL", "MQTT_USERNAME", "MQTT_PASSWORD",
                 "MQTT_COMMAND_PASSWORD", "MQTT_INGEST_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    assert runtime.cmd_setup(RuntimeConfig()) == 2
    assert json.loads(paths["arm"].read_text())["armed"] is False
    assert json.loads(paths["arm"].read_text())["physical_authority"] == "NONE"
    assert json.loads(paths["setpoint"].read_text())["setpoint_c"] == 22.0
    assert paths["logs"].is_dir() and paths["ai"].is_dir()


def test_active_start_requires_tec1000(paths):
    config = RuntimeConfig(demo_mode="SUPERVISED_ACTIVE", supervised_profile="TEC200")
    assert runtime.cmd_start(config, no_gateway=True) == 2


def test_default_launcher_composes_shadow_gateway_with_tec200(monkeypatch):
    from integration import launch_gateway as launcher

    captured = {}
    monkeypatch.setattr(launcher, "resolve_runtime_config", lambda: RuntimeConfig())
    monkeypatch.setattr(launcher, "runtime_environment", lambda config, role: {})
    monkeypatch.setattr(launcher, "select_serial_port", lambda config: {"port": "COM7"})
    monkeypatch.setattr(launcher, "resolve_usb_binding", lambda port: {
        "port": port, "usb_device": "303a:1001:serial", "vid": 0x303A,
        "pid": 0x1001, "serial": "serial",
    })
    def fake_gateway(argv):
        captured["argv"] = argv
        return 0

    monkeypatch.setattr(launcher, "gateway_main", fake_gateway)
    assert launcher.main([]) == 0
    argv = captured["argv"]
    assert argv[argv.index("--trial-profile") + 1] == "TEC200"
    assert "--dashboard-ai" not in argv and "--operator-console" not in argv


def test_ordered_start_without_gateway_uses_only_candidate_scripts(paths, monkeypatch, credentials):
    config = RuntimeConfig(demo_mode="SUPERVISED_ACTIVE", supervised_profile="TEC1000")
    monkeypatch.setattr(runtime, "listening", lambda port, host="127.0.0.1": port in (54329, 18830))
    monkeypatch.setattr(runtime, "http_ok", lambda *args, **kwargs: True)
    spawned = []

    def spawn(script, cfg, role, extra=None):
        if role == "watcher":
            assert cfg.demo_mode == "SAFE_SHADOW"
            assert extra == ["--monitor-only"]
        spawned.append((role, script, extra))
        return SimpleNamespace(pid=1000 + len(spawned), poll=lambda: None)

    monkeypatch.setattr(runtime, "_spawn", spawn)
    assert runtime.cmd_start(config, no_gateway=True) == 0
    assert [role for role, _, _ in spawned] == ["backend", "dashboard", "watcher"]
    records = json.loads(paths["pids"].read_text())
    assert set(records) == {"backend", "dashboard", "watcher"}
    assert all(record["script"].startswith("launch_") for record in records.values())


def test_gateway_start_adds_explicit_active_and_reconnect_flags(paths, monkeypatch, credentials):
    config = RuntimeConfig(demo_mode="SUPERVISED_ACTIVE", supervised_profile="TEC1000")
    monkeypatch.setattr(runtime, "listening", lambda port, host="127.0.0.1": port in (54329, 18830))
    monkeypatch.setattr(runtime, "http_ok", lambda *args, **kwargs: True)
    monkeypatch.setattr(runtime, "select_serial_port", lambda cfg: {"port": "COM7"})
    calls = []

    def spawn(script, cfg, role, extra=None):
        calls.append((role, extra))
        if role == "gateway":
            runtime.atomic_json(paths["session"], gateway_session())
        if role == "watcher":
            assert paths["session"].is_file()
        return SimpleNamespace(pid=2000 + len(calls), poll=lambda: None)

    monkeypatch.setattr(runtime, "_spawn", spawn)
    assert runtime.cmd_start(config, auth_recovery=True) == 0
    gateway = next(extra for role, extra in calls if role == "gateway")
    assert "--dashboard-ai" in gateway
    assert "--supervisor-grant-file" in gateway
    assert "--auth-recovery" in gateway and "--reconnect" in gateway
    assert [role for role, _ in calls] == ["backend", "gateway", "dashboard", "watcher"]


def gateway_session(**overrides):
    now = datetime.now(timezone.utc).isoformat()
    return {
        "schema": "coldguard.leader.gateway_session.v1",
        "connected": True,
        "authenticated": True,
        "device_id": "coldguard-001",
        "boot_id": "1234abcd",
        "capture_id": "capture",
        "epoch": 1,
        "usb_device": "303a:1001:serial",
        "captured_at": now,
        "updated_at": now,
        **overrides,
    }


@pytest.mark.parametrize("record", [
    {"captured_at": "2000-01-01T00:00:00+00:00"},
    {"captured_at": "broken"},
    {"captured_at": "2000-01-01T00:00:00"},
    {"updated_at": "2000-01-01T00:00:00+00:00"},
    {"device_id": "other"},
    {"connected": False},
    {"authenticated": False},
])
def test_gateway_readiness_rejects_invalid_or_old_capture(paths, record):
    started_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    runtime.atomic_json(paths["session"], gateway_session(**record))
    assert not runtime._gateway_ready(paths["session"], "coldguard-001", started_at)


@pytest.mark.parametrize(("exit_code", "stopped", "reason"), [
    (7, (1003, 1001), "gateway exited during startup (code 7)"),
    (None, (1002, 1003, 1001), "gateway authenticated session readiness timeout"),
])
def test_gateway_failure_cleans_partial_start_without_requesting_control(
    paths, monkeypatch, credentials, capsys, exit_code, stopped, reason,
):
    monkeypatch.setattr(runtime, "listening", lambda port: port in (54329, 18830))
    monkeypatch.setattr(runtime, "http_ok", lambda *args: True)
    monkeypatch.setattr(runtime, "select_serial_port", lambda cfg: {"port": "COM7"})
    monkeypatch.setattr(runtime, "wait_for", lambda predicate, timeout: predicate())
    monkeypatch.setattr(runtime.subprocess, "run", lambda *a, **k: pytest.fail("control request"))
    spawned = []
    actual_stops = []

    def spawn(script, cfg, role, extra=None):
        assert role != "watcher"
        spawned.append(role)
        if role == "gateway":
            runtime.atomic_json(paths["session"], gateway_session(authenticated=False))
            runtime.atomic_json(paths["connection"], {"connected": True})
        return SimpleNamespace(
            pid=1000 + len(spawned), poll=lambda: exit_code if role == "gateway" else None,
        )

    monkeypatch.setattr(runtime, "_spawn", spawn)
    monkeypatch.setattr(runtime, "_terminate", lambda record: actual_stops.append(record["pid"]) or True)
    assert runtime.cmd_start(RuntimeConfig()) == 1
    assert tuple(actual_stops) == stopped
    assert not any(paths[name].exists() for name in ("session", "connection", "pids"))
    output = capsys.readouterr().out
    assert reason in output
    assert "START COMPLETE" not in output


def test_stop_quiesces_watcher_before_safe_off_and_gateway_teardown(paths, monkeypatch):
    config = RuntimeConfig()
    records = {
        "backend": {"pid": 1, "script": "launch_backend.py"},
        "dashboard": {"pid": 2, "script": "launch_dashboard.py"},
        "gateway": {"pid": 3, "script": "launch_gateway.py"},
        "watcher": {"pid": 4, "script": "launch_session_watcher.py"},
    }
    paths["pids"].write_text(json.dumps(records))
    runtime.atomic_json(paths["session"], gateway_session())
    runtime.atomic_json(paths["connection"], {"connected": True})
    monkeypatch.setattr(runtime, "_load_pids", lambda: records)
    events = []

    def run(command, **kwargs):
        events.append("safe-off")
        return SimpleNamespace(returncode=0, stdout="SAFE_OFF_VERIFIED", stderr="")

    def terminate(record):
        events.append(record["pid"])
        return True

    monkeypatch.setattr(runtime.subprocess, "run", run)
    monkeypatch.setattr(runtime, "_terminate", terminate)
    assert runtime.cmd_stop(config) == 0
    assert events == [4, "safe-off", 3, 2, 1]
    assert not any(paths[name].exists() for name in ("session", "connection", "pids"))


def test_stop_reports_unverified_electrical_off(paths, monkeypatch):
    records = {"gateway": {"pid": 3, "script": "launch_gateway.py"}}
    paths["pids"].write_text(json.dumps(records))
    monkeypatch.setattr(runtime, "_load_pids", lambda: records)
    monkeypatch.setattr(runtime.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=2, stdout="SAFE_OFF_REQUESTED_NO_FRESH_EVIDENCE", stderr=""))
    monkeypatch.setattr(runtime, "_terminate", lambda record: True)
    assert runtime.cmd_stop(RuntimeConfig()) == 2


def test_start_rejects_missing_role_password_before_network_checks(paths, monkeypatch, credentials):
    monkeypatch.delenv("COLDGUARD_MQTT_INGEST_PASSWORD")
    monkeypatch.setenv("MQTT_PASSWORD", "unscoped-fixture")
    monkeypatch.setattr(runtime, "listening", lambda *args: pytest.fail("network check"))
    assert runtime.cmd_start(RuntimeConfig(), no_gateway=True) == 2


def test_no_gateway_shutdown_never_claims_electrical_off(paths, monkeypatch, capsys):
    monkeypatch.setattr(runtime, "_stop_records", lambda records: [])
    assert runtime.cmd_stop(RuntimeConfig()) == 0
    assert "no gateway was launched" in capsys.readouterr().out


def test_failed_stop_keeps_unresolved_process_tracking(paths, monkeypatch, capsys):
    gateway = {"pid": 3, "script": "launch_gateway.py"}
    backend = {"pid": 1, "script": "launch_backend.py"}
    runtime.atomic_json(paths["pids"], {"backend": backend, "gateway": gateway})
    runtime.atomic_json(paths["session"], gateway_session())
    monkeypatch.setattr(runtime.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="SAFE_OFF_VERIFIED", stderr=""))
    monkeypatch.setattr(runtime, "_terminate", lambda record: record != gateway)
    assert runtime.cmd_stop(RuntimeConfig()) == 1
    assert json.loads(paths["pids"].read_text()) == {"gateway": gateway}
    assert paths["session"].is_file()
    assert "STOP INCOMPLETE" in capsys.readouterr().out


def test_stop_leaves_reused_pid_alone_even_if_its_arguments_include_the_script(monkeypatch):
    script = Path(runtime.__file__).with_name("launch_gateway.py")
    monkeypatch.setattr(runtime, "_process_command", lambda pid: f'python.exe unrelated.py "{script}"')
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("unrelated process"))
    assert runtime._terminate({"pid": 3, "script": script.name}) is True


def test_status_does_not_present_a_stale_session_as_connected(paths, monkeypatch, capsys):
    runtime.atomic_json(paths["session"], gateway_session(updated_at="2000-01-01T00:00:00+00:00"))
    monkeypatch.setattr(runtime, "listening", lambda port: False)
    assert runtime.cmd_status(RuntimeConfig()) == 0
    output = capsys.readouterr().out
    assert "no fresh authenticated gateway capture" in output
    assert "connected=True" not in output


def test_controller_launcher_accepts_watcher_arguments_and_checks_boot(paths, monkeypatch):
    from integration import launch_controller, supervised_ai_controller

    runtime.atomic_json(paths["session"], gateway_session())
    monkeypatch.setattr(launch_controller, "runtime_paths", lambda: paths)
    monkeypatch.setattr(launch_controller, "runtime_environment", lambda *a, **k: {})
    calls = []
    monkeypatch.setattr(supervised_ai_controller, "main", lambda argv: calls.append(argv) or 0)
    options = [
        "--mode", "supervised-active", "--observe-url", "http://127.0.0.1:8090",
        "--report-dir", str(paths["ai"]), "--interval-s", "0.5",
        "--fault-clear-dir", str(paths["clear"]), "--supervisor-grant-file", str(paths["grant"]),
    ]
    assert launch_controller.main([*options, "--expected-boot", "1234abcd"]) == 0
    assert set(calls[0]) == set([*options, "--expected-boot", "1234abcd"])
    with pytest.raises(SystemExit, match="expected boot changed"):
        launch_controller.main([*options, "--expected-boot", "eeffabcd"])
    assert len(calls) == 1
