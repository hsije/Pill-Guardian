"""药盒管家 · 松果CAM2 独立应用。

首页即守护面板：当前时段应服清单、上轮判定结果。
按钮：播报=念本时段待服药；核对=持瓶单轮识别（相机→OCR/VLM→判定→克隆音播报→听“吃了”记账）；
连续=进入全屏扫描循环，再按退出。
相机与 map_omni_cam2 演示同一约定：CameraFeed 用完即停，再发云端请求。
"""
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from maix import app, display, image, touchscreen  # noqa: E402

from pillcore import (decide, find_drug_name, load_taken, mark_taken, pending_drugs,
                      schedule_check, slot_for_hour, SLOTS)  # noqa: E402

import cabinet  # noqa: E402  v2: 药箱体检 / 成分查重
import visit_sheet  # noqa: E402  v2: 就诊药历

STATE_DIR = Path("/root/pill_guardian")
REF_WAV = STATE_DIR / "ref_family.wav"
LOG = STATE_DIR / "app_log.jsonl"
CABINET = STATE_DIR / "cabinet.jsonl"
BUSY = "/maixapp/modelbest/run/busy"
FONT = "/maixapp/share/font/SourceHanSansCN-Regular.otf"
COL_BG = image.Color(16, 20, 28)
COL_CARD = image.Color(30, 36, 48)
COL_OK = image.Color(46, 160, 90)
COL_BLOCK = image.Color(196, 60, 50)
COL_WARN = image.Color(200, 150, 40)
COL_TEXT = image.Color(235, 238, 242)
COL_DIM = image.Color(140, 148, 160)
STATE_COLOR = {"OK_PASS": COL_OK, "SUPPLEMENT_PASS": COL_OK, "EXPIRED_BLOCK": COL_BLOCK,
               "WRONG_DRUG": COL_BLOCK, "DEJA_VU": COL_BLOCK, "OFF_TIME": COL_WARN,
               "NEED_BACK": COL_WARN, "NEED_FRONT": COL_WARN, "UNREADABLE": COL_DIM}

G = None  # guard core, created when MAP credentials are available


class Guard:
    """Camera/audio/model heavy lifting, lazy so the UI opens without them."""

    def __init__(self):
        from map_demos.config import credentials
        from map_demos.vision import describe_jpeg, OCR_MODEL, OCR_PROMPT
        from map_demos.speech import synthesize_wav
        self.cred = credentials()
        self.describe, self.ocr_model, self.ocr_prompt = describe_jpeg, OCR_MODEL, OCR_PROMPT
        self.synth = synthesize_wav

    def _stable(self, feed, on_tick, limit=10):
        import base64, hashlib
        prev, stable, t0, best = None, 0, time.time(), None
        while time.time() - t0 < limit:
            latest = feed.latest()
            if latest:
                h = hashlib.md5(base64.b64decode(latest)).hexdigest()
                stable, prev = (stable + 1, h) if h == prev else (0, h)
                best = latest
                if stable >= 5:
                    break
            if on_tick:
                on_tick("寻找稳定画面…")
            time.sleep(0.15)
        return base64.b64decode(best) if best else None

    @staticmethod
    def _luma(jpeg):
        path = "/tmp/pg_bright.jpg"
        with open(path, "wb") as f:
            f.write(jpeg)
        return image.load(path).get_statistics().l_mean()

    def capture(self, on_tick=None):
        from device.o5_vendor.camera_feed import CameraFeed
        from maix._maix.camera import AeMode
        feed = CameraFeed(width=1280, height=720, jpeg_quality=85, fps=5)
        try:
            assert feed.start(), "camera start failed"
            for left in range(3, 0, -1):  # 举稳倒计时
                if on_tick:
                    on_tick(f"请举稳药瓶 {left}")
                time.sleep(1)
            # 白天强光下白瓶会骗过 AE（过曝实测）→ 首选手动低增益；
            # 夜间 15000us/500 全黑（实测）→ 逐级提亮，最后回退 Auto
            stages = [("manual", 15000, 500), ("manual", 30000, 3000), ("auto", None, None)]
            jpeg = None
            for mode, us, g in stages:
                try:
                    if mode == "manual":
                        feed._cam.exp_mode(AeMode.Manual)
                        feed._cam.exposure(us)
                        feed._cam.gain(g)
                    else:
                        feed._cam.exp_mode(AeMode.Auto)
                    time.sleep(1.2)
                    jpeg = self._stable(feed, on_tick)
                except Exception:
                    continue
                if not jpeg:
                    continue
                lum = self._luma(jpeg)
                if 50 <= lum <= 235:
                    return jpeg
            assert jpeg, "no frame captured"
            return jpeg  # 全档都不理想时仍交识别链路，让判定提示举瓶
        finally:
            feed.stop()
            time.sleep(1.0)

    def read(self, jpeg):
        err = None
        ocr = ""
        try:
            ocr = self.describe(self.cred.api_key, jpeg, self.ocr_prompt,
                               signer=self.cred.signer, model=self.ocr_model) or ""
        except ValueError:
            pass  # 画面无文字时 MAP 返回空 content：当作无证据，由 UI 提示举近标签
        except Exception as e:
            err = e  # 网络/证书抖动：两次调用都失败才上报，避免误判为“看不清”
        struct = ""
        try:
            struct = self.describe(self.cred.api_key, jpeg, STRUCT_PROMPT,
                                   signer=self.cred.signer) or ""
        except Exception:
            pass  # MAP moderation may 400 supplement labels; OCR alone suffices
        if err is not None and not ocr and not struct:
            raise err
        return ocr + "\n" + struct

    def speak(self, text):
        from device.cam2_audio import DrainingSpeaker, PUT_BYTES, wav_pcm24
        wav = f"/tmp/pg_say_{int(time.time())}.wav"
        self.synth(self.cred.api_key, text, wav,
                   reference_wav=open(REF_WAV, "rb").read(), signer=self.cred.signer)
        pcm = wav_pcm24(wav)
        spk = DrainingSpeaker(output_rate=24000, volume=80)
        spk.start()
        try:
            for off in range(0, len(pcm), PUT_BYTES):
                spk.put(pcm[off:off + PUT_BYTES], 24000)
            return spk.drain(timeout=60)
        finally:
            spk.stop()

    def listen(self, seconds=8):
        from maix import audio, sensevoice
        try:
            app.set_sys_config_kv('npu', 'ai_isp', '0')
        except Exception:
            pass
        rec = audio.Recorder(sample_rate=16000, channel=1, block=False)
        rec.volume(70)
        pcm = b""
        t0 = time.time()
        while time.time() - t0 < seconds:
            chunk = rec.record(-1)
            if chunk:
                pcm += bytes(chunk)
            time.sleep(0.05)
        try:
            rec.stop()
        except Exception:
            pass
        asr = sensevoice.Sensevoice("/root/models/sensevoice-maixcam2/model.mud", stream=False)
        asr.start()
        try:
            t0 = time.time()
            while time.time() - t0 < 30 and not asr.is_ready(block=False):
                time.sleep(0.5)
            return asr.refer(audio_data=pcm) or ""
        finally:
            try:
                asr.stop()
            except Exception:
                pass


STRUCT_PROMPT = ("请从药瓶标签照片中提取信息，只输出一个JSON对象，不要解释：字段 "
                 "name(药品通用名), spec(规格), manufacturer(生产企业), approval(批准文号), "
                 "batch(产品批号), production_date(生产日期), expiry(有效期至), dosage(用法用量要点), "
                 "ingredients(标签【成份】一栏的有效成分数组，每项含 name 与 dose 两个字段；"
                 "只列有效成分、不含辅料；标签上没有【成份】一栏就填空数组[]，不要根据药名猜)。"
                 "看不清填\"看不清\"，不要猜测。")


def split_ocr_struct(text):
    """把 raw（OCR 全文 + VLM JSON）拆成 (OCR 文本, JSON 对象)；抠不到 JSON 就 (text, {})。"""
    text = text or ""
    i = text.find("{")
    while i != -1:
        depth = 0
        for j in range(i, len(text)):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[i:j + 1])
                    except Exception:
                        break
                    return text[:i], obj if isinstance(obj, dict) else {}
        i = text.find("{", i + 1)
    return text, {}


def _clean_ingredients(value):
    out = []
    if isinstance(value, list):
        for x in value:
            if isinstance(x, dict):
                n = str(x.get("name") or "").strip()
                if n and n not in ("看不清", "不清楚", "无", "未知"):
                    out.append({"name": n, "dose": str(x.get("dose") or "").strip()})
            elif isinstance(x, str) and x.strip():
                out.append({"name": x.strip(), "dose": ""})
    return out


def cabinet_record(d, raw):
    """一次判定 + 原始识别文本 → 一条药箱档案；没药名返回 None。

    VLM 给的 ingredients 必须能在 OCR 原文里找到（防模型套示例 / 幻觉），
    否则丢掉、改用 OCR 的【成份】段解析；都没有就留空（不猜）。
    """
    if not d.get("drug"):
        return None
    ocr_text, struct = split_ocr_struct(raw)
    ings = _clean_ingredients(struct.get("ingredients"))
    if ings:
        flat = re.sub(r"\s+", "", ocr_text)
        ings = [x for x in ings
                if x["name"] in ocr_text or cabinet.norm_ingredient(x["name"]) in flat.lower()]
    if not ings:
        ings = cabinet.extract_ingredients(ocr_text)
    return {"name": d["drug"], "expiry": d.get("expiry"), "batch": d.get("batch"),
            "ingredients": ings, "scanned_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "raw_text": (raw or "")[:2000]}


def save_cabinet_record(d, raw):
    """upsert 一条药箱档案并刷新当天体检报告；返回 (在册数, audit) 或 None。"""
    crec = cabinet_record(d, raw)
    if not crec:
        return None
    recs = cabinet.load_records(str(CABINET))
    cabinet.upsert_record(recs, crec)
    cabinet.save_records(str(CABINET), recs)
    a = cabinet.audit(recs, today=time.strftime("%Y-%m-%d"))
    (STATE_DIR / f"report_{time.strftime('%Y%m%d')}.md").write_text(
        cabinet.render_report(a), encoding="utf-8")
    return len(recs), a


def merged_evidence(key, new_text):
    """同一药名的跨帧证据合并（正面认名/背面核效期），TTL 600s。"""
    sess = {}
    try:
        sess = json.load(open(STATE_DIR / "session.json", encoding="utf-8"))
    except Exception:
        sess = {}
    now = time.time()
    sess = {k: v for k, v in sess.items() if v.get("ts", 0) > now - 600}
    key = key or "_none"
    old = sess.get(key, {}).get("text", "")
    sess[key] = {"ts": now, "text": (old + "\n" + new_text).strip()}
    with open(STATE_DIR / "session.json", "w", encoding="utf-8") as f:
        json.dump(sess, f, ensure_ascii=False)
    return sess[key]["text"]


class UI:
    def __init__(self):
        self.screen = display.Display()
        self.touch = touchscreen.TouchScreen()
        self.w, self.h = self.screen.width(), self.screen.height()
        image.load_font("zh", FONT, size=22)
        image.set_default_font("zh")
        self.pressed = False
        self.status = "就绪"
        self.last = None          # last decision dict
        self.busy_held = False
        self.count = 0            # frames skipped before touch sampling during long ops

    # ---------- layout ----------
    def buttons(self):
        bw, bh = (self.w - 80) // 3, 56
        x0, y0 = 20, self.h - 2 * bh - 44
        labels = ["播报", "核对", "体检", "连续扫描", "药历", "退出"]
        return [(x0 + (i % 3) * (bw + 20), y0 + (i // 3) * (bh + 12), bw, bh, labels[i])
                for i in range(6)]

    def draw(self):
        img = image.Image(self.w, self.h)
        img.draw_rect(0, 0, self.w, self.h, color=COL_BG, thickness=-1)
        now = time.localtime()
        slot = slot_for_hour(now.tm_hour)
        head = f"药盒管家 {time.strftime('%H:%M', now)} " + (SLOTS[slot]["label"] + "时段" if slot else "休息时段")
        img.draw_string(20, 12, head, color=COL_TEXT, scale=1.1)
        # left card: checklist
        x0, y0, cw = 16, 52, self.w // 2 - 24
        btn_top = self.h - 2 * 56 - 44
        ch = btn_top - 28 - y0
        img.draw_rect(x0, y0, cw, ch, color=COL_CARD, thickness=-1)
        img.draw_string(x0 + 12, y0 + 8, "本时段应服", color=COL_DIM)
        if slot:
            taken = load_taken(time.strftime("%Y-%m-%d"))
            rows = SLOTS[slot]["drugs"]
            for i, d in enumerate(rows):
                done = (slot, d) in taken
                yy = y0 + 40 + i * 30
                img.draw_string(x0 + 12, yy, "●" if done else "○",
                                color=COL_OK if done else COL_TEXT)
                img.draw_string(x0 + 40, yy, d, color=COL_DIM if done else COL_TEXT)
        else:
            img.draw_string(x0 + 12, y0 + 40, "现在是休息时间", color=COL_DIM)
        # right card: last verdict
        x1 = self.w // 2 + 8
        img.draw_rect(x1, y0, cw, ch, color=COL_CARD, thickness=-1)
        img.draw_string(x1 + 12, y0 + 8, "最近判定", color=COL_DIM)
        if self.last:
            d = self.last
            col = STATE_COLOR.get(d["state"], COL_TEXT)
            img.draw_string(x1 + 12, y0 + 40, d["state"], color=col, scale=1.2)
            if d.get("drug"):
                img.draw_string(x1 + 12, y0 + 74, f"药品: {d['drug']}", color=COL_TEXT)
            if d.get("expiry"):
                img.draw_string(x1 + 12, y0 + 100, f"效期: {d['expiry']}", color=COL_TEXT)
            if d.get("batch"):
                img.draw_string(x1 + 12, y0 + 126, f"批号: {d['batch']}", color=COL_TEXT)
        else:
            img.draw_string(x1 + 12, y0 + 40, "尚未核对", color=COL_DIM)
        # status line
        img.draw_string(20, btn_top - 24, self.status, color=COL_WARN, scale=1.0)
        # buttons
        for bx, by, bw, bh, label in self.buttons():
            img.draw_rect(bx, by, bw, bh, color=COL_CARD, thickness=-1)
            img.draw_rect(bx, by, bw, bh, color=COL_DIM, thickness=1)
            img.draw_string(bx + 14, by + 14, label, color=COL_TEXT, scale=1.2)
        self.screen.show(img)

    def poll(self, actions):
        """Rising-edge touch; returns action name or None. Long ops call with
        actions={} after sampling frames to stay responsive-ish."""
        x, y, pressed = self.touch.read()
        hit = None
        if pressed and not self.pressed:
            for bx, by, bw, bh, label in self.buttons():
                if bx <= x <= bx + bw and by <= y <= by + bh:
                    hit = actions.get(label)
        self.pressed = bool(pressed)
        return hit

    def tick(self, status=None):
        if status:
            self.status = status
        self.draw()


def hold_device(ui):
    open(BUSY, "w").write(str(os.getpid()))
    ui.busy_held = True


def release_device(ui):
    if ui.busy_held:
        try:
            os.remove(BUSY)
        except FileNotFoundError:
            pass
        ui.busy_held = False


def run_once(ui, continuous=False):
    """Single verification round; returns False to abort the continuous loop."""
    global G
    hold_device(ui)
    try:
        if G is None:
            try:
                G = Guard()
            except Exception as e:
                ui.tick(f"凭证不可用: {repr(e)[:60]}")
                time.sleep(2)
                return True
        slot = slot_for_hour(time.localtime().tm_hour)
        today = time.strftime("%Y-%m-%d")
        model_fails = 0
        while True:
            ui.tick("拍摄中…")
            try:
                jpeg = G.capture(on_tick=lambda s: ui.tick(s))
            except Exception as e:
                ui.tick(f"相机失败: {repr(e)[:60]}")
                time.sleep(2)
                return True
            open(STATE_DIR / "last.jpg", "wb").write(jpeg)
            ui.tick("识别中…")
            try:
                raw = G.read(jpeg)
            except Exception as e:
                model_fails += 1
                ui.tick(f"模型调用失败({model_fails}/2): {repr(e)[:50]}")
                time.sleep(1.5)
                if model_fails >= 2:
                    ui.tick("模型调用失败，请稍后再试")
                    time.sleep(1)
                    return True
                continue
            key = find_drug_name(raw)[0]
            d = decide(merged_evidence(key, raw), "", expected_name=None)
            if d["state"] in ("OK_PASS", "SUPPLEMENT_PASS"):
                chk = schedule_check(d["drug"], slot, load_taken(today))
                if chk:
                    d["state"], d["say"] = chk
            ui.last = d
            rec = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "slot": slot,
                   "jpeg_bytes": len(jpeg), "decision": d}
            # v2: 每次核对也记入药箱档案（有药名才记）
            try:
                if save_cabinet_record(d, raw):
                    rec["cabinet"] = True
            except Exception as e:
                rec["cabinet_fail"] = repr(e)[:80]
            ui.tick(f"{d['state']} 播报中…")
            with open(BUSY, "w") as f:
                f.write(str(os.getpid()))  # keep OTA away while speaking
            try:
                G.speak(d["say"])
            except Exception as e:
                rec["speak_fail"] = repr(e)[:80]
            if d["state"] in ("OK_PASS", "SUPPLEMENT_PASS"):
                ui.tick("如已服下请说「吃了」…")
                try:
                    heard = G.listen(8)
                except Exception as e:
                    heard = ""
                    rec["asr_fail"] = repr(e)[:80]
                confirmed = "吃" in heard
                rec["confirm"] = {"heard": heard, "state": "TAKEN" if confirmed else "PENDING_REVIEW"}
                if confirmed and slot:
                    mark_taken(slot, d["drug"])
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if not continuous:
                return True
            # continuous: keep looping while a round is productive; screen tap exits
            for _ in range(30):  # ~3s gap, sample touch at frame rate
                ui.draw()
                if ui.poll({"播报": 0, "核对": 0, "连续扫描": "EXIT", "退出": "EXIT"}):
                    return False
                time.sleep(0.1)
    finally:
        release_device(ui)


def do_announce(ui):
    global G
    if G is None:
        try:
            G = Guard()
        except Exception as e:
            ui.tick(f"凭证不可用: {repr(e)[:60]}")
            return
    slot = slot_for_hour(time.localtime().tm_hour)
    if not slot:
        ui.tick("当前为休息时段")
        return
    pend = pending_drugs(slot, load_taken(time.strftime("%Y-%m-%d")))
    info = SLOTS[slot]
    say = (f"{info['greet']}，该吃{info['label']}的药了：{'、'.join(pend)}。拿起来对准镜头，我帮您核对。"
           if pend else f"今天{info['label']}的药都吃完了，很好，休息一下吧。")
    hold_device(ui)
    ui.tick("播报中…")
    try:
        G.speak(say)
    except Exception as e:
        ui.tick(f"播报失败: {repr(e)[:60]}")
    finally:
        release_device(ui)


def run_cabinet(ui):
    """v2 药箱体检（按一次 = 扫一盒）：识别 → 入药箱档案 → 刷新体检报告。"""
    global G
    hold_device(ui)
    try:
        if G is None:
            try:
                G = Guard()
            except Exception as e:
                ui.tick(f"凭证不可用: {repr(e)[:60]}")
                time.sleep(2)
                return
        ui.tick("体检：请把药盒对准镜头…")
        try:
            jpeg = G.capture(on_tick=lambda s: ui.tick(s))
        except Exception as e:
            ui.tick(f"相机失败: {repr(e)[:60]}")
            time.sleep(2)
            return
        open(STATE_DIR / "last.jpg", "wb").write(jpeg)
        ui.tick("识别中…")
        try:
            raw = G.read(jpeg)
        except Exception as e:
            ui.tick(f"模型调用失败: {repr(e)[:50]}")
            time.sleep(1)
            return
        key = find_drug_name(raw)[0]
        d = decide(merged_evidence(key, raw), "", expected_name=None)
        ui.last = d
        try:
            got = save_cabinet_record(d, raw)
        except Exception as e:
            ui.tick(f"写药箱失败: {repr(e)[:60]}")
            return
        if got:
            n, a = got
            ui.tick(f"在册{n} 过期{len(a['expired'])} 近效期{len(a['near_expiry'])} "
                    f"重复{len(a['overlaps'])} 缺效期{len(a['missing_expiry'])}")
        else:
            ui.tick(f"{d['state']} · 没认出药名，未入药箱")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "mode": "cabinet",
                                "jpeg_bytes": len(jpeg), "decision": d},
                               ensure_ascii=False) + "\n")
    finally:
        release_device(ui)


def do_visit_sheet(ui):
    """v2 药历：把本地台账 + 判定日志汇成一页《就诊用药记录》。"""
    md = visit_sheet.build_visit_sheet(
        visit_sheet.load_jsonl(str(STATE_DIR / "dose_ledger.jsonl")),
        visit_sheet.load_jsonl(str(LOG)),
        days=7, today=time.strftime("%Y-%m-%d"))
    p = STATE_DIR / f"visit_{time.strftime('%Y%m%d')}.md"
    p.write_text(md, encoding="utf-8")
    ui.tick(f"药历已生成 {p.name}")


def main():
    STATE_DIR.mkdir(exist_ok=True)
    ui = UI()
    ui.draw()
    actions = {"播报": lambda: do_announce(ui), "核对": lambda: run_once(ui),
               "体检": lambda: run_cabinet(ui),
               "连续扫描": lambda: run_once(ui, continuous=True),
               "药历": lambda: do_visit_sheet(ui), "退出": lambda: None}
    while not app.need_exit():
        ui.draw()
        hit = ui.poll(actions)
        if hit is None:
            time.sleep(0.08)
            continue
        if hit is actions["退出"]:
            break
        try:
            hit()
        except Exception as e:
            ui.tick(f"异常: {repr(e)[:80]}")
    ui.status = "已退出"
    ui.draw()


if __name__ == "__main__":
    main()
