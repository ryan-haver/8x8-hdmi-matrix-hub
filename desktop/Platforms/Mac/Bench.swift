import AppKit

// Build as a separate executable. Nothing in the desktop app can launch it.
@main
@available(macOS 15.2, *)
@MainActor
final class Bench: NSObject, NSApplicationDelegate {
    static func main() {
        if CommandLine.arguments.dropFirst().elementsEqual(["--self-test"]) {
            // No application, display or capture session for this check.
            var deadline = PreviewDeadline(start: 0)
            precondition(deadline.acceptCompletion(at: 0.125))
            precondition(deadline.isFresh(at: 5))
            precondition(!deadline.isFresh(at: 5.125))
            precondition(!deadline.acceptCompletion(at: 5.25))
            precondition(!deadline.isFresh(at: 5.5))
            print("Window preview frame deadline checks passed.")
            return
        }
        guard CommandLine.arguments.dropFirst().elementsEqual(["--local-test-pattern"]) else {
            print("Use --local-test-pattern on an undocked MacBook with a nonprivate window.")
            return
        }
        let app = NSApplication.shared
        let delegate = Bench()
        app.setActivationPolicy(.regular)
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        guard WindowPreview.show() else {
            print("Preview unavailable. One active built-in display and Metal are required.")
            NSApplication.shared.terminate(nil)
            return
        }
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}
