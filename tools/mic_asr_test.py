import array, math, sys, time, wave
sys.path.insert(0, "/maixapp/modelbest/current/apps/map_omni_cam2")
from maix import audio

def stats(pcm_bytes):
    a = array.array('h'); a.frombytes(pcm_bytes[:len(pcm_bytes)//2*2])
    if not a: return 0, 0
    rms = math.sqrt(sum(x*x for x in a)/len(a))
    return round(rms), max(abs(x) for x in a)

# 1) mic ambient record 5s (official speech-app pattern: record(-1) accumulate)
rec = audio.Recorder(sample_rate=16000, channel=1, block=False)
rec.volume(70)
pcm = b""
t0 = time.time()
while time.time() - t0 < 5:
    chunk = rec.record(-1)
    if chunk: pcm += bytes(chunk)
    time.sleep(0.05)
print("MIC_5S bytes=", len(pcm), "rms,peak=", stats(pcm))
with wave.open("/root/smoke/mic_test.wav", "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(pcm)
try: rec.stop()
except Exception: pass

# 2) SenseVoice on cloned wav (48k -> 16k decimate x3)
from maix import sensevoice, app
try:
    app.set_sys_config_kv('npu', 'ai_isp', '0')
    print("AI_ISP_OFF_SET")
except Exception as e:
    print("AI_ISP_OFF_FAILED:", repr(e))
asr = sensevoice.Sensevoice("/root/models/sensevoice-maixcam2/model.mud", stream=False)
asr.start()
t0 = time.time()
while time.time() - t0 < 30 and not asr.is_ready(block=False):
    time.sleep(0.5)
print("ASR_READY", asr.is_ready(block=False))
with wave.open("/root/smoke/voice_clone.wav", "rb") as w:
    parts = []
    while True:
        chunk = w.readframes(4800)
        if not chunk: break
        parts.append(chunk)
    raw = b"".join(parts)
a = array.array('h'); a.frombytes(raw)
pcm16 = array.array('h', (a[i] for i in range(0, len(a)-2, 3))).tobytes()
try:
    text = asr.refer(audio_data=pcm16)
    print("ASR_CLONE_TEXT:", text)
except Exception as e:
    print("ASR_CLONE_ERROR:", repr(e))
try: asr.stop()
except Exception: pass
print("MIC_ASR_TEST_DONE")
