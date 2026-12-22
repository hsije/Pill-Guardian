"""PineaCAM (松果CAM) MAP demo application, on MaixCAM2 hardware: MiniCPM-V (vision), VoxCPM (read aloud / clone) or MiniCPM-o (audio-video).

Three launcher entries share this code; each entry's main.py names its demo (see DEMOS). All three read the same
MAP key from the shared state directory, so binding this board once, in any of them, serves all of them.

This is intentionally separate from the Pro app: CAM2 uses aarch64/Ubuntu,
24kHz playback and MaixPy Recorder; no Pro USB relay or 48k conversion is used.

Hardware access (camera feed, mic units, aplay playback, echo suppression)
uses the colleague's field-tested modules in device/o5_vendor/.
"""
import asyncio
import base64
import logging
import socket
import sys
import threading
import time
import urllib.error
from pathlib import Path
from urllib.parse import urlsplit

from maix import app, audio, camera, display, image, touchscreen

from device.cam2_audio import PUT_BYTES, ContinuousRecorder, DrainingSpeaker, float24_to_cam2, pcm16_to_float16k, wav_pcm24
from device.ota_integration import busy_guard, mark_started
from device.o5_vendor import camera_feed
from device.o5_vendor.audio_io import AudioIO
from device.o5_vendor.camera_feed import CameraFeed
from map_demos import describe_jpeg, devsig, environment, features, synthesize_wav
from map_demos.vision import OCR_MODEL, OCR_PROMPT
from map_demos.binding import BindingError, Binder, Store, classify_inference_error, mask, parse_qr
from map_demos.config import credentials, has_credentials, mock_enabled
from map_demos.map_http import TransportError, send as http_send
from map_demos.realtime import RealtimeSession, open_realtime


FONT = '/maixapp/share/font/SourceHanSansCN-Regular.otf'
SAMPLE_TEXT = '你好，欢迎体验面壁智能语音合成。'
OUTPUT = Path('/tmp/map_demo_cam2_speech.wav')
PREVIEW = (400, 300)     # was 240x180; the biggest that still clears the status line on a 640x480 screen
VOLUME = 80            # Speaker software gain (colleague default on the same hardware)
AE_SETTLE_S = 1.2      # Discard the first frames: auto exposure has not converged yet (stable by ~1.0 s)
CAPTURE_TIMEOUT_S = 4  # How long past AE_SETTLE_S to wait for a usable frame before giving up
SNAPSHOT_ENCODE_S = 0.25  # While taking one photo the feed encodes this often (it is 1 s for the live feed)
VISION_SIZE = (640, 480)
OMNI_SIZE = (416, 312)  # Model input budget ~448^2; see camera_feed.py
SCAN_SIZE = (640, 480)  # Scan at full resolution: measured on the board, the 320x240 shortcut needs a ~1.5x bigger code
SCAN_EVERY_S = 0.3      # find_qrcodes takes 100-200 ms on the board at this size
PREVIEW_EVERY_S = 0.1   # the live view on the scan page is redrawn this often (the decoder runs in the same loop)
SCAN_TOP_H = 48         # the title strip over the live view
SCAN_BOTTOM_H = 140     # the strip with the hint, the focus bar and the status line
SCAN_DIM = 0.45         # brightness left in those two strips so the text stays readable on any picture
NETWORK_CHECK_S = 6     # how long to wait for the name lookup before saying there is no network
CONFIRM_S = 5           # unbinding needs a second tap within this many seconds
UPDATE_CHECK_DELAY_S = 2.0   # the home screen settles first; the update question comes after
ACCOUNT_BUTTON_W = 76   # width of the 账号 button in the title bar (it sits left of the exit button)
CHECK_TEXT = {
    'bound': '状态正常：这个 Key 可以使用',
    'revoked': '已在 MAP 网页上解除，请返回后重新扫码绑定',
    'rescan': 'MAP 不认这个 Key 了，请返回后重新扫码绑定',
    'retry_later': '暂时无法检查：没有连上 MAP，请看 WiFi',
    'no_clock': '板子时间还没校准，请先连上网络',
    'idle': '',
}
FOCUS_EVERY_S = 0.2     # sharpness of the middle of the frame, about 10 ms on the board
SCAN_VARIANTS = ('raw', 'otsu', 'sharp')   # one per decoder attempt, in turn; see scan_image()
RASTER_PERIOD_S = 2.4   # one full trip of the scan line, up and back down
REPAINT_HZ = 10         # how often the screen is redrawn while the scan line moves
UI_DIR = Path(__file__).resolve().parent / 'ui'   # icons, made by make_ui_icons.py
ICON_SIZE = 44
UI_FILES = ('vox_on', 'vox_off', 'home_v', 'home_vox', 'home_o', 'home_ocr')
HERO_SIZE = 128
# What each launcher entry offers. Modes: 0 vision, 1 read aloud, 2 clone, 3 audio-video (the numbers the rest of the
# code uses). Only a demo with several functions shows function buttons.
DEMOS = {
    'vision': {'title': 'MiniCPM-V 视觉理解', 'modes': (0,), 'hero': 'v', 'blurb': ('拍一张照片，', '让模型描述画面里有什么')},
    'voxcpm': {'title': 'VoxCPM 语音合成', 'modes': (1, 2), 'hero': 'vox', 'blurb': ('朗读一段文字，', '或者克隆你自己的声音')},
    'omni': {'title': 'MiniCPM-o 实时音视频', 'modes': (3,), 'hero': 'o', 'blurb': ('和模型实时对话，', '它看得到画面，也听得到你')},
    'ocr': {'title': 'MiniCPM-OCR 文档识别', 'modes': (4,), 'hero': 'ocr', 'blurb': ('拍一张文档或文字照片，', '识别出里面的全部文字')},
}
MODE_LABELS = {0: '视觉 V4.7', 1: 'VoxCPM2 朗读', 2: 'VoxCPM2 克隆', 3: 'o4.5 音视频', 4: 'OCR 文档识别'}
MODE_ICONS = {1: 'vox', 2: 'vox'}                  # a button icon exists only for the VoxCPM functions
log = logging.getLogger('map.cam2')


class Cam2App:
    def __init__(self, demo='vision'):
        if demo not in DEMOS:
            raise ValueError(f'unknown demo {demo!r}: expected one of {sorted(DEMOS)}')
        self.demo_name, self.demo = demo, DEMOS[demo]
        self.modes = self.demo['modes']
        logging.basicConfig(level=logging.INFO, stream=sys.stdout, force=True,
                            format='%(asctime)s %(name)s %(levelname)s %(message)s')
        image.load_font('zh', FONT, size=22)
        image.set_default_font('zh')
        self.screen = display.Display()
        self.touch = touchscreen.TouchScreen()
        self.w, self.h = self.screen.width(), self.screen.height()
        self.mode = self.modes[0]
        self.status = '选择功能' if len(self.modes) > 1 else '点下方按钮开始'
        self.detail = ''
        self.task = None
        self.stop = asyncio.Event()
        self.record_finished = threading.Event()
        self.cancelled = threading.Event()
        self.pressed = False
        self.last_view = None
        self.preview = None
        self.preview_frames = 0
        self.ocr_text = ''           # the recognised text of the last OCR run, paged on the screen
        self.ocr_page = 0
        self.update_meta = None      # a newer release the server holds (or an unfinished update): offered in a dialog
        self.update_dismissed = False
        self.update_task = None
        self.exit_requested = False
        self.bind_active = False    # the binding flow is running (scanning, or waiting for the user's confirmation)
        self.pairing_code = ''      # shown in big digits while waiting; never logged, never stored
        self.focus = 0.0            # 0..1: sharpness now relative to the best seen since the scan page opened
        self.focus_best = 0.0       # the raw best sharpness seen so far (the meter has no absolute scale)
        self.focus_failed = False
        self.preview_failed = False
        self.creds = None           # the credentials the running task uses (decides how an error is explained)
        self.page = 'home'          # 'home' | 'account'
        self.account_status = ''    # what the last check of the stored key found
        self.account_task = None
        self.unbind_until = 0.0     # a first tap on 解除绑定 is valid until this time; a second tap inside it unbinds
        self.just_unbound = False
        self.bg = image.Color.from_rgb(13, 18, 29)
        self.fg = image.Color.from_rgb(244, 249, 255)
        self.accent = image.Color.from_rgb(41, 174, 152)
        self.scanline = image.Color.from_rgb(150, 255, 215)
        self.muted = image.Color.from_rgb(55, 66, 78)
        self.red = image.Color.from_rgb(195, 72, 80)
        self.canvas = image.Image(self.w, self.h, bg=self.bg)
        self.icons = self.load_icons()
        self.show_account()

    def load_icons(self):
        """{file stem: image} for the button icons and the big icon of this demo; a missing file only means no icon there."""
        icons = {}
        for stem in UI_FILES:
            try:
                icon = image.load(str(UI_DIR / f'{stem}.png'))
                if icon is not None:
                    icons[stem] = icon
            except Exception as exc:
                log.warning('icon %s skipped: %s', stem, type(exc).__name__)
        return icons

    @staticmethod
    def has_credentials():
        return has_credentials()

    def show_account(self):
        """Say on the home screen that this board already holds a MAP key, whichever demo bound it."""
        try:
            account = credentials().account
        except Exception:
            return
        if account:
            self.detail = f'已绑定账号 {account}'

    def centred(self, c, y, text, color, scale):
        try:
            x = max(12, (self.w - image.string_size(text, scale=scale).width()) // 2)
        except Exception:
            x = 12
        c.draw_string(x, y, text, color, scale=scale)

    def scan_animation_tick(self):
        """Changes REPAINT_HZ times a second while the scan line moves, so the main loop redraws; constant otherwise."""
        scanning = self.bind_active and self.preview is not None and not self.pairing_code
        return int(time.monotonic() * REPAINT_HZ) if scanning else 0

    def draw_scan_overlay(self, c, px, py, pw, ph):
        """Corner brackets that show where to hold the code, and a bright line sweeping up and down the whole clear part of
        the picture (px, py, pw, ph)."""
        side = min(pw, ph) - 40
        gx, gy = px + (pw - side) // 2, py + (ph - side) // 2
        arm, t = 28, 3
        for cx, cy, dx, dy in ((gx, gy, 1, 1), (gx + side, gy, -1, 1), (gx, gy + side, 1, -1), (gx + side, gy + side, -1, -1)):
            c.draw_rect(cx if dx > 0 else cx - arm, cy if dy > 0 else cy - t, arm, t, self.accent, thickness=-1)
            c.draw_rect(cx if dx > 0 else cx - t, cy if dy > 0 else cy - arm, t, arm, self.accent, thickness=-1)
        y = py + 6 + raster_y(time.monotonic(), ph - 12, RASTER_PERIOD_S)
        c.draw_rect(px, y - 4, pw, 1, self.accent, thickness=-1)
        c.draw_rect(px, y + 4, pw, 1, self.accent, thickness=-1)
        c.draw_rect(px, y - 1, pw, 3, self.scanline, thickness=-1)

    def screen_view(self, img, top_h=44, bottom_h=105):
        """A camera picture sized to the whole screen, with dimmed strips where text has to stay readable (the
        board draws without alpha blending, so the dimming is done on the pixels). Falls back to a plain resize."""
        try:
            arr = image.image2cv(img, ensure_bgr=False, copy=True)
            if arr.shape[1] != self.w or arr.shape[0] != self.h:
                shown = image.cv2image(arr, bgr=False, copy=True).resize(self.w, self.h)
                arr = image.image2cv(shown, ensure_bgr=False, copy=True)
            arr[:top_h] = (arr[:top_h] * SCAN_DIM).astype(arr.dtype)
            arr[self.h - bottom_h:] = (arr[self.h - bottom_h:] * SCAN_DIM).astype(arr.dtype)
            return image.cv2image(arr, bgr=False, copy=True)
        except Exception as exc:
            if not self.preview_failed:
                self.preview_failed = True
                log.warning('screen view off: %s', type(exc).__name__)
            return img.resize(self.w, self.h)

    def scan_preview(self, frame):
        """The scan page's view of the camera frame: the whole screen, with its own strip heights."""
        return self.screen_view(frame, SCAN_TOP_H, SCAN_BOTTOM_H)

    def account_visible(self):
        """The 账号 button: only where an account can exist, and never over a running task or the binding pages."""
        if self.bind_active or (self.task is not None and not self.task.done()):
            return False
        return features.binding_enabled() or self.has_credentials()

    def account_button(self):
        """(x, y, w, h) of the 账号 button, left of the exit button."""
        return (self.w - 65 - ACCOUNT_BUTTON_W - 6, 0, ACCOUNT_BUTTON_W, 42)

    def armed(self):
        return time.monotonic() < self.unbind_until

    def open_account(self):
        self.page, self.just_unbound, self.unbind_until = 'account', False, 0.0
        if self.has_credentials():
            self.account_status = '正在检查…'
            self.account_task = asyncio.create_task(self.refresh_account())
        else:
            self.account_status = ''

    async def refresh_binding(self):
        """At start, quietly: a binding removed on the MAP web page is found now, not at the first request. Says something
        only when the key was found to be gone; no network or any other trouble leaves everything as it is."""
        env = environment.current()
        try:
            if not await self.has_network(env):
                return
            outcome = await asyncio.to_thread(self.make_binder(env, Store()).check, self.stop.is_set)
        except Exception as exc:
            log.warning('start-up key check failed: %s', type(exc).__name__)
            return
        if outcome.state in ('revoked', 'rescan') and (self.task is None or self.task.done()):
            self.status, self.detail = '绑定已被解除', '点「开始体验」重新扫码'
            log.info('start-up check: binding is gone (%s)', outcome.state)

    async def refresh_account(self):
        """Ask MAP whether the stored key is still good; a binding removed on the web page is noticed and forgotten here."""
        env = environment.current()
        store = Store()
        try:
            outcome = await asyncio.to_thread(self.make_binder(env, store).check, self.stop.is_set)
            self.account_status = CHECK_TEXT.get(outcome.state) or outcome.message or '无法检查'
        except Exception as exc:
            log.warning('account check failed: %s', type(exc).__name__)
            self.account_status = '暂时无法检查'

    def unbind_here(self):
        """Forget the key on this board. MAP has no device-side unbind: the binding stays listed on the MAP web page."""
        Store().clear_binding()
        self.creds, self.unbind_until, self.just_unbound = None, 0.0, True
        self.account_status = '已解除本机绑定'
        self.detail = ''
        log.info('binding forgotten on this board by the user')

    def paint_account(self, c):
        """Who this board is bound to, whether that still holds, and the unbind button (two taps)."""
        c.draw_string(12, 8, 'MAP 账号', self.fg, scale=.75)
        c.draw_rect(self.w - 65, 0, 65, 42, self.red, thickness=-1)
        c.draw_string(self.w - 60, 7, '退出', self.fg, scale=.75)
        bound = Store().load_bound()
        if bound is not None:
            c.draw_string(24, 64, '这块板子已绑定 MAP 账号', self.fg, scale=.7)
            c.draw_string(24, 98, bound.account or '（账号名未知）', self.accent, scale=1.0)
            c.draw_string(24, 148, '设备 Key  ' + mask(bound.api_key), self.fg, scale=.7)
            c.draw_string(24, 184, self.account_status, self.fg, scale=.7)
            c.draw_string(24, 240, '三个 Demo 共用这一个绑定。', self.fg, scale=.62)
            c.draw_string(24, 266, '换账号：先解除绑定，再回到任意 Demo 重新扫码。', self.fg, scale=.62)
            armed = self.armed()
            c.draw_rect(24, self.h - 96, self.w - 48, 38, self.red if armed else self.muted, thickness=-1)
            c.draw_string(40, self.h - 91, '再点一次，确认解除绑定' if armed else '解除绑定', self.fg, scale=.75)
        else:
            if self.just_unbound:
                c.draw_string(24, 64, '已解除这块板子上的绑定', self.accent, scale=.9)
                c.draw_string(24, 116, '注意：这只是让板子忘掉 Key。', self.fg, scale=.72)
                c.draw_string(24, 150, 'MAP 网页的设备列表里还有它，', self.fg, scale=.72)
                c.draw_string(24, 184, '请到网页上也把这台设备移除。', self.fg, scale=.72)
                c.draw_string(24, 240, '换账号：返回后点「开始体验」重新扫码。', self.fg, scale=.62)
            else:
                c.draw_string(24, 64, '这块板子还没有绑定 MAP 账号', self.fg, scale=.8)
                c.draw_string(24, 112, '返回后点「开始体验」，会先扫码绑定。' if features.binding_enabled()
                              else '这个版本暂未开放账号绑定。', self.fg, scale=.7)
                if self.account_status:
                    c.draw_string(24, 156, self.account_status, self.fg, scale=.7)
        c.draw_rect(24, self.h - 44, self.w - 48, 38, self.accent, thickness=-1)
        c.draw_string(40, self.h - 39, '返回', self.fg, scale=.75)
        self.screen.show(c)

    def app_id(self):
        """This app's launcher id, for the updater's telemetry. Works in the suite layout (app.yaml next to the
        app root) and in the repository (demos/<demo>/app.yaml); falls back to the directory name."""
        root = Path(__file__).resolve().parent.parent
        for candidate in (root / 'app.yaml', root / 'demos' / self.demo_name / 'app.yaml'):
            try:
                for line in candidate.read_text(encoding='utf-8').splitlines():
                    if line.startswith('id:'):
                        return line.split(':', 1)[1].strip()
            except OSError:
                continue
        return root.name

    async def check_for_update(self):
        """Quietly, in the background: does the server hold a newer release? A dialog offers it when it does.
        Any problem - no updater (running outside the OTA suite), no network, a busy updater - just means no dialog:
        this must never keep the app from starting or running."""
        try:
            await asyncio.sleep(UPDATE_CHECK_DELAY_S)
            import boot
            updater = boot.load()
            job = await asyncio.to_thread(updater.pending)
            if job:
                self.update_meta = {'version': job.get('to'), 'size': 0, 'pending': True}
                return
            meta = await asyncio.to_thread(updater.check, self.app_id())
            if meta:
                self.update_meta = meta
        except Exception as exc:  # noqa: BLE001 - an update question is never worth breaking the app over
            log.info('update check skipped: %s', type(exc).__name__)

    def update_dialog_rect(self):
        return 60, 130, self.w - 120, 210

    def update_dialog_visible(self):
        return (self.update_meta is not None and not self.update_dismissed and not self.exit_requested
                and not self.bind_active and not self.pairing_code
                and (self.task is None or self.task.done()))

    def draw_update_dialog(self, c):
        dx, dy, dw, dh = self.update_dialog_rect()
        c.draw_rect(dx, dy, dw, dh, self.muted, thickness=-1)
        c.draw_rect(dx, dy, dw, dh, self.accent, thickness=2)
        c.draw_string(dx + 20, dy + 16, '发现新版本 ' + str(self.update_meta.get('version', '')), self.fg, scale=.8)
        if self.update_meta.get('pending'):
            c.draw_string(dx + 20, dy + 58, '上次的更新还没装完，可以继续', self.fg, scale=.62)
        else:
            size = self.update_meta.get('size') or 0
            c.draw_string(dx + 20, dy + 58, f'大小 {size / 1024 / 1024:.1f} MB · 更新全部应用', self.fg, scale=.62)
        c.draw_string(dx + 20, dy + 84, '也可以稍后在「面壁更新」里安装', self.fg, scale=.62)
        c.draw_rect(dx + 20, dy + dh - 64, 170, 46, self.accent, thickness=-1)
        c.draw_string(dx + 52, dy + dh - 50, '去更新', self.fg, scale=.72)
        c.draw_rect(dx + dw - 190, dy + dh - 64, 170, 46, self.red, thickness=-1)
        c.draw_string(dx + dw - 152, dy + dh - 50, '稍后', self.fg, scale=.72)

    def paint(self):
        c = self.canvas
        if self.page == 'account':
            c.draw_rect(0, 0, self.w, self.h, self.bg, thickness=-1)
            self.paint_account(c)
            return (self.w - 36) // 2, max(36, min(58, (self.h - 160) // 2))
        live = self.preview is not None and not self.pairing_code and (
            self.bind_active or self.mode in (0, 3) or (self.mode == 4 and not self.ocr_text))
        if live:
            c.draw_image(0, 0, self.preview)            # the camera picture fills the whole screen
        else:
            c.draw_rect(0, 0, self.w, self.h, self.bg, thickness=-1)
        title = '模拟测试 · 非 MAP' if mock_enabled() else self.demo['title']
        c.draw_string(12, 8, title, self.fg, scale=.75)
        c.draw_rect(self.w - 65, 0, 65, 42, self.red, thickness=-1)
        c.draw_string(self.w - 60, 7, '退出', self.fg, scale=.75)
        if not live and self.account_visible():
            ax, ay, aw, ah = self.account_button()
            c.draw_rect(ax, ay, aw, ah, self.muted, thickness=-1)
            c.draw_string(ax + 10, 7, '账号', self.fg, scale=.75)
        width = (self.w - 36) // 2
        row = max(36, min(58, (self.h - 160) // 2))
        has_buttons = len(self.modes) > 1
        top = 50 + (row + 4 if has_buttons else 0)       # the first free line under the buttons
        if has_buttons and not self.bind_active:         # the binding pages use the whole screen: no function buttons there
            for i, mode in enumerate(self.modes):
                x = 12 + i * (width + 12)
                c.draw_rect(x, 50, width, row, self.accent if mode == self.mode else self.muted, thickness=-1)
                icon = self.icons.get(f"{MODE_ICONS[mode]}_{'on' if mode == self.mode else 'off'}") if mode in MODE_ICONS else None
                if icon is not None:
                    c.draw_image(x + 8, 50 + (row - ICON_SIZE) // 2, icon)
                c.draw_string(x + (16 + ICON_SIZE if icon is not None else 6), 50 + max(7, (row - 18) // 2), MODE_LABELS[mode], self.fg, scale=.62)
        if self.preview is None and not self.bind_active and not self.pairing_code and not self.ocr_text:
            # Nothing running yet: the demo's own icon and one line about what it does.
            hero = self.icons.get('home_' + self.demo['hero'])
            if hero is not None:
                c.draw_image((self.w - hero.width()) // 2, top + 6, hero)
            for n, line in enumerate(self.demo['blurb']):
                self.centred(c, top + 6 + HERO_SIZE + 12 + n * 28, line, self.fg, .8)
        if self.pairing_code:
            # The user types this into the MAP web page. Big, centred, and nothing else competes with it.
            try:
                size = image.string_size(self.pairing_code, scale=3.6)
                x = max(12, (self.w - size.width()) // 2)
            except Exception:
                x = 200
            c.draw_string(x, 110, self.pairing_code, self.accent, scale=3.6)
            c.draw_string(12, 230, '请在 MAP 网页里输入这 6 位配对码', self.fg, scale=.8)
            c.draw_string(12, 262, '输入后这里会自动继续，不用点任何按键', self.fg, scale=.62)
        elif live and self.bind_active:
            # Guide square, scan line and the sharpness bar over the picture; the two strips under the text were dimmed in
            # scan_preview(). Turn the lens until the bar is longest.
            bottom = self.h - SCAN_BOTTOM_H
            self.draw_scan_overlay(c, 0, SCAN_TOP_H, self.w, bottom - SCAN_TOP_H)
            good = self.focus >= .85
            c.draw_string(24, bottom + 6, '清晰了，可以扫码' if good else '转镜头，让下面这条变到最长', self.fg, scale=.62)
            bar = self.w - 48
            c.draw_rect(24, bottom + 26, bar, 12, self.muted, thickness=-1)
            c.draw_rect(24, bottom + 26, int(bar * min(1.0, max(0.0, self.focus))), 12, self.accent if good else self.red, thickness=-1)
        elif live:
            caption = '本次拍到的照片' if self.mode in (0, 4) else f'镜头帧 {self.preview_frames}'
            c.draw_string(24, self.h - 122, caption, self.muted, scale=.62)
        if self.ocr_text and self.mode == 4 and not self.bind_active and (self.task is None or self.task.done()):
            pages = ocr_pages(self.ocr_text)
            page = pages[self.ocr_page % len(pages)]
            for n, line in enumerate(page):
                c.draw_string(24, 56 + n * 22, line, self.fg, scale=.62)
            c.draw_string(24, self.h - 122, f'第 {self.ocr_page % len(pages) + 1}/{len(pages)} 页 · 点屏幕翻页', self.muted, scale=.62)
        c.draw_string(12, self.h - 95, self.status[:24], self.fg, scale=.72)
        c.draw_string(12, self.h - 70, self.detail[-28:], self.fg, scale=.62)
        active = self.task is not None and not self.task.done()
        c.draw_rect(24, self.h - 44, self.w - 48, 38, self.red if active else self.accent, thickness=-1)
        label = '结束录音' if active and self.mode == 2 and not self.record_finished.is_set() else '停止任务' if active else '开始体验'
        c.draw_string(40, self.h - 39, label, self.fg, scale=.75)
        if self.update_dialog_visible():
            self.draw_update_dialog(c)
        self.screen.show(c)
        return width, row

    def play(self, pcm):
        """Play a finished 24 kHz clip through the aplay pipe and wait for its tail."""
        speaker = DrainingSpeaker(output_rate=24000, volume=VOLUME)
        speaker.start()
        try:
            for offset in range(0, len(pcm), PUT_BYTES):
                if self.stop.is_set():
                    return False
                speaker.put(pcm[offset:offset + PUT_BYTES], 24000)
            return speaker.drain(self.stop)
        finally:
            speaker.stop()

    def capture_frame(self, feed):
        """Wait for auto exposure, then return (jpeg bytes, preview image).

        Measured on a MaixCAM2: the first JPEG the feed encodes (about 0.2 s after the camera opens)
        is washed out (mean brightness 233, no contrast); exposure is right from about 0.3 s and
        stable by 1.0 s. The feed encodes one JPEG per second, so a frame is accepted only after
        AE_SETTLE_S has passed AND a later frame has replaced the first one.
        """
        started = time.monotonic()
        first = None
        next_live = 0.0
        while not self.stop.is_set():
            elapsed = time.monotonic() - started
            if elapsed > AE_SETTLE_S + CAPTURE_TIMEOUT_S:
                raise RuntimeError('摄像头未返回画面')
            latest = feed.latest()
            if first is None and latest:
                first = latest
            if elapsed >= AE_SETTLE_S and latest and latest != first and feed.preview() is not None:
                return base64.b64decode(latest), feed.preview()
            if elapsed >= next_live:      # show the camera while it settles: a frozen screen looks broken
                next_live = elapsed + .15
                live = feed.preview()
                if live is not None:
                    self.preview = self.screen_view(live)
                    self.preview_frames += 1
            time.sleep(.05)
        return None, None

    def visual(self, key, signer=None):
        self.preview = None
        self.preview_frames = 0
        feed = CameraFeed(width=VISION_SIZE[0], height=VISION_SIZE[1], jpeg_quality=75, fps=5,
                          preview_size=(self.w, self.h))   # screen-native: the picture fills the whole screen
        # The feed's JPEG interval is a module constant of the vendored file: for one photo make it
        # short so the settled frame is picked up quickly, then put the live-feed value back.
        live_interval = camera_feed.FRAME_INTERVAL_S
        camera_feed.FRAME_INTERVAL_S = SNAPSHOT_ENCODE_S
        try:
            try:
                if not feed.start():
                    raise RuntimeError('摄像头打开失败')
                try:
                    jpeg, preview = self.capture_frame(feed)
                finally:
                    # Close synchronously before MAP.  Closing in a background thread
                    # raced the next camera open and could corrupt the AX media pool.
                    feed.stop()
            finally:
                camera_feed.FRAME_INTERVAL_S = live_interval
            if jpeg is None:
                return
            self.status = '正在识别...'
            self.preview = self.screen_view(preview)
            self.preview_frames = 1
            prompt = OCR_PROMPT if self.mode == 4 else '请简要描述画面中的内容。'
            # describe_jpeg defaults to MiniCPM-V.  Only OCR overrides the model;
            # passing model=None serializes a request without a usable model field.
            model = OCR_MODEL if self.mode == 4 else None
            if model is None:
                result = describe_jpeg(key, jpeg, prompt, signer=signer)
            else:
                result = describe_jpeg(key, jpeg, prompt, signer=signer, model=model)
            if self.mode == 4:
                self.ocr_text, self.ocr_page, self.status = result, 0, '识别完成，点屏幕翻页'
                self.detail = f'共 {len(result)} 字'
            else:
                self.detail = result
                self.status = '模拟回答' if mock_enabled() else '视觉回答'
        finally:
            # stop() is idempotent and also covers capture/start failures.
            feed.stop()

    def speak(self, key, clone, signer=None):
        recorder = capture = None
        try:
            if clone:
                recorder = audio.Recorder(sample_rate=16000, format=audio.Format.FMT_S16_LE, channel=1, block=False)
                recorder.reset(True)
                capture = ContinuousRecorder(recorder, max_seconds=10)
                self.status = '请说话，点“结束录音”后提交'
                reference = capture.take_reference(self.record_finished, self.cancelled)
                if reference is None:
                    self.status = '录音已取消'
                    return
            else:
                reference = None
            if self.stop.is_set() or self.cancelled.is_set():
                return
            self.status = '合成语音中...'
            synthesize_wav(key, SAMPLE_TEXT, OUTPUT, reference_wav=reference, signer=signer)
            pcm = wav_pcm24(OUTPUT)
            self.status = '正在播放'
            self.play(pcm)
            self.status = '模拟播放完成' if mock_enabled() else '播放完成'
        finally:
            if capture:
                capture.close()
            if recorder:
                recorder.reset(False)
            OUTPUT.unlink(missing_ok=True)

    async def omni(self, key, signer=None):
        feed = audio_io = receiver = session = None
        self.preview = None
        self.preview_frames = 0
        try:
            feed = CameraFeed(width=OMNI_SIZE[0], height=OMNI_SIZE[1], jpeg_quality=60, fps=5, preview_size=PREVIEW)
            if not feed.start():
                raise RuntimeError('摄像头打开失败')
            self.status = '连接 MAP...'
            async with open_realtime(key, signer=signer) as ws:
                session = RealtimeSession(ws)
                deadline = time.monotonic() + 60
                while not self.stop.is_set() and session.state != 'ready':
                    if time.monotonic() >= deadline:
                        raise TimeoutError('等待 MAP 会话超时')
                    try:
                        event = await asyncio.wait_for(session.receive(), timeout=1)
                    except asyncio.TimeoutError:
                        continue
                    if event['type'] == 'queued':
                        self.status = '模型排队中'
                    if event['type'] in ('error', 'closed'):
                        raise RuntimeError('MAP 会话未建立')
                if self.stop.is_set():
                    return
                # Colleague's pipeline: aplay speaker (GIL friendly), non-blocking
                # mic emitting exact 1 s units, sub-band echo suppression plus
                # ducking so the speaker is not fed back as user speech.
                audio_io = AudioIO(output_volume=VOLUME, aec_mode='subband', mic_duck=0.2)
                speaker = audio_io.start_speaker()
                loop = asyncio.get_running_loop()
                units = asyncio.Queue()
                audio_io.set_on_unit(lambda unit, _t: loop.call_soon_threadsafe(units.put_nowait, unit))
                audio_io.start_mic()
                self.status = '音视频对话中'

                async def receive_outputs():
                    while not self.stop.is_set():
                        event = await session.receive()
                        if event['type'] == 'text':
                            self.detail = event['text'][-28:]
                            if mock_enabled():
                                self.status = '已收到模拟音视频回复'
                        elif event['type'] == 'audio':
                            pcm = float24_to_cam2(event['pcm_f32_24k'])
                            for offset in range(0, len(pcm), PUT_BYTES):
                                speaker.put(pcm[offset:offset + PUT_BYTES], 24000)
                        elif event['type'] in ('closed', 'error'):
                            self.status = '会话已断开'
                            self.stop.set()
                            break

                receiver = asyncio.create_task(receive_outputs())
                missing_frames = 0
                while not self.stop.is_set() and not receiver.done():
                    if not audio_io.mic_healthy():
                        raise RuntimeError('麦克风无数据')
                    try:
                        unit = await asyncio.wait_for(units.get(), timeout=.2)
                    except asyncio.TimeoutError:
                        shown = feed.preview()
                        if shown is not None:
                            self.preview = self.screen_view(shown)
                            self.preview_frames += 1
                        continue
                    latest = feed.latest()
                    if latest is None:
                        missing_frames += 1
                        if missing_frames == 3:
                            log.warning('摄像头尚无帧，已跳过 %d 个音频单元', missing_frames)
                        continue
                    await session.send_input(pcm16_to_float16k(unit), base64.b64decode(latest))
                    self.preview = self.screen_view(feed.preview())
                    self.preview_frames += 1
                if receiver.done() and not receiver.cancelled() and not self.stop.is_set():
                    receiver.result()
        finally:
            if session:
                try:
                    await session.close()
                except Exception:
                    pass
            if receiver:
                receiver.cancel()
                try:
                    await receiver
                except asyncio.CancelledError:
                    pass
                except Exception:
                    if not self.stop.is_set():
                        raise
            if audio_io:
                await asyncio.to_thread(audio_io.stop_mic)
                await asyncio.to_thread(audio_io.stop_speaker)
            if feed:
                await asyncio.to_thread(feed.stop)
            self.preview = None

    def start(self):
        """Start the selected function, or the binding flow when this board has no MAP key yet."""
        self.ocr_text, self.ocr_page = '', 0
        self.stop = asyncio.Event()
        self.record_finished = threading.Event()
        self.cancelled = threading.Event()
        try:
            creds = credentials()
        except RuntimeError as exc:
            if features.binding_enabled():
                # First use (or the binding was removed): bind this board to the user's MAP account.
                self.creds = None
                self.task = asyncio.create_task(self.run(self.bind_flow()))
            else:
                # Builds that do not offer binding yet (the factory release 1.0.0).
                log.warning('no MAP credential: %s', exc)
                self.status = '功能尚未开通'
                self.detail = '请联网更新到最新版本'
            return
        self.creds = creds
        key = creds.api_key
        if self.mode == 3:
            work = self.omni(key, creds.signer)
        elif self.mode in (0, 4):
            work = asyncio.to_thread(self.visual, key, creds.signer)
        else:
            work = asyncio.to_thread(self.speak, key, self.mode == 2, creds.signer)
        self.task = asyncio.create_task(self.run(work))

    async def main(self):
        width, row = self.paint()
        app_started_at = time.monotonic()
        # The main screen is up: tell the OTA updater this release started healthy.
        await asyncio.to_thread(mark_started)
        self.update_task = asyncio.create_task(self.check_for_update())
        if features.binding_enabled():
            if not self.has_credentials():
                self.start()                       # no MAP key on this board yet: scan the binding QR code first
            else:
                self.account_task = asyncio.create_task(self.refresh_binding())
        try:
            while not app.need_exit():
                if self.exit_requested and (self.task is None or self.task.done()):
                    break
                x, y, pressed = self.touch.read()
                if pressed and not self.pressed:
                    active = self.task is not None and not self.task.done()
                    ax, ay, aw, ah = self.account_button()
                    if self.update_dialog_visible() and y > 42:
                        dx, dy, dw, dh = self.update_dialog_rect()
                        if dx + 20 <= x < dx + 190 and dy + dh - 64 <= y < dy + dh - 18:
                            log.info('handing the update over to the update app')
                            app.switch_app('modelbest_update')
                            self.exit_requested = True
                        elif dx + dw - 190 <= x < dx + dw - 20 and dy + dh - 64 <= y < dy + dh - 18:
                            self.update_dismissed = True
                    elif x >= self.w - 65 and y <= 42:
                        self.stop.set()
                        self.cancelled.set()
                        self.record_finished.set()
                        self.exit_requested = True
                        self.status = '正在退出，请等待任务结束' if active else '退出中'
                    elif self.page == 'account' and not self.exit_requested:
                        if y >= self.h - 44:
                            self.page = 'home'
                            self.show_account()
                        elif self.h - 96 <= y < self.h - 56 and self.has_credentials():
                            if self.armed():
                                self.unbind_here()
                            else:
                                self.unbind_until = time.monotonic() + CONFIRM_S
                    elif (not self.exit_requested and not active and ax <= x < ax + aw and y <= ah
                          and self.account_visible()):
                        self.open_account()
                    elif not self.exit_requested and not active and len(self.modes) > 1 and 50 <= y < 50 + row:
                        col = 0 if 12 <= x < 12 + width else 1 if 24 + width <= x < 24 + width * 2 else -1
                        if 0 <= col < len(self.modes):
                            self.mode = self.modes[col]
                            self.preview = None
                            self.preview_frames = 0
                    elif (not self.exit_requested and not active and self.mode == 4 and self.ocr_text
                          and 44 < y < self.h - 44):
                        self.ocr_page += 1
                    elif not self.exit_requested and y >= self.h - 44:
                        if active:
                            if self.mode == 2 and not self.record_finished.is_set():
                                self.record_finished.set()
                                self.status = '正在提交参考音频'
                            else:
                                self.stop.set()
                                self.cancelled.set()
                                self.status = '正在停止'
                        else:
                            self.start()
                self.pressed = bool(pressed)
                active_now = self.task is not None and not self.task.done()
                # Show first reply via status; avoid redrawing every realtime delta.
                view = (self.mode, self.status, self.detail if not (active_now and self.mode == 3) else '', active_now,
                        self.preview_frames if (self.mode in (0, 3, 4) or self.bind_active) else 0, self.pairing_code,
                        self.scan_animation_tick(), self.page, self.account_status, self.armed(), self.just_unbound,
                        self.update_dialog_visible())
                if view != self.last_view:
                    width, row = self.paint()
                    self.last_view = view
                await asyncio.sleep(.04)
        finally:
            self.stop.set()
            self.cancelled.set()
            self.record_finished.set()
            if self.task:
                await self.task
            if self.account_task is not None and not self.account_task.done():
                self.account_task.cancel()
            if self.update_task is not None and not self.update_task.done():
                self.update_task.cancel()
            self.touch.close()
            self.screen.close()
            try:
                import updater
                updater.emit('app_stopped', app=self.app_id(),
                             duration_s=max(0, int(time.monotonic() - app_started_at)))
                updater.flush_in_background()
            except Exception:
                pass

    async def run(self, work):
        # Camera, microphone and model session are in use for the whole task: keep the OTA
        # updater from swapping files underneath, and let it install once we are idle again.
        try:
            with busy_guard():
                await work
        except urllib.error.HTTPError as exc:
            self.explain_http_error(exc)
        except TransportError as exc:
            self.status = '网络连接失败'
            self.detail = '请检查 WiFi 后重试（' + str(exc.kind) + '）'
            print('MAP_CAM2_NETWORK', exc.kind, flush=True)
        except urllib.error.URLError as exc:
            self.status = '网络连接失败'
            reason = getattr(exc, 'reason', exc)
            self.detail = '请检查 WiFi 后重试（' + type(reason).__name__ + '）'
            print('MAP_CAM2_NETWORK', type(reason).__name__, str(reason)[:120], flush=True)
        except Exception as exc:
            self.status = '执行失败'
            self.detail = type(exc).__name__ + ': ' + str(exc)[:36]
            print('MAP_CAM2_ERROR', type(exc).__name__, str(exc)[:120], flush=True)

    def explain_http_error(self, exc):
        """MAP answered with an error. Show what the user can act on; only a revoked binding removes the key."""
        try:
            body = exc.read(4096)
        except Exception:
            body = b''
        failure = classify_inference_error(exc.code, body)
        message = failure.message
        signed = getattr(self.creds, 'signer', None) is not None
        if signed and self.mode in (1, 2, 3) and failure.kind in ('proof', 'unauthorized'):
            # Measured 2026-11-13: MAP's speech and realtime endpoints answer 401 invalid_api_key for a device key,
            # with and without a signature - they do not know device keys yet. Vision (chat completions) works.
            message = 'MAP 的语音和音视频还没开放设备 Key（视觉可用），等 MAP 开通'
        self.status, self.detail = split_message(message)
        log.warning('MAP answered HTTP %s (%s)', exc.code, failure.kind)
        if failure.clear_binding:
            Store().clear_binding()

    # -- binding this board to a MAP account (features.binding_enabled) ------------------

    def make_binder(self, env, store):
        key = devsig.DeviceKey.load_or_create(store.key_path)
        return Binder(env, key, store, lambda request: http_send(request, env.hosts),
                      trace=lambda step, status, code, request_id: log.info('map %s http=%s code=%s ref=%s', step, status, code, request_id))

    def show_pairing(self, code):
        self.pairing_code = code
        self.status, self.detail = '请输入配对码', '用 MAP 网页确认这块板子'

    def show_outcome(self, outcome):
        self.pairing_code = ''
        self.status, self.detail = split_message(outcome.message) if outcome.message else ('', '')
        log.info('binding outcome: %s', outcome.state)

    async def has_network(self, env):
        """Can the binding service's name be looked up? No network gives an immediate failure; a stuck resolver is cut off."""
        host = urlsplit(env.portal_origin).hostname
        try:
            await asyncio.wait_for(asyncio.to_thread(socket.getaddrinfo, host, 443), NETWORK_CHECK_S)
            return True
        except Exception:
            return False

    async def bind_flow(self):
        env = environment.current()
        store = Store()
        binder = self.make_binder(env, store)
        self.bind_active, self.pairing_code = True, ''
        self.preview, self.preview_frames = None, 0
        try:
            record = store.load()
            if record.binding is not None or record.pending is not None:
                self.status, self.detail = '正在恢复绑定…', ''
                outcome = await asyncio.to_thread(binder.resume, self.stop.is_set)
                if outcome.state not in ('idle', 'rescan'):
                    self.show_outcome(outcome)
                    return
            if not await self.has_network(env):
                # A code scanned now would expire before MAP could be reached: ask for the network first.
                self.status, self.detail = '开发板没有联网', '请在「设置」里连上 WiFi，再点开始'
                return
            self.status, self.detail = '请把二维码对准镜头', '在 MAP 个人设置里生成'
            ticket = await asyncio.to_thread(self.scan_ticket, env)
            if ticket is None:
                return
            self.status, self.detail = '正在连接 MAP…', ''
            outcome = await asyncio.to_thread(binder.bind, ticket, self.show_pairing, self.stop.is_set)
            self.show_outcome(outcome)
        finally:
            self.bind_active, self.pairing_code, self.preview = False, '', None

    def measure_focus(self, frame):
        try:
            arr = image.image2cv(frame, ensure_bgr=False, copy=False)
            h, w = arr.shape[:2]
            middle = arr[h // 4: 3 * h // 4, w // 4: 3 * w // 4, 0]      # the QR code is held in the middle
            self.focus, self.focus_best = focus_ratio(sharpness(middle), self.focus_best)
        except Exception as exc:
            if not self.focus_failed:                       # once, not five times a second
                self.focus_failed = True
                log.warning('focus meter off: %s', type(exc).__name__)
            self.focus = 0.0

    def scan_ticket(self, env):
        """Look for a MAP binding QR code until one for THIS environment is found or the user stops. Returns the ticket."""
        cam = camera.Camera(*SCAN_SIZE)
        last_scan = last_preview = last_focus = 0.0
        complaint = ''
        tick = 0
        self.focus, self.focus_best = 0.0, 0.0
        try:
            while not self.stop.is_set():
                frame = cam.read(block=False)
                if frame is None:
                    time.sleep(.02)
                    continue
                now = time.monotonic()
                if now - last_focus >= FOCUS_EVERY_S:
                    last_focus = now
                    self.measure_focus(frame)
                if now - last_preview >= PREVIEW_EVERY_S:
                    last_preview = now
                    self.preview = self.scan_preview(frame)
                    self.preview_frames += 1
                if now - last_scan >= SCAN_EVERY_S:
                    last_scan = now
                    kind = SCAN_VARIANTS[tick % len(SCAN_VARIANTS)]
                    tick += 1
                    for code in scan_image(frame, kind).find_qrcodes():
                        try:
                            return parse_qr(code.payload(), env)
                        except BindingError as exc:
                            if str(exc) != complaint:
                                complaint = str(exc)
                                self.detail = complaint
                time.sleep(.01)
            return None
        finally:
            cam.close()


def ocr_pages(text, chars=40, lines_per_page=13):
    """Recognised text as screen pages: hard-wrapped at `chars` columns, `lines_per_page` lines per page.
    Blank lines are kept (they carry the document's layout)."""
    wrapped = []
    for para in text.split("\n"):
        para = para.rstrip()
        if not para:
            wrapped.append("")
            continue
        while len(para) > chars:
            wrapped.append(para[:chars])
            para = para[chars:]
        wrapped.append(para)
    return [wrapped[i:i + lines_per_page] for i in range(0, len(wrapped), lines_per_page)] or [[""]]


def raster_y(t, span, period):
    """Where the scan line is, 0..span, at time t: a triangle wave, one trip up and back down every `period` seconds."""
    phase = (t % period) / period
    return int((1 - abs(2 * phase - 1)) * span)


def unsharp(gray, sigma, amount):
    import cv2
    return cv2.addWeighted(gray, 1 + amount, cv2.GaussianBlur(gray, (0, 0), sigma), -amount, 0)


def scan_image(frame, kind):
    """The frame as the QR decoder should see it. Measured on the board with 24 synthetic blurred MAP codes: the raw frame
    decodes 11, a strong sharpen 14, an Otsu threshold 13 (and is four times faster than the sharpen), the official scan
    app's downscale to 320x240 only 5. Nothing decodes a blur beyond sigma 3.5: the lens focus is the real fix. Any
    problem in the preparation falls back to the raw frame."""
    if kind == 'raw':
        return frame
    try:
        import cv2
        gray = cv2.cvtColor(image.image2cv(frame, ensure_bgr=False, copy=False), cv2.COLOR_RGB2GRAY)
        if kind == 'sharp':
            gray = unsharp(gray, 3.0, 3.0)
        elif kind == 'otsu':
            gray = cv2.threshold(unsharp(gray, 2.0, 1.8), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
        else:
            return frame
        return image.cv2image(cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR), bgr=True, copy=True)
    except Exception:
        return frame


def sharpness(gray):
    """Variance of the Laplacian of a grayscale array: high when edges are crisp, near zero when blurred."""
    import cv2                  # loaded only when the scan page is used: it costs start-up time and memory
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def focus_ratio(score, best):
    """(ratio, new best): how close this frame is to the sharpest one seen, 0..1. The best decays a little so that a
    glare or a lucky frame cannot pin the bar low for the rest of the session."""
    best = max(score, best * 0.995)
    return (score / best if best > 0 else 0.0), best


def split_message(message):
    """One long Chinese sentence over the two lines of the screen: the first clause on the status line."""
    for mark in ('，', '。', '（'):
        head, sep, tail = message.partition(mark)
        if sep and head:
            return head, (tail if mark != '（' else sep + tail).strip('，。 ')
    return message, ''


if __name__ == '__main__':
    asyncio.run(Cam2App().main())
