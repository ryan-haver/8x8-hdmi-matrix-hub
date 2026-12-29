using System.Drawing;
using System.Runtime.InteropServices;
using MatrixHub.Presenter;

var checks = 0;
void Require(bool value, string description)
{
    if (!value) throw new InvalidOperationException(description);
    checks++;
}

var hd = new Size(1920, 1080);
Require(Gpu.PresentFlags == 0x48, "nonblocking presentation restricted to selected DXGI output");
var square = new Size(1200, 1200);
Require(FrameRules.Fit(hd, hd) == new Rectangle(Point.Empty, hd), "native fit");
Require(FrameRules.Fit(hd, square) == new Rectangle(0, 262, 1200, 675), "letterbox");
Require(FrameRules.Fit(square, hd) == new Rectangle(420, 0, 1080, 1080), "pillarbox");
Require(FrameRules.Fit(new Size(1, 10000), hd).Width == 1, "very tall");
Require(FrameRules.Fit(hd, new Size(7680, 4320)).Width == 7680, "large output");

Require(FrameRules.Inspect(hd, hd, hd, 10) == FrameAction.Present, "FP16");
Require(FrameRules.Inspect(hd, square, hd, 10) == FrameAction.Resize, "changed size");
Require(FrameRules.Inspect(hd, new Size(3000, 2000), hd, 10) == FrameAction.Resize, "clipped frame");
Require(FrameRules.Inspect(hd, Size.Empty, hd, 10) == FrameAction.Reject, "empty");
Require(FrameRules.Inspect(hd, new Size(-1, 900), hd, 10) == FrameAction.Reject, "negative");
Require(FrameRules.Inspect(hd, hd, square, 10) == FrameAction.Reject, "mismatched texture");
Require(FrameRules.Inspect(hd, hd, hd, 87) == FrameAction.Reject, "BGRA8");
Require(!FrameRules.IsHdr(0, 8) && FrameRules.IsHdr(12, 10), "known colors");
foreach (var (space, bits) in new[] { (12, 8), (1, 10), (0, 0), (99, 12) })
{
    try
    {
        FrameRules.IsHdr(space, bits);
        throw new InvalidOperationException("Unexpected color format accepted.");
    }
    catch (NotSupportedException) { checks++; }
}
Require(FrameRules.Fresh(1, 2, 3), "fresh sample");
Require(!FrameRules.Fresh(0, 0, 3), "no sample");
Require(!FrameRules.Fresh(2, 2, 3), "duplicate sample");
Require(!FrameRules.Fresh(2, 1, 3), "reordered sample");
Require(!FrameRules.Fresh(1, 4, 3), "future sample");
Require(!FrameRules.Fresh(1, 2, 2 + 2 * TimeSpan.TicksPerSecond), "stale sample");

var local = new Rectangle(Point.Empty, hd);
var target = new Rectangle(-hd.Width, 0, hd.Width, hd.Height);
Require(FrameRules.Dedicated(target, [(local, true), (target, false)]), "dedicated negative origin");
Require(!FrameRules.Dedicated(target, [(local, false), (target, true)]), "primary target");
Require(!FrameRules.Dedicated(target, [(local, true), (target, false), (target, false)]), "duplicate target");
Require(!FrameRules.Dedicated(target, [(local, true)]), "missing target");
Require(!FrameRules.Dedicated(target, [(target, false)]), "missing local");
Require(!FrameRules.Dedicated(target, [(new Rectangle(-1, 0, 5, 5), true), (target, false)]), "overlap");

var source = new WindowChoice(5, uint.MaxValue, 7, "Fixture");
Require(source.Matches(uint.MaxValue, 7, "Fixture"), "same source identity");
Require(!source.Matches(6, 7, "Fixture"), "different process");
Require(!source.Matches(uint.MaxValue, 8, "Fixture"), "different thread");
Require(!source.Matches(uint.MaxValue, 7, "WorkerW"), "desktop background");
Require(!source.Matches(uint.MaxValue, 7, "Shell_TrayWnd"), "taskbar");

// Exercise only our own managed event adapters. Do not activate WinRT, D3D or a display.
foreach (var type in new[] { typeof(IFrameSignal), typeof(IClosedSignal) })
{
    var calls = 0;
    var sink = new Capture.Signal(() => calls++);
    using var handler = new NativeReference(Marshal.GetComInterfaceForObject(sink, type));
    var invoke = Marshal.GetDelegateForFunctionPointer<SignalCallback>(handler[3]);
    Require(invoke(handler.Ptr, 0, 0) == 0 && calls == 1, type.Name);
}
Console.WriteLine($"Presenter checks passed: {checks} (offline).");

[UnmanagedFunctionPointer(CallingConvention.StdCall)]
internal delegate int SignalCallback(nint self, nint sender, nint args);
