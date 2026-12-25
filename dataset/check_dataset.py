#!/usr/bin/env python3
"""30–50 样本评测集自检。

用法：
    python3 dataset/check_dataset.py --dir dataset
    python3 dataset/check_dataset.py --dir dataset --check-files

读 photo_labels.csv / scenario_labels.csv，打印：
  药品数、面覆盖、光照、同成分组、过期/近效期/保健品、10 类场景缺不缺
每项给 [OK] / [缺] / [WARN]，有 [缺] 时退出码 1。
"""
import argparse
import csv
import os
import sys
from collections import Counter, defaultdict
from datetime import date

PLAN = ["阿司匹林肠溶片", "硝苯地平缓释片", "盐酸二甲双胍肠溶片", "消渴丸",
        "卡托普利片", "深海鱼油胶囊", "氨糖软骨素钙片"]

SCENARIOS = ["correct", "wrong_drug", "expired", "repeat_dose", "off_time",
             "unreadable", "front_only", "cross_frame", "unplanned", "ingredient_dup"]

REQUIRED_COLS = ["photo", "drug", "name_visible", "spec", "batch", "expiry",
                 "production_date", "ingredients", "is_supplement", "face", "light",
                 "expected_state", "note"]

_SALT = ("盐酸", "马来酸", "氢溴酸", "硫酸", "磷酸", "醋酸", "酒石酸", "富马酸",
         "琥珀酸", "苯磺酸", "甲磺酸", "枸橼酸", "硝酸", "乳酸", "氯化")


def load_csv(path):
    if not os.path.exists(path):
        return [], []
    with open(path, encoding="utf-8-sig", newline="") as f:
        r = csv.DictReader(f)
        return list(r), list(r.fieldnames or [])


def parse_ym(v):
    v = (v or "").strip()
    if not v:
        return None
    parts = v.replace("/", "-").replace(".", "-").split("-")
    try:
        y, m = int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return None
    if not (2020 <= y <= 2040 and 1 <= m <= 12):
        return None
    return y, m


def norm_ing(s):
    s = (s or "").strip().lower().replace(" ", "")
    for p in _SALT:
        if s.startswith(p) and len(s) > len(p) + 1:
            s = s[len(p):]
            break
    if s in ("扑热息痛", "醋氨酚"):
        s = "对乙酰氨基酚"
    if s == "扑尔敏":
        s = "氯苯那敏"
    return s


def ingredient_pairs(rows):
    """{归一成分: {药名,...}}"""
    idx = defaultdict(set)
    for r in rows:
        drug = (r.get("drug") or "").strip()
        raw = (r.get("ingredients") or "").strip()
        if not drug or not raw:
            continue
        for part in raw.replace("；", ";").split(";"):
            name = part.split(":")[0].split("：")[0].strip()
            k = norm_ing(name)
            if k:
                idx[k].add(drug)
    return {k: v for k, v in idx.items() if len(v) >= 2}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--today", default=None, help="YYYY-MM-DD（默认今天）")
    ap.add_argument("--check-files", action="store_true", help="逐行检查照片文件是否存在")
    a = ap.parse_args()

    if a.today:
        y, m, d = (int(x) for x in a.today.split("-"))
        today = date(y, m, d)
    else:
        today = date.today()
    cur = (today.year, today.month)

    rows, cols = load_csv(os.path.join(a.dir, "photo_labels.csv"))
    srows, _ = load_csv(os.path.join(a.dir, "scenario_labels.csv"))

    problems = []

    print("== 标注文件 ==")
    if not rows:
        print("  [缺] photo_labels.csv 不存在或为空")
        return 1
    missing_cols = [c for c in REQUIRED_COLS if c not in cols]
    if missing_cols:
        print("  [缺] photo_labels.csv 缺列:", ", ".join(missing_cols))
        problems.append("cols")
    else:
        print("  [OK] photo_labels.csv 列齐全")

    # 去掉示例行（note 里写「示例行」的）
    real = [r for r in rows if "示例行" not in (r.get("note") or "")]
    skipped = len(rows) - len(real)
    if skipped:
        print(f"  [WARN] 跳过 {skipped} 条示例行（note 含「示例行」）")

    drugs = {r["drug"].strip() for r in real if (r.get("drug") or "").strip()}
    faces = defaultdict(set)
    for r in real:
        faces[r["drug"].strip()].add((r.get("face") or "").strip())
    lights = Counter((r.get("light") or "").strip() for r in real)
    name_vis = sum(1 for r in real if (r.get("name_visible") or "").strip() in ("1", "true", "yes", "是"))
    with_exp = [r for r in real if parse_ym(r.get("expiry"))]
    with_ing = [r for r in real if (r.get("ingredients") or "").strip()]

    print("\n== 规模 ==")
    print(f"  照片 {len(real)} 张 · 药品 {len(drugs)} 种")
    print("  面:", dict(Counter((r.get("face") or "").strip() for r in real)))
    print("  光照:", dict(lights))
    print(f"  name_visible=1 的行: {name_vis} · 带效期的行: {len(with_exp)} · 带成分的行: {len(with_ing)}")

    def check(cond, ok_msg, bad_msg, soft=False):
        tag = "[OK]" if cond else ("[WARN]" if soft else "[缺]")
        print(f"  {tag} {ok_msg if cond else bad_msg}")
        if not cond and not soft:
            problems.append(bad_msg)

    print("\n== 覆盖硬指标 ==")
    check(len(drugs) >= 30, f"药品数 {len(drugs)} ≥ 30", f"药品数 {len(drugs)} < 30（要 30–50 种不同药）")
    check(len(real) >= 90, f"照片 {len(real)} ≥ 90", f"照片 {len(real)} < 90（30 种 × 3 面）")

    no_front = [d for d in drugs if "front" not in faces[d]]
    no_back = [d for d in drugs if "back" not in faces[d]]
    no_ing = [d for d in drugs if "ingredients" not in faces[d] and "side" not in faces[d]]
    check(not no_front, "每种药都有 front", f"{len(no_front)} 种药缺 front：{no_front[:5]}")
    check(not no_back, "每种药都有 back", f"{len(no_back)} 种药缺 back：{no_back[:5]}")
    check(not no_ing, "每种药都有 ingredients/side", f"{len(no_ing)} 种药缺成份面：{no_ing[:5]}")

    check(len([k for k, v in lights.items() if k]) >= 2,
          f"光照 {len([k for k, v in lights.items() if k])} 种 ≥ 2", "光照 < 2 种（白天/室内灯/暗光）")

    plan_hit = [d for d in PLAN if d in drugs]
    check(len(plan_hit) == len(PLAN), f"计划内 7 种都在 ({len(plan_hit)}/7)",
          f"计划内药缺：{[d for d in PLAN if d not in drugs]}")
    unplanned = [d for d in drugs if d not in PLAN]
    check(len(unplanned) >= 10, f"计划外药 {len(unplanned)} ≥ 10", f"计划外药只有 {len(unplanned)} 种（要 ≥10）")

    pairs = ingredient_pairs(real)
    check(len(pairs) >= 2, f"同成分组 {len(pairs)} ≥ 2：{list(pairs)[:3]}",
          f"同成分组只有 {len(pairs)} 组（要 ≥2 组，例：感冒灵颗粒 + 对乙酰氨基酚片）")

    exp_drugs = {r["drug"] for r in real if parse_ym(r.get("expiry")) and parse_ym(r["expiry"]) < cur}
    check(len(exp_drugs) >= 2, f"过期药 {len(exp_drugs)} 盒 ≥ 2", f"过期药只有 {len(exp_drugs)} 盒（要 ≥2）")
    near = {r["drug"] for r in real
            if parse_ym(r.get("expiry")) and cur <= parse_ym(r["expiry"])
            and (parse_ym(r["expiry"])[0] - cur[0]) * 12 + parse_ym(r["expiry"])[1] - cur[1] <= 3}
    check(len(near) >= 1, f"近效期（90 天内）{len(near)} 盒 ≥ 1", "没有近效期（90 天内）的药")
    sup = {r["drug"] for r in real if (r.get("is_supplement") or "").strip() in ("1", "true", "yes")}
    check(len(sup) >= 1, f"保健品 {len(sup)} 盒 ≥ 1", "没有保健品")

    # 场景用例
    sc = Counter((r.get("scenario") or "").strip() for r in srows)
    miss_sc = [s for s in SCENARIOS if sc.get(s, 0) < 1]
    print("\n== 场景用例 ==")
    print("  ", {s: sc.get(s, 0) for s in SCENARIOS})
    check(not miss_sc, "10 类场景都有", f"缺场景：{miss_sc}")

    # 文件存在
    if a.check_files:
        missing = [r["photo"] for r in real if not os.path.exists(os.path.join(a.dir, r["photo"]))]
        print("\n== 文件 ==")
        check(not missing, f"{len(real)} 张照片文件都在", f"{len(missing)} 张照片找不到：{missing[:5]}")

    print("\n== 结论 ==")
    if problems:
        print(f"  还有 {len(problems)} 项没达标 → 见上面 [缺]")
        return 1
    print("  全 [OK]：这批评测集可以用了。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
