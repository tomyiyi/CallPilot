import SwiftUI

struct ModelsView: View {
    @Bindable var state: AppState

    let columns = [GridItem(.flexible(), spacing: 14), GridItem(.flexible(), spacing: 14)]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                HStack {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("模型与音色中心")
                            .font(.system(size: 22, weight: .bold))
                        Text("支持 Gemini Live、国内免代理实时模型、本机 0 延迟广播及任意自定义模型")
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    HStack(spacing: 10) {
                        Button {
                            state.testGeminiLatency()
                        } label: {
                            Label(state.isTestingLatency ? "测速中..." : "刷新测速", systemImage: "speedometer")
                        }
                        .buttonStyle(.bordered)
                        .disabled(state.isTestingLatency)

                        Button("保存配置") {
                            state.saveConfig()
                            state.refreshEnvironment()
                        }
                        .buttonStyle(.borderedProminent)
                    }
                }

                // 6 Provider Cards
                LazyVGrid(columns: columns, spacing: 14) {
                    ForEach(VoiceProvider.allCases) { p in
                        let selected = state.config.provider == p
                        VStack(alignment: .leading, spacing: 8) {
                            HStack {
                                Text(p.title)
                                    .font(.system(size: 14, weight: .semibold))
                                Spacer()
                                Text(p.badge)
                                    .font(.system(size: 10.5, weight: .medium))
                                    .padding(.horizontal, 8)
                                    .padding(.vertical, 3)
                                    .background(selected ? Color.blue : Color.blue.opacity(0.1))
                                    .foregroundStyle(selected ? .white : .blue)
                                    .clipShape(Capsule())
                            }
                            Text(p.subtitle)
                                .font(.system(size: 12))
                                .foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .padding(16)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(selected ? Color.blue.opacity(0.06) : Color.white)
                        .clipShape(RoundedRectangle(cornerRadius: 14))
                        .overlay(
                            RoundedRectangle(cornerRadius: 14)
                                .stroke(selected ? Color.blue : Color.black.opacity(0.07), lineWidth: selected ? 1.5 : 1)
                        )
                        .onTapGesture {
                            state.config.provider = p
                            state.saveConfig()
                        }
                    }
                }

                // Credential & Voice Parameters Card
                VStack(alignment: .leading, spacing: 14) {
                    Text("当前引擎参数（\(state.config.provider.title)）")
                        .font(.system(size: 15, weight: .semibold))

                    if state.config.provider == .geminiLive {
                        HStack(alignment: .top, spacing: 10) {
                            Image(systemName: "network")
                                .foregroundStyle(.blue)
                                .padding(.top, 2)
                            VStack(alignment: .leading, spacing: 3) {
                                Text("Gemini Live 网络环境说明（隧道：\(state.tunnelStatusText) ｜ 实测：\(state.liveLatencyText)）")
                                    .font(.system(size: 12.5, weight: .semibold))
                                Text("Google Gemini Live 需经海外节点直连：本机默认走 socks5h://127.0.0.1:10808（your-vps-alias 隧道，远程 DNS 防污染）。点击右上角「刷新测速」可实时验证延迟；若不想配代理，直接切到「本机 Edge-TTS」或「通义千问 / 豆包」免代理使用。")
                                    .font(.system(size: 11.5))
                                    .foregroundStyle(.secondary)
                            }
                            Spacer()
                            if !state.isTunnelAlive {
                                Button("拉起 10808") { state.startTunnel() }
                                    .buttonStyle(.bordered)
                                    .controlSize(.small)
                            }
                        }
                        .padding(12)
                        .background(Color.blue.opacity(0.06))
                        .clipShape(RoundedRectangle(cornerRadius: 10))

                        HStack {
                            Text("Gemini API Key")
                                .frame(width: 120, alignment: .leading)
                                .font(.system(size: 13))
                            SecureField("留空则自动读取 /tmp/gemini_live.env", text: $state.config.geminiApiKey)
                                .textFieldStyle(.roundedBorder)
                        }
                        HStack {
                            Text("Live 预设音色")
                                .frame(width: 120, alignment: .leading)
                                .font(.system(size: 13))
                            Picker("", selection: $state.config.liveVoice) {
                                ForEach(["Aoede", "Kore", "Puck", "Charon", "Fenrir"], id: \.self) { v in
                                    Text(v).tag(v)
                                }
                            }
                            .labelsHidden()
                            .frame(width: 160)
                            Spacer()
                            Text("VAD 判停静音：\(state.config.silenceMs) ms")
                                .font(.system(size: 12))
                                .foregroundStyle(.secondary)
                        }
                    } else if state.config.provider == .edgeBroadcast {
                        HStack {
                            Text("Edge-TTS 音色")
                                .frame(width: 120, alignment: .leading)
                                .font(.system(size: 13))
                            Picker("", selection: $state.config.ttsVoice) {
                                Text("晓晓（亲切女声 · 推荐）").tag("zh-CN-XiaoxiaoNeural")
                                Text("云希（温柔男声）").tag("zh-CN-YunxiNeural")
                                Text("晓伊（干练女声）").tag("zh-CN-XiaoyiNeural")
                                Text("云扬（新闻男声）").tag("zh-CN-YunyangNeural")
                            }
                            .labelsHidden()
                            .frame(width: 220)
                            Text("语速")
                                .font(.system(size: 13))
                                .padding(.leading, 12)
                            Picker("", selection: $state.config.ttsRate) {
                                Text("正常 (+0%)").tag("+0%")
                                Text("稍快 (+15% · 推荐)").tag("+15%")
                                Text("较快 (+25%)").tag("+25%")
                            }
                            .labelsHidden()
                            .frame(width: 150)
                        }
                    } else {
                        HStack {
                            Text("接口地址 (URL)")
                                .frame(width: 120, alignment: .leading)
                                .font(.system(size: 13))
                            TextField(state.config.provider.defaultEndpoint, text: $state.config.customEndpoint)
                                .textFieldStyle(.roundedBorder)
                        }
                        HStack {
                            Text("Model ID")
                                .frame(width: 120, alignment: .leading)
                                .font(.system(size: 13))
                            TextField(state.config.provider.defaultModelId, text: $state.config.customModelId)
                                .textFieldStyle(.roundedBorder)
                        }
                        HStack {
                            Text("API Key")
                                .frame(width: 120, alignment: .leading)
                                .font(.system(size: 13))
                            SecureField("输入对应平台的 API Key", text: $state.config.customApiKey)
                                .textFieldStyle(.roundedBorder)
                        }
                    }
                }
                .padding(20)
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 16))
                .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.black.opacity(0.06)))

                // App + CLI Dual Usage Card
                VStack(alignment: .leading, spacing: 10) {
                    HStack {
                        Label("双形态调用：既可在 App 内点选，也可通过 CLI 命令行 / AI Agent 自动调用", systemImage: "terminal.fill")
                            .font(.system(size: 13.5, weight: .semibold))
                        Spacer()
                    }
                    let cliLive = "python3 ~/.local/share/callpilot/callpilot_cli.py +8613800138000 --live --record"
                    let cliBroad = "python3 ~/.local/share/callpilot/callpilot_cli.py +8613800138000 --broadcast"
                    HStack {
                        Text("Live 互动：")
                            .font(.system(size: 12, weight: .medium))
                            .frame(width: 72, alignment: .leading)
                        Text(cliLive)
                            .font(.system(size: 11.5, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .truncationMode(.middle)
                        Spacer()
                        Button("复制") { state.copyToClipboard(cliLive) }
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                    }
                    HStack {
                        Text("极速广播：")
                            .font(.system(size: 12, weight: .medium))
                            .frame(width: 72, alignment: .leading)
                        Text(cliBroad)
                            .font(.system(size: 11.5, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .truncationMode(.middle)
                        Spacer()
                        Button("复制") { state.copyToClipboard(cliBroad) }
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                    }
                }
                .padding(18)
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 16))
                .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.black.opacity(0.06)))
            }
            .padding(24)
        }
        .background(Color(white: 0.985))
    }
}

struct RecordsView: View {
    @Bindable var state: AppState

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text("通话录音记录")
                    .font(.system(size: 22, weight: .bold))
                Spacer()
                Button {
                    state.refreshRecordings()
                } label: {
                    Label("刷新列表", systemImage: "arrow.clockwise")
                }
                .buttonStyle(.bordered)
            }

            if state.recordings.isEmpty {
                VStack(spacing: 10) {
                    Image(systemName: "waveform")
                        .font(.system(size: 36))
                        .foregroundStyle(.secondary)
                    Text("暂无通话录音")
                        .font(.system(size: 15, weight: .medium))
                    Text("在「拨号台」开启“自动双轨录音”后，每次通话会自动合成 conversation.wav 并显示在这里。")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 16))
            } else {
                List(state.recordings) { rec in
                    HStack {
                        Image(systemName: state.playingURL == rec.wavURL ? "stop.circle.fill" : "play.circle.fill")
                            .font(.system(size: 22))
                            .foregroundStyle(.blue)
                            .onTapGesture { state.togglePlay(item: rec) }
                        VStack(alignment: .leading, spacing: 2) {
                            Text(rec.title)
                                .font(.system(size: 13, weight: .semibold))
                            Text("\(rec.dateText) · \(rec.sizeText)")
                                .font(.system(size: 11))
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button("在访达中显示") {
                            NSWorkspace.shared.activateFileViewerSelecting([rec.wavURL])
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    }
                    .padding(.vertical, 4)
                }
                .clipShape(RoundedRectangle(cornerRadius: 14))
            }
        }
        .padding(24)
        .background(Color(white: 0.985))
    }
}

struct AboutView: View {
    var body: some View {
        ScrollView {
            VStack(spacing: 18) {
                if let path = Bundle.main.path(forResource: "logo", ofType: "png"),
                   let img = NSImage(contentsOfFile: path) {
                    Image(nsImage: img)
                        .resizable()
                        .frame(width: 84, height: 84)
                        .clipShape(RoundedRectangle(cornerRadius: 20, style: .continuous))
                }
                Text("CallPilot · 灵犀外呼")
                    .font(.system(size: 22, weight: .bold))
                Text("v1.0 · 零硬件 macOS 蓝牙 HFP AI 语音外呼工作台（App + CLI 双形态）")
                    .font(.system(size: 13))
                    .foregroundStyle(.secondary)

                VStack(alignment: .leading, spacing: 12) {
                    Text("核心特性与架构说明")
                        .font(.system(size: 14, weight: .semibold))
                    Text("• 零硬件无线外呼：基于 macOS Skywalk 蓝牙 HFP 底层协议，无需 3.5mm 音频线或外置声卡，直接驱动 iPhone 发起真实通话。")
                        .font(.system(size: 12.5)).foregroundStyle(.secondary)
                    Text("• 双形态运行：既支持本原生 SwiftUI App 图形界面操作，也完整保留 gemini_hfp_caller.py CLI 命令行接口，方便自动化脚本与 AI Agent 调用。")
                        .font(.system(size: 12.5)).foregroundStyle(.secondary)
                    Text("• 多模型与低延迟优化：内置 Google Gemini Live（免费 140ms）、本机 Edge-TTS（0ms 广播）、通义千问 Qwen-Omni（粤语免代理）、豆包 Realtime 与自定义模型。")
                        .font(.system(size: 12.5)).foregroundStyle(.secondary)
                    Text("• 开源致谢与 GitHub 同步：底层蓝牙 HFP 协议栈与低延迟流控思路学习自开源项目 HFPilot (skywalk-hfp)。本工程源码位于 CallPilotApp/，支持随时脱敏后同步开源至 GitHub。")
                        .font(.system(size: 12.5)).foregroundStyle(.secondary)
                }
                .padding(20)
                .frame(maxWidth: 620, alignment: .leading)
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 16))
                .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.black.opacity(0.06)))
            }
            .padding(32)
            .frame(maxWidth: .infinity)
        }
        .background(Color(white: 0.985))
    }
}
