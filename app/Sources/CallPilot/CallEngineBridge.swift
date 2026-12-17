import Foundation
import Darwin

enum CallEngineBridge {
    struct BatchCallResult: Sendable {
        let exitCode: Int32
        let output: String
        let timedOut: Bool
        let cancelled: Bool
    }

    private struct TempCapture {
        let url: URL
        let handle: FileHandle

        static func create(prefix: String) throws -> TempCapture {
            let base = FileManager.default.temporaryDirectory
            let name = ".\(prefix)-\(UUID().uuidString).log"
            let url = base.appendingPathComponent(name)
            let fd = open(url.path, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
            guard fd >= 0 else {
                throw NSError(
                    domain: NSPOSIXErrorDomain,
                    code: Int(errno),
                    userInfo: [NSLocalizedDescriptionKey: "无法创建私有临时输出文件"]
                )
            }
            return TempCapture(url: url, handle: FileHandle(fileDescriptor: fd, closeOnDealloc: true))
        }

        func readAndCleanup() -> String {
            try? handle.synchronize()
            try? handle.close()
            let data = (try? Data(contentsOf: url)) ?? Data()
            try? FileManager.default.removeItem(at: url)
            return String(decoding: data, as: UTF8.self)
        }

        func cleanup() {
            try? handle.close()
            try? FileManager.default.removeItem(at: url)
        }
    }

    static func terminateProcessTree(_ proc: Process, graceSec: TimeInterval = 0.6) {
        let pid = proc.processIdentifier
        guard pid > 0, proc.isRunning else { return }
        _ = kill(pid, SIGTERM)
        let deadline = Date().addingTimeInterval(max(0.05, graceSec))
        while proc.isRunning && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.03)
        }
        if proc.isRunning {
            _ = kill(pid, SIGKILL)
        }
    }

    static func runShell(_ cmd: String, timeoutSec: TimeInterval = 15) -> String {
        guard let capture = try? TempCapture.create(prefix: "callpilot-sh") else {
            return ""
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/zsh")
        proc.arguments = ["-c", cmd]
        proc.standardInput = FileHandle.nullDevice
        proc.standardOutput = capture.handle
        proc.standardError = capture.handle

        do {
            try proc.run()
        } catch {
            capture.cleanup()
            return ""
        }

        let deadline = Date().addingTimeInterval(max(1.0, timeoutSec))
        while proc.isRunning {
            if Date() >= deadline {
                terminateProcessTree(proc)
                break
            }
            Thread.sleep(forTimeInterval: 0.03)
        }

        return capture.readAndCleanup()
    }

    static func runBlockingCall(
        pythonArgs: [String],
        env: [String: String],
        timeoutSec: TimeInterval = 180,
        shouldCancel: @escaping @Sendable () -> Bool
    ) -> BatchCallResult {
        guard let capture = try? TempCapture.create(prefix: "callpilot-batch") else {
            return BatchCallResult(exitCode: -1, output: "", timedOut: false, cancelled: false)
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        proc.arguments = ["python3"] + pythonArgs
        proc.environment = env
        proc.standardInput = FileHandle.nullDevice
        proc.standardOutput = capture.handle
        proc.standardError = capture.handle

        do {
            try proc.run()
        } catch {
            capture.cleanup()
            return BatchCallResult(
                exitCode: -1,
                output: "[ERROR] 启动失败: \(error.localizedDescription)",
                timedOut: false,
                cancelled: false
            )
        }

        let deadline = Date().addingTimeInterval(max(5.0, timeoutSec))
        var timedOut = false
        var cancelled = false

        while proc.isRunning {
            if shouldCancel() {
                cancelled = true
                terminateProcessTree(proc)
                break
            }
            if Date() >= deadline {
                timedOut = true
                terminateProcessTree(proc)
                break
            }
            Thread.sleep(forTimeInterval: 0.1)
        }

        let exitCode: Int32 = proc.isRunning ? -1 : proc.terminationStatus
        let output = capture.readAndCleanup()
        return BatchCallResult(
            exitCode: exitCode,
            output: output,
            timedOut: timedOut,
            cancelled: cancelled
        )
    }
}

final class LiveCallController: @unchecked Sendable {
    private final class LineBuffer {
        private var pending = Data()

        func append(_ chunk: Data) -> [String] {
            guard !chunk.isEmpty else { return [] }
            pending.append(chunk)
            var lines: [String] = []
            while let nlIndex = pending.firstIndex(of: 0x0A) {
                let slice = pending[pending.startIndex..<nlIndex]
                var line = String(decoding: slice, as: UTF8.self)
                if line.hasSuffix("\r") {
                    line.removeLast()
                }
                if !line.isEmpty {
                    lines.append(line)
                }
                pending.removeSubrange(pending.startIndex...nlIndex)
            }
            return lines
        }

        func finish() -> [String] {
            guard !pending.isEmpty else { return [] }
            var line = String(decoding: pending, as: UTF8.self)
            pending.removeAll(keepingCapacity: false)
            if line.hasSuffix("\r") {
                line.removeLast()
            }
            return line.isEmpty ? [] : [line]
        }
    }

    private let lock = NSLock()
    private var currentRunID: UUID?
    private var activeProcess: Process?

    @discardableResult
    func start(
        pythonArgs: [String],
        env: [String: String],
        onLines: @escaping @Sendable ([String]) -> Void,
        onExit: @escaping @Sendable (Int32, Bool) -> Void
    ) throws -> UUID {
        stopActive()

        let runID = UUID()
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        proc.arguments = ["python3"] + pythonArgs
        proc.environment = env
        proc.standardInput = FileHandle.nullDevice

        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe

        let bufferLock = NSLock()
        let lineBuffer = LineBuffer()
        let readHandle = pipe.fileHandleForReading

        readHandle.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            guard let self, self.isCurrent(runID) else { return }
            bufferLock.lock()
            let lines = lineBuffer.append(data)
            bufferLock.unlock()
            if !lines.isEmpty {
                onLines(lines)
            }
        }

        proc.terminationHandler = { [weak self] finishedProc in
            readHandle.readabilityHandler = nil
            let tailData = readHandle.readDataToEndOfFile()
            bufferLock.lock()
            var finalLines = lineBuffer.append(tailData)
            finalLines.append(contentsOf: lineBuffer.finish())
            bufferLock.unlock()
            try? readHandle.close()

            let isCurrent = self?.clearIfCurrent(runID) ?? false
            if isCurrent && !finalLines.isEmpty {
                onLines(finalLines)
            }
            onExit(finishedProc.terminationStatus, isCurrent)
        }

        lock.lock()
        currentRunID = runID
        activeProcess = proc
        lock.unlock()

        do {
            try proc.run()
            try? pipe.fileHandleForWriting.close()
        } catch {
            readHandle.readabilityHandler = nil
            try? readHandle.close()
            try? pipe.fileHandleForWriting.close()
            _ = clearIfCurrent(runID)
            throw error
        }

        return runID
    }

    func stopActive() {
        lock.lock()
        let proc = activeProcess
        activeProcess = nil
        currentRunID = nil
        lock.unlock()

        if let proc {
            CallEngineBridge.terminateProcessTree(proc)
        }
    }

    private func isCurrent(_ runID: UUID) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return currentRunID == runID
    }

    private func clearIfCurrent(_ runID: UUID) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard currentRunID == runID else { return false }
        currentRunID = nil
        activeProcess = nil
        return true
    }
}
