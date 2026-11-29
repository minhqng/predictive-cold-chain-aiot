"""Exercise the trusted reconciliation boundary against disposable PostgreSQL."""

from contextlib import nullcontext
from dataclasses import replace
from time import monotonic

import pytest

from coldguard_backend.twin_store import _retired_boot, update_desired
from scripts import watch_gateway_session as reconcile
from tests.test_twin import _ingest, _payload, _race, _twin, device_id  # noqa: F401

PREVIOUS = "fedcba98"
SUCCESSOR = "01234567"
OTHER = "aabbccdd"


def _transition(device, expected=PREVIOUS, successor=SUCCESSOR):
    now = monotonic()
    return reconcile.VerifiedBootTransition(device, expected, successor, now, now + 10)


def _lease(transition):
    return lambda _device: nullcontext(transition)


def _observe(engine, device, boot, seq=1, **fields):
    return _ingest(engine, _payload(device, seq, boot_id=boot, **fields))


def _retired(engine, device):
    with engine.connect() as conn:
        return set(conn.execute(_retired_boot.select().with_only_columns(
            _retired_boot.c.boot_id
        ).where(_retired_boot.c.device_id == device)).scalars())


def test_authoritative_transition_is_independent_of_arrival_order(db_engine, device_id):
    _observe(db_engine, device_id, PREVIOUS)
    _observe(db_engine, device_id, SUCCESSOR)
    latest = _observe(db_engine, device_id, SUCCESSOR, seq=3)
    _observe(db_engine, device_id, OTHER)
    with db_engine.begin() as conn:
        update_desired(conn, device_id=device_id, expected_version=1, desired_state={"intent": "preserve"})
    before = _twin(db_engine, device_id)
    lease = _lease(_transition(device_id))
    result = reconcile.promote_twin(db_engine, device_id, lease)
    assert result == {"verdict": "PROMOTED", "boot": SUCCESSOR, "twin_version": before["twin_version"] + 1}
    after = _twin(db_engine, device_id)
    assert after["last_boot_id"] == SUCCESSOR and after["last_seq"] == 3
    assert after["reported_state"]["telemetry_id"] == latest["normalized"]["id"]
    assert after["desired_state"] == before["desired_state"]
    assert _retired(db_engine, device_id) == {PREVIOUS}
    assert reconcile.promote_twin(db_engine, device_id, lease) == {"verdict": "ALREADY_CURRENT", "boot": SUCCESSOR}

    _observe(db_engine, device_id, PREVIOUS, seq=40)
    _observe(db_engine, device_id, SUCCESSOR, seq=41, replay=True)
    retired = _lease(_transition(device_id, SUCCESSOR, PREVIOUS))
    assert reconcile.promote_twin(db_engine, device_id, retired) == {"verdict": "BOOT_CONFLICT"}
    assert _twin(db_engine, device_id) == after
    assert _retired(db_engine, device_id) == {PREVIOUS}


def test_missing_or_replay_only_successor_cannot_retire_current_boot(db_engine, device_id):
    lease = _lease(_transition(device_id))
    assert reconcile.promote_twin(db_engine, device_id, lease) == {"verdict": "INITIAL_TWIN_NOT_INGESTED"}
    _observe(db_engine, device_id, PREVIOUS)
    _observe(db_engine, device_id, SUCCESSOR, replay=True)
    before = _twin(db_engine, device_id)
    assert reconcile.promote_twin(db_engine, device_id, lease) == {"verdict": "BOOT_CONFLICT"}
    assert _twin(db_engine, device_id) == before
    assert _retired(db_engine, device_id) == set()


def test_parallel_promotions_cannot_rebase_expected_predecessor(db_engine, device_id):
    for boot in (PREVIOUS, SUCCESSOR, OTHER):
        _observe(db_engine, device_id, boot)
    a, b = (_lease(_transition(device_id, PREVIOUS, boot)) for boot in (SUCCESSOR, OTHER))
    results = _race(
        lambda: reconcile.promote_twin(db_engine, device_id, a),
        lambda: reconcile.promote_twin(db_engine, device_id, b),
    )
    assert sorted(row["verdict"] for row in results) == ["BOOT_CONFLICT", "PROMOTED"]
    winner = next(row for row in results if row["verdict"] == "PROMOTED")
    final = _twin(db_engine, device_id)
    assert final["last_boot_id"] == winner["boot"] and final["twin_version"] == 2
    assert _retired(db_engine, device_id) == {PREVIOUS}


def test_lease_expiry_during_promotion_rolls_back_retirement_and_projection(db_engine, device_id, monkeypatch):
    _observe(db_engine, device_id, PREVIOUS)
    _observe(db_engine, device_id, SUCCESSOR)
    before = _twin(db_engine, device_id)
    transition = reconcile.VerifiedBootTransition(device_id, PREVIOUS, SUCCESSOR, 1.0, 3.0)
    ticks = iter([2.0, 2.0, 3.0])
    monkeypatch.setattr(reconcile, "monotonic", lambda: next(ticks))
    assert reconcile.promote_twin(db_engine, device_id, _lease(transition)) == {"verdict": "BOOT_AUTHORITY_STALE"}
    assert _twin(db_engine, device_id) == before and _retired(db_engine, device_id) == set()


@pytest.mark.parametrize("changes,verdict", [
    ({"device_id": "other"}, "TRUSTED_BOOT_AUTHORITY_REQUIRED"),
    ({"previous_boot": "malformed"}, "TRUSTED_BOOT_AUTHORITY_REQUIRED"),
    ({"successor_boot": PREVIOUS}, "TRUSTED_BOOT_AUTHORITY_REQUIRED"),
    ({"observed_at": float("nan")}, "TRUSTED_BOOT_AUTHORITY_REQUIRED"),
    ({"observed_at": 2.5}, "BOOT_AUTHORITY_STALE"),
    ({"valid_until": 2.0}, "BOOT_AUTHORITY_STALE"),
])
def test_bad_or_stale_evidence_is_denied_before_db(monkeypatch, changes, verdict):
    monkeypatch.setattr(reconcile, "monotonic", lambda: 2.0)
    transition = reconcile.VerifiedBootTransition("device", PREVIOUS, SUCCESSOR, 1.0, 3.0)
    assert reconcile.promote_twin(None, "device", _lease(replace(transition, **changes))) == {"verdict": verdict}


def test_no_authority_and_cli_are_inert(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert reconcile.promote_twin(None, "device", _lease(None)) == {"verdict": "TRUSTED_BOOT_AUTHORITY_REQUIRED"}
    assert reconcile.main(["--dashboard-url", "http://unavailable.invalid", "--device-id", "device"]) == 1
    assert "TRUSTED_BOOT_AUTHORITY_REQUIRED" in capsys.readouterr().out


@pytest.mark.parametrize("case", ["accepted", "replayed", "expired", "reconnect", "partial", "no-followup", "pre-anchor"])
def test_foreground_serial_sync_qualifies_twin_promotion(db_engine, device_id, case, monkeypatch):
    from contextlib import contextmanager
    from datetime import datetime, timedelta, timezone
    from threading import Event

    from integration import gateway_downlink
    from scripts import serial_mqtt_gateway as gateway
    from tests.test_serial_gateway_downlink import PumpPublisher, _commissioning_telemetry

    _observe(db_engine, device_id, PREVIOUS)
    _observe(db_engine, device_id, SUCCESSOR)
    clock = [100.0]
    wall_clock = datetime.now(timezone.utc)

    class SyncClock(datetime):
        @classmethod
        def now(cls, tz):
            return wall_clock + timedelta(seconds=clock[0])

    monkeypatch.setattr(gateway_downlink, "datetime", SyncClock)
    monkeypatch.setattr(gateway_downlink, "monotonic", lambda: clock[0])
    monkeypatch.setattr(reconcile, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gateway, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gateway, "SYNC_PERIOD_S", 1)
    monkeypatch.setattr(gateway_downlink.DownlinkBridge, "install", lambda self: None)
    stop = Event()
    verdicts = []
    request_hosts = []

    def boot_frames(boot, count):
        banner = f"#CG BOOT event=IDENTITY device_id={device_id} boot_id={boot} boot_count={count}"
        return (banner.encode() + b"\n#CG NETCMD status=READY challenge=0123abcd\n"
                + _commissioning_telemetry(device_id=device_id, boot_id=boot, boot_count=count)
                + b"\n")

    def accepted(host, anchor=1_000_000):
        return f"#CG NETCMD event=SYNC result=ACCEPTED host={host} anchor_uptime={anchor}\n".encode()

    class Stream:
        def __init__(self, phases):
            self.phases = iter(phases)

        def read(self, size):
            clock[0] += 1.0
            phase = next(self.phases, None)
            if phase is None:
                stop.set()
                return b""
            return phase()

        def write(self, data):
            request_hosts.append(data.split()[2].split(b"=")[1].decode())
            return len(data)

    @contextmanager
    def connect():
        yield PumpPublisher()

    def promote(bridge):
        if bridge.has_boot_transition():
            result = reconcile.promote_twin(db_engine, device_id, bridge.boot_transition_authority)
            verdicts.append(result["verdict"])
            if result["verdict"] in {"PROMOTED", "ALREADY_CURRENT"}:
                bridge.retire_boot_authority()

    def run(*phases):
        stop.clear()
        @contextmanager
        def opened():
            yield Stream(phases)

        gateway.run_live_downlink(
            opened, connect, topic=f"coldguard/{device_id}/telemetry", stop=stop,
            make_bridge=lambda pub, stream: gateway_downlink.DownlinkBridge(
                device_id, publisher=pub, write_line=gateway_downlink.CommandSerialWriter(stream),
                device_envelope=True, require_verified_clock=False,
            ),
            on_boot_transition=promote,
        )

    previous = lambda: boot_frames(PREVIOUS, 7)
    successor = lambda: boot_frames(SUCCESSOR, 8)
    previous_response = lambda: accepted(request_hosts[-1])

    def successor_response():
        if case == "expired":
            clock[0] += gateway_downlink.TELEMETRY_MAX_AGE_S
        response = accepted(request_hosts[-2] if case == "replayed" else request_hosts[-1],
                            anchor=1_001_001 if case == "pre-anchor" else 1_000_000)
        if case == "no-followup":
            return response
        followup = _commissioning_telemetry(device_id=device_id, boot_id=SUCCESSOR, boot_count=8,
                                             seq=2, uptime_ms=1_001_000) + b"\n"
        return response + followup + (b"#CG BO" if case == "partial" else b"")

    if case == "reconnect":
        run(previous, previous_response)
        run(successor, successor_response)
    else:
        run(previous, previous_response, successor, successor_response)

    assert verdicts == (["PROMOTED"] if case == "accepted" else [])
    assert _twin(db_engine, device_id)["last_boot_id"] == (SUCCESSOR if verdicts else PREVIOUS)
    assert _retired(db_engine, device_id) == ({PREVIOUS} if verdicts else set())


def _session_record(boot, *, connected=True, authenticated=True, age=0):
    from datetime import datetime, timedelta, timezone

    return {
        "schema": "coldguard.leader.gateway_session.v1", "connected": connected,
        "authenticated": authenticated, "device_id": "device", "capture_id": "capture-1",
        "boot_id": boot, "epoch": 1, "usb_device": "303a:1001:serial",
        "updated_at": (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat(),
    }


def test_watcher_session_requires_fresh_authenticated_gateway_record(tmp_path):
    import json

    path = tmp_path / "session.json"
    path.write_text(json.dumps(_session_record(SUCCESSOR)), encoding="utf-8")
    assert reconcile.read_gateway_session(path, "device")["boot_id"] == SUCCESSOR
    for record in (_session_record(SUCCESSOR, connected=False),
                   _session_record(SUCCESSOR, authenticated=False),
                   _session_record(SUCCESSOR, age=7)):
        path.write_text(json.dumps(record), encoding="utf-8")
        assert reconcile.read_gateway_session(path, "device") is None


def test_controller_supervisor_rebinds_only_on_trusted_session_change(tmp_path, monkeypatch):
    import json

    class Child:
        def __init__(self):
            self.terminated = False
            self.killed = False

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout):
            return 0

        def kill(self):
            self.killed = True

    children = []
    calls = []
    monkeypatch.setenv("CG_ARM_OPERATOR_TOKEN", "local-operator-token")
    monkeypatch.setenv("MQTT_COMMAND_PASSWORD", "local-command-fixture")

    def popen(argv, **kwargs):
        assert "CG_ARM_OPERATOR_TOKEN" not in kwargs["env"]
        assert kwargs["env"]["MQTT_COMMAND_PASSWORD"] == "local-command-fixture"
        calls.append(argv)
        child = Child()
        children.append(child)
        return child

    session = tmp_path / "session.json"
    supervisor = reconcile.ControllerSupervisor(
        controller_script=tmp_path / "controller.py", session_file=session,
        device_id="device", dashboard_url="http://127.0.0.1:8090",
        report_dir=tmp_path / "reports", grant_file=tmp_path / "grant.json",
        clear_dir=tmp_path / "clear", active=True, popen=popen,
    )
    assert supervisor.tick()["action"] == "CONTROLLER_STOPPED"
    session.write_text(json.dumps(_session_record(SUCCESSOR)), encoding="utf-8")
    assert supervisor.tick()["action"] == "CONTROLLER_STARTED"
    assert "--mode" in calls[0] and "supervised-active" in calls[0]
    assert supervisor.tick()["action"] == "UNCHANGED"
    children[0].terminated = True
    assert supervisor.tick() == {
        "action": "CONTROLLER_EXITED", "session": ("capture-1", 1, SUCCESSOR), "exit_code": 0,
    }
    assert len(calls) == 1
    session.write_text(json.dumps(_session_record(SUCCESSOR, connected=False)), encoding="utf-8")
    assert supervisor.tick()["action"] == "CONTROLLER_STOPPED"
    session.write_text(json.dumps(_session_record(SUCCESSOR)), encoding="utf-8")
    assert supervisor.tick()["action"] == "CONTROLLER_EXITED"
    session.write_text(json.dumps({**_session_record(SUCCESSOR), "capture_id": "reconnect", "epoch": 2}),
                       encoding="utf-8")
    assert supervisor.tick()["action"] == "CONTROLLER_EXITED"
    assert len(calls) == 1
    session.write_text(json.dumps({**_session_record(OTHER), "capture_id": "capture-2"}),
                       encoding="utf-8")
    assert supervisor.tick()["action"] == "CONTROLLER_STARTED"
    assert children[0].terminated is True and len(calls) == 2
    session.write_text(json.dumps(_session_record(OTHER, connected=False)), encoding="utf-8")
    assert supervisor.tick()["action"] == "CONTROLLER_STOPPED"
    assert children[1].terminated is True


def test_monitor_only_watcher_never_starts_controller_for_valid_session(tmp_path):
    import json

    session = tmp_path / "session.json"
    session.write_text(json.dumps(_session_record(SUCCESSOR)), encoding="utf-8")
    supervisor = reconcile.ControllerSupervisor(
        controller_script=tmp_path / "controller.py", session_file=session,
        device_id="device", dashboard_url="http://127.0.0.1:8090",
        report_dir=tmp_path / "reports", grant_file=tmp_path / "grant.json",
        clear_dir=tmp_path / "clear", active=True, monitor_only=True,
        popen=lambda *args, **kwargs: pytest.fail("controller launch"),
    )
    assert supervisor.tick()["action"] == "MONITOR_ONLY"
