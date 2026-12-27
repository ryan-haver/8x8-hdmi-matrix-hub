using System.Runtime.InteropServices;

namespace MatrixHub.Presenter;

// One acquired pointer per instance. Keep WinRT IClosable separate from IUnknown
// Release. Slot numbers below include the inherited IUnknown/IInspectable slots.
internal sealed unsafe class NativeReference : IDisposable
{
    private nint pointer;
    private readonly bool close;

    internal NativeReference(nint value, bool close = false)
    {
        pointer = value != 0 ? value : throw new InvalidOperationException("Missing native object.");
        this.close = close;
    }

    internal nint Ptr => pointer != 0 ? pointer : throw new ObjectDisposedException(nameof(NativeReference));
    internal nint this[int index] => (*(nint**)Ptr)[index];
    internal static void Check(int status) => Marshal.ThrowExceptionForHR(status, -1);

    internal NativeReference As(Guid id, bool closable = false)
    {
        Check(Marshal.QueryInterface(Ptr, in id, out var result));
        return new(result, closable);
    }

    internal static NativeReference Factory(string name, Guid id)
    {
        Check(WindowsCreateString("Windows.Graphics.Capture." + name,
            (uint)("Windows.Graphics.Capture.".Length + name.Length), out var classId));
        try
        {
            Check(RoGetActivationFactory(classId, in id, out var result));
            return new(result);
        }
        finally { WindowsDeleteString(classId); }
    }

    internal T Read<T>(int slot) where T : unmanaged
    {
        T value;
        Check(((delegate* unmanaged[Stdcall]<nint, void*, int>)this[slot])(Ptr, &value));
        return value;
    }

    internal void Invoke(int slot) => Check(((delegate* unmanaged[Stdcall]<nint, int>)this[slot])(Ptr));

    public void Dispose()
    {
        if (pointer == 0) return;
        try
        {
            if (close)
            {
                using var closable = As(new("30d5a829-7fa4-4026-83bb-d75bae4ea99e"));
                closable.Invoke(6);
            }
        }
        finally { Marshal.Release(Interlocked.Exchange(ref pointer, 0)); }
    }

    [DllImport("combase", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern int WindowsCreateString(string value, uint length, out nint handle);
    [DllImport("combase")] private static extern int WindowsDeleteString(nint handle);
    [DllImport("combase")] private static extern int RoGetActivationFactory(nint name, in Guid id, out nint result);
}
