namespace MatrixHub.Platforms;

public static partial class LinuxDesktop
{
    /// No environment access, utilities or native handles are used by these checks.
    public static void SelfTest()
    {
        static void Check(bool result)
        {
            if (!result) throw new InvalidOperationException("Linux desktop fixture failed.");
        }

        static void Reject(Action action)
        {
            try { action(); }
            catch (Exception ex) when (ex is InvalidDataException or InvalidOperationException) { return; }
            throw new InvalidOperationException("Linux desktop accepted an unsafe fixture.");
        }

        Check(Detect("x11", "wayland-0", ":0") == Session.Wayland);
        Check(Detect("wayland", null, ":0") == Session.Wayland);
        Check(Detect("x11", null, "remote:0") == Session.Unknown);
        Check(Detect("x11", null, ":0") == Session.X11);
        Check(WindowPicker("v u 3\n") == true && WindowPicker("v u 1") == false &&
            WindowPicker("v u 4") == false && WindowPicker("u 2") == null);

        static string Edid(byte tag)
        {
            var bytes = new byte[128];
            Array.Fill(bytes, (byte)255, 1, 6);
            bytes[8] = tag;
            bytes[127] = (byte)(6 - tag);
            return string.Join("\n", bytes.Chunk(16).Select(chunk => "        " + Convert.ToHexString(chunk)));
        }

        static string Snapshot(RandrAction state, byte tag = 2)
        {
            var active = state != RandrAction.Disable;
            var x = state == RandrAction.Extend ? 1920 : 0;
            const string transform = """
                Transform: 1.000000 0.000000 0.000000
                           0.000000 1.000000 0.000000
                           0.000000 0.000000 1.000000
                """;
            const string timing = """
                h: width 1920 start 2008 end 2052 total 2200 skew 0 clock 67.50KHz
                        v: height 1080 start 1084 end 1089 total 1125 clock 60.00Hz
                """;
            return $"""
                Screen 0: minimum 8 x 8, current {1920 + x} x 1080, maximum 16384 x 16384
                eDP-1 connected primary 1920x1080+0+0 (0x4a) normal (normal left inverted right x axis y axis) 500mm x 300mm
                    Identifier: 0x41
                    CRTC: 0
                    CRTCs: 0 1
                    {transform}
                    EDID:
                {Edid(1)}
                  1920x1080 (0x4a) 148.500MHz +HSync +VSync *current
                        {timing}
                HDMI-1 connected{(active ? $" 1920x1080+{x}+0 (0x4a) normal" : "")} (normal left inverted right x axis y axis)
                    Identifier: 0x42
                    CRTCs: 0 1
                    {(active ? "CRTC: 1\n    " : "")}{transform}
                    EDID:
                {Edid(tag)}
                  1920x1080 (0x4a) 148.500MHz +HSync +VSync{(active ? " *current" : "")}
                        {timing}
                  1920x1080 (0x4b) 148.350MHz +HSync +VSync
                        h: width 1920 start 2008 end 2052 total 2200 skew 0 clock 67.43KHz
                        v: height 1080 start 1084 end 1089 total 1125 clock 59.94Hz
                """;
        }

        var off = Snapshot(RandrAction.Disable);
        var state = off;
        var reply = off;
        var calls = new List<string>();
        var adapter = new RandrAdapter(_ => Task.FromResult(state), (arguments, _) =>
        {
            calls.Add(string.Join(" ", arguments));
            state = reply;
            return Task.CompletedTask;
        });
        RandrAdapter.Plan Prepare(RandrAction action, string? mode = "0x4a") =>
            adapter.PrepareAsync("0x42", action, mode, CancellationToken.None).GetAwaiter().GetResult();
        static void Apply(RandrAdapter.Plan plan, bool authorized = true) =>
            plan.ApplyAsync(p => authorized && p == plan, CancellationToken.None).GetAwaiter().GetResult();

        Check(RandrSnapshot.Parse(off).Outputs[1].Modes[1].Hertz == 59.94m);
        Reject(() => RandrSnapshot.Parse(off.Replace("1.000000", "1.250000")));
        Reject(() => RandrSnapshot.Parse(off.Replace("0x42", "0x41")));
        Reject(() => Prepare(RandrAction.Mirror, "0x4b"));
        Reject(() => Prepare(RandrAction.Extend, "0xff"));
        Reject(() => Apply(Prepare(RandrAction.Extend), false));
        var consent = Prepare(RandrAction.Extend);
        Reject(() => consent.ApplyAsync(_ =>
        {
            state = Snapshot(RandrAction.Disable, 3);
            return true;
        }, CancellationToken.None).GetAwaiter().GetResult());
        state = off;
        var stale = Prepare(RandrAction.Extend);
        state = Snapshot(RandrAction.Disable, 3);
        Reject(() => Apply(stale));
        state = Snapshot(RandrAction.Disable, 1);
        Reject(() => Prepare(RandrAction.Extend));
        state = off.Replace(" primary", "");
        Reject(() => Prepare(RandrAction.Extend));
        Check(calls.Count == 0);

        state = off;
        reply = Snapshot(RandrAction.Extend);
        var extend = Prepare(RandrAction.Extend);
        Apply(extend);
        Reject(() => Apply(extend));
        Check(calls.Count == 1 && calls[0] == "--output 0x42 --mode 0x4a --crtc 1 --pos 1920x0 --rotate normal --reflect normal");
        reply = off;
        Apply(Prepare(RandrAction.Disable, null));
        Check(calls[1] == "--output 0x42 --off");
        reply = Snapshot(RandrAction.Mirror);
        Apply(Prepare(RandrAction.Mirror));
        Check(calls[2].Contains("--pos 0x0", StringComparison.Ordinal));
        Reject(() => Apply(Prepare(RandrAction.Disable, null))); // Still active after --off.
        state = off;
        reply = Snapshot(RandrAction.Extend).Replace("0x4a", "0x4c");
        Reject(() => Apply(Prepare(RandrAction.Extend)));
        Check(calls.Count == 5);
        int observations = 0;
        state = off;
        var interrupted = new RandrAdapter(_ => { observations++; return Task.FromResult(state); }, (_, _) =>
        {
            state = Snapshot(RandrAction.Extend);
            throw new IOException("Ambiguous write.");
        });
        var uncertain = interrupted.PrepareAsync("0x42", RandrAction.Extend, "0x4a", CancellationToken.None)
            .GetAwaiter().GetResult();
        Reject(() => Apply(uncertain));
        Check(observations == 4);
    }
}
