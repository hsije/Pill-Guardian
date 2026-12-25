"""Pill-guardian decision core. Pure stdlib logic, board-agnostic.

Priority: EXPIRED_BLOCK > WRONG_DRUG > NEED_FRONT/NEED_BACK > OK_PASS > UNREADABLE.
Expiry is extracted from OCR full text by regex (more reliable than VLM JSON
fields, which we observed misplacing dates into batch/production_date).
"""
import json
import re
import time
from datetime import date

PLAN = {
    "阿司匹林肠溶片": {"spec": "100mg", "times": "每晚1次", "dose": "每晚1次，饭后服"},
    "硝苯地平缓释片": {"spec": "20mg", "times": "早晚各1次", "dose": "每次口服20mg，早晚各一次"},
    "盐酸二甲双胍肠溶片": {"spec": "0.5g", "times": "早中晚各1次", "dose": "每日3次，随餐服，剂量按医嘱"},
    "消渴丸": {"spec": "每瓶装52.5g", "times": "早晚各1次", "dose": "早晚各一次，一次5-10丸"},
    "卡托普利片": {"spec": "25mg", "times": "遵医嘱", "dose": "遵医嘱"},
    "深海鱼油胶囊": {"spec": "274g", "times": "每日3次", "dose": "每日3次，每次1粒", "kind": "supplement"},
    "氨糖软骨素钙片": {"spec": "540片", "times": "按标签", "dose": "按标签", "kind": "supplement"},
}
KNOWN_NAMES = list(PLAN.keys())

# --- 时段服药计划（按用户医嘱 2026-12-20）-----------------------------
SLOTS = {
    "morning": {"label": "早上", "greet": "早上好", "hours": (5, 10),
                "drugs": ["硝苯地平缓释片", "盐酸二甲双胍肠溶片", "消渴丸", "深海鱼油胶囊"]},
    "noon": {"label": "中午", "greet": "中午好", "hours": (10, 15),
             "drugs": ["盐酸二甲双胍肠溶片", "深海鱼油胶囊"]},
    "evening": {"label": "晚上", "greet": "晚上好", "hours": (15, 24),
                "drugs": ["阿司匹林肠溶片", "硝苯地平缓释片", "盐酸二甲双胍肠溶片",
                          "消渴丸", "深海鱼油胶囊"]},
}
# 不锁时段的药：拿到了不拦，按标签/医嘱自行服用
FLEX_DRUGS = {"卡托普利片", "氨糖软骨素钙片"}
LEDGER = "/root/pill_guardian/dose_ledger.jsonl"
SESSION = "/root/pill_guardian/session.json"


def slot_for_hour(h):
    for k, v in SLOTS.items():
        if v["hours"][0] <= h < v["hours"][1]:
            return k
    return None


def pending_drugs(slot, taken):
    return [d for d in SLOTS[slot]["drugs"] if (slot, d) not in taken]


def load_taken(date_str, path=None):
    """{(slot, drug): "HH:MM"} taken on date_str."""
    out = {}
    try:
        with open(path or LEDGER, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("date") == date_str:
                    out[(r["slot"], r["drug"])] = (r.get("time") or "")[:5]
    except FileNotFoundError:
        pass
    return out


def mark_taken(slot, drug, path=None):
    with open(path or LEDGER, "a", encoding="utf-8") as f:
        f.write(json.dumps({"date": time.strftime("%Y-%m-%d"), "slot": slot,
                            "drug": drug, "time": time.strftime("%H:%M:%S")},
                           ensure_ascii=False) + "\n")


def schedule_check(name, slot, taken):
    """对已通过单瓶判定的药做时段复核。
    返回 (state, say) 表示应覆盖为拦截话术；返回 None 表示放行。"""
    if slot is None or name is None:
        return None
    drugs = SLOTS[slot]["drugs"]
    if name in drugs:
        t = taken.get((slot, name))
        if t:
            return ("DEJA_VU",
                    f"注意，{name}您{t}已经吃过了，同一顿不能重复吃，先把瓶子放回去。")
        return None
    if name in FLEX_DRUGS:
        return None
    where = "、".join(SLOTS[s]["label"] for s in SLOTS if name in SLOTS[s]["drugs"])
    if where:
        return ("OFF_TIME",
                f"这个先放一放，{name}是{where}吃的药，现在这个时间不用吃。")
    return None

DATE_RE = re.compile(r"(20\d{2})\s*[.\-/年]\s*(1[0-2]|0?[1-9])\s*(?:[.\-/月]\s*([12]\d|3[01]|0?[1-9]))?")
COMPACT_RE = re.compile(r"(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])")
YM_RE = re.compile(r"(20\d{2})[.\-/](0[1-9]|1[0-2])(?![0-9])")
BATCH_RE = re.compile(r"(?:批号|批次)[^\dA-Za-z]*([A-Za-z0-9]{6,})")
EXP_KW_RE = re.compile(r"有效期|失效期|失效日期|expiry|\bexp\b", re.I)
PROD_KW_RE = re.compile(r"生产日期|生产批号|批号|生产|production|batch|mfg|mfd", re.I)


def _date_allowed(text, pos):
    """行内日期前面最近的关键词是「生产日期 / 批号」→ 这个日期不是效期。

    否则 OCR 把「有效期至 2027.」读残时，会把生产日期 2025.1 当成效期 → 误报过期。
    """
    ls = text.rfind("\n", 0, pos) + 1
    le = text.find("\n", pos)
    line = text[ls: le if le != -1 else len(text)]
    pre = line[: pos - ls]
    exp = max((m.end() for m in EXP_KW_RE.finditer(pre)), default=-1)
    prod = max((m.end() for m in PROD_KW_RE.finditer(pre)), default=-1)
    if exp > prod:
        return True
    if prod > exp:
        return False
    return not PROD_KW_RE.search(line)


def extract_expiry(text):
    """Return (year, month) of the LAST plausible expiry-like date, or None.

    v2: 不再无条件取「最大日期」—— 同行「生产日期 / 批号」后面的日期不算效期。
    没有关键词的行仍按旧规则接受（兼容 OCR 没把关键词读出来的情况）。
    """
    text = text or ""
    found = []
    for m in COMPACT_RE.finditer(text):
        found.append(((int(m.group(1)), int(m.group(2))), m.start()))
    for m in YM_RE.finditer(text):
        found.append(((int(m.group(1)), int(m.group(2))), m.start()))
    for m in DATE_RE.finditer(text):
        found.append(((int(m.group(1)), int(m.group(2))), m.start()))
    found = [d for d, p in found if 2020 <= d[0] <= 2035 and _date_allowed(text, p)]
    return max(found) if found else None


def extract_batch(text):
    """批号至少要带一个数字：否则会把 STRUCT JSON 里的 production_date 当成批号。"""
    for m in BATCH_RE.finditer(text or ""):
        v = m.group(1)
        if re.search(r"\d", v):
            return v
    return None


def find_drug_name(text):
    text = text or ""
    for name in KNOWN_NAMES:
        core = name.replace("肠溶片", "").replace("缓释片", "").strip()
        if core in text or name in text:
            return name, core
    # partial front-label reads like 硝苯地平 / 地平缓释片 / 消渴九
    if "二甲双胍" in text:
        return "盐酸二甲双胍肠溶片", "二甲双胍"
    if "硝苯地平" in text or "地平缓释片" in text:
        return "硝苯地平缓释片", "硝苯地平"
    if "阿司匹林" in text:
        return "阿司匹林肠溶片", "阿司匹林"
    if "消渴" in text:
        return "消渴丸", "消渴"
    if "卡托普利" in text or "托普利" in text:
        return "卡托普利片", "卡托普利"
    if "鱼油" in text or "FISH OIL" in text.upper():
        return "深海鱼油胶囊", "鱼油"
    if "氨糖" in text or "GLUCOSAMINE" in text.upper():
        return "氨糖软骨素钙片", "氨糖"
    return None, None


def strip_struct_json(text):
    """把拼进 OCR 文本末尾的 VLM JSON 块（{...}）去掉，只留 OCR 原文。"""
    text = text or ""
    out = []
    i, n = 0, len(text)
    while i < n:
        if text[i] == "{":
            depth, j, ok = 0, i, False
            while j < n:
                if text[j] == "{":
                    depth += 1
                elif text[j] == "}":
                    depth -= 1
                    if depth == 0:
                        ok = True
                        break
                j += 1
            if ok:
                i = j + 1
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def decide(ocr_text, struct_text, expected_name=None, today=None):
    today = today or date.today()
    full = (ocr_text or "") + "\n" + (struct_text or "")
    name, _core = find_drug_name(full)
    # v2: 效期只信 OCR 原文 —— VLM 的日期字段会幻觉（实测 drug_12 把日期编成 2025.12.25）。
    # bench 风格（struct_text 单独传）用 ocr_text；app 风格（ocr_text 里拼了 JSON）先剥掉 JSON。
    expiry_src = ocr_text if struct_text else strip_struct_json(ocr_text)
    expiry = extract_expiry(expiry_src)
    batch = extract_batch(full)
    rec = {"drug": name, "expiry": f"{expiry[0]}-{expiry[1]:02d}" if expiry else None,
           "batch": batch, "expected": expected_name}
    # 1) expired beats everything (safety first)
    if expiry and (expiry[0], expiry[1]) < (today.year, today.month):
        rec.update(state="EXPIRED_BLOCK",
                   say=f"等一下，这瓶药有效期到{expiry[0]}年{expiry[1]}月，已经过期了，先别吃，我已经记录，建议联系家人确认。")
        return rec
    # 2) wrong drug vs plan
    if expected_name and name and name != expected_name:
        rec.update(state="WRONG_DRUG",
                   say=f"等一下，现在应服的是{expected_name}，这瓶是{name}。先别吃，我帮您重新核对。")
        return rec
    # 3) incomplete info -> ask for the other side
    if not name:
        rec.update(state="NEED_FRONT", say="我还看不清药名，请把瓶身有药名的一面转对镜头。")
        return rec
    if not expiry:
        rec.update(state="NEED_BACK", say=f"我认出是{name}了，请把瓶身背面转对镜头，我核对批号和有效期。")
        return rec
    # 4) complete + matches plan (or no plan given)
    plan = PLAN.get(name, {})
    if plan.get("kind") == "supplement":
        rec.update(state="SUPPLEMENT_PASS",
                   say=f"我认出这是{name}，它是保健食品，不是药品，不能代替药物治疗疾病。按标签{plan.get('dose','按标签')}服用即可，吃完跟我说一声。")
        return rec
    rec.update(state="OK_PASS",
               say=f"对了，是{name}，{plan.get('dose','按计划服用')}。您可以服用了，吃完跟我说一声。")
    return rec
