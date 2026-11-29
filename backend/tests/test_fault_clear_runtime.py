"""Deterministic offline proofs for the current-boot CLEAR mailbox owner."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from integration import fault_clear

BOOT_ID = "abcd0123"
OTHER_BOOT = "abcd4321"
TOKEN = "0123abcd"
OTHER_TOKEN = "fedcba98"
LIMITS = {
    "current_max_a": "2.0",
    "voltage_min_v": "11.0",
    "voltage_max_v": "12.0",
    "hot_side_max_c": "60.0",
}
TELEMETRY = {
    "boot_id": BOOT_ID,
    "boot_count": "7",
    "seq": "10",
    "uptime_ms": "1000",
    "tec_state": "FAULT_LATCH",
    "fault_code": "0x00000001",
    "pwm_duty": "0",
    "thermal_quality": "VALID",
    "electrical_quality": "VALID",
    "power_status": "OK",
    "raw_t2_status": "OK",
    "current_a": "0.0000",
    "voltage_v": "11.9000",
    "raw_t2_c": "25.0625",
    "power_age_ms": "500",
    "thermal_age_ms": "1000",
}
ARM_INTENT = {
    "armed": False,
    "source": "OPERATOR_INTENT",
    "actor": "OPERATOR",
    "physical_authority": "NONE",
    "actuation": "NONE",
}


class FakeClock:
    def __init__(self, now=100.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeWriter:
    def __init__(self):
        self.attempts = []
        self.lines = []
        self.error = None

    def __call__(self, line):
        self.attempts.append(line)
        if self.error is not None:
            raise self.error
        self.lines.append(line)


class FakeHostFence:
    def __init__(self):
        self.pending = False
        self.command = None
        self.error = None
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.pending


def raw(kind, **fields):
    prefix = {
        "BOOT": "#CG BOOT",
        "AUTH": "#CG AUTH",
        "LIMIT": "#CG LEADER_LIMIT",
        "TELEM": "#CG TELEM",
        "TEC": "#CG TEC",
    }[kind]
    return (prefix + " " + " ".join(f"{key}={value}" for key, value in fields.items())).encode("ascii")


def boot_frame(boot_id=BOOT_ID):
    return raw("BOOT", event="IDENTITY", device_id="coldguard-001",
               boot_id=boot_id, boot_count="7")


def auth_frame(token=TOKEN, ttl_ms="120000", clear_requires_token="1"):
    return raw("AUTH", token=token, ttl_ms=ttl_ms,
               clear_requires_token=clear_requires_token)


def limit_frame(name, value, *, boot_id=BOOT_ID, state="RESOLVED"):
    units = {"current_max_a": "A", "voltage_min_v": "V",
             "voltage_max_v": "V", "hot_side_max_c": "C"}
    return raw("LIMIT", boot_id=boot_id, index="1/6", name=name,
               state=state, value=value, unit=units.get(name, ""))


def telem_frame(**overrides):
    fields = dict(TELEMETRY)
    fields.update(overrides)
    return raw("TELEM", **fields)


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def build_rig(tmp_path, *, arm_intent=None, host_command_pending="default"):
    clock = FakeClock()
    writer = FakeWriter()
    fence = FakeHostFence()
    arm_path = tmp_path / "arm-intent.json"
    write_json(arm_path, ARM_INTENT if arm_intent is None else arm_intent)
    callback = []
    injected = fence if host_command_pending == "default" else host_command_pending
    owner = fault_clear.FaultClearOwner(
        tmp_path / "mailbox", writer, arm_path, clock=clock,
        on_confirmed=callback.append, host_command_pending=injected,
    )
    return SimpleNamespace(owner=owner, clock=clock, writer=writer, fence=fence,
                           arm_path=arm_path, callback=callback, directory=owner.directory)


@pytest.fixture
def rig(tmp_path):
    return build_rig(tmp_path)


def feed_limits(owner, *, boot_id=BOOT_ID, skip=None, state="RESOLVED", value=None):
    for name, default in LIMITS.items():
        if name == skip:
            continue
        owner.observe(limit_frame(name, default if value is None else value,
                                  boot_id=boot_id, state=state))


def make_ready(rig, *, auth=auth_frame(), boot_id=BOOT_ID, telem=None):
    rig.owner.observe(boot_frame(boot_id))
    if auth is not None:
        rig.owner.observe(auth)
    feed_limits(rig.owner, boot_id=boot_id)
    rig.owner.observe(telem_frame(boot_id=boot_id) if telem is None else telem)
    rig.owner.poll()
    return rig.owner


def current_status(rig):
    return fault_clear.status(rig.directory, rig.clock())


def submit(rig, boot_id=BOOT_ID):
    return fault_clear.submit(rig.directory, boot_id, rig.clock())


def test_load_atomic_status_expiry_and_pending_overlay(tmp_path):
    directory = tmp_path / "nested" / "mailbox"
    directory.mkdir(parents=True)
    assert fault_clear.load(directory / "missing.json") == {}
    (directory / "bad.json").write_text("not json", encoding="utf-8")
    assert fault_clear.load(directory / "bad.json") == {}
    (directory / "list.json").write_text("[]", encoding="utf-8")
    assert fault_clear.load(directory / "list.json") == {}

    record = {"owner_id": "owner-1", "boot_id": BOOT_ID, "updated_at": 100.0,
              "eligible": True, "reason": "READY"}
    fault_clear.atomic(directory / "status.json", record)
    assert json.loads((directory / "status.json").read_text(encoding="utf-8")) == record
    assert not list(directory.glob("*.tmp"))
    assert fault_clear.status(directory, 103.0)["reason"] == "READY"
    assert fault_clear.status(directory, 103.001)["reason"] == "UNAVAILABLE"
    assert fault_clear.status(directory, 99.999)["reason"] == "UNAVAILABLE"

    write_json(directory / "request.json", {"owner_id": "owner-1", "request_id": "request-1"})
    pending = fault_clear.status(directory, 100.0)
    assert pending["reason"] == "PENDING"
    assert pending["eligible"] is False
    assert pending["pending_request_id"] == "request-1"

    write_json(directory / "status.json", {"updated_at": "bad", "eligible": True})
    assert fault_clear.status(directory, 100.0)["reason"] == "UNAVAILABLE"


def test_atomic_write_failure_removes_temporary_file(tmp_path, monkeypatch):
    original = Path.write_text

    def fail_temporary(path, *args, **kwargs):
        if path.name.endswith(".tmp"):
            raise OSError("status disk unavailable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_temporary)
    with pytest.raises(OSError, match="status disk unavailable"):
        fault_clear.atomic(tmp_path / "status.json", {"eligible": False})
    assert not list(tmp_path.glob("*.tmp"))


def test_submit_is_boot_bound_exclusive_and_expires_after_four_seconds(rig):
    make_ready(rig)
    with pytest.raises(ValueError):
        submit(rig, OTHER_BOOT)
    request_id = submit(rig)
    request = fault_clear.load(rig.directory / "request.json")
    assert request == {
        "request_id": request_id, "boot_id": BOOT_ID, "owner_id": rig.owner.owner_id,
        "created_at": 100.0, "expires_at": 104.0,
    }
    with pytest.raises(ValueError):
        submit(rig)
    assert fault_clear.load(rig.directory / "request.json")["request_id"] == request_id
    assert current_status(rig)["reason"] == "PENDING"


def test_no_auth_and_auth_after_first_telemetry_are_rejected(rig):
    rig.owner.observe(boot_frame())
    feed_limits(rig.owner)
    rig.owner.observe(telem_frame())
    rig.owner.poll()
    assert rig.owner.reason() == "NO_AUTH"
    with pytest.raises(ValueError):
        submit(rig)

    rig.owner.observe(auth_frame())
    rig.owner.poll()
    assert rig.owner.reason() == "NO_AUTH"
    assert rig.writer.attempts == []


@pytest.mark.parametrize("ttl_ms", ["1", "2147483647"])
def test_complete_auth_accepts_positive_bounded_ttl(rig, ttl_ms):
    make_ready(rig, auth=auth_frame(ttl_ms=ttl_ms))
    assert rig.owner.reason() == "READY"
    assert current_status(rig)["authenticated"] is True


@pytest.mark.parametrize("auth", [
    b"#CG AUTH token=0123abcd ttl_ms=120000",
    b"#CG AUTH token=0123abcd clear_requires_token=1",
    b"#CG AUTH token=0123abcd ttl_ms=120000 clear_requires_token=1 extra=1",
    auth_frame(ttl_ms="0"),
    auth_frame(ttl_ms="-1"),
    auth_frame(ttl_ms="+1"),
    auth_frame(ttl_ms="1.0"),
    auth_frame(ttl_ms="0001"),
    auth_frame(ttl_ms="2147483648"),
    auth_frame(ttl_ms="9999999999"),
    auth_frame(clear_requires_token="0"),
    auth_frame(clear_requires_token="true"),
    auth_frame(token="0123ABCD"),
    auth_frame(token="0123abc"),
    auth_frame(token="0123abcde"),
    auth_frame(token="0123abcg"),
    b"#CG AUTH token=0123abcd token=fedcba98 ttl_ms=120000 clear_requires_token=1",
    b"#CG AUTH token=0123abcd ttl_ms=120000 clear_requires_token=1 \xff",
    b"#CG AUTH\ttoken=0123abcd ttl_ms=120000 clear_requires_token=1",
])
def test_incomplete_or_malformed_auth_never_authorizes(rig, auth):
    make_ready(rig, auth=auth)
    assert rig.owner.reason() == "NO_AUTH"
    with pytest.raises(ValueError):
        submit(rig)
    assert rig.writer.attempts == []


def test_auth_before_boot_and_second_auth_do_not_extend_window(rig):
    rig.owner.observe(auth_frame())
    rig.owner.observe(boot_frame())
    rig.owner.observe(b"#CG AUTH token=bad ttl_ms=120000 clear_requires_token=1")
    rig.owner.observe(auth_frame(OTHER_TOKEN))
    feed_limits(rig.owner)
    rig.owner.observe(telem_frame())
    rig.owner.poll()
    assert rig.owner.reason() == "NO_AUTH"
    assert rig.writer.attempts == []


@pytest.mark.parametrize("first_telemetry", [b"#CG TELEM", b"#CG TELEM malformed"])
def test_malformed_first_telemetry_still_closes_auth_window(rig, first_telemetry):
    rig.owner.observe(boot_frame())
    rig.owner.observe(first_telemetry)
    rig.owner.observe(boot_frame())
    rig.owner.observe(auth_frame())
    feed_limits(rig.owner)
    rig.owner.observe(telem_frame())
    rig.owner.poll()
    assert rig.owner.reason() == "NO_AUTH"
    assert rig.writer.attempts == []


def test_new_boot_clears_auth_and_rejects_old_limits(rig):
    make_ready(rig)
    rig.owner.observe(boot_frame(OTHER_BOOT))
    rig.owner.observe(limit_frame("current_max_a", "2.0", boot_id=BOOT_ID))
    rig.owner.observe(telem_frame(boot_id=OTHER_BOOT))
    rig.owner.poll()
    assert rig.owner.reason() == "LIMITS"
    with pytest.raises(ValueError):
        submit(rig, OTHER_BOOT)

    feed_limits(rig.owner, boot_id=OTHER_BOOT)
    rig.owner.poll()
    assert rig.owner.reason() == "NO_AUTH"
    assert rig.writer.attempts == []


def test_boot_change_rejects_an_unsent_request_without_writing(rig):
    make_ready(rig)
    request_id = submit(rig)
    rig.owner.observe(boot_frame(OTHER_BOOT))
    rig.owner.poll()
    assert rig.owner.last_result["request_id"] == request_id
    assert rig.owner.last_result["status"] == "REJECTED"
    assert not (rig.directory / "request.json").exists()
    assert rig.writer.attempts == []


@pytest.mark.parametrize("bad_limit", [
    {"state": "UNRESOLVED"},
    {"value": "nan"},
    {"value": "inf"},
    {"boot_id": OTHER_BOOT},
    {"name": "not_current_max_a"},
])
def test_unresolved_invalid_or_wrong_boot_limits_fail_closed(rig, bad_limit):
    rig.owner.observe(boot_frame())
    rig.owner.observe(auth_frame())
    for name, value in LIMITS.items():
        if name == "current_max_a":
            options = dict(bad_limit)
            name = options.pop("name", name)
            rig.owner.observe(limit_frame(name, options.pop("value", value), **options))
        else:
            rig.owner.observe(limit_frame(name, value))
    rig.owner.observe(telem_frame())
    rig.owner.poll()
    assert rig.owner.reason() == "LIMITS"
    with pytest.raises(ValueError):
        submit(rig)
    assert rig.writer.attempts == []


def test_later_unresolved_limit_invalidates_prior_resolved_value(rig):
    rig.owner.observe(boot_frame())
    rig.owner.observe(auth_frame())
    feed_limits(rig.owner)
    rig.owner.observe(limit_frame("voltage_max_v", "0", state="UNRESOLVED"))
    rig.owner.observe(telem_frame())
    rig.owner.poll()
    assert rig.owner.reason() == "LIMITS"


@pytest.mark.parametrize(("overrides", "expected"), [
    ({"pwm_duty": "1"}, "OFF_REQUIRED"),
    ({"current_a": "0.0001"}, "OFF_REQUIRED"),
    ({"tec_state": "OFF"}, "NO_FAULT"),
    ({"fault_code": "0x00000000"}, "NO_FAULT"),
    ({"fault_code": "0x1"}, "INPUTS"),
    ({"thermal_quality": "INVALID"}, "INPUTS"),
    ({"electrical_quality": "INVALID"}, "INPUTS"),
    ({"power_status": "BAD"}, "INPUTS"),
    ({"raw_t2_status": "STALE"}, "INPUTS"),
    ({"current_a": "nan"}, "INPUTS"),
    ({"voltage_v": "inf"}, "INPUTS"),
    ({"raw_t2_c": "nan"}, "INPUTS"),
    ({"power_age_ms": "1501"}, "STALE"),
    ({"thermal_age_ms": "-1"}, "STALE"),
    ({"seq": "-1"}, "STALE"),
    ({"seq": "not-a-sequence"}, "STALE"),
    ({"voltage_v": "10.9999"}, "UNSAFE"),
    ({"voltage_v": "12.0001"}, "UNSAFE"),
    ({"raw_t2_c": "60.0001"}, "UNSAFE"),
])
def test_unsafe_or_malformed_inputs_never_become_eligible(rig, overrides, expected):
    make_ready(rig, telem=telem_frame(**overrides))
    assert rig.owner.reason() == expected
    with pytest.raises(ValueError):
        submit(rig)
    assert rig.writer.attempts == []


@pytest.mark.parametrize(("age", "expected"), [(2.0, "READY"), (2.001, "STALE"), (-0.001, "STALE")])
def test_raw_telemetry_freshness_is_bounded_at_two_seconds(rig, age, expected):
    make_ready(rig)
    rig.clock.advance(age)
    assert rig.owner.reason() == expected
    assert rig.writer.attempts == []


def test_missing_telemetry_is_stale(rig):
    rig.owner.observe(boot_frame())
    rig.owner.observe(auth_frame())
    feed_limits(rig.owner)
    rig.owner.poll()
    assert rig.owner.reason() == "STALE"


@pytest.mark.parametrize("intent", [
    {**ARM_INTENT, "armed": True},
    {**ARM_INTENT, "armed": 0},
    {**ARM_INTENT, "armed": "false"},
    {**ARM_INTENT, "source": "AI_CONTROLLER"},
    {key: value for key, value in ARM_INTENT.items() if key != "source"},
    {**ARM_INTENT, "physical_authority": "OPERATOR"},
    {key: value for key, value in ARM_INTENT.items() if key != "physical_authority"},
])
def test_arm_intent_must_be_strict_candidate_operator_intent(tmp_path, intent):
    rig = build_rig(tmp_path, arm_intent=intent)
    make_ready(rig)
    assert rig.owner.reason() == "DISARM_REQUIRED"
    with pytest.raises(ValueError):
        submit(rig)
    assert rig.writer.attempts == []


@pytest.mark.parametrize("command", ["GRANT", "START", "STOP", "AI"])
def test_pending_host_command_rejects_clear_without_writing(rig, command):
    make_ready(rig)
    request_id = submit(rig)
    rig.fence.pending = True
    rig.fence.command = command
    rig.owner.poll()
    assert rig.fence.calls == 1
    assert rig.owner.last_result["request_id"] == request_id
    assert rig.owner.last_result["status"] == "REJECTED"
    assert rig.writer.attempts == []
    assert not (rig.directory / "request.json").exists()

    rig.fence.pending = False
    submit(rig)
    rig.owner.poll()
    assert rig.writer.lines == ["CLEAR " + TOKEN]


def test_unknown_or_failed_host_fence_fails_closed(rig):
    make_ready(rig)
    submit(rig)
    rig.fence.error = OSError("gateway fence unavailable")
    rig.owner.poll()
    assert rig.owner.last_result["status"] == "REJECTED"
    assert rig.writer.attempts == []


def test_missing_host_fence_is_unavailable(tmp_path):
    rig = build_rig(tmp_path, host_command_pending=None)
    rig.owner.observe(boot_frame())
    rig.owner.observe(auth_frame())
    feed_limits(rig.owner)
    rig.owner.observe(telem_frame())
    rig.owner.poll()
    assert rig.owner.reason() == "UNAVAILABLE"
    with pytest.raises(ValueError):
        submit(rig)
    assert rig.writer.attempts == []


def test_clear_is_sent_once_and_never_arms_or_starts(rig):
    make_ready(rig)
    request_id = submit(rig)
    rig.owner.poll()
    assert rig.writer.attempts == ["CLEAR " + TOKEN]
    assert rig.writer.lines == ["CLEAR " + TOKEN]
    assert current_status(rig)["reason"] == "PENDING"
    assert current_status(rig)["pending_request_id"] == request_id


def test_stale_or_nonmonotonic_telemetry_cannot_refresh_clear(rig):
    make_ready(rig)
    rig.clock.advance(2.1)
    rig.owner.observe(telem_frame(seq="9", uptime_ms="999"))
    assert rig.owner.reason() == "STALE"
    rig.owner.observe(telem_frame(seq="10", uptime_ms="1000"))
    assert rig.owner.reason() == "STALE"
    rig.owner.observe(telem_frame(seq="11", uptime_ms="1001"))
    assert rig.owner.reason() == "READY"
    submit(rig)

    for _ in range(4):
        rig.owner.poll()
    assert rig.writer.attempts == ["CLEAR " + TOKEN]
    assert not any(line.startswith(("ARM", "START", "STOP")) for line in rig.writer.lines)


def test_duplicate_request_cannot_create_a_second_clear(rig):
    make_ready(rig)
    request_id = submit(rig)
    with pytest.raises(ValueError):
        submit(rig)
    assert fault_clear.load(rig.directory / "request.json")["request_id"] == request_id
    rig.owner.poll()
    assert rig.writer.lines == ["CLEAR " + TOKEN]


@pytest.mark.parametrize("state", ["OFF", "COOLDOWN"])
def test_confirmation_requires_ack_and_newer_safe_telemetry(rig, state):
    make_ready(rig)
    submit(rig)
    rig.owner.poll()
    rig.owner.observe(raw("TEC", event="CLEAR", result="CLEARED"))
    rig.owner.observe(telem_frame(seq="10", tec_state=state, fault_code="0x00000000"))
    rig.owner.poll()
    assert rig.owner.pending is not None

    rig.owner.observe(telem_frame(seq="11", uptime_ms="1001", tec_state=state,
                                  fault_code="0x00000000"))
    rig.owner.poll()
    assert rig.owner.last_result["status"] == "CONFIRMED"
    assert rig.callback == [BOOT_ID]
    assert rig.writer.lines == ["CLEAR " + TOKEN]
    assert not (rig.directory / "request.json").exists()


def test_newer_telemetry_without_ack_or_with_unsafe_inputs_does_not_confirm(rig):
    make_ready(rig)
    submit(rig)
    rig.owner.poll()
    rig.owner.observe(telem_frame(seq="11", uptime_ms="1001", tec_state="OFF",
                                  fault_code="0x00000000"))
    rig.owner.poll()
    assert rig.owner.pending is not None

    rig.owner.observe(raw("TEC", event="CLEAR", result="CLEARED"))
    rig.owner.observe(telem_frame(seq="12", uptime_ms="1002", tec_state="OFF",
                                  fault_code="0x00000000", current_a="0.001"))
    rig.owner.poll()
    assert rig.owner.pending is not None
    assert rig.callback == []

    rig.owner.observe(telem_frame(seq="13", uptime_ms="1003", tec_state="OFF",
                                  fault_code="0x00000000"))
    rig.owner.poll()
    assert rig.owner.last_result["status"] == "CONFIRMED"


def test_refusal_is_explicit_and_never_retried(rig):
    make_ready(rig)
    submit(rig)
    rig.owner.poll()
    rig.owner.observe(raw("TEC", event="CLEAR", result="REFUSED"))
    rig.owner.poll()
    assert rig.owner.last_result["status"] == "REFUSED"
    for _ in range(3):
        rig.owner.poll()
    assert rig.writer.attempts == ["CLEAR " + TOKEN]


def test_timeout_is_bounded_and_late_ack_does_not_retry(rig):
    make_ready(rig)
    submit(rig)
    rig.owner.poll()
    rig.clock.advance(3.0)
    rig.owner.poll()
    assert rig.owner.pending is not None
    rig.clock.advance(0.001)
    rig.owner.poll()
    assert rig.owner.last_result["status"] == "TIMEOUT"

    rig.owner.observe(raw("TEC", event="CLEAR", result="CLEARED"))
    rig.owner.observe(telem_frame(seq="11", uptime_ms="1001", tec_state="OFF",
                                  fault_code="0x00000000"))
    for _ in range(3):
        rig.owner.poll()
    assert rig.owner.last_result["status"] == "TIMEOUT"
    assert rig.writer.attempts == ["CLEAR " + TOKEN]


def test_transport_exception_is_explicit_and_token_free(rig, caplog):
    make_ready(rig)
    submit(rig)
    rig.writer.error = RuntimeError("failed while writing CLEAR " + TOKEN)
    rig.owner.poll()
    assert rig.owner.last_result["status"] == "TRANSPORT"
    assert rig.owner._auth is None
    assert TOKEN not in json.dumps(rig.owner.last_result)
    assert TOKEN not in json.dumps(current_status(rig))
    assert TOKEN not in caplog.text
    assert (rig.directory / "status.json").read_text(encoding="utf-8").find(TOKEN) == -1
    rig.owner.poll()
    assert rig.writer.attempts == ["CLEAR " + TOKEN]


def test_token_never_enters_status_request_or_public_exception(rig, caplog):
    make_ready(rig)
    assert TOKEN not in json.dumps(current_status(rig))
    with pytest.raises(ValueError) as wrong_boot:
        submit(rig, OTHER_BOOT)
    assert TOKEN not in str(wrong_boot.value)

    submit(rig)
    request_text = (rig.directory / "request.json").read_text(encoding="utf-8")
    assert TOKEN not in request_text
    with pytest.raises(ValueError) as duplicate:
        submit(rig)
    assert TOKEN not in str(duplicate.value)

    rig.owner.poll()
    assert TOKEN not in json.dumps(current_status(rig))
    rig.owner.close()
    assert TOKEN not in json.dumps(current_status(rig))
    assert TOKEN not in json.dumps(rig.owner.last_result)
    assert TOKEN not in caplog.text


def test_status_filesystem_failure_rejects_new_requests_without_serial(rig, monkeypatch):
    make_ready(rig)

    def fail_status(*args, **kwargs):
        raise OSError("status filesystem unavailable")

    monkeypatch.setattr(fault_clear, "atomic", fail_status)
    rig.owner.poll()
    assert rig.owner.status_io_failed is True
    assert current_status(rig)["reason"] == "UNAVAILABLE"
    with pytest.raises(ValueError):
        submit(rig)
    assert rig.writer.attempts == []


def test_request_filesystem_failure_rejects_without_writing(rig, monkeypatch):
    make_ready(rig)
    original = Path.open

    def fail_exclusive(path, *args, **kwargs):
        if path.name == "request.json" and args and args[0] == "x":
            raise OSError("request filesystem unavailable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_exclusive)
    with pytest.raises(OSError, match="request filesystem unavailable"):
        submit(rig)
    rig.owner.poll()
    assert rig.writer.attempts == []


def test_expired_request_is_rejected_without_writing(rig):
    make_ready(rig)
    request_id = submit(rig)
    rig.clock.advance(4.001)
    rig.owner.poll()
    assert rig.owner.last_result["request_id"] == request_id
    assert rig.owner.last_result["status"] == "REJECTED"
    assert rig.writer.attempts == []


def test_request_from_another_owner_is_rejected_without_writing(rig):
    make_ready(rig)
    request_id = submit(rig)
    request = fault_clear.load(rig.directory / "request.json")
    request["owner_id"] = "another-owner"
    write_json(rig.directory / "request.json", request)
    rig.owner.poll()
    assert rig.owner.last_result["request_id"] == request_id
    assert rig.owner.last_result["status"] == "REJECTED"
    assert rig.writer.attempts == []


def test_close_rejects_pending_clear_and_never_retries(rig):
    make_ready(rig)
    submit(rig)
    rig.owner.poll()
    rig.owner.close()
    assert rig.owner.last_result["status"] == "REJECTED"
    assert rig.owner.closed is True
    assert rig.owner._auth is None
    assert current_status(rig)["reason"] == "UNAVAILABLE"
    rig.owner.poll()
    assert rig.writer.attempts == ["CLEAR " + TOKEN]
