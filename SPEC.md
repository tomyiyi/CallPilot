# CallPilot v2.1.0 产品与工程宪法 (`SPEC.md`)

## 1. 产品定位
**灵犀外呼（CallPilot）** 是 macOS 原生 AI 电话外呼与副驾工作台，通过本机蓝牙 HFP 桥接 iPhone 语音通道，支持：
- **实时 AI 对话外呼（Live Mode）**：接入 Gemini 4 Live / Qwen-Omni（含粤语）双向流式语音对话、5 秒礼貌告别守卫、会话续传、空闲看门狗与 DTMF 按键。
- **批量队列自动外呼（Batch Queue）**：支持 Excel/CSV 导入、定时间隔拨打、状态实时追踪与结果导出。
- **通话录音与纪要归档**：双轨转写、自动生成摘要与本地录音回放。

## 2. v2.1.0 工程与安全硬约束
1. **零 Pipe 死锁**：所有同步/批量外部进程调用统一收口至 `CallEngineBridge`（独立 `0o600` 私有临时文件捕获 stdout/stderr + 进程组超时 `SIGTERM → SIGKILL`），禁止在 `AppState.swift` 直接调用 `Pipe() + waitUntilExit()`。
2. **会话隔离与并发安全**：实时通话由 `LiveCallController` 管理，每次拨打分配独立 `runID: UUID`，支持跨分片 UTF-8 增量行缓冲与 EOF 尾行 flush，旧进程退出回调绝不误清新一通通话状态。
3. **零硬编码路径与构建门禁**：Swift 源码与构建脚本禁止硬编码个人主目录；`scripts/build_app.sh` 强制执行 `tests/` 单测、`swift build -c release -Xswiftc -warnings-as-errors`、Ad-hoc 签名与 `/tmp` 脱源码引擎冒烟。
4. **本地隐私**：API Key 仅保存在本机 `~/.config/callpilot/config.json`，通话录音与纪要纯本地存储。
