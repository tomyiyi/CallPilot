# CallPilot v4.0 · Dual-Path Real-Time Voice AI Agent

> **v4.0 全栈旗舰升级（15 大标准库引擎 + 1,749 项自动化测试 + SwiftUI v4.0 菜单栏常驻 + DMG 发布套件）**
>
> 交互展示官网：`docs/showcase/index.html` ｜ 一键 DMG 打包：`scripts/build_dmg.sh` ｜ Homebrew Cask：`docs/homebrew/callpilot.rb`
>
> | 模块 | 核心能力 | 文档 |
> | :--- | :--- | :--- |
> | `safety_guard.py` | 单日上限、同号冷却锁、夜间静默、敏感转人工、JSONL 审计 | [README](docs/modules/README_safety_guard.md) |
> | `audio_arbiter.py` | ⌘T `<1ms` 硬切、双工防啸叫互斥、12s 静默看门狗、3s 防误挂 | [README](docs/modules/README_audio_arbiter.md) |
> | `provider_router.py` | 5 引擎能力矩阵、RTT 探活分级、海外高延迟自动降级国内直连 | [README](docs/modules/README_provider_router.md) |
> | `hfp_diagnostics.py` | mSBC/CVSD 识别、AirPods 冲突检测、回环 PCM 分析、`--quick` 预检 | [README](docs/modules/README_hfp_diagnostics.md) |
> | `contacts_store.py` | SQLite 号码簿、中文模糊搜索、`{{slot}}` 模板渲染、双语场景预设 | [README](docs/modules/README_contacts_store.md) |
> | `batch_scheduler.py` | CSV 导入、崩溃断点续打、差异化退避重试、防呆 Guard 挂接 | [README](docs/modules/README_batch_scheduler.md) |
> | `postcall_analyzer.py` | 中英复盘、相对时间/单号/金额提取、RFC 5545 `.ics`、飞书/企微 Webhook | [README](docs/modules/README_postcall_analyzer.md) |
> | `inbound_screener.py` | 白名单直通、诈骗识别、多轮意图收敛、SwiftUI 弹窗决策包 | [README](docs/modules/README_inbound_screener.md) |
> | `bilingual_subtitles.py` | 流式 ASR 分段、术语纠偏与数字回读标记、VTT/SRT/JSONL 导出 | [README](docs/modules/README_bilingual_subtitles.md) |
> | `scheduled_caller.py` | Cron & 单次定时、T-5min 预检、休眠唤醒宽限、LaunchAgent plist | [README](docs/modules/README_scheduled_caller.md) |
| `realtime_providers.py` | 通义 Qwen-Omni / 豆包 / OpenAI / Gemini Live 4 协议适配器 + 16k/24k 重采样 | [README](docs/modules/README_realtime_providers.md) |
| `call_orchestrator.py` | 拨前检查 + 音频字幕异步事件总线 + 挂断自动写 `bookings.json` | [README](docs/modules/README_call_orchestrator.md) |
| `records_crm.py` | 32 段 WAV 波形包络 + SQLite FTS5 中英全文检索 + 一键导出 | [README](docs/modules/README_records_crm.md) |
| `design_tokens.py` | 3 套主题 Design Tokens + WCAG 2.1 AA 对比度审计 + Swift 代码生成 | [README](docs/modules/README_design_tokens.md) |
| `ue_state_machine.py` | ⌘T / ⌘K / ⌘. 快捷键路由 + VoiceOver 播报 + 44 种交互状态零死路验证 | [README](docs/modules/README_ue_state_machine.md) |

<p align="center">
  <img src="app/Resources/logo.png" width="96" alt="CallPilot Logo" />
</p>

<p align="center">
  <b>Cross-Border Multilingual AI Phone Desk · Sub-Second Native Audio (`0.61s` TTFB) · Shared Tool Calling</b><br/>
  <b>Twilio ConversationRelay (`POST /twiml` + `WS /ws/relay`) + Gemini 4 Live (`WS /ws/live`) + Native macOS Bluetooth HFP</b>
</p>

<p align="center">
  <img src="docs/architecture_hero.jpg" width="100%" alt="CallPilot Dual-Path Hybrid Architecture" />
</p>

<p align="center">
  <a href="https://callpilot.tomyi.cn"><b>Live Virtual Phone Demo</b></a> ·
  <a href="https://youtu.be/VkpPew8dIok"><b>YouTube Demo (86s, 1080p)</b></a> ·
  <a href="https://devpost.com/software/callpilot-v2-1"><b>Devpost Submission</b></a> ·
  <a href="https://callpilot.tomyi.cn/.well-known/agent.json"><b>agent.json</b></a> ·
  <a href="LICENSE"><b>MIT License</b></a>
</p>

---

## Why CallPilot Stands Out (Dual-Path Hybrid Voice Bus)

Most voice AI hackathon demos are either **slow 3-hop pipelines** (`STT → LLM → TTS`, 5–14s delay) or **isolated browser toys** with no real telephony path or persisted actions.

**CallPilot** is a unified **Dual-Path Hybrid Voice AI Phone Desk** for cross-border SMBs (clinics, e-commerce support, real-estate tours, restaurants) that need **English, Mandarin, and Cantonese** on real calls:

```mermaid
flowchart LR
  subgraph Cloud["Cloud Telephony & Web Path (Zero Hardware)"]
    A["PSTN Caller / Twilio"] -->|"POST /twiml"| B["Twilio Bridge\nengine/twilio_bridge.py"]
    C["Browser Virtual iPhone\nengine/demo.html"] -->|"WSS /ws/live\n16kHz→24kHz PCM"| B
    B -->|"WS /ws/relay"| D["Twilio ConversationRelay\ngemini-3.5-flash-lite"]
    B -->|"Native Audio WS\n0.61s TTFB"| E["Gemini 4 Live\nmodels/gemini-4-live"]
  end
  subgraph Local["Native macOS Real-SIM Path (Zero Monthly Fee)"]
    F["iPhone Real SIM\n(Bluetooth HFP)"] <--> G["CallPilot.app\nengine/callpilot_cli.py"]
    G <--> E
  end
  D --> H["Shared Booking Store\n~/.local/share/callpilot/bookings.json"]
  E -->|"create_booking Tool Call"| H
  G -->|"create_booking Tool Call"| H
  H -->|"GET /api/bookings"| C
```

| Metric / Capability | Initial Cascade (STT→LLM→TTS) | CallPilot v2.1 (`WS /ws/live`) |
| :--- | :--- | :--- |
| **First-audio TTFB** | `~13.7s` | **`0.61s`** (direct) / `~1.2s` (tunneled) |
| **End-of-speech AAD** | Slow fixed silence | **`350ms`** (`END_SENSITIVITY_HIGH`) |
| **Barge-in Interruption** | Breaks or lags | **Instant playback buffer clear** |
| **Voice Hang-up** | Manual button only | **Natural `[END_CALL]` after farewell** |
| **Real Action Persistence** | Mock text only | **`create_booking` → `CP-xxxxx` in `/api/bookings`** |
| **Discoverability** | None | **CORS `/.well-known/agent.json` (schema `0.3`)** |
| **Languages** | Single language | **`EN` / `中文` / `粵語` (Cantonese via Qwen-Omni)** |

### Live Virtual Phone Console Screenshots

| English · Warm Paper (6 Commercial Scenarios + Wave Bars) | 中文 · Dark Mode (`Bookings` Live Persistence Panel) |
| :---: | :---: |
| ![CallPilot EN Warm Paper](docs/ui_en_paper.png) | ![CallPilot ZH Dark Bookings](docs/ui_bookings_zh.png) |

### Quick Run (Cloud Bridge / Docker / Tests)

```bash
# Run all engine unit tests (Twilio ConversationRelay + HFP P0)
PYTHONPATH=engine python3 -m unittest engine/test_twilio_bridge.py engine/test_callpilot_p0.py

# Build and run the Cloud Run–ready container (zero secrets baked in)
docker build -t callpilot-bridge .
docker run --rm -p 8080:8080 -e LLM_API_KEY="YOUR_KEY" callpilot-bridge
```

> Full competition architecture & submission details: [docs/DEVPOST_SUBMISSION.md](docs/DEVPOST_SUBMISSION.md) · Agent guidance: [AGENTS.md](AGENTS.md)

---

## 🛠️ 中文完整指南：macOS 原生蓝牙 HFP 真机外呼（零硬件）

### 硬件要求（零额外外设）
- **一台 MacBook**（推荐 Apple Silicon / macOS 14+，授权蓝牙与麦克风权限）
- **一台 iPhone 11 及以上机型**（保持蓝牙开启并完成一次配对）
> 无需购买 ESP32 开发板、3.5mm 音频线或外置声卡，纯蓝牙 HFP 免提协议无线直连。

### 4 步零门槛配通
1. **安装蓝牙底层驱动**：下载并安装 **[HFPilot (GitHub Releases)](https://github.com/maratsarbasov/HFPilot/releases)**，完成一次 Mac 与 iPhone 11+ 的蓝牙 HFP 配对。
2. **外呼前释放 Mac 原生蓝牙**：打开 CallPilot → 「设备与引导」→ 点击 **「一键关闭蓝牙」**（将蓝牙芯片独占让给底层 `skywalk-hfp`，同时避免蓝牙耳机抢占 SCO 通道；外呼结束点「一键开启蓝牙」即可恢复）。
3. **选择语音引擎（支持免费 / 付费多路线）**：在「模型与音色」选择对应引擎，点击右上角 **「刷新测速」** 确认延迟。
4. **发起首通测试**：前往「拨号台」，选择场景模板填入 2–3 个变量，按 `⌘↩` 即可发起真实蜂窝通话。

---

## ⚡ 主流模型配置方案对比

| 方案档位 | 推荐模型 / 引擎 | 网络要求 | 费用说明 | 核心优势与适用场景 |
| :--- | :--- | :--- | :--- | :--- |
| **作者主力方案** | **Google Gemini 4 Live** | 海外节点（强烈建议搭配国内中转） | **已有 Google AI Pro 可直接接入** | 原声双向互动、秒级打断、`end_call` 自主挂机，综合对话自然度最强 |
| **免费 / 免代理** | **本机 Edge-TTS 广播** | 无需代理，纯本地预合成 | **完全免费** | 0ms 开口不卡顿，适合单向语音通知与批量外呼 |
| **免费 / 免代理** | **通义千问 Qwen-Omni** | 无需代理，国内直连 | 新号享**百万级免费额度** | 国内低延迟直连，**原生支持广州粤语**及多方言 |
| **按量付费** | **豆包 Realtime 语音** | 无需代理，国内直连 | ¥0.1–0.3 / 分钟 | 免代理超拟人，中文呼吸感与语气停顿天花板 |
| **按量付费** | **OpenAI Realtime API** | 海外节点（建议搭配国内中转） | 按量计费 | 英文对话与复杂英文场景最强 |
| **进阶自定义** | **自定义 WebSocket / 离线级联** | 视节点而定 | 按自建成本 | 支持自建国内中转网关或本机 SenseVoice + Ollama + CosyVoice2 |

---

## 🌐 国内中转低延迟实战教程（必读）

### 为什么仅靠「海外 VPS + 住宅 ISP」直连容易卡顿？
国内晚高峰（20:00–23:00）直连海外节点容易丢包与抖动，会直接导致 AI 语音断续、半句丢失或打断响应迟钝。

### 核心解法：双跳中转加速链路
强烈建议采用 **「国内中转节点（如 CNIX / 国内专线入口）→ 海外 VPS / 住宅 ISP 落地」** 的双跳链路转发 WebSocket 流量（默认本地隧道 `socks5h://127.0.0.1:10808` 远程 DNS 防污染）：
- **实测效果**：可将 WebSocket 握手稳定压在 **~140ms**，声音清晰流畅、打断跟手。

### App 测速分级与切换建议
| 测速结果 (WS RTT) | 评级 | 实战建议 |
| :--- | :--- | :--- |
| **`< 200ms`** | 🟢 极速丝滑 | 推荐全开 **Gemini 4 Live** / **OpenAI Realtime**，打断体验接近真人 |
| **`200–500ms`** | 🟡 正常可用 | 可正常完成日常客服沟通、预约与信息核对 |
| **`> 600ms`** | 🔴 延迟偏高 | 建议立即启用 **国内中转节点**，或一键切至 **通义千问 / 豆包 / Edge-TTS** 免代理模型 |

---

## 🎹 通话中核心控制与 v2.0 新特性

- **3 套原生主题随时切换**：`Liquid Glass` / `瑞士暖纸` / `深空暗黑 Pro`，同源磨砂双轨声波监控。
- **填空式任务卡 + 语言独立切换**：正交拆出 `普通话 / 广州粤语 / English`，6 大高频场景（客服维权 / 医院餐厅预约 / 快递沟通 / 英文订餐 / 活动回访 / 自由互动）填 2–3 个变量 5 秒直拨。
- **常用号码簿 + 外呼安全护栏**：内置常用联系人快选、今日外呼频控上限、自动双轨录音与默认折叠的诊断日志抽屉（`⌘⇧L`）。
- **通话中救场快捷键**：`⌘T` 一键人工接管 / 闭麦 AI、`⌘D` 呼出 DTMF 语音导航键盘、悄悄话插话框（支持「指挥 AI」与「逐字代说」双模）、3 秒防误挂安全阀。

---

## 💻 编译与 CLI 调用

```bash
# 1. 运行 Python 引擎单元测试
/usr/bin/python3 -m unittest discover -s engine -p "test_*.py" -v

# 2. 编译并安装原生 macOS App (/Applications/CallPilot.app)
chmod +x scripts/build_app.sh
./scripts/build_app.sh

# 3. CLI 命令行直接调用
python3 engine/callpilot_cli.py +8613800138000 --broadcast --text "您好，这是一条测试语音通知。"
export GEMINI_API_KEY="your-api-key"
python3 engine/callpilot_cli.py +8613800138000 --live --record
```

## 致谢 / Acknowledgements
- 底层 macOS Skywalk Bluetooth HFP 协议栈致谢 [maratsarbasov/HFPilot](https://github.com/maratsarbasov/HFPilot)；
- 架构与交互设计借鉴了 `Pipecat`、`LiveKit Agents`、`gemini-live-examples`、`Bolna`、`Vocode` 等优秀开源项目。

## License
[MIT License](LICENSE)
