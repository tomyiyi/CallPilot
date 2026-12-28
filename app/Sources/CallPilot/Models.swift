import Foundation

enum NavTab: String, CaseIterable, Identifiable {
    case setup = "设备与引导"
    case dialer = "拨号台"
    case batch = "批量外呼"
    case toolkit = "v3.0 引擎"
    case models = "模型与音色"
    case records = "录音记录"
    case about = "关于"

    var id: String { rawValue }

    var icon: String {
        switch self {
        case .setup: return "iphone.and.arrow.forward"
        case .dialer: return "phone.fill"
        case .batch: return "list.bullet.rectangle.portrait"
        case .toolkit: return "sparkles.rectangle.stack"
        case .models: return "cpu"
        case .records: return "waveform.circle"
        case .about: return "info.circle"
        }
    }
}

enum VoiceProvider: String, CaseIterable, Identifiable, Codable {
    case geminiLive = "gemini_live"
    case edgeBroadcast = "edge_broadcast"
    case qwenOmni = "qwen_omni"
    case doubaoRealtime = "doubao_realtime"
    case openaiRealtime = "openai_realtime"
    case custom = "custom"

    var id: String { rawValue }

    var title: String {
        switch self {
        case .geminiLive: return "Google Gemini Live"
        case .edgeBroadcast: return "本机 Edge-TTS 极速广播"
        case .qwenOmni: return "通义千问 Qwen-Omni"
        case .doubaoRealtime: return "豆包 Realtime 语音"
        case .openaiRealtime: return "OpenAI Realtime API"
        case .custom: return "自定义模型 / 接口"
        }
    }

    var badge: String {
        switch self {
        case .geminiLive: return "0元免费 · 140ms · 需代理"
        case .edgeBroadcast: return "0元免费 · 免代理 · 0延迟"
        case .qwenOmni: return "按量低价 · 免代理 · 支持粤语"
        case .doubaoRealtime: return "¥0.1-0.3/分 · 免代理 · 超拟人"
        case .openaiRealtime: return "¥1.5-2/分 · 需代理"
        case .custom: return "自定义 · 支持离线/中转"
        }
    }

    var subtitle: String {
        switch self {
        case .geminiLive:
            return "当前已免费接入（Google Pro Free Tier 无限次）。需开启 10808 极速隧道，支持秒级打断与 AI 自动挂机。"
        case .edgeBroadcast:
            return "完全免费且免代理。拨号前本机预合成 16kHz PCM，接通 0ms 开口、不卡顿，最适合活动通知与批量外呼。"
        case .qwenOmni:
            return "阿里云 DashScope（qwen-omni-turbo-realtime），国内直连免代理，新号送百万 Token，支持粤语及多方言。"
        case .doubaoRealtime:
            return "火山引擎端到端实时语音大模型，国内直连免代理，带呼吸感与情绪停顿，中文拟人度天花板。"
        case .openaiRealtime:
            return "支持 gpt-4o-realtime-preview 及兼容 OpenAI Realtime WebSocket 协议的第三方中转，英文最强。"
        case .custom:
            return "填写任意自定义 Base URL、API Key 与 Model ID，也支持 M5 本地离线级联（SenseVoice + Ollama + CosyVoice2）。"
        }
    }

    var defaultModelId: String {
        switch self {
        case .geminiLive: return "models/gemini-4-live"
        case .edgeBroadcast: return "zh-CN-XiaoxiaoNeural"
        case .qwenOmni: return "qwen-omni-turbo-realtime"
        case .doubaoRealtime: return "doubao-realtime-voice"
        case .openaiRealtime: return "gpt-4o-realtime-preview"
        case .custom: return "custom-voice-model"
        }
    }

    var defaultEndpoint: String {
        switch self {
        case .geminiLive: return "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
        case .edgeBroadcast: return "local://edge-tts"
        case .qwenOmni: return "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
        case .doubaoRealtime: return "wss://openspeech.bytedance.com/api/v3/realtime/dialogue"
        case .openaiRealtime: return "wss://api.openai.com/v1/realtime"
        case .custom: return "https://api.example.com/v1"
        }
    }
}

enum CallLanguage: String, CaseIterable, Identifiable, Codable {
    case mandarin = "普通话"
    case cantonese = "广州粤语"
    case english = "English"

    var id: String { rawValue }
}

struct QuickContact: Identifiable, Codable, Hashable {
    var id: String = UUID().uuidString
    var name: String
    var phone: String
    var tag: String
    var defaultScenarioIndex: Int = 0
}

struct AppConfig: Codable {
    var provider: VoiceProvider = .geminiLive
    var geminiApiKey: String = ""
    var customEndpoint: String = ""
    var customApiKey: String = ""
    var customModelId: String = ""
    var liveVoice: String = "Aoede"
    var ttsVoice: String = "zh-CN-XiaoxiaoNeural"
    var ttsRate: String = "+15%"
    var silenceMs: Int = 400
    var gainDb: Double = 6.0
    var recordCalls: Bool = true
    var broadcastText: String = "您好！这里是智能通知中心。通知您，这是一条由 CallPilot 灵犀外呼发送的测试语音通知，祝您工作顺利，再见！"
    var livePrompt: String = "你是一位声音自然、反应极快的中文语音通话助手。正在通过真实电话与对方实时聊天。请用简短、口语化、自然亲切的中文回复，每次回复尽量控制在1到3句话以内。如果对方明确表示要挂电话或说再见，请简短道别后调用 end_call 工具挂断电话。"
    // v2.0 新增字段（向后兼容旧版 config.json）
    var themeMode: CallPilotThemeMode = .liquidGlass
    var callLanguage: CallLanguage = .mandarin
    var dailyCallLimit: Int = 20

    init() {}

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        provider = (try? c.decode(VoiceProvider.self, forKey: .provider)) ?? .geminiLive
        geminiApiKey = (try? c.decode(String.self, forKey: .geminiApiKey)) ?? ""
        customEndpoint = (try? c.decode(String.self, forKey: .customEndpoint)) ?? ""
        customApiKey = (try? c.decode(String.self, forKey: .customApiKey)) ?? ""
        customModelId = (try? c.decode(String.self, forKey: .customModelId)) ?? ""
        liveVoice = (try? c.decode(String.self, forKey: .liveVoice)) ?? "Aoede"
        ttsVoice = (try? c.decode(String.self, forKey: .ttsVoice)) ?? "zh-CN-XiaoxiaoNeural"
        ttsRate = (try? c.decode(String.self, forKey: .ttsRate)) ?? "+15%"
        silenceMs = (try? c.decode(Int.self, forKey: .silenceMs)) ?? 400
        gainDb = (try? c.decode(Double.self, forKey: .gainDb)) ?? 6.0
        recordCalls = (try? c.decode(Bool.self, forKey: .recordCalls)) ?? true
        broadcastText = (try? c.decode(String.self, forKey: .broadcastText)) ?? "您好！这里是智能通知中心。通知您，这是一条由 CallPilot 灵犀外呼发送的测试语音通知，祝您工作顺利，再见！"
        livePrompt = (try? c.decode(String.self, forKey: .livePrompt)) ?? "你是一位声音自然、反应极快的中文语音通话助手。正在通过真实电话与对方实时聊天。请用简短、口语化、自然亲切的中文回复，每次回复尽量控制在1到3句话以内。如果对方明确表示要挂电话或说再见，请简短道别后调用 end_call 工具挂断电话。"
        themeMode = (try? c.decode(CallPilotThemeMode.self, forKey: .themeMode)) ?? .liquidGlass
        callLanguage = (try? c.decode(CallLanguage.self, forKey: .callLanguage)) ?? .mandarin
        dailyCallLimit = (try? c.decode(Int.self, forKey: .dailyCallLimit)) ?? 20
    }
}

struct BatchContact: Identifiable, Hashable {
    let id = UUID()
    var name: String
    var phone: String
    var note: String
    var status: String = "待拨打"
    var selected: Bool = true
}

struct CallRecordItem: Identifiable {
    let id = UUID()
    let title: String
    let dateText: String
    let wavURL: URL
    let folderURL: URL
    let sizeText: String
}
