import SwiftUI
import AppKit

@main
struct CallPilotApp: App {
    @State private var state = AppState()

    var body: some Scene {
        WindowGroup {
            MainContentView(state: state)
                .frame(minWidth: 920, minHeight: 620)
                .preferredColorScheme(.light)
        }
        .windowStyle(.titleBar)
        .windowToolbarStyle(.unifiedCompact)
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

    var body: some View {
        HStack(spacing: 0) {
            // Left Sidebar (Inspired by 遥控搭子)
            VStack(spacing: 8) {
                VStack(spacing: 6) {
                    if let logo = Self.cachedLogo {
                        Image(nsImage: logo)
                            .resizable()
                            .interpolation(.high)
                            .frame(width: 48, height: 48)
                            .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                    } else {
                        Image(systemName: "phone.badge.waveform.fill")
                            .font(.system(size: 32))
                            .foregroundStyle(.blue)
                    }
                    Text("灵犀外呼")
                        .font(.system(size: 13, weight: .bold))
                        .foregroundStyle(.primary)
                }
                .padding(.top, 14)
                .padding(.bottom, 10)

                ForEach(NavTab.allCases) { tab in
                    let isSelected = state.selectedTab == tab
                    Button {
                        state.selectedTab = tab
                    } label: {
                        VStack(spacing: 5) {
                            Image(systemName: tab.icon)
                                .font(.system(size: 18, weight: isSelected ? .semibold : .regular))
                            Text(tab.rawValue)
                                .font(.system(size: 11.5, weight: isSelected ? .semibold : .regular))
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 10)
                        .foregroundStyle(isSelected ? Color.blue : Color.primary.opacity(0.72))
                        .background(isSelected ? Color.blue.opacity(0.10) : Color.clear)
                        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .padding(.horizontal, 10)
                }
                Spacer()
            }
            .frame(width: 118)
            .background(Color.white)
            .overlay(alignment: .trailing) {
                Rectangle().fill(Color.black.opacity(0.06)).frame(width: 1)
            }

            // Right Detail Area
            Group {
                switch state.selectedTab {
                case .setup:
                    SetupView(state: state)
                case .dialer:
                    DialerView(state: state)
                case .batch:
                    BatchView(state: state)
                case .models:
                    ModelsView(state: state)
                case .records:
                    RecordsView(state: state)
                case .about:
                    AboutView(state: state)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }
}
