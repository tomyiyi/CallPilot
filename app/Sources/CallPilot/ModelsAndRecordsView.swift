import SwiftUI

struct ModelsView: View {
    @Bindable var state: AppState
    private var theme: CallPilotThemeMode { state.config.themeMode }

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
                                    .background(selected ? theme.accent : theme.accent.opacity(0.12))
                                    .foregroundStyle(selected ? .white : theme.accent)
                                    .clipShape(Capsule())
                            }
                            Text(p.subtitle)
                                .font(.system(size: 12))
                                .foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .padding(16)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(selected ? theme.accent.opacity(0.08) : theme.cardBg)
                        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 14, style: .continuous)
                                .stroke(selected ? theme.accent : theme.line, lineWidth: selected ? 1.5 : 1)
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
                .background(theme.cardBg)
                .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).stroke(theme.line, lineWidth: 1))
            }
            .padding(24)
        }
        .background(theme.canvasBg)
    }
}

struct SharedBookingItem: Identifiable, Decodable {
    let id: String
    let created_at: String?
    let summary: String
    let source: String?
    let intent: String?
    let customer_name: String?
    let time: String?
    let party_size: String?
    let sentiment: String?
    let status: String?
}

struct RecordsView: View {
    @Bindable var state: AppState
    @State private var mode: Int = 0
    @State private var bookings: [SharedBookingItem] = []
    @State private var crmQuery: String = ""
    @State private var crmStatusText: String = ""
    @State private var crmWaveforms: [String: [Double]] = [:]
    @State private var crmSummaries: [String: String] = [:]
    private var theme: CallPilotThemeMode { state.config.themeMode }

    private var bookingsURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".local/share/callpilot/bookings.json")
    }

    private func loadSharedBookings() {
        guard let data = try? Data(contentsOf: bookingsURL),
              let items = try? JSONDecoder().decode([SharedBookingItem].self, from: data) else {
            bookings = []
            return
        }
        bookings = items
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 14) {
                Text(mode == 0 ? "共享预约单与工单" : "通话录音记录")
                    .font(.system(size: 22, weight: .bold))
                Picker("", selection: $mode) {
                    Text("预约单 (\(bookings.count))").tag(0)
                    Text("录音 (\(state.recordings.count))").tag(1)
                }
                .pickerStyle(.segmented)
                .frame(width: 220)
                Spacer()
                Button {
                    if mode == 0 { loadSharedBookings() } else { state.refreshRecordings() }
                } label: {
                    Label("刷新列表", systemImage: "arrow.clockwise")
                }
                .buttonStyle(.bordered)
            }

            if mode == 0 {
                if bookings.isEmpty {
                    VStack(spacing: 10) {
                        Image(systemName: "calendar.badge.checkmark")
                            .font(.system(size: 36))
                            .foregroundStyle(.secondary)
                        Text("暂无共享预约单")
                            .font(.system(size: 15, weight: .medium))
                        Text("无论是中国电信真号（蓝牙 HFP）还是网页端通话确认的预约单，都会实时同步至此。")
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(theme.cardBg)
                    .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
                    .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).stroke(theme.line, lineWidth: 1))
                } else {
                    ScrollView {
                        LazyVStack(spacing: 10) {
                            ForEach(bookings) { b in
                                VStack(alignment: .leading, spacing: 6) {
                                    HStack {
                                        Text(b.id)
                                            .font(.system(size: 13, weight: .bold, design: .monospaced))
                                            .foregroundStyle(theme.accent)
                                        Text(b.status ?? "confirmed")
                                            .font(.system(size: 10.5, weight: .semibold))
                                            .padding(.horizontal, 8)
                                            .padding(.vertical, 2)
                                            .background(theme.accent.opacity(0.12))
                                            .foregroundStyle(theme.accent)
                                            .clipShape(Capsule())
                                        Spacer()
                                        Text(b.source ?? "voice")
                                            .font(.system(size: 11, design: .monospaced))
                                            .foregroundStyle(.secondary)
                                        Button("复制单号") {
                                            NSPasteboard.general.clearContents()
                                            NSPasteboard.general.setString(b.id, forType: .string)
                                        }
                                        .buttonStyle(.bordered)
                                        .controlSize(.mini)
                                    }
                                    Text(b.summary)
                                        .font(.system(size: 13.5, weight: .medium))
                                        .foregroundStyle(.primary)
                                    HStack(spacing: 6) {
                                        if let intent = b.intent, !intent.isEmpty {
                                            tagPill("#\(intent)")
                                        }
                                        if let cname = b.customer_name, !cname.isEmpty {
                                            tagPill(cname)
                                        }
                                        if let tm = b.time, !tm.isEmpty {
                                            tagPill(tm)
                                        }
                                        if let ps = b.party_size, !ps.isEmpty {
                                            tagPill(ps)
                                        }
                                        Spacer()
                                        Text((b.created_at ?? "").replacingOccurrences(of: "T", with: " ").replacingOccurrences(of: "Z", with: " UTC"))
                                            .font(.system(size: 10.5, design: .monospaced))
                                            .foregroundStyle(.secondary)
                                    }
                                }
                                .padding(14)
                                .background(theme.cardBg)
                                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                                .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(theme.line, lineWidth: 1))
                            }
                        }
                    }
                }
            } else if state.recordings.isEmpty {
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
                .background(theme.cardBg)
                .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).stroke(theme.line, lineWidth: 1))
            } else {
                VStack(spacing: 10) {
                    HStack(spacing: 10) {
                        TextField("FTS5 全文检索（支持中英关键词/单号/号码）", text: $crmQuery)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(size: 12))
                        Button("FTS5 索引与摘要") {
                            runCRMIndex()
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    }
                    if !crmStatusText.isEmpty {
                        Text(crmStatusText)
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    let filteredRecordings = state.recordings.filter { rec in
                        let q = crmQuery.trimmingCharacters(in: .whitespacesAndNewlines)
                        if q.isEmpty { return true }
                        let summary = crmSummaries[rec.wavURL.path] ?? ""
                        return rec.title.localizedCaseInsensitiveContains(q) || summary.localizedCaseInsensitiveContains(q)
                    }
                    List(filteredRecordings) { rec in
                        HStack(spacing: 12) {
                            Image(systemName: state.playingURL == rec.wavURL ? "stop.circle.fill" : "play.circle.fill")
                                .font(.system(size: 22))
                                .foregroundStyle(theme.accent)
                                .onTapGesture { state.togglePlay(item: rec) }
                            VStack(alignment: .leading, spacing: 3) {
                                Text(rec.title)
                                    .font(.system(size: 13, weight: .semibold))
                                Text("\(rec.dateText) · \(rec.sizeText)")
                                    .font(.system(size: 11))
                                    .foregroundStyle(.secondary)
                                if let summary = crmSummaries[rec.wavURL.path], !summary.isEmpty {
                                    Text(summary)
                                        .font(.system(size: 11))
                                        .foregroundStyle(theme.accent)
                                        .lineLimit(1)
                                }
                            }
                            Spacer()
                            let bars = crmWaveforms[rec.wavURL.path] ?? [0.2,0.5,0.8,0.4,0.6,0.9,0.3,0.7,0.5,0.4,0.8,0.6,0.3,0.5,0.7,0.4]
                            HStack(spacing: 2) {
                                ForEach(Array(bars.prefix(16).enumerated()), id: \.offset) { _, val in
                                    Capsule()
                                        .fill(theme.accent.opacity(0.65))
                                        .frame(width: 2.5, height: max(4, CGFloat(val) * 20))
                                }
                            }
                            Button("在访达中显示") {
                                NSWorkspace.shared.activateFileViewerSelecting([rec.wavURL])
                            }
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                        }
                        .padding(.vertical, 4)
                    }
                    .scrollContentBackground(.hidden)
                    .background(theme.cardBg)
                    .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                    .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).stroke(theme.line, lineWidth: 1))
                }
            }
        }
        .padding(24)
        .background(theme.canvasBg)
        .onAppear {
            loadSharedBookings()
            state.refreshRecordings()
        }
    }

    private func runCRMIndex() {
        guard let first = state.recordings.first else {
            crmStatusText = "暂无录音目录可索引"
            return
        }
        let recRoot = first.folderURL.deletingLastPathComponent().path
        let scriptPath = (state.workDir as NSString).appendingPathComponent("records_crm.py")
        guard FileManager.default.fileExists(atPath: scriptPath) else {
            crmStatusText = "未找到 records_crm.py"
            return
        }
        let py = FileManager.default.isExecutableFile(atPath: "/opt/homebrew/bin/python3") ? "/opt/homebrew/bin/python3" : "/usr/bin/python3"
        let dbPath = (NSHomeDirectory() as NSString).appendingPathComponent(".config/callpilot/records_crm.sqlite")
        crmStatusText = "正在索引录音波形与通话摘要..."
        DispatchQueue.global(qos: .userInitiated).async {
            let idxCmd = "\(AppState.shellQuote(py)) -B \(AppState.shellQuote(scriptPath)) index \(AppState.shellQuote(recRoot)) --db \(AppState.shellQuote(dbPath))"
            _ = AppState.runShell(idxCmd)
            let listCmd = "\(AppState.shellQuote(py)) -B \(AppState.shellQuote(scriptPath)) list --db \(AppState.shellQuote(dbPath))"
            let out = AppState.runShell(listCmd)
            var waves: [String: [Double]] = [:]
            var sums: [String: String] = [:]
            var count = 0
            if let data = out.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let records = obj["records"] as? [[String: Any]] {
                count = records.count
                for r in records {
                    if let wav = r["wav_path"] as? String {
                        if let w = r["waveform"] as? [Double] { waves[wav] = w }
                        if let s = r["summary"] as? String { sums[wav] = s }
                    }
                }
            }
            DispatchQueue.main.async {
                self.crmWaveforms = waves
                self.crmSummaries = sums
                self.crmStatusText = "已完成 FTS5 索引：\(count) 条通话记录"
            }
        }
    }

    private func tagPill(_ text: String) -> some View {
        Text(text)
            .font(.system(size: 11, weight: .medium))
            .padding(.horizontal, 7)
            .padding(.vertical, 2)
            .background(theme.recessedBg)
            .foregroundStyle(.secondary)
            .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
    }
}
