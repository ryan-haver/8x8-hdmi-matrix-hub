namespace MatrixHub.Display;

/// Persist the physical adapter and monitor interface, never the boot-specific LUID.
/// A changed identity requires local confirmation even when the friendly name matches.
public sealed record Connector(string Adapter, uint Instance, string Monitor)
{
    public bool Complete => !string.IsNullOrWhiteSpace(Adapter) && !string.IsNullOrWhiteSpace(Monitor);

    public DisplayTarget Resolve(IEnumerable<DisplayTarget> targets)
    {
        if (!Complete) throw new InvalidOperationException("Pair a specific HDMI connector first.");
        var candidates = targets.Where(t => t.IsHdmi && t.Connector.Adapter == Adapter
            && t.Connector.Instance == Instance).ToArray();
        return candidates.Length == 1 && candidates[0].Connector == this && candidates[0].Available
            ? candidates[0]
            : throw new InvalidOperationException("HDMI connector missing or ambiguous. Check the cable and pair again.");
    }
}

public readonly record struct Rate(uint Numerator, uint Denominator)
{
    public bool Known => Denominator != 0 && Numerator != 0;
    public override string ToString() => Known ? $"{(double)Numerator / Denominator:0.###} Hz" : "Unknown";
}

/// Local readback of the driver's advanced color state and DISPLAYCONFIG_COLOR_ENCODING.
/// On older Windows versions the driver reports advanced color without distinguishing HDR from WCG.
public sealed record DisplayColor(bool Advanced, uint Encoding, uint BitsPerChannel, uint? ActiveMode);

public sealed record DisplayTarget(
    Connector Connector, string Name, bool IsHdmi, bool Available, bool Active,
    uint Width, uint Height, Rate Refresh, bool Primary)
{
    public string DeviceName { get; init; } = "";
    public int Left { get; init; }
    public int Top { get; init; }
    public uint DesktopWidth { get; init; }
    public uint DesktopHeight { get; init; }
    public DisplayColor? Color { get; init; }

    public string Summary => !Available ? "Unavailable" : !Active ? "Off"
        : Width == 0 || Height == 0 ? "Active, timing unknown" : $"{Width} × {Height} at {Refresh}";
}
