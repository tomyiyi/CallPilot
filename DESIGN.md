# CallPilot v2.1.0 架构与视觉设计 (`DESIGN.md`)

## 1. 模块分层
- **原生壳层 (`app/Sources/CallPilot/`)**：
  - `CallPilotApp.swift`：窗口生命周期与 6 标签主导航。
  - `AppState.swift`：`@Observable` 应用状态与 UI 动作编排。
  - `CallEngineBridge.swift`：系统进程桥接层（`CallEngineBridge.runShell`、`CallEngineBridge.runBlockingCall`、`LiveCallController`），隔离所有 `Process` / POSIX 信号 / 临时文件 I/O。
  - `DialerAndBatchView.swift` / `SetupView.swift` / `ModelsAndRecordsView.swift` / `AboutView.swift`：6 大业务视图与 3 套主题。
- **Python 引擎层 (`engine/callpilot_cli.py`)**：
  - 随 `.app` 打包至 `Contents/Resources/engine/`，负责蓝牙 HFP 音频桥接、实时语音 WebSocket 会话、DTMF 生成与通话纪要落盘。
- **质量门禁 (`tests/test_callpilot_v21.py` & `scripts/build_app.sh`)**：
  - 统一 `APP_VERSION="2.1.0"`，构建前必过全量单测、`-warnings-as-errors` 零警告编译及 `/tmp` 脱源码冒烟。

## 2. 视觉与交互原则
- 保持 3 套主题（浅色/深色/暖纸）、Mad-Libs 快捷拨号器、副驾人工接管控制条与 CNIX 网络指引完整可用。
- 长输出或批量拨打期间主线程保持流畅不卡顿，手动停止可立即中断当前通话进程组。
