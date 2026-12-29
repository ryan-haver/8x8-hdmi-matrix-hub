namespace MatrixHub.Display;

internal sealed record ColorState(uint Flags, DisplayColor Value);
internal sealed record Port(Connector Connector, string Name, uint Technology, ushort Manufacturer,
    ushort Product, ColorState? Color);

internal sealed class Desktop
{
    private const uint Hdmi = 5;
    private readonly Configuration config;
    private readonly IReadOnlyDictionary<Endpoint, Port> ports;
    private readonly IReadOnlyDictionary<Endpoint, string> names;
    private readonly Dictionary<Endpoint, DisplayTarget> targets = [];
    internal Route[] Active { get; }
    internal IReadOnlyList<DisplayTarget> Targets => targets.Values.ToArray();

    internal Desktop(Configuration configuration, IReadOnlyDictionary<Endpoint, Port> ports,
        IReadOnlyDictionary<Endpoint, string> names)
    {
        config = configuration;
        this.ports = ports;
        this.names = names;
        // Decode strips query-specific status. Inspect every raw snapshot, including
        // the last pre-write query, readback and the active-session watchdog.
        if (config.Paths.Any(p => p.Active && !Available(p)))
            throw new InvalidOperationException("An active display is unavailable or not a desktop output.");
        Active = config.Paths.Where(p => p.Active).Select(config.Decode).ToArray();
        if (Active.Select(r => r.Target).Distinct().Count() != Active.Length ||
            Active.Any(r => !ports.ContainsKey(r.Target)))
            throw new InvalidOperationException("An active display is missing or ambiguous.");

        // Clone followers share desktop origin with the primary. Keep the highest
        // priority path of the primary source and never detach its last physical sink.
        var primary = Active.FirstOrDefault(r => r.Surface is { X: 0, Y: 0 });
        if (primary != null && Active.Any(r => r.Surface is { X: 0, Y: 0 } && r.Source != primary.Source))
            throw new InvalidOperationException("Cannot identify the primary desktop source.");
        foreach (var (key, port) in ports)
        {
            var route = Active.SingleOrDefault(r => r.Target == key);
            var surface = route?.Surface ?? default;
            var signal = route?.Signal ?? default;
            var available = config.Paths.Any(p => p.Target.Key == key && Available(p));
            targets[key] = new(port.Connector, port.Name, port.Technology == Hdmi, available,
                route != null, signal.Width, signal.Height, signal.Vertical, route != null && route == primary)
            {
                Left = surface.X, Top = surface.Y, DesktopWidth = surface.Width, DesktopHeight = surface.Height,
                DeviceName = route == null ? "" : names[route.Source], Color = port.Color?.Value
            };
        }
    }

    // Forcibly available paths and head-mounted displays are not desktop outputs.
    private static bool Available(PathInfo p) => p.Target.Available != 0 && (p.Target.Status & 0x3c) == 0;

    internal (Endpoint Key, DisplayTarget Target) Resolve(Connector output)
    {
        var target = output.Resolve(Targets);
        var key = targets.Single(pair => pair.Value == target).Key;
        if (config.Paths.Any(p => p.Target.Key == key && (p.Active || p.Target.Available != 0)
                && (!Available(p) || p.Target.Technology != Hdmi)))
            throw new InvalidOperationException("Inconsistent HDMI path identity.");
        return (key, target);
    }

    internal void CheckLocals(Endpoint output)
    {
        var locals = Active.Where(r => r.Target != output).ToArray();
        if (locals.Length == 0 || !locals.Any(r => targets[r.Target].Primary))
            throw new InvalidOperationException("Keep the primary display and at least one local screen.");
        if (locals.Any(r => !ports[r.Target].Connector.Complete ||
            ports[r.Target].Color == null || string.IsNullOrWhiteSpace(names[r.Source]) ||
            !r.Signal.Known || r.Surface.Width == 0 || r.Surface.Height == 0))
            throw new InvalidOperationException("Cannot verify the remaining local desktop.");

        // Removing a middle screen can leave a gap. Windows could move surviving
        // screens to close it, even when their explicit coordinates were supplied.
        var pending = locals.Select(r => r.Surface).Distinct().ToList();
        var connected = new List<Surface> { pending[0] };
        pending.RemoveAt(0);
        for (int i = 0; i < connected.Count; i++)
            foreach (var adjacent in pending.Where(p => Touches(connected[i], p)).ToArray())
            {
                connected.Add(adjacent);
                pending.Remove(adjacent);
            }
        if (pending.Count > 0) throw new InvalidOperationException("Detaching would split the desktop layout.");
    }

    private static bool Touches(Surface a, Surface b) =>
        (a.X + a.Width == b.X || b.X + b.Width == a.X) && a.Y < b.Y + b.Height && b.Y < a.Y + a.Height ||
        (a.Y + a.Height == b.Y || b.Y + b.Height == a.Y) && a.X < b.X + b.Width && b.X < a.X + a.Width;

    private Route SelectedSource(Connector source)
    {
        var candidates = targets.Where(p => p.Value.Connector == source).ToArray();
        if (!source.Complete || candidates.Length != 1 || !candidates[0].Value.Active || !candidates[0].Value.Available)
            throw new InvalidOperationException("Choose a unique active screen to mirror.");
        return Active.Single(r => r.Target == candidates[0].Key);
    }

    internal DisplayTiming? CaptureTiming(Connector output)
    {
        var (key, target) = Resolve(output);
        if (!target.Active) return null;
        var route = Active.Single(r => r.Target == key);
        var path = route.Path.Target;
        var signal = route.Signal;
        if ((route.Path.Flags & 0x10) != 0 || path.Scaling != 1 || path.Rotation != 1 ||
            route.Surface.Width != signal.Width || route.Surface.Height != signal.Height ||
            route.Image != null && route.Image != FullImage(route.Surface))
            throw new InvalidOperationException("Select a fixed, unscaled HDMI mode without rotation before pairing.");
        var timing = EffectiveTiming(route);
        timing.SignalFor(ports[key]);
        return timing;
    }

    internal DisplayTiming EffectiveTiming(Route route)
    {
        var port = ports[route.Target];
        var path = route.Path.Target;
        var signal = route.Signal;
        return new DisplayTiming(port.Connector, port.Manufacturer, port.Product, signal.PixelRate, signal.Horizontal,
            signal.Vertical, signal.Width, signal.Height, signal.TotalWidth, signal.TotalHeight, signal.Standard,
            signal.Scan, path.Refresh, path.Scan);
    }

    internal Route Connect(Endpoint output, IDisplayConfig api, Connector? mirror, DisplayTiming? timing)
    {
        var signal = timing == null ? api.Preferred(output) : timing.SignalFor(ports[output]);
        if (!signal.Known) throw new InvalidOperationException("Unknown HDMI preferred timing.");
        var selected = mirror == null ? null : SelectedSource(mirror);
        // Windows lists possible source-to-target combinations in priority order.
        // Multiple unused source IDs for the SAME physical connector are expected.
        var path = config.Paths.FirstOrDefault(p => !p.Active && p.Target.Key == output && Available(p) &&
            p.Source.Key.Adapter == output.Adapter && (selected == null
                ? Active.All(r => r.Source != p.Source.Key)
                : selected.Source == p.Source.Key));
        if (path.Target.Available == 0)
            throw new InvalidOperationException("No compatible path to the paired HDMI output.");

        Surface surface;
        if (selected != null)
        {
            surface = selected.Surface;
            if (surface.Width != signal.Width || surface.Height != signal.Height)
                throw new InvalidOperationException("Mirroring would require scaling or a different desktop mode.");
        }
        else
        {
            var right = Active.Select(r => r.Surface).MaxBy(s => s.X + s.Width);
            int x = checked((int)(right.X + right.Width));
            surface = new(signal.Width, signal.Height, 4, x, right.Y); // DISPLAYCONFIG_PIXELFORMAT_32BPP
        }
        var target = new Target(output, 0, Hdmi, 1, 1, timing?.PathRefresh ?? signal.Vertical,
            timing?.PathScan ?? signal.Scan, 1, 0);
        var active = new PathInfo(new(path.Source.Key, 0, 0), target, path.Flags | 1);
        return new(active, surface, signal, path.Virtual ? FullImage(surface) : null);
    }

    private static ImageInfo FullImage(Surface s)
    {
        var area = new Rect(0, 0, checked((int)s.Width), checked((int)s.Height));
        return new(area.Right, area.Bottom, area, area);
    }

    internal void Verify(Desktop current, Route[] expected, Endpoint output, bool after)
    {
        var (key, actual) = current.Resolve(ports[output].Connector);
        if (key != output || !current.Active.SequenceEqual(expected) ||
            current.ports[output] with { Color = null } != ports[output] with { Color = null })
            throw new InvalidOperationException("Display connection, timing or layout changed.");

        foreach (var route in Active)
        {
            if (after && route.Target == output) continue;
            if (current.ports[route.Target] != ports[route.Target] ||
                current.names[route.Source] != names[route.Source])
                throw new InvalidOperationException("A local display identity or color mode changed.");
        }
        if (after && actual.Active && (actual.Color == null || string.IsNullOrWhiteSpace(actual.DeviceName)))
            throw new InvalidOperationException("HDMI color or desktop device could not be verified.");
    }
}
