using System.Runtime.InteropServices;

[assembly: System.Runtime.CompilerServices.InternalsVisibleTo("Checks")]
[assembly: System.Runtime.CompilerServices.InternalsVisibleTo("ClientChecks")]

namespace MatrixHub.Display;

// wingdi.h. The LUID is two 32-bit words (alignment 4), even on 64-bit Windows.
[StructLayout(LayoutKind.Sequential)]
internal readonly record struct Luid(uint Low, int High);
[StructLayout(LayoutKind.Sequential)]
internal readonly record struct Endpoint(Luid Adapter, uint Id);
[StructLayout(LayoutKind.Sequential)]
internal readonly record struct Source(Endpoint Key, uint Index, uint Status);
[StructLayout(LayoutKind.Sequential)]
internal readonly record struct Target(Endpoint Key, uint Index, uint Technology, uint Rotation,
    uint Scaling, Rate Refresh, uint Scan, int Available, uint Status);
[StructLayout(LayoutKind.Sequential)]
internal readonly record struct PathInfo(Source Source, Target Target, uint Flags)
{
    public bool Active => (Flags & 1) != 0;
    public bool Virtual => (Flags & 8) != 0;
}

[StructLayout(LayoutKind.Sequential)]
internal readonly record struct Surface(uint Width, uint Height, uint Format, int X, int Y);
[StructLayout(LayoutKind.Sequential)]
internal readonly record struct Signal(ulong PixelRate, Rate Horizontal, Rate Vertical,
    uint Width, uint Height, uint TotalWidth, uint TotalHeight, uint Standard, uint Scan)
{
    public bool Known => Width > 0 && Height > 0 && Vertical.Known && Horizontal.Known
        && PixelRate > 0 && TotalWidth >= Width && TotalHeight >= Height && Scan is 1 or 2 or 3;
}
[StructLayout(LayoutKind.Sequential)]
internal readonly record struct Rect(int Left, int Top, int Right, int Bottom);
[StructLayout(LayoutKind.Sequential)]
internal readonly record struct ImageInfo(int Width, int Height, Rect Region, Rect Clip);
[StructLayout(LayoutKind.Explicit)]
internal struct Mode
{
    [FieldOffset(0)] public uint Kind;
    [FieldOffset(4)] public uint Id;
    [FieldOffset(8)] public Luid Adapter;
    [FieldOffset(16)] public Surface Surface;
    [FieldOffset(16)] public Signal Signal;
    [FieldOffset(16)] public ImageInfo Image;
}

// Decode each QDC table once. Do not compare indices between queries or reuse a
// detached mode. In a clone every path sharing a source MUST reference one mode.
internal sealed record Route(PathInfo Path, Surface Surface, Signal Signal, ImageInfo? Image)
{
    public Endpoint Source => Path.Source.Key;
    public Endpoint Target => Path.Target.Key;
}

internal sealed record Configuration(PathInfo[] Paths, Mode[] Modes)
{
    public Route Decode(PathInfo path)
    {
        Mode Read(uint index, uint kind, Endpoint key)
        {
            if (index < Modes.Length)
            {
                Mode value = Modes[index];
                if (value.Kind == kind && value.Adapter == key.Adapter && value.Id == key.Id)
                    return value;
            }
            throw new InvalidOperationException("Missing or inconsistent display mode.");
        }

        var source = path.Source;
        var target = path.Target;
        var surface = Read(path.Virtual ? source.Index >> 16 : source.Index, 1, source.Key).Surface;
        var signal = Read(path.Virtual ? target.Index >> 16 : target.Index, 2, target.Key).Signal;
        uint image = target.Index & 0xffff;
        // Index and in-use status are query-specific. Keep all mode and path properties.
        var normalized = path with
        {
            Source = source with { Index = 0, Status = 0 },
            Target = target with { Index = 0, Status = 0 }
        };
        return new(normalized, surface, signal,
            path.Virtual && image != 0xffff ? Read(image, 3, target.Key).Image : null);
    }

    public static Configuration Encode(IEnumerable<Route> routes)
    {
        var modes = new List<Mode>();
        var sources = new Dictionary<Endpoint, uint>();
        var paths = new List<PathInfo>();
        uint Add(Mode mode)
        {
            if (modes.Count >= 0xffff) throw new InvalidOperationException("Too many Windows display modes.");
            modes.Add(mode);
            return (uint)modes.Count - 1;
        }

        foreach (var route in routes)
        {
            var path = route.Path;
            var source = route.Source;
            var target = route.Target;
            if (!sources.TryGetValue(source, out uint s))
            {
                s = Add(new() { Kind = 1, Adapter = source.Adapter, Id = source.Id, Surface = route.Surface });
                sources.Add(source, s);
            }
            else if (modes[(int)s].Surface != route.Surface)
                throw new InvalidOperationException("Conflicting source modes for cloned displays.");

            uint t = Add(new() { Kind = 2, Adapter = target.Adapter, Id = target.Id, Signal = route.Signal });
            if (path.Virtual)
            {
                uint image = route.Image is { } value
                    ? Add(new() { Kind = 3, Adapter = target.Adapter, Id = target.Id, Image = value })
                    : 0xffff;
                s = (s << 16) | 0xffff; // No clone group when a source mode is supplied.
                t = (t << 16) | image;
            }
            paths.Add(path with { Source = path.Source with { Index = s }, Target = path.Target with { Index = t } });
        }

        return new(paths.ToArray(), modes.ToArray());
    }
}
