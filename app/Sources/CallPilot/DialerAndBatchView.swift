import SwiftUI

struct DialerView: View {
    @Bindable var state: AppState
    @State private var modeIsLive: Bool = true

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                HStack {
                    Text("智能拨号台")
                        .font(.system(size: 22, weight: .bold))
                    Spacer()
                    Picker("", selection: $modeIsLive) {
                        Text("AI 实时互动 (Live)").tag(true)
                        Text("0延迟通知广播").tag(false)
                    }
                    .pickerStyle(.segmented)
                    .frame(width: 280)
                }

                // Dial Input Card
                VStack(alignment: .leading, spacing: 14) {
                    HStack(spacing: 12) {
                        Image(systemName: "phone.fill")
                            .foregroundStyle(.blue)
                        TextField("输入国际格式号码，例如 +8613800138000", text: $state.dialNumber)
                            .textFieldStyle(.plain)
                            .font(.system(size: 18, weight: .medium, design: .monospaced))
                        if state.isCalling {
                            Button(role: .destructive) {
                                state.stopCall()
                            } label: {
                                Label("立即挂断", systemImage: "phone.down.fill")
                                    .padding(.horizontal, 14)
                                    .padding(.vertical, 6)
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(.red)
                        } else {
                            Button {
                                state.startCall(forceBroadcast: !modeIsLive)
                            } label: {
                                Label(modeIsLive ? "发起 AI 互动通话" : "发起极速广播", systemImage: "phone.arrow.up.right.fill")
                                    .padding(.horizontal, 14)
                                    .padding(.vertical, 6)
                            }
                            .buttonStyle(.borderedProminent)
                        }
                    }
                    .padding(14)
                    .background(Color(white: 0.975))
                    .clipShape(RoundedRectangle(cornerRadius: 12))

                    if modeIsLive {
                        VStack(alignment: .leading, spacing: 8) {
                            HStack {
                                Text("AI 角色与通话提示词")
                                    .font(.system(size: 13, weight: .semibold))
                                Spacer()
                                Toggle("自动双轨录音", isOn: $state.config.recordCalls)
                                    .toggleStyle(.switch)
                                    .controlSize(.small)
                            }
                            HStack(spacing: 6) {
                                Text("话术模板：").font(.system(size: 11.5)).foregroundStyle(.secondary)
                                templatePill("活动确认回访") {
                                    state.config.livePrompt = "你是热情简洁的回访专员。先问候对方，然后确认对方明天下午两点能否准时参加直播带货实操课；听取对方回复后简短确认并道别，随后调用 end_call 挂断。"
                                }
                                templatePill("广州粤语亲切通知") {
                                    state.config.livePrompt = "你系一位讲地道广州粤语嘅亲切客服专员。用自然简短嘅粤语同对方打招呼，提醒听日下午两点参加活动，倾完礼貌讲拜拜再调用 end_call 挂机。"
                                }
                                templatePill("自由互动聊天") {
                                    state.config.livePrompt = "你是一位声音自然、反应极快的中文语音通话助手。请用简短、口语化、自然亲切的中文回复，每次1到3句话，聊完调用 end_call 挂断。"
                                }
                            }
                            TextEditor(text: $state.config.livePrompt)
                                .font(.system(size: 13))
                                .frame(height: 86)
                                .padding(8)
                                .background(Color(white: 0.98))
                                .clipShape(RoundedRectangle(cornerRadius: 10))
                                .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.black.opacity(0.08)))
                        }
                    } else {
                        VStack(alignment: .leading, spacing: 8) {
                            Text("通知播报文案（拨号前本机预合成，接通 0ms 开口）")
                                .font(.system(size: 13, weight: .semibold))
                            TextEditor(text: $state.config.broadcastText)
                                .font(.system(size: 13))
                                .frame(height: 86)
                                .padding(8)
                                .background(Color(white: 0.98))
                                .clipShape(RoundedRectangle(cornerRadius: 10))
                                .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.black.opacity(0.08)))
                        }
                    }
                }
                .padding(20)
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 16))
                .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.black.opacity(0.06)))

                // Live Log Console
                VStack(alignment: .leading, spacing: 10) {
                    HStack {
                        Label("实时通话引擎日志", systemImage: "terminal")
                            .font(.system(size: 13, weight: .semibold))
                        Spacer()
                        Button("清空") { state.callLogs.removeAll() }
                            .buttonStyle(.borderless)
                            .font(.system(size: 12))
                    }
                    ScrollView {
                        VStack(alignment: .leading, spacing: 4) {
                            if state.callLogs.isEmpty {
                                Text("等待发起通话… 接通后将实时显示蓝牙 HFP 采样率、WebSocket 延迟与打断事件。")
                                    .foregroundStyle(.secondary)
                                    .font(.system(size: 12, design: .monospaced))
                            } else {
                                ForEach(Array(state.callLogs.enumerated()), id: \.offset) { _, line in
                                    Text(line)
                                        .font(.system(size: 12, design: .monospaced))
                                        .textSelection(.enabled)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                }
                            }
                        }
                        .padding(12)
                    }
                    .frame(height: 200)
                    .background(Color(white: 0.97))
                    .clipShape(RoundedRectangle(cornerRadius: 10))
                }
                .padding(20)
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 16))
                .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.black.opacity(0.06)))
            }
            .padding(24)
        }
        .background(Color(white: 0.985))
    }

    private func templatePill(_ title: String, action: @escaping () -> Void) -> some View {
        Button(title, action: action)
            .buttonStyle(.bordered)
            .controlSize(.mini)
    }
}

struct BatchView: View {
    @Bindable var state: AppState
    @State private var intervalSec: Int = 5
    @State private var batchUseLive: Bool = false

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
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 12))
                .overlay(RoundedRectangle(cornerRadius: 12).stroke(Color.black.opacity(0.06)))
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
                .background(Color.white)
                .clipShape(RoundedRectangle(cornerRadius: 16))
                .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.black.opacity(0.06)))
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
