using System.Runtime.InteropServices;

namespace MatrixHub.Platforms;

/// Local diagnostics only. Never export monitor identifiers, infer HDMI wiring
/// from a display ID, or use a permission preflight as approval to capture.
public static partial class MacDesktop
{
    private const string Restriction = "Control only. HDMI disable and restore are unverified.";
    private const string Unavailable = "Display information unavailable. " + Restriction;

    public static string Describe()
    {
        if (!OperatingSystem.IsMacOSVersionAtLeast(10, 15))
            return Unavailable;

        try
        {
            var ids = Online();
            if (ids.Length == 0)
                return Unavailable;

            var displays = ids.Select(ReadDisplay).ToArray();
            // Discard a torn snapshot on hotplug. Even a consistent snapshot
            // is transient and carries no authority to change a display.
            if (!ids.SequenceEqual(Online()))
                return Unavailable;
            return Summarize(displays, CGPreflightScreenCaptureAccess());
        }
        catch (Exception ex) when (ex is DllNotFoundException or EntryPointNotFoundException or BadImageFormatException)
        {
            return Unavailable;
        }
    }

    private static uint[] Online()
    {
        // A full result might have been truncated. Never report a partial list.
        var ids = new uint[65];
        if (CGGetOnlineDisplayList((uint)ids.Length, ids, out var count) != 0 || count >= ids.Length)
            return [];
        var online = ids[..(int)count];
        return online.Contains(0u) || online.Distinct().Count() != online.Length ? [] : online;
    }

    private readonly record struct Monitor(uint Vendor, uint Model, uint Serial)
    {
        internal bool Complete => Vendor != 0 && Model != 0 && Serial != 0;
    }

    private readonly record struct Timing(nuint Width, nuint Height, double Refresh)
    {
        internal string Label => Width == 0 || Height == 0 ? "mode unknown" :
            double.IsFinite(Refresh) && Refresh > 0
                ? FormattableString.Invariant($"{Width}×{Height} at {Refresh:0.###} Hz")
                : $"{Width}×{Height}, refresh unknown";
    }

    private readonly record struct Display(
        Monitor Monitor, bool BuiltIn, bool Main, bool Active, bool Asleep, bool Mirrored, Timing Timing)
    {
        // Inactivity includes hardware mirrors. Neither inactivity nor sleep
        // demonstrates a disabled physical output.
        internal bool Separate => !BuiltIn && !Main && Active && !Asleep && !Mirrored;
    }

    private static Display ReadDisplay(uint id)
    {
        var monitor = new Monitor(CGDisplayVendorNumber(id), CGDisplayModelNumber(id), CGDisplaySerialNumber(id));
        var mode = CGDisplayCopyDisplayMode(id);
        try
        {
            var timing = mode == 0 ? default : new Timing(
                CGDisplayModeGetPixelWidth(mode), CGDisplayModeGetPixelHeight(mode), CGDisplayModeGetRefreshRate(mode));
            return new(monitor, CGDisplayIsBuiltin(id) != 0, CGDisplayIsMain(id) != 0,
                CGDisplayIsActive(id) != 0, CGDisplayIsAsleep(id) != 0,
                CGDisplayIsInMirrorSet(id) != 0 || CGDisplayIsInHWMirrorSet(id) != 0, timing);
        }
        finally
        {
            if (mode != 0)
                CFRelease(mode);
        }
    }

    private static string Summarize(Display[] displays, bool capture)
    {
        var separate = displays.Where(d => d.Separate).ToArray();
        var detail = separate.Length switch
        {
            0 => "No separate active secondary display",
            1 => $"Secondary display {separate[0].Timing.Label}",
            _ => $"{separate.Length} separate active secondary displays"
        };
        if (separate.Any(d => !d.Monitor.Complete || displays.Count(x => x.Monitor == d.Monitor) != 1))
            detail += " (ambiguous monitor identity)";

        var mirrored = displays.Count(d => d.Mirrored);
        var asleep = displays.Count(d => d.Asleep);
        var permission = capture ? "granted" : "not confirmed";
        return $"{Restriction} {detail}. {mirrored} mirrored, {asleep} asleep. Screen recording access {permission}.";
    }

    private const string Graphics = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics";
    private const string Foundation = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation";

    [DllImport(Graphics)] private static extern int CGGetOnlineDisplayList(uint capacity, [Out] uint[] displays, out uint count);
    [DllImport(Graphics)] private static extern uint CGDisplayVendorNumber(uint id);
    [DllImport(Graphics)] private static extern uint CGDisplayModelNumber(uint id);
    [DllImport(Graphics)] private static extern uint CGDisplaySerialNumber(uint id);
    [DllImport(Graphics)] private static extern uint CGDisplayIsBuiltin(uint id);
    [DllImport(Graphics)] private static extern uint CGDisplayIsMain(uint id);
    [DllImport(Graphics)] private static extern uint CGDisplayIsActive(uint id);
    [DllImport(Graphics)] private static extern uint CGDisplayIsAsleep(uint id);
    [DllImport(Graphics)] private static extern uint CGDisplayIsInMirrorSet(uint id);
    [DllImport(Graphics)] private static extern uint CGDisplayIsInHWMirrorSet(uint id);
    [DllImport(Graphics)] private static extern nint CGDisplayCopyDisplayMode(uint id);
    [DllImport(Graphics)] private static extern nuint CGDisplayModeGetPixelWidth(nint mode);
    [DllImport(Graphics)] private static extern nuint CGDisplayModeGetPixelHeight(nint mode);
    [DllImport(Graphics)] private static extern double CGDisplayModeGetRefreshRate(nint mode);
    [DllImport(Foundation)] private static extern void CFRelease(nint reference);
    [DllImport(Graphics)]
    [return: MarshalAs(UnmanagedType.I1)]
    private static extern bool CGPreflightScreenCaptureAccess();
}
