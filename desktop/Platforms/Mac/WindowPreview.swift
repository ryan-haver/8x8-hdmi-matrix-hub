import AppKit
import CoreImage
import CoreMedia
import CoreVideo
import Metal
import QuartzCore
import ScreenCaptureKit

// Enforce the deadline even when a frame callback beats a delayed watchdog.
struct PreviewDeadline {
    private var lastFrame: CFTimeInterval

    init(start: CFTimeInterval) { lastFrame = start }

    func isFresh(at now: CFTimeInterval) -> Bool {
        now >= lastFrame && now - lastFrame < 5
    }

    mutating func acceptCompletion(at now: CFTimeInterval) -> Bool {
        guard isFresh(at: now) else { return false }
        lastFrame = now
        return true
    }
}

// D2 bench experiment only. Keep out of the packaged client. A dedicated
// AppKit host can call WindowPreview.show() after a local operator action.
// Use a nonprivate pattern on an undocked MacBook. No external presenter,
// controller, file output, audio output or automatic retries.
@available(macOS 15.2, *)
@MainActor
final class WindowPreview: NSObject, NSWindowDelegate, SCContentSharingPickerObserver,
                           SCStreamDelegate, SCStreamOutput {
    private static var current: WindowPreview?

    static func show() -> Bool {
        guard current == nil, localScreenOnly(), let device = MTLCreateSystemDefaultDevice(),
              let preview = WindowPreview(device: device) else { return false }
        current = preview
        preview.window.center()
        preview.window.makeKeyAndOrderFront(nil)
        return true
    }

    private static func localScreenOnly() -> Bool {
        var count: UInt32 = 0
        let id = CGMainDisplayID()
        return CGGetOnlineDisplayList(0, nil, &count) == .success && count == 1 &&
            CGDisplayIsBuiltin(id) != 0 && CGDisplayIsActive(id) != 0 &&
            CGDisplayIsInMirrorSet(id) == 0 && CGDisplayIsAsleep(id) == 0
    }

    private let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 640, height: 416),
                                  styleMask: [.titled, .closable], backing: .buffered, defer: false)
    private let picker = SCContentSharingPicker.shared
    private let surface = CAMetalLayer()
    private let commands: MTLCommandQueue
    private let context: CIContext
    private var observing = false
    private var capture: SCStream?
    private var watchdog: Timer?
    private var frames = PreviewDeadline(start: 0)

    private init?(device: MTLDevice) {
        guard let queue = device.makeCommandQueue() else { return nil }
        commands = queue
        context = CIContext(mtlCommandQueue: queue)
        super.init()
        window.isReleasedWhenClosed = false
        window.title = "Matrix Hub • Local preview only • Use a test pattern"
        window.delegate = self
        let canvas = NSView(frame: NSRect(x: 0, y: 56, width: 640, height: 360))
        surface.device = device
        surface.framebufferOnly = false
        surface.pixelFormat = .bgra8Unorm
        canvas.layer = surface
        canvas.wantsLayer = true
        window.contentView?.addSubview(canvas)
        let choose = NSButton(title: "Choose one window…", target: self, action: #selector(pick(_:)))
        choose.frame = NSRect(x: 12, y: 10, width: 210, height: 36)
        let stop = NSButton(title: "Stop", target: self, action: #selector(closePreview))
        stop.frame = NSRect(x: 520, y: 10, width: 108, height: 36)
        stop.keyEquivalent = "\u{1b}"
        window.contentView?.addSubview(choose)
        window.contentView?.addSubview(stop)

        NotificationCenter.default.addObserver(self, selector: #selector(interrupted(_:)),
            name: NSApplication.didChangeScreenParametersNotification, object: nil)
        for name in [NSWorkspace.willSleepNotification, NSWorkspace.screensDidSleepNotification,
                     NSWorkspace.sessionDidResignActiveNotification] {
            NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(interrupted(_:)),
                                                             name: name, object: nil)
        }
    }

    @objc private func interrupted(_ note: Notification) { closePreview() }
    @objc private func closePreview() { window.close() }

    func windowWillClose(_ notification: Notification) {
        guard Self.current === self else { return }
        Self.current = nil
        surface.isHidden = true
        watchdog?.invalidate()
        NotificationCenter.default.removeObserver(self)
        NSWorkspace.shared.notificationCenter.removeObserver(self)
        if observing {
            picker.remove(self)
            picker.isActive = false
        }
        if let stream = capture {
            capture = nil
            try? stream.removeStreamOutput(self, type: .screen)
            stream.stopCapture(completionHandler: nil)
        }
    }

    @objc private func pick(_ sender: NSButton) {
        guard !observing, !picker.isActive, Self.localScreenOnly() else { closePreview(); return }
        sender.isEnabled = false
        observing = true
        var options = SCContentSharingPickerConfiguration()
        options.allowedPickerModes = [.singleWindow]
        options.allowsChangingSelectedContent = false
        picker.defaultConfiguration = options
        picker.add(self)
        picker.isActive = true
        picker.present()
    }

    nonisolated func contentSharingPicker(_ picker: SCContentSharingPicker,
                                         didUpdateWith filter: SCContentFilter, for stream: SCStream?) {
        DispatchQueue.main.async { [weak self] in
            guard let self, Self.current === self else { return }
            guard stream == nil, self.capture == nil, filter.style == .window,
                  filter.includedWindows.count == 1, let selected = filter.includedWindows.first,
                  selected.windowID != 0, selected.isOnScreen,
                  let owner = selected.owningApplication,
                  owner.processID != ProcessInfo.processInfo.processIdentifier,
                  Self.localScreenOnly() else { self.closePreview(); return }
            self.start(filter)
        }
    }

    nonisolated func contentSharingPicker(_ picker: SCContentSharingPicker, didCancelFor stream: SCStream?) {
        DispatchQueue.main.async { [weak self] in self?.closePreview() }
    }

    nonisolated func contentSharingPickerStartDidFailWithError(_ error: Error) {
        DispatchQueue.main.async { [weak self] in self?.closePreview() }
    }

    nonisolated func stream(_ stream: SCStream, didStopWithError error: Error) {
        DispatchQueue.main.async { [weak self] in self?.closePreview() }
    }

    nonisolated func outputVideoEffectDidStart(for stream: SCStream) {
        DispatchQueue.main.async { [weak self] in self?.closePreview() }
    }

    private func start(_ filter: SCContentFilter) {
        let settings = SCStreamConfiguration()
        settings.capturesAudio = false
        settings.captureMicrophone = false
        settings.includeChildWindows = false
        settings.showsCursor = false
        let scale = CGFloat(filter.pointPixelScale)
        let size = filter.contentRect.size
        guard scale.isFinite, scale > 0, size.width > 0, size.height > 0,
              size.width * scale <= 16384, size.height * scale <= 16384 else { closePreview(); return }
        settings.width = Int((size.width * scale).rounded(.up))
        settings.height = Int((size.height * scale).rounded(.up))
        settings.minimumFrameInterval = .zero
        settings.preservesAspectRatio = true
        settings.pixelFormat = kCVPixelFormatType_32BGRA
        settings.queueDepth = 3
        let stream = SCStream(filter: filter, configuration: settings, delegate: self)
        do {
            try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: .main)
        } catch {
            closePreview()
            return
        }
        capture = stream
        frames = PreviewDeadline(start: CACurrentMediaTime())
        watchdog = Timer.scheduledTimer(timeInterval: 0.5, target: self, selector: #selector(checkFrames(_:)),
                                        userInfo: nil, repeats: true)
        stream.startCapture { [weak self] error in
            DispatchQueue.main.async {
                // Stop can race the asynchronous start completion.
                guard let self, self.capture === stream else { stream.stopCapture(completionHandler: nil); return }
                if error != nil { self.closePreview() }
            }
        }
    }

    @objc private func checkFrames(_ timer: Timer) {
        if !frames.isFresh(at: CACurrentMediaTime()) || !Self.localScreenOnly() { closePreview() }
    }

    nonisolated func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer,
                            of type: SCStreamOutputType) {
        // The stream output queue is explicitly .main. Do not enqueue or
        // retain a second backlog of potentially sensitive sample buffers.
        MainActor.assumeIsolated {
            guard capture === stream else { return }
            guard type == .screen, sample.isValid,
                  let info = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
                    as? [[SCStreamFrameInfo: Any]],
                  let code = info.first?[.status] as? Int,
                  let status = SCFrameStatus(rawValue: code) else { closePreview(); return }
            if status == .idle || status == .started { return }
            guard status == .complete, let buffer = sample.imageBuffer,
                  let command = commands.makeCommandBuffer(),
                  let drawable = surface.nextDrawable() else { closePreview(); return }
            let frame = CIImage(cvPixelBuffer: buffer)
            let target = CGRect(origin: .zero, size: surface.drawableSize)
            let scale = min(target.width / frame.extent.width, target.height / frame.extent.height)
            let image = frame.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
            let centered = image.transformed(by: CGAffineTransform(translationX: target.midX - image.extent.midX,
                                                                   y: target.midY - image.extent.midY))
            context.render(centered.composited(over: CIImage(color: .black)), to: drawable.texture,
                           commandBuffer: command, bounds: target, colorSpace: CGColorSpaceCreateDeviceRGB())
            guard frames.isFresh(at: CACurrentMediaTime()) else { closePreview(); return }
            command.present(drawable)
            command.addCompletedHandler { [weak self] result in
                DispatchQueue.main.async {
                    guard let self, self.capture === stream else { return }
                    guard result.status == .completed,
                          self.frames.acceptCompletion(at: CACurrentMediaTime()) else {
                        self.closePreview()
                        return
                    }
                }
            }
            command.commit()
        }
    }
}
