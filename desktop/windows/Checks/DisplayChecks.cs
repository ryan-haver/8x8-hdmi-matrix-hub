using System.Runtime.InteropServices;
using System.Text.Json;
using MatrixHub.Display;

internal static class DisplayChecks
{
    private static readonly Endpoint Local = new(new(22, -1), 19);
    private static readonly Endpoint Output = new(Local.Adapter, 20);
    private static readonly Endpoint Source = new(Local.Adapter, 0);
    private static readonly Endpoint Spare = new(Local.Adapter, 3);
    private static readonly Endpoint SecondSource = new(Local.Adapter, 7);
    private static readonly Endpoint SecondTarget = new(Local.Adapter, 25);
    private static readonly Connector Hdmi = new("adapter", 0, "matrix");
    private static readonly Connector Panel = new("adapter", 0, "panel");
    private static readonly Connector Second = new("adapter", 1, "second");
    private static readonly Signal Timing = new(594000000, new(135000, 1), new(60000, 1001),
        3840, 2160, 4400, 2250, 0, 1);
    private static readonly ColorState Sdr = new(1, new(false, 0, 8, 0));
    private static int assertions;

    private static void Expect(bool condition)
    {
        if (!condition) throw new Exception($"Display check {assertions + 1} failed.");
        assertions++;
    }

    private static void Throws<T>(Action action) where T : Exception
    {
        try { action(); }
        catch (Exception e) when (e.GetType() == typeof(T)) { assertions++; return; }
        throw new Exception($"Expected {typeof(T).Name}.");
    }

    public static void Run()
    {
        assertions = 0;
        SizeAndFlags();
        HappyPaths();
        SelectedTiming();
        MultiScreen();
        IneligibleLocal();
        Refusals();
        ReadbackFailures();
        Console.WriteLine($"Offline display checks passed ({assertions} assertions).");
    }

    private static void IneligibleLocal()
    {
        foreach (uint status in new uint[] { 0x04, 0x08, 0x10, 0x20 })
        {
            var driver = new Driver();
            var display = new WindowsDisplays(driver);
            var hdmi = driver.HdmiPrimary with { Surface = Driver.OtherRoute.Surface };
            var panel = Driver.PanelRoute;
            var invalid = panel with { Path = panel.Path with { Target = panel.Path.Target with { Status = status } } };
            driver.Active = [invalid, hdmi];
            Throws<InvalidOperationException>(() => display.Preview(Hdmi, DisplayAction.Detach));
            driver.Active[0] = panel;
            var plan = display.Preview(Hdmi, DisplayAction.Detach);
            driver.Active[0] = invalid;
            Throws<InvalidOperationException>(() => display.Apply(plan));
            Expect(!driver.Calls.Contains(false));
            driver.Active[0] = panel;
            driver.AfterWrite = d => d.Active[0] = invalid;
            var stop = display.Preview(Hdmi, DisplayAction.Detach);
            Throws<DisplayUncertainException>(() => display.Apply(stop));
            Expect(driver.Calls.Count(c => !c) == 1);
        }
    }

    private static void SelectedTiming()
    {
        var driver = new Driver();
        var display = new WindowsDisplays(driver);
        Expect(display.CaptureTiming(Hdmi) == null);
        var selected = Timing with
        {
            PixelRate = 1188000000, Horizontal = new(270000, 1), Vertical = new(120000, 1001), Standard = 16
        };
        var route = driver.HdmiPrimary;
        var configured = route with
        {
            Surface = route.Surface with { X = 3840 }, Signal = selected,
            Path = route.Path with { Target = route.Path.Target with { Refresh = selected.Vertical } }
        };
        driver.Active = [Driver.PanelRoute, configured];
        var captured = display.CaptureTiming(Hdmi) ?? throw new Exception("Expected active timing.");
        var saved = JsonSerializer.Deserialize<DisplayTiming>(JsonSerializer.Serialize(captured))!;
        Expect(saved == captured && saved.Output == Hdmi && saved.Refresh == new Rate(120000, 1001));
        Expect(driver.Calls.Count == 0);
        driver.Active[1] = configured with { Path = configured.Path with { Flags = 0x11 } };
        Throws<InvalidOperationException>(() => display.CaptureTiming(Hdmi));
        driver.Active[1] = configured;
        display.Apply(display.Preview(Hdmi, DisplayAction.Detach));

        void Refuse(DisplayTiming invalid) =>
            Throws<InvalidOperationException>(() => display.Preview(Hdmi, DisplayAction.Extend, timing: invalid));
        Refuse(saved with { Output = Panel });
        Refuse(saved with { Product = 42 });
        Refuse(saved with { Refresh = default });
        Refuse(saved with { PixelRate = 0 });
        Refuse(saved with { TotalHeight = 100 });
        Refuse(saved with { PathRefresh = default });
        driver.FailValidation = true;
        Refuse(saved);
        Expect(driver.Calls.Count(validate => !validate) == 1); // only the preceding detach
        driver.FailValidation = false;
        var plan = display.Preview(Hdmi, DisplayAction.Extend, timing: saved);
        Expect(plan.Refresh == selected.Vertical && plan.Timing == saved && plan.EffectiveTiming == saved);
        var result = display.Apply(plan);
        Expect(result.Refresh == selected.Vertical && driver.Active[1].Signal == selected);
        Expect(display.CaptureTiming(Hdmi) == saved && driver.Active[0] == Driver.PanelRoute);
        display.Apply(display.Preview(Hdmi, DisplayAction.Detach));
        var mirror = display.Preview(Hdmi, DisplayAction.Mirror, Panel, timing: saved);
        Expect(display.Apply(mirror).Refresh == selected.Vertical && driver.PreferredCalls == 0);
        display.Apply(display.Preview(Hdmi, DisplayAction.Detach));
        Expect(display.Preview(Hdmi, DisplayAction.Extend).Refresh == Timing.Vertical && driver.PreferredCalls == 1);
        driver.AfterWrite = d => d.Active[1] = d.Active[1] with { Signal = Timing };
        var exact = display.Preview(Hdmi, DisplayAction.Extend, timing: saved);
        Throws<DisplayUncertainException>(() => display.Apply(exact));
    }

    private static void MultiScreen()
    {
        var driver = new Driver { Active = [Driver.PanelRoute, Driver.OtherRoute] };
        var display = new WindowsDisplays(driver);
        var clone = display.Apply(display.Preview(Hdmi, DisplayAction.Mirror, Second));
        Expect(clone.DeviceName == "other" && driver.Active[2].Source == SecondSource);
        Expect(!display.Apply(display.Preview(Hdmi, DisplayAction.Detach)).Active);
        Expect(driver.Active.SequenceEqual([Driver.PanelRoute, Driver.OtherRoute]));
        var extended = display.Apply(display.Preview(Hdmi, DisplayAction.Extend));
        Expect(extended.Left == 7680 && extended.DeviceName == "secondary");

        // A subsequent manual rearrangement made the paired display a bridge.
        var hdmi = driver.Active[2];
        driver.Active[1] = Driver.OtherRoute with { Surface = hdmi.Surface };
        driver.Active[2] = hdmi with { Surface = Driver.OtherRoute.Surface };
        Throws<InvalidOperationException>(() => display.Preview(Hdmi, DisplayAction.Detach));
        driver.Active = [Driver.PanelRoute, Driver.OtherRoute, hdmi];
        driver.AfterWrite = d => d.Unplugged = true;
        var stop = display.Preview(Hdmi, DisplayAction.Detach);
        Throws<DisplayUncertainException>(() => display.Apply(stop));
        Throws<InvalidOperationException>(() => display.Preview(Hdmi, DisplayAction.Detach));
    }

    private static void SizeAndFlags()
    {
        Expect(Marshal.SizeOf<Source>() == 20 && Marshal.SizeOf<Target>() == 48);
        Expect(Marshal.SizeOf<PathInfo>() == 72 && Marshal.SizeOf<Mode>() == 64);
        Expect(Marshal.SizeOf<Signal>() == 48 && Marshal.SizeOf<Surface>() == 20 && Marshal.SizeOf<ImageInfo>() == 40);
        Expect(Marshal.SizeOf<NativeConfig.TargetName>() == 420 && Marshal.SizeOf<NativeConfig.SourceName>() == 84);
        Expect(Marshal.SizeOf<NativeConfig.AdapterName>() == 276 && Marshal.SizeOf<NativeConfig.PreferredMode>() == 80);
        Expect(Marshal.SizeOf<NativeConfig.Header>() == 20 && Marshal.SizeOf<NativeConfig.ColorPacket>() == 36);
        // No SDC_ALLOW_CHANGES, SDC_SAVE_TO_DATABASE or global topology flags.
        Expect(NativeConfig.SetFlags(true, false) == 0x8060 && NativeConfig.SetFlags(false, true) == 0x280a0);
    }

    private static void HappyPaths()
    {
        var fake = new Driver();
        var display = new WindowsDisplays(fake);
        Expect(display.List().Count == 2 && !Hdmi.Resolve(display.List()).Active);
        var plan = display.Preview(Hdmi, DisplayAction.Extend, requiredColor: Sdr.Value);
        Expect(plan.Width == 3840 && plan.Height == 2160 && plan.Refresh == new Rate(60000, 1001));
        Expect(fake.Calls.SequenceEqual([true]));
        var extended = display.Apply(plan);
        Expect(fake.Calls.SequenceEqual([true, true, false]));
        Expect(extended.Active && !extended.Primary && extended.DeviceName == "secondary");
        display.VerifyActive(plan, extended);
        var active = fake.Active[1];
        fake.Active[1] = active with { Signal = active.Signal with { TotalWidth = active.Signal.TotalWidth + 1 } };
        Throws<InvalidOperationException>(() => display.VerifyActive(plan, extended));
        fake.Active[1] = active;
        fake.OutputColor = null;
        Throws<InvalidOperationException>(() => display.VerifyActive(plan, extended));
        fake.OutputColor = Sdr;
        display.VerifyActive(plan, extended);
        Expect(extended.Left == 3840 && extended.Top == 0 && extended.DesktopWidth == 3840 && extended.DesktopHeight == 2160);
        Throws<InvalidOperationException>(() => display.Apply(plan));
        Throws<InvalidOperationException>(() => display.Preview(Hdmi, DisplayAction.Extend));
        Expect(!display.Apply(display.Preview(Hdmi, DisplayAction.Detach)).Active);
        int calls = fake.Calls.Count;
        Expect(!display.Apply(display.Preview(Hdmi, DisplayAction.Detach)).Active && fake.Calls.Count == calls);

        var clone = display.Apply(display.Preview(Hdmi, DisplayAction.Mirror, Panel));
        Expect(clone.DeviceName == "primary" && !clone.Primary && clone.Left == 0);
        Expect(fake.Active[0].Source == fake.Active[1].Source);
        Expect(Configuration.Encode(fake.Active).Modes.Length == 4); // one source, two targets, one desktop image
        Expect(!display.Apply(display.Preview(Hdmi, DisplayAction.Detach)).Active);
        Expect(fake.Active.Length == 1 && fake.Active[0] == Driver.PanelRoute);

        fake.Next = Timing with { Width = 7680, Height = 4320, TotalWidth = 8000, TotalHeight = 4600, Vertical = new(120, 1) };
        var large = display.Apply(display.Preview(Hdmi, DisplayAction.Extend));
        Expect(large.Width == 7680 && large.Refresh == new Rate(120, 1));
    }

    private static void Refusals()
    {
        var fake = new Driver();
        var display = new WindowsDisplays(fake);
        void Reject(Connector binding) => Throws<InvalidOperationException>(() => display.Preview(binding, DisplayAction.Extend));
        Reject(new("", 0, "matrix"));
        Reject(Hdmi with { Monitor = "replacement" });
        Reject(Hdmi with { Adapter = "other" });
        Reject(Hdmi with { Instance = 1 });
        Reject(Panel);
        fake.Duplicate = true;
        Reject(Hdmi);
        fake.Duplicate = false;
        Throws<ArgumentException>(() => display.Preview(Hdmi, DisplayAction.Mirror));
        Throws<ArgumentException>(() => display.Preview(Hdmi, DisplayAction.Extend, Panel));
        Throws<InvalidOperationException>(() => display.Preview(Hdmi, DisplayAction.Mirror, Hdmi));
        fake.Next = Timing with { Width = 1920 };
        Throws<InvalidOperationException>(() => display.Preview(Hdmi, DisplayAction.Mirror, Panel));
        fake.Next = Timing with { Vertical = default };
        Reject(Hdmi);
        fake.Next = Timing;
        fake.FailValidation = true;
        Reject(Hdmi);
        fake.FailValidation = false;
        var plan = display.Preview(Hdmi, DisplayAction.Extend);
        fake.Active = [Driver.PanelRoute with { Surface = Driver.PanelRoute.Surface with { Width = 1920 } }];
        Throws<InvalidOperationException>(() => display.Apply(plan));
        fake.Active = [Driver.PanelRoute];
        var stale = display.Preview(Hdmi, DisplayAction.Extend);
        fake.Next = Timing with { Vertical = new(50, 1) };
        Throws<InvalidOperationException>(() => display.Apply(stale));
        fake.Active = [fake.HdmiPrimary];
        Throws<InvalidOperationException>(() => display.Preview(Hdmi, DisplayAction.Detach));
        fake.Active = [fake.HdmiPrimary, Driver.PanelRoute with { Surface = new(3840, 2160, 4, 3840, 0) }];
        Throws<InvalidOperationException>(() => display.Preview(Hdmi, DisplayAction.Detach));
        Expect(!fake.Calls.Contains(false));

        var corrupt = Configuration.Encode([Driver.PanelRoute]);
        corrupt.Modes[0].Id++;
        Throws<InvalidOperationException>(() => corrupt.Decode(corrupt.Paths[0]));
    }

    private static void ReadbackFailures()
    {
        foreach (Action<Driver> change in new Action<Driver>[] {
            d => d.Active = [Driver.PanelRoute],
            d => d.Active[0] = d.Active[0] with { Surface = new(3840, 2160, 4, -100, 0) },
            d => d.Active[1] = d.Active[1] with { Signal = Timing with { Vertical = new(60, 1) } },
            d => d.PanelColor = new(3, new(true, 0, 10, 2)),
            d => d.OutputColor = null,
            d => d.OutputColor = new(1, new(false, 1, 8, 0)),
            d => d.OutputConnector = Hdmi with { Monitor = "replaced" },
            _ => throw new InvalidOperationException("driver failed")
        })
        {
            var driver = new Driver { AfterWrite = change };
            var display = new WindowsDisplays(driver);
            var plan = display.Preview(Hdmi, DisplayAction.Extend, requiredColor: Sdr.Value);
            Throws<DisplayUncertainException>(() => display.Apply(plan));
            Throws<InvalidOperationException>(() => display.Apply(plan));
            Expect(driver.Calls.Count(c => !c) == 1);
        }
    }

    internal sealed class Driver : IDisplayConfig
    {
        private static PathInfo Path(Endpoint source, Endpoint target, uint technology, uint flags) =>
            new(new(source, 0, 0), new(target, 0, technology, 1, 1, Timing.Vertical, 1, 1, 0), flags);

        public static readonly Route PanelRoute = new(Path(Source, Local, 11, 1),
            new(3840, 2160, 4, 0, 0), Timing, null);
        public static readonly Route OtherRoute = new(Path(SecondSource, SecondTarget, 10, 1),
            new(3840, 2160, 4, 3840, 0), Timing, null);
        public Route HdmiPrimary => new(Path(Spare, Output, 5, 1), PanelRoute.Surface, Timing, null);
        public Route[] Active = [PanelRoute];
        public Signal Next = Timing;
        public int PreferredCalls;
        public List<bool> Calls { get; } = [];
        public bool Duplicate, FailValidation, Unplugged;
        public Action<Driver>? AfterWrite;
        public ColorState? OutputColor = Sdr;
        public ColorState PanelColor = Sdr;
        public Connector OutputConnector = Hdmi;

        public Desktop Query()
        {
            var table = Configuration.Encode(Active);
            var ports = new Dictionary<Endpoint, Port>
            {
                [Local] = new(Panel, "same name", 11, 1, 2, PanelColor),
                [Output] = new(OutputConnector, "same name", 5, 1, 2, Active.Any(r => r.Target == Output) ? OutputColor : null)
            };
            if (Duplicate) ports.Add(new(Local.Adapter, 99), ports[Output]);
            if (Unplugged) ports.Remove(Output);
            if (Active.Any(r => r.Target == SecondTarget))
                ports.Add(SecondTarget, new(Second, "same name", 10, 1, 2, Sdr));
            var names = new Dictionary<Endpoint, string>
                { [Source] = "primary", [Spare] = "secondary", [SecondSource] = "other" };
            var paths = table.Paths.Concat([Path(Source, Output, 5, 8), Path(Spare, Output, 5, 8),
                Path(SecondSource, Output, 5, 8)]).ToArray();
            return new(new(paths, table.Modes), ports, names);
        }
        public Signal Preferred(Endpoint target)
        {
            PreferredCalls++;
            return Next;
        }
        public void Set(Configuration config, bool validate)
        {
            Calls.Add(validate);
            if (validate)
            {
                if (FailValidation) throw new InvalidOperationException("validation failed");
                return;
            }
            Active = config.Paths.Select(config.Decode).ToArray();
            AfterWrite?.Invoke(this);
        }
    }
}
