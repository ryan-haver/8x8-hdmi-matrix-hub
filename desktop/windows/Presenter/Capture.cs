using System.Runtime.InteropServices;
using static MatrixHub.Presenter.NativeReference;

namespace MatrixHub.Presenter;

// Windows SDK windows.graphics.capture.h typed event handlers. No rendering on
// the worker thread. The UI thread serializes frame access, resizing and shutdown.
[ComVisible(true), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
[Guid("51a947f7-79cf-5a3e-a3a5-1289cfa6dfe8")]
public interface IFrameSignal
{
    [PreserveSig] int Invoke(nint sender, nint args);
}

[ComVisible(true), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
[Guid("e9c610c0-a68c-5bd9-8021-8589346eeee2")]
public interface IClosedSignal
{
    [PreserveSig] int Invoke(nint sender, nint args);
}

internal sealed unsafe class Capture : IDisposable
{
    [ComVisible(true), ClassInterface(ClassInterfaceType.None)]
    internal sealed class Signal(Action notify) : IFrameSignal, IClosedSignal
    {
        public int Invoke(nint sender, nint args)
        {
            try { notify(); return 0; }
            catch { return unchecked((int)0x80004005); }
        }
    }

    private readonly NativeReference item;
    private readonly long closedToken;
    private NativeReference? pool, session;
    private long? frameToken;
    private volatile bool closed;
    internal bool Closed => closed;
    internal Size ItemSize => item.Read<Size>(7);

    internal Capture(nint window)
    {
        using var support = Factory("GraphicsCaptureSession", new("2224a540-5974-49aa-b232-0882536f4cb5"));
        if (support.Read<byte>(6) == 0) throw new NotSupportedException("Window capture is unavailable.");
        using var interop = Factory("GraphicsCaptureItem", new("3628e81b-3cac-4c60-b7f4-23ce0e0c3356"));
        Guid itemId = new("79c3f95b-31f7-4ec2-a464-632ef5d30760");
        nint result;
        // IGraphicsCaptureItemInterop.CreateForWindow. Hold this exact item until Stop.
        Check(((delegate* unmanaged[Stdcall]<nint, nint, Guid*, nint*, int>)interop[3])(
            interop.Ptr, window, &itemId, &result));
        item = new(result);
        try { closedToken = Subscribe<IClosedSignal>(item, () => closed = true); }
        catch { item.Dispose(); throw; }
    }

    private static long Subscribe<T>(NativeReference source, Action notify)
    {
        using var handler = new NativeReference(Marshal.GetComInterfaceForObject(new Signal(notify), typeof(T)));
        long token;
        Check(((delegate* unmanaged[Stdcall]<nint, nint, long*, int>)source[8])(source.Ptr, handler.Ptr, &token));
        return token;
    }

    private static void Remove(NativeReference source, long token) =>
        Check(((delegate* unmanaged[Stdcall]<nint, long, int>)source[9])(source.Ptr, token));

    internal void Start(NativeReference device, Size size, Action signal)
    {
        using var factory = Factory("Direct3D11CaptureFramePool", new("589b103f-6bbc-5df5-a991-02e28b3b66d5"));
        nint result;
        // IDirect3D11CaptureFramePoolStatics2.CreateFreeThreaded
        Check(((delegate* unmanaged[Stdcall]<nint, nint, int, int, Size, nint*, int>)factory[6])(
            factory.Ptr, device.Ptr, FrameRules.Float16, 2, size, &result));
        pool = new(result, close: true);
        frameToken = Subscribe<IFrameSignal>(pool, signal);
        Check(((delegate* unmanaged[Stdcall]<nint, nint, nint*, int>)pool[10])(pool.Ptr, item.Ptr, &result));
        session = new(result, close: true);
        using var options = session.As(new("2c39ae40-7d2e-5044-804e-8b6799d4cf9e"));
        Check(((delegate* unmanaged[Stdcall]<nint, byte, int>)options[7])(options.Ptr, 0)); // no cursor
        session.Invoke(6); // StartCapture
    }

    internal NativeReference? Next()
    {
        var frame = pool!.Read<nint>(7);
        return frame == 0 ? null : new NativeReference(frame, close: true);
    }

    internal void Resize(NativeReference device, Size size) =>
        Check(((delegate* unmanaged[Stdcall]<nint, nint, int, int, Size, int>)pool![6])(
            pool.Ptr, device.Ptr, FrameRules.Float16, 2, size));

    public void Dispose()
    {
        try
        {
            try { if (frameToken is long token) Remove(pool!, token); }
            finally { Remove(item, closedToken); }
        }
        finally
        {
            try { session?.Dispose(); }
            finally
            {
                try { pool?.Dispose(); }
                finally { item.Dispose(); }
            }
        }
    }
}
