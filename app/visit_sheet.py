"""就诊用药记录（v2）：把本地台账汇成一页可给医生/药师看的 Markdown。

输入（都是 v1 已有的本地文件，不改格式）：
  /root/pill_guardian/dose_ledger.jsonl   {"date","slot","drug","time"}
  /root/pill_guardian/app_log.jsonl       {"time","slot","decision":{...}}

输出：一页 Markdown《就诊用药记录》，可打印/截图，也可给家属转阅。
纯 stdlib，不依赖 maix。
"""
import json
import time
from datetime import date, timedelta

try:  # 板端和仓库根目录两种 import 方式都兼容
    from pillcore import SLOTS, PLAN
except Exception:  # pragma: no cover - 测试时可显式传 slots
    SLOTS, PLAN = {}, {}

BLOCK_STATES = {"EXPIRED_BLOCK", "WRONG_DRUG", "DEJA_VU", "OFF_TIME"}
REVIEW_STATES = {"NEED_FRONT", "NEED_BACK", "UNREADABLE"}
PASS_STATES = {"OK_PASS", "SUPPLEMENT_PASS"}

STATE_CN = {
    "EXPIRED_BLOCK": "过期拦截",
    "WRONG_DRUG": "错药拦截",
    "DEJA_VU": "重复服药拦截",
    "OFF_TIME": "非应服时段",
    "NEED_FRONT": "请转正面",
    "NEED_BACK": "请转背面",
    "UNREADABLE": "看不清",
    "OK_PASS": "核对通过",
    "SUPPLEMENT_PASS": "保健品提示",
}


def load_jsonl(path):
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    return out


def _day(value):
    """从 'YYYY-MM-DD HH:MM:SS' / 'YYYY-MM-DD' / 'HH:MM:SS' 里取日期部分。"""
    s = str(value or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return ""


def _hm(value):
    s = str(value or "").strip()
    return s[11:16] if len(s) >= 16 and " " in s else s[:5]


def build_visit_sheet(ledger, logs, days=7, today=None, slots=None, plan=None):
    """生成一页就诊用药记录（Markdown 字符串）。

    ledger: load_jsonl(dose_ledger.jsonl)
    logs:   load_jsonl(app_log.jsonl)
    """
    slots = slots if slots is not None else SLOTS
    plan = plan if plan is not None else PLAN
    today_d = today or date.today()
    if isinstance(today_d, str):
        y, m, d = (int(x) for x in today_d.split("-")[:3])
        today_d = date(y, m, d)
    start = today_d - timedelta(days=max(days - 1, 0))
    start_s, end_s = start.isoformat(), today_d.isoformat()

    def in_window(day):
        return bool(day) and start_s <= day <= end_s

    led = [r for r in ledger if in_window(_day(r.get("date") or r.get("time")))]
    logw = [r for r in logs if in_window(_day(r.get("time")))]

    out = []
    out.append("# 就诊用药记录")
    out.append("")
    out.append(f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M')}")
    out.append(f"- 统计周期：{start_s} 至 {end_s}（{days} 天）")
    out.append("")

    # 一、当前用药清单（来自本地服药计划）
    out.append("## 一、当前用药清单（设备内服药计划）")
    out.append("")
    out.append("| 时段 | 药品 | 用法用量（计划） |")
    out.append("| --- | --- | --- |")
    seen = set()
    for sk, sv in (slots or {}).items():
        for drug in sv.get("drugs", []):
            if (sk, drug) in seen:
                continue
            seen.add((sk, drug))
            dose = (plan.get(drug, {}) or {}).get("dose", "")
            out.append(f"| {sv.get('label', sk)} | {drug} | {dose} |")
    if not seen:
        out.append("| — | （未配置计划） | — |")
    out.append("")

    # 二、服药确认（台账）
    out.append("## 二、已确认服药（语音听到「吃了」后记账）")
    out.append("")
    out.append("| 日期 | 时段 | 药品 | 时间 |")
    out.append("| --- | --- | --- | --- |")
    for r in sorted(led, key=lambda x: (x.get("date", ""), x.get("time", ""))):
        slot_label = (slots.get(r.get("slot"), {}) or {}).get("label", r.get("slot", ""))
        out.append(f"| {r.get('date', '')} | {slot_label} | {r.get('drug', '')} | {_hm(r.get('time'))} |")
    if not led:
        out.append("| — | — | （本周期没有已确认记录） | — |")
    out.append("")

    # 三、异常与拦截（来自 app_log）
    out.append("## 三、异常与拦截记录")
    out.append("")
    out.append("| 时间 | 判定 | 药品 | 说明 |")
    out.append("| --- | --- | --- | --- |")
    n_block = n_review = n_pass = 0
    for r in sorted(logw, key=lambda x: x.get("time", "")):
        d = r.get("decision") or {}
        st = d.get("state", "")
        if st in PASS_STATES:
            n_pass += 1
            continue
        if st in BLOCK_STATES:
            n_block += 1
        elif st in REVIEW_STATES:
            n_review += 1
        else:
            continue
        say = (d.get("say") or "").replace("|", "/").replace("\n", " ")[:80]
        out.append(f"| {r.get('time', '')} | {STATE_CN.get(st, st)} | {d.get('drug') or '—'} | {say} |")
    if not any((r.get('decision') or {}).get('state', '') not in PASS_STATES for r in logw):
        out.append("| — | — | — | （本周期没有拦截/复核记录） |")
    out.append("")

    # 四、统计
    out.append("## 四、本周期统计")
    out.append("")
    out.append(f"- 已确认服药：{len(led)} 次")
    out.append(f"- 核对通过（含保健品）：{n_pass} 次")
    out.append(f"- 拦截：{n_block} 次")
    out.append(f"- 要求复核：{n_review} 次")
    out.append("")

    out.append("---")
    out.append("说明：本表由设备本地日志自动汇总，仅供就诊时与医生/药师沟通参考，不构成医疗建议。"
               "「已确认」仅表示语音听到「吃了」并记账，不等于临床确认。")
    return "\n".join(out)
