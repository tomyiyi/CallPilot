import SwiftUI
import Combine

struct DialerView: View {
    @Bindable var state: AppState
    @State private var modeIsLive: Bool = true
    @State private var selectedScenario: Int = 0
    @State private var slotA: String = "892014"
    @State private var slotB: String = "原路全额退款"
    @State private var slotC: String = "工单号与到账时间"
    @State private var showPromptEditor: Bool = false
    @State private var showDtmfPopover: Bool = false
    @State private var whisperInput: String = ""
    @State private var whisperVerbatim: Bool = false
    @State private var hangupCountdown: Int? = nil
    @State private var callSeconds: Int = 0
    @State private var wavePhase: Double = 0

    private let ticker = Timer.publish(every: 0.25, on: .main, in: .common).autoconnect()
    private var theme: CallPilotThemeMode { state.config.themeMode }

    private let scenarioTitles = ["客服维权", "医院/餐厅预约", "快递沟通", "英文订餐", "活动回访", "自由互动"]

    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    // 顶栏：标题 + 语言独立选择器 + 模式切换 + 诊断日志开关
                    HStack(spacing: 10) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("智能拨号指挥台")
                                .font(.system(size: 21, weight: .bold))
                            Text("\(state.config.provider.title) · \(state.liveLatencyText)")
                                .font(.system(size: 11.5))
                                .foregroundStyle(.secondary)
                        }
                        Spacer()

                        Picker("语言", selection: $state.config.callLanguage) {
                            ForEach(CallLanguage.allCases) { lang in
                                Text(lang.rawValue).tag(lang)
                            }
                        }
                        .pickerStyle(.menu)
                        .frame(width: 112)
                        .onChange(of: state.config.callLanguage) { _, _ in applyScenarioPrompt() }

                        Picker("", selection: $modeIsLive) {
                            Text("AI 实时互动").tag(true)
                            Text("0延迟广播").tag(false)
                        }
                        .pickerStyle(.segmented)
                        .frame(width: 210)

                        Button {
                            withAnimation(.easeInOut(duration: 0.18)) {
                                state.showConsoleDrawer.toggle()
                            }
                        } label: {
                            Label("日志", systemImage: "terminal")
                                .font(.system(size: 11.5, weight: .medium))
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                        .keyboardShortcut("l", modifiers: [.command, .shift])
                    }

                    // 顶部主区：拨号输入 + 安全护栏 + 通话中声学指挥舱
                    VStack(alignment: .leading, spacing: 13) {
                        HStack(spacing: 12) {
                            Image(systemName: state.isCalling ? "waveform.circle.fill" : "phone.fill")
                                .font(.system(size: 18))
                                .foregroundStyle(state.isHumanTakeover ? theme.humanWave : (state.isCalling ? theme.aiWave : theme.accent))

                            TextField("输入国际格式号码，例如 +8613800138000", text: $state.dialNumber)
                                .textFieldStyle(.plain)
                                .font(.system(size: 22, weight: .semibold, design: .monospaced))
                                .monospacedDigit()

                            if state.isCalling {
                                Button(role: .destructive) {
                                    hangupCountdown = nil
                                    state.stopCall()
                                } label: {
                                    Label("立即挂断", systemImage: "phone.down.fill")
                                        .padding(.horizontal, 14)
                                        .padding(.vertical, 6)
                                }
                                .buttonStyle(.borderedProminent)
                                .tint(.red)
                                .keyboardShortcut(".", modifiers: .command)
                            } else {
                                Button {
                                    applyScenarioPrompt()
                                    callSeconds = 0
                                    state.startCall(forceBroadcast: !modeIsLive)
                                } label: {
                                    Label(modeIsLive ? "发起 AI 外呼" : "发起极速广播", systemImage: "phone.arrow.up.right.fill")
                                        .padding(.horizontal, 15)
                                        .padding(.vertical, 6)
                                }
                                .buttonStyle(.borderedProminent)
                                .tint(theme.accent)
                                .keyboardShortcut(.return, modifiers: .command)
                            }
                        }
                        .padding(.horizontal, 14)
                        .padding(.vertical, 11)
                        .background(theme.recessedBg)
                        .clipShape(RoundedRectangle(cornerRadius: 11, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 11, style: .continuous)
                                .stroke(state.isHumanTakeover ? theme.humanWave : (state.isCalling ? theme.aiWave : theme.line), lineWidth: state.isCalling ? 1.5 : 1)
                        )

                        // 外呼安全护栏条（今日限额 + HFP 状态 + 双轨录音开关）
                        HStack(spacing: 12) {
                            Label("今日外呼 \(state.todayCallCount)/\(state.config.dailyCallLimit)", systemImage: "shield.checkered")
                                .font(.system(size: 11.5, weight: .medium))
                                .foregroundStyle(state.todayCallCount >= state.config.dailyCallLimit ? .orange : .secondary)
                            Text("·").foregroundStyle(.tertiary)
                            Label(state.isMacBluetoothOn ? "请先关闭原生蓝牙" : "HFP 通道就绪", systemImage: "wave.3.right")
                                .font(.system(size: 11.5, weight: .medium))
                                .foregroundStyle(state.isMacBluetoothOn ? .orange : .green)
                            Spacer()
                            Toggle("自动双轨录音", isOn: $state.config.recordCalls)
                                .toggleStyle(.switch)
                                .controlSize(.small)
                        }

                        // 通话进行态：同源浅色双轨声学带 + 人工接管 / 悄悄话 / DTMF / 3 秒安全阀
                        if state.isCalling {
                            activeCallCockpit
                        }
                    }
                    .padding(18)
                    .background(theme.cardBg)
                    .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                    .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).stroke(theme.line, lineWidth: 1))

                    // 下半区：左侧 6 大填空任务卡 + 右侧轻量常用号码簿
                    HStack(alignment: .top, spacing: 14) {
                        VStack(alignment: .leading, spacing: 12) {
                            if modeIsLive {
                                HStack {
                                    Text("填空式任务卡（选场景填 2-3 个关键词即拨）")
                                        .font(.system(size: 13.5, weight: .semibold))
                                    Spacer()
                                    Button {
                                        showDtmfPopover.toggle()
                                    } label: {
                                        Label("DTMF 键盘", systemImage: "circle.grid.3x3.fill")
                                            .font(.system(size: 11.5))
                                    }
                                    .buttonStyle(.bordered)
                                    .controlSize(.small)
                                    .keyboardShortcut("d", modifiers: .command)
                                    .popover(isPresented: $showDtmfPopover) {
                                        dtmfPadPopover
                                    }
                                }

                                ScrollView(.horizontal, showsIndicators: false) {
                                    HStack(spacing: 6) {
                                        ForEach(scenarioTitles.indices, id: \.self) { idx in
                                            let active = selectedScenario == idx
                                            Button {
                                                selectScenario(idx)
                                            } label: {
                                                Text(scenarioTitles[idx])
                                                    .font(.system(size: 11.5, weight: active ? .semibold : .medium))
                                                    .padding(.horizontal, 11)
                                                    .padding(.vertical, 5.5)
                                                    .background(active ? theme.accent.opacity(0.14) : theme.recessedBg)
                                                    .foregroundStyle(active ? theme.accent : .primary)
                                                    .clipShape(Capsule())
                                                    .overlay(Capsule().stroke(active ? theme.accent : theme.line, lineWidth: 1))
                                            }
                                            .buttonStyle(.plain)
                                        }
                                    }
                                }

                                // 3 个快速变量填空槽
                                HStack(spacing: 8) {
                                    slotField(label: slotLabels.0, text: $slotA)
                                    slotField(label: slotLabels.1, text: $slotB)
                                    slotField(label: slotLabels.2, text: $slotC)
                                }
                                .onChange(of: slotA) { _, _ in applyScenarioPrompt() }
                                .onChange(of: slotB) { _, _ in applyScenarioPrompt() }
                                .onChange(of: slotC) { _, _ in applyScenarioPrompt() }

                                DisclosureGroup("查看 / 微调底层 System Prompt（已自动注入上方变量与\(state.config.callLanguage.rawValue)）", isExpanded: $showPromptEditor) {
                                    TextEditor(text: $state.config.livePrompt)
                                        .font(.system(size: 12.5))
                                        .frame(height: 88)
                                        .padding(8)
                                        .background(theme.recessedBg)
                                        .clipShape(RoundedRectangle(cornerRadius: 9, style: .continuous))
                                        .overlay(RoundedRectangle(cornerRadius: 9, style: .continuous).stroke(theme.line))
                                        .padding(.top, 6)
                                }
                                .font(.system(size: 12, weight: .medium))
                                .foregroundStyle(.secondary)
                            } else {
                                Text("0 延迟通知播报文案（拨号前本机预合成 16kHz PCM，接通 0ms 开口）")
                                    .font(.system(size: 13, weight: .semibold))
                                TextEditor(text: $state.config.broadcastText)
                                    .font(.system(size: 13))
                                    .frame(height: 110)
                                    .padding(8)
                                    .background(theme.recessedBg)
                                    .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                                    .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).stroke(theme.line))
                            }
                        }
                        .padding(18)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(theme.cardBg)
                        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                        .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).stroke(theme.line, lineWidth: 1))

                        // 右侧：轻量常用号码簿（点选 3 秒直拨）
                        VStack(alignment: .leading, spacing: 10) {
                            HStack {
                                Text("常用号码簿")
                                    .font(.system(size: 13.5, weight: .semibold))
                                Spacer()
                                Text("选人秒填")
                                    .font(.system(size: 10.5))
                                    .foregroundStyle(.secondary)
                            }
                            ForEach(state.quickContacts) { contact in
                                Button {
                                    state.dialNumber = contact.phone
                                    selectScenario(contact.defaultScenarioIndex)
                                } label: {
                                    HStack(spacing: 9) {
                                        Circle()
                                            .fill(theme.accent.opacity(0.14))
                                            .frame(width: 30, height: 30)
                                            .overlay(
                                                Text(String(contact.name.prefix(1)))
                                                    .font(.system(size: 12, weight: .bold))
                                                    .foregroundStyle(theme.accent)
                                            )
                                        VStack(alignment: .leading, spacing: 2) {
                                            Text(contact.name)
                                                .font(.system(size: 12.5, weight: .semibold))
                                                .foregroundStyle(.primary)
                                            Text("\(contact.phone) · \(contact.tag)")
                                                .font(.system(size: 10.5, design: .monospaced))
                                                .foregroundStyle(.secondary)
                                                .lineLimit(1)
                                        }
                                        Spacer(minLength: 0)
                                    }
                                    .padding(.horizontal, 9)
                                    .padding(.vertical, 7)
                                    .background(theme.recessedBg.opacity(0.65))
                                    .clipShape(RoundedRectangle(cornerRadius: 9, style: .continuous))
                                }
                                .buttonStyle(.plain)
                            }
                        }
                        .padding(16)
                        .frame(width: 248, alignment: .topLeading)
                        .background(theme.cardBg)
                        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                        .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).stroke(theme.line, lineWidth: 1))
                    }
                }
                .padding(22)
            }

            // 底部默认折叠的引擎诊断日志抽屉（⌘⇧L 随时呼出）
            if state.showConsoleDrawer {
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Label("引擎诊断日志 (⌘⇧L)", systemImage: "terminal")
                            .font(.system(size: 11.5, weight: .semibold))
                        Spacer()
                        Button("清空") { state.callLogs.removeAll() }
                            .buttonStyle(.borderless)
                            .font(.system(size: 11))
                        Button("收起") { state.showConsoleDrawer = false }
                            .buttonStyle(.borderless)
                            .font(.system(size: 11))
                    }
                    ScrollView {
                        VStack(alignment: .leading, spacing: 3) {
                            if state.callLogs.isEmpty {
                                Text("等待发起通话… 接通后将实时记录蓝牙 HFP 采样率、WebSocket 延迟与打断事件。")
                                    .foregroundStyle(.secondary)
                                    .font(.system(size: 11.5, design: .monospaced))
                            } else {
                                ForEach(Array(state.callLogs.enumerated()), id: \.offset) { _, line in
                                    Text(line)
                                        .font(.system(size: 11.5, design: .monospaced))
                                        .textSelection(.enabled)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                }
                            }
                        }
                        .padding(8)
                    }
                    .frame(height: 120)
                    .background(theme.recessedBg)
                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
                .padding(.horizontal, 18)
                .padding(.vertical, 10)
                .background(theme.sidebarBg)
                .overlay(alignment: .top) { Rectangle().fill(theme.line).frame(height: 1) }
            }
        }
        .background(theme.canvasBg)
        .onReceive(ticker) { _ in
            guard state.isCalling else { return }
            wavePhase += 0.45
            if Int(wavePhase * 10) % 4 == 0 {
                callSeconds += 1
            }
            if let cd = hangupCountdown, Int(wavePhase * 10) % 4 == 0 {
                if cd <= 1 {
                    hangupCountdown = nil
                    state.stopCall()
                } else {
                    hangupCountdown = cd - 1
                }
            }
        }
    }

    // MARK: - 通话中同源双轨声学指挥舱
    private static let cachedOrb: NSImage? = {
        if let path = Bundle.main.path(forResource: "orb_native", ofType: "jpg"),
           let img = NSImage(contentsOfFile: path) {
            return img
        }
        return nil
    }()

    private var activeCallCockpit: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 14) {
                if let orb = Self.cachedOrb {
                    let pulse = 1.0 + abs(sin(wavePhase)) * 0.06
                    Image(nsImage: orb)
                        .resizable()
                        .interpolation(.high)
                        .aspectRatio(contentMode: .fill)
                        .frame(width: 40, height: 40)
                        .clipShape(Circle())
                        .overlay(Circle().stroke(state.isHumanTakeover ? theme.humanWave : theme.aiWave, lineWidth: 1.5))
                        .scaleEffect(pulse)
                        .shadow(color: (state.isHumanTakeover ? theme.humanWave : theme.aiWave).opacity(0.28), radius: 6)
                }
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Circle()
                            .fill(state.isHumanTakeover ? theme.humanWave : theme.aiWave)
                            .frame(width: 8, height: 8)
                        Text(state.isHumanTakeover ? "人工接管中（AI 已闭麦）" : "AI 副驾驶实时通话中")
                            .font(.system(size: 12.5, weight: .bold))
                    }
                    Text("对方 (青) · \(state.isHumanTakeover ? "人工 (靛蓝)" : "AI (琥珀)")")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                }

                // 同源磨砂双轨声学波形条
                HStack(spacing: 3) {
                    ForEach(0..<26, id: \.self) { i in
                        let h = 8 + abs(sin(wavePhase + Double(i) * 0.55)) * 26
                        RoundedRectangle(cornerRadius: 2)
                            .fill(i % 2 == 0 ? theme.callerWave : (state.isHumanTakeover ? theme.humanWave : theme.aiWave))
                            .frame(width: 3.5, height: h)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: 36)

                Text(String(format: "%02d:%02d", callSeconds / 60, callSeconds % 60))
                    .font(.system(size: 14, weight: .bold, design: .monospaced))
                    .monospacedDigit()
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            .background(theme.recessedBg)
            .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))

            if let cd = hangupCountdown {
                HStack {
                    Text("AI 准备结束通话（\(cd) 秒后自动挂断）")
                        .font(.system(size: 12, weight: .semibold))
                    Spacer()
                    Button("撤回继续聊") { hangupCountdown = nil }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    Button("立即挂断", role: .destructive) {
                        hangupCountdown = nil
                        state.stopCall()
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(.red)
                    .controlSize(.small)
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 7)
                .background(Color.orange.opacity(0.14))
                .clipShape(RoundedRectangle(cornerRadius: 9, style: .continuous))
            }

            // 悄悄话插话框（⌘K）+ 人工接管（⌘T）+ 准备收尾
            HStack(spacing: 8) {
                Button(whisperVerbatim ? "逐字代说" : "指挥 AI") {
                    whisperVerbatim.toggle()
                }
                .buttonStyle(.bordered)
                .controlSize(.small)

                TextField("悄悄话插话（只给 AI 看，回车发送，如：拒绝优惠券要求原路退款）", text: $whisperInput)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit {
                        state.sendWhisper(whisperInput, verbatim: whisperVerbatim)
                        whisperInput = ""
                    }

                Button {
                    state.toggleHumanTakeover()
                } label: {
                    Label(state.isHumanTakeover ? "交还 AI" : "人工接管", systemImage: state.isHumanTakeover ? "sparkles" : "mic.fill")
                }
                .buttonStyle(.borderedProminent)
                .tint(state.isHumanTakeover ? theme.accent : theme.humanWave)
                .controlSize(.small)
                .keyboardShortcut("t", modifiers: .command)

                Button("3s 收尾") { hangupCountdown = 3 }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
            }
        }
    }

    private var dtmfPadPopover: some View {
        let keys = ["1","2","3","4","5","6","7","8","9","*","0","#"]
        return VStack(spacing: 8) {
            Text("DTMF 语音导航按键")
                .font(.system(size: 12, weight: .semibold))
            LazyVGrid(columns: Array(repeating: GridItem(.fixed(48), spacing: 6), count: 3), spacing: 6) {
                ForEach(keys, id: \.self) { k in
                    Button(k) {
                        state.sendDTMF(k)
                    }
                    .font(.system(size: 15, weight: .bold, design: .monospaced))
                    .frame(width: 48, height: 34)
                    .buttonStyle(.bordered)
                }
            }
        }
        .padding(12)
    }

    private var slotLabels: (String, String, String) {
        switch selectedScenario {
        case 0: return ("订单/账号", "核心诉求", "需对方确认")
        case 1: return ("机构/餐厅名", "预约时间", "人数与姓名")
        case 2: return ("放置位置", "取件码方式", "补充说明")
        case 3: return ("Restaurant", "Date & Time", "Party & Name")
        case 4: return ("活动名称", "活动时间", "确认要点")
        default: return ("通话主题", "语气风格", "收尾条件")
        }
    }

    private func slotField(label: String, text: Binding<String>) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(label)
                .font(.system(size: 10.5, weight: .medium))
                .foregroundStyle(.secondary)
            TextField(label, text: text)
                .textFieldStyle(.roundedBorder)
                .font(.system(size: 12))
        }
    }

    private func selectScenario(_ idx: Int) {
        selectedScenario = idx
        switch idx {
        case 0: slotA = "892014"; slotB = "原路全额退款"; slotC = "工单号与到账时间"
        case 1: slotA = "广州陶陶居"; slotB = "明天晚上 7 点"; slotC = "4 位 · 汤先生"
        case 2: slotA = "门口丰巢柜"; slotB = "短信发送取件码"; slotC = "无需当面签收"
        case 3: slotA = "Blue Bottle"; slotB = "7:00 PM tonight"; slotC = "2 guests · Tom"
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
        .background(Color(white: 0.985))
    }

    private func statusColor(_ status: String) -> Color {
        if status.contains("已接通") || status.contains("已完成") { return .green }
        if status.contains("拨打中") { return .blue }
        if status.contains("无人") || status.contains("失败") || status.contains("中止") { return .orange }
        return .secondary
    }
}
