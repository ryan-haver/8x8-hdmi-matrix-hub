using System.Drawing.Drawing2D;
using System.Runtime.InteropServices;

namespace MatrixHub.Client;

internal static class SenderStyle
{
    private static Color Theme(int rgb, Color contrast) =>
        SystemInformation.HighContrast ? contrast : Color.FromArgb(rgb >> 16, (rgb >> 8) & 255, rgb & 255);

    public static Color Page => Theme(0x0a0e14, SystemColors.Window);
    public static Color Card => Theme(0x111720, SystemColors.Window);
    public static Color Field => Theme(0x1a2331, SystemColors.Window);
    public static Color Edge => Theme(0x303d4f, SystemColors.WindowText);
    public static Color Ink => Theme(0xf0f4f8, SystemColors.WindowText);
    public static Color Quiet => Theme(0xaabacc, SystemColors.WindowText);
    public static Color Cyan => Theme(0x24ddf5, SystemColors.Highlight);
    public static Color Green => Theme(0x50df94, SystemColors.WindowText);
    public static Color Amber => Theme(0xffb355, SystemColors.WindowText);
    public static Color Red => Theme(0xff747d, SystemColors.WindowText);
    public static Color PhaseColor(SenderPhase phase) => phase switch
    {
        SenderPhase.Ready or SenderPhase.Live => Green,
        SenderPhase.Attention => Red,
        SenderPhase.Paused or SenderPhase.Offline or SenderPhase.Invited or SenderPhase.Stopping => Amber,
        SenderPhase.Unpaired => Quiet,
        _ => Cyan
    };

    public static Color Behind(Control child)
    {
        var parent = child.Parent;
        while (parent != null && parent.BackColor.A == 0) parent = parent.Parent;
        return parent?.BackColor ?? Page;
    }

    public static int Px(this Control c, int size) => c.LogicalToDeviceUnits(size);

    public static GraphicsPath Rounded(Rectangle rect, int radius)
    {
        var path = new GraphicsPath();
        int d = Math.Min(radius * 2, Math.Min(rect.Width, rect.Height));
        if (d <= 1) { path.AddRectangle(rect); return path; }
        path.AddArc(rect.X, rect.Y, d, d, 180, 90);
        path.AddArc(rect.Right - d, rect.Y, d, d, 270, 90);
        path.AddArc(rect.Right - d, rect.Bottom - d, d, d, 0, 90);
        path.AddArc(rect.X, rect.Bottom - d, d, d, 90, 90);
        path.CloseFigure();
        return path;
    }

    public static void Box(Graphics g, Rectangle bounds, int radius, Color fill, Color edge, int width = 1)
    {
        using var brush = new SolidBrush(fill);
        using var pen = new Pen(edge, width);
        using var path = Rounded(bounds, radius);
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.FillPath(brush, path);
        g.DrawPath(pen, path);
    }

    public static Icon Logo(int size)
    {
        using var stream = typeof(SenderStyle).Assembly.GetManifestResourceStream("MatrixHub.Client.MatrixHub.ico")!;
        return new Icon(stream, size, size);
    }

    [DllImport("user32.dll")]
    private static extern bool DestroyIcon(IntPtr handle);

    public static Icon TrayIcon(SenderPhase phase)
    {
        using var logo = Logo(32);
        if (phase == SenderPhase.Unpaired) return (Icon)logo.Clone();
        using var bmp = new Bitmap(32, 32);
        using (var g = Graphics.FromImage(bmp))
        {
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.DrawIcon(logo, new Rectangle(0, 0, 28, 28));
            using var color = new SolidBrush(PhaseColor(phase));
            g.FillEllipse(Brushes.Black, 12, 12, 20, 20);
            g.FillEllipse(color, 14, 14, 16, 16);
            using var pen = new Pen(Color.Black, 2.5f);
            if (phase == SenderPhase.Live)
                g.FillPolygon(Brushes.Black, new Point[] { new(19, 17), new(27, 22), new(19, 27) });
            else if (phase is SenderPhase.Attention or SenderPhase.Invited)
            {
                g.FillRectangle(Brushes.Black, 20, 16, 4, 7);
                g.FillRectangle(Brushes.Black, 20, 25, 4, 3);
            }
            else if (phase == SenderPhase.Paused)
            {
                g.FillRectangle(Brushes.Black, 18, 18, 3, 8);
                g.FillRectangle(Brushes.Black, 23, 18, 3, 8);
            }
            else if (phase == SenderPhase.Offline) g.DrawLine(pen, 17, 22, 27, 22);
            else if (phase == SenderPhase.Ready)
                g.DrawLines(pen, new Point[] { new(17, 22), new(21, 25), new(27, 18) });
            else g.FillEllipse(Brushes.Black, 18, 18, 8, 8);
        }
        var handle = bmp.GetHicon();
        try
        {
            using var borrowed = Icon.FromHandle(handle);
            return (Icon)borrowed.Clone();
        }
        finally { DestroyIcon(handle); }
    }
}

internal sealed class MenuRenderer : ToolStripProfessionalRenderer
{
    protected override void OnRenderMenuItemBackground(ToolStripItemRenderEventArgs e)
    {
        if (!e.Item.Selected || !e.Item.Enabled) return;
        var area = new Rectangle(1, 1, e.Item.Width - 3, e.Item.Height - 3);
        SenderStyle.Box(e.Graphics, area, 5, SenderStyle.Field, SenderStyle.Cyan);
    }

    protected override void OnRenderToolStripBackground(ToolStripRenderEventArgs e) =>
        e.Graphics.Clear(SenderStyle.Card);

    protected override void OnRenderSeparator(ToolStripSeparatorRenderEventArgs e)
    {
        using var line = new Pen(SenderStyle.Edge);
        e.Graphics.DrawLine(line, 6, e.Item.Height / 2, e.Item.Width - 6, e.Item.Height / 2);
    }

    protected override void OnRenderToolStripBorder(ToolStripRenderEventArgs e)
    {
        using var line = new Pen(SenderStyle.Edge);
        e.Graphics.DrawRectangle(line, 0, 0, e.ToolStrip.Width - 1, e.ToolStrip.Height - 1);
    }
}

internal sealed class HubChoice : ComboBox
{
    public HubChoice()
    {
        DropDownStyle = ComboBoxStyle.DropDownList;
        FlatStyle = FlatStyle.Flat;
        DrawMode = DrawMode.OwnerDrawFixed;
        ItemHeight = Font.Height + 2;
    }

    protected override void OnFontChanged(EventArgs e)
    {
        base.OnFontChanged(e);
        ItemHeight = Font.Height + 2;
    }

    protected override void OnDrawItem(DrawItemEventArgs e)
    {
        var index = e.Index;
        bool selected = e.State.HasFlag(DrawItemState.Selected) && !e.State.HasFlag(DrawItemState.ComboBoxEdit);
        var text = index >= 0 ? GetItemText(Items[index]) : AccessibleName switch
        {
            "Dedicated HDMI output" => Items.Count == 0 ? "No output available" : "Choose an output",
            "Display to mirror" => "Choose a display",
            _ => "No scenes available"
        };
        var ink = selected ? SenderStyle.Page : index < 0 || !Enabled ? SenderStyle.Quiet : SenderStyle.Ink;
        if (selected && SystemInformation.HighContrast) ink = SystemColors.HighlightText;
        using var fill = new SolidBrush(selected ? SenderStyle.Cyan : SenderStyle.Field);
        e.Graphics.FillRectangle(fill, e.Bounds);
        TextRenderer.DrawText(e.Graphics, text, Font, e.Bounds, ink, TextFormatFlags.VerticalCenter |
            TextFormatFlags.NoPrefix | TextFormatFlags.EndEllipsis | TextFormatFlags.SingleLine);
        base.OnDrawItem(e);
    }
}

internal enum Emphasis { Normal, Primary, Stop }

internal sealed class HubButton : Button
{
    private readonly Emphasis tone;
    private bool hover, pressed;

    public HubButton(string text, Emphasis tone)
    {
        this.tone = tone;
        Text = text;
        UseMnemonic = false;
        FlatStyle = FlatStyle.Flat;
        FlatAppearance.BorderSize = 0;
        Cursor = Cursors.Hand;
        DoubleBuffered = true;
        Height = 42;
        Margin = Padding.Empty;
        Dock = DockStyle.Top;
    }

    protected override void OnMouseEnter(EventArgs e) { hover = true; Invalidate(); base.OnMouseEnter(e); }
    protected override void OnMouseLeave(EventArgs e) { hover = pressed = false; Invalidate(); base.OnMouseLeave(e); }
    protected override void OnMouseDown(MouseEventArgs e) { pressed = true; Invalidate(); base.OnMouseDown(e); }
    protected override void OnMouseUp(MouseEventArgs e) { pressed = false; Invalidate(); base.OnMouseUp(e); }
    protected override void OnPaint(PaintEventArgs e)
    {
        if (SystemInformation.HighContrast) { base.OnPaint(e); return; }
        var g = e.Graphics;
        g.Clear(SenderStyle.Behind(this));
        var bounds = new Rectangle(1, 1, Width - 3, Height - 3);
        if (bounds.Width < 1 || bounds.Height < 1) return;
        bool primary = tone == Emphasis.Primary && Enabled, stop = tone == Emphasis.Stop && Enabled;
        Color surface = stop ? Color.FromArgb(64, 30, 40) : SenderStyle.Field;
        Color ink = !Enabled ? SenderStyle.Quiet : primary ? SenderStyle.Page : stop ? SenderStyle.Red : SenderStyle.Ink;
        Color edge = Focused ? SenderStyle.Ink : stop ? SenderStyle.Red :
            Enabled && hover ? SenderStyle.Cyan : SenderStyle.Edge;
        SenderStyle.Box(g, bounds, this.Px(9), surface, edge, Focused ? 2 : 1);
        if (primary)
        {
            using var fill = new LinearGradientBrush(bounds, hover ? Color.FromArgb(104, 241, 255) : SenderStyle.Cyan,
                Color.FromArgb(39, 185, 255), 12f);
            using var shape = SenderStyle.Rounded(bounds, this.Px(9));
            g.FillPath(fill, shape);
        }
        if (Enabled && (hover || pressed))
        {
            using var shade = new SolidBrush(pressed ? Color.FromArgb(46, Color.Black) : Color.FromArgb(18, Color.White));
            using var shape = SenderStyle.Rounded(bounds, this.Px(9));
            g.FillPath(shade, shape);
        }
        if (Focused && ShowFocusCues)
        {
            using var focus = new Pen(ink, 2) { DashStyle = DashStyle.Dot };
            g.DrawRectangle(focus, Rectangle.Inflate(bounds, -5, -5));
        }
        TextRenderer.DrawText(g, Text, Font, bounds, ink, TextFormatFlags.HorizontalCenter |
            TextFormatFlags.VerticalCenter | TextFormatFlags.NoPrefix | TextFormatFlags.EndEllipsis);
    }
}

internal sealed class Surface(bool field) : TableLayoutPanel
{
    public Surface() : this(false) { }
    protected override void OnResize(EventArgs e) { base.OnResize(e); Invalidate(); }

    protected override void OnPaint(PaintEventArgs e)
    {
        var thickness = field && ContainsFocus ? this.Px(2) : 1;
        var bounds = new Rectangle(1, 1, Width - 3, Height - 3);
        if (bounds.Width < 2 || bounds.Height < 2) return;
        e.Graphics.Clear(SenderStyle.Behind(this));
        SenderStyle.Box(e.Graphics, bounds, this.Px(field ? 9 : 14), BackColor,
            field && ContainsFocus ? SenderStyle.Cyan : SenderStyle.Edge, thickness);
        base.OnPaint(e);
    }
}
