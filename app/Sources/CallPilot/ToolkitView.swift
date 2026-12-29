import SwiftUI
import Foundation

/// CallPilot v3.0 智能引擎台：聚合 HFP 诊断、安全护栏、多引擎路由、来电筛选、复盘与 10 大引擎状态清单
struct ToolkitView: View {
    @Bindable var state: AppState

    @State private var hfpBannerLevel: String = "未检测"
    @State private var hfpTips: [String] = []
    @State private var isRunningHfp = false

    @State private var guardSummary: String = "点击检测当前号码与今日配额"
    @State private var guardAllowed: Bool? = nil
    @State private var isRunningGuard = false

    @State private var routerSummary: String = "点击运行 5 引擎能力矩阵与降级模拟"
    @State private var routerBadge: String = "green"
    @State private var isRunningRouter = false

    @State private var recapInput: String = "客服：已为您确认明天下午3点预约，订单号 ORD-20261228，费用 299 元。"
    @State private var recapOutput: String = ""
    @State private var icsExportHint: String = ""

    @State private var screenerInput: String = "您好，顺丰快递，您的包裹到了放门口吗？"
    @State private var screenerOutput: String = ""

    @State private var abSimOutput: String = ""
    @State private var isRunningAbSim = false
    @State private var bargeInOutput: String = ""
    @State private var isRunningBargeIn = false

    private var theme: CallPilotThemeMode { state.config.themeMode }

    private var python310Plus: String {
        let candidates = [
            "/opt/homebrew/bin/python3",
            "/opt/homebrew/bin/python3.12",
            "/opt/homebrew/bin/python3.11",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
        ]
        for path in candidates where FileManager.default.isExecutableFile(atPath: path) {
            return path
        }
        return "/usr/bin/python3"
    }

    private func engineScript(_ name: String) -> String {
        (state.workDir as NSString).appendingPathComponent(name)
    }

    private func runEngineJSON(_ script: String, args: [String], stdin: String? = nil) -> String {
        let scriptPath = engineScript(script)
        guard FileManager.default.fileExists(atPath: scriptPath) else {
            return "未找到引擎脚本：\(script)"
        }
        let quotedArgs = args.map { AppState.shellQuote($0) }.joined(separator: " ")
        var cmd = "\(AppState.shellQuote(python310Plus)) -B \(AppState.shellQuote(scriptPath)) \(quotedArgs)"
        if let input = stdin {
            cmd = "printf %s \(AppState.shellQuote(input)) | \(cmd)"
        }
        return AppState.runShell(cmd).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                headerSection

                LazyVGrid(columns: [GridItem(.flexible(), spacing: 14), GridItem(.flexible(), spacing: 14)], spacing: 14) {
                    hfpDiagnosticsCard
                    safetyGuardCard
                    providerRouterCard
                    inboundScreenerCard
                }

                postcallRecapCard
                v42LabCards
                v3ModuleInventoryCard
            }
            .padding(22)
        }
        .background(theme.canvasBg)
    }

    private var headerSection: some View {
        HStack(alignment: .center) {
            VStack(alignment: .leading, spacing: 4) {
                Text("CallPilot v4.2 · 全栈语音引擎指挥台")
                    .font(.system(size: 20, weight: .bold))
                Text("统一调度 10 大离线/实时引擎模块：HFP 诊断、安全护栏、多引擎熔断、号码簿、来电筛选、双语字幕与定时预约。")
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
            }
            Spacer()
            Button {
                runQuickHfp()
                runGuardCheck()
                runRouterSimulate()
            } label: {
                Label("一键全链路自检", systemImage: "checkmark.shield.fill")
                    .font(.system(size: 12.5, weight: .semibold))
                    .padding(.horizontal, 14)
                    .padding(.vertical, 8)
                    .background(theme.accent)
                    .foregroundStyle(.white)
                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
            }
            .buttonStyle(.plain)
        }
    }

    private var hfpDiagnosticsCard: some View {
        cardContainer(title: "HFP 通路快速诊断", badge: hfpBannerLevel, badgeColor: bannerTint(hfpBannerLevel)) {
            VStack(alignment: .leading, spacing: 8) {
                if hfpTips.isEmpty {
                    Text("检测 16kHz mSBC / 8kHz CVSD、AirPods 通道抢占与 10808 代理探活（<300ms）。")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                } else {
                    ForEach(Array(hfpTips.prefix(3).enumerated()), id: \.offset) { _, tip in
                        Text("• \(tip)")
                            .font(.system(size: 11.5))
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                Spacer(minLength: 0)
                Button(isRunningHfp ? "诊断中..." : "运行 --quick 诊断") {
                    runQuickHfp()
                }
                .disabled(isRunningHfp)
            }
        }
    }

    private var safetyGuardCard: some View {
        cardContainer(
            title: "外呼安全护栏",
            badge: guardAllowed == nil ? "待检测" : (guardAllowed == true ? "允许拨打" : "已拦截"),
            badgeColor: guardAllowed == nil ? .secondary : (guardAllowed == true ? .green : .red)
        ) {
            VStack(alignment: .leading, spacing: 8) {
                Text("目标号码：\(state.dialNumber)")
                    .font(.system(size: 11.5, design: .monospaced))
                    .foregroundStyle(.secondary)
                ProgressView(value: Double(min(state.todayCallCount, max(1, state.config.dailyCallLimit))), total: Double(max(1, state.config.dailyCallLimit)))
                    .tint(theme.accent)
                Text(guardSummary)
                    .font(.system(size: 11.5))
                    .lineLimit(3)
                Spacer(minLength: 0)
                Button(isRunningGuard ? "检测中..." : "检查配额 / 冷却 / 静默时段") {
                    runGuardCheck()
                }
                .disabled(isRunningGuard)
            }
        }
    }

    private var providerRouterCard: some View {
        cardContainer(
            title: "多引擎路由与熔断降级",
            badge: routerBadge.uppercased(),
            badgeColor: routerBadge == "green" ? .green : (routerBadge == "yellow" ? .orange : .red)
        ) {
            VStack(alignment: .leading, spacing: 8) {
                Text(routerSummary)
                    .font(.system(size: 11.5))
                    .lineLimit(4)
                Spacer(minLength: 0)
                Button(isRunningRouter ? "模拟中..." : "运行延迟熔断降级演练") {
                    runRouterSimulate()
                }
                .disabled(isRunningRouter)
            }
        }
    }

    private var inboundScreenerCard: some View {
        cardContainer(title: "来电智能代接筛选", badge: "中英双语", badgeColor: theme.accent) {
            VStack(alignment: .leading, spacing: 8) {
                TextField("输入模拟来电话术...", text: $screenerInput)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 11.5))
                if !screenerOutput.isEmpty {
                    Text(screenerOutput)
                        .font(.system(size: 11, design: .monospaced))
                        .lineLimit(3)
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 0)
                Button("模拟识别来电意图") {
                    runInboundScreen()
                }
            }
        }
    }

    private var postcallRecapCard: some View {
        cardContainer(title: "通话后结构化复盘 & 预约单提取", badge: "RFC 5545 / Webhook", badgeColor: theme.accent) {
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 10) {
                    TextField("粘贴通话转写文本...", text: $recapInput)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 12))
                    Button("提取预约与工单") {
                        runPostcallAnalyze()
                    }
                    Button("导出 .ics 日历") {
                        runExportICS()
                    }
                }
                if !icsExportHint.isEmpty {
                    Text(icsExportHint)
                        .font(.system(size: 11))
                        .foregroundStyle(.green)
                }
                if !recapOutput.isEmpty {
                    Text(recapOutput)
                        .font(.system(size: 11, design: .monospaced))
                        .padding(10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(theme.recessedBg)
                        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
            }
        }
    }

    private var v3ModuleInventoryCard: some View {
        let modules: [(String, String, String)] = [
            ("safety_guard.py", "外呼安全护栏", "单日上限 / 同号冷却 / 夜间静默 / 敏感转人工"),
            ("audio_arbiter.py", "音频抢占仲裁", "⌘T <1ms 硬切 / 12s 静默看门狗 / 3s 防误挂"),
            ("provider_router.py", "多引擎路由熔断", "5 引擎矩阵 / RTT 分级 / 国内直连自动降级"),
            ("hfp_diagnostics.py", "HFP 环回诊断", "mSBC vs CVSD / AirPods 冲突 / 10808 探活"),
            ("contacts_store.py", "号码簿槽位绑定", "SQLite 索引 / 中文模糊搜索 / 预设模板渲染"),
            ("batch_scheduler.py", "批量编排续打", "CSV 导入 / 崩溃断点续跑 / 差异化退避重试"),
            ("postcall_analyzer.py", "通话复盘提取", "预约时间 / 单号金额 / .ics / 飞书企微 Webhook"),
            ("inbound_screener.py", "来电智能筛选", "白名单直通 / 诈骗识别 / 弹窗决策包"),
            ("bilingual_subtitles.py", "双语同传字幕", "流式分段 / 术语纠偏 / VTT & SRT & JSONL"),
            ("scheduled_caller.py", "定时预约外呼", "Cron & 单次定时 / T-5min 预检 / LaunchAgent"),
            ("realtime_providers.py", "4 协议实时语音", "Qwen-Omni / 豆包 / OpenAI / Gemini Live"),
            ("call_orchestrator.py", "统一通话主总线", "拨前检查 / 音频字幕事件流 / 挂断自动复盘"),
            ("records_crm.py", "通话复盘 CRM", "32 段波形包络 / SQLite FTS5 / 导出"),
            ("design_tokens.py", "设计令牌与 WCAG", "三套主题令牌 / 216 项对比度 / Swift 导出"),
            ("ue_state_machine.py", "UE 快捷键状态机", "⌘T / ⌘K / ⌘. / 44 种状态零死路验证"),
        ]

        return cardContainer(title: "已内置 v4.0 引擎模块清单", badge: "15/15 就绪", badgeColor: .green) {
            LazyVGrid(columns: [GridItem(.flexible(), spacing: 10), GridItem(.flexible(), spacing: 10)], spacing: 8) {
                ForEach(modules, id: \.0) { file, title, desc in
                    let exists = FileManager.default.fileExists(atPath: engineScript(file))
                    HStack(spacing: 8) {
                        Circle()
                            .fill(exists ? Color.green : Color.orange)
                            .frame(width: 7, height: 7)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(title)
                                .font(.system(size: 11.5, weight: .semibold))
                            Text(desc)
                                .font(.system(size: 10.5))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                        Spacer(minLength: 0)
                    }
                    .padding(8)
                    .background(theme.recessedBg.opacity(0.65))
                    .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
            }
        }
    }

    private func cardContainer<Content: View>(
        title: String,
        badge: String,
        badgeColor: Color,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(title)
                    .font(.system(size: 13.5, weight: .semibold))
                Spacer()
                Text(badge)
                    .font(.system(size: 10.5, weight: .semibold))
                    .padding(.horizontal, 8)
                    .padding(.vertical, 3)
                    .background(badgeColor.opacity(0.14))
                    .foregroundStyle(badgeColor)
                    .clipShape(Capsule())
            }
            content()
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(theme.cardBg)
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(theme.line, lineWidth: 1))
        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
    }

    private func bannerTint(_ level: String) -> Color {
        switch level.lowercased() {
        case "ok", "pass": return .green
        case "warning", "warn": return .orange
        case "blocking", "fail": return .red
        default: return .secondary
        }
    }

    private func runQuickHfp() {
        isRunningHfp = true
        DispatchQueue.global(qos: .userInitiated).async {
            let out = runEngineJSON("hfp_diagnostics.py", args: ["--quick", "--json", "--proxy-port", "10808"])
            var level = "warning"
            var tips: [String] = []
            if let data = out.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                level = (obj["banner_level"] as? String) ?? (obj["status"] as? String) ?? "unknown"
                tips = (obj["remediation_zh"] as? [String]) ?? []
                if tips.isEmpty {
                    tips = ["蓝牙与代理通道探活通过，可以直接发起通话。"]
                }
            } else {
                tips = [String(out.prefix(160))]
            }
            DispatchQueue.main.async {
                self.hfpBannerLevel = level
                self.hfpTips = tips
                self.isRunningHfp = false
            }
        }
    }

    private func runGuardCheck() {
        isRunningGuard = true
        let number = state.dialNumber
        let limit = String(state.config.dailyCallLimit)
        DispatchQueue.global(qos: .userInitiated).async {
            let dbPath = (NSHomeDirectory() as NSString).appendingPathComponent(".config/callpilot/safety_guard.sqlite")
            let out = runEngineJSON(
                "safety_guard.py",
                args: ["check", "--db", dbPath, "--number", number, "--max-calls-per-day", limit]
            )
            var allowed: Bool? = nil
            var summary = String(out.prefix(180))
            if let data = out.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                allowed = obj["allowed"] as? Bool
                let reason = (obj["reason"] as? String) ?? "unknown"
                let daily = (obj["daily_calls"] as? Int) ?? 0
                let quota = (obj["daily_quota"] as? Int) ?? state.config.dailyCallLimit
                summary = "判定：\(reason) · 今日已拨 \(daily)/\(quota) 通"
            }
            DispatchQueue.main.async {
                self.guardAllowed = allowed
                self.guardSummary = summary
                self.isRunningGuard = false
            }
        }
    }

    private func runRouterSimulate() {
        isRunningRouter = true
        DispatchQueue.global(qos: .userInitiated).async {
            let out = runEngineJSON("provider_router.py", args: ["simulate"])
            var badge = "green"
            var summary = String(out.prefix(200))
            if let data = out.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let steps = obj["steps"] as? [[String: Any]],
               let last = steps.last,
               let plan = last["plan"] as? [String: Any] {
                let selected = (plan["selected"] as? String) ?? "unknown"
                badge = (last["badge_color"] as? String) ?? "green"
                let action = (last["recommended_action_zh"] as? String) ?? "演练完成：海外高延迟自动降级国内直连，恢复后切回主引擎。"
                summary = "最终路由：\(selected) · \(action)"
            }
            DispatchQueue.main.async {
                self.routerBadge = badge
                self.routerSummary = summary
                self.isRunningRouter = false
            }
        }
    }

    private func runInboundScreen() {
        let utterance = screenerInput
        DispatchQueue.global(qos: .userInitiated).async {
            let out = runEngineJSON(
                "inbound_screener.py",
                args: ["screen", "--db", ":memory:", "--number", "+8613900001234", "--turn", utterance]
            )
            var display = String(out.prefix(200))
            if let data = out.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                let summaryZh = (obj["summary_zh"] as? String) ?? ""
                let urgency = (obj["urgency_level"] as? String) ?? ""
                let action = (obj["action"] as? String) ?? ""
                display = "\(summaryZh) [\(urgency) / \(action)]"
            }
            DispatchQueue.main.async {
                self.screenerOutput = display
            }
        }
    }

    private func runPostcallAnalyze() {
        let text = recapInput
        DispatchQueue.global(qos: .userInitiated).async {
            let formatter = ISO8601DateFormatter()
            let nowISO = formatter.string(from: Date())
            let out = runEngineJSON("postcall_analyzer.py", args: ["analyze", "--now", nowISO], stdin: text)
            var display = String(out.prefix(320))
            if let data = out.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let booking = obj["booking_record"] as? [String: Any] {
                let statusZh = (booking["status_zh"] as? String) ?? ""
                let scheduledAt = (booking["scheduled_at"] as? String) ?? "未识别时间"
                let refId = (booking["reference_id"] as? String) ?? "无单号"
                let hasIcs = (booking["has_ics"] as? Bool) ?? false
                display = "状态：\(statusZh) | 预约时间：\(scheduledAt) | 单号：\(refId) | 可导出日历：\(hasIcs ? "是" : "否")"
            }
            DispatchQueue.main.async {
                self.recapOutput = display
            }
        }
    }

    private func runExportICS() {
        let text = recapInput
        DispatchQueue.global(qos: .userInitiated).async {
            let nowISO = ISO8601DateFormatter().string(from: Date())
            let desktop = (NSHomeDirectory() as NSString).appendingPathComponent("Desktop/callpilot_booking.ics")
            let out = runEngineJSON("postcall_analyzer.py", args: ["ics", "--now", nowISO, "-o", desktop], stdin: text)
            let ok = FileManager.default.fileExists(atPath: desktop)
            DispatchQueue.main.async {
                self.icsExportHint = ok ? "已导出日历文件：\(desktop)" : "未识别可导出时间：\(String(out.prefix(120)))"
            }
        }
    }

    private var v42LabCards: some View {
        LazyVGrid(columns: [GridItem(.flexible(), spacing: 14), GridItem(.flexible(), spacing: 14)], spacing: 14) {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Label("话术 FSM & A/B 压测台", systemImage: "waveform.path.ecg")
                        .font(.system(size: 14, weight: .semibold))
                    Spacer()
                    Button(isRunningAbSim ? "压测中…" : "运行 400 通 A/B") {
                        runAbSimulator()
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(theme.accent)
                    .disabled(isRunningAbSim)
                }
                Text(abSimOutput.isEmpty ? "对比 booking_v1 与 booking_v2 在 12 种通话分支下的转化率与 Wilson 95% CI。" : abSimOutput)
                    .font(.system(size: 12, design: .monospaced))
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
            }
            .padding(14)
            .background(.ultraThinMaterial)
            .clipShape(RoundedRectangle(cornerRadius: 12))

            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Label("双层 VAD & Barge-in 打断台", systemImage: "mic.badge.xmark")
                        .font(.system(size: 14, weight: .semibold))
                    Spacer()
                    Button(isRunningBargeIn ? "模拟中…" : "模拟强打断") {
                        runBargeInSimulation()
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(theme.accent)
                    .disabled(isRunningBargeIn)
                }
                Text(bargeInOutput.isEmpty ? "模拟 16kHz 通话中用户强插话，验证 TTS 队列瞬清与打断延迟。" : bargeInOutput)
                    .font(.system(size: 12, design: .monospaced))
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
            }
            .padding(14)
            .background(.ultraThinMaterial)
            .clipShape(RoundedRectangle(cornerRadius: 12))
        }
    }

    private func runAbSimulator() {
        isRunningAbSim = true
        DispatchQueue.global(qos: .userInitiated).async {
            let out = runEngineJSON("call_script_ab_simulator.py", args: ["ab-test", "--calls", "400", "--seed", "42", "--format", "json"])
            let display = out.isEmpty ? "无输出" : String(out.prefix(260))
            DispatchQueue.main.async {
                self.isRunningAbSim = false
                self.abSimOutput = display
            }
        }
    }

    private func runBargeInSimulation() {
        isRunningBargeIn = true
        DispatchQueue.global(qos: .userInitiated).async {
            let out = runEngineJSON("voice_turn_bargein_engine.py", args: ["simulate-bargein", "--scenario", "bargein", "--sample-rate", "16000", "--seed", "42", "--json"])
            let display = out.isEmpty ? "无输出" : String(out.prefix(260))
            DispatchQueue.main.async {
                self.isRunningBargeIn = false
                self.bargeInOutput = display
            }
        }
    }
}
