"""MiniCPM-V image question answering on MAP's Chat Completions API."""
import base64
import json
import time
import urllib.error
from urllib.request import Request

from . import devsig, environment
from .config import RELAY_HOST, relay_enabled
from .map_http import open_no_redirect


MODEL = 'MiniCPM-V-4.7-1B'
OCR_MODEL = 'MiniCPM-OCR-1.0'      # measured 2026-11-13: reachable through chat completions with a device key
OCR_PROMPT = '请识别并输出图片中的所有文字，保持原有排版。'
MAX_JPEG = 4 * 1024 * 1024


def vision_request(jpeg, prompt, model=MODEL):
    if not isinstance(jpeg, bytes) or not 4 <= len(jpeg) <= MAX_JPEG or not jpeg.startswith(b'\xff\xd8') or not jpeg.endswith(b'\xff\xd9'):
        raise ValueError('Expected JPEG bytes (up to 4 MiB)')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('Prompt is required')
    return {'model': model, 'messages': [{'role': 'user', 'content': [
        {'type': 'text', 'text': prompt},
        {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + base64.b64encode(jpeg).decode('ascii')}},
    ]}], 'stream': False}


def chat_url():
    return environment.current().api_origin + '/v1/chat/completions'


def describe_jpeg(key, jpeg, prompt, *, opener=open_no_redirect, signer=None, model=MODEL):
    """Ask MiniCPM-V about a photo. `signer` is the board's devsig.DeviceKey when `key` is a bound device key: MAP
    then wants a signature on every request, made over the exact bytes that are sent."""
    relay = relay_enabled()
    if not key and not relay:
        raise ValueError('MAP key is required')
    payload = vision_request(jpeg, prompt, model=model)
    for attempt in range(2):
        if signer is not None and not relay:
            # A retry needs a fresh nonce/timestamp/signature.
            signed = devsig.build(signer, 'POST', chat_url(), payload=payload, api_key=key)
            request = Request(signed.url, data=signed.body, method='POST', headers=signed.headers)
        else:
            headers = {'Content-Type': 'application/json'}
            if not relay:
                headers['Authorization'] = 'Bearer ' + key
            request = Request('http://' + RELAY_HOST + '/v1/chat/completions' if relay else chat_url(),
                              data=json.dumps(payload).encode('utf-8'), method='POST', headers=headers)
        try:
            with opener(request, timeout=60) as response:
                data = json.load(response)
            break
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == 1:
                raise
            time.sleep(.7)
    text = data['choices'][0]['message']['content']
    if not isinstance(text, str) or not text.strip():
        raise ValueError('No text answer in MAP response')
    return text
