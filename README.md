# 药盒管家 v2 · Pill Guardian 2.0（家庭药箱体检师）

> 先给全家药箱做一次体检，再守住每一顿药。
>
> 2026-12-25 · MiniCPM 火种计划 S2 · 智能硬件赛道（松果CAM / MaixCAM2）

本仓库是 **药盒管家 2.0**：在 v1（本仓库前两个 commit）的基础上，补上
「**药箱体检 + 成分查重 + 就诊药历 + 可复现评测**」。

一句话：**别人提醒「该吃药了」；我们告诉您「家里的药，哪些不能一起吃」。**

三个场景：**家庭药箱体检**（过期 / 近效期 / **成分重复**）→ **每顿核对**（放行 / 拦截 / 复核）
→ **就诊药历**（一页给医生看的《就诊用药记录》）。

## 先看哪几份

| 文件 | 看什么 |
|---|---|
| [`docs/00_诊断与决策.md`](docs/00_诊断与决策.md) | 两版关系、对照一等奖还差什么、为什么「不重做、升级 v2」 |
| [`docs/01_一等奖冲刺方案_v2.md`](docs/01_一等奖冲刺方案_v2.md) | v2 完整方案：定位 / 三场景 / 架构 / 状态机 / 3 周排期 / 四维映射 |
| [`docs/02_评测基线与补测方案.md`](docs/02_评测基线与补测方案.md) | 51 条真机数据重算 + 评测协议 + 验收线 |
| [`docs/03_90秒演示脚本_v2.md`](docs/03_90秒演示脚本_v2.md) | 新演示脚本（药箱体检 → 错药拦截 → 对药确认 → 药历） |
| [`docs/04_投稿文案_v2.md`](docs/04_投稿文案_v2.md) | 飞书表单可粘贴的 v2 文案 |
| [`docs/05_接线指南.md`](docs/05_接线指南.md) | 把 v2 模块接到板端 app 的具体改法 |
| [`docs/06_上板记录_20261225.md`](docs/06_上板记录_20261225.md) | **2026-12-25 已上板**：连接、部署、实测、修掉的 4 个 bug |
| [`dataset/README.md`](dataset/README.md) | **30–50 样本评测集采集清单**：要多少、挑什么药、怎么拍、怎么标、自检脚本 |
| [`eval/baseline_report.md`](eval/baseline_report.md) | 重算后的 v1 基线（自动生成） |
| [`examples/demo_report.md`](examples/demo_report.md) | 《家庭药箱体检报告》示例 |
| [`examples/demo_visit_sheet.md`](examples/demo_visit_sheet.md) | 《就诊用药记录》示例（用真机日志生成） |
| [`examples/board_ui_v2_shot.jpg`](examples/board_ui_v2_shot.jpg) | 上板后 6 按钮 UI 实拍截图（640×480） |
| [`examples/board_report_20261225.md`](examples/board_report_20261225.md) | 板端 4 张药盒照片回放后生成的体检报告 |

## 目录

```
.
├── app/                    # 直接拷到板端 /maixapp/apps/pill_guardian/ 即可运行
│   ├── main.py             # 应用入口：UI（6 按钮）、相机、识别→判定→播报→确认；v2 加 体检/药历/写药箱
│   ├── pillcore.py         # 纯 stdlib 决策引擎：服药计划、时段、效期/批号提取、判定、台账
│   ├── cabinet.py          # ★ v2：药箱档案 / 成分解析 / 成分查重 / 体检报告
│   ├── visit_sheet.py      # ★ v2：就诊用药记录
│   ├── app.yaml, icon.png
│   ├── map_demos/          # MAP 凭证与模型调用（config/vision/speech/map_http/devsig 等）
│   └── device/             # 板级音频/相机封装（cam2_audio.py 等）
├── tools/                  # v1：bench.py / mic_asr_test.py
├── tests/                  # 29 个单元测试（stdlib unittest）
├── eval/                   # 51 条真机 bench 重算脚本 + 基线报告 + 数据
├── dataset/                # 30–50 样本评测集采集清单 + 标注模板 + 自检脚本
├── examples/               # 体检报告 / 就诊药历 / 上板截图 示例
└── docs/                   # 方案、评测、演示脚本、投稿文案、上板记录
```

## 跑一下

```bash
python3 -m unittest discover -s tests -v      # 29 passed
python3 eval/score_bench.py                   # 重算基线 → eval/baseline_report.md
python3 dataset/check_dataset.py --dir dataset  # 30–50 样本评测集自检（现在是模板，全 [缺]）
```

生成体检报告示例：

```python
import sys; sys.path.insert(0, "app")
import cabinet
recs = cabinet.load_records("examples/demo_records.jsonl")
print(cabinet.render_report(cabinet.audit(recs, today="2026-12-25")))
```

## v2 新增了什么（一句话）

- **家庭药箱体检**：过期 / 近效期 / 未读到效期 / 未读到成分 / **成分重复**
- **成分级查重**：从【成份】段解析成分名，归一（去盐前缀 / 别名），跨药查同一成分
- **就诊药历**：`dose_ledger.jsonl` + `app_log.jsonl` → 一页给医生看的记录
- **评测基线**：51 条真机数据重算成表（重标后：药名 100% / 效期 98.0% / 批号 88.2% / 状态 100%）

## 上板状态（2026-12-25）

板子已连上（USB `10.234.101.1`，wlan0 192.168.0.100），v2 已部署并实测：

- 新增 `cabinet.py` / `visit_sheet.py`；`main.py` 加「体检」「药历」按钮（6 按钮 3 列）、
  `STRUCT_PROMPT` 加 `ingredients`、`run_once` 顺手写药箱档案
- `pillcore.py` 修了 3 个效期/批号相关的坑（详见 `docs/06`）
- 板端 29 个单元测试全过；6 按钮 UI 截图 OCR 确认；4 张真药盒照片回放 → 生成体检报告 / 药历
- 备份：`/root/pill_guardian/app_v1_backup_20261225.tar.gz`

## 还没做

- 30–50 样本新评测集：模板已备好（`dataset/`），**等采照片**（错药 / 重复 / 非时段 / 跨帧用例）
- `UNPLANNED` 状态（计划外药品 / 背面无药名时靠 `struct.name` 入档）
- 90 秒演示视频
- 成分查重真机验证（要两盒同成分药：感冒灵颗粒 + 对乙酰氨基酚片）

## 原则（写代码、写文案都守）

1. 宁可不报，不能错报：信息不全 → 复核，**复核不算放行**。
2. 不猜：读不到成分 / 效期就写「未读到」，不补全。
3. 不下诊断：只说「同一成分在多种药里，建议咨询医生/药师」，全文带免责声明。
4. 模型输出要参与后续行动：OCR 的效期 → 拦不拦；成分 → 提示不提示。

## 硬件与环境

- 松果 CAM / MaixCAM2（AX630C，Ubuntu 22.04 aarch64，MaixPy 4.x）
- 板载摄像头、麦克风、扬声器、640×480 触摸屏
- 模型服务：MAP `https://api.modelbest.cn`
  - OCR：`MiniCPM-OCR-1.0`
  - 多模态：`MiniCPM-V-4.7-1B`
  - 语音合成：`VoxCPM2`（`POST /v1/audio/speech`，支持参考音色）
- 本地语音识别：SenseVoice（`/root/models/sensevoice-maixcam2/model.mud`）

## 部署与运行

1. 将 `app/` 中的全部内容拷到板端 `/maixapp/apps/pill_guardian/`（含 `device/`、`map_demos/`）；
2. 准备家人参考音色：`/root/pill_guardian/ref_family.wav`（不上传仓库）；
3. 准备 MAP 凭证（环境变量 `MODELBEST_API_KEY` 或设备绑定凭证 `/root/.config/modelbest/binding.json`）；
4. 运行应用（板端）：
   ```bash
   cd /maixapp/apps/pill_guardian && python3 main.py
   ```

首页 6 个触摸按钮：`播报` / `核对` / **`体检`** / `连续扫描` / **`药历`** / `退出`。

- **体检**：按一次 = 扫一盒 → 写 `cabinet.jsonl` → 刷新 `report_YYYYMMDD.md`（屏幕显示：在册 / 过期 / 近效期 / 重复 / 缺效期）
- **药历**：把 `dose_ledger.jsonl` + `app_log.jsonl` 汇成 `visit_YYYYMMDD.md`
- **核对**：持瓶单轮识别（相机 → OCR/VLM → 判定 → 克隆音播报 → 听「吃了」→ 记账）

运行时状态文件写入 `/root/pill_guardian/`：

- `cabinet.jsonl`：药箱档案（v2 新增）　·　`report_YYYYMMDD.md`：体检报告（v2）
- `visit_YYYYMMDD.md`：就诊药历（v2）
- `session.json`：跨帧证据合并（TTL 600s）
- `dose_ledger.jsonl`：服药台账（日期、时段、药品、时间）
- `app_log.jsonl`：每轮判定日志　·　`last.jpg`：最近一帧照片

## 与 v1 的关系

v1 就是本仓库的前两个 commit（`fd636df` → `a9e8c7b`）；v2 是在它上面做的改动
（`main.py` 6 按钮 / 体检 / 药历，`pillcore.py` 效期与批号修正，新增 `cabinet.py` / `visit_sheet.py`）。
v1 的整目录备份在板端 `/root/pill_guardian/app_v1_backup_20261225.tar.gz`。

> 实测说明（v1）：完整流程（拍照 → OCR → VLM → 判定 → 播报 → 记账）约 13–17 秒/轮；
> 播报语音 48 kHz → `wav_pcm24()` 抽成 24 kHz 给 aplay；`map_demos/map_http.py` 显式用系统 CA bundle。
> v2 修正见 `docs/06_上板记录_20261225.md`。
