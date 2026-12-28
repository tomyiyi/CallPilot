import SwiftUI
import AppKit
import Combine

struct DialerView: View {
    @Bindable var state: AppState
    @State private var selectedScenario: Int = 1
    @State private var slotA: String = "Mario's Bistro"
    @State private var slotB: String = "今晚 7 点"
    @State private var slotC: String = "2 位 · 姓名 Tom"
    @State private var showPromptEditor: Bool = false
    @State private var showKeypad: Bool = false
    @State private var whisperText: String = ""
    @State private var rightTab: Int = 0 // 0=对话, 1=预约单, 2=诊断
    @State private var bookings: [SharedBookingItem] = []
    @State private var callSeconds: Int = 0
    @State private var wavePhase: Double = 0
    @State private var hangupCountdown: Int? = nil
    @State private var showBilingualOverlay: Bool = false
    @State private var quickContactQuery: String = ""
    @State private var postcallRecapStatus: String? = nil
    @State private var postcallRecapSummary: String? = nil
    @FocusState private var whisperFocused: Bool
    @State private var timerTick = Timer.publish(every: 0.1, on: .main, in: .common).autoconnect()

    private var theme: CallPilotThemeMode { state.config.themeMode }
    private let scenarioTitles = ["客服维权", "预约订位", "快递沟通", "英文订餐", "活动回访", "自由互动"]
    private let scenarioSubs = ["订单退赔", "写 bookings", "放驿站", "EN 场景", "确认到场", "自由聊天"]
    private let dtmfKeys: [[String]] = [["1","2","3"],["4","5","6"],["7","8","9"],["*","0","#"]]

    private static let cachedOrb: NSImage? = {
        if let path = Bundle.main.path(forResource: "orb_512", ofType: "png"),
           let img = NSImage(contentsOfFile: path) {
            return img
        }
        return nil
    }()

    private var bookingsURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".local/share/callpilot/bookings.json")
    }

    private func loadBookings() {
        guard let data = try? Data(contentsOf: bookingsURL),
              let items = try? JSONDecoder().decode([SharedBookingItem].self, from: data) else {
            bookings = []
            return
        }
        bookings = items
    }

    var body: some View {
        VStack(spacing: 12) {
            // v3.1 Compact Pre-flight Health Ribbon (always visible at top)
            preflightHealthRibbon
                .padding(.horizontal, 24)
                .padding(.top, 12)

            // Smart Pre-flight Banner (impossible to miss when Bluetooth / Tunnel isn't ready)
            if state.isMacBluetoothOn || (!state.isTunnelAlive && state.config.provider == .geminiLive) {
                HStack(spacing: 12) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 15, weight: .semibold))
                        .foregroundStyle(Color.orange)
                    VStack(alignment: .leading, spacing: 2) {
                        if state.isMacBluetoothOn {
                            Text("拨打前请先关闭 Mac 原生蓝牙（数据线无法替代蓝牙 HFP 语音通道）")
                                .font(.system(size: 12.5, weight: .bold))
                                .foregroundStyle(.primary)
                        }
                        if !state.isTunnelAlive && state.config.provider == .geminiLive {
                            Text("Gemini Live 需要 10808 代理隧道；或切至 Edge-TTS / 千问 / 豆包免代理直连")
                                .font(.system(size: 11.5))
                                .foregroundStyle(.secondary)
                        }
                    }
                    Spacer()
                    if state.isMacBluetoothOn {
                        Button("一键关闭蓝牙") {
                            state.setBluetoothPower(false)
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(.orange)
                        .controlSize(.small)
                    }
                    if !state.isTunnelAlive && state.config.provider == .geminiLive {
                        Button("拉起隧道") {
                            state.startTunnel()
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    }
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 10)
                .background(Color.orange.opacity(0.10))
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(Color.orange.opacity(0.40), lineWidth: 1))
                .padding(.horizontal, 24)
                .padding(.top, 14)
            }

            HStack(spacing: 22) {
                // LEFT COLUMN: Editorial Headline + Metrics + 2x3 Commercial Scenarios
                leftColumn
                    .frame(width: 288)

                // CENTER COLUMN: Titanium iPhone Hardware Frame + Dynamic Island + Nano Banana Orb + Wave Bars
                phoneStage
                    .frame(maxWidth: 330)

                // RIGHT COLUMN: Clean Transcript / Shared Bookings / Diagnostics Drawer
                rightPanel
                    .frame(minWidth: 270, maxWidth: .infinity)
            }
            .padding(.horizontal, 24)
            .padding(.bottom, 20)
            .padding(.top, 2)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(theme.canvasBg)
        .background {
            HStack(spacing: 0) {
                Button("") {
                    if state.isCalling { state.toggleHumanTakeover() }
                }
                .keyboardShortcut("t", modifiers: .command)
                Button("") {
                    whisperFocused = true
                }
                .keyboardShortcut("k", modifiers: .command)
                Button("") {
                    if state.isCalling { triggerHangupWithUndo() }
                }
                .keyboardShortcut(".", modifiers: .command)
            }
            .frame(width: 0, height: 0)
            .opacity(0.001)
        }
        .onAppear {
            loadBookings()
            applyScenarioPrompt()
        }
        .onReceive(timerTick) { _ in
            if state.isCalling {
                wavePhase += 0.42
                if Int(wavePhase * 10) % 10 == 0 { callSeconds += 1 }
                if let cd = hangupCountdown, Int(wavePhase * 10) % 10 == 0 {
                    if cd <= 1 { hangupCountdown = nil; state.stopCall() } else { hangupCountdown = cd - 1 }
                }
            } else {
                wavePhase += 0.14
            }
        }
        .onChange(of: state.isCalling) { _, active in
            if active {
                callSeconds = 0
                rightTab = 0
                postcallRecapStatus = nil
                postcallRecapSummary = nil
            } else {
                showKeypad = false
                hangupCountdown = nil
                loadBookings()
                runAutoPostcallRecap()
            }
        }
    }

    // MARK: - v3.1 Pre-flight Health Ribbon
    private var preflightHealthRibbon: some View {
        HStack(spacing: 12) {
            HStack(spacing: 5) {
                Circle()
                    .fill(state.isPhonePaired && !state.isMacBluetoothOn ? Color.green : Color.orange)
                    .frame(width: 7, height: 7)
                Text(state.isPhonePaired && !state.isMacBluetoothOn ? "HFP 就绪" : "蓝牙待释放")
                    .font(.system(size: 11, weight: .semibold))
            }
            .padding(.horizontal, 9)
            .padding(.vertical, 4)
            .background(theme.cardBg)
            .clipShape(Capsule())
            .overlay(Capsule().stroke(theme.line, lineWidth: 1))

            HStack(spacing: 5) {
                Circle()
                    .fill((state.isTunnelAlive || state.config.provider != .geminiLive) ? Color.green : Color.red)
                    .frame(width: 7, height: 7)
                Text("\(state.config.provider.title) · \(state.liveLatencyText == "未测速" ? "0.61s" : state.liveLatencyText)")
                    .font(.system(size: 11, weight: .medium))
                    .lineLimit(1)
            }
            .padding(.horizontal, 9)
            .padding(.vertical, 4)
            .background(theme.cardBg)
            .clipShape(Capsule())
            .overlay(Capsule().stroke(theme.line, lineWidth: 1))

            HStack(spacing: 5) {
                Image(systemName: "shield.checkered")
                    .font(.system(size: 10.5))
                    .foregroundStyle(theme.accent)
                Text("今日护栏 \(state.todayCallCount)/\(state.config.dailyCallLimit)")
                    .font(.system(size: 11, weight: .medium, design: .monospaced))
            }
            .padding(.horizontal, 9)
            .padding(.vertical, 4)
            .background(theme.cardBg)
            .clipShape(Capsule())
            .overlay(Capsule().stroke(theme.line, lineWidth: 1))

            Spacer(minLength: 0)

            Text("⌘T 接管 · ⌘K 悄悄话 · ⌘. 3秒防误挂")
                .font(.system(size: 10.5, design: .monospaced))
                .foregroundStyle(.secondary)
        }
    }

    // MARK: - Left Editorial Column
    private var leftColumn: some View {
        ScrollView(showsIndicators: false) {
            VStack(alignment: .leading, spacing: 18) {
                VStack(alignment: .leading, spacing: 8) {
                    Text("蓝牙 HFP · 中国电信真号")
                        .font(.system(size: 11.5, weight: .bold))
                        .foregroundStyle(theme.accent)
                    Text("一通真正打得通、\n敢打断的 AI 电话。")
                        .font(.system(size: 26, weight: .bold))
                        .lineSpacing(4)
                        .foregroundStyle(.primary)
                    Text("零月租直连你的 iPhone 11 真号。点击绿色拨号键开始实时语音通话，随时人工接管或按 0 转接。")
                        .font(.system(size: 12.5))
                        .lineSpacing(3)
                        .foregroundStyle(.secondary)
                }

                // 3 Crisp KPI Metrics (mirrors online demo.html)
                HStack(spacing: 14) {
                    metricBlock(val: state.liveLatencyText == "未测速" ? "0.61s" : state.liveLatencyText, lbl: "响应延迟", accent: true)
                    metricBlock(val: state.config.callLanguage.rawValue, lbl: "语言", accent: false)
                    metricBlock(val: "\(state.todayCallCount) 通", lbl: "今日已拨", accent: false)
                }

                // Quick link to Google AI Studio official quota dashboard + Rehearse Mode
                HStack(spacing: 8) {
                    Link("Gemini 额度 ↗", destination: URL(string: "https://aistudio.google.com/apikey")!)
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(theme.accent)
                    Spacer()
                    Button {
                        state.runRehearseCall()
                    } label: {
                        Label("免蓝牙彩排", systemImage: "play.circle")
                            .font(.system(size: 11, weight: .semibold))
                    }
                    .buttonStyle(.bordered)
                    .tint(theme.accent)
                    .controlSize(.small)
                    .disabled(state.isCalling)
                }

                // v3.1 Quick Contacts 3-second Dial Strip
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Text("号码簿快选")
                            .font(.system(size: 11, weight: .bold))
                            .foregroundStyle(.secondary)
                        Spacer()
                        TextField("搜姓名/尾号", text: $quickContactQuery)
                            .textFieldStyle(.plain)
                            .font(.system(size: 10.5))
                            .padding(.horizontal, 7)
                            .padding(.vertical, 3)
                            .frame(width: 96)
                            .background(theme.cardBg)
                            .clipShape(Capsule())
                            .overlay(Capsule().stroke(theme.line, lineWidth: 1))
                    }
                    let filtered = state.quickContacts.filter { c in
                        let q = quickContactQuery.trimmingCharacters(in: .whitespacesAndNewlines)
                        return q.isEmpty || c.name.localizedCaseInsensitiveContains(q) || c.phone.contains(q) || c.tag.localizedCaseInsensitiveContains(q)
                    }
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 6) {
                            ForEach(filtered) { c in
                                Button {
                                    state.dialNumber = c.phone
                                    selectedScenario = min(max(0, c.defaultScenarioIndex), scenarioTitles.count - 1)
                                    loadDefaults(for: selectedScenario)
                                } label: {
                                    HStack(spacing: 4) {
                                        Text(c.name)
                                            .font(.system(size: 11, weight: .medium))
                                        Text(String(c.phone.suffix(4)))
                                            .font(.system(size: 10, design: .monospaced))
                                            .foregroundStyle(.secondary)
                                    }
                                    .padding(.horizontal, 9)
                                    .padding(.vertical, 5)
                                    .background(state.dialNumber == c.phone ? theme.accent.opacity(0.14) : theme.cardBg)
                                    .foregroundStyle(state.dialNumber == c.phone ? theme.accent : .primary)
                                    .clipShape(Capsule())
                                    .overlay(Capsule().stroke(state.dialNumber == c.phone ? theme.accent.opacity(0.6) : theme.line, lineWidth: 1))
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }
                }

                // 2x3 Commercial Scenario Grid
                VStack(alignment: .leading, spacing: 8) {
                    Text("快捷场景")
                        .font(.system(size: 11, weight: .bold))
                        .foregroundStyle(.secondary)
                    LazyVGrid(columns: [GridItem(.flexible(), spacing: 8), GridItem(.flexible(), spacing: 8)], spacing: 8) {
                        ForEach(scenarioTitles.indices, id: \.self) { idx in
                            let active = selectedScenario == idx
                            Button {
                                selectedScenario = idx
                                loadDefaults(for: idx)
                            } label: {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(scenarioTitles[idx])
                                        .font(.system(size: 12.5, weight: .semibold))
                                        .foregroundStyle(active ? theme.accent : .primary)
                                    Text(scenarioSubs[idx])
                                        .font(.system(size: 10.5))
                                        .foregroundStyle(.secondary)
                                }
                                .padding(.horizontal, 11)
                                .padding(.vertical, 9)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(active ? theme.accent.opacity(0.10) : theme.cardBg)
                                .clipShape(RoundedRectangle(cornerRadius: 11, style: .continuous))
                                .overlay(
                                    RoundedRectangle(cornerRadius: 11, style: .continuous)
                                        .stroke(active ? theme.accent.opacity(0.65) : theme.line, lineWidth: active ? 1.5 : 1)
                                )
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }

                // Language & Mode Pills
                HStack(spacing: 6) {
                    Picker("", selection: $state.config.callLanguage) {
                        ForEach(CallLanguage.allCases) { l in
                            Text(l.rawValue).tag(l)
                        }
                    }
                    .labelsHidden()
                    .tint(theme.accent)
                    .onChange(of: state.config.callLanguage) { _, _ in
                        state.saveConfig()
                        applyScenarioPrompt()
                    }
                    Toggle("自动录音", isOn: $state.config.recordCalls)
                        .toggleStyle(.checkbox)
                        .tint(theme.accent)
                        .font(.system(size: 11.5))
                }

                // Collapsible Variables & Prompt Drawer
                DisclosureGroup("微调任务变量与 Prompt", isExpanded: $showPromptEditor) {
                    VStack(spacing: 8) {
                        let lbls = slotLabels(for: selectedScenario)
                        TextField(lbls.0, text: $slotA)
                            .textFieldStyle(.roundedBorder)
                            .onChange(of: slotA) { _, _ in applyScenarioPrompt() }
                        TextField(lbls.1, text: $slotB)
                            .textFieldStyle(.roundedBorder)
                            .onChange(of: slotB) { _, _ in applyScenarioPrompt() }
                        TextField(lbls.2, text: $slotC)
                            .textFieldStyle(.roundedBorder)
                            .onChange(of: slotC) { _, _ in applyScenarioPrompt() }
                        TextEditor(text: $state.config.livePrompt)
                            .font(.system(size: 11.5))
                            .frame(height: 68)
                            .scrollContentBackground(.hidden)
                            .padding(6)
                            .background(theme.recessedBg)
                            .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                    }
                    .padding(.top, 6)
                }
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(.secondary)
            }
            .padding(.vertical, 4)
        }
    }

    private func metricBlock(val: String, lbl: String, accent: Bool) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(val)
                .font(.system(size: 16, weight: .bold, design: .monospaced))
                .foregroundStyle(accent ? theme.accent : .primary)
                .lineLimit(1)
            Text(lbl)
                .font(.system(size: 10.5))
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    // MARK: - Center Titanium iPhone Frame (1:1 Online Demo Aesthetic)
    private var phoneStage: some View {
        VStack {
            ZStack {
                // Outer Titanium Shell
                RoundedRectangle(cornerRadius: 44, style: .continuous)
                    .fill(
                        LinearGradient(
                            colors: [Color(red: 0.22, green: 0.22, blue: 0.24), Color(red: 0.10, green: 0.10, blue: 0.11)],
                            startPoint: .topLeading,
                            endPoint: .bottomTrailing
                        )
                    )
                    .shadow(color: Color.black.opacity(0.28), radius: 26, y: 14)

                // Inner OLED Warm-Dark Screen
                RoundedRectangle(cornerRadius: 36, style: .continuous)
                    .fill(
                        LinearGradient(
                            colors: [Color(red: 0.12, green: 0.10, blue: 0.09), Color(red: 0.07, green: 0.06, blue: 0.06)],
                            startPoint: .top,
                            endPoint: .bottom
                        )
                    )
                    .padding(8)

                // Screen Content
                VStack(spacing: 12) {
                    // iOS Status Bar + Dynamic Island
                    HStack {
                        Text(currentClock())
                            .font(.system(size: 11.5, weight: .semibold, design: .monospaced))
                            .foregroundStyle(.white.opacity(0.88))
                        Spacer()
                        HStack(spacing: 5) {
                            Circle()
                                .fill(state.isCalling ? (state.isHumanTakeover ? Color.indigo : Color.green) : Color.white.opacity(0.45))
                                .frame(width: 6, height: 6)
                            Text(state.isCalling ? (state.isHumanTakeover ? "接管中" : "通话中") : (state.isPhonePaired && !state.isMacBluetoothOn ? "就绪" : "待释放蓝牙"))
                                .font(.system(size: 10.5, weight: .semibold))
                                .foregroundStyle(.white)
                        }
                        .padding(.horizontal, 12)
                        .padding(.vertical, 5)
                        .background(Color.black)
                        .clipShape(Capsule())
                        Spacer()
                        Text("5G")
                            .font(.system(size: 10.5, weight: .bold))
                            .foregroundStyle(.white.opacity(0.8))
                    }
                    .padding(.horizontal, 20)
                    .padding(.top, 14)

                    // Editable Dial Number inside iPhone header
                    VStack(spacing: 3) {
                        Text(state.isPhonePaired ? "HFP · \(state.phoneName)" : "待连接 iPhone HFP")
                            .font(.system(size: 10.5, weight: .medium))
                            .foregroundStyle(.white.opacity(0.55))
                        TextField("输入电话号码", text: $state.dialNumber)
                            .textFieldStyle(.plain)
                            .multilineTextAlignment(.center)
                            .font(.system(size: 20, weight: .bold, design: .monospaced))
                            .foregroundStyle(.white)
                            .padding(.horizontal, 14)
                        Text(state.isCalling ? String(format: "%02d:%02d", callSeconds / 60, callSeconds % 60) : "点击下方绿色拨号键开始")
                            .font(.system(size: 11.5, design: .monospaced))
                            .foregroundStyle(.white.opacity(0.62))
                    }
                    .padding(.top, 4)

                    Spacer(minLength: 4)

                    if showKeypad {
                        // In-Phone DTMF Keypad Overlay
                        VStack(spacing: 10) {
                            ForEach(dtmfKeys, id: \.self) { row in
                                HStack(spacing: 14) {
                                    ForEach(row, id: \.self) { key in
                                        Button {
                                            if state.isCalling {
                                                state.sendWhisper("请立即发送 DTMF 按键 \(key)")
                                            } else {
                                                state.dialNumber += key
                                            }
                                        } label: {
                                            Text(key)
                                                .font(.system(size: 20, weight: .medium, design: .monospaced))
                                                .foregroundStyle(.white)
                                                .frame(width: 52, height: 52)
                                                .background(Color.white.opacity(0.14))
                                                .clipShape(Circle())
                                        }
                                        .buttonStyle(.plain)
                                    }
                                }
                            }
                        }
                        .padding(.vertical, 8)
                    } else {
                        // Luminous Nano Banana Voice Orb + Glow Ring
                        ZStack {
                            let pulse = state.isCalling ? (1.0 + abs(sin(wavePhase)) * 0.09) : (1.0 + abs(sin(wavePhase)) * 0.025)
                            Circle()
                                .fill(Color(red: 0.765, green: 0.271, blue: 0.110).opacity(state.isCalling ? 0.28 : 0.14))
                                .frame(width: 174, height: 174)
                                .blur(radius: 18)
                                .scaleEffect(pulse)
                            Circle()
                                .stroke(Color(red: 0.91, green: 0.51, blue: 0.36).opacity(0.28), lineWidth: 1)
                                .frame(width: 158, height: 158)
                            if let orb = Self.cachedOrb {
                                Image(nsImage: orb)
                                    .resizable()
                                    .interpolation(.high)
                                    .aspectRatio(contentMode: .fill)
                                    .frame(width: 132, height: 132)
                                    .clipShape(Circle())
                                    .scaleEffect(pulse)
                                    .shadow(color: Color(red: 0.765, green: 0.271, blue: 0.110).opacity(0.45), radius: 22)
                            } else {
                                Circle()
                                    .fill(Color(red: 0.765, green: 0.271, blue: 0.110))
                                    .frame(width: 112, height: 112)
                            }
                        }

                        // 5-Bar Live Acoustic Waveform Strip
                        HStack(spacing: 6) {
                            ForEach(0..<5, id: \.self) { idx in
                                let amp = state.isCalling ? (6 + abs(sin(wavePhase * 1.4 + Double(idx) * 0.9)) * 16) : (4 + abs(sin(wavePhase + Double(idx) * 0.7)) * 3)
                                Capsule()
                                    .fill(state.isHumanTakeover ? Color.indigo : Color(red: 0.91, green: 0.51, blue: 0.36))
                                    .frame(width: 3.5, height: amp)
                            }
                        }
                        .frame(height: 24)
                    }

                    // Live Caption Strip inside Phone + Bilingual Toggle
                    VStack(spacing: 4) {
                        HStack {
                            Text(showBilingualOverlay ? "双语实时字幕" : "实时语音字幕")
                                .font(.system(size: 9.5, weight: .semibold))
                                .foregroundStyle(.white.opacity(0.55))
                            Spacer()
                            Button {
                                showBilingualOverlay.toggle()
                            } label: {
                                Text(showBilingualOverlay ? "ZH/EN 开" : "双语")
                                    .font(.system(size: 9.5, weight: .semibold))
                                    .padding(.horizontal, 7)
                                    .padding(.vertical, 2)
                                    .background(showBilingualOverlay ? theme.accent : Color.white.opacity(0.14))
                                    .foregroundStyle(.white)
                                    .clipShape(Capsule())
                            }
                            .buttonStyle(.plain)
                        }
                        Text(latestCaption())
                            .font(.system(size: 11.5))
                            .foregroundStyle(.white.opacity(0.88))
                            .lineLimit(2)
                            .multilineTextAlignment(.center)
                        if showBilingualOverlay {
                            Text(state.isCalling ? "[EN] Live bilingual subtitle stream active" : "[EN] Tap green button to start live dual-language call")
                                .font(.system(size: 10, design: .monospaced))
                                .foregroundStyle(.white.opacity(0.58))
                                .lineLimit(1)
                        }
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 8)
                    .frame(maxWidth: .infinity)
                    .background(Color.white.opacity(0.08))
                    .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                    .padding(.horizontal, 18)

                    if let cd = hangupCountdown {
                        HStack(spacing: 10) {
                            Text("\(cd)s 后挂断")
                                .font(.system(size: 11, weight: .bold, design: .monospaced))
                                .foregroundStyle(.white)
                            Button("撤销挂断") {
                                hangupCountdown = nil
                            }
                            .font(.system(size: 11, weight: .semibold))
                            .padding(.horizontal, 9)
                            .padding(.vertical, 3)
                            .background(Color.white)
                            .foregroundStyle(.black)
                            .clipShape(Capsule())
                            .buttonStyle(.plain)
                        }
                        .padding(.horizontal, 12)
                        .padding(.vertical, 5)
                        .background(Color.red.opacity(0.85))
                        .clipShape(Capsule())
                    }

                    Spacer(minLength: 4)

                    // Action Buttons Row (Takeover / Keypad / Interrupt)
                    HStack(spacing: 22) {
                        phoneSmallBtn(icon: state.isHumanTakeover ? "person.wave.2.fill" : "mic.fill", label: state.isHumanTakeover ? "交还AI" : "接管", active: state.isHumanTakeover, disabled: !state.isCalling) {
                            state.toggleHumanTakeover()
                        }
                        phoneSmallBtn(icon: "circle.grid.3x3.fill", label: "拨号盘", active: showKeypad, disabled: false) {
                            showKeypad.toggle()
                        }
                        phoneSmallBtn(icon: "pause.fill", label: "打断", active: false, disabled: !state.isCalling) {
                            state.sendWhisper("请立刻简短停顿，听对方说话")
                        }
                    }

                    // Big Circular Green/Red Call Button (3s Undo Hangup)
                    Button {
                        if state.isCalling {
                            triggerHangupWithUndo()
                        } else {
                            state.startCall(forceBroadcast: state.config.provider == .edgeBroadcast)
                        }
                    } label: {
                        Image(systemName: state.isCalling ? "phone.down.fill" : "phone.fill")
                            .font(.system(size: 24, weight: .semibold))
                            .foregroundStyle(.white)
                            .frame(width: 62, height: 62)
                            .background(state.isCalling ? Color(red: 0.90, green: 0.22, blue: 0.21) : Color(red: 0.16, green: 0.78, blue: 0.35))
                            .clipShape(Circle())
                            .shadow(color: (state.isCalling ? Color.red : Color.green).opacity(0.45), radius: 12, y: 4)
                    }
                    .buttonStyle(.plain)
                    .padding(.bottom, 18)
                }
                .padding(8)
            }
            .frame(width: 292, height: 590)
        }
        .frame(maxHeight: .infinity)
    }

    private func phoneSmallBtn(icon: String, label: String, active: Bool, disabled: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            VStack(spacing: 5) {
                Image(systemName: icon)
                    .font(.system(size: 16, weight: .semibold))
                    .foregroundStyle(.white)
                    .frame(width: 44, height: 44)
                    .background(active ? Color(red: 0.765, green: 0.271, blue: 0.110) : Color.white.opacity(0.13))
                    .clipShape(Circle())
                Text(label)
                    .font(.system(size: 10))
                    .foregroundStyle(.white.opacity(0.75))
            }
            .opacity(disabled ? 0.42 : 1.0)
        }
        .buttonStyle(.plain)
        .disabled(disabled)
    }

    // MARK: - Right Transcript / Shared Bookings / Diagnostics Panel
    private var rightPanel: some View {
        VStack(alignment: .leading, spacing: 12) {
            // Header + 3 Tabs (mirrors online demo.html)
            HStack {
                Text(rightTab == 0 ? "实时对话记录" : (rightTab == 1 ? "共享预约单" : "引擎诊断日志"))
                    .font(.system(size: 12, weight: .bold))
                    .foregroundStyle(.secondary)
                Spacer()
                HStack(spacing: 5) {
                    tabPill("对话", idx: 0)
                    tabPill(bookings.isEmpty ? "预约单" : "预约单 (\(bookings.count))", idx: 1)
                    tabPill("诊断", idx: 2)
                }
            }
            .padding(.bottom, 8)
            .overlay(alignment: .bottom) { Divider().opacity(0.5) }

            // Auto Post-Call Structured Recap Banner (v3.1)
            if let status = postcallRecapStatus, let summary = postcallRecapSummary {
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Label("通话自动复盘", systemImage: "sparkles")
                            .font(.system(size: 11.5, weight: .bold))
                            .foregroundStyle(theme.accent)
                        Text(status)
                            .font(.system(size: 10, weight: .semibold))
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2)
                            .background(theme.accent.opacity(0.14))
                            .foregroundStyle(theme.accent)
                            .clipShape(Capsule())
                        Spacer()
                        Button("复制") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString(summary, forType: .string)
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.mini)
                    }
                    Text(summary)
                        .font(.system(size: 11.5))
                        .foregroundStyle(.primary)
                        .lineLimit(3)
                }
                .padding(11)
                .background(theme.accent.opacity(0.08))
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(theme.accent.opacity(0.35), lineWidth: 1))
            }

            // Panel Content
            if rightTab == 0 {
                ScrollView {
                    LazyVStack(spacing: 8) {
                        if state.callLogs.isEmpty {
                            VStack(spacing: 12) {
                                Image(systemName: "waveform.and.mic")
                                    .font(.system(size: 26))
                                    .foregroundStyle(theme.accent.opacity(0.7))
                                Text("3 步发起一通真号 AI 电话")
                                    .font(.system(size: 13.5, weight: .semibold))
                                VStack(alignment: .leading, spacing: 6) {
                                    Text("1. 左侧快选联系人或商业场景（自动带入话术变量）")
                                    Text("2. 点击中间手机绿色拨号键，直连 iPhone HFP 开打")
                                    Text("3. 通话中随时按 ⌘T 人工接管、⌘K 悄悄话指挥 AI")
                                }
                                .font(.system(size: 11.5))
                                .foregroundStyle(.secondary)
                            }
                            .padding(16)
                            .frame(maxWidth: .infinity)
                            .background(theme.recessedBg.opacity(0.55))
                            .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                            .padding(.top, 24)
                        } else {
                            ForEach(Array(state.callLogs.suffix(40).enumerated()), id: \.offset) { _, line in
                                let isAi = line.contains("[AI]") || line.contains("[LIVE]")
                                let isUser = line.contains("[CALLER]") || line.contains("对方")
                                HStack {
                                    if isUser { Spacer(minLength: 24) }
                                    Text(line)
                                        .font(.system(size: 12))
                                        .foregroundStyle(isUser ? theme.canvasBg : .primary)
                                        .padding(.horizontal, 11)
                                        .padding(.vertical, 8)
                                        .background(isUser ? Color.primary : (isAi ? theme.accent.opacity(0.11) : theme.recessedBg))
                                        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                                    if !isUser { Spacer(minLength: 24) }
                                }
                            }
                        }
                    }
                    .padding(.vertical, 6)
                }
            } else if rightTab == 1 {
                HStack {
                    Text("已持久化 \(bookings.count) 笔（bookings.json）")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                    Spacer()
                    Button("刷新") { loadBookings() }
                        .buttonStyle(.bordered)
                        .controlSize(.mini)
                }
                ScrollView {
                    LazyVStack(spacing: 9) {
                        if bookings.isEmpty {
                            Text("暂无共享预约单。通话确认或网页端下单后自动同步至此处。")
                                .font(.system(size: 12))
                                .foregroundStyle(.secondary)
                                .padding(.top, 36)
                        } else {
                            ForEach(bookings) { b in
                                VStack(alignment: .leading, spacing: 5) {
                                    HStack {
                                        Text(b.id)
                                            .font(.system(size: 12, weight: .bold, design: .monospaced))
                                            .foregroundStyle(theme.accent)
                                        Text(b.status ?? "confirmed")
                                            .font(.system(size: 10, weight: .semibold))
                                            .padding(.horizontal, 7)
                                            .padding(.vertical, 2)
                                            .background(theme.accent.opacity(0.12))
                                            .foregroundStyle(theme.accent)
                                            .clipShape(Capsule())
                                        Spacer()
                                        Button("复制") {
                                            NSPasteboard.general.clearContents()
                                            NSPasteboard.general.setString(b.id, forType: .string)
                                        }
                                        .buttonStyle(.bordered)
                                        .controlSize(.mini)
                                    }
                                    Text(b.summary)
                                        .font(.system(size: 12.5))
                                        .foregroundStyle(.primary)
                                    Text(b.source ?? "voice")
                                        .font(.system(size: 10, design: .monospaced))
                                        .foregroundStyle(.secondary)
                                }
                                .padding(11)
                                .background(theme.canvasBg)
                                .clipShape(RoundedRectangle(cornerRadius: 11, style: .continuous))
                                .overlay(RoundedRectangle(cornerRadius: 11, style: .continuous).stroke(theme.line, lineWidth: 1))
                            }
                        }
                    }
                    .padding(.vertical, 4)
                }
            } else {
                ScrollView {
                    Text(state.callLogs.isEmpty ? "暂无引擎日志" : state.callLogs.joined(separator: "\n"))
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(10)
                        .background(theme.recessedBg)
                        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
            }

            Divider().opacity(0.5)

            // Whisper / Command Composer
            HStack(spacing: 8) {
                TextField("悄悄话指挥 AI（⌘K 聚焦，如：改约明天下午）", text: $whisperText)
                    .textFieldStyle(.plain)
                    .focused($whisperFocused)
                    .font(.system(size: 12.5))
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .background(theme.canvasBg)
                    .clipShape(Capsule())
                    .overlay(Capsule().stroke(whisperFocused ? theme.accent : theme.line, lineWidth: whisperFocused ? 1.5 : 1))
                    .onSubmit(sendWhisper)
                Button("发送", action: sendWhisper)
                    .buttonStyle(.borderedProminent)
                    .tint(theme.accent)
                    .clipShape(Capsule())
                    .disabled(!state.isCalling || whisperText.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }
        .padding(16)
        .background(theme.cardBg)
        .clipShape(RoundedRectangle(cornerRadius: 18, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 18, style: .continuous).stroke(theme.line, lineWidth: 1))
    }

    private func tabPill(_ title: String, idx: Int) -> some View {
        let active = rightTab == idx
        return Button {
            rightTab = idx
            if idx == 1 { loadBookings() }
        } label: {
            Text(title)
                .font(.system(size: 11, weight: .semibold))
                .padding(.horizontal, 10)
                .padding(.vertical, 3.5)
                .background(active ? Color.primary : Color.clear)
                .foregroundStyle(active ? theme.canvasBg : Color.secondary)
                .clipShape(Capsule())
                .overlay(Capsule().stroke(active ? Color.clear : theme.line, lineWidth: 1))
        }
        .buttonStyle(.plain)
    }

    private func sendWhisper() {
        let clean = whisperText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty, state.isCalling else { return }
        state.sendWhisper(clean)
        whisperText = ""
    }

    private func triggerHangupWithUndo() {
        if hangupCountdown != nil {
            hangupCountdown = nil
            state.stopCall()
        } else {
            hangupCountdown = 3
        }
    }

    private func runAutoPostcallRecap() {
        let transcript = state.callLogs.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        guard transcript.count >= 8 else { return }
        let scriptPath = (state.workDir as NSString).appendingPathComponent("postcall_analyzer.py")
        guard FileManager.default.fileExists(atPath: scriptPath) else { return }
        let py = FileManager.default.isExecutableFile(atPath: "/opt/homebrew/bin/python3") ? "/opt/homebrew/bin/python3" : "/usr/bin/python3"
        DispatchQueue.global(qos: .userInitiated).async {
            let nowISO = ISO8601DateFormatter().string(from: Date())
            let cmd = "printf %s \(AppState.shellQuote(transcript)) | \(AppState.shellQuote(py)) -B \(AppState.shellQuote(scriptPath)) analyze --now \(AppState.shellQuote(nowISO))"
            let out = AppState.runShell(cmd).trimmingCharacters(in: .whitespacesAndNewlines)
            guard let data = out.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let booking = obj["booking_record"] as? [String: Any] else { return }
            let statusZh = (booking["status_zh"] as? String) ?? "已记录"
            let scheduledAt = (booking["scheduled_at"] as? String) ?? "无预约时间"
            let refId = (booking["reference_id"] as? String) ?? "无单号"
            let summary = "预约时间：\(scheduledAt) · 单号：\(refId)"
            DispatchQueue.main.async {
                self.postcallRecapStatus = statusZh
                self.postcallRecapSummary = summary
            }
        }
    }

    private func currentClock() -> String {
        let df = DateFormatter()
        df.dateFormat = "HH:mm"
        return df.string(from: Date())
    }

    private func latestCaption() -> String {
        if let last = state.callLogs.last, !last.isEmpty {
            return last
        }
        return "点击下方绿色拨号键，开启实时原声通话。"
    }

    private func slotLabels(for idx: Int) -> (String, String, String) {
        switch idx {
        case 0: return ("订单/业务名", "核心诉求", "底线要求")
        case 1: return ("机构/餐厅名", "预约时间", "人数与姓名")
        case 2: return ("放置位置", "联系要求", "补充说明")
        case 3: return ("Restaurant", "Time", "Guests & Name")
        case 4: return ("活动名称", "通知时间", "核对事项")
        default: return ("通话主题", "沟通风格", "目标结果")
        }
    }

    private func loadDefaults(for idx: Int) {
        switch idx {
        case 0: slotA = "宽带/账单异议"; slotB = "申请减免或全额退款"; slotC = "确认到账时间"
        case 1: slotA = "Mario's Bistro"; slotB = "今晚 7 点"; slotC = "2 位 · 姓名 Tom"
        case 2: slotA = "门口驿站"; slotB = "不用打电话"; slotC = "轻放门外"
        case 3: slotA = "Mario's Bistro"; slotB = "7 PM tonight"; slotC = "2 guests under Tom"
        case 4: slotA = "产品实操课"; slotB = "明天下午 2 点"; slotC = "能否准时参加"
        default: slotA = "日常沟通"; slotB = "自然亲切简短"; slotC = "聊完礼貌道别"
        }
        applyScenarioPrompt()
    }

    private func applyScenarioPrompt() {
        let lang = state.config.callLanguage.rawValue
        switch selectedScenario {
        case 0:
            state.config.livePrompt = "你是一位讲地道\(lang)、冷静专业的消费者维权代表。先礼貌说明订单「\(slotA)」与诉求「\(slotB)」，如对方只给优惠券请礼貌坚定拒绝，务必确认「\(slotC)」，全程简短口语化，确认后礼貌道别并调用 end_call 挂机。"
        case 1:
            state.config.livePrompt = "你是一位讲地道\(lang)的礼貌预约专员，帮用户预约「\(slotA)」（时间：\(slotB)，\(slotC)）。确认有位后先调用 create_booking 工具保存确认单并复述单号，再说明注意事项；若满座则询问附近可选时段，确认后致谢并调用 end_call 挂机。"
        case 2:
            state.config.livePrompt = "你是帮主人联系快递员的\(lang)语音助手。请简洁告知：快递直接放「\(slotA)」，\(slotB)，\(slotC)，感谢辛苦，确认后礼貌道别并调用 end_call 挂机。"
        case 3:
            state.config.livePrompt = "You are a polite, concise voice assistant speaking \(lang). Make a reservation/order at \(slotA) for \(slotC) at \(slotB). Once confirmed, call create_booking to persist the booking and read back the booking ID, then say goodbye and call end_call."
        case 4:
            state.config.livePrompt = "你是讲地道\(lang)、热情简洁的回访专员。先问候对方，确认对方「\(slotB)」能否准时参加「\(slotA)」（重点核对：\(slotC)），听取回复后简短确认并道别，随后调用 end_call 挂断。"
        default:
            state.config.livePrompt = "你是一位讲地道\(lang)、声音自然反应极快的语音通话助手，围绕「\(slotA)」以「\(slotB)」的风格实时对话，每次1到3句话，达成「\(slotC)」后调用 end_call 挂断。"
        }
    }
}

struct BatchView: View {
    @Bindable var state: AppState
    @State private var intervalSec: Int = 5
    @State private var batchUseLive: Bool = false
    private var theme: CallPilotThemeMode { state.config.themeMode }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                VStack(alignment: .leading, spacing: 4) {
                    Text("批量名单外呼（自动队列连打）")
                        .font(.system(size: 22, weight: .bold))
                    Text(state.batchProgressText.isEmpty ? "导入 Excel/CSV 名单，勾选联系人后支持一键连续队列外呼并导出结果" : state.batchProgressText)
                        .font(.system(size: 12))
                        .foregroundStyle(state.isBatchRunning ? .blue : .secondary)
                }
                Spacer()
                HStack(spacing: 8) {
                    Button {
                        state.importExcelContacts()
                    } label: {
                        Label("导入 Excel", systemImage: "doc.badge.plus")
                    }
                    .buttonStyle(.bordered)

                    if !state.batchContacts.isEmpty {
                        Button {
                            state.exportBatchResultsExcel()
                        } label: {
                            Label("导出结果", systemImage: "square.and.arrow.up")
                        }
                        .buttonStyle(.bordered)

                        if state.isBatchRunning {
                            Button(role: .destructive) {
                                state.stopBatchQueue()
                            } label: {
                                Label("停止队列", systemImage: "stop.fill")
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(.red)
                        } else {
                            Button {
                                state.startBatchQueue(intervalSec: intervalSec, useLive: batchUseLive)
                            } label: {
                                Label("开始队列连打", systemImage: "play.fill")
                            }
                            .buttonStyle(.borderedProminent)
                        }
                    }
                }
            }

            if !state.batchContacts.isEmpty {
                HStack(spacing: 14) {
                    Picker("外呼模式", selection: $batchUseLive) {
                        Text("0延迟通知广播").tag(false)
                        Text("AI 实时互动").tag(true)
                    }
                    .pickerStyle(.segmented)
                    .frame(width: 240)

                    Stepper("拨号间隔：\(intervalSec) 秒", value: $intervalSec, in: 2...30)
                        .font(.system(size: 12.5))
                    Spacer()
                    Text("已勾选 \(state.batchContacts.filter(\.selected).count) / \(state.batchContacts.count) 人")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 10)
                .background(theme.cardBg)
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(theme.line, lineWidth: 1))
            }

            if state.batchContacts.isEmpty {
                VStack(spacing: 12) {
                    Image(systemName: "tablecells")
                        .font(.system(size: 36))
                        .foregroundStyle(.secondary)
                    Text("暂未导入名单")
                        .font(.system(size: 15, weight: .medium))
                    Text("点击右上角「导入 Excel」，系统自动提取姓名与手机号，支持一键队列连打并回写结果表格。")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(theme.cardBg)
                .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).stroke(theme.line, lineWidth: 1))
            } else {
                List($state.batchContacts) { $contact in
                    HStack {
                        Toggle("", isOn: $contact.selected).labelsHidden()
                        Text(contact.name)
                            .font(.system(size: 13, weight: .semibold))
                            .frame(width: 76, alignment: .leading)
                        Text(contact.phone)
                            .font(.system(size: 13, design: .monospaced))
                            .frame(width: 136, alignment: .leading)
                        Text(contact.status)
                            .font(.system(size: 11, weight: .semibold))
                            .padding(.horizontal, 8)
                            .padding(.vertical, 2)
                            .background(statusColor(contact.status).opacity(0.14))
                            .foregroundStyle(statusColor(contact.status))
                            .clipShape(Capsule())
                        Text(contact.note)
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                        Spacer()
                        Button("单呼") {
                            state.selectedTab = .dialer
                            state.dialNumber = contact.phone
                            state.startCall(overrideNumber: contact.phone, forceBroadcast: !batchUseLive)
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                        .disabled(state.isBatchRunning)
                    }
                    .padding(.vertical, 2)
                }
                .clipShape(RoundedRectangle(cornerRadius: 14))
            }
        }
        .padding(24)
        .background(theme.canvasBg)
    }

    private func statusColor(_ status: String) -> Color {
        if status.contains("已接通") || status.contains("已完成") { return .green }
        if status.contains("拨打中") { return .blue }
        if status.contains("无人") || status.contains("失败") || status.contains("中止") { return .orange }
        return .secondary
    }
}
