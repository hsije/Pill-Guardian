"""摄像头：omni/video 模式下 ~1fps JPEG，作为最新帧槽供 unit 绑定。

对齐两个参考实现的规则：
- 每个 unit（1 秒）绑定"当前最新一帧"，没帧时用 1x1 黑帧占位（协议层兜底）。
- 模型输入像素预算 448²≈20 万像素，超出部分服务端会等比缩掉：640x480 超预算 53%，
  白白多烧 JPEG 编码 / base64 / 拷贝，所以采集分辨率默认 512x384（4:3 不变形，19.7 万像素）。
- 迟到帧 / 采集线程与取帧线程之间用锁隔离；stop 后帧清空。
- MaixCAM2 上 camera 独占使用：与本应用运行时 launcher 不应同时占用摄像头。

MaixPy 4.12.5 实测 API（docs/api-stubs/camera.pyi）：
- camera.Camera(width, height, format, device=None, fps=-1, buff_num=3, open=True)
- cam.read(block=True, block_ms=-1) -> image.Image
- img.to_jpeg(quality) -> Image；再 .to_bytes() 拿 JPEG 字节
- cam.hmirror(1) / cam.vflip(1)；cam.close()
"""

from __future__ import annotations

import base64
import logging
import threading
import time

log = logging.getLogger("o5.camera")

FRAME_INTERVAL_S = 1.0               # 上行抽帧：协议要求每 unit 绑 1 帧
BG_INTERVAL_S = 0.125                # 屏显副本上限 8Hz。原 0.06（~16Hz）：UI+全模态实测
                                     # CPU 99-108%，麦克风采集线程被饿到丢 40% 音频
                                     # （subband 抑制掉到 0.1dB），预览降半频换音频连续。


class CameraFeed:
    def __init__(self, *, width: int = 416, height: int = 312,
                 jpeg_quality: int = 60, fps: int = 5,
                 hmirror: bool = False, vflip: bool = False,
                 timing=None, preview_size: tuple[int, int] | None = None):
        self.width = width
        self.height = height
        self.jpeg_quality = jpeg_quality
        self.fps = fps                   # 传感器出帧上限：30fps 的 read 唤醒纯属浪费
        self.hmirror = hmirror
        self.vflip = vflip
        self._timing = timing            # 埋点（编码耗时/帧大小/出帧间隔）
        self.preview_size = preview_size  # 屏幕尺寸；采集分辨率小于它时预览先 resize
        self._cam = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._lock = threading.Lock()
        self._frame_b64: str | None = None   # 最新一帧（base64 JPEG）
        self._bg_img = None                   # 屏幕 UI 背景帧（copy 出来的独立缓冲）
        self._last_bg = 0.0
        self._last_jpg = 0.0
        self._last_read = 0.0
        self._frames = 0
        self._epoch = 0                      # 采集代次，防旧回调污染

    # -- 对外 ------------------------------------------------------------

    def start(self) -> bool:
        if self._running:
            return True
        try:
            from maix import camera, image
            try:
                self._cam = camera.Camera(self.width, self.height,
                                          image.Format.FMT_RGB888, fps=self.fps)
            except Exception:
                # 个别固件不接受 fps 参数/档位，回退默认帧率
                self._cam = camera.Camera(self.width, self.height,
                                          image.Format.FMT_RGB888)
            if self.hmirror:
                try:
                    self._cam.hmirror(1)
                except Exception:
                    log.warning("摄像头水平镜像设置失败（忽略）")
            if self.vflip:
                try:
                    self._cam.vflip(1)
                except Exception:
                    log.warning("摄像头垂直镜像设置失败（忽略）")
            # 构造器 fps 参数实测不生效（各分辨率都是 ~10.8fps 出帧）；
            # set_fps(30) 有效（等帧间隔 93ms -> 34ms），给 15fps 预览留足内容源。
            # 关键：set_fps 会把曝光切到 Manual 且增益拉爆（实测 gain=65649，
            # 真实场景整屏过曝成白色 = 白屏问题根因），必须立刻恢复自动曝光。
            try:
                self._cam.set_fps(30)
                try:
                    from maix._maix.camera import AeMode
                    self._cam.exp_mode(AeMode.Auto)
                except Exception:
                    log.warning("恢复自动曝光失败（画面可能过曝发白）")
            except Exception:
                log.warning("set_fps(30) 失败（忽略，按传感器默认帧率）")
        except Exception as e:
            log.error("摄像头打开失败: %s", e)
            self._cam = None
            return False
        self._epoch += 1
        self._frames = 0     # 计数按"本次运行"口径，启动时归零
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="o5-camera",
                                        daemon=True)
        self._thread.start()
        log.info("摄像头已启动（%dx%d, quality=%d, fps<=%d）",
                 self.width, self.height, self.jpeg_quality, self.fps)
        return True

    def stop(self) -> None:
        self._running = False
        self._epoch += 1
        t = self._thread
        if t is not None:
            # Do not close the native camera while _loop can still be inside read()
            # or JPEG encoding.  That race was intermittent on MaixCAM2 and left
            # the AX media pool in a bad state on the next open.
            t.join(timeout=5.0)
            if t.is_alive():
                log.error("摄像头采集线程未能在关闭前退出")
                return
            self._thread = None
        with self._lock:
            self._frame_b64 = None
            self._bg_img = None
        cam = self._cam
        self._cam = None
        if cam is not None:
            try:
                cam.close()
            except Exception:
                pass
        log.info("摄像头已停止（本次采集 %d 帧）", self._frames)

    @property
    def running(self) -> bool:
        return self._running

    def latest(self) -> str | None:
        """取最新一帧（base64 JPEG）；无帧返回 None（协议层会补黑帧）。"""
        with self._lock:
            return self._frame_b64

    def preview(self):
        """取屏幕 UI 背景帧（maix Image，独立缓冲，已缩放到屏幕尺寸）；无则 None。"""
        with self._lock:
            return self._bg_img

    # -- 内部 ------------------------------------------------------------

    def _loop(self) -> None:
        epoch = self._epoch
        while self._running and self._epoch == epoch:
            try:
                # 非阻塞读（设备实测关键）：阻塞版 read() 会把 GIL 带进整帧等待
                # (~93ms)，主线程每让一次 GIL 都被采集线程带进等帧，
                # UI 从 15fps 直接掉到 2fps。无新帧返回 None，sleep 让出 GIL。
                img = self._cam.read(block=False)
            except TypeError:
                # 老固件签名没有 block 参数，退回阻塞读
                img = self._cam.read()
            except Exception:
                log.exception("采集帧失败")
                time.sleep(0.5)
                continue
            if img is None:
                time.sleep(0.005)
                continue
            now = time.monotonic()
            if self._last_read > 0.0 and self._timing is not None:
                self._timing.cam_frame_gap((now - self._last_read) * 1000.0)
            self._last_read = now
            # 1) 上行：每秒挑当前最新帧编码上传（协议：每 unit 绑 1 帧 JPEG）
            if now - self._last_jpg >= FRAME_INTERVAL_S:
                self._last_jpg = now
                try:
                    t0 = time.monotonic()
                    jpg = img.to_jpeg(self.jpeg_quality)
                    data = jpg.to_bytes()
                    t1 = time.monotonic()
                    if data:
                        b64 = base64.b64encode(bytes(data)).decode("ascii")
                        if self._timing is not None:
                            self._timing.jpeg((t1 - t0) * 1000.0,
                                              len(data) / 1024.0,
                                              (time.monotonic() - t1) * 1000.0)
                        with self._lock:
                            self._frame_b64 = b64
                        self._frames += 1
                except Exception:
                    log.exception("JPEG 编码失败")
            # 2) 屏显：跟上传感器帧率的全幅副本（15fps 预览的内容源，~16Hz 上限）
            if now - self._last_bg >= BG_INTERVAL_S:
                self._last_bg = now
                try:
                    t0 = time.monotonic()
                    bg = img.copy()
                    if self._timing is not None:
                        self._timing.cam_copy((time.monotonic() - t0) * 1000.0)
                    ps = self.preview_size
                    if (ps is not None
                            and (bg.width(), bg.height()) != tuple(ps)):
                        # 采集分辨率低于屏幕（512x384 -> 640x480），预览放大铺满
                        t1 = time.monotonic()
                        bg = bg.resize(ps[0], ps[1])
                        if self._timing is not None:
                            self._timing.cam_resize((time.monotonic() - t1) * 1000.0)
                    with self._lock:
                        self._bg_img = bg
                except Exception:
                    pass    # 屏显失败不影响上行
