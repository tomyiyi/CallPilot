import SwiftUI
import AppKit

@main
struct CallPilotApp: App {
    @State private var state = AppState()

    var body: some Scene {
        WindowGroup {
            MainContentView(state: state)
                .frame(minWidth: 1080, idealWidth: 1180, minHeight: 680, idealHeight: 740)
                .preferredColorScheme(state.config.themeMode.preferredColorScheme)
        }
        .windowStyle(.titleBar)
        .windowToolbarStyle(.unifiedCompact)

        MenuBarExtra("灵犀外呼", systemImage: "phone.badge.waveform.fill") {
            Text(state.isCalling ? "通话中：\(state.dialNumber)" : (state.isPhonePaired && !state.isMacBluetoothOn ? "HFP 就绪 · \(state.phoneName)" : "蓝牙待释放"))
            Text("今日护栏：\(state.todayCallCount)/\(state.config.dailyCallLimit) 通")
            Divider()
            Button("打开灵犀外呼主窗口") {
                NSApp.activate()
            }
            if state.isMacBluetoothOn {
                Button("一键关闭 Mac 蓝牙") {
                    state.setBluetoothPower(false)
                }
            }
            Divider()
            Button("退出灵犀外呼") {
                NSApp.terminate(nil)
            }
        }
    }
}

struct MainContentView: View {
    @Bindable var state: AppState
    private static let cachedLogo: NSImage? = {
        if let path = Bundle.main.path(forResource: "logo", ofType: "png"),
           let img = NSImage(contentsOfFile: path) {
            return img
        }
        return NSImage(named: "AppIcon")
    }()

    private var theme: CallPilotThemeMode { state.config.themeMode }

    var body: some View {
        HStack(spacing: 0) {
            // Left Sidebar（100% 保留原版 6 大 Tab + 新增 v2.0 品牌 Icon / 3 套主题切换 / 极简硬件状态胶囊）
            VStack(spacing: 6) {
                HStack(spacing: 9) {
                    if let logo = Self.cachedLogo {
                        Image(nsImage: logo)
                            .resizable()
                            .interpolation(.high)
                            .frame(width: 36, height: 36)
                            .clipShape(RoundedRectangle(cornerRadius: 9, style: .continuous))
                            .shadow(color: .black.opacity(0.18), radius: 5, y: 2)
                    } else {
                        Image(systemName: "phone.badge.waveform.fill")
                            .font(.system(size: 26))
                            .foregroundStyle(theme.accent)
                    }
                    VStack(alignment: .leading, spacing: 1) {
                        Text("灵犀外呼")
                            .font(.system(size: 14, weight: .bold))
                            .foregroundStyle(.primary)
                        Text("CallPilot v4.0")
                            .font(.system(size: 10, weight: .medium))
                            .foregroundStyle(.secondary)
                    }
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 12)
                .padding(.top, 14)
                .padding(.bottom, 10)

                Divider().opacity(0.45).padding(.horizontal, 10).padding(.bottom, 4)

                ForEach(NavTab.allCases) { tab in
                    let isSelected = state.selectedTab == tab
                    Button {
                        state.selectedTab = tab
                    } label: {
                        HStack(spacing: 9) {
                            Image(systemName: tab.icon)
                                .font(.system(size: 14, weight: isSelected ? .semibold : .regular))
                                .frame(width: 18)
                            Text(tab.rawValue)
                                .font(.system(size: 12.5, weight: isSelected ? .semibold : .medium))
                            Spacer(minLength: 0)
                        }
                        .padding(.horizontal, 10)
                        .padding(.vertical, 8.5)
                        .foregroundStyle(isSelected ? theme.accent : Color.primary.opacity(0.76))
                        .background(isSelected ? theme.accent.opacity(0.12) : Color.clear)
                        .clipShape(RoundedRectangle(cornerRadius: 9, style: .continuous))
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .padding(.horizontal, 9)
                }

                Spacer()

                // 极简硬件/链路单行状态胶囊（点击直达设备与引导）
                Button {
                    state.selectedTab = .setup
                } label: {
                    HStack(spacing: 6) {
                        Circle()
                            .fill(state.isPhonePaired && !state.isMacBluetoothOn ? Color.green : Color.orange)
                            .frame(width: 7, height: 7)
                        Text(state.isPhonePaired ? state.phoneName : "待配对 iPhone")
                            .font(.system(size: 11, weight: .medium))
                            .lineLimit(1)
                        Spacer(minLength: 0)
                        if state.isTunnelAlive {
                            Text("10808")
                                .font(.system(size: 9.5, weight: .semibold, design: .monospaced))
                                .foregroundStyle(.green)
                        }
                    }
                    .padding(.horizontal, 9)
                    .padding(.vertical, 7)
                    .background(theme.cardBg)
                    .overlay(RoundedRectangle(cornerRadius: 9, style: .continuous).stroke(theme.line, lineWidth: 1))
                    .clipShape(RoundedRectangle(cornerRadius: 9, style: .continuous))
                }
                .buttonStyle(.plain)
                .padding(.horizontal, 9)

                // 3 套原生 UED 主题切换器（Liquid Glass / 瑞士暖纸 / 深空暗黑）
                HStack(spacing: 3) {
                    ForEach(CallPilotThemeMode.allCases) { mode in
                        let active = theme == mode
                        Button {
                            state.config.themeMode = mode
                            state.saveConfig()
                        } label: {
                            Text(mode.label)
                                .font(.system(size: 10.5, weight: active ? .semibold : .medium))
                                .frame(maxWidth: .infinity)
                                .padding(.vertical, 5)
                                .background(active ? theme.accent : Color.clear)
                                .foregroundStyle(active ? Color.white : Color.secondary)
                                .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(3)
                .background(theme.recessedBg)
                .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                .padding(.horizontal, 9)
                .padding(.bottom, 12)
            }
            .frame(width: 158)
            .background(theme.sidebarBg)
            .overlay(alignment: .trailing) {
                Rectangle().fill(theme.line).frame(width: 1)
            }

            // Right Detail Area（全部 6 个页面完整保留）
            Group {
                switch state.selectedTab {
                case .setup:
                    SetupView(state: state)
                case .dialer:
                    DialerView(state: state)
                case .batch:
                    BatchView(state: state)
                case .toolkit:
                    ToolkitView(state: state)
                case .models:
                    ModelsView(state: state)
                case .records:
                    RecordsView(state: state)
                case .about:
                    AboutView(state: state)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(theme.canvasBg)
        }
    }
}
