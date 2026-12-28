# One-window presenter

This component requires a Windows 10 build 19041 or newer interactive session,
.NET 10 Desktop, per-monitor V2 DPI awareness, a WinForms STA message loop,
Windows Graphics Capture and a compatible D3D11 driver. The project uses the
Windows ABI directly. There are no third-party packages or video encoders.

**Keep live use gated.** A borderless topmost form can expose the shell on
process failure, desktop switching, unexpected overlays or display changes.
The Windows cursor, notifications and unrelated audio can reach a physical
output independently of the captured texture. Even a successful black repaint
cannot prove a downstream receiver is blank. Require a separately qualified
presentation surface or hardware guard that survives a hung or dead client.

## Host contract

1. On the UI thread call `WindowPresenter.Pick(owner)`. Cancellation returns
   null. The selection stays in memory. Only show `LocalName` locally. Never
   serialize it, a PID or an HWND into a request, grant, log or recovery record.
   The standard [system picker](https://learn.microsoft.com/en-us/windows/apps/develop/media-authoring-processing/screen-capture)
   accepts monitors as well as windows. To enforce one window across both OS
   versions, a local chooser calls
   [CreateForWindow](https://learn.microsoft.com/en-us/windows/win32/api/windows.graphics.capture.interop/nf-windows-graphics-capture-interop-igraphicscaptureiteminterop-createforwindow).
   No frame pool starts at selection. A closed item is never rebound.
2. Verify fresh authorization, physical connector, topology, actual timing,
   color mode, audio isolation and downstream isolation **before** enabling
   the target. Recheck after enable. Bounds alone grant no authority. The
   presenter cannot inspect the matrix, disable audio or change a display.
3. Call `Start(targetBounds, guardValid, ready, failed)` once on that UI
   thread. Pass the exact secondary display rectangle in physical pixels.
   The guard is a fast synchronous check of current local evidence. Fail
   closed on stale evidence, lost authority or unverified destinations.
   Keep the UI thread responsive. Do not perform I/O or pump messages in
   the guard or callbacks. A failure callback can run before Start returns.
4. The first successful local presentation calls `ready` once. Recheck
   `IsReady` and the full lease before proceeding. It drops while a resize
   discards the old pool and waits for a complete frame. No signal, routing,
   color fidelity or receiver confirmation is implied. On loss, `failed`
   reports a generic reason after local suppression was attempted. A fresh
   start requires a fresh choice and approval.
5. On local Stop, lock, user switch, lease loss, suspend or uncertain
   state call `Stop()` immediately on that thread. A false result means local
   capture cleanup could not be verified, even on a repeated call. Fence the run, isolate
   receivers and verify disconnection externally. Stop attempts to retain
   a black form. Call `Dispose()` to remove it after disconnection. Treat
   unsuccessful or uncertain shutdown as a persistent warning.

## Native path and limits

The selected output determines the DXGI adapter. A free-threaded frame pool
signals the UI thread. D3D11 copies a whole matching FP16 texture into a
flip-discard swap chain. DXGI scales the child window inside a black surround.
[Present1 restricts the output](https://learn.microsoft.com/en-us/windows/win32/api/dxgi1_2/nf-dxgi1_2-idxgifactory2-createswapchainforhwnd).
The [scRGB path](https://learn.microsoft.com/en-us/windows/win32/direct3darticles/high-dynamic-range)
rejects unsupported color modes, non-FP16 frames and SDR targets when any
attached desktop output reports HDR. Windows still composites and maps color.
Cross-adapter latency and actual receiver color need measurement. A slow
GPU can drop frames. A two-second gap also stops static windows that cease
producing frames. Protected pixels may appear black and cannot be detected
reliably from frame metadata. Enforce protected-source restrictions upstream.

From `desktop/windows`, run `dotnet run --project PresenterChecks` for offline
layout, format, timing, identity and managed event adapter checks. No test
starts capture, opens a window or touches a display. Native startup, sustained
frame delivery, privacy on interruptions, color and HDMI behavior require
separate authorized testing.
