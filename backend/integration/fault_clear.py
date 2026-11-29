"""Current-boot CLEAR mailbox. Tokens stay inside the sole serial owner.

This is the portable qualified CLEAR policy adapted to the candidate gateway:
AUTH uses the downlink's complete-record grammar, ARM intent uses the
dashboard's strict OPERATOR_INTENT/NONE contract, and the serial owner checks
 the injected gateway command fence immediately before its only CLEAR write.
"""

import json
import math
import re
import time
from pathlib import Path
from uuid import uuid4

MESSAGES = {
    'READY': 'Có thể xóa khóa lỗi', 'NO_FAULT': 'Không có lỗi cần xóa',
    'OFF_REQUIRED': 'Cần tắt TEC trước', 'DISARM_REQUIRED': 'Cần tắt ARM trước',
    'NO_AUTH': 'Chưa có xác thực phiên', 'STALE': 'Chờ dữ liệu mới',
    'INPUTS': 'Chờ cảm biến và điện hợp lệ', 'LIMITS': 'Chưa xác minh giới hạn phiên',
    'UNSAFE': 'Đầu vào chưa trong giới hạn an toàn', 'PENDING': 'Đang chờ firmware xác nhận',
    'CONFIRMED': 'Đã xóa khóa lỗi; TEC vẫn tắt', 'REFUSED': 'Firmware từ chối xóa lỗi',
    'TIMEOUT': 'Chưa nhận đủ xác nhận; không tự gửi lại', 'REJECTED': 'Yêu cầu không còn hợp lệ',
    'UNAVAILABLE': 'Chưa kết nối điều khiển', 'TRANSPORT': 'Gửi không thành công; không tự gửi lại',
}

_AUTH_FIELDS = {'token', 'ttl_ms', 'clear_requires_token'}
_TOKEN_RE = re.compile(r'[0-9a-f]{8}')
_TTL_RE = re.compile(r'[1-9][0-9]{0,9}')
_LIMIT_NAMES = ('current_max_a', 'voltage_min_v', 'voltage_max_v', 'hot_side_max_c')


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def load(path):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    try:
        tmp.write_text(json.dumps(data), encoding='utf-8')
        # Windows readers may briefly deny delete/replace sharing. Retrying this
        # status-file operation must never retry a device command.
        for attempt in range(4):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(.002)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def status(directory, now=None):
    now = time.time() if now is None else now
    value = load(Path(directory) / 'status.json')
    updated_at = value.get('updated_at')
    age = now - updated_at if _finite(now) and _finite(updated_at) else math.inf
    if not value or not _finite(age) or not 0 <= age <= 3:
        value = {'eligible': False, 'reason': 'UNAVAILABLE'}
    request = load(Path(directory) / 'request.json')
    if value.get('reason') != 'UNAVAILABLE' and value.get('owner_id') and request.get('owner_id') == value['owner_id']:
        value.update(eligible=False, reason='PENDING', pending_request_id=request.get('request_id'))
    value['message'] = MESSAGES.get(value.get('reason'), MESSAGES['UNAVAILABLE'])
    return value


def submit(directory, expected_boot, now=None):
    now = time.time() if now is None else now
    directory = Path(directory)
    current = status(directory, now)
    if not current.get('eligible') or current.get('boot_id') != expected_boot:
        raise ValueError(current['message'])
    request = {'request_id': uuid4().hex, 'boot_id': expected_boot,
               'owner_id': current['owner_id'], 'created_at': now, 'expires_at': now + 4}
    # Exclusive creation prevents double clicks from replacing a queued request.
    with (directory / 'request.json').open('x', encoding='utf-8') as f:
        json.dump(request, f)
    return request['request_id']


def _auth_fields(line):
    """Match gateway_downlink's printable, duplicate-free AUTH record parser."""
    if not line.startswith('#CG AUTH '):
        return {}
    try:
        raw = line.encode('ascii')
    except UnicodeEncodeError:
        return {}
    if not all(32 <= byte <= 126 for byte in raw):
        return {}
    fields = {}
    for word in raw.decode('ascii').split()[2:]:
        key, sep, value = word.partition('=')
        if not sep or key in fields:
            return {}
        fields[key] = value
    return fields


def _complete_auth(fields):
    """Mirror the candidate downlink's complete AUTH admission contract."""
    ttl = fields.get('ttl_ms', '')
    return (
        fields.keys() == _AUTH_FIELDS
        and _TOKEN_RE.fullmatch(fields['token']) is not None
        and _TTL_RE.fullmatch(ttl) is not None
        and int(ttl) <= 2_147_483_647
        and fields['clear_requires_token'] == '1'
    )


class FaultClearOwner:
    """Observe raw frames and send only CLEAR, without rearming or retrying."""

    def __init__(self, directory, write_line, arm_file, clock=time.time,
                 on_confirmed=None, host_command_pending=None):
        self.directory = Path(directory)
        self.write_line, self.arm_file, self.clock = write_line, Path(arm_file), clock
        self.owner_id = uuid4().hex
        self.on_confirmed = on_confirmed
        self._host_command_pending = host_command_pending
        self.boot = self.banner = self._auth = None
        self.boot_count = None
        self.telemetry_seen = False
        self.last_seq = -1
        self.last_uptime_ms = -1
        self.fields, self.limits = {}, {}
        self.seen_at, self.sent_at = 0, 0
        self.pending = self.ack = self.last_result = None
        self.sent_seq = -1
        self.closed = False
        self.status_io_failed = False
        self.mailbox_io_failed = False
        self.publish()

    def observe(self, frame):
        line = frame.decode('ascii', 'replace') if isinstance(frame, bytes) else frame
        fields = dict(re.findall(r'(\w+)=([^\s]+)', line))
        if line.startswith('#CG BOOT ') and fields.get('boot_id'):
            self._boot(fields['boot_id'])
            self.banner = self.boot
            self.boot_count = fields.get('boot_count')
        elif line.startswith('#CG AUTH'):
            # Any AUTH record consumes this boot's banner, including malformed
            # records. A later AUTH cannot extend the BOOT-to-TELEMETRY window.
            boot = self.banner
            self.banner = None
            fields = _auth_fields(line)
            if (self.boot and boot == self.boot and not self.telemetry_seen
                    and self._auth is None and _complete_auth(fields)):
                self._auth = fields['token']
        elif line.startswith('#CG LEADER_LIMIT ') and fields.get('boot_id') == self.boot:
            name = fields.get('name')
            if name:
                if fields.get('state') != 'RESOLVED':
                    self.limits.pop(name, None)
                else:
                    try:
                        value = float(fields['value'])
                        if math.isfinite(value):
                            self.limits[name] = value
                        else:
                            self.limits.pop(name, None)
                    except (KeyError, ValueError, TypeError, OverflowError):
                        self.limits.pop(name, None)
        elif line == '#CG TELEM' or line.startswith('#CG TELEM '):
            self._boot(fields.get('boot_id'))
            self.banner = None
            self.telemetry_seen = True
            if (self.boot_count is not None and fields.get('boot_count') is not None
                    and fields['boot_count'] != self.boot_count):
                self.fields, self.seen_at = {}, 0
                return
            try:
                seq, uptime = int(fields['seq']), int(fields['uptime_ms'])
            except (KeyError, ValueError, TypeError):
                self.fields, self.seen_at = {}, 0
                return
            if seq <= self.last_seq or uptime <= self.last_uptime_ms:
                return
            self.last_seq, self.last_uptime_ms = seq, uptime
            self.fields, self.seen_at = fields, self.clock()
        elif line.startswith('#CG TEC ') and fields.get('event') == 'CLEAR' and self.pending:
            self.ack = fields

    def _boot(self, boot):
        if not boot or boot == self.boot:
            return
        if self.pending:
            self.finish('REJECTED')
        self.boot, self.banner, self._auth = boot, None, None
        self.boot_count = None
        self.telemetry_seen = False
        self.last_seq = -1
        self.last_uptime_ms = -1
        self.fields, self.limits = {}, {}
        self.sent_seq = -1
        self.last_result = None

    def _inputs_reason(self):
        """Shared measured-OFF, freshness, disarm and resolved-limit gates."""
        f = self.fields
        if not f or f.get('boot_id') != self.boot or not 0 <= self.clock() - self.seen_at <= 2:
            return 'STALE'
        if f.get('pwm_duty') != '0':
            return 'OFF_REQUIRED'
        intent = load(self.arm_file)
        if (type(intent.get('armed')) is not bool or intent['armed'] is not False
                or intent.get('source') != 'OPERATOR_INTENT'
                or intent.get('physical_authority') != 'NONE'):
            return 'DISARM_REQUIRED'
        if (f.get('thermal_quality') != 'VALID' or f.get('electrical_quality') != 'VALID'
                or f.get('power_status') != 'OK' or f.get('raw_t2_status') != 'OK'):
            return 'INPUTS'
        try:
            values = {k: float(f[k]) for k in [
                'current_a', 'voltage_v', 'raw_t2_c', 'power_age_ms', 'thermal_age_ms']}
            if not all(math.isfinite(x) for x in values.values()):
                return 'INPUTS'
            if not all(0 <= values[k] <= 1500 for k in ['power_age_ms', 'thermal_age_ms']):
                return 'STALE'
            current, voltage, hot = (values[k] for k in ['current_a', 'voltage_v', 'raw_t2_c'])
            if current != 0:
                return 'OFF_REQUIRED'
            if int(f['seq']) < 0:
                return 'STALE'
            maximum = self.limits['current_max_a']
            low, high = self.limits['voltage_min_v'], self.limits['voltage_max_v']
            hot_max = self.limits['hot_side_max_c']
            if not all(math.isfinite(x) for x in (maximum, low, high, hot_max)):
                return 'LIMITS'
            if not (0 <= current <= maximum and low <= voltage <= high and hot <= hot_max):
                return 'UNSAFE'
        except (KeyError, ValueError, TypeError, OverflowError):
            return 'LIMITS'
        return 'READY'

    def _host_busy(self):
        # Unknown, missing, or failed arbitration is busy. Only an explicit
        # False from the gateway's sole-owner fence permits the write boundary.
        if not callable(self._host_command_pending):
            return True
        try:
            return self._host_command_pending() is not False
        except Exception:
            return True

    def reason(self):
        if (self.closed or self.status_io_failed or self.mailbox_io_failed
                or not callable(self._host_command_pending)):
            return 'UNAVAILABLE'
        f = self.fields
        if not f or f.get('boot_id') != self.boot or not 0 <= self.clock() - self.seen_at <= 2:
            return 'STALE'
        fault = f.get('fault_code', '')
        if not re.fullmatch(r'0x[0-9a-fA-F]{8}', fault):
            return 'INPUTS'
        if f.get('tec_state') != 'FAULT_LATCH' or int(fault, 16) == 0:
            return 'NO_FAULT'
        inputs_reason = self._inputs_reason()
        if inputs_reason != 'READY':
            return inputs_reason
        return 'READY' if self._auth else 'NO_AUTH'

    def _confirmed(self):
        f = self.fields
        if f.get('tec_state') not in ('COOLDOWN', 'OFF') or f.get('fault_code') != '0x00000000':
            return False
        if self._inputs_reason() != 'READY':
            return False
        return int(f['seq']) > self.sent_seq

    def publish(self):
        reason = 'PENDING' if self.pending else self.reason()
        value = {
            'owner_id': self.owner_id, 'boot_id': self.boot, 'updated_at': self.clock(),
            'authenticated': bool(self._auth and self.boot and not self.closed),
            'eligible': reason == 'READY', 'reason': reason,
            'pending_request_id': self.pending.get('request_id') if self.pending else None,
            'last_result': self.last_result,
        }
        path = self.directory / 'status.json'
        try:
            atomic(path, value)
            self.status_io_failed = False
        except OSError:
            # Do not leave an older eligible status usable during an outage.
            # The old status may also be left to expire if it cannot be removed.
            self.status_io_failed = True
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def finish(self, result):
        if result == 'CONFIRMED' and self.on_confirmed is not None:
            self.on_confirmed(self.boot)
        self.last_result = {'request_id': self.pending['request_id'], 'status': result,
                            'message': MESSAGES[result], 'boot_id': self.boot,
                            'completed_at': self.clock()}
        self.pending = self.ack = None
        try:
            (self.directory / 'request.json').unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # A stale mailbox must never be replayed as a fresh request.
            self.mailbox_io_failed = True

    def poll(self):
        if self.mailbox_io_failed:
            self.publish()
            return
        if self.pending:
            if self.ack and self.ack.get('result') != 'CLEARED':
                self.finish('REFUSED')
            elif self.ack and self._confirmed():
                self.finish('CONFIRMED')
            elif self.clock() - self.sent_at > 3:
                self.finish('TIMEOUT')
        else:
            request = load(self.directory / 'request.json')
            if request.get('request_id'):
                self.pending = request
                valid = request.get('owner_id') == self.owner_id and request.get('boot_id') == self.boot
                try:
                    created, expires = float(request['created_at']), float(request['expires_at'])
                    valid = valid and math.isfinite(created) and math.isfinite(expires)
                    valid = valid and 0 < expires - created <= 4 and created <= self.clock() <= expires
                except (KeyError, ValueError, TypeError, OverflowError):
                    valid = False
                if not valid or self.reason() != 'READY':
                    self.finish('REJECTED')
                else:
                    self.sent_at, self.sent_seq = self.clock(), int(self.fields['seq'])
                    if self._host_busy():
                        self.finish('REJECTED')
                    else:
                        try:
                            self.write_line('CLEAR ' + self._auth)
                        except Exception:
                            # Transport exceptions can contain the command bytes.
                            # They are deliberately neither logged nor propagated.
                            self._auth = None
                            self.finish('TRANSPORT')
        self.publish()

    def close(self):
        if not self.pending:
            request = load(self.directory / 'request.json')
            if request.get('request_id') and request.get('owner_id') == self.owner_id:
                self.pending = request
        if self.pending:
            self.finish('REJECTED')
        self.closed, self._auth = True, None
        self.publish()
