import AppKit
import Carbon.HIToolbox
import CoreML
import Foundation
import ImageIO
import Vision

// MARK: - Single-instance lock (for CLI invocations)

private func acquireLock(at path: String) -> Int32? {
    let fd = open(path, O_CREAT | O_RDWR, 0o600)
    guard fd >= 0 else { return nil }
    if flock(fd, LOCK_EX | LOCK_NB) != 0 {
        close(fd)
        return nil
    }
    return fd
}

// MARK: - Capture & OCR

private func captureInteractiveScreenshot(to path: String) -> Bool {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    process.arguments = ["-i", "-x", path]
    process.standardOutput = FileHandle.nullDevice
    process.standardError = FileHandle.nullDevice

    do {
        try process.run()
        process.waitUntilExit()
    } catch {
        fputs("Nie udało się uruchomić screencapture: \(error.localizedDescription)\n", stderr)
        return false
    }

    guard process.terminationStatus == 0 else { return false }
    guard let attrs = try? FileManager.default.attributesOfItem(atPath: path),
          let size = attrs[.size] as? NSNumber,
          size.intValue > 0 else {
        return false
    }
    return true
}

private func loadCGImage(at url: URL) -> CGImage? {
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil) else {
        return nil
    }
    return CGImageSourceCreateImageAtIndex(source, 0, nil)
}

private func recognizeText(in image: CGImage) throws -> String {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    request.automaticallyDetectsLanguage = true
    request.recognitionLanguages = ["pl-PL", "en-US"]
    if let devices = try? request.supportedComputeStageDevices[.main],
       let cpuDevice = devices.first(where: { if case .cpu = $0 { return true }; return false }) {
        request.setComputeDevice(cpuDevice, for: .main)
    }

    let handler = VNImageRequestHandler(cgImage: image, options: [:])
    try handler.perform([request])

    guard let observations = request.results, !observations.isEmpty else {
        return ""
    }

    let lines = observations.compactMap { $0.topCandidates(1).first?.string }
    return lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
}

private func copyToClipboard(_ text: String) {
    let pasteboard = NSPasteboard.general
    pasteboard.clearContents()
    pasteboard.setString(text, forType: .string)
}

// MARK: - Non-activating floating HUD toast (daemon mode)

@MainActor
private final class HUDController {
    private var panel: NSPanel?
    private var dismissWorkItem: DispatchWorkItem?

    func show(message: String) {
        dismissWorkItem?.cancel()
        panel?.orderOut(nil)

        let label = NSTextField(labelWithString: message)
        label.font = NSFont.systemFont(ofSize: 13, weight: .medium)
        label.textColor = .labelColor
        label.alignment = .center
        label.sizeToFit()

        let paddingX: CGFloat = 20
        let paddingY: CGFloat = 10
        let width = max(160, label.frame.width + paddingX * 2)
        let height = label.frame.height + paddingY * 2

        let screen = NSScreen.screens.first(where: { NSMouseInRect(NSEvent.mouseLocation, $0.frame, false) })
            ?? NSScreen.main
            ?? NSScreen.screens.first
        let visibleFrame = screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let originX = visibleFrame.midX - width / 2
        let originY = visibleFrame.minY + 90

        let hud = NSPanel(
            contentRect: NSRect(x: originX, y: originY, width: width, height: height),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        hud.level = .floating
        hud.isOpaque = false
        hud.backgroundColor = .clear
        hud.hasShadow = true
        hud.ignoresMouseEvents = true
        hud.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient]

        let visualEffect = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        visualEffect.material = .hudWindow
        visualEffect.blendingMode = .behindWindow
        visualEffect.state = .active
        visualEffect.wantsLayer = true
        visualEffect.layer?.cornerRadius = height / 2
        visualEffect.layer?.masksToBounds = true

        label.frame = NSRect(
            x: paddingX,
            y: (height - label.frame.height) / 2,
            width: width - paddingX * 2,
            height: label.frame.height
        )
        visualEffect.addSubview(label)
        hud.contentView = visualEffect

        hud.alphaValue = 0
        hud.orderFrontRegardless()
        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.12
            hud.animator().alphaValue = 1
        }
        panel = hud

        let work = DispatchWorkItem { [weak self] in
            guard let self, let current = self.panel else { return }
            NSAnimationContext.runAnimationGroup({ ctx in
                ctx.duration = 0.25
                current.animator().alphaValue = 0
            }, completionHandler: {
                MainActor.assumeIsolated {
                    current.orderOut(nil)
                    if self.panel === current {
                        self.panel = nil
                    }
                }
            })
        }
        dismissWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.4, execute: work)
    }
}

// MARK: - Global Hotkey Daemon (Cmd + Shift + E)

@MainActor
private final class HotkeyDaemon {
    static let shared = HotkeyDaemon()

    private let hud = HUDController()
    private let workerQueue = DispatchQueue(label: "local.screen-ocr.worker", qos: .userInitiated)
    private var hotKeyRef: EventHotKeyRef?
    private var eventHandlerRef: EventHandlerRef?
    private var isCapturing = false

    func start() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)

        var eventType = EventTypeSpec(
            eventClass: OSType(kEventClassKeyboard),
            eventKind: UInt32(kEventHotKeyPressed)
        )

        let statusHandler = InstallEventHandler(
            GetApplicationEventTarget(),
            { _, _, _ -> OSStatus in
                DispatchQueue.main.async {
                    HotkeyDaemon.shared.triggerCapture()
                }
                return noErr
            },
            1,
            &eventType,
            nil,
            &eventHandlerRef
        )

        guard statusHandler == noErr else {
            fputs("InstallEventHandler failed: \(statusHandler)\n", stderr)
            exit(1)
        }

        let hotKeyID = EventHotKeyID(signature: 0x534F4352, id: 1) // 'SOCR'
        let modifiers = UInt32(cmdKey | shiftKey)
        let statusReg = RegisterEventHotKey(
            UInt32(kVK_ANSI_E),
            modifiers,
            hotKeyID,
            GetApplicationEventTarget(),
            0,
            &hotKeyRef
        )

        guard statusReg == noErr else {
            fputs("RegisterEventHotKey (Cmd+Shift+E) failed: \(statusReg)\n", stderr)
            exit(1)
        }

        fputs("screen-ocr daemon ready: global hotkey Cmd+Shift+E registered\n", stderr)
        fflush(stderr)
        app.run()
    }

    private func triggerCapture() {
        guard !isCapturing else { return }
        isCapturing = true

        workerQueue.async {
            let tmpPath = (NSTemporaryDirectory() as NSString)
                .appendingPathComponent("screen-ocr-\(UUID().uuidString).png")
            let tmpURL = URL(fileURLWithPath: tmpPath)

            defer {
                try? FileManager.default.removeItem(at: tmpURL)
                DispatchQueue.main.async {
                    HotkeyDaemon.shared.isCapturing = false
                }
            }

            guard captureInteractiveScreenshot(to: tmpPath) else {
                // Cancelled via Esc — stay completely silent.
                return
            }

            guard let cgImage = loadCGImage(at: tmpURL) else {
                DispatchQueue.main.async {
                    HotkeyDaemon.shared.hud.show(message: "Błąd odczytu zrzutu")
                }
                return
            }

            do {
                let text = try recognizeText(in: cgImage)
                DispatchQueue.main.async {
                    if text.isEmpty {
                        HotkeyDaemon.shared.hud.show(message: "Nie wykryto tekstu")
                    } else {
                        copyToClipboard(text)
                        HotkeyDaemon.shared.hud.show(message: "Skopiowano tekst (\(text.count) zn.)")
                    }
                }
            } catch {
                DispatchQueue.main.async {
                    HotkeyDaemon.shared.hud.show(message: "Błąd OCR")
                }
            }
        }
    }
}

// MARK: - Entry Point

var inputFilePath: String?
var shouldCopy = true
var daemonMode = false

let args = Array(CommandLine.arguments.dropFirst())
var idx = 0
while idx < args.count {
    switch args[idx] {
    case "--daemon":
        daemonMode = true
        idx += 1
    case "--file":
        if idx + 1 < args.count {
            inputFilePath = args[idx + 1]
            idx += 2
        } else {
            fputs("Brak ścieżki po --file\n", stderr)
            exit(2)
        }
    case "--no-copy":
        shouldCopy = false
        idx += 1
    default:
        idx += 1
    }
}

if daemonMode {
    let lockPath = "/tmp/screen-ocr-daemon-\(getuid()).lock"
    guard acquireLock(at: lockPath) != nil else {
        fputs("screen-ocr daemon already running\n", stderr)
        exit(0)
    }
    MainActor.assumeIsolated {
        HotkeyDaemon.shared.start()
    }
} else {
    let lockPath = "/tmp/screen-ocr-\(getuid()).lock"
    guard let lockFD = acquireLock(at: lockPath) else {
        exit(0)
    }
    defer {
        flock(lockFD, LOCK_UN)
        close(lockFD)
    }

    let imageURL: URL
    var shouldDeleteTempFile = false

    if let providedPath = inputFilePath {
        imageURL = URL(fileURLWithPath: providedPath)
    } else {
        let tmpPath = (NSTemporaryDirectory() as NSString)
            .appendingPathComponent("screen-ocr-\(UUID().uuidString).png")
        imageURL = URL(fileURLWithPath: tmpPath)
        shouldDeleteTempFile = true

        if !captureInteractiveScreenshot(to: tmpPath) {
            try? FileManager.default.removeItem(at: imageURL)
            exit(0)
        }
    }

    defer {
        if shouldDeleteTempFile {
            try? FileManager.default.removeItem(at: imageURL)
        }
    }

    guard let cgImage = loadCGImage(at: imageURL) else {
        fputs("Nie udało się wczytać obrazu\n", stderr)
        exit(1)
    }

    do {
        let text = try recognizeText(in: cgImage)
        if text.isEmpty {
            print("Nie wykryto tekstu")
            exit(0)
        }
        if shouldCopy {
            copyToClipboard(text)
            print("Skopiowano tekst (\(text.count) zn.)")
        } else {
            print(text)
        }
    } catch {
        fputs("Błąd OCR: \(error.localizedDescription)\n", stderr)
        exit(1)
    }
}
