"""MAP MiniCPM-o 4.5 video duplex protocol, independent of board drivers."""
import base64
import binascii
import json
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from . import devsig
from .config import RELAY_HOST, relay_enabled


URL = 'wss://api.modelbest.cn/v1/realtime?mode=video&model=MiniCPM-o-4.5-Realtime'
SIGN_URL = 'https://api.modelbest.cn/v1/realtime?mode=video&model=MiniCPM-o-4.5-Realtime'   # the handshake as a plain GET, for signing
MAX_AUDIO = 16000 * 4  # At most one second of 16kHz mono float32 PCM.
MAX_JPEG = 512 * 1024  # Leave room for 1s audio and base64 in a 2 MiB frame.
MAX_OUTPUT_AUDIO = 24000 * 4 * 5


@asynccontextmanager
async def open_realtime(key, signer=None):
    """Connect with a MAP Bearer key, verified by TLS; caller owns the session.

    `signer` is the board's devsig.DeviceKey when `key` is a bound device key: the WebSocket handshake (a GET
    upgrade) is then signed like any other request, with `@query` carrying the real query string. Measured
    2026-11-13: MAP's realtime endpoint answers 401 invalid_api_key for a device key with and without a signature -
    it does not know device keys yet. This is ready for the day it does."""
    relay = relay_enabled()
    if not key and not relay:
        raise ValueError('MAP key is required')
    import websockets
    # websockets 10.x runs on the Pro; newer desktop versions use a new name.
    header_name = 'additional_headers' if int(websockets.__version__.split('.')[0]) >= 14 else 'extra_headers'
    options = {} if relay else {header_name: {'Authorization': 'Bearer ' + key}}
    if signer is not None and not relay:
        signed = devsig.build(signer, 'GET', SIGN_URL, api_key=key,
                              sign_query='?' + urlsplit(SIGN_URL).query)
        options = {header_name: dict(signed.headers)}
    url = 'ws://' + RELAY_HOST + '/v1/realtime?mode=video&model=MiniCPM-o-4.5-Realtime' if relay else URL
    async with websockets.connect(url, max_size=2 << 20, open_timeout=12, **options) as ws:
        yield ws


class RealtimeSession:
    """Protocol state machine; no board access or credential persistence."""

    def __init__(self, websocket, system_prompt='你是一个简洁的语音视觉助手。'):
        self.ws = websocket
        self.system_prompt = system_prompt
        self.state = 'waiting'
        self.session_id = None

    async def receive(self):
        event = json.loads(await self.ws.recv())
        kind = event.get('type')
        if kind in ('session.queued', 'session.queue_update'):
            if self.state != 'waiting':
                return {'type': 'ignored'}
            return {'type': 'queued', 'position': event.get('position')}
        if kind == 'session.queue_done':
            if self.state in ('closing', 'closed'):
                return {'type': 'ignored'}
            if self.state != 'waiting':
                raise ValueError('Unexpected queue_done')
            await self.ws.send(json.dumps({'type': 'session.init', 'payload': {
                'system_prompt': self.system_prompt,
            }}, ensure_ascii=False))
            self.state = 'initializing'
            return {'type': 'initializing'}
        if kind == 'session.created':
            if self.state in ('closing', 'closed'):
                return {'type': 'ignored'}
            if self.state != 'initializing':
                raise ValueError('Unexpected session.created')
            self.state = 'ready'
            self.session_id = event.get('session_id')
            return {'type': 'ready', 'session_id': self.session_id}
        if kind == 'response.output.delta':
            if self.state == 'closing':
                return {'type': 'ignored'}
            if self.state != 'ready':
                raise ValueError('Output before session.ready')
            output_kind = event.get('kind')
            if output_kind == 'text':
                return {'type': 'text', 'text': event.get('text', '')}
            if output_kind == 'listen':
                return {'type': 'listen'}
            if output_kind == 'audio':
                encoded = event.get('audio')
                if not isinstance(encoded, str) or len(encoded) > (MAX_OUTPUT_AUDIO * 4 // 3 + 8):
                    raise ValueError('Missing or oversized output audio')
                try:
                    audio = base64.b64decode(encoded, validate=True)
                except binascii.Error as exc:
                    raise ValueError('Invalid output audio') from exc
                if not audio or len(audio) % 4 or len(audio) > MAX_OUTPUT_AUDIO:
                    raise ValueError('Invalid float32 output audio length')
                return {'type': 'audio', 'pcm_f32_24k': audio}
        if kind == 'error':
            self.state = 'closed'
            error = event.get('error') or {}
            return {'type': 'error', 'code': error.get('code', 'unknown')}
        if kind == 'session.closed':
            self.state = 'closed'
            return {'type': 'closed', 'reason': event.get('reason')}
        return {'type': 'ignored'}

    async def send_input(self, pcm_f32_16k, jpeg):
        if self.state != 'ready':
            raise RuntimeError('Wait for session.created before sending media')
        if not isinstance(pcm_f32_16k, bytes) or not 0 < len(pcm_f32_16k) <= MAX_AUDIO or len(pcm_f32_16k) % 4:
            raise ValueError('Audio must be 16kHz mono float32 PCM (up to one second)')
        if not isinstance(jpeg, bytes) or not 4 <= len(jpeg) <= MAX_JPEG or not jpeg.startswith(b'\xff\xd8') or not jpeg.endswith(b'\xff\xd9'):
            raise ValueError('JPEG frame required (up to 512 KiB)')
        await self.ws.send(json.dumps({'type': 'input.append', 'input': {
            'audio': base64.b64encode(pcm_f32_16k).decode('ascii'),
            'video_frames': [base64.b64encode(jpeg).decode('ascii')],
            'max_slice_nums': 1,
        }}))

    async def close(self):
        if self.state in ('closed', 'closing'):
            return
        self.state = 'closing'
        await self.ws.send(json.dumps({'type': 'session.close', 'reason': 'user_stop'}))
