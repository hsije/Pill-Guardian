"""Local shim: the only symbol audio_io.py imports from upstream `o5.protocol`.

Copied from upstream protocol.py (resample_pcm16) so the vendored modules do
not pull in the o5 session protocol, which this project does not use.
"""
from __future__ import annotations

import numpy as np


def resample_pcm16(pcm16: bytes, rate_from: int, rate_to: int) -> bytes:
    """线性插值重采样 PCM16（用于播放端 24k->48k 之类的兜底）。"""
    if rate_from == rate_to or not pcm16:
        return pcm16
    src = np.frombuffer(pcm16, dtype="<i2").astype(np.float32)
    n_out = int(len(src) * rate_to / rate_from)
    if n_out <= 0:
        return b""
    idx = np.linspace(0.0, len(src) - 1, n_out)
    out = np.interp(idx, np.arange(len(src)), src)
    return np.rint(np.clip(out, -32768, 32767)).astype("<i2").tobytes()
