import SwiftUI
import AppKit

private struct RefProject: Identifiable {
    let id: String
    let name: String
    let repoSlug: String
    let learned: String
    let icon: String
}

private let callPilotReferences: [RefProject] = [
    RefProject(
        id: "hfpilot",
        name: "HFPilot",
        repoSlug: "maratsarbasov/HFPilot",
        learned: "零硬件 macOS Skywalk 蓝牙 HFP 底层协议、withheld_credits 低延迟流控、PyAV 重采样与 end_call 挂机",
        icon: "antenna.radiowaves.left.and.right"
    ),
    RefProject(
        id: "pipecat",
        name: "Pipecat",
        repoSlug: "pipecat-ai/pipecat",
        learned: "模块化实时语音流水线与 Pipecat Flows 结构化外呼状态机架构",
        icon: "point.3.connected.trianglepath.dotted"
    ),
    RefProject(
        id: "livekit-agents",
        name: "LiveKit Agents",
        repoSlug: "livekit/agents",
        learned: "语义级防误打断（Semantic Turn Detection）与通话中原生 MCP 工具调用思路",
        icon: "waveform.and.mic"
    ),
    RefProject(
        id: "xiaozhi-esp32",
        name: "XiaoZhi ESP32",
        repoSlug: "78/xiaozhi-esp32",
        learned: "MIT 开源语音 AI 助手人设模板库与本地 MCP 意图回调生态",
        icon: "cpu"
    ),
    RefProject(
        id: "bolna",
        name: "Bolna",
        repoSlug: "bolna-ai/bolna",
        learned: "自托管 AI 外呼架构、通话结束自动摘要与意向打标回写 Excel/CRM",
        icon: "phone.badge.checkmark"
    ),
    RefProject(
        id: "dograh",
        name: "Dograh",
        repoSlug: "dograh-hq/dograh",
        learned: "可视化外呼工作流与批量名单防骚扰队列看板设计",
        icon: "flowchart"
    ),
    RefProject(
        id: "agy-switch",
        name: "AGY Switch",
        repoSlug: "tomyiyi/agy-switch",
        learned: "兄弟项目：纯本地原生 macOS SwiftUI Bento 卡片、关于页与开源致敬体系",
        icon: "sparkles.rectangle.stack"
    ),
    RefProject(
        id: "cc-switch",
        name: "CC-Switch",
        repoSlug: "farion1231/cc-switch",
        learned: "清爽的关于主卡、版本检查提醒与快捷入口排版范式",
        icon: "square.grid.3x3.topleft.filled"
    )
]

private struct ReleaseNote: Identifiable {
    let id: String
    let version: String
    let date: String
    let headline: String
    let items: [(tag: String, color: Color, text: String)]
}

private let callPilotReleases: [ReleaseNote] = [
    ReleaseNote(
        id: "v1.1.0",
        version: "v1.1.0",
        date: "2026-12-16",
        headline: "批量队列连打 + 导出 Excel + 通义千问免代理粤语引擎",
        items: [
            ("新增", .green, "吸收 Dograh / Bolna：批量外呼支持一键队列自动连打、自定义间隔、实时状态胶囊与导出 Excel 结果"),
            ("新增", .green, "底层正式接通阿里云通义千问 Qwen-Omni Realtime（国内直连免代理，支持粤语及多方言）"),
            ("新增", .green, "吸收 XiaoZhi / Pipecat：拨号台内置高频话术模板一键切换（活动回访 / 广州粤语 / 自由对话）")
        ]
    ),
    ReleaseNote(
        id: "v1.0.0",
        version: "v1.0.0",
        date: "2026-12-16",
        headline: "首个原生 macOS SwiftUI + CLI 双形态版本",
        items: [
            ("新增", .green, "原生 SwiftUI 极简纯白桌面端 + 专属 Apple Liquid Glass 声波电话 Logo"),
            ("新增", .green, "设备与引导 4 步闭环：自动检测 HFPilot 驱动、iPhone 配对、10808 极速隧道与 App 内一键开关蓝牙"),
            ("新增", .green, "6 大语音模型矩阵：Gemini Live（免费 140ms）、Edge-TTS 0 延迟广播、通义 Qwen-Omni（粤语）、豆包 Realtime、OpenAI Realtime 与自定义模型"),
            ("改进", .blue, "吸收 HFPilot withheld_credits 低延迟流控、PyAV 连续重采样、40ms 上行分包与秒级打断清队列"),
            ("新增", .green, "双形态调用（App + CLI）、实时 WebSocket 握手测速、Excel/CSV 批量名单导入与双轨混音录音试听")
        ]
    )
]

struct RadarItem: Codable {
    let tag: String
    let stars: Int
    let publishedAt: String
    let title: String
}

struct AboutView: View {
    @Bindable var state: AppState
    @AppStorage("callpilot_hide_star_banner") private var hideStarBanner: Bool = false
    @State private var showChangelogSheet: Bool = false
    @State private var checkStatusText: String = ""
    @State private var isCheckingUpdate: Bool = false
    @State private var radarMap: [String: RadarItem] = [:]
    @State private var isScanningRadar: Bool = false
    @State private var radarStatus: String = ""

    private let repoURL = "https://github.com/tomyiyi/CallPilot"
    private let releasesURL = "https://github.com/tomyiyi/CallPilot/releases"
    private let issuesURL = "https://github.com/tomyiyi/CallPilot/issues"
    private let hfpilotReleasesURL = "https://github.com/maratsarbasov/HFPilot/releases"
    private let currentVersion = "1.1.0"

    private static let cachedLogo: NSImage? = {
        if let path = Bundle.main.path(forResource: "logo", ofType: "png"),
           let img = NSImage(contentsOfFile: path) {
            return img
        }
        return NSImage(named: "AppIcon")
    }()

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                // 顶部标题栏（对标 AGY Switch）
                HStack(spacing: 8) {
                    Image(systemName: "info.circle")
                        .font(.system(size: 16, weight: .semibold))
                        .foregroundStyle(.blue)
                    Text("关于")
                        .font(.system(size: 18, weight: .bold))
                    Spacer()
                    Text("MIT 开源 · by Tom (@tomyiyi)")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }

                // 1. 核心身份与更新主卡
                VStack(alignment: .leading, spacing: 14) {
                    HStack(spacing: 14) {
                        if let logo = Self.cachedLogo {
                            Image(nsImage: logo)
                                .resizable()
                                .interpolation(.high)
                                .frame(width: 52, height: 52)
                                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                        }
                        VStack(alignment: .leading, spacing: 3) {
                            Text("CallPilot · 灵犀外呼")
                                .font(.system(size: 17, weight: .semibold))
                            HStack(spacing: 6) {
                                Text("版本 v\(currentVersion)")
                                    .font(.system(size: 12, design: .monospaced))
                                    .foregroundStyle(.secondary)
                                Text("·").foregroundStyle(.secondary)
                                Text("零硬件 macOS 蓝牙 HFP AI 语音外呼工作台（App + CLI 双形态）")
                                    .font(.system(size: 12))
                                    .foregroundStyle(.secondary)
                                    .lineLimit(1)
                            }
                        }
                        Spacer()
                        Button {
                            checkGitHubUpdate()
                        } label: {
                            HStack(spacing: 5) {
                                if isCheckingUpdate {
                                    ProgressView().controlSize(.mini)
                                } else {
                                    Image(systemName: "arrow.clockwise")
                                        .font(.system(size: 11, weight: .semibold))
                                }
                                Text(isCheckingUpdate ? "检查中..." : "检查更新")
                                    .font(.system(size: 12, weight: .medium))
                            }
                            .padding(.horizontal, 12)
                            .padding(.vertical, 6)
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(isCheckingUpdate)
                    }

                    if !checkStatusText.isEmpty {
                        Divider()
                        HStack(spacing: 6) {
                            Image(systemName: "checkmark.circle.fill")
                                .font(.system(size: 11))
                                .foregroundStyle(.green)
                            Text(checkStatusText)
                                .font(.system(size: 12))
                                .foregroundStyle(.secondary)
                        }
                    }

                    Divider()

                    // 5 个快捷操作按钮
                    HStack(spacing: 8) {
                        quickLinkBtn("GitHub 仓库", icon: "globe") { openURL(repoURL) }
                        quickLinkBtn("近期更新", icon: "sparkles") { showChangelogSheet = true }
                        quickLinkBtn("下载 HFPilot 驱动", icon: "arrow.down.circle") { openURL(hfpilotReleasesURL) }
                        quickLinkBtn("Releases 发布", icon: "shippingbox") { openURL(releasesURL) }
                        quickLinkBtn("反馈建议", icon: "bubble.left.and.exclamationmark.bubble.right") { openURL(issuesURL) }
                        Spacer()
                    }

                    // 底部 Star 引导条（可关闭）
                    if !hideStarBanner {
                        HStack(spacing: 10) {
                            Image(systemName: "star.fill")
                                .font(.system(size: 13))
                                .foregroundStyle(.orange)
                            Text("如果 CallPilot 帮到了你，欢迎在 GitHub 点个 Star，这是项目持续迭代的最大动力")
                                .font(.system(size: 12, weight: .medium))
                            Spacer()
                            Button("去点 Star") { openURL(repoURL) }
                                .buttonStyle(.bordered)
                                .controlSize(.small)
                            Button {
                                hideStarBanner = true
                            } label: {
                                Image(systemName: "xmark")
                                    .font(.system(size: 10, weight: .semibold))
                                    .foregroundStyle(.secondary)
                            }
                            .buttonStyle(.plain)
                        }
                        .padding(12)
                        .background(Color.orange.opacity(0.08))
                        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                    }
                }
                .padding(20)
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).stroke(Color.black.opacity(0.07)))

                // 2. 必备伴侣驱动 & CLI 双形态卡（对标 AGY Switch Companion Card）
                HStack(spacing: 14) {
                    VStack(alignment: .leading, spacing: 6) {
                        HStack(spacing: 6) {
                            Image(systemName: "antenna.radiowaves.left.and.right")
                                .foregroundStyle(.blue)
                            Text("HFPilot 蓝牙底层驱动")
                                .font(.system(size: 13.5, weight: .semibold))
                            Spacer()
                            Text(state.isHFPilotInstalled ? "已安装" : "未安装")
                                .font(.system(size: 10.5, weight: .semibold))
                                .padding(.horizontal, 8)
                                .padding(.vertical, 2)
                                .background(state.isHFPilotInstalled ? Color.green.opacity(0.14) : Color.orange.opacity(0.14))
                                .foregroundStyle(state.isHFPilotInstalled ? .green : .orange)
                                .clipShape(Capsule())
                        }
                        Text("提供 macOS Skywalk HFP 蓝牙通话底层与 iPhone 首次配对能力，零硬件无线外呼必装。")
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                        HStack(spacing: 8) {
                            Button("前往 GitHub 下载") { openURL(hfpilotReleasesURL) }
                                .buttonStyle(.bordered)
                                .controlSize(.small)
                            Button("重新检测") { state.refreshEnvironment() }
                                .buttonStyle(.borderless)
                                .controlSize(.small)
                        }
                        .padding(.top, 2)
                    }
                    .padding(16)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Color.white)
                    .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                    .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).stroke(Color.black.opacity(0.07)))

                    VStack(alignment: .leading, spacing: 6) {
                        HStack(spacing: 6) {
                            Image(systemName: "terminal.fill")
                                .foregroundStyle(.purple)
                            Text("CLI 命令行 & Agent 模式")
                                .font(.system(size: 13.5, weight: .semibold))
                            Spacer()
                            Text("双形态就绪")
                                .font(.system(size: 10.5, weight: .semibold))
                                .padding(.horizontal, 8)
                                .padding(.vertical, 2)
                                .background(Color.blue.opacity(0.12))
                                .foregroundStyle(.blue)
                                .clipShape(Capsule())
                        }
                        Text("除本 App 图形界面外，所有广播与 Live 互动能力均可直接通过终端脚本或 AI Agent 调用。")
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                        HStack(spacing: 8) {
                            Button("复制 Live 命令") {
                                state.copyToClipboard("python3 ~/.local/share/callpilot/callpilot_cli.py +8613800138000 --live --record")
                            }
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                            Button("复制广播命令") {
                                state.copyToClipboard("python3 ~/.local/share/callpilot/callpilot_cli.py +8613800138000 --broadcast")
                            }
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                        }
                        .padding(.top, 2)
                    }
                    .padding(16)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Color.white)
                    .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
                    .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).stroke(Color.black.opacity(0.07)))
                }

                // 3. 开源生态致敬与竞品更新雷达（2 列，完整收录参考项目）
                VStack(alignment: .leading, spacing: 12) {
                    HStack {
                        Label("开源生态致敬 & 竞品更新雷达", systemImage: "radar")
                            .font(.system(size: 14, weight: .semibold))
                        if !radarStatus.isEmpty {
                            Text(radarStatus)
                                .font(.system(size: 11))
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button {
                            scanCompetitorRadar()
                        } label: {
                            HStack(spacing: 4) {
                                if isScanningRadar {
                                    ProgressView().controlSize(.mini)
                                } else {
                                    Image(systemName: "arrow.triangle.2.circlepath")
                                        .font(.system(size: 11))
                                }
                                Text(isScanningRadar ? "扫描 GitHub 中..." : "扫描竞品最新动态")
                                    .font(.system(size: 11.5, weight: .medium))
                            }
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                        .disabled(isScanningRadar)
                    }

                    LazyVGrid(columns: [GridItem(.flexible(), spacing: 12), GridItem(.flexible(), spacing: 12)], spacing: 12) {
                        ForEach(callPilotReferences) { ref in
                            let radar = radarMap[ref.repoSlug]
                            Button {
                                openURL("https://github.com/\(ref.repoSlug)/releases")
                            } label: {
                                HStack(alignment: .top, spacing: 10) {
                                    Image(systemName: ref.icon)
                                        .font(.system(size: 15))
                                        .foregroundStyle(.blue)
                                        .frame(width: 28, height: 28)
                                        .background(Color.blue.opacity(0.09))
                                        .clipShape(RoundedRectangle(cornerRadius: 7))
                                    VStack(alignment: .leading, spacing: 4) {
                                        HStack(spacing: 6) {
                                            Text(ref.name)
                                                .font(.system(size: 13, weight: .semibold))
                                                .foregroundStyle(.primary)
                                            if let radar {
                                                Text("★ \(radar.stars)")
                                                    .font(.system(size: 10, design: .monospaced))
                                                    .foregroundStyle(.orange)
                                                if !radar.tag.isEmpty {
                                                    Text(radar.tag)
                                                        .font(.system(size: 10, weight: .semibold, design: .monospaced))
                                                        .padding(.horizontal, 5)
                                                        .padding(.vertical, 1)
                                                        .background(Color.green.opacity(0.14))
                                                        .foregroundStyle(.green)
                                                        .clipShape(Capsule())
                                                }
                                            } else {
                                                Text(ref.repoSlug)
                                                    .font(.system(size: 10.5, design: .monospaced))
                                                    .foregroundStyle(.secondary)
                                                    .lineLimit(1)
                                            }
                                        }
                                        Text(ref.learned)
                                            .font(.system(size: 11.5))
                                            .foregroundStyle(.secondary)
                                            .multilineTextAlignment(.leading)
                                            .fixedSize(horizontal: false, vertical: true)
                                        if let radar, !radar.title.isEmpty {
                                            Text("最新动态（\(radar.publishedAt)）：\(radar.title) → 点击评估引入")
                                                .font(.system(size: 10.5, weight: .medium))
                                                .foregroundStyle(.blue)
                                                .lineLimit(1)
                                        }
                                    }
                                    Spacer(minLength: 0)
                                }
                                .padding(12)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(Color(white: 0.985))
                                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                                .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(Color.black.opacity(0.05)))
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
                .padding(20)
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).stroke(Color.black.opacity(0.07)))
            }
            .padding(24)
        }
        .background(Color(white: 0.985))
        .sheet(isPresented: $showChangelogSheet) {
            ChangelogSheet(releases: callPilotReleases)
        }
    }

    private func quickLinkBtn(_ title: String, icon: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 5) {
                Image(systemName: icon)
                    .font(.system(size: 11))
                Text(title)
                    .font(.system(size: 12))
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 5)
        }
        .buttonStyle(.bordered)
        .controlSize(.small)
    }

    private func openURL(_ raw: String) {
        if let url = URL(string: raw) {
            NSWorkspace.shared.open(url)
        }
    }

    private func checkGitHubUpdate() {
        isCheckingUpdate = true
        checkStatusText = ""
        DispatchQueue.global(qos: .userInitiated).async {
            let api = "https://api.github.com/repos/tomyiyi/CallPilot/releases/latest"
            let out = AppState.runShell("curl -sS --max-time 6 '\(api)'")
            DispatchQueue.main.async {
                self.isCheckingUpdate = false
                if let data = out.data(using: .utf8),
                   let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                   let tag = obj["tag_name"] as? String {
                    self.checkStatusText = tag == "v\(self.currentVersion)"
                        ? "当前已是最新版本 (\(tag))"
                        : "发现新版本 \(tag)，可前往 GitHub Releases 下载"
                } else {
                    self.checkStatusText = "当前版本 v\(self.currentVersion)（仓库发布 Release 后将自动检测更新）"
                }
            }
        }
    }

    private func scanCompetitorRadar() {
        guard !isScanningRadar else { return }
        isScanningRadar = true
        radarStatus = "正在拉取 8 个竞品仓库..."
        let slugs = callPilotReferences.map(\.repoSlug)
        DispatchQueue.global(qos: .userInitiated).async {
            let py = """
            import json, sys, urllib.request
            slugs = json.loads(sys.argv[1])
            out = {}
            for s in slugs:
                try:
                    req = urllib.request.Request(f'https://api.github.com/repos/{s}', headers={'User-Agent': 'CallPilot'})
                    with urllib.request.urlopen(req, timeout=5) as r:
                        repo = json.loads(r.read())
                    stars = repo.get('stargazers_count', 0)
                    tag, pub, title = '', (repo.get('pushed_at') or '')[:10], ''
                    try:
                        req2 = urllib.request.Request(f'https://api.github.com/repos/{s}/releases/latest', headers={'User-Agent': 'CallPilot'})
                        with urllib.request.urlopen(req2, timeout=5) as r2:
                            rel = json.loads(r2.read())
                        tag = rel.get('tag_name') or ''
                        pub = (rel.get('published_at') or pub)[:10]
                        title = (rel.get('name') or tag)[:42]
                    except Exception:
                        pass
                    out[s] = {'tag': tag, 'stars': stars, 'publishedAt': pub, 'title': title}
                except Exception:
                    pass
            print(json.dumps(out, ensure_ascii=False))
            """
            let slugsJson = (try? String(data: JSONEncoder().encode(slugs), encoding: .utf8)) ?? "[]"
            let raw = AppState.runShell("python3 -c \(AppState.shellQuote(py)) \(AppState.shellQuote(slugsJson)) 2>/dev/null")
            let parsed = (raw.data(using: .utf8).flatMap { try? JSONDecoder().decode([String: RadarItem].self, from: $0) }) ?? [:]
            DispatchQueue.main.async {
                self.isScanningRadar = false
                self.radarMap = parsed
                self.radarStatus = parsed.isEmpty ? "扫描受限（稍后再试）" : "已同步 \(parsed.count) 个项目最新 Release"
            }
        }
    }
}

private struct ChangelogSheet: View {
    let releases: [ReleaseNote]
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Label("近期更新日志", systemImage: "sparkles")
                    .font(.system(size: 16, weight: .bold))
                Spacer()
                Button("关闭") { dismiss() }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
            }
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    ForEach(releases) { rel in
                        VStack(alignment: .leading, spacing: 8) {
                            HStack {
                                Text(rel.version)
                                    .font(.system(size: 14, weight: .bold, design: .monospaced))
                                Text(rel.date)
                                    .font(.system(size: 11.5))
                                    .foregroundStyle(.secondary)
                                Text("· \(rel.headline)")
                                    .font(.system(size: 12.5, weight: .medium))
                            }
                            ForEach(Array(rel.items.enumerated()), id: \.offset) { _, item in
                                HStack(alignment: .top, spacing: 8) {
                                    Text(item.tag)
                                        .font(.system(size: 10.5, weight: .semibold))
                                        .padding(.horizontal, 6)
                                        .padding(.vertical, 2)
                                        .background(item.color.opacity(0.14))
                                        .foregroundStyle(item.color)
                                        .clipShape(Capsule())
                                    Text(item.text)
                                        .font(.system(size: 12.5))
                                        .foregroundStyle(.primary)
                                }
                            }
                        }
                    }
                }
            }
        }
        .padding(20)
        .frame(width: 560, height: 380)
    }
}
