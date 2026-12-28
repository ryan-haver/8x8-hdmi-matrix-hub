using static MatrixHub.Client.SenderStyle;

namespace MatrixHub.Client;

internal sealed partial class Tray
{
    private readonly Banner banner = new();
    private readonly Meter controller = new("Controller", 0), connector = new("HDMI output", 1), activity = new("Sharing", 2);
    private readonly Label hint = Note(), pairingHelp = Note(), outputHint = Note(), modeHelp = Note();
    private readonly Button recover = Button("Forget isolated PC and exit…");
    private readonly Button manage = Button("Connection"), hide = Button("Hide to tray");
    private readonly TableLayoutPanel connection = Stack(true), share = Stack(true);
    private TableLayoutPanel credentials = null!, maintenance = null!, approvals = null!, actions = null!;
    private TableLayoutPanel mirrors = null!, sceneChoice = null!, sourceChoice = null!;
    private readonly Label activeSource = Note(), commandError = Note();
    private readonly Label pairTitle = Note();
    private readonly ContextMenuStrip trayMenu = new();
    private readonly ToolStripMenuItem trayTitle = new(), trayDetails = new(), trayStop = new("Stop sharing");
    private MonitorStatus? lastStatus;
    private bool received, stale, detailsOpen;

    private static ComboBox Choice() => new HubChoice();
    private static Button Button(string label, Emphasis tone = Emphasis.Normal) =>
        new HubButton(label, tone) { Font = new("Segoe UI Semibold", 10) };
    private static Label Note() => new() { AutoSize = true, Dock = DockStyle.Top, UseMnemonic = false,
        Margin = Padding.Empty, ForeColor = Quiet, BackColor = Color.Transparent };
    private static Label Caption(string text) => new() { Text = text, AutoSize = true,
        Margin = new(1, 0, 0, 7), Font = new("Segoe UI Semibold", 9.5f), ForeColor = Ink };
    private static TableLayoutPanel Stack(bool card = false)
    {
        TableLayoutPanel result = card ? new Surface() : new TableLayoutPanel();
        result.AutoSize = true;
        result.AutoSizeMode = AutoSizeMode.GrowAndShrink;
        result.Margin = Padding.Empty;
        result.Dock = DockStyle.Top;
        result.BackColor = card ? Card : Color.Transparent;
        result.ColumnCount = 1;
        result.ColumnStyles.Add(new(SizeType.Percent, 100));
        if (card) result.Padding = new(22, 20, 22, 20);
        return result;
    }

    private static TableLayoutPanel Row(Control first, Control second, int rightWidth)
    {
        var row = Stack();
        row.ColumnCount = 2;
        row.ColumnStyles.Add(new(SizeType.Absolute, rightWidth));
        second.Margin = new(12, 0, 0, 0);
        row.Controls.Add(first, 0, 0);
        row.Controls.Add(second, 1, 0);
        return row;
    }

    private static void Add(TableLayoutPanel stack, Control item, int above = 0)
    {
        if (above > 0) item.Margin = new(0, above, 0, 0);
        item.TabIndex = stack.RowCount;
        stack.RowStyles.Add(new(SizeType.AutoSize));
        stack.Controls.Add(item, 0, stack.RowCount++);
    }

    private static TableLayoutPanel FieldGroup(string title, Control value)
    {
        var stack = Stack();
        Add(stack, Caption(title));
        value.Dock = DockStyle.Fill;
        value.BackColor = Field;
        value.ForeColor = Ink;
        value.Margin = Padding.Empty;
        if (value is TextBox box) box.BorderStyle = BorderStyle.None;
        var field = new Surface(true) { BackColor = Field, Dock = DockStyle.Top, Margin = Padding.Empty,
            Height = 42, Padding = value is ComboBox ? new(9, 7, 7, 5) : new(12, 10, 10, 6) };
        field.Controls.Add(value);
        value.GotFocus += (_, _) => field.Invalidate();
        value.LostFocus += (_, _) => field.Invalidate();
        Add(stack, field);
        return stack;
    }

    private void Build()
    {
        SuspendLayout();
        Text = "Matrix Hub   /   HDMI sharing";
        Icon = Logo(48);
        Font = new("Segoe UI", 10);
        BackColor = Page;
        ForeColor = Ink;
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        MinimumSize = new(576, 460);
        ClientSize = new(648, 700);
        StartPosition = FormStartPosition.CenterScreen;
        var scroll = new Panel { AutoScroll = true, Dock = DockStyle.Fill, BackColor = Page };
        var body = Stack();
        body.Padding = new(24, 0, 24, 18);
        scroll.Controls.Add(body);
        var meters = new Surface { Dock = DockStyle.Top, BackColor = Card, Height = 68, Padding = new(4, 3, 4, 3),
            Margin = Padding.Empty, RowCount = 1, ColumnCount = 3 };
        meters.RowStyles.Add(new(SizeType.Percent, 100));
        for (int i = 0; i < 3; i++) meters.ColumnStyles.Add(new(SizeType.Percent, 100f / 3));
        meters.Controls.AddRange([controller, connector, activity]);
        var top = Stack();
        top.Padding = new(24, 0, 24, 16);
        Add(top, meters);
        Add(top, actions = Row(stop, manage, 155), 10);
        captureWarning.ForeColor = Red;
        captureWarning.AccessibleRole = state.AccessibleRole = AccessibleRole.Alert;
        state.ForeColor = Amber;
        state.Padding = new(2, 0, 2, 12);
        warning.ForeColor = Amber;
        Add(top, captureWarning, 6);
        Add(top, warning, 6);
        Add(body, state, 2);
        Add(body, recover, 6);
        commandError.ForeColor = Red;
        commandError.AccessibleRole = AccessibleRole.Alert;
        commandError.Padding = new(2, 0, 2, 12);
        Add(body, commandError);
        pairTitle.Font = new("Segoe UI Semibold", 15);
        pairTitle.ForeColor = Ink;
        Add(connection, pairTitle);
        Add(connection, pairingHelp, 4);
        server.AccessibleName = "Controller URL";
        code.AccessibleName = "One-time pairing code";
        output.AccessibleName = "Dedicated HDMI output";
        output.DropDownWidth = 600;
        credentials = Row(FieldGroup("Controller URL", server), FieldGroup("Pairing code", code), 200);
        Add(connection, credentials, 18);
        var displays = Row(FieldGroup("Dedicated HDMI output", output), scan, 165);
        output.AccessibleDescription = "Only secondary HDMI outputs can be paired.";
        scan.Margin = new(12, 29, 0, 0);
        Add(connection, displays, 16);
        Add(connection, outputHint, 6);
        hint.Text = "Pairing disables this output now and at sign-in. Use a dedicated HDMI port.";
        hint.ForeColor = Amber;
        Add(connection, hint, 14);
        Add(connection, pair, 16);
        maintenance = Row(forgetGrants, forget, 175);
        Add(connection, maintenance, 14);
        Add(body, connection);
        heading.Font = new("Segoe UI Semibold", 13);
        heading.ForeColor = Ink;
        Add(share, heading);
        Add(share, info, 6);
        Add(share, arm, 12);
        mode.Items.AddRange(["Extended desktop", "Mirror a display", "One application window"]);
        mode.SelectedIndex = 0;
        mode.AccessibleName = "Source";
        mirror.AccessibleName = "Display to mirror";
        scenes.AccessibleName = "Authorized scene";
        scenes.DropDownWidth = mirror.DropDownWidth = 600;
        Add(share, activeSource, 12);
        Add(share, sourceChoice = FieldGroup("What to share", mode), 14);
        Add(share, mirrors = FieldGroup("Display to mirror", mirror), 10);
        Add(share, pick, 12);
        Add(share, window, 4);
        Add(share, modeHelp, 6);
        Add(share, sound, 10);
        Add(share, sceneChoice = FieldGroup("Authorized scene", scenes), 14);
        Add(share, start, 14);
        invitation.ForeColor = Amber;
        Add(share, invitation, 12);
        approvals = Row(accept, approve, 225);
        Add(share, approvals, 12);
        Add(body, share);
        startup.Margin = new(2, 10, 0, 0);
        startup.ForeColor = Quiet;
        hide.Height = 37;
        Add(body, Row(startup, hide, 144), 14);
        Controls.Add(scroll);
        Controls.Add(top);
        Controls.Add(banner);
        manage.Click += (_, _) => { detailsOpen = !detailsOpen; ControlsState(); };
        hide.Click += (_, _) => Hide();
        output.SelectedIndexChanged += (_, _) => UpdateOutputHint();
        InitMenu();
        ResumeLayout(true);
    }

    private void UpdateOutputHint()
    {
        outputHint.Text = output.SelectedItem is MonitorItem display ? display.ToString() :
            output.Items.Count == 0 ? "No eligible HDMI output found. Connect a secondary display and refresh."
            : "Select the connector wired to your matrix.";
    }

    private void InitMenu()
    {
        trayTitle.Font = new("Segoe UI Semibold", 10);
        if (!SystemInformation.HighContrast)
        {
            trayMenu.BackColor = Card;
            trayMenu.ForeColor = Ink;
            trayMenu.Renderer = new MenuRenderer();
        }
        trayMenu.ShowImageMargin = false;
        trayMenu.ShowCheckMargin = false;
        trayMenu.Opening += (_, _) =>
        {
            UpdateInvitation();
            trayStop.Text = stop.Text;
        };
        trayMenu.Items.AddRange(new ToolStripItem[] { trayTitle, trayDetails, new ToolStripSeparator() });
        trayTitle.Click += (_, _) => Reveal();
        trayDetails.Click += (_, _) => Reveal();
        trayMenu.Items.Add("Show HDMI sharing", null, (_, _) => Reveal());
        trayStop.Click += (_, _) => StopLocal("Stopped locally");
        trayMenu.Items.Add(trayStop);
        trayMenu.Items.Add(new ToolStripSeparator());
        trayMenu.Items.Add("Stop and exit", null, (_, _) => ExitClient());
        icon.ContextMenuStrip = trayMenu;
        icon.MouseClick += (_, e) => { if (e.Button == MouseButtons.Left) Reveal(); };
        icon.DoubleClick += (_, _) => Reveal();
    }

    private void Present(bool invited, long now)
    {
        bool paired = account != null;
        if (!paired || session != null || feed.Uncertain || feed.CaptureWarning != null) detailsOpen = false;
        actions.Visible = paired;
        recover.Visible = paired && feed.Uncertain;
        recover.Enabled = !busy && !exiting && unlocked;
        manage.Enabled = session == null && !feed.Uncertain && feed.CaptureWarning == null;
        manage.Text = detailsOpen ? "Back to sharing" : "Connection";
        connection.Visible = !paired || detailsOpen;
        share.Visible = paired && !detailsOpen;
        credentials.Visible = hint.Visible = pair.Visible = !paired;
        maintenance.Visible = paired;
        pairTitle.Text = paired ? "Connection" : "Pair this PC";
        if (paired) pairingHelp.Text = server.Text;
        else pairingHelp.Text = "In Computers on your controller, create a pairing code for this PC.";
        arm.Visible = paired && !armed;
        start.Visible = !invited && session == null;
        approvals.Visible = invited;
        approve.Visible = mode.SelectedIndex != 2;
        bool locked = feed.Enabled || feed.Arming || approvedSession != null;
        sceneChoice.Visible = session == null;
        sourceChoice.Visible = modeHelp.Visible = !locked;
        mirrors.Visible = !locked && mode.SelectedIndex == 1;
        sound.Visible = !locked && mode.SelectedIndex != 2;
        pick.Visible = !locked && mode.SelectedIndex == 2;
        activeSource.Visible = locked;
        activeSource.Text = feed.SourceMode switch
        {
            "extend" => "Source · Extended desktop",
            "window" => "Source · One application window",
            "mirror" => "Source · Mirrored display",
            _ => ""
        };
        modeHelp.Text = mode.SelectedIndex switch
        {
            1 => "Everything on the selected display will be visible.",
            2 => "Window sharing is silent and requires your approval each time.",
            _ => "Move content to the extended display to share it."
        };
        window.Visible = !locked && mode.SelectedIndex == 2 && window.Text.Length > 0;
        state.Visible = state.Text.Length > 0;
        commandError.Visible = commandError.Text.Length > 0;
        warning.Visible = warning.Text.Length > 0;
        captureWarning.Visible = captureWarning.Text.Length > 0;
        invitation.Visible = invitation.Text.Length > 0;
        outputHint.Visible = outputHint.Text.Length > 0;
        var status = MonitorStatus.Read(paired, armed, feed.Uncertain, feed.CaptureWarning != null,
            feed.Enabled, feed.Arming || approvedSession != null, invited,
            readySent && Permitted(), stopId != null || session?.State == "stopping",
            received, now < deadline, stale, session?.State);
        Render(status);
    }

    private void Render(MonitorStatus snapshot)
    {
        if (snapshot == lastStatus) return;
        banner.UpdateStatus(snapshot);
        controller.Set(snapshot.Controller, snapshot.Controller == "Connected" ? Green : Quiet);
        connector.Set(snapshot.Hdmi, snapshot.Hdmi switch { "On" => Amber, "Off" => Green, "Check cable" => Red, _ => Quiet });
        activity.Set(snapshot.Sharing, PhaseColor(snapshot.Phase));
        trayTitle.Text = $"Matrix Hub  ·  {snapshot.Badge}";
        trayDetails.Text = $"Controller: {snapshot.Controller}    HDMI: {snapshot.Hdmi}";
        trayTitle.ForeColor = PhaseColor(snapshot.Phase);
        trayDetails.ForeColor = Quiet;
        trayStop.ForeColor = Red;
        trayStop.Enabled = account != null;
        icon.Text = snapshot.Summary;
        if (lastStatus?.Phase != snapshot.Phase)
        {
            var previous = icon.Icon;
            icon.Icon = TrayIcon(snapshot.Phase);
            previous?.Dispose();
        }
        lastStatus = snapshot;
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing && !IsDisposed)
        {
            hub?.Dispose();
            clock.Dispose();
            watchdog.Dispose();
            var active = icon.Icon;
            icon.Dispose();
            active?.Dispose();
            trayMenu.Dispose();
            Icon?.Dispose();
        }
        base.Dispose(disposing);
    }
}
