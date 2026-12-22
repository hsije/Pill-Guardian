"""音频管线：麦克风采集（1 秒 unit 聚合）+ 扬声器流式播放。

设计要点（针对测试报告暴露的问题）：
- 采集线程只做一件事：record() 轮询 -> 累积 -> 凑满 32000 字节立即回调，
  回调内部是 call_soon_threadsafe（非阻塞），绝不因为网络/发送拖慢录音节奏。
  旧脚本的"created 后 30s 才发第一个 unit / 发送间隔不均匀"就是阻塞式调度造成的。
- 静音 = 全零片段照发（音频时钟红线：服务端按 1s unit 计步）。
- 播放线程独立，queue 有界丢最旧；Player 不支持 24000Hz 时自动回退 48000 + 线性重采样。
- 播放首选 aplay 子进程（plughw:0,1 管道写入）：maix Player.play() 的 C 绑定在阻塞
  播放期间不释放 GIL，TTS 期间会把整个进程冻结住（麦克风丢数据/事件循环滞后秒级）；
  aplay 不可用时才回退 Player。
- 回声缓解（三层，按侵入性递增）：
  1) AEC（audio.echoCancel，默认开）：NLMS 自适应滤波（o5/aec.py），扬声器写出流
     作为远端参考，在麦克风上行前对冲公放回灌，保留全双工打断能力；
  2) ducking（audio.micDuckWhilePlaying，默认 0.4）：播放期间麦克风增益压到 0.4，
     压制 AEC 残余回声（近场人声能量高、打断不受影响）；
  3) 硬门控（audio.micGateWhilePlaying，默认关）：播放期间直接置零——半双工，
     放弃打断，仅在前两层失效时兜底。

MaixPy 4.12.5 实测 API（见 docs/api-stubs/audio.pyi）：
- Recorder(path='', sample_rate, format, channel)，流模式无参 record() 读缓存。
- Player(path='', sample_rate, format, channel)，play(bytes)；volume 暂不支持。
- MaixCAM2 无 get_remaining_frames / mute / block 参数。
"""

from __future__ import annotations

import logging
import math
import queue
import threading
import time

import numpy as np

log = logging.getLogger("o5.audio")

INPUT_RATE = 16000
UNIT_BYTES = INPUT_RATE * 2          # 16000 采样 * 2 字节 = 1 秒
POLL_INTERVAL_S = 0.025              # 采集轮询周期
SUPPORTED_OUTPUT_RATES = (16000, 24000, 48000)
FALLBACK_RATE = 48000
PLAY_QUEUE_CAP = 120                 # ~ 每块几十 ms，余量充足
BURST_GAP_S = 0.3                    # 播放突发判定间隔
MAX_BLOCK_S = 0.60                   # 合块播放上限：减少 play() 边界间隙（爆音主源）
LEAD_S = 0.12                        # 突发首块前导缓冲：吸收 GIL 抖动造成的供流中断
FADE_MS = 2.0                        # 块缘线性淡入/淡出：掩盖设备逐块起播的波形跳变
FAR_DRAIN_MARGIN_S = 0.20            # far 保活排水余量：距登记的播放结束不足它时不补静音


def _vol_gain(vol: int) -> float:
    """0-100 音量 -> 幅度增益（感知曲线，50% 约三分之一幅度）。"""
    v = max(0, min(100, int(vol))) / 100.0
    return v ** 1.6


class MicLevelTracker:
    """给 UI / 回声排查用的电平（dBFS + 线性 RMS，同一次遍历算出）。"""

    def __init__(self):
        self.db = -90.0
        self.rms = 0.0            # 线性 RMS（0~1，除以 32768 归一）

    def update(self, pcm16: bytes) -> None:
        try:
            arr = np.frombuffer(pcm16, dtype="<i2")
            if not len(arr):
                return
            f = arr.astype(np.float32) / 32768.0
            self.rms = float(np.sqrt(np.mean(np.square(f))))
            self.db = max(-90.0, 20.0 * math.log10(self.rms)) if self.rms > 0 else -90.0
        except Exception:
            pass


class Speaker:
    """独立线程的流式播放器。"""

    def __init__(self, *, output_rate: int = 24000, volume: int = 80,
                 timing=None, log=log, aec=None, near_active=None):
        self._want_rate = output_rate
        self._volume = volume
        self._gain = _vol_gain(volume)   # 软件音量（aplay/Player 都吃这条增益）
        self._timing = timing
        self._aec = aec              # 回声消除的远端参考（写出流喂给它）
        self._near_active = near_active   # callable->bool：近端（麦克风）是否在跑
        self._q: queue.Queue = queue.Queue(maxsize=PLAY_QUEUE_CAP)
        self._player = None
        self._proc = None          # aplay 播放子进程（GIL 友好通道）
        self._device_rate: int | None = None
        self._closed = False
        self._thread = threading.Thread(target=self._loop, name="o5-speaker", daemon=True)
        # 回声门控窗口：播放将结束的时刻（mono）
        self._play_until = 0.0
        self._gate_lock = threading.Lock()
        self._last_activity = 0.0
        self._dropped = 0
        self._last_play_end = 0.0    # 上一块 play() 返回时刻（块间隙埋点用）
        self._far_wall: float | None = None   # far 保活基准（上次覆盖到的墙钟）

    # -- 对外 ------------------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def put(self, pcm16: bytes, sample_rate: int) -> None:
        if self._closed or not pcm16:
            return
        try:
            self._q.put_nowait((pcm16, sample_rate))
        except queue.Full:
            try:
                self._q.get_nowait()   # 丢最旧保实时
                self._q.put_nowait((pcm16, sample_rate))
                self._dropped += 1
                if self._dropped % 10 == 1:
                    log.warning("播放队列溢出，已丢弃 %d 块", self._dropped)
            except queue.Empty:
                pass

    def set_volume(self, vol: int) -> None:
        """软件音量（0-100），播放线程下一块即生效。"""
        self._volume = max(0, min(100, int(vol)))
        self._gain = _vol_gain(self._volume)
        log.info("扬声器音量: %d%%", self._volume)

    def playing(self, tail_s: float = 0.2) -> bool:
        """扬声器是否正在（或刚结束）出声 —— 麦克风门控用。"""
        with self._gate_lock:
            return time.monotonic() < self._play_until + tail_s

    def stop(self, timeout: float = 3.0) -> None:
        self._closed = True
        try:
            self._q.put_nowait((None, 0))
        except queue.Full:
            pass
        self._thread.join(timeout)
        self._close_sinks()

    def _close_sinks(self) -> None:
        """关掉所有播放通道（aplay 子进程 / maix Player）。"""
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        p = self._player
        self._player = None
        if p is not None:
            try:
                p.finish()
            except Exception:
                pass

    # -- 内部 ------------------------------------------------------------

    def _loop(self) -> None:
        # 播放线程提权（同 mic 线程）：高负载下 aplay 写入被饿会积压，
        # 实际出声尾巴比 _play_until 预估晚 0.5~2s——duck/gate 尾沿盖不住，
        # TTS 结尾漏进服务端（自触发循环路径）。
        try:
            import os as _os
            _os.nice(-5)
            log.info("扬声器线程已提权（nice -5）")
        except Exception:
            pass
        while not self._closed:
            try:
                pcm16, rate = self._q.get(timeout=0.1)
            except queue.Empty:
                # 空闲也要推进 AEC far 时钟（推等长静音，内部有排水护栏）：
                # 对齐映射锚定在 far 推进位置上，一停推，句尾回声（aplay
                # 排水 + 混响）就对不上参考，~900ms 后还会被判 far 欠载直接
                # 透传——TTS 结尾几个字漏进麦克风的主因。get 超时 0.1s 即为
                # 保活节拍。
                self._far_keepalive()
                continue
            if pcm16 is None:
                break
            try:
                self._ensure_player(rate)
                if self._device_rate is None:
                    self._far_keepalive()
                    continue    # 播放通道没建立（无 aplay 也无 maix），丢块不刷栈
                is_burst_start = (time.monotonic() - self._last_activity) > BURST_GAP_S
                # 合块：凑 ~300ms 一播。每块单独 play 时块间设备瞬时断流，
                # 是"劈里啪啦"爆音的主源；合块把边界数降一个数量级。
                block = bytearray(self._resample_if_needed(pcm16, rate))
                max_bytes = int(self._device_rate * 2 * MAX_BLOCK_S)
                if is_burst_start:
                    # 突发首块先攒前导音频再起播：GIL 抖动时供流短暂中断不再欠载
                    lead_bytes = int(self._device_rate * 2 * LEAD_S)
                    deadline = time.monotonic() + 0.15
                    while len(block) < lead_bytes and time.monotonic() < deadline:
                        try:
                            nxt, nrate = self._q.get(timeout=0.02)
                        except queue.Empty:
                            continue
                        if nxt is None:
                            self._closed = True
                            break
                        if nrate != rate:
                            continue
                        block += self._resample_if_needed(nxt, nrate)
                    if (self._timing is not None and not self._closed
                            and len(block) < lead_bytes):
                        self._timing.underrun()   # 攒满 0.15s 还是没够前导：供流欠载
                while len(block) < max_bytes:
                    try:
                        nxt, nrate = self._q.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        self._closed = True
                        break
                    if nrate != rate:
                        continue
                    block += self._resample_if_needed(nxt, nrate)
                data = self._xform(bytes(block), fade=(self._proc is None))
                dur = len(data) / 2 / self._device_rate
                # play() 阻塞到本块放完，门控窗口必须在起播前登记
                # （登记晚了 playing() 会在放音期间返回 False、放完后误报 True）
                with self._gate_lock:
                    self._play_until = max(self._play_until,
                                           time.monotonic() + dur)
                # 突发首块：起播前上报"扬声器开始播放"（返回后再报就晚了整块时长）
                if self._timing is not None and (
                        time.monotonic() - self._last_activity) > BURST_GAP_S:
                    self._timing.playback_started()
                t_play = time.monotonic()
                if self._timing is not None and self._last_play_end > 0.0:
                    # 同一突发内块与块之间本应无缝衔接，>30ms 就是听得见的断
                    gap = t_play - self._last_play_end
                    if gap < BURST_GAP_S and gap > 0.03:
                        self._timing.play_gap(gap * 1000.0)
                err = self._write_audio(data)
                if not err:
                    self._push_far(data)   # 实际发声的流 = AEC 远端参考
                if self._timing is not None:
                    self._timing.play((time.monotonic() - t_play) * 1000.0)
                self._last_play_end = time.monotonic()
                self._mark_played(dur)
                if err:
                    log.warning("播放写入: %s", err)
            except Exception:
                log.exception("播放失败（rate=%s）", rate)
                # 尝试重建播放器
                p = self._player
                self._player = None
                if p is not None:
                    try:
                        p.finish()
                    except Exception:
                        pass

    def _xform(self, pcm16: bytes, fade: bool) -> bytes:
        """音量增益（软件音量）+ 可选块缘淡入淡出，同一遍 float32 完成。
        fade 只给 maix Player 兜底路径用：它每块 play() 都重起播，块缘有
        阶跃跳变（爆音残余）；aplay 是连续流，淡变反而会造成周期性凹陷。"""
        try:
            import numpy as np
            a = np.frombuffer(pcm16, dtype="<i2").astype(np.float32)
            if fade:
                n = max(1, int(self._device_rate * FADE_MS / 1000.0))
                if len(a) > 2 * n:
                    a[:n] *= np.linspace(0.0, 1.0, n, dtype=np.float32)
                    a[-n:] *= np.linspace(1.0, 0.0, n, dtype=np.float32)
            a *= self._gain
            return np.rint(np.clip(a, -32768, 32767)).astype("<i2").tobytes()
        except Exception:
            return pcm16

    def _ensure_player(self, rate: int) -> None:
        target = rate if rate in SUPPORTED_OUTPUT_RATES else FALLBACK_RATE
        if self._device_rate == target and (self._proc is not None or self._player is not None):
            return
        self._close_sinks()
        # 首选 aplay 子进程：maix Player.play() 的 C 绑定在阻塞播放期间不释放
        # GIL（实测 0.5s 块每次把全进程冻结 ~0.5s，TTS 播放期间麦克风丢 20%+ 数据、
        # 事件循环滞后秒级）。管道写释放 GIL，播放节奏由 alay 维护。
        try:
            import subprocess
            self._proc = subprocess.Popen(
                ["aplay", "-q", "-D", "plughw:0,1", "-r", str(target),
                 "-f", "S16_LE", "-c", "1"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            self._device_rate = target
            log.info("播放走 aplay 子进程: %d Hz（GIL 友好）", target)
            return
        except Exception as e:
            log.warning("aplay 不可用（%s），回退 maix Player（注意：播放会阻塞 GIL）", e)
            self._proc = None
        try:
            from maix import audio
        except ImportError as e:
            log.warning("maix audio 不可用（%s），播放通道未建立", e)
            return
        try:
            self._player = audio.Player(sample_rate=target, channel=1,
                                        format=audio.Format.FMT_S16_LE)
            self._device_rate = target
            log.info("播放器就绪: %d Hz", target)
        except Exception as e:
            if target != FALLBACK_RATE:
                log.warning("播放器不支持 %d Hz（%s），回退 %d Hz + 重采样",
                            target, e, FALLBACK_RATE)
                self._player = audio.Player(sample_rate=FALLBACK_RATE, channel=1,
                                            format=audio.Format.FMT_S16_LE)
                self._device_rate = FALLBACK_RATE
            else:
                raise

    def _write_audio(self, data: bytes) -> str | None:
        """把 PCM 写进播放通道；返回错误描述或 None。"""
        proc = self._proc
        if proc is not None:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                return None
            except (BrokenPipeError, OSError) as e:
                # aplay 挂了：关掉，下一轮 _ensure_player 会重建
                log.warning("aplay 管道断开（%s），重建播放子进程", e)
                self._close_sinks()
                return f"aplay 断开: {e}"
        p = self._player
        if p is not None:
            try:
                e = p.play(data)
                if e is not None and getattr(e, "value", 0) != 0 \
                        and getattr(e, "is_err", lambda: False)():
                    return f"play 错误: {e}"
                return None
            except Exception as e:
                return f"play 异常: {e}"
        return "无可用播放通道（aplay 与 Player 均未建立）"

    def _resample_if_needed(self, pcm16: bytes, rate: int) -> bytes:
        if rate == self._device_rate:
            return pcm16
        from .protocol import resample_pcm16
        return resample_pcm16(pcm16, rate, self._device_rate)

    def _near_on(self) -> bool:
        fn = self._near_active
        return True if fn is None else bool(fn())

    def _push_far(self, data: bytes) -> None:
        """播放流 -> AEC 远端参考（16k；写出成功才喂，写失败的数据没出声）。"""
        aec = self._aec
        if aec is None or not data:
            return
        if not self._near_on():
            # 近端停跑：far 时钟同步冻结（两端同启同停，位置差不累积）
            self._far_wall = None
            return
        try:
            if self._device_rate == INPUT_RATE:
                far = data
            else:
                from .protocol import resample_pcm16
                far = resample_pcm16(data, self._device_rate, INPUT_RATE)
            aec.push_far(far)
            # 保活基准 = far 末梢"放完"的时刻（写入即视为从现在起占用块时长）。
            # 这样排水护栏打开后补的静音正好接在块尾之后，不重叠不缺段。
            # max 单调化：连续供流时小块提前于上一块的结束时刻到达，
            # 基准倒退会让保活多补静音（far 超前，锚点修复后无害但没必要）。
            wall = time.monotonic() + len(far) / 2 / INPUT_RATE
            if self._far_wall is None or wall > self._far_wall:
                self._far_wall = wall
        except Exception:
            log.exception("AEC 远端参考喂入失败")

    def _far_keepalive(self) -> None:
        """空闲时按墙钟给 AEC 推等长静音，让 far 时钟与近端同步推进。

        AEC 的约定是"静音期间也要推全零块，不要断流"：far 的推进位置就是
        对齐锚点，断流后 ①句尾回声（aplay 缓冲排水 + 混响）匹配不到参考、
        消不掉；②欠载判定直接透传；③下一句起播要重新锁延迟 + 预热，每句
        都是冷启动。保活后滤波器权重跨句连续。

        排水护栏：距登记的播放结束（_play_until）不足余量时不补——aplay
        可能还在排积压音频，此时推零等于在 far 里插"假静音"，把 far 与
        实际发声的对应关系剪坏。播放中（含句间空档）far 靠下一块续推，
        排空之后才轮到保活接管。
        """
        aec = self._aec
        if aec is None:
            return
        if not self._near_on():
            # 近端（麦克风）不在跑：far 时钟同步冻结——不推零，否则空闲期
            # far 独自推进，两端位置差累积进延迟估计。基准作废，恢复时重起。
            self._far_wall = None
            return
        now = time.monotonic()
        if now < self._play_until + FAR_DRAIN_MARGIN_S:
            return               # 可能还在排水：这一拍不补，等下一拍
        if self._far_wall is None:
            self._far_wall = now
            return
        dt = now - self._far_wall
        if dt < 0.04:            # 粒度之下不推（避免高频小包开销）
            return
        n = int(dt * INPUT_RATE)
        if n <= 0:
            return
        try:
            aec.push_far(b"\x00\x00" * n)
            # 按实际推入的样本量推进基准（不取 now），墙钟误差不累积
            self._far_wall += n / INPUT_RATE
        except Exception:
            log.exception("AEC far 保活失败")
            self._far_wall = now

    def _mark_played(self, duration_s: float) -> None:
        self._last_activity = time.monotonic()


class AudioIO:
    """麦克风采集 + 扬声器播放的组合门面。"""

    def __init__(self, *, input_volume: int = 100, output_volume: int = 80,
                 mic_gate: bool = False,
                 gate_tail_ms: int = 200, mic_dump: bool = False,
                 mic_dump_path: str = "", timing=None,
                 aec_enabled: bool = False, mic_duck: float = 1.0,
                 aec_max_delay_ms: float = 1000.0, aec_dump_dir: str = "",
                 aec_mode: str = ""):
        self.input_volume = input_volume
        self.output_volume = output_volume   # 扬声器音量（创建 Speaker 时带上）
        self.mic_gate_enabled = mic_gate
        self.gate_tail_s = gate_tail_ms / 1000.0
        self.mic_dump = mic_dump
        self.mic_dump_path = mic_dump_path
        self._timing = timing
        self._duck = min(1.0, max(0.0, float(mic_duck)))   # 播放中 mic 增益系数
        self._duck_emergency_until = 0.0   # 采集断裂深压窗口（时间戳）
        self._aec_lock_cache = (0.0, True)  # AEC 锁定状态缓存 (时刻, 锁定)
        self.level = MicLevelTracker()
        # 回声消除：麦克风近端 - 扬声器远端参考 -> 残余上行。
        # echoMode: "nlms"（波形域自适应滤波，波形相关的链路才有效）
        #          "subband"（STFT 子带包络抑制：扬声器非线性+AGC 链路上
        #           波形零相关（LS 上限 0dB），只能按包络压）
        #          "off"（关闭）。空 = 按 aec_enabled 布尔回退（True->nlms）。
        # 模块缺失/初始化失败时安全降级为直通（功能退回旧行为）。
        self._aec = None
        self._aec_mode = (aec_mode or ("nlms" if aec_enabled else "off")).lower()
        if self._aec_mode == "nlms":
            try:
                from .aec import EchoCanceler
                # 延迟搜索窗要盖住 aplay 管道积压 + 设备内部缓冲 + 声学路径：
                # 合块播放下真实延迟轻松超过 500ms，窗口不够就永远锁不上。
                self._aec = EchoCanceler(sample_rate=INPUT_RATE,
                                        max_delay_ms=float(aec_max_delay_ms),
                                        dump_dir=aec_dump_dir)
                log.info("回声消除已启用（NLMS，%s taps，延迟窗 %.0fms）",
                         getattr(self._aec, "taps", "?"), float(aec_max_delay_ms))
            except Exception as e:
                log.warning("AEC 模块不可用（%s），麦克风不做回声消除", e)
        elif self._aec_mode == "subband":
            try:
                from .subband_aec import SubbandSuppressor
                self._aec = SubbandSuppressor(sample_rate=INPUT_RATE,
                                              max_delay_ms=float(aec_max_delay_ms),
                                              dump_dir=aec_dump_dir)
                log.info("回声抑制已启用（子带包络，延迟窗 %.0fms）",
                         float(aec_max_delay_ms))
            except Exception as e:
                log.warning("子带抑制模块不可用（%s），麦克风直通", e)

        self.speaker: Speaker | None = None
        self._rec = None
        self._mic_thread: threading.Thread | None = None
        self._mic_running = False
        self._muted = False
        self._dump_file = None
        self._on_unit = None          # callable(pcm16: bytes)
        self._bytes_total = 0
        self._started_at = 0.0
        self._gap_events: list[float] = []   # 采集间隙 >80ms 记录（GIL 护送诊断）

    # -- 对外 ------------------------------------------------------------

    def set_on_unit(self, fn) -> None:
        self._on_unit = fn

    @property
    def muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        log.info("麦克风静音: %s", self._muted)

    def start_speaker(self) -> Speaker:
        if self.speaker is None:
            # near_active：far 时钟跟随麦克风同启同停（AEC 两端位置差不累积）
            self.speaker = Speaker(timing=self._timing, volume=self.output_volume,
                                   aec=self._aec,
                                   near_active=lambda: self._mic_running)
            self.speaker.start()
        return self.speaker

    def set_speaker_volume(self, vol: int) -> None:
        """扬声器软件音量；播放器未建立时记住，建立时生效。"""
        self.output_volume = max(0, min(100, int(vol)))
        if self.speaker is not None:
            self.speaker.set_volume(self.output_volume)

    def stop_speaker(self) -> None:
        if self.speaker is not None:
            self.speaker.stop()
            self.speaker = None

    def start_mic(self) -> None:
        if self._mic_running:
            return
        from maix import audio
        # block=False：record() 非阻塞立即返回（空数据走 25ms 节流轮询）。
        # block=True 时 C 层阻塞等数据期间持有 GIL（pybind11 默认），AI 说话
        # 时音频子系统挤占采集 → record 卡 1~3s → UI 主线程等 GIL 冻结
        # （真机："过一小会卡一下"的时点与采集间隙爆发完全吻合）。
        self._rec = audio.Recorder(sample_rate=INPUT_RATE, channel=1,
                                   format=audio.Format.FMT_S16_LE, block=False)
        try:
            self._rec.volume(self.input_volume)
        except Exception:
            log.warning("设置录音音量失败（忽略）")
        self._open_dump()
        self._mic_running = True
        if self._aec is not None:
            # 开麦 = far/near 时钟重新同起点：清掉跨会话累积的位置差
            # （配合 speaker 的 near_active 门控，两端冻结期也保持对齐）
            try:
                self._aec.reset()
            except Exception:
                log.exception("AEC 状态重置失败")
        self._bytes_total = 0
        self._started_at = time.monotonic()
        self._mic_thread = threading.Thread(target=self._mic_loop, name="o5-mic",
                                            daemon=True)
        self._mic_thread.start()
        log.info("麦克风已启动（16k 单声道）")

    def stop_mic(self) -> None:
        self._mic_running = False
        t = self._mic_thread
        self._mic_thread = None
        if t is not None:
            t.join(timeout=2.0)
        rec = self._rec
        self._rec = None
        if rec is not None:
            try:
                rec.finish()
            except Exception:
                pass
        self._close_dump()
        log.info("麦克风已停止（本次共采集 %.1f 秒）", self._bytes_total / UNIT_BYTES)

    def mic_healthy(self) -> bool:
        """启动 3 秒后仍一个字节都没采到 -> 麦克风异常。"""
        if not self._mic_running:
            return False
        if time.monotonic() - self._started_at < 3.0:
            return True
        return self._bytes_total > 0

    # -- 采集循环 ---------------------------------------------------------

    def _mic_loop(self) -> None:
        # 采集线程提权（Linux 上 setpriority 只作用于当前线程）：UI+全模态把
        # CPU 打满时采集被饿到丢 40% 音频（实测 10s 内 17 次间隙、最大 1.9s），
        # far/near 时间轴一断，AEC/子带抑制全部失效。mic 是音频数据源，优先保它。
        try:
            import os as _os
            _os.nice(-5)
            log.info("麦克风线程已提权（nice -5）")
        except Exception:
            pass                            # 非 root / 不支持就算了
        acc = bytearray()
        idle_polls = 0
        last_health_log = time.monotonic()
        t_last_data = 0.0
        while self._mic_running:
            t0 = time.monotonic()
            data = b""
            try:
                raw = self._rec.record()
                if raw:
                    data = bytes(raw)
            except TypeError:
                # 兼容：某些版本 record 需要显式毫秒数
                try:
                    raw = self._rec.record(20)
                    if raw:
                        data = bytes(raw)
                except Exception:
                    log.exception("record() 调用失败")
                    time.sleep(0.1)
                    continue
            except Exception:
                log.exception("record() 异常")
                time.sleep(0.1)
                continue

            if data:
                idle_polls = 0
                now = time.monotonic()
                if t_last_data > 0.0 and now - t_last_data > 0.08:
                    self._gap_events.append(now - t_last_data)
                    if now - t_last_data > 0.3:
                        # 采集断裂 >300ms：驱动层播放挤占。far 时钟由 speaker
                        # keepalive 维持连续，near 落后会让 AEC 的 far 参考从此
                        # 错位（抑制实际失效）。根治：给 near 补等长静音钟，
                        # 锁定/G 全保留，抑制无缝继续；深压只盖恢复瞬间。
                        gap = now - t_last_data
                        if self._aec is not None and hasattr(self._aec, "resync"):
                            try:
                                self._aec.resync(gap)
                            except Exception:
                                log.exception("AEC 时钟补齐失败")
                        self._duck_emergency_until = now + 0.5
                        log.warning("采集断裂 %.0fms，已补时钟+深压 0.5s",
                                    gap * 1000)
                t_last_data = now
                # 静音 / 回声门控：全零但照发（音频时钟不能停）
                if self._muted or self._gate_active():
                    data = b"\x00" * len(data)
                else:
                    # 回声消除：远端参考（扬声器写出流）在此对冲公放回灌
                    if self._aec is not None:
                        try:
                            data = self._aec.cancel(data)
                        except Exception:
                            log.exception("AEC 处理失败（本块直通）")
                    # ducking：播放期间压制 AEC 残余回声（近场人声能量高不受影响）
                    if self._duck < 1.0 and self._duck_active():
                        data = self._duck_scale(
                            data, deep=self._duck_deep_now(now))
                self._bytes_total += len(data)
                self.level.update(data)
                if self._dump_file is not None:
                    try:
                        self._dump_file.write(data)
                    except Exception:
                        pass
                acc += data
                while len(acc) >= UNIT_BYTES:
                    unit = bytes(acc[:UNIT_BYTES])
                    del acc[:UNIT_BYTES]
                    if self._timing is not None:
                        t_recorded = self._timing.unit_recorded()
                    else:
                        t_recorded = time.monotonic()
                    self._emit(unit, t_recorded)
            else:
                idle_polls += 1
                if idle_polls == 100:  # ~2.5s 无数据
                    log.warning("麦克风持续无数据（已轮询 100 次空）")

            # 节流：每轮总时长 ~25ms（record 立即返回，读的是缓存）
            elapsed = time.monotonic() - t0
            if elapsed < POLL_INTERVAL_S:
                time.sleep(POLL_INTERVAL_S - elapsed)

            if time.monotonic() - last_health_log > 10.0:
                last_health_log = time.monotonic()
                if self._gap_events:
                    log.warning("采集间隙：10s 内 %d 次 >80ms（最大 %.0fms，合计 %.2fs）",
                                len(self._gap_events),
                                max(self._gap_events) * 1000.0,
                                sum(self._gap_events))
                    self._gap_events.clear()
                if self._aec is not None:
                    try:
                        st = self._aec.stats()
                        er = st.get("erle_db", st.get("suppress_db", 0.0))
                        if st.get("adapted"):
                            log.info("[aec] 抑制 %.1fdB 回声延迟 %.0fms",
                                     er, st.get("delay_ms", 0.0))
                        elif st.get("far_s", 0.0) > 1.0:
                            # 有远端参考却没收敛：把关键状态亮出来，现场排查用。
                            # 锁定=False 是互相关没找到峰（延迟超窗/回声太弱），
                            # 锁定=True 但抑制<6dB 是收敛慢或延迟微偏。
                            log.info("[aec] 未收敛 锁定=%s 延迟=%.0fms 抑制=%.1fdB "
                                     "far=%.1fs",
                                     st.get("locked", False),
                                     st.get("delay_ms", 0.0),
                                     er,
                                     st.get("far_s", 0.0))
                    except Exception:
                        pass
                expect = (time.monotonic() - self._started_at) * INPUT_RATE * 2
                if expect > UNIT_BYTES * 2 and self._bytes_total < expect * 0.9:
                    log.warning("采集落后：已收 %.1fs，预期 %.1fs（录音缓冲可能欠载）",
                                self._bytes_total / (INPUT_RATE * 2),
                                expect / (INPUT_RATE * 2))

    def _emit(self, unit: bytes, t_recorded: float) -> None:
        fn = self._on_unit
        if fn is None:
            return
        try:
            fn(unit, t_recorded)
        except Exception:
            log.exception("unit 回调异常")

    def _gate_active(self) -> bool:
        if not self.mic_gate_enabled:
            return False
        sp = self.speaker
        return sp is not None and sp.playing(self.gate_tail_s)

    def _duck_active(self) -> bool:
        """扬声器出声窗口（ducking 尾沿比 gate 长：覆盖 aplay 排水 + 混响尾）。

        尾沿 2.0s：playing() 判断的是 put 时的队列时间轴，CPU 过载时 aplay
        积压会让实际出声晚于预估结束 0.5~2s（实测 UI+全模态下 AI 复述的
        回声尾巴漏进服务端音频流触发自言自语循环），1.2s 仍不够。用户插话
        音频被压 0.2 倍但服务端仍可听到，可接受。
        """
        sp = self.speaker
        return sp is not None and sp.playing(max(self.gate_tail_s, 2.0))

    def _duck_scale(self, data: bytes, deep: bool = False) -> bytes:
        """duck 压制。deep=True 时用一半增益（回声抑制失效窗口的兜底深压）。"""
        try:
            a = np.frombuffer(data, dtype="<i2").astype(np.float32)
            a *= (self._duck * 0.5) if deep else self._duck
            return np.rint(np.clip(a, -32768, 32767)).astype("<i2").tobytes()
        except Exception:
            return data

    def _duck_deep_now(self, now: float | None = None) -> bool:
        """深压判定：采集断裂紧急窗内，或 AEC 未锁定（抑制不工作）时。

        AEC 锁定状态 0.5s 缓存一次（stats() 构造 dict 有开销）。
        """
        now = now if now is not None else time.monotonic()
        if now < self._duck_emergency_until:
            return True
        t, locked = self._aec_lock_cache
        if now - t > 0.5:
            try:
                locked = bool(self._aec.stats().get("locked")) \
                    if self._aec is not None else True
            except Exception:
                locked = True
            self._aec_lock_cache = (now, locked)
        return not locked

    # -- 麦克风调试转储（回声排查用，报告 TODO #2） ------------------------

    def _open_dump(self) -> None:
        if not self.mic_dump or not self.mic_dump_path:
            return
        try:
            import os
            os.makedirs(os.path.dirname(self.mic_dump_path) or ".", exist_ok=True)
            self._dump_file = open(self.mic_dump_path, "wb")
            log.info("麦克风原始流转储已开启: %s", self.mic_dump_path)
        except Exception:
            log.exception("打开麦克风转储失败")
            self._dump_file = None

    def _close_dump(self) -> None:
        f = self._dump_file
        self._dump_file = None
        if f is not None:
            try:
                f.close()
                log.info("麦克风转储完成: %s（16k 单声道 S16LE，可直接导入 Audacity）",
                         self.mic_dump_path)
            except Exception:
                pass
