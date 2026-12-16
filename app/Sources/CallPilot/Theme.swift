import SwiftUI

enum CallPilotThemeMode: String, CaseIterable, Identifiable, Codable {
    case liquidGlass = "liquid_glass"
    case swissPaper = "swiss_paper"
    case obsidianPro = "obsidian_pro"

    var id: String { rawValue }

    var label: String {
        switch self {
        case .liquidGlass: return "玻璃"
        case .swissPaper: return "暖纸"
        case .obsidianPro: return "暗黑"
        }
    }

    var preferredColorScheme: ColorScheme {
        self == .obsidianPro ? .dark : .light
    }

    var canvasBg: Color {
        switch self {
        case .liquidGlass: return Color(red: 0.96, green: 0.97, blue: 0.985)
        case .swissPaper: return Color(red: 0.957, green: 0.945, blue: 0.918)
        case .obsidianPro: return Color(red: 0.055, green: 0.063, blue: 0.078)
        }
    }

    var sidebarBg: Color {
        switch self {
        case .liquidGlass: return Color(red: 0.985, green: 0.99, blue: 1.0)
        case .swissPaper: return Color(red: 0.925, green: 0.902, blue: 0.855)
        case .obsidianPro: return Color(red: 0.071, green: 0.082, blue: 0.110)
        }
    }

    var cardBg: Color {
        switch self {
        case .liquidGlass: return Color.white
        case .swissPaper: return Color(red: 0.988, green: 0.980, blue: 0.961)
        case .obsidianPro: return Color(red: 0.090, green: 0.102, blue: 0.129)
        }
    }

    var recessedBg: Color {
        switch self {
        case .liquidGlass: return Color(red: 0.918, green: 0.941, blue: 0.965)
        case .swissPaper: return Color(red: 0.925, green: 0.906, blue: 0.863)
        case .obsidianPro: return Color(red: 0.043, green: 0.051, blue: 0.067)
        }
    }

    var line: Color {
        switch self {
        case .liquidGlass: return Color.black.opacity(0.08)
        case .swissPaper: return Color(red: 0.875, green: 0.843, blue: 0.780)
        case .obsidianPro: return Color.white.opacity(0.09)
        }
    }

    var accent: Color {
        switch self {
        case .liquidGlass: return Color(red: 0.145, green: 0.388, blue: 0.922)
        case .swissPaper: return Color(red: 0.761, green: 0.255, blue: 0.047)
        case .obsidianPro: return Color(red: 0.220, green: 0.741, blue: 0.973)
        }
    }

    var callerWave: Color {
        switch self {
        case .liquidGlass: return Color(red: 0.008, green: 0.518, blue: 0.780)
        case .swissPaper: return Color(red: 0.059, green: 0.463, blue: 0.431)
        case .obsidianPro: return Color(red: 0.133, green: 0.827, blue: 0.933)
        }
    }

    var aiWave: Color {
        switch self {
        case .liquidGlass: return Color(red: 0.851, green: 0.467, blue: 0.024)
        case .swissPaper: return Color(red: 0.761, green: 0.255, blue: 0.047)
        case .obsidianPro: return Color(red: 0.984, green: 0.749, blue: 0.141)
        }
    }

    var humanWave: Color {
        switch self {
        case .liquidGlass: return Color(red: 0.310, green: 0.275, blue: 0.898)
        case .swissPaper: return Color(red: 0.216, green: 0.188, blue: 0.639)
        case .obsidianPro: return Color(red: 0.506, green: 0.549, blue: 0.973)
        }
    }
}
