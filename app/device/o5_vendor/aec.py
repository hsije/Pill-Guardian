# -*- coding: utf-8 -*-
"""纯 numpy 回声消除（AEC）模块 —— MaixCam2 语音助手公放自回灌抑制。

问题背景：扬声器外放 TTS（24k，重采样后经 aplay 输出），麦克风 16k 单声道同期采集，
扬声器声音被麦克风录回上行给语音服务器，服务器把 TTS 内容当用户语音（自言自语循环）。
本模块在麦克风上行前用自适应滤波把回声从近端信号里减掉。

算法结构（时域 NLMS + 粗延迟预对齐 + 连续漂移补偿）：
1. far-end 参考环形缓冲：push_far() 持续写入扬声器写出流（默认 2 秒容量，>= 1.5s）。
2. 延迟预对齐：far 与 near 之间存在未知固定延迟（声程 + aplay 缓冲，约 50~300ms）。
   用 FFT 归一化互相关在 0~max_delay_ms（默认 1000ms）窗口内估计 far->near 延迟
   （抛物线内插细化到子样本），平时锁定不重算（互相关只在初始化和周期性重估时做，
   平时零开销）。估计出的"延迟"天然包含 aplay 缓冲深度（写出提前量），数学上自洽。
3. 时钟漂移补偿：mic 与播放属不同时钟域（~0.1% 相对漂移，延迟每秒漂 ~1ms）。模块
   用周期性延迟重估（锁定后 ~3s 一次，之后每 delay_recheck_s=10s 一次）估计漂移率
   （积分式修正），并在读取 far 对齐窗时按漂移率做连续的分数样本平移（线性插值，
   块内也按 (1-drift) 间距读取，而不是只在块边界平移）。这样滤波器看到的回声路径
   是（近似）静态的，两次重估之间的残余由 taps 窗口内的自适应跟踪，重估到新延迟后
   按整数样本平移滤波器权重（混响尾小于 taps 时平移不损失已收敛结果）。
   对齐窗锚点在估计延迟上回退 taps/4（默认 16ms）：互相关峰对多径色散远端有
   十几~几十样本的固有偏置，回退后直达径稳定落在 taps 窗内（约 3/4 处），
   混响尾（<3/4 taps）也仍在窗内。
4. NLMS 自适应滤波：子块（默认 4ms）聚合归一化 LMS 更新。为了达到单样本 NLMS 的
   收敛速度，等效步长放大约 step_gain 倍，并配精确回溯线搜索保证每个子块残差能量
   单调不增（对任意信号稳定，不会发散）。全部 numpy 向量化（np.correlate），无逐样本
   Python 循环。PC 实测 100ms 块 ~0.8ms；A53 1GHz 单核估算 ~4-6ms（预算 10ms）。
5. 双端说话检测（DTD，简化版）：
   - far 能量低于阈值（静音）时不滤波不更新，直接透传近端；
   - 滤波器深度收敛后（平滑 ERLE >= 10dB，回声模型已可靠），双判据同时满足才
     冻结系数（并保持 dt_hangover_ms 覆盖音节谷值），防止发散、防止啃话：
     a) 近端能量明显超过回声预测能量（近端以语音为主）；
     b) 残差占近端能量比例高（"多出来的能量"消不掉）。
     收敛中途（ERLE < 10dB）绝不冻结：此时 py 偏小、Pe 偏大，两判据都会把
     "没学好"误读成"双端说话"而卡死收敛；时钟漂移/路径渐变导致的失配是相位错
     （能量不变），在 10dB 收敛下同样不会触发。
6. 安全降级（任何异常状况都透传近端、绝不放大）：far 历史不足（欠载）、far 相对
   近端停推（欠载检测）、延迟无法锁定、延迟超出搜索窗、数值异常等。

使用约定：
- push_far 与 cancel 可在不同线程调用（内部一把 RLock 保护）。
- 时钟同启同停：麦克风停跑期间 far 也要冻结（由 audio_io 门控），否则空闲期
  far 独自推进，两端位置差会累积进延迟估计。每次开麦前应 reset() 重新同起点。
- far 推送节奏不要求平滑（合块 0.3~0.6s 一推没问题）：延迟估计与滤波窗口
  都锚定在近端位置（far 领先近端时按近端算），写入提前量不会进延迟估计；
  推送落后（真欠载）时按 far 实际位置读，读不到的段透传。
- 输入输出均为 16k mono s16le 小端 bytes。

已知限制（实测见 tools/test_aec_pc.py）：
- 实际声学延迟超过 max_delay_ms（默认 1000ms）时无法对齐，透传。
- 尚未收敛时就长时间双端说话，滤波器可能学到部分近端语音（简化 DTD 的固有代价）。
- 回声路径强非线性（扬声器削波）会限制可达 ERLE。
- 漂移率估计要等锁定后第一次延迟重估（默认 5s）才生效：在此之前若时钟偏移很大，
  ERLE 会受限（远端高频分量无法对消），重估+补偿生效后恢复。极端快速跳变的延迟
  （如播放间隙重启）依赖欠载检测 -> 重新锁定路径。
"""

from __future__ import annotations

import logging
import threading

import numpy as np

log = logging.getLogger("o5.aec")

__all__ = ["EchoCanceler"]


def _next_pow2(n: int) -> int:
    p = 1
    while p < n:
        p <<= 1
    return p


def _decode_pcm(pcm16) -> np.ndarray:
    """bytes(s16le) -> float32[-1, 1]。长度按整样本截断，空输入返回空数组。"""
    if pcm16 is None:
        return np.zeros(0, np.float32)
    if isinstance(pcm16, (bytes, bytearray)):
        buf = pcm16
    else:  # memoryview / ndarray 等支持缓冲协议的对象
        buf = bytes(pcm16)
    m = len(buf) // 2
    if m == 0:
        return np.zeros(0, np.float32)
    return np.frombuffer(buf, "<i2", m).astype(np.float32) * np.float32(1.0 / 32768.0)


def _encode_pcm(x: np.ndarray) -> bytes:
    """float[-1, 1] -> bytes(s16le)。全零/透传路径可精确往返（int16 无损）。"""
    y = np.round(np.clip(x, -1.0, 1.0) * 32768.0)
    np.clip(y, -32768, 32767, out=y)
    return y.astype("<i2").tobytes()


class EchoCanceler:
    """时域 NLMS 回声消除器（纯 numpy，无平台依赖）。

    参数：
        sample_rate: 采样率（far/near 一致），默认 16000。
        taps: NLMS 滤波器长度，默认 1024（64ms@16k：对齐残差 + 混响尾）。
        mu: NLMS 步长，默认 0.5（越大收敛越快；内部有逐子块线搜索保底，不会发散）。
        adapt_block_ms: 期望的 cancel() 数据块长度（毫秒），用于内部缓冲余量；
            实际自适应按更小的子块（sub_block_ms）更新以加快收敛。
    关键字参数（可选）：
        max_delay_ms: 延迟搜索窗上限（默认 1000ms，配置 audio.echoMaxDelayMs）。
            含 aplay 管道积压 + 设备内部缓冲 + 声学路径，合块播放下轻松超过 500ms。
        corr_window_ms: 延迟估计用的互相关长度（默认 500ms）。
        delay_recheck_s: 延迟周期性重估间隔（默认 10s；锁定后第一次提前到 ~3s，
            以尽早建立漂移率估计）。
        sub_block_ms: NLMS 子块更新粒度（默认 4ms；越小收敛越快、开销越大）。
        step_gain: 子块聚合更新的等效步长放大倍数（默认 32，带自适应回退 + 线搜索）。
            越大跟踪漂移残余失配越快（等效时间常数越短），代价是稳态失调略增。
        far_gate_rms: far 静音门限（RMS，默认 1e-3 = -60dBFS）。
        dt_near_ratio: 双端说话判定（能量判据）：近端能量超过回声预测能量的倍数
            （默认 1.5）。
        dt_residual_ratio: 双端说话判定（残差判据）：残差/近端能量比超过它
            （默认 0.35）。两个判据同时满足才冻结更新。
        dt_hangover_ms: 双端说话判据触发后的冻结保持时长（默认 300ms），
            覆盖语音音节包络的谷值段（判据在谷值处会暂时不满足）。
        min_correlation: 延迟估计的置信度门限（归一化互相关峰值）。
        warmup_ms: 锁定延迟后无条件自适应的时长（默认 500ms）。
        staleness_ms: far 停推多久判定欠载（默认 900ms，需大于最大合块 0.6s + 余量）。
    """

    def __init__(self, sample_rate: int = 16000, taps: int = 1024,
                 mu: float = 0.5, adapt_block_ms: int = 100, *,
                 dump_dir: str = "",
                 max_delay_ms: float = 1000.0, corr_window_ms: float = 500.0,
                 delay_recheck_s: float = 10.0, sub_block_ms: float = 4.0,
                 step_gain: float = 32.0, far_gate_rms: float = 1.0e-3,
                 dt_near_ratio: float = 1.5, dt_residual_ratio: float = 0.35,
                 dt_hangover_ms: float = 300.0,
                 min_correlation: float = 0.25,
                 warmup_ms: float = 500.0, staleness_ms: float = 900.0):
        sr = int(sample_rate)
        if sr < 8000:
            raise ValueError("sample_rate 需 >= 8000")
        self.sample_rate = sr
        self.taps = max(8, int(taps))
        self._mu = float(mu)
        if not (0.0 < self._mu <= 2.0):
            raise ValueError("mu 需在 (0, 2] 区间")

        self._block_hint = max(1, int(round(sr * adapt_block_ms / 1000.0)))
        self._maxlag = max(16, int(round(sr * max_delay_ms / 1000.0)))
        self._xlen = max(256, int(round(sr * corr_window_ms / 1000.0)))
        # 互相关最小数据量：回声覆盖不足时的短窗相关全是噪声伪峰（AI 刚
        # 开口的前 ~0.3s），宁可晚一点锁也不能锁错——锁错后滤波在错误
        # 参考上输出（ERLE 为负），纠正要等重估/巡检。
        self._min_corr_len = min(self._xlen, max(1024, int(0.3 * sr)))
        self._sub = max(32, int(round(sr * sub_block_ms / 1000.0)))
        self._gain_max = max(1.0, float(step_gain))
        self._gate2 = float(far_gate_rms) ** 2
        self._dt_near = float(dt_near_ratio)
        self._dt_res = float(dt_residual_ratio)
        self._dt_hold_sub = max(1, int(round(
            dt_hangover_ms * sr / 1000.0 / self._sub)))
        # 对齐窗锚点回退量：滤波器窗覆盖 [est-anchor, est-anchor+taps]，直达径落在
        # 窗内约 3/4 处，给互相关估计的多径偏置（可达十几~几十样本）与重估抖动留
        # 出两侧余量，同时混响尾（<3/4 taps）仍在窗内。
        self._anchor_back = self.taps // 4
        self._min_corr = float(min_correlation)
        self._warm_total = max(4, int(round(warmup_ms * sr / 1000.0 / self._sub)))
        self._recheck = max(int(round(delay_recheck_s * sr)), int(0.5 * sr))
        # 锁定后首次重估尽量早（默认 1.5s）：首锁如果撞上伪峰，早点纠偏
        self._first_recheck = min(int(1.5 * sr), int(0.3 * self._recheck))
        self._try_period = max(1, int(0.08 * sr))
        self._stale_margin = int(round(sr * staleness_ms / 1000.0))
        self._q_trigger = self._warm_total + int(5.0 * sr / self._sub)
        self._erle_alpha = 0.9
        self._py_alpha = 0.9

        far_len = int(max(1.5 * sr,
                          self._maxlag + self._xlen + self._block_hint
                          + self.taps + 0.1 * sr))
        self._far_ring = np.zeros(far_len, np.float32)
        near_len = int(self._xlen + 2 * self._block_hint + 0.25 * sr)
        self._near_ring = np.zeros(near_len, np.float32)
        # 单次 cancel 内分段处理的远端窗口上限（保证窗口 + taps 始终在环形缓冲内）
        self._piece = max(self._block_hint,
                          far_len - self._maxlag - self.taps - int(0.05 * sr))

        # 调试转储（audio.echoDebugDump）：far/near 两路 16k PCM 全量落盘，
        # 供离线分析延迟估计为什么锁不上（波形相关 vs 包络相关）。
        self._dump_far = None
        self._dump_near = None
        if dump_dir:
            try:
                import os
                os.makedirs(dump_dir, exist_ok=True)
                self._dump_far = open(os.path.join(dump_dir, "far.pcm"), "wb")
                self._dump_near = open(os.path.join(dump_dir, "near.pcm"), "wb")
                log.info("AEC 调试转储: %s", dump_dir)
            except Exception:
                log.exception("AEC 调试转储开启失败")
                self._dump_far = self._dump_near = None

        self._lock = threading.RLock()
        self.reset()

    # ---------------- 对外接口 ----------------

    def push_far(self, pcm16: bytes) -> None:
        """扬声器侧参考信号（16k mono s16le 小端 bytes）。播放线程每写出一块就调用。

        静音期间也要推全零块（保持 far 时钟推进）；断流会被判定为 far 欠载，
        触发透传并在恢复后重新对齐。线程安全（与 cancel 互斥）。
        """
        a = _decode_pcm(pcm16)
        if a.size == 0:
            return
        if self._dump_far is not None:
            try:
                self._dump_far.write(pcm16)
            except Exception:
                pass
        with self._lock:
            ring = self._far_ring
            r = ring.size
            if a.size >= r:
                ring[:] = a[-r:]
            else:
                p = self._far_n % r
                k = r - p
                if a.size <= k:
                    ring[p:p + a.size] = a
                else:
                    ring[p:] = a[:k]
                    ring[:a.size - k] = a[k:]
            self._far_n += a.size

    def cancel(self, near_pcm16: bytes) -> bytes:
        """麦克风信号（16k mono s16le bytes）-> 消除回声后的残余（同格式）。

        任意块长均可（推荐 100ms/1600 样本量级）。未锁定延迟 / far 静音或欠载时
        返回的残余与输入逐字节一致（透传，绝不衰减近端语音）。
        """
        d = _decode_pcm(near_pcm16)
        if d.size == 0:
            return b""
        if self._dump_near is not None:
            try:
                self._dump_near.write(near_pcm16)
            except Exception:
                pass
        with self._lock:
            n = d.size
            self._near_append(d)          # 近端历史入环（延迟估计要用），near_n 前进

            # -- far 欠载检测：far 停推超过 stale_margin（按近端时间计） --
            # 旧版用 gap 相对缓降基准的跌落幅度判定，会被合块写入的阶梯状
            # far 推进（扬声器 0.3~0.6s 写一块，far 同步跳一格）误触发：
            # 每个块间隙都判欠载 -> 透传 + 重新对齐，AEC 永远收敛不起来。
            # 改为只看"far 最后一次推进距今多久"，对推进节奏不敏感。
            if self._far_n != self._far_last_n:
                self._far_last_n = self._far_n
                self._far_adv_at = self._near_n
            if self._near_n - self._far_adv_at > self._stale_margin:
                self._was_stale = True    # far 欠载：透传，冻结一切状态
                return _encode_pcm(d)
            if self._was_stale:
                self._was_stale = False
                self._realign()           # far 恢复：丢弃旧对齐，重新估计

            self._maybe_update_delay(n)

            if not self._locked:
                return _encode_pcm(d)     # 未锁定：透传（等 far/near 攒够历史）

            self._delay_f += self._drift * n   # 漂移补偿：对齐点连续前移

            out = np.empty(n, np.float32)
            # far 锚定在"近端位置"而不是 far 末梢：合块写入让 far_n 领先近端
            # （写入提前量随块大小锯齿摆动），锚 far_n 的话滤波窗口会跟着块
            # 节奏抖动、权重永远收敛不了。far 落后（真欠载）时仍用 far_n，
            # 读不到的段照旧透传。
            F = min(self._far_n, self._near_n)
            pos = 0
            while pos < n and self._locked:
                m = min(self._piece, n - pos)
                if not self._cancel_piece(d, out, pos, m, n, F):
                    out[pos:pos + m] = d[pos:pos + m]   # far 历史不足：本段透传
                pos += m
            if pos < n:                   # 处理中途被解除锁定：剩余透传
                out[pos:] = d[pos:]

            if not np.isfinite(self._w).all():           # 数值异常兜底
                self._w.fill(0.0)
                self._erle_pow = None
                self._warm = self._warm_total
                self._far_updates = 0

            # 首锁验证：预热刚完成时 ERLE 仍 < 3dB，说明首锁大概率撞上了
            # 伪峰（AI 刚开口、回声覆盖不足时短窗相关的固有风险）——立即
            # 重锁。此时回声覆盖已满，二次锁定必然对准真峰。只查一次。
            if (self._locked and not self._warm_checked
                    and self._far_updates >= self._warm_total):
                self._warm_checked = True
                if self._erle_pow is None or self._erle_pow < 2.0:
                    self._realign()
            # 收敛质量巡检：far 一直有能量却长期收敛不了 -> 延迟可能错锁，重新对齐
            if (self._locked and self._far_updates >= self._q_trigger
                    and (self._erle_pow is None or self._erle_pow < 1.0)):
                self._realign()

            return _encode_pcm(out)

    def stats(self) -> dict:
        """诊断信息：{"erle_db", "delay_ms", "adapted", "locked", "far_s", "near_s"}。

        erle_db：远端活跃且回声占优时段内近端/残余能量比的平滑值（dB），无数据为 0。
        delay_ms：当前锁定的 far->near 延迟（含 aplay 缓冲提前量，含漂移补偿），
                  未锁定为 0。
        adapted：已锁定、完成预热且平滑 ERLE >= 6dB。
        locked：延迟是否已锁定（排查用：locked=False 说明互相关没找到峰）。
        far_s / near_s：累计喂入的远端/近端秒数（far_s 停长说明参考断了）。
        """
        with self._lock:
            if self._erle_pow is not None and self._erle_pow > 0.0:
                erle = float(10.0 * np.log10(self._erle_pow))
            else:
                erle = 0.0
            delay_ms = (float(self._delay_f) * 1000.0 / self.sample_rate
                        if self._locked else 0.0)
            adapted = bool(self._locked
                           and self._far_updates >= self._warm_total
                           and self._erle_pow is not None
                           and self._erle_pow >= 4.0)
            return {"erle_db": erle, "delay_ms": delay_ms, "adapted": adapted,
                    "locked": bool(self._locked),
                    "far_s": self._far_n / float(self.sample_rate),
                    "near_s": self._near_n / float(self.sample_rate)}

    def reset(self) -> None:
        """清空全部状态（缓冲、系数、延迟锁定、漂移估计、统计）。"""
        with self._lock:
            self._far_ring.fill(0.0)
            self._near_ring.fill(0.0)
            self._far_n = 0
            self._near_n = 0
            self._w = np.zeros(self.taps, np.float32)
            self._locked = False
            self._delay_f = 0.0
            self._drift = 0.0
            self._rate_ready = False
            self._t_snap = 0
            self._warm = self._warm_total
            self._far_updates = 0
            self._erle_pow = None
            self._py_pow = None
            self._kappa = min(self._gain_max, 8.0)
            self._dt_hold = 0
            self._short_rechecks = 2
        self._next_try = 0
        self._next_recheck = 0
        self._far_last_n = 0
        self._far_adv_at = 0
        self._was_stale = False
        self._warm_checked = False
        self._xdiag = "未尝试"
        self._next_fail_log = 0

    # ---------------- 内部：缓冲读写（需持锁） ----------------

    def _near_append(self, a: np.ndarray) -> None:
        ring = self._near_ring
        r = ring.size
        if a.size >= r:
            ring[:] = a[-r:]
        else:
            p = self._near_n % r
            k = r - p
            if a.size <= k:
                ring[p:p + a.size] = a
            else:
                ring[p:] = a[:k]
                ring[:a.size - k] = a[k:]
        self._near_n += a.size

    def _far_read(self, start: int, length: int):
        """读绝对区间 [start, start+length) 的 far 数据；越界/已覆盖返回 None。"""
        if length <= 0 or start < 0:
            return None
        ring = self._far_ring
        r = ring.size
        if start < self._far_n - r or start + length > self._far_n:
            return None
        p = start % r
        if p + length <= r:
            return ring[p:p + length].copy()
        return np.concatenate((ring[p:], ring[:p + length - r]))

    def _far_read_frac(self, start_f: float, length: int, slope: float = 1.0):
        """从分数位置 start_f 起按相邻样本间距 slope 读 length 个 far 样本。

        线性插值。slope = 1 - drift：时钟漂移补偿——远端时钟快时（drift>0），
        回声路径在 far 上的推进速度是 (1-drift) 样本/近端样本，块内也要按该
        间距插值读取（而不是只在块边界平移一次），滤波器才能看到静态路径。
        """
        if abs(slope - 1.0) <= 1.0e-9:
            base = int(np.floor(start_f))
            frac = start_f - base
            raw = self._far_read(base, length + 1)
            if raw is None:
                return None
            if frac < 1.0e-6:
                return raw[:length]
            return np.interp(np.arange(length, dtype=np.float64) + frac,
                             np.arange(length + 1, dtype=np.float64),
                             raw.astype(np.float64)).astype(np.float32)
        pos = start_f + slope * np.arange(length, dtype=np.float64)
        lo = int(np.floor(pos[0]))
        hi = int(np.floor(pos[-1])) + 1
        raw = self._far_read(lo, hi - lo + 1)
        if raw is None:
            return None
        return np.interp(pos,
                         np.arange(lo, hi + 1, dtype=np.float64),
                         raw.astype(np.float64)).astype(np.float32)

    def _near_tail(self, length: int, end: int):
        if length <= 0 or end - length < 0 or end > self._near_n:
            return None
        ring = self._near_ring
        r = ring.size
        if length > r:
            return None
        p = (end - length) % r
        if p + length <= r:
            return ring[p:p + length].copy()
        return np.concatenate((ring[p:], ring[:p + length - r]))

    # ---------------- 内部：延迟估计与维护 ----------------

    def _maybe_update_delay(self, n: int) -> None:
        near_end = self._near_n
        if not self._locked:
            if near_end < self._next_try:
                return
            self._next_try = near_end + self._try_period
            est = self._xcorr_delay(near_end)
            if est is not None and est[1] >= self._min_corr:
                self._delay_f = max(4.0, float(est[0]))
                self._locked = True
                log.info("[aec] 延迟锁定 %.0fms（conf=%.2f）",
                         self._delay_f / self.sample_rate * 1000.0, est[1])
            elif near_end >= self._next_fail_log:
                # 每 ~2s 输出一次未锁原因（现场排查卡点）
                self._next_fail_log = near_end + 2.0 * self.sample_rate
                log.info("[aec] 锁定尝试未通过：%s", self._xdiag)
                self._drift = 0.0
                self._rate_ready = False
                self._t_snap = near_end
                self._warm = self._warm_total
                self._far_updates = 0
                self._erle_pow = None
                self._py_pow = None
                self._next_recheck = near_end + self._first_recheck
                self._short_rechecks = 2
            return
        if near_end >= self._next_recheck:
            # 锁定后前两次重估用短间隔（默认 1.5s）：漂移率是积分修正的，
            # 早点收敛到稳态精度；之后回到常规间隔（10s）。
            if self._short_rechecks > 0:
                self._short_rechecks -= 1
                self._next_recheck = near_end + self._first_recheck
            else:
                self._next_recheck = near_end + self._recheck
            est = self._xcorr_delay(near_end)
            if est is not None and est[1] >= self._min_corr:
                est_f = max(4.0, float(est[0]))
                # 已收敛的锁拒绝大幅跳变：重估撞上"AI 刚停说、回声覆盖萎缩"
                # 或音节间隙的伪峰时（部分覆盖窗的归一化伪峰能险胜），别把
                # 好锁拉坏。真延迟剧变（播放通道重建等）时 ERLE 会先崩，
                # 由收敛质量巡检 -> 重对齐兜底，不受此保护影响。
                if (self._erle_pow is not None and self._erle_pow >= 4.0
                        and abs(est_f - self._delay_f) > 0.3 * self._maxlag):
                    return
                # -- 漂移率估计：本次互相关延迟相对当前对齐点的偏差/跨度 --
                span = near_end - self._t_snap
                if span >= self._try_period:
                    rate = (est_f - self._delay_f) / float(span)
                    rate = max(-0.01, min(0.01, rate))
                    if not self._rate_ready:
                        self._drift = rate
                        self._rate_ready = True
                    else:
                        # rate 是"当前漂移估计还差多少"（误差信号），要积分修正
                        # 而不是 EMA 靠向它（EMA 的不动点是真值的一半）。
                        self._drift = max(
                            -0.01, min(0.01, self._drift + 0.5 * rate))
                # -- 对齐点跳到新估计，权重按整数平移保持输出连续 --
                delta = est_f - self._delay_f
                shift = int(round(delta))
                if abs(shift) >= self.taps:
                    # 漂移/变化超出滤波器窗口：重置系数重新收敛
                    self._w.fill(0.0)
                    self._warm = self._warm_total
                    self._far_updates = 0
                    self._erle_pow = None
                elif shift != 0:
                    self._shift_weights(shift)
                self._delay_f = est_f
                self._t_snap = near_end

    def _xcorr_delay(self, near_end: int):
        """FFT 归一化互相关估计 far->near 延迟（子样本精度）。

        返回 (delay_samples: float, conf) 或 None。近端取最近 L 个样本，与 far 尾部
        窗口 [far_n-W, far_n)（W = L+maxlag）做逐延迟能量归一化的互相关，直接径主导
        时峰即延迟；抛物线内插把峰细化到子样本。只在初始化/周期重估时调用。
        """
        L = min(self._xlen, near_end)
        maxlag = self._maxlag
        # 窗口锚定在近端位置（far 领先时取 near_end），与滤波同一个锚：
        # 若锚 far 末梢，合块写入的提前量会被直接算进延迟估计（每次重估
        # 落在不同的摆动相位上，延迟估计来回跳）。
        tip = min(self._far_n, near_end)
        if L < self._min_corr_len or tip < L + maxlag:
            self._xdiag = f"历史不足 near={near_end / self.sample_rate:.1f}s far={self._far_n / self.sample_rate:.1f}s"
            return None
        W = L + maxlag
        far = self._far_read(tip - W, W)
        near = self._near_tail(L, near_end)
        if far is None or near is None:
            self._xdiag = "环形缓冲读取失败"
            return None
        x = near.astype(np.float64)
        y = far.astype(np.float64)
        ex = float(x @ x)
        if ex <= 1.0e-10:
            self._xdiag = "近端全静音"
            return None
        ey = float(y @ y)
        if ey <= 1.0e-10:
            self._xdiag = "far 全静音"
            return None   # far 全静音：没有回声可对齐，省掉这轮 FFT
        # 近端活跃门：末端 0.15s 必须有能量（回声是"现在进行时"，AI 停了
        # 以后不该再触发锁定）；活跃占比 >= 35%（占比太低时部分重叠窗的
        # 归一化伪峰能险胜真峰）。首锁万一仍撞伪峰，由 cancel() 里的
        # 首锁验证在预热结束时兜底重锁。
        act = x * x > self._gate2
        if not act[max(0, act.size - int(0.15 * self.sample_rate)):].any():
            self._xdiag = "近端末尾 0.15s 静音（AI 停说后不该再锁）"
            return None
        if int(act.sum()) < 0.35 * act.size:
            self._xdiag = f"近端活跃占比低 {act.sum() / act.size * 100:.0f}%"
            return None
        nfft = _next_pow2(W + 1)
        a = np.fft.rfft(x, nfft)
        b = np.fft.rfft(y, nfft)
        # r[p] = sum_k x[k] * y[k+p]（相关峰 p = maxlag - delay）
        r = np.fft.irfft(np.conj(a) * b, nfft)[:maxlag + 1]
        cy = np.concatenate(([0.0], np.cumsum(y * y)))
        idx = np.arange(maxlag + 1)
        efar = cy[idx + L] - cy[idx]          # 每个延迟上 far 的局部能量
        # 回声源必然是近期的 far：靠 tip 一侧没有能量（AI 已停一会儿）就
        # 不做估计——否则用户语音与窗内更早的 far 语音做包络级偶然相关，
        # 会假锁定一个毫无意义的延迟，再被周期重估扩散污染。
        tail = int(0.5 * self.sample_rate)
        if W > tail and cy[W] - cy[W - tail] <= self._gate2 * tail:
            self._xdiag = "far 尾 0.5s 静音（AI 未在说话）"
            return None
        den = np.sqrt(np.maximum(ex * efar, 1.0e-30))
        nc = r / den
        p = int(np.argmax(nc))
        conf = float(nc[p])
        self._xdiag = f"conf={conf:.2f} 延迟={(maxlag - p) / self.sample_rate * 1000:.0f}ms"
        pf = float(p)
        if 1 <= p <= maxlag - 1:               # 抛物线子样本细化
            aa, bb, cc = float(nc[p - 1]), float(nc[p]), float(nc[p + 1])
            den2 = aa - 2.0 * bb + cc
            if abs(den2) > 1.0e-12:
                pf = p + 0.5 * max(-1.0, min(1.0, (aa - cc) / den2))
        return maxlag - pf, conf

    def _shift_weights(self, delta: int) -> None:
        """延迟修正 delta 个样本时同步平移滤波器权重，保持输出连续。

        新窗口起点比旧窗口早 delta（delta>0 时）：w_new[i] = w_old[i - delta]。
        混响尾短于 taps 时丢掉的尾部系数接近 0，平移近似无损。
        """
        w = self._w
        t = self.taps
        if delta > 0:
            self._w = np.concatenate(
                (np.zeros(delta, np.float32), w[:t - delta]))
        else:
            self._w = np.concatenate(
                (w[-delta:], np.zeros(-delta, np.float32)))

    def _realign(self) -> None:
        """丢弃当前对齐与收敛状态，回到透传并等待重新锁定的干净路径。"""
        self._locked = False
        self._delay_f = 0.0
        self._drift = 0.0
        self._rate_ready = False
        self._t_snap = 0
        self._warm = self._warm_total
        self._far_updates = 0
        self._erle_pow = None
        self._py_pow = None
        self._dt_hold = 0
        self._next_try = 0
        self._warm_checked = False

    # ---------------- 内部：NLMS 滤波与更新（需持锁） ----------------

    def _cancel_piece(self, d: np.ndarray, out: np.ndarray,
                      pos: int, m: int, n: int, F: int) -> bool:
        """处理本块内 [pos, pos+m) 的近端样本。返回 False 表示 far 历史不足（已透传）。"""
        taps = self.taps
        drift = self._drift
        # 本段第 j 行对应的 far 滑窗（长 taps）整体覆盖 seg（长 m + taps - 1）。
        # 近端绝对序号 q 的滑窗末端 = F - (N_end-1-q) - (delay_f - anchor_back)。
        # delay_f 是块末值：块内更早的样本延迟更小（drift>0 时），读取位置按
        # drift*(n-1-pos-j) 向新端修正 + 相邻行间距 (1-drift)，即块内连续分数
        # 漂移补偿（消除块边界的锯齿状相位失配）。
        seg_start = (F - (self._delay_f - self._anchor_back)
                     - (n - 1 - pos) - (taps - 1) + drift * (n - 1 - pos))
        seg = self._far_read_frac(seg_start, m + taps - 1, 1.0 - drift)
        if seg is None:
            return False
        cs = np.concatenate(
            ([0.0], np.cumsum(seg.astype(np.float64) ** 2)))   # 窗能量前缀和
        w = self._w
        sub = self._sub
        s = 0
        while s < m:
            e1 = min(m, s + sub)
            M = e1 - s
            ssub = seg[s:e1 - 1 + taps]                        # 长 M+taps-1
            ds = d[pos + s:pos + e1]
            Ps = float((cs[s + taps:e1 + taps] - cs[s:e1]).sum())  # Σ||x_j||²
            if Ps <= self._gate2 * M * taps:
                out[pos + s:pos + e1] = ds                     # far 静音：透传
                s = e1
                continue
            y = np.correlate(ssub, w, "valid")                  # 回声估计 y = X @ w
            er = ds - y                                        # 残差
            Pd = float(ds @ ds)
            if Pd <= self._gate2 * M:
                out[pos + s:pos + e1] = ds                     # 近端静音：透传
                s = e1
                continue
            Py = float(y @ y)
            py = self._py_pow
            self._py_pow = Py if py is None \
                else self._py_alpha * py + (1.0 - self._py_alpha) * Py
            Pe = float(er @ er)
            self._far_updates += 1
            # DTD（简化版，双判据 + hangover，仅在深度收敛后武装）：
            # a) 能量判据：近端能量明显超过回声预测能量（近端以语音为主）；
            # b) 残差判据：残差占近端能量比例高（消不掉的"多出来的能量"）。
            # 只有平滑 ERLE >= 10dB（回声模型已可靠）判据才有区分度：收敛中途的
            # 滤波器 py 偏小、Pe 偏大，两判据都会误触发（把"没学好"误读成
            # "双端说话"而卡死）。漂移/路径渐变是相位失配（能量不变），同样不会
            # 在 10dB 收敛下触发。判据触发后保持 dt_hangover_ms 的冻结
            # （音节包络谷值处判据会暂时不满足，不代表双端说话结束了）。
            converged = self._erle_pow is not None and self._erle_pow >= 10.0
            if (self._warm <= 0 and converged and py is not None
                    and Pd > self._dt_near * py and Pe > self._dt_res * Pd):
                self._dt_hold = self._dt_hold_sub
            freeze = self._dt_hold > 0
            if freeze:
                self._dt_hold -= 1
            if not freeze:
                g = np.correlate(ssub, er, "valid")            # g = X^T @ e
                # 子块聚合步长放大 kappa 倍（逼近单样本 NLMS 的收敛速度），
                # 回溯线搜索保证该子块残差能量不增：不稳定信号自动收缩步长。
                alpha = self._mu * self._kappa / (Ps * 1.001 + 1.0e-15)
                r = np.correlate(ssub, g, "valid")             # r = X @ g
                halves = 0
                for _ in range(8):
                    diff = er - alpha * r
                    if float(diff @ diff) <= Pe * 0.999 or alpha < 1.0e-18:
                        break
                    alpha *= 0.5
                    halves += 1
                if halves == 0:
                    # 本步干净：缓慢提升等效步长
                    self._kappa = min(self._gain_max, self._kappa * 1.05)
                else:
                    # 需要收缩：快速下调，避免持续恶化
                    self._kappa = max(1.0, self._kappa * 0.5)
                if halves < 8:
                    w += alpha * g
                if self._warm > 0:
                    self._warm -= 1
                ratio = Pd / Pe if Pe > 1.0e-15 else 1.0e4
                if ratio > 1.0e4:
                    ratio = 1.0e4
                ep = self._erle_pow
                self._erle_pow = ratio if ep is None \
                    else self._erle_alpha * ep + (1.0 - self._erle_alpha) * ratio
            out[pos + s:pos + e1] = er
            s = e1
        return True
