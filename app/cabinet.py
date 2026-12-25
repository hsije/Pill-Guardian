"""家庭药箱体检（v2）：药箱档案、成分解析、成分查重、效期分级、体检报告。

纯 stdlib，板端和电脑都能跑；不 import maix，方便离线评测和单元测试。

一条「药箱档案」记录（dict）：

    {
      "name": "感冒灵颗粒",              # 药品通用名（必填）
      "spec": "10g*9袋",                 # 规格，可缺省
      "expiry": "2028-03",               # YYYY-MM / YYYY-MM-DD，读不到就是 None
      "batch": "F33070",                 # 批号，可缺省
      "ingredients": [                   # 有效成分（不是辅料）
          {"name": "对乙酰氨基酚", "dose": "200mg"},
          {"name": "马来酸氯苯那敏", "dose": "2mg"}
      ],
      "scanned_at": "2026-12-25T20:00:00",
      "raw_text": "OCR 原文（证据链，可选）"
    }

核心原则：宁可不报，不能错报。成分读不出来时报告写「信息不全」，
不猜成分、不猜剂量；重复成分只做「同一成分出现在多种药里」的事实提示，
不下诊断、不给用药结论。
"""
import json
import re
import unicodedata
from datetime import date

# ---------------------------------------------------------------------------
# 成分解析
# ---------------------------------------------------------------------------

# 【成份】/【成分】/【主要成份】/【主要成分】——OCR 常把「份」识别成「分」
_SECTION_RE = re.compile(r"[【\[［]\s*(?:主要)?成\s*[份分]\s*[】\]］]")
_SECTION_COLON_RE = re.compile(r"(?:^|\n)\s*(?:主要)?成\s*[份分]\s*[:：]")

# 出现这些词就说明有效成分段结束，后面不是我们要的
_CUT_RE = re.compile(
    r"(?=【|\[|［|化学名称|分子式|分子量|性状|适应症|功能主治|用法用量|不良反应|禁忌|注意事项|辅料)"
)

_AMOUNT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:mg|毫克|微克|μg|ug|mcg|g|克|kg|千克|IU|iu|单位|万单位|ml|mL|毫升|%|％)",
    re.I,
)

# 出现在成分前的套话
_LEAD_RE = re.compile(
    r"^(?:本品|该品|其|主要|活性)?(?:为|是)?(?:复方制剂|复方)?[，,]?"
    r"(?:(?:其)?(?:组份|组分|成份|成分)为?)?[：:]?"
)
_PER_UNIT_RE = re.compile(
    r"^(?:每(?:\d+(?:\.\d+)?\s*)?(?:片|粒|袋|支|瓶|丸|毫升|ml|克|g|毫克|mg|日|次)?\s*)?"
    r"(?:含|中|含有)?\s*(?:主要)?(?:成[份分])?(?:为)?[：:]?"
)

_STOP_WORDS = {
    "复方制剂", "本品", "辅料", "其他", "其它", "适量", "详见说明书",
    "化学名称", "分子式", "分子量", "性状", "适应症", "用法用量",
    "功能主治", "不良反应", "禁忌", "注意事项", "贮藏", "包装",
}

# 同一种成分的常见写法（只收确定等价的）
_ALIASES = {
    "扑热息痛": "对乙酰氨基酚",
    "醋氨酚": "对乙酰氨基酚",
    "扑尔敏": "氯苯那敏",
    "消炎痛": "吲哚美辛",
    "乙酰水杨酸": "阿司匹林",
    "维生素c": "维生素c",
}

# 盐/酯前缀不改变「有效成分」，归一后用于查重
_SALT_PREFIXES = (
    "盐酸", "马来酸", "氢溴酸", "硫酸", "磷酸", "醋酸", "酒石酸", "富马酸",
    "琥珀酸", "苯磺酸", "甲磺酸", "枸橼酸", "硝酸", "乳酸", "氯化", "双氯芬酸",
)


def _strip_parens(s):
    s = unicodedata.normalize("NFKC", s or "")
    s = s.replace("（", "(").replace("）", ")")
    s = re.sub(r"\([^()]*\)", "", s)
    return s


def norm_ingredient(name):
    """把成分名归一到可比较的 key。

    - 去空格、全角转半角、去括号注释
    - 去盐/酯前缀（盐酸二甲双胍 → 二甲双胍，马来酸氯苯那敏 → 氯苯那敏）
    - 常见别名归一（扑热息痛 → 对乙酰氨基酚）
    """
    s = _strip_parens(name)
    s = re.sub(r"\s+", "", s)
    s = s.strip("，,。.;；:：、")
    for p in _SALT_PREFIXES:
        if s.startswith(p) and len(s) - len(p) >= 2:
            s = s[len(p):]
            break
    s = _ALIASES.get(s, s)
    # 「对乙酰氨基酚片」这类把剂型当成分名的 OCR 噪声，去掉剂型后缀
    for suffix in ("片", "胶囊", "颗粒", "口服液", "注射液", "滴丸"):
        if s.endswith(suffix) and len(s) > len(suffix) + 1:
            s = s[: -len(suffix)]
            break
    return s.lower()


def _clean_piece(piece):
    """把「每袋含对乙酰氨基酚200毫克」这类片段洗成成分名。"""
    s = _strip_parens(piece).strip()
    if not s:
        return ""
    if "辅料" in s or "其他成" in s or "其它成" in s:
        return ""
    s = re.sub(r"^[\s\d.、,，;；①②③④⑤⑥⑦⑧⑨⑩()（）-]+", "", s)
    for _ in range(2):  # 「本品为复方制剂，每袋含…」这类套话可能叠两层
        s = _LEAD_RE.sub("", s).strip("，,：: ")
        s = _PER_UNIT_RE.sub("", s).strip("，,：: ")
    s = _AMOUNT_RE.sub("", s)
    s = s.replace("含", "").strip("，,。.;；:：、 ")
    s = s.replace("等", "").strip() if s.endswith("等") else s
    if not s or s in _STOP_WORDS:
        return ""
    if len(s) < 2 or len(s) > 24:
        return ""
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", s):
        return ""
    # 明显不是成分名的句子碎片
    if any(k in s for k in ("本品", "复方制剂", "详见", "说明书", "口服", "一次", "一日", "每日")):
        return ""
    return s


def _find_section(text):
    """返回【成份】段的正文；没有就返回 None。"""
    if not text:
        return None
    m = _SECTION_RE.search(text) or _SECTION_COLON_RE.search(text)
    if not m:
        return None
    seg = text[m.end():]
    cut = _CUT_RE.search(seg)
    if cut:
        seg = seg[: cut.start()]
    return seg


def extract_ingredients(text):
    """从 OCR/VLM 全文里抽有效成分列表。

    返回 [{"name": "对乙酰氨基酚", "dose": "200mg"}, ...]（保持原文写法）。
    读不到就返回 []（调用方应标「成分未知」，不要猜）。
    """
    seg = _find_section(text or "")
    if not seg:
        return []
    seg = seg.replace("\r", "\n")
    pieces = re.split(r"[，,、；;。\n]+", seg)
    out = []
    seen = set()
    for p in pieces:
        p = p.strip()
        if not p:
            continue
        if "辅料" in p or "其他成" in p or "其它成" in p:
            break  # 辅料段之后都不是有效成分
        name = _clean_piece(p)
        if not name:
            continue
        key = norm_ingredient(name)
        if key in seen:
            continue
        seen.add(key)
        dose = ""
        dm = _AMOUNT_RE.search(p)
        if dm:
            dose = dm.group(0).replace(" ", "")
        out.append({"name": name, "dose": dose})
    return out


# ---------------------------------------------------------------------------
# 效期
# ---------------------------------------------------------------------------

_EXPIRY_RE = re.compile(r"(20\d{2})\s*[.\-/年]\s*(1[0-2]|0?[1-9])(?!\d)")
_EXPIRY_COMPACT_RE = re.compile(r"(20\d{2})(0[1-9]|1[0-2])(?:\d{2})?\b")


def parse_expiry(value):
    """'2028-03' / '2028/3' / '2028年3月' / '202803' → (2028, 3)；读不出 → None。"""
    if not value:
        return None
    if isinstance(value, (tuple, list)) and len(value) >= 2:
        try:
            return int(value[0]), int(value[1])
        except (TypeError, ValueError):
            return None
    s = str(value)
    m = _EXPIRY_RE.search(s) or _EXPIRY_COMPACT_RE.search(s)
    if not m:
        return None
    y, mo = int(m.group(1)), int(m.group(2))
    if not (2020 <= y <= 2040 and 1 <= mo <= 12):
        return None
    return y, mo


def _months_between(a, b):
    """a 到 b 相差的月数（b 晚于 a 为正）。"""
    return (b[0] - a[0]) * 12 + (b[1] - a[1])


# ---------------------------------------------------------------------------
# 查重 / 体检
# ---------------------------------------------------------------------------

def find_overlaps(records):
    """同一种有效成分出现在 >=2 种药里 → 返回重复成分组。

    只看「不同药名」之间；同一盒药扫描两次不会报。
    """
    index = {}
    for r in records or []:
        name = (r.get("name") or "").strip()
        if not name:
            continue
        seen_in_this = set()
        for ing in r.get("ingredients") or []:
            iname = ing.get("name") if isinstance(ing, dict) else str(ing)
            key = norm_ingredient(iname)
            if not key or key in seen_in_this:
                continue
            seen_in_this.add(key)
            slot = index.setdefault(key, {"display": iname, "drugs": {}})
            slot["drugs"].setdefault(name, []).append(
                {"dose": ing.get("dose", "") if isinstance(ing, dict) else ""}
            )
    groups = []
    for key, v in index.items():
        if len(v["drugs"]) >= 2:
            groups.append({
                "ingredient": key,
                "display": v["display"],
                "drugs": [
                    {"name": n, "dose": " / ".join(sorted({d["dose"] for d in ds if d["dose"]}))}
                    for n, ds in v["drugs"].items()
                ],
            })
    groups.sort(key=lambda g: (-len(g["drugs"]), g["ingredient"]))
    return groups


def audit(records, today=None, near_days=90):
    """家庭药箱体检：过期 / 近效期 / 信息不全 / 成分重复。

    today 可以是 date 或 'YYYY-MM-DD'。返回的 dict 可直接 json 序列化。
    """
    if today is None:
        today = date.today()
    elif isinstance(today, str):
        y, m, d = (int(x) for x in today.split("-")[:3])
        today = date(y, m, d)
    cur = (today.year, today.month)

    expired, near, missing, no_ing = [], [], [], []
    for r in records or []:
        name = (r.get("name") or "（未命名）").strip()
        if not r.get("ingredients"):
            no_ing.append(name)          # 先记，别让下面的 continue 跳过它
        e = parse_expiry(r.get("expiry"))
        if not e:
            missing.append({"name": name, "expiry": r.get("expiry")})
            continue
        if e < cur:
            expired.append({"name": name, "expiry": f"{e[0]}-{e[1]:02d}"})
        else:
            gap = _months_between(cur, e)
            if gap * 30 <= near_days:
                near.append({"name": name, "expiry": f"{e[0]}-{e[1]:02d}",
                             "months_left": gap})

    overlaps = find_overlaps(records)
    return {
        "date": today.isoformat(),
        "count": len(records or []),
        "expired": expired,
        "near_expiry": near,
        "missing_expiry": missing,
        "no_ingredients": no_ing,
        "overlaps": overlaps,
        "has_risk": bool(expired or overlaps),
    }


def render_report(audit_result):
    """把 audit() 的结果渲染成一页 Markdown《家庭药箱体检报告》。"""
    a = audit_result
    lines = []
    lines.append("# 家庭药箱体检报告")
    lines.append("")
    lines.append(f"- 体检日期：{a.get('date', '')}")
    lines.append(f"- 在册药品：{a.get('count', 0)} 种")
    lines.append("")
    lines.append("## 结论")
    lines.append("")
    lines.append(f"- 过期：{len(a.get('expired', []))} 种")
    lines.append(f"- 近效期：{len(a.get('near_expiry', []))} 种")
    lines.append(f"- 成分重复：{len(a.get('overlaps', []))} 组")
    lines.append(f"- 未读到效期：{len(a.get('missing_expiry', []))} 种")
    lines.append(f"- 未读到成分：{len(a.get('no_ingredients', []))} 种")
    lines.append("")

    if a.get("expired"):
        lines.append("## 过期（不要再服用）")
        lines.append("")
        lines.append("| 药品 | 有效期至 |")
        lines.append("| --- | --- |")
        for x in a["expired"]:
            lines.append(f"| {x['name']} | {x['expiry']} |")
        lines.append("")

    if a.get("near_expiry"):
        lines.append("## 近效期（90 天内到期）")
        lines.append("")
        lines.append("| 药品 | 有效期至 |")
        lines.append("| --- | --- |")
        for x in a["near_expiry"]:
            lines.append(f"| {x['name']} | {x['expiry']} |")
        lines.append("")

    if a.get("overlaps"):
        lines.append("## 成分重复（同一种成分出现在多种药里）")
        lines.append("")
        for g in a["overlaps"]:
            lines.append(f"### {g['display']}（{g['ingredient']}）")
            lines.append("")
            for d in g["drugs"]:
                dose = f"，{d['dose']}" if d.get("dose") else ""
                lines.append(f"- {d['name']}{dose}")
            lines.append("")
        lines.append("> 同一成分在多种药里重复出现，同时服用可能叠加。"
                     "请把本报告带给医生或药师确认，不要自行加减药。")
        lines.append("")

    if a.get("missing_expiry"):
        lines.append("## 未读到效期（请把背面有效期再拍一次）")
        lines.append("")
        for x in a["missing_expiry"]:
            lines.append(f"- {x['name']}")
        lines.append("")

    if a.get("no_ingredients"):
        lines.append("## 未读到成分（请拍【成份】一栏，或拍说明书）")
        lines.append("")
        for n in a["no_ingredients"]:
            lines.append(f"- {n}")
        lines.append("")

    lines.append("---")
    lines.append("本报告由设备对药盒标签的识别结果自动汇总，仅供家庭核对和就诊沟通参考，"
                 "不构成医疗建议。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 药箱档案读写（JSONL，一次一行，可追加）
# ---------------------------------------------------------------------------

def load_records(path):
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


def save_records(path, records):
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def upsert_record(records, rec):
    """按通用名合并：同名的后一次扫描补全字段（效期/成分以非空为准）。"""
    name = (rec.get("name") or "").strip()
    for r in records:
        if (r.get("name") or "").strip() == name and name:
            for k, v in rec.items():
                if v not in (None, "", []):
                    r[k] = v
            return records
    records.append(rec)
    return records
