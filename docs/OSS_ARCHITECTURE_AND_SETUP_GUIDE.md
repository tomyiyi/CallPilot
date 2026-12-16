以下方案已结合本机 /tmp/callpilot-refs 中 4 个开源仓库的真实源码结构与工程实现，直接对齐 CallPilot v2.1 的 Python 引擎 + SwiftUI 前端架构。

一、深度吸收 4 大标杆开源项目：v2.1 核心功能落地映射表

这 4 个仓库在 CallPilot 中承担完全互补的角色：HFPilot 解决 macOS 零硬件蓝牙通话底座，Pipecat 提供三层优先级的帧流水线、带内 DTMF 合成与多模型统一抽象，LiveKit Agents 提供工业级语音打断/暂停状态机与 IVR 死循环防呆，gemini-live-examples 提供 Gemini Live 原生双向音频与工具回调的协议范本。

v2.1 核心功能	借鉴开源仓与源码锚点	可复用的核心工程机制	CallPilot 落地实现（Python 引擎 + SwiftUI 前端）
人工接管（⌘T）	LiveKit Agents
voice/agent_activity.py
voice/speech_handle.py
HFPilot
voice_agent/skywalk_audio.py
Pipecat
frames/frames.py	1. AgentActivity.pause() / resume() + _PausedSpeechInfo：暂停 AI 语音输出但不销毁会话上下文。
2. SpeechHandle.interrupt(force=True) + Pipecat InterruptionFrame（SystemFrame 最高优先级，绕过排队队列立即冲刷缓冲区）。
3. SkywalkAudio(MediaBridge) 的双向 PCM 音频桥接。	Python 引擎：收到 cmd:takeover 后，① 下发高优 InterruptionFrame 清空下发队列并中断当前 SpeechHandle；② 切换 SkywalkAudio 路由为 HUMAN_PASSTHROUGH（将本机 Mac 麦克风 PCM 直通 HFP 上行，对方声音直通本机扬声器）；③ 保持 ASR/转写旁路监听，把人类说的话以 role=user(human_takeover) 写入对话记忆，切回 AI 时无缝续接。
SwiftUI 前端：全局快捷键 ⌘T 触发状态栏与通话顶栏切换为琥珀色「人工接管中」呼吸灯，显示本机麦克风实时电平与「交还 AI（⌘T）」按钮。
悄悄话插话框（⌘K）	Pipecat
frames/frames.py
（LLMMessagesAppendFrame、TTSSpeakFrame）
gemini-live-examples
gemini_live.py
（send_realtime_input(text=...)）	1. Pipecat 将「注入上下文让模型自己组织语言（LLMMessagesAppendFrame）」与「强制逐字朗读（TTSSpeakFrame）」拆为两种独立 DataFrame。
2. Gemini Live 支持在音频流不断开的前提下，并行通过 session.send_realtime_input(text=...) 注入文本指令，下一轮或立即触发口播。	Python 引擎：支持双模式指令注入：① 指挥模式（默认）：包装为 [OPERATOR_WHISPER: 不要答应上门，改成明天下午3点]，Realtime 模型走 send_realtime_input(text=...)，级联模型走 LLMMessagesAppendFrame(run_llm=True)；② 代说模式（/say 或切换 Tab）：走 TTSSpeakFrame 直接合成语音插播，不经过 LLM 改写。
SwiftUI 前端：⌘K 呼出底部悬浮胶囊输入框，支持 Tab 在「指挥 AI（紫标）」与「逐字代说（蓝标）」间切换；发送后在实时字幕流中渲染为仅自己可见的斜体右侧气泡，并附带 已注入 / AI 已采纳 微状态。
智能 DTMF 触发	Pipecat
audio/dtmf/utils.py
frames/frames.py
（OutputDTMFUrgentFrame）
LiveKit Agents
voice/ivr/ivr_activity.py	1. HFPilot 原生明确不支持按键/DTMF（mcp_server.py 有注明），而 Pipecat 的 load_dtmf_audio(button, sample_rate=8000) 预置了 dtmf-0.wav~dtmf-pound.wav 并带重采样内存缓存，支持带内（In-Band）PCM 双音多频注入。
2. LiveKit 的 IVRActivity 用 TfidfLoopDetector 检测语音导航重复播报死循环 + Debounced 静音计时器 + send_dtmf_events 工具。	Python 引擎：① 复用 Pipecat 的 WAV 缓存机制，将按键音重采样至 HFP 当前采样率（8kHz CVSD 或 16kHz mSBC），单音 180ms + 间隔 120ms 直接混入 SkywalkAudio 上行流；② 注入 send_dtmf(digits, reason) 工具，同时挂接 TfidfLoopDetector：当 IVR 同一段菜单重复 2 次时自动推送「疑似卡在语音导航」事件。
SwiftUI 前端：检测到「请按 X 键」语义时，在通话画面底部弹出「建议按键：按 1（转人工）」高亮快捷条；同时提供可折叠 12 键实体拨号盘，支持鼠标点击或直接敲击键盘数字键触发 OutputDTMFUrgentFrame。
end_call 3 秒安全阀	HFPilot
voice_agent/ending.py
（EndCall + END_CALL_TOOL）
LiveKit Agents
voice/speech_handle.py
（allow_interruptions）
gemini-live-examples
gemini_live.py	1. HFPilot 的 EndCall 类已实现非常严谨的挂断状态机：END_CALL_TOOL 强制要求 {reason, farewell}、通过 call_id + delegation_id 防重入（self.seen）、用 time.monotonic() 计算 deadline 并经历 scheduled -> ready 两阶段。
2. 关键补强：HFPilot 原版挂断不可撤销，需结合 LiveKit 的 allow_interruptions 策略：告别语播报期间允许用户点取消，且若对方突然说出实质新信息（非“嗯/拜拜”），触发中断取消挂断。	Python 引擎：直接移植 HFPilot/voice_agent/ending.py 的 EndCall，将 delay_seconds 从 5s 调优为 3s，并新增 `cancel(by="user"
6 大模型统一切换	Pipecat
transports/base_transport.py
services/ai_service.py
gemini-live-examples
gemini_live.py	1. Pipecat 的核心架构精髓是 Transport 与 AI Pipeline 彻底解耦：底部音频桥（SkywalkAudio）只吐标准 PCM 帧，上层可无感热插拔任意模型流水线。
2. 将 6 大模型归并为 2 种标准引擎适配器：Realtime 直连适配器（Gemini Live / OpenAI Realtime / Qwen-Omni）与 Cascaded 级联适配器（DeepSeek / Claude / Doubao + 本地/云端 STT & Edge-TTS）。	Python 引擎：定义统一抽象接口 BaseVoiceEngine（统一 feed_audio(pcm)、inject_whisper(text, mode)、register_tools([send_dtmf, end_call])、on_audio_out、on_transcript、on_interrupted）。6 大模型全部在 engines/ 下实现该接口，切换模型只改配置并重建引擎实例，不重启 Skywalk 蓝牙通道。
SwiftUI 前端：顶栏提供「模型胶囊选择器」，展示每款模型的协议类型（原生实时 / 级联）、是否需要代理、实测首字延迟（ms）；通话中锁定切换并提示「挂断后生效」，空闲态支持一键热切 + 3 秒语音试听。

Python 引擎与 SwiftUI 前端的统一 IPC 契约建议

为了让上述 5 大能力在原型与正式版间零返工，建议前后端只通过一条本地 WebSocket（ws://127.0.0.1:18790/ws）跑 2 类 JSON 消息：

⚬ 下行事件（Python → SwiftUI）：audio_level（双声道电平，20Hz）、transcript_delta（流式字幕与角色标）、engine_state（listening / speaking / human_takeover / hangup_countdown）、dtmf_suggestion（IVR 推荐按键）、preflight_status（4 步体检实时状态）。
⚬ 上行指令（SwiftUI → Python）：takeover_toggle、whisper_send（含 mode: instruct | verbatim）、dtmf_send、hangup_cancel、switch_profile、preflight_run / preflight_autofix。

二、交付物 A：App 内嵌式「3 分钟零报错配通向导（Preflight Checklist）」设计

1. 交互定位与触发策略（UED 规范）

⚬ 首次启动（Onboarding）：进入全屏卡片流向导，顶部 4 步进度条，底部固定「跳过并稍后配置」次要链接；若未全部通过，主界面右上角常驻琥珀色胶囊徽章 待完成配置 (2/4)。
⚬ 日常复用（一键体检）：点击侧边栏「设备与引导」或菜单栏图标，随时弹出同一套交互式体检卡片（Sheet 模态框），4 步并发探测，2 秒内给出全链路绿灯状态。
⚬ 核心心理策略（渐进式正反馈）：绝不让用户在第 1 步就卡在「配 10808 代理 + 申请 Google AI Studio Key」上。默认勾选 「🚀 0 代理极速体验模式（Edge-TTS + 国内直连 / 本地语音）」，让用户在 30 秒内先打通第一通真实电话；首通成功后，卡片底部自动亮起「升级至 Gemini Live 超低延迟原生语音」引导条。

2. 四步交互式体检与「一键自愈」设计

步骤	体检项与用户视角文案	后台自动检测逻辑（macOS / Python）	异常状态与「一键自愈按钮」
Step 1
系统权限与本机音频
(预计 20 秒)	让 Mac 拿到蓝牙与麦克风通行证
检查麦克风权限、蓝牙权限、默认采样率与 Skywalk 虚拟音频桥状态。	1. Swift 原生检查 AVCaptureDevice.authorizationStatus(for: .audio) 与 CBManager.authorization。
2. Python 跑 HFPilot/scripts/check_local_audio.py 逻辑，探测本机输入/输出设备与 PCM 环回是否正常。	报错文案：未授予蓝牙或麦克风权限 / 音频服务异常。
一键自愈：
• [前往系统设置授权]：直接调 open "x-apple.systempreferences:com.apple.preference.security?Privacy_Bluetooth"（及 Privacy_Microphone），切回 App 自动重新检测。
• [重启核心音频服务]：触发重载本地 AudioSession。
Step 2
iPhone 蓝牙 HFP 配对
(预计 40 秒)	把 Mac 变成 iPhone 的免提耳机
无需任何外部硬件，基于 macOS Skywalk 建立 HFP 通道。	1. 复用 HFPilot/voice_agent/pairing.py 的 bluetooth() 与 Skywalk 守护进程探针。
2. 执行 system_profiler SPBluetoothDataType -json 检测已连接设备中是否存在支持 Hands-Free (HFP) 服务的 iPhone。	报错文案：未检测到已配对的 iPhone，或仅连了普通蓝牙未激活 HFP。
一键自愈：
• [开启蓝牙并广播配对]：调用 pairing.pair() 广播可发现状态，卡片右侧同步展示 3 帧动图指引（iPhone 设置 → 蓝牙 → 点击本机 Mac 名称）。
• [重置 HFP 音频桥]：重启 Skywalk 进程并重新握手。
Step 3
语音引擎与网络连通
(预计 30 秒)	选择你的 AI 语音大脑（双轨分流）
• 轨 A（默认推荐）：0 代理极速体验模式（本机 Edge-TTS + 系统/本地 ASR 或国内直连大模型，0 门槛）。
• 轨 B（旗舰模式）：Gemini Live / OpenAI Realtime（需 API Key + 本地代理）。	轨 A 检测：edge-tts --text "测试" --write-media /tmp/cp_ping.mp3 验证 2 秒内成功生成音频。
轨 B 检测：
1. 探测本地代理端口：nc -z -w 2 127.0.0.1 10808（同时扫描常见端口 7890/7897/10809 自动推荐）。
2. 通过代理向 Gemini Live WebSocket 发起轻量握手 + 空配置验证，实测并显示 RTT 延迟（ms）。	报错文案：10808 代理未响应 / API Key 无效 / 地区受限（403）。
一键自愈：
• [自动探测本机代理端口]：读取 scutil --proxy 自动填入当前生效的 Clash/V2Ray 端口（如 7890 / 10808）。
• [先切 0 代理模式打通首通]：一键降级到轨 A，不阻塞体验。
• [测试 WebSocket 延迟]：实时输出 DNS/TCP/TLS/WS 4 段耗时，精准指出卡在哪一环。
Step 4
30 秒首通试音沙盒
(预计 30 秒)	打通你的第一通 AI 电话
一键拨打运营商免费语音导航（如 10086 / 10010 / 10000）或自己的备用号，现场验证双向音频 + DTMF 按键。	1. 触发真实 HFP 拨号并开启双轨录音波形检测。
2. 验证上行（AI 声音进入 HFP）、下行（对方声音触发 VAD 与实时字幕）、以及发一个 DTMF 测试音是否无报错。	报错文案：对方听不到 AI 声音 / 字幕无显示（常见原因：iPhone 通话界面未将音频源切到 Mac）。
一键自愈：
• [切换 HFP 采样率 (16k ↔ 8k)]：一键降级 CVSD 兼容模式。
• [查看 iPhone 音频源切换图解]：高亮提示在 iPhone 通话页点击「音频」选择当前 Mac 名称。

3. UED 细节红线（防止向导变“劝退墙”）

1. 每条报错只说 1 句人话 + 1 个主按钮：绝不在卡片上直接吐 Python Traceback；把原始日志折叠进「查看诊断日志（复制发给开发者）」。
2. 绿灯持久化与增量复检：已通过的步骤显示绿色打勾与耗时/设备名（如 已连接：Tom 的 iPhone · 16kHz mSBC），下次打开只重检网络与蓝牙连接状态，不重复要用户点下一步。

三、交付物 B：《CallPilot 3 分钟保姆级配置教程》大纲与排障速查表

以下内容可直接复制到项目 README.md 与 App 内帮助抽屉中复用。

《CallPilot 3 分钟保姆级配置教程》完整大纲

第 0 部分：开始前准备（30 秒确认）

⚬ 硬件与系统：macOS 14+（Apple Silicon / Intel 均可）+ 任意一台 iPhone（iOS 16+），无需任何 USB 声卡或蓝牙适配器。
⚬ 两种启动路线说明：
  ⚬ 路线 A（推荐新手）：0 代理极速模式，无需翻墙、无需信用卡，30 秒跑通真实通话。
  ⚬ 路线 B（旗舰体验）：Gemini Live 原生实时语音，延迟低至 ~400ms，支持自然抢话与情绪语调。

第 1 部分：30 秒打通第一通电话（0 代理极速模式）

1. 打开 CallPilot → 进入首次配置向导，在 Step 1 点击授权「蓝牙」与「麦克风」。
2. 连接 iPhone：在 iPhone「设置 → 蓝牙」中点击你的 Mac 名称完成配对，等待向导 Step 2 变绿。
3. 保持默认「0 代理极速模式」：点击 Step 3 的「一键检测」，确认本机 Edge-TTS 试音正常。
4. 首通验证：在 Step 4 输入 10086（或自己的备用号）点击「发起试音拨号」→ 确认 iPhone 通话界面的「音频」已选为你的 Mac → 看到实时字幕滚动并听到 AI 开口，即宣告通关！

第 2 部分：2 分钟升级 Gemini Live 旗舰模式（超低延迟）

1. 获取 API Key：前往 Google AI Studio 创建免费/付费 Gemini API Key，粘贴进「设置 → 模型引擎 → Gemini Live」。
2. 一键自动识别代理：打开你的代理软件（如 Clash / V2Ray / Surge），在 CallPilot 点击「自动读取系统代理」（默认优先检测 127.0.0.1:10808 及系统代理端口），并确保代理节点位于支持 Gemini API 的地区（如美国、日本、新加坡）。
3. 测速与切换：点击「测试 WebSocket 延迟」，延迟低于 800ms 且显示绿灯后，在顶部模型胶囊切换为 Gemini 2.5 Flash Live 即可生效。

第 3 部分：通话中 4 个必会快捷键（救场与微操）

⚬ ⌘T：人工接管 / 交还 AI——遇到复杂谈判或隐私验证，一键切到本机麦克风自己说，说完再交回 AI。
⚬ ⌘K：悄悄话插话框——给 AI 递小纸条（“别答应报价，砍到 300”），对方完全听不见；按 Tab 可切「逐字代说」。
⚬ 0–9 / * / #：智能 DTMF 拨号——遇到语音导航直接点界面推荐按键或敲键盘数字。
⚬ Esc：取消 AI 挂断——AI 发起挂断前强制弹出 3 秒安全倒计时，随时按 Esc 拦停。

高频排障速查表（Top 6 踩坑与一键解法）

#	典型报错 / 异常现象	90% 的真实根因	App 内「一键解法」 / 手动排障动作
1	蓝牙显示已连接，但通话完全无声或单向无声	iPhone 接通电话后默认把音频留在听筒，未切到 Mac 的 HFP 免提通道；或 Skywalk 采样率（16k mSBC）与旧设备协商失败。	① 先在 iPhone 通话页点「音频」→ 选择当前 Mac；
② 若仍无声，在体检卡片点 [切换 HFP 8kHz 兼容模式] 并重试。
2	Gemini Live 连接报错 Timeout / Connection Refused	本地代理未开启、端口不是 10808（常见为 7890 或 7897），或 Python WebSocket 未走代理环境变量。	在 Step 3 点 [自动探测本机代理端口]，App 会自动读取 scutil --proxy 同步给 Python 引擎（同时注入 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY），并支持切换代理协议（HTTP / SOCKS5）。
3	Gemini Live 握手返回 403 / FAILED_PRECONDITION / User location is not supported	代理节点落在不支持 Gemini API 的地区（如香港、澳门或部分风控 IP），或 API Key 未开通对应模型权限。	在代理软件中切换节点至 美国 / 日本 / 新加坡，随后在 App 点 [测试 WebSocket 延迟] 复检；若临时无可用节点，点 [先切 0 代理模式] 立即恢复通话。
4	点拨号没反应，或提示找不到麦克风/蓝牙设备	首次弹窗误点了「不允许」，或重装/更新 App 后 macOS TCC 权限签名失效。	在 Step 1 点 [前往系统设置授权]，在「隐私与安全性 → 蓝牙 / 麦克风」中先取消勾选再重新勾选 CallPilot，重启 App 即可。
5	AI 频繁自我打断、抢话或出现明显回声	Mac 外放扬声器声音太大被本机麦克风二次拾音（声学回声泄露），或 VAD 灵敏度过高把线路底噪当成人声。	① 人工接管时优先戴耳机，纯 AI 通话时可关闭本机监听外放；
② 在通话设置中将 VAD 抗噪阈值从「灵敏」调至「标准/嘈杂环境」。
6	卡在 10086/银行语音导航里反复听菜单，按键无效	运营商 IVR 对按键音时长或间隔敏感，或 AI 没听懂需要按哪个键导致死循环。	① 看到「疑似卡在语音导航」黄标提示时，直接点底部推荐按键或按键盘数字键手动补发；
② 若对方识别不到按键，在音频设置里将 DTMF 持续时长从 180ms 调大至 250ms。

如果你接下来要把这套 Preflight Checklist 4 步交互体检卡片直接做到 CallPilot v2.1 的可点击原型（或输出成可运行的 SwiftUI + Python FastAPI/WS 脚手架），告诉我，我可以直接按你当前的原型风格把代码和交互态补齐。