import SwiftUI
import AppKit

struct SetupView: View {
    @Bindable var state: AppState
    private var theme: CallPilotThemeMode { state.config.themeMode }

    private static let cachedOrb: NSImage? = {
        if let path = Bundle.main.path(forResource: "orb_512", ofType: "png"),
           let img = NSImage(contentsOfFile: path) {
            return img
        }
        return nil
    }()

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 22) {
                // Clean Header
                HStack(alignment: .center) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("设备与通道")
                            .font(.system(size: 24, weight: .bold))
                        Text("MacBook + iPhone 11+ · 零硬件蓝牙 HFP 直连中国电信真号")
                            .font(.system(size: 12.5))
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button {
                        state.refreshEnvironment()
                    } label: {
                        Label("重新检测", systemImage: "arrow.clockwise")
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.regular)

                    Button {
                        state.selectedTab = .dialer
                    } label: {
                        Label("前往拨号台", systemImage: "arrow.right")
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(theme.accent)
                    .controlSize(.regular)
                }

                // Compact Single-Row Status Strip (Zero Box Clutter)
                HStack(spacing: 12) {
                    Circle()
                        .fill(state.isMacBluetoothOn ? Color.orange : Color.green)
                        .frame(width: 9, height: 9)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(state.isMacBluetoothOn ? "系统蓝牙已开启（外呼前请先释放）" : "HFP 通道已就绪，可直接拨打")
                            .font(.system(size: 13.5, weight: .semibold))
                        Text(state.isMacBluetoothOn
                             ? "外呼需关闭 Mac 原生蓝牙，让 Skywalk HFP 独占驱动。"
                             : "隧道：\(state.tunnelStatusText) · 延迟：\(state.liveLatencyText)")
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button {
                        state.setBluetoothPower(!state.isMacBluetoothOn)
                    } label: {
                        Label(
                            state.isMacBluetoothOn ? "一键关闭蓝牙" : "恢复原生蓝牙",
                            systemImage: state.isMacBluetoothOn ? "bolt.slash.fill" : "bolt.fill"
                        )
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(state.isMacBluetoothOn ? .orange : theme.accent)
                    .controlSize(.small)

                    Button {
                        state.testGeminiLatency()
                    } label: {
                        Label(state.isTestingLatency ? "测速中..." : "测速 Gemini", systemImage: "speedometer")
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    .disabled(state.isTestingLatency)

                    Button("蓝牙设置") {
                        state.openBluetoothSettings()
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)

                    if !state.isTunnelAlive {
                        Button("拉起隧道") {
                            state.startTunnel()
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    }
                }
                .padding(.horizontal, 18)
                .padding(.vertical, 14)
                .background(theme.cardBg)
                .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).stroke(theme.line, lineWidth: 1))

                // Main Showcase: Nano Banana Hero Orb (Left) + Clean Controls & Checklist (Right)
                HStack(alignment: .top, spacing: 28) {
                    // Left Hero Visual Card (replaces old grey rectangle phone)
                    VStack(spacing: 16) {
                        ZStack {
                            Circle()
                                .fill(
                                    LinearGradient(
                                        colors: [Color(red: 0.16, green: 0.14, blue: 0.13), Color(red: 0.08, green: 0.07, blue: 0.07)],
                                        startPoint: .topLeading,
                                        endPoint: .bottomTrailing
                                    )
                                )
                                .frame(width: 192, height: 192)
                                .shadow(color: theme.accent.opacity(0.22), radius: 18, y: 8)
                            if let orb = Self.cachedOrb {
                                Image(nsImage: orb)
                                    .resizable()
                                    .interpolation(.high)
                                    .aspectRatio(contentMode: .fill)
                                    .frame(width: 162, height: 162)
                                    .clipShape(Circle())
                                    .overlay(
                                        Circle().stroke(theme.accent.opacity(0.45), lineWidth: 1.5)
                                    )
                            } else {
                                Image(systemName: "waveform.circle.fill")
                                    .font(.system(size: 88))
                                    .foregroundStyle(theme.accent)
                            }
                        }
                        .padding(.top, 8)

                        VStack(spacing: 5) {
                            Text(state.phoneName)
                                .font(.system(size: 16, weight: .bold))
                            HStack(spacing: 6) {
                                Circle()
                                    .fill(state.isPhonePaired ? Color.green : Color.orange)
                                    .frame(width: 7, height: 7)
                                Text(state.isPhonePaired ? "HFP 已配对" : "待配对")
                                    .font(.system(size: 11.5, weight: .semibold))
                                    .foregroundStyle(state.isPhonePaired ? .green : .orange)
                            }
                            if state.isPhonePaired {
                                Text(state.phoneAddress)
                                    .font(.system(size: 11, design: .monospaced))
                                    .foregroundStyle(.secondary)
                            }
                        }

                        // Compact Audio Gain inside left hero card
                        VStack(spacing: 6) {
                            HStack {
                                Text("音频增益")
                                    .font(.system(size: 11.5, weight: .semibold))
                                    .foregroundStyle(.secondary)
                                Spacer()
                                Text("\(Int(state.config.gainDb)) dB")
                                    .font(.system(size: 12, weight: .bold, design: .monospaced))
                                    .foregroundStyle(theme.accent)
                            }
                            Slider(value: $state.config.gainDb, in: 0...18, step: 1) { _ in
                                state.saveConfig()
                            }
                            .tint(theme.accent)
                            Text("建议 4–8 dB 清晰不破音")
                                .font(.system(size: 10.5))
                                .foregroundStyle(.secondary)
                        }
                        .padding(12)
                        .background(theme.recessedBg)
                        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                    }
                    .frame(width: 248)

                    // Right: Minimal 5-Item Readiness Checklist (No nested heavy borders)
                    VStack(alignment: .leading, spacing: 14) {
                        HStack {
                            Text("链路自检清单")
                                .font(.system(size: 15, weight: .bold))
                            Spacer()
                            let doneCount = [
                                state.isHFPilotInstalled,
                                !state.isMacBluetoothOn,
                                state.isPhonePaired,
                                state.isTunnelAlive || state.config.provider == .edgeBroadcast,
                                state.hasApiKey || state.config.provider == .edgeBroadcast
                            ].filter { $0 }.count
                            Text("\(doneCount) / 5 就绪")
                                .font(.system(size: 11, weight: .semibold, design: .monospaced))
                                .padding(.horizontal, 9)
                                .padding(.vertical, 3)
                                .background(theme.accent.opacity(0.12))
                                .foregroundStyle(theme.accent)
                                .clipShape(Capsule())
                        }

                        VStack(spacing: 10) {
                            checkRow(
                                ok: state.isHFPilotInstalled,
                                title: "HFPilot 蓝牙底层驱动",
                                desc: state.isHFPilotInstalled ? "已检测到 skywalk-hfp，驱动就绪" : "必装开源驱动依赖",
                                actionTitle: state.isHFPilotInstalled ? nil : "前往下载",
                                actionURL: URL(string: "https://github.com/maratsarbasov/HFPilot/releases")
                            )
                            checkRow(
                                ok: !state.isMacBluetoothOn,
                                title: "Mac 原生蓝牙释放",
                                desc: state.isMacBluetoothOn ? "请点击上方「一键关闭蓝牙」" : "蓝牙芯片已独占供 HFP 使用",
                                actionTitle: nil,
                                actionURL: nil
                            )
                            checkRow(
                                ok: state.isPhonePaired,
                                title: "iPhone 蓝牙配对凭证",
                                desc: state.isPhonePaired ? "已识别 \(state.phoneName)，无线免线直连" : "请先打开 HFPilot 完成一次配对",
                                actionTitle: nil,
                                actionURL: nil
                            )
                            checkRow(
                                ok: state.isTunnelAlive || state.config.provider == .edgeBroadcast,
                                title: "网络加速通道",
                                desc: "当前：\(state.tunnelStatusText)（Edge-TTS / 千问 / 豆包免代理）",
                                actionTitle: nil,
                                actionURL: nil
                            )
                            checkRow(
                                ok: state.hasApiKey || state.config.provider == .edgeBroadcast,
                                title: "语音模型与凭证",
                                desc: "\(state.config.provider.title) · \(state.hasApiKey ? "API Key 已配置" : "待配置")",
                                actionTitle: nil,
                                actionURL: nil
                            )
                        }

                        HStack(spacing: 12) {
                            Link(destination: URL(string: "https://github.com/maratsarbasov/HFPilot")!) {
                                Label("HFPilot 开源主页", systemImage: "safari")
                                    .font(.system(size: 11.5))
                            }
                            .buttonStyle(.borderless)
                            Link(destination: URL(string: "https://github.com/tomyiyi/CallPilot")!) {
                                Label("CallPilot 仓库", systemImage: "chevron.left.forwardslash.chevron.right")
                                    .font(.system(size: 11.5))
                            }
                            .buttonStyle(.borderless)
                        }
                        .padding(.top, 4)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding(24)
                .background(theme.cardBg)
                .clipShape(RoundedRectangle(cornerRadius: 18, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 18, style: .continuous).stroke(theme.line, lineWidth: 1))
            }
            .padding(24)
        }
        .background(theme.canvasBg)
    }

    private func checkRow(ok: Bool, title: String, desc: String, actionTitle: String?, actionURL: URL?) -> some View {
        HStack(spacing: 12) {
            ZStack {
                Circle()
                    .fill(ok ? Color.green.opacity(0.14) : Color.orange.opacity(0.16))
                    .frame(width: 24, height: 24)
                Image(systemName: ok ? "checkmark" : "exclamationmark")
                    .font(.system(size: 10.5, weight: .bold))
                    .foregroundStyle(ok ? .green : .orange)
            }
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.system(size: 13, weight: .semibold))
                Text(desc)
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
            }
            Spacer()
            if let at = actionTitle, let url = actionURL {
                Link(at, destination: url)
                    .font(.system(size: 11.5, weight: .medium))
                    .buttonStyle(.bordered)
                    .controlSize(.small)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .background(theme.recessedBg)
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
    }
}
