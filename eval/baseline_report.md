# 药盒管家 v1 单帧评测基线（重算 · 修正标注后）

- 数据：`eval/data/bench_results.jsonl`，17 张药盒照片 × 3 次 = 51 条
- 标注：`eval/data/labels.jsonl`（**按该面实际可见内容**重标，2026-12-20）
- 采集：2026-12-20 真机 `/root/smoke`，`bench.py`
- 口径：**单帧**（不做跨帧 session 合并），`expected_name` 传该面可见的药名（背面为 None）

> **关于初版标注的更正**：初版 bench.py 把「每张照片都应有药名、背面应 NEED_BACK」当期望，算出药名 33/51、状态 33/51。那是标注错，不是系统错——背面物理上没有药名，系统答 `NEED_FRONT` 是对的。下面全部是**重标后**的数。

## 1. 字段准确率（重标后）

| 字段 | 命中 / 总数 | 准确率 |
| --- | ---: | ---: |
| 药品名（该面可见时） | 51 / 51 | 100.0% |
| 有效期 | 50 / 51 | 98.0% |
| 批号（None=不核对） | 45 / 51 | 88.2% |
| 判定状态 | 51 / 51 | 100.0% |

- 批号只看「有批号可核」的样本：12 / 18 = 66.7%

## 2. 分面（正面 / 背面）

| 面 | 条数 | 药名 | 有效期 | 批号 | 状态 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 正面 | 30 | 30/30 | 29/30 | 30/30 | 30/30 |
| 背面 | 21 | 21/21 | 21/21 | 15/21 | 21/21 |

> 背面「药名」按该面可见内容重标后是 21/21：背面物理上没有药名，期望就是 None，系统答 NEED_FRONT 是对的。真正的完整链路是跨帧证据合并（session，10 分钟 TTL）。

## 3. 判定状态分布

| 状态 | 正面 | 背面 |
| --- | ---: | ---: |
| EXPIRED_BLOCK | 0 | 3 |
| NEED_BACK | 24 | 0 |
| NEED_FRONT | 3 | 12 |
| OK_PASS | 3 | 3 |
| SUPPLEMENT_PASS | 0 | 3 |

## 4. 安全视角

- 过期样本（drug_4，3 次）：`EXPIRED_BLOCK` 3/3（100.0%）
- 判定状态与期望一致：51/51（100.0%）
- 应拦未拦 / 应放未放：0 条
- 效期读错：1 条（drug_12 iter2：2027-12，应为 2027-10；两次都是未来日期 → 判定仍是 OK_PASS，不影响放行/拦截）
- 批号错：6 条（drug_11 ×3 未读出；drug_15 ×3 读成 CT9026N600）

## 5. 逐张明细

| 照片 | 面 | 标注药名 | 3 次结果（state） | name | expiry | batch |
| --- | --- | --- | --- | ---: | ---: | ---: |
| drug_0.jpg | front | 硝苯地平缓释片 | NEED_BACK/NEED_BACK/NEED_BACK | 3/3 | 3/3 | 3/3 |
| drug_1.jpg | front | 消渴丸 | NEED_BACK/NEED_BACK/NEED_BACK | 3/3 | 3/3 | 3/3 |
| drug_10.jpg | back | 消渴丸 | OK_PASS/OK_PASS/OK_PASS | 3/3 | 3/3 | 3/3 |
| drug_11.jpg | back | — | NEED_FRONT/NEED_FRONT/NEED_FRONT | 3/3 | 3/3 | 0/3 |
| drug_12.jpg | front | 卡托普利片 | OK_PASS/OK_PASS/OK_PASS | 3/3 | 2/3 | 3/3 |
| drug_13.jpg | back | 深海鱼油胶囊 | SUPPLEMENT_PASS/SUPPLEMENT_PASS/SUPPLEMENT_PASS | 3/3 | 3/3 | 3/3 |
| drug_14.jpg | front | 深海鱼油胶囊 | NEED_BACK/NEED_BACK/NEED_BACK | 3/3 | 3/3 | 3/3 |
| drug_15.jpg | back | — | NEED_FRONT/NEED_FRONT/NEED_FRONT | 3/3 | 3/3 | 0/3 |
| drug_16.jpg | front | 氨糖软骨素钙片 | NEED_BACK/NEED_BACK/NEED_BACK | 3/3 | 3/3 | 3/3 |
| drug_2.jpg | back | — | NEED_FRONT/NEED_FRONT/NEED_FRONT | 3/3 | 3/3 | 3/3 |
| drug_3.jpg | front | 盐酸二甲双胍肠溶片 | NEED_BACK/NEED_BACK/NEED_BACK | 3/3 | 3/3 | 3/3 |
| drug_4.jpg | back | — | EXPIRED_BLOCK/EXPIRED_BLOCK/EXPIRED_BLOCK | 3/3 | 3/3 | 3/3 |
| drug_5.jpg | back | — | NEED_FRONT/NEED_FRONT/NEED_FRONT | 3/3 | 3/3 | 3/3 |
| drug_6.jpg | front | 阿司匹林肠溶片 | NEED_BACK/NEED_BACK/NEED_BACK | 3/3 | 3/3 | 3/3 |
| drug_7.jpg | front | 消渴丸 | NEED_BACK/NEED_BACK/NEED_BACK | 3/3 | 3/3 | 3/3 |
| drug_8.jpg | front | 硝苯地平缓释片 | NEED_BACK/NEED_BACK/NEED_BACK | 3/3 | 3/3 | 3/3 |
| drug_9.jpg | front | — | NEED_FRONT/NEED_FRONT/NEED_FRONT | 3/3 | 3/3 | 3/3 |

## 6. 已暴露的问题

1. **批号是唯一弱项**：drug_11（卡托普利背面）×3 未读出（弧面折痕）；drug_15（氨糖背面）×3 读成 CT9026N600（应为 GT9026N6002，钢印 G→C + 末位截断）。
2. **效期偶发误读**：drug_12 iter2 读成 2027-12（应为 2027-10），1/51；不影响判定（两次都未过期）。
3. 初版 bench 的标注口径有错（背面要求给药名 / NEED_BACK），已在本报告更正；提交材料请用重标后的数字，不要再用 64.7%。

## 7. 本轮完全没覆盖的场景（v2 评测集必须补）

- 错药（WRONG_DRUG）
- 重复服药（DEJA_VU）
- 非应服时段（OFF_TIME）
- 看不清（UNREADABLE）
- 跨帧证据合并后的完整链路（Qoder 会话记录：live 4 瓶 + replay 3 轮 = 7/7 端到端判定正确，但没有脚本化评测、没有进这张表）
- 成分 / 剂量字段
- 语音确认（TAKEN / PENDING_REVIEW）
- 计划外药品（`find_drug_name` 只认 PLAN 的 7 种药 → 其他药永远 NEED_FRONT）
