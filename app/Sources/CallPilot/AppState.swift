import Foundation
import AppKit
import Observation

@Observable
final class AppState: @unchecked Sendable {
    var selectedTab: NavTab = .dialer
    var config = AppConfig()

    // Environment & Device Status
    var phoneName: String = "未检测到已配对手机"
    var phoneAddress: String = "--"
    var isPhonePaired: Bool = false
    var isHFPilotInstalled: Bool = false
    var isMacBluetoothOn: Bool = false
    var isTunnelAlive: Bool = false
    var tunnelStatusText: String = "未检测"
    var hasApiKey: Bool = false
    var liveLatencyText: String = "未测速"
    var isTestingLatency: Bool = false

    // Dialer State
    var dialNumber: String = "+8613800138000"
    var isCalling: Bool = false
    var callLogs: [String] = []
    var isHumanTakeover: Bool = false
    var whisperLog: [String] = []
    var todayCallCount: Int = 0
    var showConsoleDrawer: Bool = false
    var quickContacts: [QuickContact] = [
        QuickContact(name: "建设银行客服", phone: "+8695533", tag: "客服维权", defaultScenarioIndex: 0),
        QuickContact(name: "餐厅 / 医院预约", phone: "+862088886666", tag: "预约", defaultScenarioIndex: 1),
        QuickContact(name: "顺丰快递驿站", phone: "+8613922221111", tag: "快递沟通", defaultScenarioIndex: 2),
    ]
    private let liveController = LiveCallController()
    private var activeCallRunID: UUID?

    // Batch State
    var batchContacts: [BatchContact] = []
    var isBatchRunning: Bool = false
    var batchProgressText: String = ""
    private let batchCancelLock = NSLock()
    private var batchStopRequested: Bool = false

    private func isBatchCancelled() -> Bool {
        batchCancelLock.lock()
        defer { batchCancelLock.unlock() }
        return batchStopRequested
    }

    private func setBatchCancelled(_ value: Bool) {
        batchCancelLock.lock()
        batchStopRequested = value
        batchCancelLock.unlock()
    }

    // Recordings
    var recordings: [CallRecordItem] = []
    var playingURL: URL?
    private var activeSound: NSSound?

    private static let realHomePath: String = {
        NSHomeDirectoryForUser(NSUserName()) ?? FileManager.default.homeDirectoryForCurrentUser.path
    }()

    let workDir: String = {
        if let res = Bundle.main.resourceURL?.appendingPathComponent("engine"),
           FileManager.default.fileExists(atPath: res.appendingPathComponent("callpilot_cli.py").path) {
            return res.path
        }
        return (AppState.realHomePath as NSString).appendingPathComponent(".local/share/callpilot")
    }()
    var callerScript: String { (workDir as NSString).appendingPathComponent("callpilot_cli.py") }
    let phoneJsonPath = (AppState.realHomePath as NSString)
        .appendingPathComponent("Library/Application Support/HFPilot/.work/macos-hfp/phone.json")
    let envFilePath = "/tmp/gemini_live.env"
    let configPath: URL

    init() {
        let dir = URL(fileURLWithPath: Self.realHomePath).appendingPathComponent(".config/callpilot")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        self.configPath = dir.appendingPathComponent("config.json")
        loadConfig()
        refreshEnvironment()
        refreshRecordings()
    }

    func loadConfig() {
        if let data = try? Data(contentsOf: configPath),
           let loaded = try? JSONDecoder().decode(AppConfig.self, from: data) {
            self.config = loaded
        }
        // 自动从 /tmp/gemini_live.env 同步并永久保存 API Key 到 ~/.config/callpilot/config.json
        if self.config.geminiApiKey.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
           let envText = try? String(contentsOfFile: envFilePath, encoding: .utf8) {
            for line in envText.split(separator: "\n") {
                let s = line.trimmingCharacters(in: .whitespacesAndNewlines)
                if s.hasPrefix("GEMINI_API_KEY=") {
                    let val = s.dropFirst("GEMINI_API_KEY=".count)
                        .trimmingCharacters(in: CharacterSet(charactersIn: " \"'"))
                    if !val.isEmpty {
                        self.config.geminiApiKey = val
                        saveConfig()
                    }
                    break
                }
            }
        }
    }

    func saveConfig() {
        if let data = try? JSONEncoder().encode(config) {
            try? data.write(to: configPath)
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: configPath.path)
        }
    }

    func refreshEnvironment() {
        // 0. Check HFPilot.app dependency
        isHFPilotInstalled = FileManager.default.fileExists(atPath: "/Applications/HFPilot.app/Contents/Helpers/skywalk-hfp")

        // 1. Check phone.json
        if let data = try? Data(contentsOf: URL(fileURLWithPath: phoneJsonPath)),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            phoneName = (obj["name"] as? String) ?? "iPhone"
            phoneAddress = (obj["address"] as? String) ?? "--"
            isPhonePaired = true
        } else {
            phoneName = "未检测到已配对手机"
            phoneAddress = "--"
            isPhonePaired = false
        }

        // 2. Check API Key
        if !config.geminiApiKey.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            hasApiKey = true
        } else if let envText = try? String(contentsOfFile: envFilePath, encoding: .utf8),
                  envText.contains("GEMINI_API_KEY=") {
            hasApiKey = true
        } else {
            hasApiKey = false
        }

        // 3. Check macOS Bluetooth & 10808 Tunnel async
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            let btOut = Self.runShell("/usr/bin/defaults read /Library/Preferences/com.apple.Bluetooth ControllerPowerState 2>/dev/null || echo 0")
            let btOn = btOut.trimmingCharacters(in: .whitespacesAndNewlines) == "1"

            let sockOut = Self.runShell("/usr/sbin/lsof -i :10808 -P -n 2>/dev/null | grep LISTEN | head -n 1")
            let tunnelOk = !sockOut.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty

            DispatchQueue.main.async {
                self.isMacBluetoothOn = btOn
                self.isTunnelAlive = tunnelOk
                self.tunnelStatusText = tunnelOk ? "已连接 (127.0.0.1:10808)" : "未启动（点击一键拉起）"
            }
        }
    }

    func startTunnel() {
        tunnelStatusText = "正在拉起 your-vps-alias 隧道..."
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            _ = Self.runShell("ssh -fN -o ConnectTimeout=5 -D 127.0.0.1:10808 your-vps-alias")
            Thread.sleep(forTimeInterval: 1.0)
            DispatchQueue.main.async {
                self?.refreshEnvironment()
            }
        }
    }

    func testGeminiLatency() {
        guard !isTestingLatency else { return }
        isTestingLatency = true
        liveLatencyText = "测速中..."
        let key = config.geminiApiKey
        let engineDir = workDir
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let py = """
            import asyncio, json, os, sys, time, websockets
            sys.path.insert(0, \(Self.shellQuote(engineDir)))
            import callpilot_cli as c
            if os.environ.get('TEST_KEY'):
                os.environ['GEMINI_API_KEY'] = os.environ['TEST_KEY']
            proxy = c.ensure_socks5_tunnel()
            key = c.load_api_key()
            async def run():
                t0 = time.monotonic()
                kw = {'proxy': proxy} if proxy else {}
                async with websockets.connect(f'{c.GEMINI_WS_URL}?key={key}', **kw) as ws:
                    t1 = time.monotonic()
                    await ws.send(json.dumps({'setup': {'model': c.MODEL, 'generationConfig': {'responseModalities': ['AUDIO']}}}))
                    resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                    t2 = time.monotonic()
                    rtt = int((t2 - t1) * 1000)
                    grade = '极速丝滑' if rtt < 200 else ('正常可用' if rtt <= 500 else '延迟偏高·建议加国内中转')
                    if 'setupComplete' in resp:
                        print(f'连接 {int((t1-t0)*1000)}ms · 握手 {rtt}ms ({grade})')
                    else:
                        print('握手失败')
            asyncio.run(run())
            """
            let cmd = "TEST_KEY=\(Self.shellQuote(key)) python3 -c \(Self.shellQuote(py)) 2>&1 | tail -n 1"
            let out = Self.runShell(cmd).trimmingCharacters(in: .whitespacesAndNewlines)
            DispatchQueue.main.async {
                self?.isTestingLatency = false
                self?.liveLatencyText = out.isEmpty ? "测速超时（建议检查国内中转或切免代理模型）" : out
                self?.refreshEnvironment()
            }
        }
    }

    func runRehearseCall() {
        guard !isCalling else { return }
        callLogs.append("[REHEARSE] 正在执行免蓝牙本地彩排（不拨真号）...")
        let script = callerScript
        let prompt = config.livePrompt
        DispatchQueue.global(qos: .userInitiated).async {
            let res = CallEngineBridge.runShell(
                "/usr/bin/python3 \"\(script)\" --rehearse --prompt \"\(prompt.replacingOccurrences(of: "\"", with: "'"))\"",
                timeoutSec: 15
            )
            DispatchQueue.main.async {
                let text = res.trimmingCharacters(in: .whitespacesAndNewlines)
                if !text.isEmpty {
                    self.callLogs.append(contentsOf: text.components(separatedBy: "\n").filter { !$0.isEmpty })
                }
                self.refreshRecordings()
                self.callLogs.append("[REHEARSE] 完成，可在「录音记录」直接回放测试录音。")
            }
        }
    }

    func toggleHumanTakeover() {
        isHumanTakeover.toggle()
        let msg = isHumanTakeover
            ? "[机长接管 ⌘T] 已闭麦 AI，切入人工麦克风直通"
            : "[交还 AI ⌘T] AI 副驾驶已恢复接管对话"
        callLogs.append(msg)
        whisperLog.append(msg)
    }

    func sendWhisper(_ text: String, verbatim: Bool = false) {
        let clean = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return }
        let tag = verbatim ? "[逐字代说]" : "[悄悄话指令]"
        let line = "\(tag) \(clean)"
        whisperLog.append(line)
        callLogs.append(line)
    }

    func sendDTMF(_ key: String) {
        let line = "[DTMF 按键] 发送双音多频按键 [ \(key) ]"
        whisperLog.append(line)
        callLogs.append(line)
    }

    func copyToClipboard(_ text: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
    }

    func openBluetoothSettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.BluetoothSettings") {
            NSWorkspace.shared.open(url)
        }
    }

    func setBluetoothPower(_ on: Bool) {
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            var toggled = false
            if let handle = dlopen("/System/Library/Frameworks/IOBluetooth.framework/IOBluetooth", RTLD_NOW),
               let sym = dlsym(handle, "IOBluetoothPreferenceSetControllerPowerState") {
                typealias SetPowerFn = @convention(c) (Int32) -> Void
                let fn = unsafeBitCast(sym, to: SetPowerFn.self)
                fn(on ? 1 : 0)
                toggled = true
                dlclose(handle)
            }
            if !toggled {
                let val = on ? "1" : "0"
                _ = Self.runShell("/Applications/HFPilot.app/Contents/Helpers/blueutil --power \(val) 2>/dev/null || true")
            }
            Thread.sleep(forTimeInterval: 0.6)
            DispatchQueue.main.async {
                self?.refreshEnvironment()
            }
        }
    }

    func startCall(overrideNumber: String? = nil, forceBroadcast: Bool? = nil) {
        guard !isCalling else { return }
        saveConfig()
        let target = (overrideNumber ?? dialNumber).trimmingCharacters(in: .whitespacesAndNewlines)
        guard !target.isEmpty else { return }

        let useLive = forceBroadcast.map { !$0 } ?? (config.provider != .edgeBroadcast)
        isCalling = true
        isHumanTakeover = false
        todayCallCount += 1
        whisperLog = []
        callLogs = ["[CallPilot] 启动外呼 -> \(target) (\(useLive ? config.provider.title : "Edge-TTS 广播") · \(config.callLanguage.rawValue))"]

        var args = [callerScript, target]
        if useLive {
            args.append("--live")
            if config.provider == .qwenOmni {
                args.append(contentsOf: ["--provider", "qwen_omni"])
            }
            args.append(contentsOf: ["--live-voice", config.liveVoice])
            args.append(contentsOf: ["--silence-ms", "\(config.silenceMs)"])
            args.append(contentsOf: ["--prompt", config.livePrompt])
            if config.recordCalls { args.append("--record") }
        } else {
            args.append("--broadcast")
            args.append(contentsOf: ["--text", config.broadcastText])
            args.append(contentsOf: ["--tts-voice", config.ttsVoice])
            args.append(contentsOf: ["--tts-rate", config.ttsRate])
        }

        var env = ProcessInfo.processInfo.environment
        env["PYTHONUNBUFFERED"] = "1"
        if !config.geminiApiKey.isEmpty {
            env["GEMINI_API_KEY"] = config.geminiApiKey
        }
        if config.provider == .qwenOmni && !config.customApiKey.isEmpty {
            env["DASHSCOPE_API_KEY"] = config.customApiKey
        }

        let runID = UUID()
        activeCallRunID = runID

        do {
            try liveController.start(
                runID: runID,
                pythonArgs: args,
                env: env,
                onLines: { [weak self] callbackRunID, lines in
                    DispatchQueue.main.async {
                        guard let self, self.activeCallRunID == callbackRunID else { return }
                        self.callLogs.append(contentsOf: lines)
                    }
                },
                onExit: { [weak self] callbackRunID, exitCode, isCurrentRun in
                    DispatchQueue.main.async {
                        guard let self, isCurrentRun, self.activeCallRunID == callbackRunID else { return }
                        self.activeCallRunID = nil
                        self.isCalling = false
                        self.callLogs.append("[CallPilot] 通话进程结束 (exit \(exitCode))")
                        self.refreshRecordings()
                    }
                }
            )
        } catch {
            if activeCallRunID == runID {
                activeCallRunID = nil
            }
            isCalling = false
            callLogs.append("[ERROR] 启动失败: \(error.localizedDescription)")
        }
    }

    func stopCall() {
        activeCallRunID = nil
        liveController.stopActive()
        isCalling = false
        callLogs.append("[CallPilot] 已手动终止通话")
    }

    func startBatchQueue(intervalSec: Int = 4, useLive: Bool = false) {
        guard !isBatchRunning, !isCalling else { return }
        saveConfig()
        isBatchRunning = true
        setBatchCancelled(false)
        let indices = batchContacts.indices.filter { batchContacts[$0].selected }
        guard !indices.isEmpty else {
            isBatchRunning = false
            return
        }

        let snapshotContacts = indices.map { ($0, batchContacts[$0]) }
        let scriptPath = callerScript
        let cfg = config

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            for (step, pair) in snapshotContacts.enumerated() {
                let (idx, contact) = pair
                if self.isBatchCancelled() { break }
                DispatchQueue.main.async {
                    self.batchContacts[idx].status = "拨打中..."
                    self.batchProgressText = "正在拨打 \(step + 1)/\(snapshotContacts.count)：\(contact.name) (\(contact.phone))"
                }

                var pyArgs = [scriptPath, contact.phone]
                if useLive {
                    pyArgs.append("--live")
                    if cfg.provider == .qwenOmni { pyArgs.append(contentsOf: ["--provider", "qwen_omni"]) }
                    pyArgs.append(contentsOf: ["--prompt", cfg.livePrompt])
                    if cfg.recordCalls { pyArgs.append("--record") }
                } else {
                    pyArgs.append("--broadcast")
                    pyArgs.append(contentsOf: ["--text", cfg.broadcastText])
                    pyArgs.append(contentsOf: ["--tts-voice", cfg.ttsVoice])
                    pyArgs.append(contentsOf: ["--tts-rate", cfg.ttsRate])
                }

                var env = ProcessInfo.processInfo.environment
                env["PYTHONUNBUFFERED"] = "1"
                if !cfg.geminiApiKey.isEmpty { env["GEMINI_API_KEY"] = cfg.geminiApiKey }
                if !cfg.customApiKey.isEmpty { env["DASHSCOPE_API_KEY"] = cfg.customApiKey }

                let result = CallEngineBridge.runBlockingCall(
                    pythonArgs: pyArgs,
                    env: env,
                    timeoutSec: useLive ? 300 : 120,
                    shouldCancel: { [weak self] in self?.isBatchCancelled() ?? true }
                )

                let finalStatus: String
                if result.cancelled || self.isBatchCancelled() {
                    finalStatus = "已手动中止"
                } else if result.timedOut || result.output.contains("Timeout") || result.output.contains("超时") {
                    finalStatus = "无人接听"
                } else if result.output.contains("播报完毕") || result.output.contains("已接通") {
                    finalStatus = "已接通完成"
                } else if result.exitCode == 0 {
                    finalStatus = "已完成"
                } else {
                    finalStatus = "拨打失败"
                }

                DispatchQueue.main.async {
                    self.batchContacts[idx].status = finalStatus
                }
                if step + 1 < snapshotContacts.count && !self.isBatchCancelled() {
                    Thread.sleep(forTimeInterval: TimeInterval(max(2, intervalSec)))
                }
            }
            let wasCancelled = self.isBatchCancelled()
            DispatchQueue.main.async {
                self.isBatchRunning = false
                self.batchProgressText = wasCancelled ? "队列已停止" : "全部 \(snapshotContacts.count) 位联系人外呼结束"
                self.refreshRecordings()
            }
        }
    }

    func stopBatchQueue() {
        setBatchCancelled(true)
        liveController.stopActive()
    }

    func exportBatchResultsExcel() {
        guard !batchContacts.isEmpty else { return }
        let panel = NSSavePanel()
        panel.allowedContentTypes = [.spreadsheet]
        panel.nameFieldStringValue = "CallPilot_外呼结果_\(Int(Date().timeIntervalSince1970)).xlsx"
        guard panel.runModal() == .OK, let url = panel.url else { return }

        let rows = batchContacts.map { [$0.name, $0.phone, $0.status, $0.note] }
        guard let data = try? JSONSerialization.data(withJSONObject: rows),
              let jsonStr = String(data: data, encoding: .utf8) else { return }
        let py = """
        import json, sys, openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = '外呼结果'
        ws.append(['姓名', '手机号', '外呼状态', '备注'])
        for r in json.loads(sys.argv[1]):
            ws.append(r)
        wb.save(sys.argv[2])
        """
        _ = Self.runShell("python3 -c \(Self.shellQuote(py)) \(Self.shellQuote(jsonStr)) \(Self.shellQuote(url.path))")
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }

    func importExcelContacts() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.spreadsheet, .commaSeparatedText]
        panel.allowsMultipleSelection = false
        panel.title = "选择外呼名单 (.xlsx / .csv)"
        guard panel.runModal() == .OK, let url = panel.url else { return }

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let script = """
            import json, re, sys
            path = sys.argv[1]
            rows = []
            if path.endswith('.csv'):
                import csv
                with open(path, encoding='utf-8-sig') as f:
                    for r in csv.reader(f):
                        rows.append(r)
            else:
                import openpyxl
                wb = openpyxl.load_workbook(path, data_only=True)
                ws = wb.active
                for r in ws.iter_rows(values_only=True):
                    rows.append([str(c or '').strip() for c in r])
            out = []
            for r in rows[1:]:
                line = ' '.join(r)
                m = re.search(r'(1[3-9]\\d{9})', line)
                if m:
                    phone = '+86' + m.group(1)
                    name = next((x for x in r if x and m.group(1) not in x and len(x) <= 8), '未知')
                    out.append({'name': name, 'phone': phone, 'note': line[:40]})
            print(json.dumps(out, ensure_ascii=False))
            """
            let jsonOut = Self.runShell("python3 -c \(Self.shellQuote(script)) \(Self.shellQuote(url.path))")
            guard let data = jsonOut.data(using: .utf8),
                  let arr = try? JSONSerialization.jsonObject(with: data) as? [[String: String]] else { return }
            let contacts = arr.map {
                BatchContact(name: $0["name"] ?? "未知", phone: $0["phone"] ?? "", note: $0["note"] ?? "")
            }
            DispatchQueue.main.async {
                self?.batchContacts = contacts
            }
        }
    }

    func refreshRecordings() {
        let recRoot = URL(fileURLWithPath: Self.realHomePath)
            .appendingPathComponent(".local/share/callpilot/call_records")
        try? FileManager.default.createDirectory(at: recRoot, withIntermediateDirectories: true)
        guard let folders = try? FileManager.default.contentsOfDirectory(
            at: recRoot, includingPropertiesForKeys: [.creationDateKey], options: .skipsHiddenFiles
        ) else {
            recordings = []
            return
        }
        var items: [CallRecordItem] = []
        for folder in folders.sorted(by: { $0.lastPathComponent > $1.lastPathComponent }) {
            let wav = folder.appendingPathComponent("conversation.wav")
            if FileManager.default.fileExists(atPath: wav.path) {
                let attrs = try? FileManager.default.attributesOfItem(atPath: wav.path)
                let bytes = (attrs?[.size] as? Int64) ?? 0
                let kb = String(format: "%.1f KB", Double(bytes) / 1024.0)
                items.append(CallRecordItem(
                    title: folder.lastPathComponent,
                    dateText: folder.lastPathComponent.prefix(15).replacingOccurrences(of: "_", with: " "),
                    wavURL: wav,
                    folderURL: folder,
                    sizeText: kb
                ))
            }
        }
        recordings = items
    }

    func togglePlay(item: CallRecordItem) {
        if playingURL == item.wavURL {
            activeSound?.stop()
            activeSound = nil
            playingURL = nil
            return
        }
        activeSound?.stop()
        if let snd = NSSound(contentsOf: item.wavURL, byReference: true) {
            snd.play()
            activeSound = snd
            playingURL = item.wavURL
        }
    }

    static func runShell(_ cmd: String) -> String {
        CallEngineBridge.runShell(cmd)
    }

    static func shellQuote(_ s: String) -> String {
        "'" + s.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }
}
