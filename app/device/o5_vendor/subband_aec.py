"""子带包络回声抑制：真机链路上线性 AEC 的替代方案。

真机实测（02，双路 PCM 离线分析）：
- far（TTS 播放参考）与 near（麦克风采回）在波形层面零相关——
  最优线性滤波器的 LS 上限 ERLE = 0dB。扬声器非线性 + 麦克风 AGC
  （时变增益破坏线性卷积模型）让任何线性方法（时域 NLMS / 频域线性）无解。
- 但能量包络经全部失真仍强相关（段对段包络相关 conf 0.63~0.86）。

因此本模块两层：
1. 延迟锁定：far 活动段 vs near 窗的 20ms RMS 包络互相关（50Hz 域），
   估计绝对延迟 D（near 位置 - far 位置）。近端尾窗整体相关因语音音节
   节奏产生多峰（次峰比 0.9+），段对段剪裁后次峰比 ~0。
2. 回声抑制：STFT（32ms 帧 / 16ms hop）子带过减法。
   每个频带学回声传递增益 G[b] = |N|/|F|（下界跟踪：近端独立语音只会
   抬高比值，min 跟踪天然抗 double-talk；缓慢上爬适应音量变化）。
   far 活动帧对 near 谱做 (|N|-over*G|F|)/|N|，floor 即最大抑制深度。
   far 静音帧完全不碰（g=1，人声无损）。

接口与 EchoCanceler 对齐（push_far / cancel / reset / stats）。
差异：cancel 返回"输出流中已就绪"的样本，长度可短于输入（STFT 有
frame-hop=16ms 群延迟；长期速率守恒，下游按实际长度消费即可）。
"""
from __future__ import annotations

import logging
import math

import numpy as np

log = logging.getLogger("o5.subband")

_PCM_MAX = 32768.0


def _decode_pcm(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype="<i2").astype(np.float32) / _PCM_MAX


def _encode_pcm(a: np.ndarray) -> bytes:
    return (np.clip(a, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


class _NullCtx:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class SubbandSuppressor:
    """STFT 子带回声抑制（+ 包络延迟锁定）。参数默认偏保守：先不啃话。"""

    def __init__(self, sample_rate: int = 16000, *,
                 max_delay_ms: float = 1000.0,
                 frame_ms: float = 32.0, hop_ms: float = 16.0,
                 bands: int = 20,
                 floor: float = 0.06,             # 最大抑制深度（≈-24dB）
                 over: float = 2.2,              # 过减因子
                 gate_rms: float = 1.0e-3,       # far 帧活动门限（RMS）
                 hangover_ms: float = 350.0,      # far 停止后的尾沿浅抑制
                 g_quantile: float = 0.50,        # G 滑动分位数（中位：错位帧鲁棒）
                 min_corr: float = 0.35,         # 包络锁定置信门限（次峰比双条件防伪峰）
                 max_sec_corr: float = 0.75,     # 包络锁定次峰比上限（配投票）
                 stale_ms: float = 900.0,
                 dump_dir: str = ""):
        self.sample_rate = int(sample_rate)
        sr = self.sample_rate
        self._maxlag = int(round(sr * max_delay_ms / 1000.0))
        self._w5 = max(160, int(0.02 * sr))                 # 20ms 包络窗
        self.frame = max(64, 1 << int(round(math.log2(sr * frame_ms / 1000.0))))
        self.hop = max(16, int(round(sr * hop_ms / 1000.0)))
        self._floor = float(floor)
        self._over = float(over)
        self._gate = (float(gate_rms)) ** 2 * self.frame     # far 帧能量门限
        self._hangover = max(1, int(round(hangover_ms * sr / 1000.0 / self.hop)))
        self._g_q = float(g_quantile)
        self._min_corr = float(min_corr)
        self._max_sec_corr = float(max_sec_corr)
        self._stale_margin = int(round(sr * stale_ms / 1000.0))

        # STFT 窗（Hann，hop=frame/2 时 OLA 恒定增益 1）
        assert self.frame == 2 * self.hop, "hop 需为 frame/2（OLA 恒定增益）"
        self._win = np.hanning(self.frame).astype(np.float32)

        # 频带边界（~100Hz ~ Nyquist 对数分布，并到 bin）
        nbin = self.frame // 2 + 1
        freqs = np.geomspace(100.0, sr / 2.0, int(bands) + 1)
        edges = np.unique(np.round(freqs / (sr / self.frame)).astype(int))
        edges[0] = 0
        edges[-1] = nbin
        self._band_edges = edges
        self._nb = max(1, len(edges) - 1)
        # far 带能量学习门限：帧能量门限按带宽占比分摊
        self._band_frac = np.diff(edges) / float(nbin - 1)

        # 环形缓冲：far 回看 2.5s（活动段检测）+ D + 帧；near 对应窗
        self._far_ring = np.zeros(int(4.2 * sr), np.float32)
        self._near_ring = np.zeros(int(4.0 * sr), np.float32)
        self._far_n = 0
        self._near_n = 0
        self._far_last_n = 0
        self._far_adv_at = 0

        # 延迟锁定状态
        self._locked = False
        self._delay = 0                 # 绝对延迟 D（near - far），样本
        self._next_try = 0
        self._next_recheck = 0
        self._diag = "未尝试"
        self._cand = []                              # 延迟锁定投票缓存
        self._jump = []                              # 锁定后大跳变投票缓存

        # STFT 流式状态
        self._in_buf = np.zeros(0, np.float32)     # 待入帧尾部（稳态 < frame）
        self._pend = np.zeros(0, np.float32)       # OLA 待定段（稳态 = hop）
        self._out_ready = np.zeros(0, np.float32)  # 输出流队列
        self._G = np.zeros(self._nb, np.float32)
        self._g_seen = np.zeros(self._nb, bool)
        self._GH = 48                              # 比值历史深度（far 帧）
        self._ghist = np.full((self._nb, self._GH), np.nan, np.float32)
        self._ghist_n = 0
        self._eF_s = None                          # 平滑后的 far/near 带能量
        self._eN_s = None
        self._far_hang = 0
        self._pow_in = 0.0
        self._pow_out = 0.0
        self._far_frames = 0
        self._suppressed_frames = 0

        # 调试转储
        self._dump_far = self._dump_near = None
        if dump_dir:
            try:
                import os
                os.makedirs(dump_dir, exist_ok=True)
                self._dump_far = open(f"{dump_dir}/far.pcm", "wb")
                self._dump_near = open(f"{dump_dir}/near.pcm", "wb")
                log.info("子带抑制调试转储: %s", dump_dir)
            except Exception:
                self._dump_far = self._dump_near = None

    # ---------------- 对外接口（与 EchoCanceler 对齐） ----------------

    def push_far(self, far_pcm16: bytes) -> None:
        d = _decode_pcm(far_pcm16)
        if d.size == 0:
            return
        if self._dump_far is not None:
            try:
                self._dump_far.write(far_pcm16)
            except Exception:
                pass
        with self._lock():
            self._ring_write(self._far_ring, self._far_n, d)
            self._far_n += d.size

    def cancel(self, near_pcm16: bytes) -> bytes:
        d = _decode_pcm(near_pcm16)
        if d.size == 0:
            return b""
        if self._dump_near is not None:
            try:
                self._dump_near.write(near_pcm16)
            except Exception:
                pass
        with self._lock():
            self._ring_write(self._near_ring, self._near_n, d)
            self._near_n += d.size
            # far 欠载检测（与 NLMS 版同语义：far 停推超阈值 → 丢弃帧队列
            # 透传；far keepalive 正常时不会触发）
            if self._far_n != self._far_last_n:
                self._far_last_n = self._far_n
                self._far_adv_at = self._near_n
            if self._near_n - self._far_adv_at > self._stale_margin:
                self._clear_stream()
                return _encode_pcm(d)
            self._maybe_lock()
            self._in_buf = np.concatenate((self._in_buf, d)) \
                if self._in_buf.size else d.copy()
            self._drain_frames()
            k = min(d.size, self._out_ready.size)
            if k == 0:
                return b""          # 开头 frame-hop 内还没有产出，下块补
            out = self._out_ready[:k].copy()
            self._out_ready = self._out_ready[k:]
            return _encode_pcm(out)

    def resync(self, gap_seconds: float) -> None:
        """near 采集断裂后补时钟：把断裂长度注入静音，保持 far/near 锚定。

        far 由 speaker 的 keepalive（空闲也推静音）维持时钟连续；near 断裂
        会让两边计数差 = 断裂量，之后所有 far 参考读取全部错位（AI 说话
        期间采集被驱动层挤占是常态，错位后抑制实际失效——偶发循环的
        根源）。补静音不重置锁定/G，抑制无缝继续；断裂段本来就没采到，
        没有真实数据可丢。
        """
        n = int(gap_seconds * self.sample_rate)
        if n <= 0:
            return
        with self._lock():
            self._ring_write(self._near_ring, self._near_n,
                             np.zeros(n, np.float32))
            self._near_n += n

    def reset(self) -> None:
        self._far_n = 0
        self._near_n = 0
        self._far_last_n = 0
        self._far_adv_at = 0
        self._locked = False
        self._delay = 0
        self._next_try = 0
        self._next_recheck = 0
        self._diag = "未尝试"
        self._cand = []                              # 延迟锁定投票缓存
        self._jump = []                              # 锁定后大跳变投票缓存
        self._clear_stream()
        self._G[:] = 0.0
        self._g_seen[:] = False
        self._ghist[:] = np.nan
        self._ghist_n = 0
        self._eF_s = None
        self._eN_s = None
        self._far_hang = 0
        self._pow_in = self._pow_out = 0.0
        self._far_frames = self._suppressed_frames = 0

    def stats(self) -> dict:
        sr = self.sample_rate
        sup = 10.0 * math.log10(self._pow_in / self._pow_out) \
            if self._pow_out > 0 and self._pow_in > 0 else 0.0
        return {
            "locked": self._locked,
            "delay_ms": self._delay / sr * 1000.0,
            "adapted": bool(self._g_seen.any()),
            "far_s": self._far_n / sr,
            "near_s": self._near_n / sr,
            "suppress_db": sup,
            "far_frames": self._far_frames,
        }

    @property
    def diag(self) -> str:
        return self._diag

    # ---------------- 内部：缓冲 ----------------

    def _lock(self):
        # 单线程调用模型（音频 IO 线程），锁留作并发扩展点
        return _NullCtx()

    @staticmethod
    def _ring_write(ring: np.ndarray, pos: int, d: np.ndarray) -> None:
        r = ring.size
        p = pos % r
        e = min(r - p, d.size)
        ring[p:p + e] = d[:e]
        if p + d.size > r:
            ring[:(p + d.size) % r] = d[e:]

    def _ring_read(self, ring: np.ndarray, total: int, start: int, length: int):
        """读绝对区间 [start, start+length)；越界/已覆盖返回 None。"""
        if length <= 0 or start < 0:
            return None
        r = ring.size
        if start < total - r or start + length > total:
            return None
        p = start % r
        if p + length <= r:
            return ring[p:p + length]
        return np.concatenate((ring[p:], ring[:p + length - r]))

    def _far_read(self, start: int, length: int):
        return self._ring_read(self._far_ring, self._far_n, start, length)

    def _near_read(self, start: int, length: int):
        return self._ring_read(self._near_ring, self._near_n, start, length)

    def _clear_stream(self) -> None:
        self._in_buf = np.zeros(0, np.float32)
        self._pend = np.zeros(0, np.float32)
        self._out_ready = np.zeros(0, np.float32)

    # ---------------- 内部：包络延迟锁定 ----------------

    def _maybe_lock(self) -> None:
        near_end = self._near_n
        sr = self.sample_rate
        if not self._locked:
            if near_end < self._next_try:
                return
            self._next_try = near_end + int(0.35 * sr)
            est = self._env_xcorr(near_end)
            if est is not None:
                d_new, conf, _sec = est
                # 物理下限：far put -> aplay 缓冲 -> 出声 -> 声学 -> 采集，
                # 全程 ≥100ms。UI+全模态高负载下采集被挤掉大段会让包络峰
                # 漂到 0ms（真机复现：锁 0ms、真实延迟 635ms，跳变投票想
                # 纠正都来不及）——0/极小延迟一律视为伪峰丢弃。
                if d_new < 0.10 * sr:
                    log.info("[sub] 候选 %.0fms < 物理下限 100ms，丢弃",
                             d_new / sr * 1000.0)
                    return
                # 短句多音节峰让单次次峰比偏高——不用单次强判据，用连续
                # 候选的时间一致性投票：最近 5 次里 >=3 次落在 ±40ms 内才锁
                # （0.35s 间隔，AI 第一句 1.5s 内即可锁上）。
                self._cand.append(float(d_new))
                if len(self._cand) > 5:
                    self._cand.pop(0)
                if len(self._cand) >= 3:
                    med = float(np.median(self._cand))
                    hits = sum(1 for c in self._cand
                               if abs(c - med) <= 0.04 * sr)
                    if hits >= 3:
                        self._delay = int(round(med))
                        self._locked = True
                        self._cand.clear()
                        self._next_recheck = near_end + int(2.0 * sr)
                        log.info("[sub] 延迟锁定 %.0fms（投票 %d/5，conf=%.2f）",
                                 self._delay / sr * 1000.0, hits, conf)
            return
        if near_end >= self._next_recheck:
            self._next_recheck = near_end + int(2.0 * sr)
            est = self._env_xcorr(near_end)
            if est is None:
                return
            d_new, conf, _sec = est
            if d_new < 0.10 * sr:        # 物理下限（同锁定路径，防采集断裂伪峰）
                log.info("[sub] 重估 %.0fms < 物理下限，忽略",
                         d_new / sr * 1000.0)
                return
            if abs(d_new - self._delay) > 0.15 * sr:
                # 大跳变不直接拒：aplay 积压会让真实延迟漂移几百 ms
                # （实测 276->524ms），用连续一致性投票接受——连续 2 次
                # 重估彼此 ±100ms 一致才切过去，单次大跳仍视为伪峰。
                self._jump.append(float(d_new))
                if len(self._jump) > 2:
                    self._jump.pop(0)
                if len(self._jump) == 2 and \
                        abs(self._jump[0] - self._jump[1]) <= 0.10 * sr:
                    self._delay = int(round(np.mean(self._jump)))
                    self._jump.clear()
                    log.info("[sub] 延迟跳变接受 %.0fms（连续一致，conf=%.2f）",
                             self._delay / sr * 1000.0, conf)
                else:
                    log.info("[sub] 重估跳变 %.0f->%.0fms 待投票",
                             self._delay / sr * 1000.0, d_new / sr * 1000.0)
                return
            self._jump.clear()
            self._delay = int(round(d_new))
            log.info("[sub] 延迟更新 %.0fms（conf=%.2f）",
                     self._delay / sr * 1000.0, conf)

    def _env_xcorr(self, near_end: int):
        """far 活动段 vs near 窗的包络互相关。返回 (D 样本, conf) 或 None。"""
        sr = self.sample_rate
        w5 = self._w5
        tip = min(self._far_n, near_end)
        a0 = max(0, tip - (self._maxlag + int(1.5 * sr)))
        win = self._far_read(a0, tip - a0)
        if win is None:
            self._diag = "far 缓冲读取失败"
            return None
        mm = len(win) // w5 * w5
        if mm < 5 * w5:
            self._diag = "far 历史不足"
            return None
        envf = np.sqrt((win[:mm].astype(np.float64).reshape(-1, w5) ** 2)
                       .mean(axis=1))
        thr = max(float(np.sqrt(self._gate / self.frame)), 1e-4)
        act5 = envf > thr
        if not act5.any():
            self._diag = "far 全静音"
            return None
        # 包含末尾的连续活动段（容忍 0.3s = 15 格间隙）
        ae_ = len(act5)
        while ae_ > 0 and not act5[ae_ - 1]:
            ae_ -= 1
        if ae_ == 0:
            self._diag = "far 尾静音"
            return None
        as_, gap = ae_, 0
        while as_ > 0:
            if act5[as_ - 1]:
                gap = 0
            else:
                gap += 1
                if gap > 15:
                    break
            as_ -= 1
        seg = (ae_ - as_) * w5
        if seg < int(0.5 * sr):
            self._diag = f"far 活动段过短 {seg / sr * 1000:.0f}ms"
            return None
        if seg > int(3.0 * sr):
            as_ = ae_ - int(3.0 * sr // w5)
        fs, fe = a0 + as_ * w5, a0 + ae_ * w5
        ne = min(fe + self._maxlag, near_end)
        if ne - fs < seg + int(0.05 * sr):
            self._diag = "near 窗不足"
            return None
        x = self._far_read(fs, fe - fs)
        y = self._near_read(fs, ne - fs)
        if x is None or y is None:
            self._diag = "段读取失败"
            return None
        lx, ly = len(x) // w5 * w5, len(y) // w5 * w5
        if lx < 10 * w5 or ly < 2 * w5:
            self._diag = "包络窗不足"
            return None
        xe = np.sqrt((x[:lx].astype(np.float64).reshape(-1, w5) ** 2).mean(axis=1))
        ye = np.sqrt((y[:ly].astype(np.float64).reshape(-1, w5) ** 2).mean(axis=1))
        L5 = len(xe)
        M5 = len(ye) - L5
        if M5 < 1:
            self._diag = "near 覆盖不足"
            return None
        ex5 = float(xe @ xe)
        if ex5 <= 1e-12:
            self._diag = "far 段包络零"
            return None
        nfft = 1 << int(np.ceil(np.log2(len(ye) + 1)))
        r = np.fft.irfft(np.conj(np.fft.rfft(xe, nfft))
                         * np.fft.rfft(ye, nfft), nfft)[:M5 + 1]
        cye = np.concatenate(([0.0], np.cumsum(ye * ye)))
        idx = np.arange(M5 + 1)
        ey5 = cye[idx + L5] - cye[idx]
        den = np.sqrt(np.maximum(ex5 * ey5, 1e-30))
        nc = r / den
        p = int(np.argmax(nc))
        conf = float(nc[p])
        m = np.ones(len(nc), bool)
        m[max(0, p - 3):p + 4] = False          # ±60ms 排除主峰
        sec = float(nc[m].max()) / (abs(conf) + 1e-12) if m.any() else 0.0
        pf = float(p)
        if 1 <= p <= M5 - 1:                     # 抛物线细化
            aa, bb, cc = float(nc[p - 1]), float(nc[p]), float(nc[p + 1])
            den2 = aa - 2.0 * bb + cc
            if abs(den2) > 1e-12:
                pf = p + 0.5 * max(-1.0, min(1.0, (aa - cc) / den2))
        self._diag = (f"env conf={conf:.2f} sec={sec:.2f} "
                      f"D={pf * w5 / sr * 1000:.0f}ms 段长={seg / sr:.1f}s")
        if conf < self._min_corr:
            return None
        # 次峰比不在此拒绝（短句多音节峰天然偏高）：单次难分真假，
        # 由 _maybe_lock 的连续投票判时间一致性
        return pf * w5, conf, sec

    # ---------------- 内部：STFT 帧处理 ----------------

    def _drain_frames(self) -> None:
        fr, hop = self.frame, self.hop
        while self._in_buf.size >= fr:
            t_abs = self._near_n - self._in_buf.size    # 帧起点（绝对）
            frame = self._in_buf[:fr].astype(np.float64)
            self._in_buf = self._in_buf[hop:]
            self._process_frame(frame, t_abs)

    def _process_frame(self, x: np.ndarray, t_abs: int) -> None:
        fr = self.frame
        win = self._win
        N = np.fft.rfft(x * win)
        magN = np.abs(N)
        far_seg = None
        if self._locked:
            far_seg = self._far_read(t_abs - self._delay, fr)
        if far_seg is None:
            # 未锁定 / far 历史不足：本帧不抑制（远端参考缺失）
            if self._far_hang > 0:
                self._far_hang -= 1
            self._emit(x * win)
            return
        fd = far_seg.astype(np.float64)
        ef = float((fd * fd).mean())
        far_active = ef > self._gate / fr
        if far_active:
            self._far_hang = self._hangover
        elif self._far_hang > 0:
            self._far_hang -= 1
        if not far_active and self._far_hang <= 0:
            self._emit(x * win)                 # far 静音：完全不碰
            return
        F = np.fft.rfft(fd * win)
        magF = np.abs(F)
        edges = self._band_edges
        pN = np.concatenate(([0.0], np.cumsum(magN * magN)))
        pF = np.concatenate(([0.0], np.cumsum(magF * magF)))
        eN = pN[edges[1:]] - pN[edges[:-1]]
        eF = pF[edges[1:]] - pF[edges[:-1]]
        # G 学习：带比值历史的滑动分位数（30%）。帧级错位（包络锁定 ±20ms
        # × 帧 32ms）会让 far 能量峰对上 near 谷，单帧比值虚低 1~2 个量级，
        # min 跟踪会锁死在谷值——分位数对错位帧鲁棒；滑动窗 ~48 帧自适应
        # 音量变化。eF 不足门的带本帧记 NaN（不参与该带分位）。
        fgate = 4.0 * self._gate * self._band_frac
        ratio = np.where(eF > fgate,
                         np.sqrt(np.maximum(eN, 0.0) / np.maximum(eF, 1e-30)),
                         np.nan)
        j = self._ghist_n % self._GH
        self._ghist[:, j] = ratio
        self._ghist_n += 1
        if far_active and self._ghist_n >= 8:
            with np.errstate(invalid="ignore", all="ignore"):
                q = np.nanpercentile(self._ghist, self._g_q * 100.0, axis=1)
            ok = np.isfinite(q) & (q > 0)
            self._G[ok] = q[ok]
            self._g_seen |= ok
        # 抑制增益：(|N|-over*G|F|)/|N|，下限 floor；尾沿用浅抑制。
        # 帧级错位（±20ms × 音节边界陡峭）让单帧 eF/eN 不同步——先做
        # 攻快放慢的带能量平滑（攻击 ~2 帧 / 释放 ~7 帧），g 在平滑域算。
        for attr, cur in (("_eF_s", eF), ("_eN_s", eN)):
            s = getattr(self, attr)
            if s is None:
                setattr(self, attr, cur.copy())
                continue
            up = cur > s
            s[up] = 0.6 * s[up] + 0.4 * cur[up]
            s[~up] = 0.85 * s[~up] + 0.15 * cur[~up]
        hang_soft = 1.0 if far_active else 0.3
        est = self._G * np.sqrt(np.maximum(self._eF_s, 0.0))
        g = np.ones(self._nb, np.float64)
        eNs = np.maximum(self._eN_s, 1e-30)
        g = np.maximum(self._floor / hang_soft,
                       (np.sqrt(eNs) - self._over * est * hang_soft)
                       / np.sqrt(eNs))
        g = np.minimum(g, 1.0)
        gbin = np.repeat(g, np.diff(edges))
        magN2 = magN * gbin
        self._far_frames += 1
        self._pow_in += float(eN.sum())
        self._pow_out += float((magN2 * magN2).sum())
        if g.mean() < 0.999:
            self._suppressed_frames += 1
        N2 = N * gbin
        y = np.fft.irfft(N2, fr)
        self._emit(y * self._win)

    def _emit(self, framed: np.ndarray) -> None:
        """帧结果并入 OLA 待定段，产出的 hop 样本追加进输出流。"""
        fr, hop = self.frame, self.hop
        if self._pend.size < fr:
            self._pend = np.concatenate(
                (self._pend, np.zeros(fr - self._pend.size, np.float32)))
        self._pend[:fr] += framed.astype(np.float32)
        self._out_ready = np.concatenate((self._out_ready, self._pend[:hop]))
        self._pend = self._pend[hop:]
