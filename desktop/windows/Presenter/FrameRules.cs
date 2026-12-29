using System.Drawing;

namespace MatrixHub.Presenter;

internal enum FrameAction { Reject, Resize, Present }

internal static class FrameRules
{
    // DXGI_FORMAT_R16G16B16A16_FLOAT. No silent conversion to an 8-bit path.
    internal const int Float16 = 10;
    internal const int TimeoutMs = 2000;

    internal static bool Valid(Size size) => size.Width > 0 && size.Height > 0;

    internal static bool Dedicated(Rectangle target, IEnumerable<(Rectangle Bounds, bool Primary)> displays)
    {
        if (!Valid(target.Size)) return false;
        var found = false;
        var primary = false;
        foreach (var display in displays)
        {
            primary |= display.Primary;
            if (!target.IntersectsWith(display.Bounds)) continue;
            if (display.Primary || display.Bounds != target || found) return false;
            found = true;
        }
        return found && primary;
    }

    internal static bool IsHdr(int colorSpace, int bits) => (colorSpace, bits) switch
    {
        (0, >= 8) => false, // RGB_FULL_G22_NONE_P709
        (12, >= 10) => true, // RGB_FULL_G2084_NONE_P2020
        _ => throw new NotSupportedException("Unsupported output color format.")
    };

    internal static FrameAction Inspect(Size requested, Size content, Size texture, int format)
    {
        if (!Valid(content) || !Valid(requested) || texture != requested || format != Float16)
            return FrameAction.Reject;
        // A resized capture can be clipped or contain undefined pixels. Discard it.
        return content == requested ? FrameAction.Present : FrameAction.Resize;
    }

    internal static bool Fresh(long previous, long sample, long now) =>
        sample > previous && sample <= now && now - sample < TimeoutMs * TimeSpan.TicksPerMillisecond;

    internal static Rectangle Fit(Size content, Size target)
    {
        if (!Valid(content) || !Valid(target)) throw new ArgumentOutOfRangeException();
        var scale = Math.Min((double)target.Width / content.Width, (double)target.Height / content.Height);
        var width = Math.Clamp((int)Math.Round(content.Width * scale), 1, target.Width);
        var height = Math.Clamp((int)Math.Round(content.Height * scale), 1, target.Height);
        return new((target.Width - width) / 2, (target.Height - height) / 2, width, height);
    }
}
