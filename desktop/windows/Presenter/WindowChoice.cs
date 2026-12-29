using System.Runtime.InteropServices;
using System.Text;

namespace MatrixHub.Presenter;

internal sealed record WindowChoice(nint Handle, uint Process, uint Thread, string Name)
{
    public override string ToString() => $"{Name}  (PID {Process}, window {Handle:X})";

    internal bool Matches(uint process, uint thread, string windowClass) =>
        Thread != 0 && Thread == thread && Process == process && process != 0 &&
        process != Environment.ProcessId && windowClass is not
            ("" or "Progman" or "WorkerW" or "Shell_TrayWnd" or "Shell_SecondaryTrayWnd");

    internal bool Available()
    {
        var current = GetWindowThreadProcessId(Handle, out var process);
        var className = new StringBuilder(256);
        return GetClassNameW(Handle, className, className.Capacity) > 0
            && Matches(process, current, className.ToString())
            && Handle != GetDesktopWindow() && Handle != GetShellWindow()
            && GetAncestor(Handle, 2 /* GA_ROOT */) == Handle && IsWindowVisible(Handle) && !IsIconic(Handle)
            && DwmGetWindowAttribute(Handle, 14 /* DWMWA_CLOAKED */, out var cloaked, 4) == 0 && cloaked == 0;
    }

    internal bool Unchanged() => Available() && Title(Handle) == Name;

    private static string Title(nint window)
    {
        var text = new StringBuilder(512);
        return GetWindowTextW(window, text, text.Capacity) > 0 ? text.ToString() : "";
    }

    internal static WindowChoice? Pick(IWin32Window owner)
    {
        using var dialog = new Form
        {
            Text = "Choose one window to share", StartPosition = FormStartPosition.CenterParent,
            MinimizeBox = false, MaximizeBox = false, ShowInTaskbar = false,
            ClientSize = new Size(540, 380), MinimumSize = new Size(360, 260), Padding = new Padding(12)
        };
        var list = new ListBox
        {
            AccessibleName = "Open windows", Dock = DockStyle.Fill, IntegralHeight = false,
            HorizontalScrollbar = true
        };
        var buttons = new FlowLayoutPanel { Dock = DockStyle.Bottom, FlowDirection = FlowDirection.RightToLeft, Height = 40 };
        var choose = new Button { Text = "&Choose", DialogResult = DialogResult.OK, Enabled = false, AutoSize = true };
        var cancel = new Button { Text = "Cancel", DialogResult = DialogResult.Cancel, AutoSize = true };
        list.SelectedIndexChanged += (_, _) => choose.Enabled = list.SelectedItem != null;
        buttons.Controls.AddRange([cancel, choose]);
        dialog.Controls.AddRange([list, buttons]);
        dialog.AcceptButton = choose;
        dialog.CancelButton = cancel;

        // The stock system picker also allows a monitor, with no portable way
        // to recover the selected HWND on Windows 10. Offer top-level windows only.
        if (!EnumWindows((hwnd, _) =>
        {
            var thread = GetWindowThreadProcessId(hwnd, out var process);
            var window = new WindowChoice(hwnd, process, thread, "");
            if (!window.Available()) return true;
            var name = Title(hwnd);
            if (!string.IsNullOrWhiteSpace(name)) list.Items.Add(window with { Name = name });
            return true;
        }, 0)) throw new InvalidOperationException("Unable to list open windows.");
        if (dialog.ShowDialog(owner) != DialogResult.OK || list.SelectedItem is not WindowChoice selected)
            return null;
        // Reject stale list entries. Never search by title or retarget an existing selection.
        if (!selected.Unchanged())
            throw new InvalidOperationException("That window changed. Choose it again.");
        return selected;
    }

    private delegate bool EnumCallback(nint window, nint data);
    [DllImport("user32")] private static extern bool EnumWindows(EnumCallback callback, nint data);
    [DllImport("user32")] private static extern nint GetDesktopWindow();
    [DllImport("user32")] private static extern nint GetShellWindow();
    [DllImport("user32")] private static extern nint GetAncestor(nint window, uint flags);
    [DllImport("user32")] private static extern uint GetWindowThreadProcessId(nint window, out uint process);
    [DllImport("user32")] private static extern bool IsWindowVisible(nint window);
    [DllImport("user32")] private static extern bool IsIconic(nint window);
    [DllImport("user32", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern int GetWindowTextW(nint window, StringBuilder title, int length);
    [DllImport("user32", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern int GetClassNameW(nint window, StringBuilder text, int length);
    [DllImport("dwmapi")] private static extern int DwmGetWindowAttribute(nint window, int attribute, out int value, int size);
}
