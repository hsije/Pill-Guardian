# 药盒管家 Pill Guardian · 松果 CAM 用药核对助手

基于 MiniCPM 系列模型（MiniCPM-OCR / MiniCPM-V / VoxCPM2）在松果 CAM（MaixCAM2，AX630C，MaixPy 4.x）上运行的独立桌面应用：认药、查过期、按早中晚时段核对服药计划，家人克隆声音提醒，并支持语音“吃了”确认记账。

## 功能

- **首页守护面板**：显示当前时段应服药品清单（√ 已服 / ○ 待服）、本轮判定结果和状态栏。
- **四个触摸按钮**：`播报` 播报本时段待服药；`核对` 持瓶单轮识别；`连续扫描` 全屏扫描循环；`退出`。
- **单轮核对流程**：
  1. 相机抓拍药瓶照片；
  2. MiniCPM-OCR 识别标签文字（药名、规格、批号、日期等）；
  3. MiniCPM-V 多模态模型提取结构化字段（品名/批号/生产日期/有效期/用法）；
  4. 本地纯规则引擎 `pillcore.decide()` 综合判定；
  5. VoxCPM2 语音合成（家人声音克隆参考音频）播报结论；
  6. 播报后打开麦克风，SenseVoice 本地语音识别确认“吃了”→ 写入当日服药台账。
- **跨帧证据合并**：同一药品的正面（药名）与背面（批号/有效期）信息在 10 分钟内合并判定，先认名再核效期。
- **判定状态**（优先级从高到低）：

| 状态 | 含义 |
| --- | --- |
| `EXPIRED_BLOCK` | 已过期，禁止服用 |
| `WRONG_DRUG` | 不是本时段该吃的药 |
| `DEJA_VU` | 本时段已服过，重复服药拦截 |
| `OFF_TIME` | 不在服药时段 |
| `NEED_FRONT` | 没看到药名，请转正面 |
| `NEED_BACK` | 已认出药名，请转背面核对批号/效期 |
| `OK_PASS` / `SUPPLEMENT_PASS` | 核对通过（处方药 / 保健品） |
| `UNREADABLE` | 完全看不清 |

## 硬件与环境

- 松果 CAM / MaixCAM2（AX630C，Ubuntu 22.04 aarch64，MaixPy 4.x）
- 板载摄像头、麦克风、扬声器、640×480 触摸屏
- 模型服务：MAP `https://api.modelbest.cn`
  - OCR：`MiniCPM-OCR-1.0`
  - 多模态：`MiniCPM-V-4.7-1B`
  - 语音合成：`VoxCPM2`（`POST /v1/audio/speech`，支持参考音色）
- 本地语音识别：SenseVoice（`/root/models/sensevoice-maixcam2/model.mud`）

## 目录结构

```
pill-guardian-repo/
├── app/                    # 直接拷到板端 /maixapp/apps/pill_guardian/ 即可运行
│   ├── main.py             # 应用入口：UI、按钮、相机、识别→判定→播报→确认主流程
│   ├── pillcore.py         # 纯 stdlib 决策引擎：服药计划、时段、效期提取、判定、台账
│   ├── app.yaml            # 应用元信息
│   ├── icon.png
│   ├── map_demos/          # MAP 凭证与模型调用（config/vision/speech/map_http/devsig 等）
│   └── device/             # 板级音频/相机封装（cam2_audio.py 等）
├── tools/
│   ├── bench.py            # 模型调用耗时/成功率基准
│   └── mic_asr_test.py
└── README.md
```

`map_demos/map_http.py` 在原始演示代码基础上做了 CA 加固：显式使用系统证书包 `ssl.create_default_context(cafile='/etc/ssl/certs/ca-certificates.crt')`，避免板端偶发的 `CERTIFICATE_VERIFY_FAILED`。

## 部署与运行

1. 将 `app/` 中的全部内容拷到板端 `/maixapp/apps/pill_guardian/`（含 `device/`、`map_demos/`）；
2. 准备家人参考音色：`/root/pill_guardian/ref_family.wav`（不上传仓库）；
3. 准备 MAP 凭证（环境变量 `MODELBEST_API_KEY` 或设备绑定凭证 `/root/.config/modelbest/binding.json`）；
4. 运行应用（板端）：
   ```bash
   cd /maixapp/apps/pill_guardian && python3 main.py
   ```

运行时状态文件写入 `/root/pill_guardian/`：

- `session.json`：跨帧证据合并（TTL 600s）
- `dose_ledger.jsonl`：服药台账（日期、时段、药品、时间）
- `app_log.jsonl`：每轮判定日志
- `last.jpg`：最近一帧照片

## 实测说明

- 完整流程（拍照 → OCR → VLM → 判定 → 播报 → 记账）在板端跑通：约 13–17 秒/轮。
- 播报语音为 48 kHz 单声道 S16 WAV（流式写入，RIFF/data 长度为 0xffffffff），播放前由 `wav_pcm24()` 自动抽取为 24 kHz 喂给 aplay 子进程。
- 摄像头在暗光下 OCR 会返回“图片太模糊无法识别”，判为 `NEED_FRONT` 并提示用户。
- 决定不依赖 VLM 的日期字段：有效期由 OCR 全文正则取最大日期（生产日期/有效期同时出现时取后者）。
