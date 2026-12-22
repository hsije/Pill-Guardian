"""MaixCAM2 hardware audio helpers; separate from the Pro 48k DAC path.

Playback goes through the vendored colleague `Speaker` (aplay pipe), because
maix `Player.play()` holds the GIL for the whole block and freezes the mic
thread and the asyncio loop (measured on MaixCAM2: choppy audio, 20%+ mic
data dropped). See device/o5_vendor/__init__.py.
"""
import io
import threading
import time
import wave

import numpy as np

from device.o5_vendor.audio_io import Speaker


CAPTURE_RATE = 16000
PLAY_RATE = 24000
PUT_BYTES = 4800  # 100 ms of 24 kHz S16 mono per Speaker.put, so stop() reacts fast.


class DrainingSpeaker(Speaker):
    """Vendored Speaker plus `drain()` for one-shot clips (VoxCPM playback).

    `Speaker.stop()` terminates aplay at once, which cuts the tail of a clip
    that is still inside the pipe. `drain()` waits until every byte handed to
    `put()` has been written to the sink and then lets aplay exit by itself.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._count_lock = threading.Lock()
        self._put_bytes = 0
        self._written_bytes = 0
        self._inflight = 0

    def put(self, pcm16, sample_rate):
        if self._closed or not pcm16:
            return
        if sample_rate != PLAY_RATE:
            raise ValueError('DrainingSpeaker counts bytes at 24 kHz only')
        with self._count_lock:
            self._put_bytes += len(pcm16)
        super().put(pcm16, sample_rate)

    def _write_audio(self, data):
        with self._count_lock:
            self._inflight += 1
        try:
            return super()._write_audio(data)
        finally:
            with self._count_lock:
                self._inflight -= 1
                self._written_bytes += len(data)

    def drained(self):
        with self._count_lock:
            return self._inflight == 0 and self._written_bytes >= self._put_bytes

    def drain(self, stop_event=None, timeout=60.0):
        """Return True once everything put() has reached the speaker."""
        deadline = time.monotonic() + timeout
        while not self.drained():
            if stop_event is not None and stop_event.is_set():
                return False
            if time.monotonic() >= deadline:
                return False
            if self._device_rate is None and self._q.empty():
                # No aplay and no maix Player: the loop discards blocks, so
                # nothing will ever be written. Report instead of waiting.
                time.sleep(.2)
                if self._device_rate is None and not self.drained():
                    raise RuntimeError('CAM2 playback sink unavailable (aplay/Player)')
            time.sleep(.05)
        proc = self._proc
        if proc is not None:
            # Let aplay play out its pipe buffer and exit on EOF instead of
            # being terminated by stop(); only kill if it does not finish.
            self._proc = None
            try:
                proc.stdin.close()
                proc.wait(timeout=max(1.0, deadline - time.monotonic()))
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        else:
            time.sleep(.3)  # maix Player fallback: play() blocks, add a short tail
        return True


class ContinuousRecorder:
    """Read MaixCAM2 Recorder at its ~100ms period, independent of network."""

    def __init__(self, recorder, max_seconds=3):
        self.recorder = recorder
        self.pending = bytearray()
        self.max_bytes = CAPTURE_RATE * 2 * max_seconds
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.error = None
        self.worker = threading.Thread(target=self._capture, daemon=True)
        self.worker.start()

    def _capture(self):
        next_read = time.monotonic()
        try:
            while not self.stop.is_set():
                if self.stop.wait(max(0, next_read - time.monotonic())):
                    break
                data = self.recorder.record(100)
                if data:
                    with self.lock:
                        self.pending.extend(bytes(data))
                        if len(self.pending) > self.max_bytes:
                            del self.pending[:len(self.pending) - self.max_bytes]
                next_read = max(next_read + .1, time.monotonic() + .01)
        except Exception as exc:
            self.error = exc

    def take_unit(self):
        with self.lock:
            if len(self.pending) < CAPTURE_RATE * 2:
                return None
            data = bytes(self.pending[-CAPTURE_RATE * 2:])
            self.pending.clear()
            return data

    def take_reference(self, finished, cancelled, max_seconds=8):
        """Keep recording until user finishes; cancellation never returns a WAV."""
        if not 1 <= max_seconds <= 10 or max_seconds * CAPTURE_RATE * 2 > self.max_bytes:
            raise ValueError('Reference recording exceeds capture buffer')
        deadline = time.monotonic() + max_seconds
        with self.lock:
            self.pending.clear()
        while not finished.is_set() and time.monotonic() < deadline:
            if cancelled.is_set():
                return None
            if self.error:
                raise RuntimeError('Recorder failed') from self.error
            time.sleep(.05)
        if cancelled.is_set():
            return None
        if not finished.is_set():
            raise TimeoutError('录音最长 10 秒，请重试')
        with self.lock:
            pcm = bytes(self.pending)
        if len(pcm) < CAPTURE_RATE * 2:
            raise ValueError('录音不足 1 秒，请重试')
        out = io.BytesIO()
        with wave.open(out, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(CAPTURE_RATE)
            wav.writeframes(pcm)
        return out.getvalue()

    def close(self):
        self.stop.set()
        self.worker.join(timeout=2)


def pcm16_to_float16k(pcm):
    if len(pcm) % 2:
        raise ValueError('Invalid S16 PCM')
    return (np.frombuffer(pcm, dtype='<i2').astype('<f4') / 32768).tobytes()


def float24_to_cam2(pcm):
    if len(pcm) % 4:
        raise ValueError('Invalid float32 PCM')
    return (np.clip(np.frombuffer(pcm, dtype='<f4'), -1, 1) * 32767).astype('<i2').tobytes()


def wav_pcm24(path):
    """Decode completed mono S16 WAV into the CAM2 player's 24kHz PCM.

    MAP's streaming WAV may leave RIFF/data sizes as 0xffffffff. Do not use
    getnframes() for allocation or duration; stop at the actual end of file.
    """
    with wave.open(str(path), 'rb') as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
            raise ValueError('Expected mono S16 WAV')
        rate = wav.getframerate()
        if rate not in (PLAY_RATE, PLAY_RATE * 2):
            raise ValueError('Expected mono S16 24k/48k WAV')
        chunks = []
        total = 0
        while True:
            data = wav.readframes(4800)
            if not data:
                break
            total += len(data)
            if total > 24 * 1024 * 1024:
                raise ValueError('WAV too large for CAM2 playback')
            if rate == PLAY_RATE * 2:
                samples = np.frombuffer(data, dtype='<i2')
                # Two-sample low-pass decimation for the Pro/CAM2 48k -> 24k path.
                if len(samples) % 2:
                    raise ValueError('Odd 48k sample count')
                data = ((samples[::2].astype(np.int32) + samples[1::2].astype(np.int32)) // 2).astype('<i2').tobytes()
            chunks.append(data)
    if not total:
        raise ValueError('Empty WAV')
    return b''.join(chunks)
