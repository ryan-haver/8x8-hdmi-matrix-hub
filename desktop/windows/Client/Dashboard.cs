using System.Drawing.Drawing2D;
using static MatrixHub.Client.SenderStyle;

namespace MatrixHub.Client;

internal sealed class Banner : Panel
{
    private readonly Icon logo = Logo(64);
    private readonly Font brand = new("Segoe UI", 17, FontStyle.Bold);
    private readonly Font subtitle = new("Segoe UI", 10);
    private readonly Font status = new("Segoe UI Semibold", 10);
    private MonitorStatus? current;

    public Banner()
    {
        Dock = DockStyle.Top;
        Margin = Padding.Empty;
        Height = 84;
        DoubleBuffered = true;
        ResizeRedraw = true;
        AccessibleRole = AccessibleRole.StaticText;
    }

    public void UpdateStatus(MonitorStatus snapshot)
    {
        if (snapshot == current) return;
        current = snapshot;
        AccessibleName = $"Matrix Hub HDMI sharing · {snapshot.Badge}";
        Invalidate();
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        var g = e.Graphics;
        if (Width < 2 || Height < 2) return;
        int P(int n) => this.Px(n);
        g.Clear(Page);
        if (!SystemInformation.HighContrast)
        {
            using var gradient = new LinearGradientBrush(ClientRectangle, Color.FromArgb(11, 33, 44), Page, 15f);
            g.FillRectangle(gradient, ClientRectangle);
            using var grid = new Pen(Color.FromArgb(10, Cyan));
            for (int x = 0; x < Width; x += P(24)) g.DrawLine(grid, x, 0, x, Height);
            for (int y = 0; y < Height; y += P(24)) g.DrawLine(grid, 0, y, Width, y);
            g.SmoothingMode = SmoothingMode.AntiAlias;
            using var line = new Pen(Color.FromArgb(40, Cyan), P(1));
            for (int y = 0; y < 3; y++)
            {
                int x = Width - P(240 + y * 16), top = P(10 + y * 9);
                g.DrawLines(line, new Point[] { new(x - P(36), top), new(x, top), new(x + P(43), top + P(43)),
                    new(Width - P(62), top + P(43)) });
                g.FillEllipse(line.Brush, x - P(38), top - P(2), P(4), P(4));
            }
        }
        g.DrawIcon(logo, new Rectangle(P(24), P(17), P(50), P(50)));
        TextRenderer.DrawText(g, "Matrix Hub", brand, new Point(P(83), P(13)), Ink);
        TextRenderer.DrawText(g, "HDMI sharing", subtitle, new Point(P(86), P(46)), Quiet);
        if (current == null) return;
        var ink = PhaseColor(current.Phase);
        string badge = current.Phase == SenderPhase.Unpaired ? "Setup" : current.Badge;
        int w = TextRenderer.MeasureText(g, badge, status).Width + P(38);
        var chip = new Rectangle(Width - w - P(25), P(25), w, P(32));
        Box(g, chip, P(16), Card, SystemInformation.HighContrast ? Ink : Color.FromArgb(115, ink));
        using var dot = new SolidBrush(ink);
        g.FillEllipse(dot, chip.Left + P(12), chip.Top + P(12), P(8), P(8));
        TextRenderer.DrawText(g, badge, status, new Rectangle(chip.Left + P(24), chip.Top, w, chip.Height),
            ink, TextFormatFlags.VerticalCenter | TextFormatFlags.Left);
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing) { logo.Dispose(); brand.Dispose(); subtitle.Dispose(); status.Dispose(); }
        base.Dispose(disposing);
    }
}

internal sealed class Meter : Panel
{
    private readonly Label caption, reading;
    private readonly int index;

    public Meter(string text, int index)
    {
        this.index = index;
        Margin = Padding.Empty;
        BackColor = Card;
        Dock = DockStyle.Fill;
        caption = new Label { Text = text, AutoSize = true, ForeColor = Quiet, Font = new("Segoe UI", 9) };
        reading = new Label { AutoSize = true, Font = new("Segoe UI Semibold", 10), UseMnemonic = false };
        Controls.AddRange([caption, reading]);
        DoubleBuffered = true;
        ResizeRedraw = true;
        PlaceText();
    }

    public void Set(string text, Color color)
    {
        if (reading.Text == text && reading.ForeColor == color) return;
        reading.Text = text;
        reading.ForeColor = color;
        Invalidate();
    }

    private void PlaceText()
    {
        int x = this.Px(46);
        caption.Location = new(x, this.Px(9));
        reading.Location = new(x - 1, this.Px(29));
    }

    protected override void OnDpiChangedAfterParent(EventArgs e)
    {
        base.OnDpiChangedAfterParent(e);
        PlaceText();
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        var g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        using var line = new Pen(Edge);
        if (index != 0) g.DrawLine(line, 0, this.Px(10), 0, Height - this.Px(10));
        g.TranslateTransform(this.Px(14), this.Px(18));
        g.ScaleTransform(DeviceDpi / 96f, DeviceDpi / 96f);
        using var pen = new Pen(reading.ForeColor, 1.7f) { StartCap = LineCap.Round, EndCap = LineCap.Round };
        if (index == 0)
        {
            g.DrawRectangle(pen, 3, 3, 18, 7);
            g.DrawRectangle(pen, 3, 14, 18, 7);
            g.DrawLine(pen, 6, 6.5f, 8, 6.5f);
            g.DrawLine(pen, 6, 17.5f, 8, 17.5f);
        }
        else if (index == 1)
        {
            g.DrawRectangle(pen, 2, 4, 20, 13);
            g.DrawLine(pen, 12, 17, 12, 21);
            g.DrawLine(pen, 7, 21, 17, 21);
        }
        else
        {
            g.FillEllipse(pen.Brush, 10, 10, 4, 4);
            foreach (int r in new[] { 6, 10 })
                foreach (int angle in new[] { -45, 135 })
                    g.DrawArc(pen, 12 - r, 12 - r, r * 2, r * 2, angle, 90);
        }
    }
}
