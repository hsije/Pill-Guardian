"""VoxCPM2 speech synthesis: SSE audio chunks to an atomic WAV output."""
import base64
import binascii
import json
import os
import tempfile
from pathlib import Path
from urllib.request import Request

from . import devsig
from .config import RELAY_HOST, relay_enabled
from .map_http import open_no_redirect


URL = 'https://api.modelbest.cn/v1/audio/speech'
MODEL = 'VoxCPM2'
MAX_REFERENCE = 5 * 1024 * 1024
MAX_OUTPUT = 32 * 1024 * 1024


def speech_request(text, reference_wav=None):
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Text is required')
    payload = {'model': MODEL, 'input': text, 'response_format': 'wav'}
    if reference_wav is not None:
        if (not isinstance(reference_wav, bytes) or not 12 <= len(reference_wav) <= MAX_REFERENCE or
                not reference_wav.startswith(b'RIFF') or reference_wav[8:12] != b'WAVE'):
            raise ValueError('Reference must be WAV bytes (up to 5 MiB)')
        payload['ref_audio'] = 'data:audio/wav;base64,' + base64.b64encode(reference_wav).decode('ascii')
    return payload


def synthesize_wav(key, text, output, *, reference_wav=None, opener=open_no_redirect, signer=None):
    """`signer` is the board's devsig.DeviceKey when `key` is a bound device key: the request is then signed like
    every other one. Measured 2026-11-13: MAP's speech endpoint answers 401 invalid_api_key for a device key with
    or without a signature - it does not know device keys yet. This is ready for the day it does."""
    relay = relay_enabled()
    if not key and not relay:
        raise ValueError('MAP key is required')
    payload = speech_request(text, reference_wav)
    if signer is not None and not relay:
        signed = devsig.build(signer, 'POST', URL, payload=payload, api_key=key)
        request = Request(signed.url, data=signed.body, method='POST', headers=signed.headers)
    else:
        body = json.dumps(payload).encode('utf-8')
        headers = {'Content-Type': 'application/json'}
        if not relay:
            headers['Authorization'] = 'Bearer ' + key
        request = Request('http://' + RELAY_HOST + '/v1/audio/speech' if relay else URL,
                          data=body, method='POST', headers=headers)
    output = Path(output)
    completed = False
    total = 0
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='wb', prefix='.speech-', suffix='.wav', dir=output.parent, delete=False) as file:
            temp = Path(file.name)
            with opener(request, timeout=120) as response:
                for raw in response:
                    line = raw.decode('utf-8').strip() if isinstance(raw, bytes) else raw.strip()
                    if not line.startswith('data: '):
                        continue
                    event = json.loads(line[6:])
                    if event.get('type') == 'speech.audio.done':
                        completed = True
                        break
                    if event.get('type') == 'speech.audio.delta':
                        encoded = event.get('audio') or event.get('delta')
                        if not isinstance(encoded, str):
                            raise ValueError('Missing audio in speech delta')
                        try:
                            chunk = base64.b64decode(encoded, validate=True)
                        except binascii.Error as exc:
                            raise ValueError('Invalid base64 audio') from exc
                        total += len(chunk)
                        if total > MAX_OUTPUT:
                            raise ValueError('Speech output exceeds 32 MiB')
                        file.write(chunk)
                    elif event.get('type') == 'error':
                        raise ValueError('MAP speech request failed')
        if not completed or total < 12:
            raise ValueError('MAP speech SSE did not complete')
        with temp.open('rb') as file:
            header = file.read(12)
        if not header.startswith(b'RIFF') or header[8:12] != b'WAVE':
            raise ValueError('MAP speech output is not a WAV file')
        os.replace(temp, output)
        return output
    finally:
        if temp is not None and temp.exists():
            temp.unlink()
