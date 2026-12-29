using System.Runtime.InteropServices;
using static MatrixHub.Presenter.NativeReference;

namespace MatrixHub.Presenter;

// C ABI from dxgi1_6.h, d3d11.h and windows.graphics.directx.direct3d11.interop.h.
// All descriptors have the native layout, including pointer alignment on x64.
internal sealed unsafe class Gpu : IDisposable
{
    internal const int PresentFlags = 0x08 | 0x40; // DXGI_PRESENT_DO_NOT_WAIT | DXGI_PRESENT_RESTRICT_TO_OUTPUT
    [StructLayout(LayoutKind.Sequential)]
    private struct OutputDesc
    {
        public fixed char Name[32];
        public int Left, Top, Right, Bottom, Attached, Rotation;
        public nint Monitor;
        public int BitsPerColor, ColorSpace;
        public fixed float ColorMetadata[11];
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct SwapChainDesc
    {
        public int Width, Height, Format, Stereo, SampleCount, Quality, Usage, BufferCount;
        public int Scaling, SwapEffect, AlphaMode, Flags;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct TextureDesc
    {
        public int Width, Height, Mips, ArraySize, Format, Samples, Quality, Usage, Bind, Cpu, Misc;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct PresentParameters
    {
        public int DirtyRectCount;
        public nint DirtyRects, ScrollRect, ScrollOffset;
    }

    private static readonly Guid TextureId = new("6f15aaf2-d208-4e89-9ab4-489535d34f9c");
    private readonly Stack<NativeReference> owned = [];
    private readonly NativeReference factory;
    private NativeReference chain = null!, context = null!;
    internal NativeReference Device { get; private set; } = null!;
    internal bool Current => ((delegate* unmanaged[Stdcall]<nint, int>)factory[13])(factory.Ptr) != 0;

    private NativeReference Own(NativeReference value)
    {
        owned.Push(value);
        return value;
    }

    internal Gpu(Rectangle target, nint child, Size size)
    {
        Guid factoryId = new("50c83a1c-e072-4c48-87b0-3630fa36a6d0");
        Check(CreateDXGIFactory1(in factoryId, out var result));
        factory = Own(new(result));
        try
        {
            // Exact desktop rectangle identifies the adapter only after the host
            // has verified physical connector identity and an isolated extended path.
            var found = false;
            var hdrDesktop = false;
            var hdrTarget = false;
            for (var a = 0; ; a++)
            {
                using var adapter = Enumerate(factory, 12, a); // EnumAdapters1
                if (adapter == null) break;
                for (var o = 0; ; o++)
                {
                    using var output = Enumerate(adapter, 7, o); // EnumOutputs
                    if (output == null) break;
                    using var output6 = output.As(new("068346e8-aaec-4b84-add7-137f513f77a1"));
                    var desc = output6.Read<OutputDesc>(27); // GetDesc1
                    if (desc.Attached == 0) continue;
                    var hdr = FrameRules.IsHdr(desc.ColorSpace, desc.BitsPerColor);
                    hdrDesktop |= hdr;
                    if (Rectangle.FromLTRB(desc.Left, desc.Top, desc.Right, desc.Bottom) != target) continue;
                    if (found) throw new InvalidOperationException("Ambiguous output.");
                    found = true;
                    hdrTarget = hdr;
                    Initialize(adapter, output, child, size);
                }
            }
            if (!found || !Current || (hdrDesktop && !hdrTarget))
                throw new InvalidOperationException("Unverified output or HDR to SDR conversion required.");
        }
        catch { Dispose(); throw; }
    }

    private static NativeReference? Enumerate(NativeReference parent, int slot, int index)
    {
        nint value;
        var hr = ((delegate* unmanaged[Stdcall]<nint, int, nint*, int>)parent[slot])(parent.Ptr, index, &value);
        if (hr == unchecked((int)0x887A0002)) return null; // DXGI_ERROR_NOT_FOUND
        Check(hr);
        return new(value);
    }

    private void Initialize(NativeReference adapter, NativeReference output, nint child, Size size)
    {
        Check(D3D11CreateDevice(adapter.Ptr, 0, 0, 0x20 /* BGRA */, 0, 0, 7,
            out var d3d, out _, out var immediate));
        var device = Own(new(d3d));
        context = Own(new(immediate));
        using var threading = context.As(new("9b7e4e00-342c-4106-a19f-4f2704f689f0"));
        ((delegate* unmanaged[Stdcall]<nint, int, int>)threading[5])(threading.Ptr, 1);
        using var dxgi = device.As(new("54ec77fa-1377-44e6-8c32-88fd5f44c84c"));
        Check(CreateDirect3D11DeviceFromDXGIDevice(dxgi.Ptr, out var result));
        using var inspectable = new NativeReference(result);
        Device = Own(inspectable.As(new("a37624ab-8d5f-4650-9d3e-9eae3d9bc670"), closable: true));

        var desc = new SwapChainDesc
        {
            Width = size.Width, Height = size.Height, Format = FrameRules.Float16,
            SampleCount = 1, Usage = 0x20, BufferCount = 2, Scaling = 0 /* stretch to fitted child */,
            SwapEffect = 4 /* FLIP_DISCARD */, AlphaMode = 3 /* IGNORE */
        };
        // CreateSwapChainForHwnd, restricted to this specific IDXGIOutput.
        Check(((delegate* unmanaged[Stdcall]<nint, nint, nint, SwapChainDesc*, nint, nint, nint*, int>)
            factory[15])(factory.Ptr, device.Ptr, child, &desc, 0, output.Ptr, &result));
        using var first = new NativeReference(result);
        chain = Own(first.As(new("94d99bdb-f1f8-4ab0-b236-7da0170edab1")));
        Check(((delegate* unmanaged[Stdcall]<nint, nint, int, int>)factory[8])(factory.Ptr, child, 3));
        SetColorSpace();
    }

    private void SetColorSpace()
    {
        const int scRgb = 1; // DXGI_COLOR_SPACE_RGB_FULL_G10_NONE_P709
        int flags;
        Check(((delegate* unmanaged[Stdcall]<nint, int, int*, int>)chain[37])(chain.Ptr, scRgb, &flags));
        if ((flags & 1) == 0) throw new NotSupportedException("scRGB is unavailable.");
        Check(((delegate* unmanaged[Stdcall]<nint, int, int>)chain[38])(chain.Ptr, scRgb));
    }

    internal void Resize(Size size)
    {
        Check(((delegate* unmanaged[Stdcall]<nint, int, int, int, int, int, int>)chain[13])(
            chain.Ptr, 0, size.Width, size.Height, FrameRules.Float16, 0));
        SetColorSpace();
    }

    internal FrameAction Copy(NativeReference frame, Size requested, Size content)
    {
        using var surface = new NativeReference(frame.Read<nint>(6));
        using var access = surface.As(new("a9b3d012-3df2-4ee3-b8d1-8695f457d3c1"));
        Guid id = TextureId;
        nint value;
        Check(((delegate* unmanaged[Stdcall]<nint, Guid*, nint*, int>)access[3])(access.Ptr, &id, &value));
        using var source = new NativeReference(value);
        TextureDesc desc;
        ((delegate* unmanaged[Stdcall]<nint, TextureDesc*, void>)source[10])(source.Ptr, &desc);
        if (desc.Mips != 1 || desc.ArraySize != 1 || desc.Samples != 1 || desc.Quality != 0)
            return FrameAction.Reject;
        var action = FrameRules.Inspect(requested, content, new(desc.Width, desc.Height), desc.Format);
        if (action != FrameAction.Present) return action;
        Check(((delegate* unmanaged[Stdcall]<nint, int, Guid*, nint*, int>)chain[9])(chain.Ptr, 0, &id, &value));
        using var destination = new NativeReference(value);
        ((delegate* unmanaged[Stdcall]<nint, nint, nint, void>)context[47])(
            context.Ptr, destination.Ptr, source.Ptr); // CopyResource
        return FrameAction.Present;
    }

    internal bool Present()
    {
        PresentParameters parameters = default;
        var hr = ((delegate* unmanaged[Stdcall]<nint, int, int, PresentParameters*, int>)chain[22])(
            chain.Ptr, 0, PresentFlags, &parameters);
        if (hr == unchecked((int)0x887A000A)) return false; // WAS_STILL_DRAWING. Drop this frame.
        if (hr != 0) throw new InvalidOperationException("Presentation lost.");
        return true;
    }

    public void Dispose()
    {
        Exception? error = null;
        while (owned.TryPop(out var value))
        {
            try { value.Dispose(); }
            catch (Exception ex) { error ??= ex; }
        }
        if (error != null) throw error;
    }

    [DllImport("dxgi")] private static extern int CreateDXGIFactory1(in Guid id, out nint result);
    [DllImport("d3d11")] private static extern int CreateDirect3D11DeviceFromDXGIDevice(nint dxgi, out nint device);
    [DllImport("d3d11")] private static extern int D3D11CreateDevice(nint adapter, int type, nint software,
        int flags, nint levels, int count, int sdk, out nint device, out int level, out nint context);
}
