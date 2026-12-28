using System.Drawing.Imaging;
using System.Reflection;
using MatrixHub.Client;

internal static class WindowChecks
{
    public static void VerifyStatus()
    {
        static void Expect(SenderPhase expected, bool paired = true, bool armed = true, bool uncertain = false,
            bool capture = false, bool enabled = false, bool preparing = false, bool invited = false,
            bool confirmed = false, bool stopping = false, bool received = true, bool fresh = true,
            bool stale = false, string? session = null)
        {
            var status = MonitorStatus.Read(paired, armed, uncertain, capture, enabled, preparing,
                invited, confirmed, stopping, received, fresh, stale, session);
            if (status.Phase != expected || status.Summary.Length > 127 ||
                (!paired && status.Hdmi != "Unmanaged") || (uncertain && status.Hdmi != "Check cable"))
                throw new InvalidOperationException($"Unexpected status {status}");
        }
        Expect(SenderPhase.Unpaired, paired: false);
        Expect(SenderPhase.Connecting, received: false, fresh: false);
        Expect(SenderPhase.Ready);
        Expect(SenderPhase.Invited, invited: true);
        Expect(SenderPhase.Waiting, preparing: true);
        Expect(SenderPhase.Preparing, enabled: true, session: "preparing");
        Expect(SenderPhase.Routing, enabled: true, session: "routing");
        Expect(SenderPhase.Live, enabled: true, session: "live", confirmed: true);
        Expect(SenderPhase.Preparing, enabled: true, session: "live", confirmed: false);
        Expect(SenderPhase.Waiting, enabled: false, session: "live", confirmed: true);
        Expect(SenderPhase.Paused, armed: false);
        Expect(SenderPhase.Stopping, stopping: true);
        Expect(SenderPhase.Offline, fresh: false);
        Expect(SenderPhase.Attention, enabled: true, fresh: false, confirmed: true, session: "live");
        Expect(SenderPhase.Attention, uncertain: true, enabled: true, stopping: true);
        Expect(SenderPhase.Attention, capture: true, armed: false);
        Expect(SenderPhase.Attention, stale: true);
        foreach (var phase in Enum.GetValues<SenderPhase>())
        {
            using var icon = SenderStyle.TrayIcon(phase);
            if (icon.Width != 32) throw new InvalidOperationException("Missing notification icon.");
        }
    }

    // Opt-in visual inspection. Use the layout-only constructor and synthetic state. No desktop capture.
    public static void Render(string sample, int width)
    {
        Exception? failure = null;
        var thread = new Thread(() =>
        {
            try
            {
                Application.SetHighDpiMode(HighDpiMode.PerMonitorV2);
                Application.EnableVisualStyles();
                MatrixHub.Client.Program.ConfigureTheme();
                using var form = new Tray();
                form.StartPosition = FormStartPosition.Manual;
                form.Location = new(-24000, -24000);
                form.ShowInTaskbar = false;
                form.ClientSize = new(width, form.ClientSize.Height);
                const BindingFlags flags = BindingFlags.Instance | BindingFlags.NonPublic;
                FieldInfo Field(string name) => typeof(Tray).GetField(name, flags)!;
                T Read<T>(string name) => (T)Field(name).GetValue(form)!;
                void Set(string name, object value) => Field(name).SetValue(form, value);
                if (sample != "setup")
                {
                    var identity = new Pairing("studio", "desk", "", "Studio PC", new("Studio", "In 4"));
                    Set("account", new Account("https://controller.example", identity, new("test", 1, "test"), null, new()));
                    Set("armed", true);
                    Set("received", true);
                    Set("deadline", Environment.TickCount64 + 28000);
                    Set("reviewDeadline", Environment.TickCount64 + 28000);
                    Read<Label>("heading").Text = "Studio PC   ·   Studio / In 4";
                    Read<Label>("info").Text = "Choose a scene. Other senders will receive an invitation.";
                    var scenes = Read<ComboBox>("scenes");
                    scenes.Items.Add(new Scene("test", "Production desk", "send", "1", "1"));
                    scenes.SelectedIndex = 0;
                    Read<Button>("stop").Text = "Stop sharing  ·  Ctrl+Alt+F12";
                    if (sample == "recovery")
                    {
                        void Fail(string? command) => typeof(Tray).GetMethod("ReportExchangeError", flags)!
                            .Invoke(form, [command, "Rejected"]);
                        void Recover() => typeof(Tray).GetMethod("HandleStatus", flags)!.Invoke(form,
                            [new Status("studio", "desk", 28, [scenes.Items.Cast<Scene>().Single()], null, false)]);
                        Fail("Scene request");
                        Recover();
                        Set("armed", false);
                        Read<Label>("state").Text = "Keep safety warning";
                        Fail(null);
                        Recover();
                        if (!Read<Label>("commandError").Text.Contains("Rejected") ||
                            Read<Label>("info").Text.Contains("Rejected") ||
                            Read<Label>("state").Text != "Keep safety warning")
                            throw new InvalidOperationException("Unexpected message after connection recovery.");
                    }
                    if (sample == "invite")
                    {
                        Read<Label>("state").Text = "Invitation · choose a source or stop to decline";
                        Set("session", new Session("1", "test", "invited", "Studio", "test", [],
                            [new Participant("desk", "Studio PC", "invited", null)], "", false));
                        Read<Label>("info").Text = "Studio requested Production desk\nStudio PC → Projector / In 1";
                        Read<ComboBox>("mode").SelectedIndex = 2;
                    }
                }
                typeof(Tray).GetMethod("UpdateOutputHint", flags)!.Invoke(form, null);
                typeof(Tray).GetMethod("ControlsState", flags)!.Invoke(form, null);
                form.Show();
                form.PerformLayout();
                if (Read<Button>("pair").Visible != (sample == "setup") ||
                    Read<Button>("stop").Visible != (sample != "setup") ||
                    Read<Button>("accept").Visible != (sample == "invite") ||
                    Read<Button>("approve").Visible ||
                    Read<Button>("start").Visible != (sample != "setup" && sample != "invite"))
                    throw new InvalidOperationException("Unexpected sharing action visible.");
                bool menu = sample == "tray";
                var popup = Read<ContextMenuStrip>("trayMenu");
                if (menu)
                {
                    popup.Show(form, new Point(10, 10));
                    if (!Read<ToolStripMenuItem>("trayStop").Enabled) throw new InvalidOperationException("Stop missing");
                }
                Control surface = menu ? popup : form;
                using var image = new Bitmap(surface.ClientSize.Width, surface.ClientSize.Height);
                using var frame = new Bitmap(surface.Width, surface.Height);
                surface.DrawToBitmap(frame, new Rectangle(Point.Empty, surface.Size));
                using (var g = Graphics.FromImage(image))
                    g.DrawImageUnscaled(frame, menu ? Point.Empty : form.PointToClient(form.Location));
                if (menu) popup.Close();
                using var data = new MemoryStream();
                image.Save(data, ImageFormat.Png);
                Console.Write(Convert.ToBase64String(data.ToArray()));
            }
            catch (Exception error) { failure = error; }
        });
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        thread.Join();
        if (failure != null) throw failure;
    }
}
