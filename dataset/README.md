# 30–50 样本评测集 · 采集清单

目标：把「药盒管家 v2」的评测从 17 张照片扩到 **30–50 种药、150+ 张照片 + 10 类场景用例**。
数据放这个目录（`dataset/photos/`），标好两份 CSV，跑 `check_dataset.py` 看还缺什么。

## 1. 要多少

| 项 | 最少 | 建议 |
|---|---:|---:|
| **不同药品**（药盒） | 30 种 | 40–50 种 |
| 每种药的「面」 | 正面 / 背面 / 成份面 各 1 张 | 同面再补 1 张不同角度 |
| 光照 | 至少 2 种（白天 + 室内灯） | 3 种（加暗光） |
| 照片总数 | 90 张 | 150–250 张 |
| 场景用例 | 10 类 × 1 | 10 类 × 2–3 |
| 预估工作量 | 拍 1–1.5 小时 + 标注 1 小时 + 跑评测 20 分钟 | |

> 关键：**不同的药**才算不同样本。同一盒药拍 3 次 = 3 张照片、**不是** 3 个样本。
> 之前 51 条 baseline 是 17 张照片 × 3 轮（同一批照片重复跑），这次要的是**独立药盒**。

## 2. 30–50 种药怎么挑（硬性覆盖，缺一项都算没采齐）

| 类别 | 数量 | 例子 |
|---|---:|---|
| **计划内 7 种** | 7 | 阿司匹林肠溶片、硝苯地平缓释片、盐酸二甲双胍肠溶片、消渴丸、卡托普利片、深海鱼油胶囊、氨糖软骨素钙片 |
| **计划外常用药** | ≥10 | 感冒药、退烧止痛、胃药、维生素……不在 PLAN 里的 |
| **同成分 ≥2 组** | ≥2 组 | 例：**感冒灵颗粒 + 对乙酰氨基酚片**（都含对乙酰氨基酚）；找「不同名同成分」 |
| **过期** | ≥2 盒 | 家里过期药，或药店便宜药（别用真过期的处方药） |
| **近效期（90 天内）** | ≥1 盒 | |
| **保健品** | ≥1 盒 | |
| **难例** | ≥2 | 反光 / 小字 / 异形瓶 / 暗光 |

去哪找：家里药箱 → 亲戚朋友 → 药店（拍展示盒，问一声）→ 社区卫生服务中心宣传角。
拍之前把姓名/电话/处方号挡住或裁掉。

## 3. 每张照片怎么拍

- 药盒放稳、**占画面 60% 以上**、字对焦；手别挡字；别用压缩过度的图。
- **正面**：通用名 + 规格（name_visible=1）
- **背面**：批号 + 生产日期 + **有效期至**（三个尽量在同一画面）
- **成份面**：【成份】/【成分】一栏；药盒没有 → 拍说明书那一页
- 光照：`day` 白天窗边 / `indoor` 室内灯 / `dark` 暗光（关灯开一盏小灯）
- 距离：字高 ≥ 画面 1/40；读不清就靠近 / 换角度重拍
- 命名：`{药品通用名}_{front|back|ingredients}_{day|indoor|dark}_{01}.jpg` → `dataset/photos/`
  - 例：`感冒灵颗粒_front_day_01.jpg`
- 文件大小尽量原图（不要微信压缩后转存）。

## 4. 每张照片标什么 → `photo_labels.csv`

| 列 | 说明 |
|---|---|
| `photo` | 相对路径，如 `photos/感冒灵颗粒_front_day_01.jpg` |
| `drug` | 药品通用名（全名，如「盐酸二甲双胍肠溶片」） |
| `name_visible` | 这面能不能看到药名：1 / 0（背面一般 0） |
| `spec` | 规格（如 `20mg×30片`），没有就空 |
| `batch` | 批号，没有就空 |
| `expiry` | 有效期 **YYYY-MM**（这面看不到就空） |
| `production_date` | 生产日期 YYYY-MM-DD，没有就空 |
| `ingredients` | `对乙酰氨基酚:200mg;马来酸氯苯那敏:2mg`（没有就空） |
| `is_supplement` | 保健品 1 / 药品 0 |
| `face` | front / back / ingredients / side |
| `light` | day / indoor / dark |
| `expected_state` | 这一张单帧的期望状态（见下） |
| `note` | 备注（难例原因等） |

`expected_state` 取值（和 `pillcore.decide` 一致）：
`OK_PASS` / `SUPPLEMENT_PASS` / `EXPIRED_BLOCK` / `WRONG_DRUG` / `DEJA_VU` / `OFF_TIME` /
`NEED_FRONT` / `NEED_BACK` / `UNREADABLE` / `UNPLANNED` / `INGREDIENT_DUP`

> 单帧示例：正面（能看到药名、没效期）→ `NEED_BACK`；背面（没药名、有效期）→ `NEED_FRONT`；
> 过期药背面 → `EXPIRED_BLOCK`；完整正常 → `OK_PASS`；保健品完整 → `SUPPLEMENT_PASS`。

## 5. 场景用例 → `scenario_labels.csv`

10 类（每类 1 条起，建议 2–3 条）：

| # | scenario | 怎么做 | 期望 |
|---|---|---|---|
| 1 | `correct` | 本时段应服的药 | `OK_PASS` |
| 2 | `wrong_drug` | 拿另一个时段的药 | `WRONG_DRUG` / `OFF_TIME` |
| 3 | `expired` | 过期药盒 | `EXPIRED_BLOCK` |
| 4 | `repeat_dose` | 同一顿再拿一次同一盒 | `DEJA_VU` |
| 5 | `off_time` | 非应服时段拿药 | `OFF_TIME` |
| 6 | `unreadable` | 蒙住 / 太远 | `NEED_FRONT` / `UNREADABLE` |
| 7 | `front_only` | 只给药名 | `NEED_BACK` |
| 8 | `cross_frame` | 先正面、再背面（同 session） | 合并后 `OK_PASS` |
| 9 | `unplanned` | 不在 PLAN 的药 | `UNPLANNED` |
| 10 | `ingredient_dup` | 同成分的两盒 | `INGREDIENT_DUP`（提示复核） |

`scenario_labels.csv` 列：`case_id,scenario,photos,slot,taken_before,expected_state,actual_state,elapsed_s,note`
（`photos` 多张用 `;` 隔开；`slot` = morning/noon/evening；`actual_state` 先空着，跑完填。）

## 6. 采完自检

```bash
cd pill-guardian-v2
python3 dataset/check_dataset.py --dir dataset
```

它会打印：药品数、面覆盖、光照、同成分组、过期/近效期/保健品、场景 10 类有没有缺，并给出 `[OK]/[缺]` 清单。
全 `[OK]` 就说明这批评测集能用了。

## 7. 之后怎么跑

1. 把 `dataset/` 拷到板端（或留在电脑上跑 API 都行）；
2. 每张照片跑 OCR + VLM → `decide` → 记 `actual_state` / 耗时；
3. 对照 `expected_state` 出表：药名/效期/批号准确率、状态准确率、**漏拦截率**、**误拦截率**、复核率、P50/P90 时延；
4. 填进 `docs/02_评测基线与补测方案.md` §3 的评测表模板。

（评测脚本还没写——数据收齐后我按 labels 自动出表。）
