using System.Diagnostics;
using System.Runtime.InteropServices;

namespace MatrixHub.Presenter;

public interface IWindowSource : IDisposable
{
    string LocalName { get; }
    bool MatchesSelection { get; }
    bool IsReady { get; }
    void Start(Rectangle targetBounds, Func<bool> guardValid, Action ready, Action<string> failed);
    bool Stop();
}

/// Single-use local selection. Call every public method on the same STA WinForms
/// thread. Keep the external guard active until the connector is safely detached.
public sealed class WindowPresenter : IWindowSource
{
    private readonly WindowChoice choice;
    private readonly Capture capture;
    private readonly int ownerThread = Environment.CurrentManagedThreadId;
    private readonly System.Windows.Forms.Timer watchdog = new() { Interval = 100 };
    private Surface? surface;
    private Gpu? gpu;
    private Rectangle target;
    private Size requested;
    private Func<bool> guard = null!;
    private Action ready = null!;
    private Action<string> failed = null!;
    private long lastPresented, previousSample;
    private int pending;
    private bool started, stopped, reported, disposed, presenting, cleanShutdown;
    private const string Lost = "Window sharing stopped. Check the selected window, output, color mode and isolation.";

    /// Sensitive local UI text. Never send to the hub or persist as an identifier.
    public string LocalName => choice.Name;
    public bool MatchesSelection => !capture.Closed && choice.Unchanged();
    public bool IsReady => presenting && !stopped && !capture.Closed &&
        surface is { Interrupted: false } && Environment.TickCount64 - lastPresented < FrameRules.TimeoutMs;

    private WindowPresenter(WindowChoice selected)
    {
        choice = selected;
        capture = new(choice.Handle);
        try
        {
            if (capture.Closed || !choice.Unchanged())
                throw new InvalidOperationException("Window changed during selection.");
            watchdog.Tick += (_, _) => CheckHealth();
        }
        catch
        {
            capture.Dispose();
            throw;
        }
    }

    public static WindowPresenter? Pick(IWin32Window owner)
    {
        ArgumentNullException.ThrowIfNull(owner);
        if (!OperatingSystem.IsWindowsVersionAtLeast(10, 0, 19041) ||
            Thread.CurrentThread.GetApartmentState() != ApartmentState.STA)
            throw new NotSupportedException("Window mode requires Windows 10 2004 or later and an STA.");
        var selected = WindowChoice.Pick(owner);
        if (selected == null) return null;
        NativeReference.Check(RoInitialize(0)); // RO_INIT_SINGLETHREADED
        try { return new(selected); }
        catch
        {
            RoUninitialize();
            throw new InvalidOperationException("Windows could not bind the selected window.");
        }
    }

    /// The host owns physical identity, route and audio verification. The guard
    /// must stay fast and synchronous, including after the route goes live.
    public void Start(Rectangle targetBounds, Func<bool> guardValid, Action ready, Action<string> failed)
    {
        CheckThread();
        if (started || stopped) throw new InvalidOperationException("Choose a fresh window.");
        ArgumentNullException.ThrowIfNull(guardValid);
        ArgumentNullException.ThrowIfNull(ready);
        ArgumentNullException.ThrowIfNull(failed);
        guard = guardValid;
        this.ready = ready;
        this.failed = failed;
        started = true;
        target = targetBounds;
        try
        {
            if (!guard() || stopped || !MatchesSelection ||
                Application.HighDpiMode != HighDpiMode.PerMonitorV2 ||
                !FrameRules.Dedicated(target, Screen.AllScreens.Select(s => (s.Bounds, s.Primary))))
                throw new InvalidOperationException();
            requested = capture.ItemSize;
            if (!FrameRules.Valid(requested)) throw new InvalidOperationException();
            surface = new Surface(target, Render, Fail);
            surface.Video.Bounds = FrameRules.Fit(requested, target.Size);
            var handle = surface.Handle;
            gpu = new Gpu(target, surface.Video.Handle, requested);
            if (!guard() || stopped || !gpu.Current) throw new InvalidOperationException();
            surface.Show();
            if (!Healthy()) throw new InvalidOperationException();
            lastPresented = Environment.TickCount64;
            capture.Start(gpu.Device, requested, () =>
            {
                if (Interlocked.Exchange(ref pending, 1) == 0 && !PostMessageW(handle, Surface.Frame, 0, 0))
                    Interlocked.Exchange(ref pending, 0);
            });
            watchdog.Start();
        }
        catch { Fail(); }
    }

    private bool Healthy() => !stopped && guard() && !stopped && !capture.Closed && choice.Available() &&
        gpu!.Current && surface!.Visible && surface.WindowState == FormWindowState.Normal &&
        surface.Bounds == target && surface.ClientSize == target.Size && !surface.Interrupted;

    private void CheckHealth()
    {
        try
        {
            if (!Healthy() || Environment.TickCount64 - lastPresented >= FrameRules.TimeoutMs) Fail();
        }
        catch { Fail(); }
    }

    private void Render()
    {
        if (Interlocked.Exchange(ref pending, 0) == 0 || stopped || gpu == null || surface == null) return;
        try
        {
            if (!Healthy() || Environment.TickCount64 - lastPresented >= FrameRules.TimeoutMs)
                throw new InvalidOperationException();
            FrameAction action;
            Size content;
            using (var frame = capture.Next())
            {
                if (frame == null) return;
                content = frame.Read<Size>(8);
                var sample = frame.Read<long>(7); // SystemRelativeTime in QPC-derived 100 ns units
                var now = Stopwatch.GetElapsedTime(0, Stopwatch.GetTimestamp()).Ticks;
                if (!FrameRules.Fresh(previousSample, sample, now)) throw new InvalidOperationException();
                previousSample = sample;
                action = gpu.Copy(frame, requested, content);
            }
            if (action == FrameAction.Reject) throw new InvalidOperationException();
            if (action == FrameAction.Resize)
            {
                Suppress();
                requested = content;
                surface.Video.Bounds = FrameRules.Fit(content, target.Size);
                gpu.Resize(content);
                capture.Resize(gpu.Device, content);
                return;
            }
            if (!Healthy()) throw new InvalidOperationException();
            if (!gpu.Present()) return;
            lastPresented = Environment.TickCount64;
            if (!IsReady)
            {
                surface.Video.Show();
                if (!Healthy()) throw new InvalidOperationException();
                presenting = true;
                if (!reported)
                {
                    reported = true;
                    ready();
                }
            }
        }
        catch { Fail(); }
    }

    private void Suppress()
    {
        presenting = false;
        if (surface is { IsDisposed: false })
        {
            surface.Video.Hide();
            surface.Refresh();
        }
    }

    private void Fail()
    {
        if (stopped) return;
        StopCore();
        failed(Lost);
    }

    private void CheckThread()
    {
        if (ownerThread != Environment.CurrentManagedThreadId)
            throw new InvalidOperationException("Marshal this call to the picker thread.");
    }

    /// Suppress the video and keep the black background until the host detaches the target.
    public bool Stop()
    {
        CheckThread();
        // Preserve the first cleanup result even when Fail initiated shutdown.
        // Calling back into the host's stop routine would lose this result.
        return stopped ? cleanShutdown : StopCore();
    }

    private bool StopCore()
    {
        stopped = true;
        var clean = true;
        try { Suppress(); } catch { clean = false; }
        try { watchdog.Dispose(); } catch { clean = false; }
        try { capture.Dispose(); } catch { clean = false; }
        try { gpu?.Dispose(); } catch { clean = false; }
        try { RoUninitialize(); } catch { clean = false; }
        cleanShutdown = clean;
        return cleanShutdown;
    }

    public void Dispose()
    {
        CheckThread();
        if (disposed) return;
        disposed = true;
        try { Stop(); }
        finally { surface?.Dispose(); }
    }

    [DllImport("combase")] private static extern int RoInitialize(int type);
    [DllImport("combase")] private static extern void RoUninitialize();
    [DllImport("user32", ExactSpelling = true)]
    private static extern bool PostMessageW(nint hwnd, int message, nint wParam, nint lParam);

    private sealed class Surface : Form
    {
        internal const int Frame = 0x8000 + 41;
        internal readonly Control Video = new VideoControl { Visible = false };
        internal bool Interrupted { get; private set; }
        private readonly Action render;
        protected override bool ShowWithoutActivation => true;

        internal Surface(Rectangle bounds, Action render, Action fail)
        {
            this.render = render;
            AutoScaleMode = AutoScaleMode.None;
            FormBorderStyle = FormBorderStyle.None;
            ShowInTaskbar = false;
            StartPosition = FormStartPosition.Manual;
            TopMost = true;
            BackColor = Color.Black;
            Bounds = bounds;
            Controls.Add(Video);
            FormClosing += (_, e) =>
            {
                if (e.CloseReason == CloseReason.UserClosing) e.Cancel = true;
                fail();
            };
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == Frame) { render(); return; }
            if (m.Msg is 0x7e or 0x218 or 0x2e0) // display, power, DPI
            {
                Interrupted = true;
                Video.Hide();
            }
            base.WndProc(ref m);
        }

        // A flip swap chain owns this child HWND. GDI paints only the black surround.
        private sealed class VideoControl : Control
        {
            public VideoControl() => SetStyle(ControlStyles.Opaque, true);
            protected override void OnPaint(PaintEventArgs e) { }
        }
    }
}
