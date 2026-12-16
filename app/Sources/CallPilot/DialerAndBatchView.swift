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
}

struct BatchView: View {
    @Bindable var state: AppState

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                VStack(alignment: .leading, spacing: 4) {
                    Text("批量名单外呼")
                        .font(.system(size: 22, weight: .bold))
                    Text("导入 Excel (.xlsx) 或 CSV 名单，自动提取手机号并支持一键通知拨打")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button {
                    state.importExcelContacts()
                } label: {
                    Label("导入 Excel / CSV", systemImage: "doc.badge.plus")
                }
                .buttonStyle(.borderedProminent)
            }

            if state.batchContacts.isEmpty {
                VStack(spacing: 12) {
                    Image(systemName: "tablecells")
                        .font(.system(size: 36))
                        .foregroundStyle(.secondary)
                    Text("暂未导入名单")
                        .font(.system(size: 15, weight: .medium))
                    Text("点击右上角「导入 Excel / CSV」，例如《12月17日直播带货活动》名单，系统将自动识别姓名与手机号。")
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
                            .frame(width: 80, alignment: .leading)
                        Text(contact.phone)
                            .font(.system(size: 13, design: .monospaced))
                            .frame(width: 140, alignment: .leading)
                        Text(contact.note)
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                        Spacer()
                        Button("单呼播报") {
                            state.selectedTab = .dialer
                            state.dialNumber = contact.phone
                            state.startCall(overrideNumber: contact.phone, forceBroadcast: true)
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    }
                    .padding(.vertical, 2)
                }
                .clipShape(RoundedRectangle(cornerRadius: 14))
            }
        }
        .padding(24)
        .background(Color(white: 0.985))
    }
}
