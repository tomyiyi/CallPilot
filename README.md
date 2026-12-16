# CallPilot · 灵犀外呼

<p align="center">
  <img src="app/Resources/logo.png" width="110" alt="CallPilot Logo" />
</p>

<p align="center">
  <b>零硬件 · 零额外设备 · macOS 原生 SwiftUI + CLI 双形态 AI 语音外呼工作台</b><br/>
  Zero-Hardware macOS Bluetooth HFP AI Voice Calling App & CLI (Gemini Live + Edge-TTS + Multi-Model)
</p>

---

## 核心特性 / Features

- **零硬件无线外呼**：直接复用 Mac 原生蓝牙芯片，通过底层 `skywalk-hfp`（由开源项目 [HFPilot](https://github.com/maratsarbasov/HFPilot) 提供）无线驱动 iPhone 发起真实蜂窝通话，无需 3.5mm 音频线、无需外置声卡。
- **App + CLI 双形态**：
  - **原生 macOS SwiftUI App**：极简纯白界面，内置电脑 + 手机 4 步保姆级引导、App 内一键开关蓝牙、实时延迟测速、批量 Excel/CSV 导入、双轨混音录音试听。
  - **CLI 命令行接口**：保留 `engine/callpilot_cli.py`，方便脚本批处理与 AI Agent 自动调用。
- **6 大语音模型矩阵**：
  - **Google Gemini Live**（`gemini-2.5-flash-native-audio-preview`）：免费额度无限次、原生双向语音、秒级打断、`end_call` 自主挂机（支持 `socks5h` 远程 DNS，实测握手 ~140ms）。
  - **本机 Edge-TTS 极速广播**：0 元、免代理、拨号前预合成 16kHz PCM，接通 0ms 开口、播完自动挂机。
  - **国内免代理模型预置**：通义千问 Qwen-Omni Realtime（支持粤语）、豆包 Realtime、OpenAI Realtime、自定义端点 / 本地离线级联。
- **生产级音频流控**：吸收 HFPilot 核心工程实践——`withheld_credits` 低延迟流控、PyAV `AudioResampler` 有状态连续重采样（零爆音）、动态防饥饿静音时钟、双轨自动录音（`caller.wav` + `assistant.wav` → `conversation.wav`）。

---

## 快速上手 / Quick Start

### 1. 安装依赖
1. 下载并安装蓝牙底层驱动 **[HFPilot (GitHub Releases)](https://github.com/maratsarbasov/HFPilot/releases)**，并完成一次与 iPhone 的蓝牙配对。
2. 安装 Python 依赖与 Edge-TTS：
   ```bash
   pip3 install -r engine/requirements.txt
   brew install edge-tts  # 或 pip3 install edge-tts
   ```

### 2. 编译并安装原生 macOS App
```bash
chmod +x scripts/build_app.sh
./scripts/build_app.sh
```
编译完成后将自动安装到 `/Applications/CallPilot.app` 并启动。

### 3. CLI 命令行直接调用
```bash
# 模式一：0 延迟通知广播（免代理）
python3 engine/callpilot_cli.py +8613800138000 --broadcast --text "您好，这是一条测试语音通知。"

# 模式二：Google Gemini Live 双向实时互动（带双轨录音）
export GEMINI_API_KEY="your-api-key"
python3 engine/callpilot_cli.py +8613800138000 --live --record
```

---

## 致谢 / Acknowledgements

- 底层 macOS Skywalk Bluetooth HFP 协议栈与低延迟音频流控思路学习并致谢自开源项目 [maratsarbasov/HFPilot](https://github.com/maratsarbasov/HFPilot)。

## License

[MIT License](LICENSE)
