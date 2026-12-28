using System.Runtime.InteropServices;
using Microsoft.Win32;
using MatrixHub.Display;
using Timer = System.Windows.Forms.Timer;

namespace MatrixHub.Client;

internal static class Program
{
    [STAThread]
    private static void Main(string[] args)
    {
        using var mutex = new Mutex(true, @"Local\MatrixHub.HdmiSender", out var own);
        if (!own) return;
        ApplicationConfiguration.Initialize();
        Application.Run(new Tray(args.Contains("--background")));
    }
}

internal sealed record MonitorItem(DisplayTarget Target)
{
    public override string ToString() =>
        $"{Target.Name}  ·  {Target.DeviceName}  ·  Port {Target.Connector.Instance}  ·  {Target.Summary}";
}

internal sealed partial class Tray : Form
{
    private readonly Feed feed = new();
    private readonly NotifyIcon icon = new() { Icon = SystemIcons.Application, Text = "Matrix Hub" };
    private readonly Timer clock = new() { Interval = 1000 };
    private readonly Timer watchdog = new() { Interval = 300 };
    private readonly TextBox server = new() { PlaceholderText = "https://your-hub", Width = 300 };
    private readonly TextBox code = new() { PlaceholderText = "Pairing code", Width = 225, UseSystemPasswordChar = true };
    private readonly ComboBox output = Choice(), mirror = Choice(), scenes = Choice();
    private readonly ComboBox mode = Choice(245);
    private readonly CheckBox sound = new() { Text = "Allow HDMI system audio", AutoSize = true };
    private readonly CheckBox startup = new() { Text = "Open at Windows sign-in", AutoSize = true };
    private readonly Label heading = Note(), state = Note(), info = Note(), window = Note(), warning = Note();
    private readonly Label invitation = Note(), captureWarning = Note();
    private readonly SavedPreview savedPreview = new();
    private string? expiredInvitation;
    private readonly Button pair = Button("Pair and disable output"), start = Button("Request scene"),
        accept = Button("Accept once"), approve = Button("Allow for 24 hours"), pick = Button("Choose window…"),
        stop = Button("Stop sharing"), forget = Button("Unpair"), scan = Button("Refresh displays"),
        arm = Button("Enable invitations"), forgetGrants = Button("Clear approvals");
    private Account? account;
    private Hub? hub;
    private Session? session;
    private Approval? pendingApproval;
    private Session? approvedSession;
    private long deadline;
    private int generation;
    private bool busy, armed, exiting, readySent, sick, unlocked = true;
    private string? stopId;
    private const int Hotkey = 37;
    private const string AutoKey = @"Software\Microsoft\Windows\CurrentVersion\Run";

    [DllImport("user32.dll")] private static extern bool RegisterHotKey(IntPtr window, int id, uint modifiers, uint vk);
    [DllImport("user32.dll")] private static extern bool UnregisterHotKey(IntPtr window, int id);
    [DllImport("user32.dll")] private static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr desktop);

    private static bool Interactive()
    {
        if (SystemInformation.TerminalServerSession) return false;
        var input = OpenInputDesktop(0, false, 1);
        if (input == IntPtr.Zero) return false;
        CloseDesktop(input);
        return true;
    }

    private static ComboBox Choice(int width = 475) => new() { DropDownStyle = ComboBoxStyle.DropDownList, Width = width };
    private static Button Button(string label) => new() { Text = label, AutoSize = true, Padding = new(5, 3, 5, 3) };
    private static Label Note() => new() { AutoSize = true, MaximumSize = new(580, 0), Padding = new(0, 4, 0, 5) };

    private void Build()
    {
        Text = "Matrix Hub   /   HDMI sharing";
        Font = new("Segoe UI", 10);
        AutoScaleMode = AutoScaleMode.Dpi;
        MinimumSize = new(540, 530);
        ClientSize = new(685, 775);
        StartPosition = FormStartPosition.CenterScreen;
        var panel = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown,
            WrapContents = false, AutoScroll = true, Padding = new(20, 12, 20, 20) };
        Controls.Add(panel);
        void Row(params Control[] controls)
        {
            var row = new FlowLayoutPanel { AutoSize = true, MaximumSize = new(615, 0), Margin = new(0) };
            row.Controls.AddRange(controls);
            panel.Controls.Add(row);
        }
        void Title(string title) => Row(new Label { Text = title, AutoSize = true,
            Font = new("Segoe UI Semibold", 11), Margin = new(2, 9, 2, 3) });
        heading.Font = new("Segoe UI Semibold", 17);
        heading.Text = "Pair this PC";
        state.Text = "Output status unknown";
        Row(heading);
        Row(state);
        Row(stop, arm, startup);
        Row(warning);
        captureWarning.ForeColor = Color.DarkRed;
        Row(captureWarning);
        Title("Controller and dedicated HDMI connector");
        server.AccessibleName = "Controller URL";
        code.AccessibleName = "One-time code";
        Row(server, code);
        output.AccessibleName = "Dedicated HDMI output";
        Row(output, scan);
        Row(pair, forget, forgetGrants);
        Title("What to share");
        mode.Items.AddRange(["Extended desktop", "Mirror a display", "One application window"]);
        mode.SelectedIndex = 0;
        mode.AccessibleName = "Source";
        mirror.AccessibleName = "Display to mirror";
        Row(mode, sound);
        Row(mirror);
        Row(pick, window);
        Title("Authorized scenes");
        scenes.AccessibleName = "Authorized scenes";
        Row(scenes);
        Row(start);
        Row(info);
        Row(invitation);
        Row(accept, approve);
        stop.BackColor = Color.FromArgb(152, 29, 42);
        stop.ForeColor = Color.White;
        warning.ForeColor = Color.DarkRed;
        info.Text = "Pair using a code from Computers on the hub.";
        var menu = new ContextMenuStrip();
        menu.Items.Add("Show HDMI sharing", null, (_, _) => Reveal());
        menu.Items.Add("Stop sharing", null, (_, _) => StopLocal("Stopped locally"));
        menu.Items.Add("Stop and exit", null, (_, _) => ExitClient());
        icon.ContextMenuStrip = menu;
        icon.DoubleClick += (_, _) => Reveal();
        icon.Visible = true;
    }

    public Tray(bool background)
    {
        Build();
        mode.SelectedIndexChanged += (_, _) => ControlsState();
        pair.Click += async (_, _) => await Pair();
        scan.Click += (_, _) => Try(RefreshDisplays);
        pick.Click += (_, _) => Try(() =>
        {
            feed.Pick(this);
            window.Text = feed.Window?.LocalName ?? "";
        });
        forgetGrants.Click += (_, _) => Try(() =>
        {
            StopLocal("Invitations paused");
            account!.Approvals.Clear();
            account.Save();
            info.Text = "Cleared approvals";
        });
        arm.Click += (_, _) => Try(() =>
        {
            if (account == null || !Interactive() || !unlocked || stopId != null) return;
            feed.Off(account.Output);
            account.Paused = false;
            account.Save();
            armed = true;
            State("Ready · HDMI off");
        });
        forget.Click += (_, _) => Try(() =>
        {
            if (!StopLocal("Unpairing")) return;
            Account.Forget();
            account = null;
            hub?.Dispose();
            hub = null;
            session = null;
            scenes.Items.Clear();
            stopId = null;
            heading.Text = "Pair this PC";
            info.Text = "Unpaired locally. Revoke this computer in the hub before pairing again.";
            ControlsState();
        });
        start.Click += async (_, _) =>
        {
            if (scenes.SelectedItem is Scene scene && armed && SessionActions.CanChoose(busy, Environment.TickCount64, deadline))
                await Exchange(new { action = "request", scene.SceneId, scene.Revision, scene.SetupRevision,
                    RequestId = Guid.NewGuid().ToString("N") });
            else State("Request unavailable. Wait for a fresh controller reply.");
        };
        accept.Click += async (_, _) => await Consent(false);
        approve.Click += async (_, _) => await Consent(true);
        using (var key = Registry.CurrentUser.OpenSubKey(AutoKey))
            startup.Checked = key?.GetValue("MatrixHub.HDMI") != null;
        startup.Click += (_, _) => Try(() =>
        {
            using var key = Registry.CurrentUser.CreateSubKey(AutoKey);
            if (startup.Checked) key.SetValue("MatrixHub.HDMI", $"\"{Application.ExecutablePath}\" --background");
            else key.DeleteValue("MatrixHub.HDMI", false);
        });
        Shown += (_, _) =>
        {
            if (!RegisterHotKey(Handle, Hotkey, 0x4003, (uint)Keys.F12))
                warning.Text = "Ctrl+Alt+F12 unavailable. Use Stop in the tray.";
            else stop.Text = "Stop sharing  ·  Ctrl+Alt+F12";
            SystemEvents.SessionSwitch += SessionChanged;
            SystemEvents.PowerModeChanged += PowerChanged;
            Try(() =>
            {
                if (Account.Load() is Account a) Connect(a);
                RefreshDisplays();
            });
            ControlsState();
            watchdog.Start();
            clock.Start();
            if (background && account != null && !feed.Uncertain) Hide();
        };
        clock.Tick += async (_, _) => await Poll();
        watchdog.Tick += (_, _) => { Watch(); UpdateInvitation(); };
        FormClosing += (_, e) =>
        {
            if (!exiting && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                Hide();
                return;
            }
            if (account != null && !exiting) StopLocal("Windows is closing");
            UnregisterHotKey(Handle, Hotkey);
            SystemEvents.SessionSwitch -= SessionChanged;
            SystemEvents.PowerModeChanged -= PowerChanged;
            icon.Dispose();
            clock.Dispose();
            watchdog.Dispose();
            hub?.Dispose();
        };
    }

    private void SessionChanged(object sender, SessionSwitchEventArgs e) => BeginInvoke(() =>
    {
        unlocked = e.Reason == SessionSwitchReason.SessionUnlock;
        if (!unlocked) StopLocal("Session changed");
    });

    private void PowerChanged(object sender, PowerModeChangedEventArgs e)
    {
        if (e.Mode != PowerModes.StatusChange) BeginInvoke(() => StopLocal("Power state changed"));
    }

    protected override void WndProc(ref Message m)
    {
        if (m.Msg == 0x312 && m.WParam == Hotkey) StopLocal("Emergency stop");
        base.WndProc(ref m);
    }

    private void Reveal() { Show(); WindowState = FormWindowState.Normal; Activate(); }
    private async void ExitClient()
    {
        if (exiting) return;
        if (!StopLocal("Stopped")) { Reveal(); return; }
        exiting = true;
        Enabled = false;
        clock.Stop();
        if (account is Account owner && hub != null && stopId is string id)
        {
            int epoch = generation;
            bool Current() => !IsDisposed && generation == epoch && ReferenceEquals(account, owner) && stopId == id;
            if (!await SessionActions.StopForExit(hub, owner.Pair, id,
                () => feed.ConfirmOff(owner.Output, Current, feed.Displays.Resolve)))
            {
                if (IsDisposed) return;
                exiting = false;
                Enabled = true;
                clock.Start();
                State("CHECK HDMI NOW · Exit cancelled. Verify the cable and stop again.");
                Reveal();
                return;
            }
        }
        if (IsDisposed) return;
        feed.DiscardWindow();
        if (feed.CaptureWarning is string message)
            MessageBox.Show(this, message, "Verify capture shutdown", MessageBoxButtons.OK, MessageBoxIcon.Warning);
        Close();
    }

    private void State(string message)
    {
        if (IsDisposed) return;
        if (feed.Uncertain && !message.StartsWith("CHECK HDMI NOW", StringComparison.Ordinal))
            message = "CHECK HDMI NOW · " + message;
        state.Text = message;
        var tip = feed.Uncertain ? message : feed.CaptureWarning ?? message;
        icon.Text = tip[..Math.Min(60, tip.Length)];
        icon.Icon = feed.Uncertain || feed.CaptureWarning != null ? SystemIcons.Warning :
            feed.Enabled ? SystemIcons.Error : SystemIcons.Application;
        ControlsState();
    }

    private void Try(Action work)
    {
        try { work(); }
        catch (Exception error) { State(error.Message); }
    }

    private void ControlsState()
    {
        bool paired = account != null, active = feed.Arming || feed.Enabled || approvedSession != null;
        captureWarning.Text = feed.CaptureWarning ?? "";
        bool choice = paired && !active && !feed.Uncertain && feed.CaptureWarning == null;
        pair.Enabled = !paired && !busy;
        server.Enabled = code.Enabled = output.Enabled = !paired;
        scan.Enabled = !active;
        forget.Enabled = paired && !busy && session == null;
        forgetGrants.Enabled = paired;
        arm.Enabled = paired && !armed && !busy && stopId == null && feed.CaptureWarning == null;
        stop.Enabled = paired;
        mode.Enabled = choice;
        pick.Visible = window.Visible = mode.SelectedIndex == 2;
        pick.Enabled = choice;
        sound.Enabled = choice && mode.SelectedIndex != 2;
        if (mode.SelectedIndex == 2) sound.Checked = false;
        mirror.Visible = mode.SelectedIndex == 1;
        mirror.Enabled = choice;
        UpdateInvitation();
        approve.Visible = mode.SelectedIndex != 2;
    }

    private void UpdateInvitation()
    {
        var now = Environment.TickCount64;
        bool available = account != null && armed && !exiting && !feed.Enabled && !feed.Arming &&
            !feed.Uncertain && feed.CaptureWarning == null && approvedSession == null;
        bool invited = available && session?.State == "invited" &&
            session.Participants.Any(p => p.ClientId == account!.Pair.ClientId && p.Status == "invited");
        bool choose = SessionActions.CanChoose(busy, now, deadline);
        start.Enabled = available && choose && session == null && scenes.SelectedItem is Scene;
        accept.Enabled = approve.Enabled = invited && choose;
        var left = SessionActions.SecondsLeft(now, deadline);
        invitation.Text = !invited ? "" :
            (expiredInvitation == session?.SessionId ? "Previous consent expired. Review again. " : "") +
            (left == 0 ? "Review expired. Refreshing…" : $"Review within {left} s before refresh.");
    }
}
