"""Authority boundaries for dashboard setpoint and ARM-intent writes.

These exercise the real HTTP entry path on an ephemeral loopback port. Setpoint
and ARM intent require independent operator tokens, strict request framing and
trusted local origin; neither path grants or dispatches physical actuation.
"""

import http.client
import http.server
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

WORKTREE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WORKTREE / "backend"))

import pytest  # noqa: E402

from integration import dashboard_server as server  # noqa: E402

TOKEN = "test-operator-token-0123456789abcdef"  # dummy test credential, not a secret
ARM_TOKEN = "test-arm-operator-token-0123456789abcdef"  # dummy test credential, not a secret


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    setpoint_file = tmp_path / "setpoint-desired.json"
    arm_file = tmp_path / "arm-intent.json"
    monkeypatch.setattr(server, "SETPOINT_FILE", setpoint_file)
    monkeypatch.setattr(server, "ARM_INTENT_FILE", arm_file)
    monkeypatch.setattr(server, "OPERATOR_TOKEN", TOKEN)
    monkeypatch.setattr(server, "ARM_OPERATOR_TOKEN", ARM_TOKEN)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base, setpoint_file, arm_file
    finally:
        httpd.shutdown()
        httpd.server_close()


def _post(base, path, body=None, token=None, headers=None):
    data = json.dumps(body).encode() if body is not None else b""
    request_headers = {"Content-Type": "application/json"}
    if token is not None:
        request_headers["Authorization"] = "Bearer " + token
    if headers:
        request_headers.update(headers)
    req = urllib.request.Request(base + path, data=data, headers=request_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read())
        except ValueError:
            return exc.code, {}


def _post_raw(base, path, data, token=None, headers=None):
    request_headers = {"Content-Type": "application/json"}
    if token is not None:
        request_headers["Authorization"] = "Bearer " + token
    if headers:
        request_headers.update(headers)
    req = urllib.request.Request(base + path, data=data, headers=request_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read())
        except ValueError:
            return exc.code, {}


def _post_framing(base, path, *, lengths=(), transfer_encoding=None, token=None):
    port = int(base.rsplit(":", 1)[1])
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.putrequest("POST", path)
        if token is not None:
            connection.putheader("Authorization", "Bearer " + token)
        connection.putheader("Content-Type", "application/json")
        for length in lengths:
            connection.putheader("Content-Length", length)
        if transfer_encoding is not None:
            connection.putheader("Transfer-Encoding", transfer_encoding)
        connection.endheaders()
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _get(base, path):
    with urllib.request.urlopen(base + path, timeout=5) as response:
        return response.status, json.loads(response.read())


def test_unprovisioned_token_fails_closed(dashboard, monkeypatch):
    base, path, _ = dashboard
    monkeypatch.setattr(server, "OPERATOR_TOKEN", "")
    code, _ = _post(base, "/api/leader/setpoint", {"setpoint_c": 22}, TOKEN)
    assert code == 503
    assert not path.exists()


def test_missing_auth_rejected(dashboard):
    base, path, _ = dashboard
    code, _ = _post(base, "/api/leader/setpoint", {"setpoint_c": 22})
    assert code == 401
    assert not path.exists()


def test_wrong_token_rejected(dashboard):
    base, path, _ = dashboard
    code, _ = _post(base, "/api/leader/setpoint", {"setpoint_c": 22}, "wrong-token")
    assert code == 401
    assert not path.exists()


def test_valid_setpoint_writes_desired_state_only(dashboard):
    base, path, _ = dashboard
    code, body = _post(base, "/api/leader/setpoint", {"setpoint_c": 21.5}, TOKEN)
    assert code == 200
    assert body["ok"] is True
    assert body["setpoint_c"] == 21.5
    assert body["actuation"] == "NONE"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["setpoint_c"] == 21.5
    assert record["source"] == "OPERATOR"
    # Desired state only: no arm/grant/boot/command authority is persisted.
    assert not ({"arm", "armed", "grant", "boot_id", "token", "command"} & record.keys())


def test_out_of_range_rejected(dashboard):
    base, path, _ = dashboard
    code, _ = _post(base, "/api/leader/setpoint", {"setpoint_c": 100}, TOKEN)
    assert code == 400
    assert not path.exists()


def test_non_number_rejected(dashboard):
    base, path, _ = dashboard
    code, _ = _post(base, "/api/leader/setpoint", {"setpoint_c": "abc"}, TOKEN)
    assert code == 400
    assert not path.exists()


def test_get_setpoint_is_read_only_desired_state(dashboard):
    base, _, _ = dashboard
    code, body = _get(base, "/api/leader/setpoint")
    assert code == 200
    assert body["setpoint_c"] is None
    assert body["actuation"] == "NONE"
    _post(base, "/api/leader/setpoint", {"setpoint_c": 23}, TOKEN)
    code, body = _get(base, "/api/leader/setpoint")
    assert code == 200
    assert body["setpoint_c"] == 23
    assert body["source"] == "OPERATOR_DESIRED"


def test_actuation_routes_remain_fail_closed(dashboard):
    base, path, arm_path = dashboard
    for route in ("/api/leader/arm", "/api/leader/grant", "/api/leader/start",
                  "/api/leader/clear-fault"):
        code, _ = _post(base, route, {"setpoint_c": 22}, TOKEN)
        assert code == 405, route
    assert not path.exists()
    assert not arm_path.exists()


def test_arm_token_is_independent_and_fails_closed(dashboard, monkeypatch):
    base, _, arm_path = dashboard
    monkeypatch.setattr(server, "ARM_OPERATOR_TOKEN", "")
    code, _ = _post(base, "/api/leader/ai/arm", {"armed": True}, ARM_TOKEN)
    assert code == 503
    assert not arm_path.exists()


def test_arm_requires_its_own_token(dashboard):
    base, _, arm_path = dashboard
    for token in (None, "wrong-token", TOKEN):
        code, _ = _post(base, "/api/leader/ai/arm", {"armed": True}, token)
        assert code == 401
    assert not arm_path.exists()


def test_arm_token_cannot_write_setpoint(dashboard):
    base, path, _ = dashboard
    code, _ = _post(base, "/api/leader/setpoint", {"setpoint_c": 22}, ARM_TOKEN)
    assert code == 401
    assert not path.exists()


def test_valid_arm_records_intent_only(dashboard):
    base, _, arm_path = dashboard
    code, body = _post(base, "/api/leader/ai/arm", {"armed": True}, ARM_TOKEN)
    assert code == 200
    assert body["ok"] is True
    assert body["armed"] is True
    assert body["actuation"] == "NONE"
    assert body["physical_authority"] == "NONE"
    record = json.loads(arm_path.read_text(encoding="utf-8"))
    assert record["armed"] is True
    assert record["source"] == "OPERATOR_INTENT"
    assert record["actor"] == "OPERATOR"
    assert record["physical_authority"] == "NONE"
    assert record["actuation"] == "NONE"
    assert not ({"grant", "boot_id", "token", "command", "start"} & record.keys())
    code, body = _get(base, "/api/leader/ai/arm")
    assert code == 200
    assert body["armed"] is True
    assert body["physical_authority"] == "NONE"
    code, body = _post(base, "/api/leader/ai/arm", {"armed": False}, ARM_TOKEN)
    assert code == 200
    assert body["armed"] is False


def test_ai_setpoint_alias_preserves_authorized_contract(dashboard):
    base, path, _ = dashboard
    code, _ = _post(base, "/api/leader/ai/setpoint", {"setpoint_c": 22})
    assert code == 401
    assert not path.exists()
    code, body = _post(base, "/api/leader/ai/setpoint", {"setpoint_c": 22}, TOKEN)
    assert code == 200
    assert body["setpoint_c"] == 22
    assert body["actuation"] == "NONE"
    code, body = _get(base, "/api/leader/ai/setpoint")
    assert code == 200
    assert body["setpoint_c"] == 22


def test_malformed_control_requests_do_not_mutate_state(dashboard):
    base, path, arm_path = dashboard
    assert _post(base, "/api/leader/setpoint", {"setpoint_c": 21.5}, TOKEN)[0] == 200
    assert _post(base, "/api/leader/ai/arm", {"armed": False}, ARM_TOKEN)[0] == 200
    setpoint_before = path.read_bytes()
    arm_before = arm_path.read_bytes()
    cases = [
        ("/api/leader/setpoint", b"{", TOKEN, {}, 400),
        ("/api/leader/setpoint", b"[]", TOKEN, {}, 400),
        ("/api/leader/setpoint", b'{"setpoint_c":true}', TOKEN, {}, 400),
        ("/api/leader/setpoint", b'{"setpoint_c":"22"}', TOKEN, {}, 400),
        ("/api/leader/setpoint", b'{"setpoint_c":' + b"9" * 400 + b"}", TOKEN, {}, 400),
        ("/api/leader/setpoint", b'{"setpoint_c":22}', TOKEN,
         {"Content-Type": "text/plain"}, 415),
        ("/api/leader/ai/arm", b'{"armed":"true"}', ARM_TOKEN, {}, 400),
        ("/api/leader/ai/arm", b'{"armed":true,"extra":1}', ARM_TOKEN, {}, 400),
    ]
    for route, data, token, headers, expected in cases:
        code, _ = _post_raw(base, route, data, token, headers)
        assert code == expected, (route, code)
    assert path.read_bytes() == setpoint_before
    assert arm_path.read_bytes() == arm_before


def test_oversized_control_body_does_not_mutate_state(dashboard):
    base, path, arm_path = dashboard
    for length in ("4097", "100000"):
        code, _ = _post_framing(
            base, "/api/leader/setpoint", lengths=(length,), token=TOKEN,
        )
        assert code == 413
    assert not path.exists()
    assert not arm_path.exists()


def test_untrusted_control_requests_do_not_mutate_state(dashboard):
    base, path, arm_path = dashboard
    port = base.rsplit(":", 1)[1]
    cases = [
        {"Host": "example.invalid"},
        {"Host": f"127.0.0.1:{port}", "Origin": "https://example.invalid"},
        {"Sec-Fetch-Site": "cross-site"},
    ]
    for headers in cases:
        code, _ = _post(base, "/api/leader/ai/arm", {"armed": True}, ARM_TOKEN, headers)
        assert code == 403
    assert not path.exists()
    assert not arm_path.exists()


def test_malformed_http_framing_does_not_mutate_state(dashboard):
    base, path, arm_path = dashboard
    cases = [
        {"lengths": ()},
        {"lengths": ("nope",)},
        {"lengths": ("9" * 5000,)},
        {"lengths": ("1", "1")},
        {"lengths": (), "transfer_encoding": "chunked"},
    ]
    for kwargs in cases:
        code, _ = _post_framing(
            base, "/api/leader/ai/arm", token=ARM_TOKEN, **kwargs,
        )
        assert code == 400
    assert not path.exists()
    assert not arm_path.exists()
