// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "CallPilot",
    platforms: [.macOS(.v14)],
    products: [
        .executable(name: "CallPilot", targets: ["CallPilot"])
    ],
    targets: [
        .executableTarget(
            name: "CallPilot",
            path: "Sources/CallPilot"
        )
    ]
)
