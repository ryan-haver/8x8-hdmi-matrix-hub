using System.Runtime.InteropServices;

namespace MatrixHub.Display;

internal interface IDisplayConfig
{
    Desktop Query();
    Signal Preferred(Endpoint target);
    void Set(Configuration configuration, bool validate);
}

internal sealed class NativeConfig : IDisplayConfig
{
    // QDC_ALL_PATHS, QDC_VIRTUAL_MODE_AWARE. On Windows 11 also preserve
    // dynamic refresh metadata. Matching awareness is required on Set.
    private static bool Windows11 => OperatingSystem.IsWindowsVersionAtLeast(10, 0, 22000);
    internal static uint SetFlags(bool validate, bool windows11) =>
        0x20u | 0x8000u | (validate ? 0x40u : 0x80u) | (windows11 ? 0x20000u : 0u);

    public Desktop Query()
    {
        uint flags = 1u | 0x10u | (Windows11 ? 0x40u : 0u);
        for (int attempt = 0; attempt < 3; attempt++)
        {
            Check(GetDisplayConfigBufferSizes(flags, out uint paths, out uint modes));
            var entries = new PathInfo[paths];
            var table = new Mode[modes];
            int code = QueryDisplayConfig(flags, ref paths, entries, ref modes, table, 0);
            if (code == 122) continue; // ERROR_INSUFFICIENT_BUFFER during hotplug
            Check(code);
            Array.Resize(ref entries, checked((int)paths));
            Array.Resize(ref table, checked((int)modes));
            var config = new Configuration(entries, table);
            var ports = entries.Where(p => p.Target.Available != 0 || p.Active)
                .GroupBy(p => p.Target.Key)
                .ToDictionary(g => g.Key, g => Identify(g.Key, g.Any(p => p.Active)));
            var names = entries.Where(p => p.Active).Select(p => p.Source.Key)
                .Distinct().ToDictionary(key => key, DeviceName);
            return new(config, ports, names);
        }
        throw new InvalidOperationException("Display connections are changing. Check the cable.");
    }

    public void Set(Configuration configuration, bool validate)
    {
        var (paths, modes) = configuration;
        // Exact supplied modes, no driver substitutions, database writes or global topology switches.
        Check(SetDisplayConfig((uint)paths.Length, paths, (uint)modes.Length, modes, SetFlags(validate, Windows11)));
    }

    public Signal Preferred(Endpoint target)
    {
        var mode = new PreferredMode { Header = Request<PreferredMode>(3, target) };
        Check(DisplayConfigGetDeviceInfo(ref mode));
        if (mode.Width != mode.Signal.Width || mode.Height != mode.Signal.Height)
            throw new InvalidOperationException("Preferred mode requires unsupported scaling.");
        return mode.Signal;
    }

    private static Port Identify(Endpoint key, bool active)
    {
        var adapter = new AdapterName { Header = Request<AdapterName>(4, new(key.Adapter, 0)) };
        var target = new TargetName { Header = Request<TargetName>(2, key) };
        Check(DisplayConfigGetDeviceInfo(ref adapter));
        Check(DisplayConfigGetDeviceInfo(ref target));
        var connector = new Connector(adapter.Path, target.Instance, target.Path);
        return new(connector, target.Name, target.Technology, target.Manufacturer, target.Product,
            active ? ReadColor(key) : null);
    }

    private static string DeviceName(Endpoint key)
    {
        var source = new SourceName { Header = Request<SourceName>(1, key) };
        Check(DisplayConfigGetDeviceInfo(ref source));
        return source.Name;
    }

    private static ColorState? ReadColor(Endpoint key)
    {
        // ADVANCED_COLOR_INFO_2 distinguishes WCG and HDR starting in Windows 11 24H2.
        bool modern = OperatingSystem.IsWindowsVersionAtLeast(10, 0, 26100);
        var packet = new ColorPacket { Header = modern ? Request<ColorPacket>(15, key)
            : new(9, 32, key) }; // INFO v1 omits the final ActiveMode field
        if (DisplayConfigGetDeviceInfo(ref packet) != 0 || packet.Bits == 0 ||
            packet.Encoding > 4 || (modern && packet.ActiveMode > 2)) return null;
        return new(packet.Flags, new((packet.Flags & 2) != 0, packet.Encoding, packet.Bits,
            modern ? packet.ActiveMode : null));
    }

    private static Header Request<T>(uint type, Endpoint key) => new(type, (uint)Marshal.SizeOf<T>(), key);
    private static void Check(int code)
    {
        if (code != 0) throw new InvalidOperationException($"Windows display configuration error {code}.");
    }

    [StructLayout(LayoutKind.Sequential)]
    internal readonly record struct Header(uint Type, uint Size, Endpoint Key);

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    internal struct AdapterName
    {
        public Header Header;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Path;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    internal struct SourceName
    {
        public Header Header;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string Name;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    internal struct TargetName
    {
        public Header Header;
        public uint Flags, Technology;
        public ushort Manufacturer, Product;
        public uint Instance;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 64)] public string Name;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Path;
    }

    [StructLayout(LayoutKind.Sequential)]
    internal struct PreferredMode
    {
        public Header Header;
        public uint Width, Height;
        public Signal Signal;
    }

    [StructLayout(LayoutKind.Sequential)]
    internal struct ColorPacket
    {
        public Header Header;
        public uint Flags, Encoding, Bits, ActiveMode;
    }

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern int GetDisplayConfigBufferSizes(uint flags, out uint paths, out uint modes);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern int QueryDisplayConfig(uint flags, ref uint paths, [Out] PathInfo[] pathArray,
        ref uint modes, [Out] Mode[] modeArray, nint topology);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern int SetDisplayConfig(uint paths, [In] PathInfo[] pathArray,
        uint modes, [In] Mode[] modeArray, uint flags);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern int DisplayConfigGetDeviceInfo(ref AdapterName packet);
    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern int DisplayConfigGetDeviceInfo(ref TargetName packet);
    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern int DisplayConfigGetDeviceInfo(ref SourceName packet);
    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern int DisplayConfigGetDeviceInfo(ref PreferredMode packet);
    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern int DisplayConfigGetDeviceInfo(ref ColorPacket packet);
}
