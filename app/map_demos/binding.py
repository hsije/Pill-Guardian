"""MAP device binding for the MaixCAM, following MAP's "MaixCAM 设备绑定对接指南" (2026-11-11).

The flow, in the guide's words and numbering (see INTEGRATION.md for the whole picture):
  2. read the QR code ({"v":2,"type":"maixcam_bind","base_url":...,"ticket":"mbp2_..."}), accept only a code made for
     THIS environment;
  3. POST .../claim  -> a 6-digit pairing code that the user types into the web page;
  4. POST .../{claim_id}/redeem (same request_id every time) until the user has confirmed -> binding_id + device API
     key; persist them BEFORE doing anything else, so a power cut cannot lose a key MAP already issued;
  5. GET /v1/models with key + signature (HTTP 200, even `data: []`), then POST .../{binding_id}/ack -> `bound`.
Every request is signed with the device's own P-256 key (devsig.py); every attempt gets a fresh nonce.

Things that are deliberate here:
  - the environment is fixed in code (environment.py); nothing a QR code or a server reply says can change where we
    send requests: a mismatching base_url is refused and the key MAP returned is not stored;
  - secrets never reach a log, an exception text or an Outcome message: the trace callback gets only the step name,
    the HTTP status, the business code and MAP's requestId;
  - the pairing code is shown through a callback only and is never written to disk;
  - a lost reply is recovered by repeating the SAME request_id; after a restart `resume()` does that.
`classify_inference_error` turns the error table of the guide into what the user should read and whether the stored
key must be removed (the device private key is always kept).
"""
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import devsig
from .map_http import TransportError

MODEL_LABEL = 'MaixCAM'          # shown in the web page; the guide's value. Whether MaixCAM2 may differ is an open question
CLAIM_PATH = '/api/device-bindings/maixcam/claim'
MAX_PAYLOAD = 1024
TICKET_RE = re.compile(r'mbp2_[A-Za-z0-9_\-]{8,256}')
UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
PAIRING_RE = re.compile(r'[0-9]{6}')
API_KEY_RE = re.compile(r'[\x21-\x7e]{16,256}')
DEFAULT_STATE_DIR = '/root/.config/modelbest'

MAX_WAIT_S = 300                 # overall cap for "waiting for the user" + "collecting the key"; the server's answer decides first
BACKOFF_S = (1, 2, 4)            # between attempts when the network or the service is unavailable
PROOF_RETRIES = 2                # a signature the server rejected is retried with a new nonce (clock, nonce collisions)
POLL_MIN_S, POLL_MAX_S = 1.0, 10.0

MESSAGES = {
    'no_clock': '板子时钟还没校准，请先连上网络（联网后会自动校准）',
    'expired': '二维码已过期或已被使用，请在网页点「刷新二维码」后重新扫描',
    'other_device': '这个二维码可能已被另一台设备使用，请刷新二维码后重新扫描',
    'timeout': '等待超时，请重新扫描二维码',
    'cancelled': '已取消',
    'offline': '无法连接 MAP，请检查开发板的 WiFi 和网络',
    'proof': '设备签名未通过，请检查开发板的时间是否正确',
    'revoked': '绑定已被解除，请重新扫码绑定',
    'key_invalid': '设备 Key 无效，请重新扫码绑定',
    'unavailable': 'MAP 服务暂时不可用，请稍后再试',
    'mismatch': '服务端返回的地址与当前环境不符，已拒绝',
    'unexpected': 'MAP 返回了无法处理的结果',
    'inconsistent': '绑定状态不一致，请在 MAP 网页解绑后重新绑定',
}


class BindingError(ValueError):
    """The QR code is not usable. The message is safe to show: it never contains the ticket."""


def mask(secret):
    """sk-…abcd: enough to recognise a key, useless to anyone else."""
    return 'sk-…' + secret[-4:] if secret else ''


def clean_label(value):
    return ''.join(ch for ch in str(value) if ch.isprintable()).strip()[:40]


# ---------------------------------------------------------------- the QR code

def parse_qr(text, env):
    """The ticket inside a scanned MAP binding code, or BindingError. Exact checks only; nothing is guessed."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_PAYLOAD:
        raise BindingError('二维码内容为空或过长')
    try:
        data = json.loads(text)
    except ValueError:
        raise BindingError('这不是 MAP 的绑定二维码')
    if not isinstance(data, dict) or data.get('type') != 'maixcam_bind':
        raise BindingError('这不是 MAP 的绑定二维码')
    version = data.get('v')
    if type(version) is not int or version != 2:
        raise BindingError('二维码版本不支持，请升级开发板应用')
    if data.get('base_url') != env.api_origin:
        raise BindingError('这个二维码不是为当前环境生成的')
    ticket = data.get('ticket')
    if not isinstance(ticket, str) or not TICKET_RE.fullmatch(ticket):
        raise BindingError('二维码里的票据格式不正确')
    return ticket


# ---------------------------------------------------------------- persistence

@dataclass(frozen=True)
class Binding:
    state: str                                   # 'issued' (key received, not yet activated) | 'bound'
    binding_id: str
    api_key: str = field(repr=False)
    base_url: str
    account: str = ''
    expires_at: str = ''                         # for 'issued': the activation deadline


@dataclass(frozen=True)
class Pending:
    claim_id: str
    request_id: str


@dataclass(frozen=True)
class Record:
    binding: Binding | None = None
    pending: Pending | None = None


class Store:
    """The device key and the binding record, in one private directory outside the OTA-managed release."""

    def __init__(self, directory=None):
        self.dir = Path(directory or os.environ.get('MAP_STATE_DIR', DEFAULT_STATE_DIR))

    @property
    def key_path(self):
        return self.dir / 'device_p256.pem'

    @property
    def record_path(self):
        return self.dir / 'binding.json'

    def _write(self, record_dict):
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        tmp = self.record_path.with_name(self.record_path.name + '.%d.tmp' % os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(record_dict, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.record_path)

    def load(self):
        """The stored record; an unreadable or tampered file counts as 'nothing stored'."""
        try:
            raw = json.loads(self.record_path.read_text(encoding='utf-8'))
            binding = raw.get('binding')
            pending = raw.get('pending')
            b = None
            if isinstance(binding, dict):
                b = Binding(state=binding['state'], binding_id=binding['binding_id'], api_key=binding['api_key'],
                            base_url=binding['base_url'], account=clean_label(binding.get('account', '')),
                            expires_at=str(binding.get('expires_at', '')))
                if (b.state not in ('issued', 'bound') or not UUID_RE.fullmatch(b.binding_id)
                        or not API_KEY_RE.fullmatch(b.api_key)):
                    b = None
            p = None
            if isinstance(pending, dict) and UUID_RE.fullmatch(str(pending.get('claim_id'))) and UUID_RE.fullmatch(str(pending.get('request_id'))):
                p = Pending(pending['claim_id'], pending['request_id'])
            return Record(b, p)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return Record()

    def _save(self, binding, pending):
        self._write({'v': 1,
                     'binding': None if binding is None else {
                         'state': binding.state, 'binding_id': binding.binding_id, 'api_key': binding.api_key,
                         'base_url': binding.base_url, 'account': binding.account, 'expires_at': binding.expires_at},
                     'pending': None if pending is None else {'claim_id': pending.claim_id, 'request_id': pending.request_id}})

    def save_pending(self, claim_id, request_id):
        self._save(self.load().binding, Pending(claim_id, request_id))

    def save_issued(self, binding):
        """Persist a freshly issued key. The claim it came from is finished, so it is dropped in the same write."""
        self._save(binding, None)

    def mark_bound(self):
        record = self.load()
        if record.binding is not None:
            self._save(Binding('bound', record.binding.binding_id, record.binding.api_key, record.binding.base_url,
                               record.binding.account, ''), None)

    def clear_pending(self):
        self._save(self.load().binding, None)

    def clear_binding(self):
        """Forget the API key (revoked or invalid). The device private key stays: it identifies this board."""
        self._save(None, None)

    def load_bound(self):
        binding = self.load().binding
        return binding if binding is not None and binding.state == 'bound' else None


# ---------------------------------------------------------------- results

@dataclass(frozen=True)
class Outcome:
    state: str       # bound | rescan | retry_later | revoked | cancelled | no_clock | offline | proof | timeout | error | idle
    message: str = ''

    @property
    def ok(self):
        return self.state == 'bound'


@dataclass
class Reply:
    status: int
    code: int | None = None
    data: dict | None = None
    request_id: str = ''
    err_type: str = ''
    bad: bool = False

    @property
    def ok(self):
        return self.status == 200 and not self.bad and (self.code is None or self.code == 0)

    @property
    def proof_failed(self):
        return self.code == 20006 or self.err_type == 'invalid_device_proof'

    @property
    def transient(self):
        return self.status in (429, 502, 503, 504) or self.status >= 500


def parse_reply(status, body, envelope):
    """Read a MAP reply. `envelope` is True for the binding service ({"requestId","code","message","data"}) and False
    for the model API (OpenAI style: plain JSON on success, {"error": {"type": ...}} on failure)."""
    try:
        doc = json.loads(body.decode('utf-8')) if body else None
    except (ValueError, UnicodeDecodeError):
        doc = None
    err_type = ''
    if isinstance(doc, dict) and isinstance(doc.get('error'), dict):
        err_type = str(doc['error'].get('type', ''))[:60]
    if status != 200:
        return Reply(status, err_type=err_type)
    if not envelope:
        return Reply(status, data=doc if isinstance(doc, dict) else None, err_type=err_type)
    if not isinstance(doc, dict) or type(doc.get('code')) is not int:
        return Reply(status, bad=True)               # 200 but not MAP's envelope: a captive portal or a broken proxy
    data = doc.get('data')
    return Reply(status, code=doc['code'], data=data if isinstance(data, dict) else None,
                 request_id=str(doc.get('requestId', ''))[:60], err_type=err_type)


class _Stop(Exception):
    pass


# ---------------------------------------------------------------- the flow

class Binder:
    """Runs the binding steps. Blocking; run it in a thread and pass `should_stop` to cancel.

    `transport(signed_request) -> (status, body_bytes)` may raise map_http.TransportError. Time, sleeping and ids are
    injectable so the whole flow runs in tests without waiting."""

    def __init__(self, env, key, store, transport, *, sleep=time.sleep, monotonic=time.monotonic, wall=time.time,
                 new_uuid=lambda: str(uuid.uuid4()), trace=None):
        self.env, self.key, self.store, self.transport = env, key, store, transport
        self.sleep, self.monotonic, self.wall, self.new_uuid = sleep, monotonic, wall, new_uuid
        self.trace = trace or (lambda *a: None)
        self.should_stop = lambda: False

    # -- plumbing -------------------------------------------------------

    def _pause(self, seconds):
        end = self.monotonic() + seconds
        while True:
            if self.should_stop():
                raise _Stop()
            left = end - self.monotonic()
            if left <= 0:
                return
            self.sleep(min(0.25, left))

    def _once(self, method, url, payload, api_key, envelope):
        request = devsig.build(self.key, method, url, payload=payload, api_key=api_key, now=self.wall())
        status, body = self.transport(request)
        reply = parse_reply(status, body, envelope)
        self.trace(url.rsplit('/', 1)[-1] if not url.endswith('/v1/models') else 'models', status, reply.code, reply.request_id)
        return reply

    def _call(self, method, url, payload=None, api_key=None, envelope=True):
        """One logical request: transient failures are retried, each attempt freshly signed. Returns the Reply, or None
        when the network never came back."""
        proof = net = 0
        while True:
            if self.should_stop():
                raise _Stop()
            try:
                reply = self._once(method, url, payload, api_key, envelope)
            except TransportError as e:
                self.trace('network', 0, None, e.kind)
                if net >= len(BACKOFF_S):
                    return None
                self._pause(BACKOFF_S[net])
                net += 1
                continue
            if reply.proof_failed and proof < PROOF_RETRIES:
                proof += 1
                continue
            if reply.transient and net < len(BACKOFF_S):
                self._pause(BACKOFF_S[net])
                net += 1
                continue
            return reply

    def _portal(self, path):
        return self.env.portal_origin + path

    # -- steps ----------------------------------------------------------

    def bind(self, ticket, on_pairing_code=None, should_stop=None):
        """Claim `ticket`, show the pairing code, wait for the user, collect the key, activate. Returns an Outcome."""
        self.should_stop = should_stop or (lambda: False)
        try:
            if not devsig.clock_looks_valid(self.wall()):
                return Outcome('no_clock', MESSAGES['no_clock'])
            claim = self._claim(ticket)
            if isinstance(claim, Outcome):
                return claim
            self.store.save_pending(claim['claim_id'], claim['request_id'])
            if on_pairing_code is not None:
                on_pairing_code(claim['pairing_code'])
            issued = self._redeem(claim['claim_id'], claim['request_id'], claim['poll'])
            if isinstance(issued, Outcome):
                self.store.clear_pending()
                return issued
            return self._activate(issued)
        except _Stop:
            self.store.clear_pending()
            return Outcome('cancelled', MESSAGES['cancelled'])

    def resume(self, should_stop=None):
        """After a restart: finish an activation that was interrupted, or recover a key from an interrupted claim."""
        self.should_stop = should_stop or (lambda: False)
        record = self.store.load()
        try:
            if record.binding is not None and record.binding.state == 'bound':
                return Outcome('bound', f'已绑定账号 {record.binding.account}'.rstrip())
            if record.binding is None and record.pending is None:
                return Outcome('idle')                                     # nothing to continue: the clock does not matter
            if not devsig.clock_looks_valid(self.wall()):
                return Outcome('no_clock', MESSAGES['no_clock'])
            if record.binding is not None:
                return self._activate(record.binding)
            return self._recover(record.pending)
        except _Stop:
            return Outcome('cancelled', MESSAGES['cancelled'])

    def check(self, should_stop=None):
        """Is the stored binding still good? Asks MAP with the same signed model-list request that activates a binding.

        'bound': yes. 'revoked': it was removed on the MAP web page, so the key is forgotten here (the device key stays).
        'rescan': MAP does not know the key any more (also forgotten). 'retry_later': MAP could not be reached, nothing
        changed. 'idle': nothing is stored. Nothing is sent when nothing is stored."""
        self.should_stop = should_stop or (lambda: False)
        binding = self.store.load_bound()
        if binding is None:
            return Outcome('idle')
        if not devsig.clock_looks_valid(self.wall()):
            return Outcome('no_clock', MESSAGES['no_clock'])
        try:
            verified = self._verify_models(binding)
        except _Stop:
            return Outcome('cancelled', MESSAGES['cancelled'])
        return Outcome('bound', f'已绑定账号 {binding.account}'.rstrip()) if verified is None else verified

    def _claim(self, ticket):
        reply = self._call('POST', self._portal(CLAIM_PATH), {
            'ticket': ticket, 'public_key': self.key.public_key_for_claim(), 'model': MODEL_LABEL})
        if reply is None:
            return Outcome('offline', MESSAGES['offline'])
        if not reply.ok:
            return self._failure(reply, claim_phase=True)
        data = reply.data or {}
        claim_id, pairing, poll = data.get('claim_id'), data.get('pairing_code'), data.get('poll_interval_seconds', 2)
        if (not isinstance(claim_id, str) or not UUID_RE.fullmatch(claim_id) or not isinstance(pairing, str)
                or not PAIRING_RE.fullmatch(pairing) or isinstance(poll, bool) or not isinstance(poll, (int, float))):
            return Outcome('error', MESSAGES['unexpected'])
        return {'claim_id': claim_id, 'pairing_code': pairing, 'request_id': self.new_uuid(),
                'poll': min(POLL_MAX_S, max(POLL_MIN_S, float(poll)))}

    def _redeem(self, claim_id, request_id, poll):
        url = self._portal(f'/api/device-bindings/maixcam/{claim_id}/redeem')
        deadline = self.monotonic() + MAX_WAIT_S
        while True:
            reply = self._call('POST', url, {'request_id': request_id})
            if reply is None:
                return Outcome('offline', MESSAGES['offline'])
            if reply.ok:
                status = (reply.data or {}).get('status')
                if status == 'waiting_confirmation':
                    if self.monotonic() >= deadline:
                        return Outcome('timeout', MESSAGES['timeout'])
                    self._pause(poll)
                    continue
                if status == 'issued':
                    return self._accept_key(reply.data)
                return Outcome('error', MESSAGES['unexpected'])
            return self._failure(reply, claim_phase=True)

    def _recover(self, pending):
        """Redeem once more with the SAME request_id: a reply lost to a power cut still gets its key."""
        url = self._portal(f'/api/device-bindings/maixcam/{pending.claim_id}/redeem')
        reply = self._call('POST', url, {'request_id': pending.request_id})
        if reply is None:
            return Outcome('retry_later', MESSAGES['offline'])           # keep the claim: try again at the next start
        if reply.ok and (reply.data or {}).get('status') == 'issued':
            accepted = self._accept_key(reply.data)
            return self._activate(accepted) if isinstance(accepted, Binding) else accepted
        self.store.clear_pending()                                        # waiting (the code cannot be shown again) or gone
        if reply.ok:
            return Outcome('rescan', MESSAGES['timeout'])
        return self._failure(reply, claim_phase=True)

    def _accept_key(self, data):
        binding_id, api_key, base_url = data.get('binding_id'), data.get('api_key'), data.get('base_url')
        if (not isinstance(binding_id, str) or not UUID_RE.fullmatch(binding_id) or not isinstance(api_key, str)
                or not API_KEY_RE.fullmatch(api_key)):
            return Outcome('error', MESSAGES['unexpected'])
        if base_url != self.env.api_origin:
            return Outcome('error', MESSAGES['mismatch'])                  # the key is NOT stored
        binding = Binding('issued', binding_id, api_key, base_url, clean_label(data.get('account', '')),
                          str(data.get('expires_at', ''))[:40])
        self.store.save_issued(binding)                                    # before anything else can fail
        return binding

    def _activate(self, binding):
        """Step 5: verify the key with a signed GET /v1/models, then acknowledge. Any failure keeps the issued record,
        so the next start (or the next tap) continues from here."""
        verified = self._verify_models(binding)
        if verified is not None:
            return verified
        ack_url = self._portal(f'/api/device-bindings/maixcam/{binding.binding_id}/ack')
        retried_models = False
        while True:
            reply = self._call('POST', ack_url, {}, api_key=binding.api_key)
            if reply is None:
                return Outcome('retry_later', MESSAGES['offline'])
            if reply.ok and (reply.data or {}).get('status') == 'bound':
                self.store.mark_bound()
                return Outcome('bound', f'已绑定账号 {binding.account}'.rstrip())
            if reply.code == 30007 and not retried_models:                 # "model list not verified before activation"
                retried_models = True
                verified = self._verify_models(binding)
                if verified is not None:
                    return verified
                continue
            if reply.code == 30001:                                        # the binding is not there any more: check by asking for models
                check = self._call('GET', self.env.api_origin + '/v1/models', api_key=binding.api_key, envelope=False)
                if check is not None and check.status == 401 and check.err_type == 'device_binding_revoked':
                    self.store.clear_binding()
                    return Outcome('revoked', MESSAGES['revoked'])
                return Outcome('error', MESSAGES['inconsistent'])
            return self._failure(reply, claim_phase=False)

    def _verify_models(self, binding):
        """None when the key works, otherwise the Outcome that ends the attempt."""
        reply = self._call('GET', self.env.api_origin + '/v1/models', api_key=binding.api_key, envelope=False)
        if reply is None:
            return Outcome('retry_later', MESSAGES['offline'])
        if reply.status == 200:
            return None
        if reply.status == 401 and reply.err_type == 'device_binding_revoked':
            self.store.clear_binding()
            return Outcome('revoked', MESSAGES['revoked'])
        if reply.proof_failed:
            return Outcome('proof', MESSAGES['proof'])
        if reply.status == 401:
            self.store.clear_binding()
            return Outcome('rescan', MESSAGES['key_invalid'])
        failure = classify_inference_error(reply.status, b'')
        return Outcome('retry_later' if failure.kind in ('server', 'busy') else 'error', failure.message)

    def _failure(self, reply, claim_phase):
        if reply.proof_failed:
            return Outcome('proof', MESSAGES['proof'])
        if claim_phase and reply.code == 30001:
            return Outcome('rescan', MESSAGES['expired'])
        if claim_phase and reply.code == 30007:
            return Outcome('rescan', MESSAGES['other_device'])
        if reply.status != 200 or reply.bad:
            return Outcome('error', MESSAGES['unavailable'] + f'（HTTP {reply.status}）')
        return Outcome('error', MESSAGES['unexpected'] + f'（错误码 {reply.code}）')


# ---------------------------------------------------------------- errors during use

@dataclass(frozen=True)
class InferenceFailure:
    kind: str            # revoked | proof | not_allowed | account | quota | busy | server | unauthorized | error
    message: str
    clear_binding: bool


def classify_inference_error(status, body):
    """The guide's error table for model requests. Decides on MAP's `error.type` first, then on the status code.
    Only `device_binding_revoked` removes the stored key; every other failure keeps the credentials."""
    err_type = ''
    try:
        doc = json.loads(body.decode('utf-8')) if body else None
        if isinstance(doc, dict) and isinstance(doc.get('error'), dict):
            err_type = str(doc['error'].get('type', '')).lower()
    except (ValueError, UnicodeDecodeError, AttributeError):
        pass
    if err_type == 'device_binding_revoked':
        return InferenceFailure('revoked', MESSAGES['revoked'], True)
    if err_type == 'invalid_device_proof':
        return InferenceFailure('proof', MESSAGES['proof'], False)
    if err_type == 'device_binding_not_allowed':
        return InferenceFailure('not_allowed', '当前绑定的账号没有 MaixCAM 的使用权限', False)
    if err_type == 'account_disabled':
        return InferenceFailure('account', 'MAP 账号已被禁用', False)
    if err_type == 'insufficient_quota' or status == 402:
        return InferenceFailure('quota', '额度不足，请到 MAP 平台充值或领取积分', False)
    if status == 429:
        return InferenceFailure('busy', '请求太频繁，请稍后再试', False)
    if status >= 500:
        return InferenceFailure('server', MESSAGES['unavailable'], False)
    if status == 403:
        return InferenceFailure('account', 'MAP 账号已被禁用或没有权限', False)
    if status == 401:
        return InferenceFailure('unauthorized', 'MAP 没有接受这次请求（401）', False)
    if status == 400:
        try:
            doc = json.loads(body.decode('utf-8')) if body else None
            err = doc.get('error', {}) if isinstance(doc, dict) else {}
            detail = err.get('message') or err.get('code') or err.get('type')
            if detail:
                return InferenceFailure('error', f'MAP 请求不合法：{str(detail)[:90]}', False)
        except (ValueError, UnicodeDecodeError, AttributeError):
            pass
    return InferenceFailure('error', f'MAP 返回了错误（HTTP {status}）', False)
