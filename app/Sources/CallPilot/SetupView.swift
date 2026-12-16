import SwiftUI

struct SetupView: View {
    @Bindable var state: AppState

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                // Header
                HStack {
                    HStack(alignment: .firstTextBaseline, spacing: 12) {
                        Text("设备与配置引导")
                            .font(.system(size: 22, weight: .bold))
                        Text("前置条件：MacBook + iPhone 11 及以上 · 零硬件 4 步直连")
                            .font(.system(size: 13))
                            .foregroundStyle(state.config.themeMode.accent)
                    }
                    Spacer()
                    Button {
                        state.refreshEnvironment()
                    } label: {
                        Label("重新检测全部", systemImage: "arrow.clockwise")
                            .font(.system(size: 13, weight: .medium))
                            .padding(.horizontal, 14)
                            .padding(.vertical, 7)
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.regular)
                }

                // Floating Status Banner (Inspired by 遥控搭子)
                HStack {
                    Spacer()
                    VStack(alignment: .leading, spacing: 10) {
                        HStack(spacing: 8) {
                            Image(systemName: state.isMacBluetoothOn ? "exclamationmark.triangle.fill" : "checkmark.circle.fill")
                                .foregroundStyle(state.isMacBluetoothOn ? .orange : .green)
                            Text(state.isMacBluetoothOn ? "系统蓝牙当前已开启（需关闭以释放底层给蓝牙外呼）" : "系统蓝牙已释放（已就绪，可直接蓝牙 HFP 外呼）")
                                .font(.system(size: 14, weight: .semibold))
                        }
                        Text(state.isMacBluetoothOn
                             ? "CallPilot 使用底层 Skywalk HFP 独占蓝牙芯片连接手机，外呼前请先关闭 Mac 原生蓝牙（并断开蓝牙耳机避免抢占通道）；外呼结束后点「一键开启蓝牙」恢复即可。"
                             : "当前 Mac 蓝牙芯片已可供 CallPilot 独占驱动，随时可以发起 0 延迟广播或 Gemini 4 Live 实时通话（建议搭配「国内中转 → 海外 VPS/ISP」稳压 <200ms 丝滑延迟）。")
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                        HStack(spacing: 10) {
                            Button {
                                state.setBluetoothPower(!state.isMacBluetoothOn)
                            } label: {
                                Label(
                                    state.isMacBluetoothOn ? "一键关闭蓝牙" : "一键开启蓝牙",
                                    systemImage: state.isMacBluetoothOn ? "bolt.slash.fill" : "bolt.fill"
                                )
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(state.isMacBluetoothOn ? .orange : .green)

                            Button("系统蓝牙设置") {
                                state.openBluetoothSettings()
                            }
                            .buttonStyle(.bordered)

                            Button("重新检测") {
                                state.refreshEnvironment()
                            }
                            .buttonStyle(.bordered)

                            if !state.isTunnelAlive {
                                Button("拉起 10808 隧道") {
                                    state.startTunnel()
                                }
                                .buttonStyle(.bordered)
                            }
                        }
                    }
                    .padding(18)
                    .frame(maxWidth: 640, alignment: .leading)
                    .background(Color.white)
                    .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                    .overlay(
                        RoundedRectangle(cornerRadius: 14, style: .continuous)
                            .stroke(Color.black.opacity(0.08), lineWidth: 1)
                    )
                    Spacer()
                }

                // Main Card: Left Device + Right Gain & Guide
                HStack(alignment: .top, spacing: 28) {
                    // Left: Phone Device Card
                    VStack(spacing: 16) {
                        VStack(spacing: 6) {
                            Text(state.phoneName)
                                .font(.system(size: 15, weight: .semibold))
                            Text("iPhone 蓝牙 HFP 语音网关")
                                .font(.system(size: 12))
                                .foregroundStyle(.secondary)
                            HStack(spacing: 6) {
                                Circle()
                                    .fill(state.isPhonePaired ? Color.green : Color.orange)
                                    .frame(width: 8, height: 8)
                                Text(state.isPhonePaired ? "已配对 · \(state.phoneAddress)" : "未检测到配对凭证")
                                    .font(.system(size: 11))
                                    .foregroundStyle(.secondary)
                            }
                        }
                        .padding(14)
                        .frame(maxWidth: .infinity)
                        .background(Color.blue.opacity(0.07))
                        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 12, style: .continuous)
                                .stroke(Color.blue.opacity(0.35), lineWidth: 1)
                        )

                        // Visual iPhone illustration
                        ZStack {
                            RoundedRectangle(cornerRadius: 24, style: .continuous)
                                .fill(LinearGradient(colors: [Color(white: 0.96), Color(white: 0.90)], startPoint: .top, endPoint: .bottom))
                                .frame(width: 110, height: 210)
                                .overlay(
                                    RoundedRectangle(cornerRadius: 24, style: .continuous)
                                        .stroke(Color.black.opacity(0.12), lineWidth: 1.5)
                                )
                            VStack(spacing: 14) {
                                Capsule()
                                    .fill(Color.black.opacity(0.75))
                                    .frame(width: 38, height: 8)
                                Spacer()
                                Image(systemName: state.isPhonePaired ? "phone.connection.fill" : "iphone.slash")
                                    .font(.system(size: 30))
                                    .foregroundStyle(state.isPhonePaired ? .blue : .secondary)
                                Text(state.isPhonePaired ? "HFP 就绪" : "待配对")
                                    .font(.system(size: 11, weight: .medium))
                                    .foregroundStyle(.secondary)
                                Spacer()
                            }
                            .padding(.vertical, 14)
                            .frame(width: 110, height: 210)
                        }

                        Button {
                            state.refreshEnvironment()
                        } label: {
                            Label("立即重新检测", systemImage: "arrow.clockwise")
                                .frame(maxWidth: .infinity)
                        }
                        .buttonStyle(.bordered)
                        .tint(.blue)
                    }
                    .frame(width: 230)

                    // Right: Gain + 4-Step Guide
                    VStack(alignment: .leading, spacing: 18) {
                        // Gain slider
                        VStack(alignment: .leading, spacing: 6) {
                            HStack {
                                Text("通话音频增益")
                                    .font(.system(size: 14, weight: .semibold))
                                Spacer()
                                Text("\(Int(state.config.gainDb)) dB")
                                    .font(.system(size: 14, design: .monospaced))
                                    .foregroundStyle(.primary)
                            }
                            Slider(value: $state.config.gainDb, in: 0...18, step: 1) { _ in
                                state.saveConfig()
                            }
                            Text("0 dB 保持原始音量；数值越大对方听得越响，建议保持 4–8 dB 防止破音。")
                                .font(.system(size: 11))
                                .foregroundStyle(.secondary)
                        }

                        // Step-by-step Guide Box
                        VStack(alignment: .leading, spacing: 12) {
                            HStack(spacing: 8) {
                                Text("新手配置引导")
                                    .font(.system(size: 13, weight: .semibold))
                                Text("手机 + 电脑 4 步即用")
                                    .font(.system(size: 11, weight: .medium))
                                    .padding(.horizontal, 8)
                                    .padding(.vertical, 3)
                                    .background(Color.blue.opacity(0.1))
                                    .foregroundStyle(.blue)
                                    .clipShape(Capsule())
                            }

                            guideRow(
                                step: "0",
                                ok: state.isHFPilotInstalled,
                                title: state.isHFPilotInstalled ? "蓝牙底层驱动（HFPilot）：已安装" : "蓝牙底层驱动（HFPilot）：未安装（必装依赖）",
                                desc: state.isHFPilotInstalled
                                    ? "已检测到 /Applications/HFPilot.app，底层 skywalk-hfp 驱动就绪。"
                                    : "零硬件蓝牙外呼依赖开源项目 HFPilot 提供底层驱动与首次配对，点击下方按钮前往 GitHub 下载安装。"
                            )
                            HStack(spacing: 8) {
                                Link(destination: URL(string: "https://github.com/maratsarbasov/HFPilot/releases")!) {
                                    Label("下载 HFPilot 蓝牙驱动 (GitHub)", systemImage: "arrow.down.circle.fill")
                                        .font(.system(size: 11.5, weight: .medium))
                                }
                                .buttonStyle(.bordered)
                                .controlSize(.small)

                                Link(destination: URL(string: "https://github.com/maratsarbasov/HFPilot")!) {
                                    Label("查看开源主页", systemImage: "safari")
                                        .font(.system(size: 11.5))
                                }
                                .buttonStyle(.borderless)
                                .controlSize(.small)
                            }
                            .padding(.leading, 32)

                            guideRow(
                                step: "1",
                                ok: !state.isMacBluetoothOn,
                                title: "电脑端（Mac）：外呼前先关原生蓝牙",
                                desc: "点击上方「打开蓝牙设置」关闭原生蓝牙，把蓝牙芯片让给 CallPilot 底层驱动（外呼完再打开）。"
                            )
                            guideRow(
                                step: "2",
                                ok: state.isPhonePaired,
                                title: "手机端（iPhone）：保持蓝牙开启且已完成一次配对",
                                desc: state.isPhonePaired
                                    ? "已自动识别配对凭证（\(state.phoneName)），无需数据线，无线直连。"
                                    : "首次使用请打开 HFPilot 完成一次蓝牙配对，之后 CallPilot 自动复用凭证。"
                            )
                            guideRow(
                                step: "3",
                                ok: state.isTunnelAlive || state.config.provider == .edgeBroadcast,
                                title: "网络通道：\(state.tunnelStatusText)",
                                desc: "使用 Gemini Live 时建议开启 10808 极速隧道（140ms RTT）；使用 Edge-TTS / 通义千问 / 豆包可免代理直连。"
                            )
                            guideRow(
                                step: "4",
                                ok: state.hasApiKey || state.config.provider == .edgeBroadcast,
                                title: "模型与凭证：\(state.config.provider.title)",
                                desc: state.hasApiKey ? "已检测到可用 API Key，前往「拨号台」即可一键开打。" : "前往左侧「模型与音色」填入 API Key 或切换为免 Key 的本机广播模式。"
                            )
                        }
                        .padding(16)
                        .background(Color(white: 0.975))
                        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 12, style: .continuous)
                                .stroke(Color.black.opacity(0.05), lineWidth: 1)
                        )
                    }
                }
                .padding(24)
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
                .overlay(
                    RoundedRectangle(cornerRadius: 16, style: .continuous)
                        .stroke(Color.black.opacity(0.08), lineWidth: 1)
                )
            }
            .padding(24)
        }
        .background(Color(white: 0.985))
    }

    private func guideRow(step: String, ok: Bool, title: String, desc: String) -> some View {
        HStack(alignment: .top, spacing: 10) {
            ZStack {
                Circle()
                    .fill(ok ? Color.green.opacity(0.15) : Color.orange.opacity(0.15))
                    .frame(width: 22, height: 22)
                Image(systemName: ok ? "checkmark" : step)
                    .font(.system(size: 10, weight: .bold))
                    .foregroundStyle(ok ? .green : .orange)
            }
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.system(size: 12.5, weight: .semibold))
                Text(desc)
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
            }
        }
    }
}
