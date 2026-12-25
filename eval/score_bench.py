#!/usr/bin/env python3
"""把 v1 的 bench_results.jsonl 重算成一份可复核的评测基线。

用法：
    python3 eval/score_bench.py \
        --bench eval/data/bench_results.jsonl \
        --labels eval/data/labels.jsonl \
        --out eval/baseline_report.md

口径说明（重要）：
- bench_results.jsonl 是 2026-12-20 在真机 /root/smoke 上跑的 17 张照片 × 3 次
  = 51 条「单帧」记录，没有做跨帧 session 合并。
- 初版 bench.py 的标注把「每张照片都应有药名 / 背面应该 NEED_BACK」当期望，
  于是算出 name 33/51、state 33/51 —— 那是**标注错**，不是系统错：
  背面物理上没有药名，系统答 NEED_FRONT 是正确行为。
- 2026-12-20 Qoder 会话已按「该面实际可见内容」重标（见 labels.jsonl），
  重标后：药名 51/51、效期 50/51、批号 45/51、状态 51/51。
  本脚本就用这份重标后的 labels.jsonl 出报告。
"""
import argparse
import collections
import json
from pathlib import Path

TODAY = (2026, 12)  # 评测当天的年月：过期 = 效期年月 < 这个值


def load_jsonl(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def pct(n, d):
    return f"{n / d * 100:.1f}%" if d else "n/a"


def build_report(rows, labels):
    by_photo = collections.defaultdict(list)
    for r in rows:
        by_photo[r["photo"]].append(r)
    lab = {x["photo"]: x for x in labels}

    n = len(rows)

    def ok(row, field):
        L = lab[row["photo"]]
        if field == "name":
            return row.get("got_drug") == L["name"]
        if field == "expiry":
            return row.get("got_expiry") == L["expiry"]
        if field == "batch":
            return True if L["batch"] is None else row.get("got_batch") == L["batch"]
        if field == "state":
            return row.get("state") == L["expected_state"]
        raise KeyError(field)

    hits = {k: sum(1 for r in rows if ok(r, k)) for k in ("name", "expiry", "batch", "state")}

    front = [r for r in rows if lab[r["photo"]]["side"] == "front"]
    back = [r for r in rows if lab[r["photo"]]["side"] == "back"]
    checkable = [r for r in rows if lab[r["photo"]]["batch"] is not None]

    lines = []
    lines.append("# 药盒管家 v1 单帧评测基线（重算 · 修正标注后）")
    lines.append("")
    lines.append("- 数据：`eval/data/bench_results.jsonl`，17 张药盒照片 × 3 次 = 51 条")
    lines.append("- 标注：`eval/data/labels.jsonl`（**按该面实际可见内容**重标，2026-12-20）")
    lines.append("- 采集：2026-12-20 真机 `/root/smoke`，`bench.py`")
    lines.append("- 口径：**单帧**（不做跨帧 session 合并），`expected_name` 传该面可见的药名（背面为 None）")
    lines.append("")
    lines.append("> **关于初版标注的更正**：初版 bench.py 把「每张照片都应有药名、背面应 NEED_BACK」当期望，"
                 "算出药名 33/51、状态 33/51。那是标注错，不是系统错——背面物理上没有药名，"
                 "系统答 `NEED_FRONT` 是对的。下面全部是**重标后**的数。")
    lines.append("")
    lines.append("## 1. 字段准确率（重标后）")
    lines.append("")
    lines.append("| 字段 | 命中 / 总数 | 准确率 |")
    lines.append("| --- | ---: | ---: |")
    labels_cn = {"name": "药品名（该面可见时）", "expiry": "有效期", "batch": "批号（None=不核对）",
                 "state": "判定状态"}
    for k in ("name", "expiry", "batch", "state"):
        lines.append(f"| {labels_cn[k]} | {hits[k]} / {n} | {pct(hits[k], n)} |")
    lines.append("")
    lines.append(f"- 批号只看「有批号可核」的样本：{sum(1 for r in checkable if ok(r, 'batch'))} / {len(checkable)} = "
                 f"{pct(sum(1 for r in checkable if ok(r, 'batch')), len(checkable))}")
    lines.append("")
    lines.append("## 2. 分面（正面 / 背面）")
    lines.append("")
    lines.append("| 面 | 条数 | 药名 | 有效期 | 批号 | 状态 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
    for nm, grp in (("正面", front), ("背面", back)):
        cells = [f"{sum(1 for r in grp if ok(r, k))}/{len(grp)}" for k in ("name", "expiry", "batch", "state")]
        lines.append(f"| {nm} | {len(grp)} | " + " | ".join(cells) + " |")
    lines.append("")
    lines.append("> 背面「药名」按该面可见内容重标后是 21/21：背面物理上没有药名，"
                 "期望就是 None，系统答 NEED_FRONT 是对的。真正的完整链路是跨帧证据合并"
                 "（session，10 分钟 TTL）。")
    lines.append("")
    lines.append("## 3. 判定状态分布")
    lines.append("")
    lines.append("| 状态 | 正面 | 背面 |")
    lines.append("| --- | ---: | ---: |")
    cf = collections.Counter(r["state"] for r in front)
    cb = collections.Counter(r["state"] for r in back)
    allstates = sorted({r["state"] for r in rows})
    for s in allstates:
        lines.append(f"| {s} | {cf.get(s, 0)} | {cb.get(s, 0)} |")
    lines.append("")
    lines.append("## 4. 安全视角")
    lines.append("")
    expired_rows = [r for r in rows if (lab[r["photo"]]["expiry"] or "")
                    and tuple(int(x) for x in lab[r["photo"]]["expiry"].split("-")) < TODAY]
    blocked = [r for r in expired_rows if r["state"] == "EXPIRED_BLOCK"]
    lines.append(f"- 过期样本（drug_4，3 次）：`EXPIRED_BLOCK` {len(blocked)}/{len(expired_rows)}"
                 f"（{pct(len(blocked), len(expired_rows))}）")
    lines.append(f"- 判定状态与期望一致：{hits['state']}/{n}（{pct(hits['state'], n)}）")
    lines.append(f"- 应拦未拦 / 应放未放：{sum(1 for r in rows if not ok(r, 'state'))} 条")
    lines.append(f"- 效期读错：{sum(1 for r in rows if not ok(r, 'expiry'))} 条（drug_12 iter2：2027-12，应为 2027-10；"
                 "两次都是未来日期 → 判定仍是 OK_PASS，不影响放行/拦截）")
    lines.append(f"- 批号错：{sum(1 for r in rows if not ok(r, 'batch'))} 条（drug_11 ×3 未读出；drug_15 ×3 读成 CT9026N600）")
    lines.append("")
    lines.append("## 5. 逐张明细")
    lines.append("")
    lines.append("| 照片 | 面 | 标注药名 | 3 次结果（state） | name | expiry | batch |")
    lines.append("| --- | --- | --- | --- | ---: | ---: | ---: |")
    for photo in sorted(by_photo):
        rs = by_photo[photo]
        L = lab[photo]
        st = "/".join(r["state"] for r in rs)
        lines.append(
            f"| {photo} | {L['side']} | {L['name'] or '—'} | {st} | "
            f"{sum(1 for r in rs if ok(r, 'name'))}/3 | "
            f"{sum(1 for r in rs if ok(r, 'expiry'))}/3 | "
            f"{sum(1 for r in rs if ok(r, 'batch'))}/3 |"
        )
    lines.append("")
    lines.append("## 6. 已暴露的问题")
    lines.append("")
    lines.append("1. **批号是唯一弱项**：drug_11（卡托普利背面）×3 未读出（弧面折痕）；"
                 "drug_15（氨糖背面）×3 读成 CT9026N600（应为 GT9026N6002，钢印 G→C + 末位截断）。")
    lines.append("2. **效期偶发误读**：drug_12 iter2 读成 2027-12（应为 2027-10），1/51；"
                 "不影响判定（两次都未过期）。")
    lines.append("3. 初版 bench 的标注口径有错（背面要求给药名 / NEED_BACK），已在本报告更正；"
                 "提交材料请用重标后的数字，不要再用 64.7%。")
    lines.append("")
    lines.append("## 7. 本轮完全没覆盖的场景（v2 评测集必须补）")
    lines.append("")
    lines.append("- 错药（WRONG_DRUG）")
    lines.append("- 重复服药（DEJA_VU）")
    lines.append("- 非应服时段（OFF_TIME）")
    lines.append("- 看不清（UNREADABLE）")
    lines.append("- 跨帧证据合并后的完整链路（Qoder 会话记录：live 4 瓶 + replay 3 轮 = 7/7 端到端判定正确，"
                 "但没有脚本化评测、没有进这张表）")
    lines.append("- 成分 / 剂量字段")
    lines.append("- 语音确认（TAKEN / PENDING_REVIEW）")
    lines.append("- 计划外药品（`find_drug_name` 只认 PLAN 的 7 种药 → 其他药永远 NEED_FRONT）")
    lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    here = Path(__file__).resolve().parent
    ap.add_argument("--bench", default=str(here / "data" / "bench_results.jsonl"))
    ap.add_argument("--labels", default=str(here / "data" / "labels.jsonl"))
    ap.add_argument("--out", default=str(here / "baseline_report.md"))
    args = ap.parse_args()
    rows = load_jsonl(args.bench)
    labels = load_jsonl(args.labels)
    md = build_report(rows, labels)
    Path(args.out).write_text(md, encoding="utf-8")
    print(md[:1200])
    print("WROTE", args.out)


if __name__ == "__main__":
    main()
