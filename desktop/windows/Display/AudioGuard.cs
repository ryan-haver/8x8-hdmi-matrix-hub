using System.Runtime.InteropServices;

namespace MatrixHub.Display;

/// A point-in-time check of every active Windows render endpoint. No audio settings
/// are changed. Run after display activation behind isolation and throughout sharing.
/// Any exception must prevent readiness or trigger immediate local suppression.
///
/// Software mute can be bypassed by exclusive streams. Even hardware mute readback
/// cannot prove silence at a receiver, cover misreported drivers, prevent unmute
/// between checks or qualify encoded passthrough. Keep these paths isolated until
/// independently verified. Do not treat this check alone as a privacy boundary.
public static class AudioGuard
{
    public static void RequireSilentHdmi() => Check(ActiveRenderEndpoints());

    internal readonly record struct Reading(uint Form, Guid? Jack, bool Muted, uint Hardware);
    private static readonly Guid Hdmi = new("D1B9CC2A-F519-417F-91C9-55FA65481001");
    private static readonly Guid DisplayPort = new("E47E4031-3EA6-418D-8F9B-B73843CCBA97");
    private static readonly Guid AudioEndpoint = new("1DA5D803-D492-4EDD-8C23-E0C0FFEE7F0E");

    // EndpointFormFactor.DigitalAudioDisplayDevice covers HDMI and DisplayPort.
    // Also check JackSubType in case the driver describes a display as speakers.
    private static bool IsDisplay(uint form, Guid? jack) => form == 9 || jack == Hdmi || jack == DisplayPort;

    internal static void Check(IEnumerable<Reading> readings)
    {
        try
        {
            foreach (var reading in readings)
            {
                // Unknown digital passthrough, unknown device or invalid render form factor.
                if (reading.Form is 4 or 7 or >= 10)
                    throw new InvalidOperationException("Cannot classify a render endpoint. Check local audio devices.");
                if (IsDisplay(reading.Form, reading.Jack) && (!reading.Muted || (reading.Hardware & 2) == 0))
                    throw new InvalidOperationException("Disable HDMI and DisplayPort audio or verify hardware mute.");
            }
        }
        catch (Exception error) when (error is not InvalidOperationException)
        {
            throw new InvalidOperationException("Cannot verify HDMI audio. Keep sharing stopped.", error);
        }
    }

    private static IEnumerable<Reading> ActiveRenderEndpoints()
    {
        var enumerator = (IEnumeratorDevices)new Enumerator();
        try
        {
            Success(enumerator.EnumAudioEndpoints(0, 1, out var collection)); // eRender, DEVICE_STATE_ACTIVE
            try
            {
                Success(collection.GetCount(out uint count));
                for (uint i = 0; i < count; i++)
                {
                    Success(collection.Item(i, out var device));
                    try { yield return Inspect(device); }
                    finally { Marshal.ReleaseComObject(device); }
                }
            }
            finally { Marshal.ReleaseComObject(collection); }
        }
        finally { Marshal.ReleaseComObject(enumerator); }
    }

    private static Reading Inspect(IDevice device)
    {
        Success(device.OpenPropertyStore(0, out var store)); // STGM_READ
        uint form;
        Guid? jack;
        try
        {
            form = Read(store, 0, value => value.Type == 19 ? value.Number :
                throw new InvalidOperationException("Missing audio endpoint form factor.")); // VT_UI4
            jack = Read<Guid?>(store, 8, value => value.Type switch
            {
                0 => null, // JackSubType is optional
                31 when Guid.TryParse(Marshal.PtrToStringUni(value.Pointer), out var id) => id, // VT_LPWSTR
                _ => throw new InvalidOperationException("Unrecognized audio connector type.")
            });
        }
        finally { Marshal.ReleaseComObject(store); }

        if (!IsDisplay(form, jack)) return new(form, jack, false, 0);
        Guid volumeId = typeof(IEndpointVolume).GUID;
        Success(device.Activate(ref volumeId, 1, 0, out var volume)); // CLSCTX_INPROC_SERVER
        try
        {
            Success(volume.QueryHardwareSupport(out uint hardware));
            Success(volume.GetMute(out int mute));
            return new(form, jack, mute == 1, hardware);
        }
        finally { Marshal.ReleaseComObject(volume); }
    }

    private static T Read<T>(IStore store, uint id, Func<Variant, T> convert)
    {
        var key = new Key(AudioEndpoint, id);
        Success(store.GetValue(ref key, out var value));
        try { return convert(value); }
        finally { Success(PropVariantClear(ref value)); }
    }

    private static void Success(int result)
    {
        if (result != 0) throw new InvalidOperationException($"Windows audio query failed (0x{result:X8}).");
    }

    [StructLayout(LayoutKind.Sequential)]
    private readonly record struct Key(Guid Format, uint Id);

    // PROPVARIANT is 24 bytes on x64, 16 on x86. Reserve room for either ABI.
    [StructLayout(LayoutKind.Explicit, Size = 24)]
    private struct Variant
    {
        [FieldOffset(0)] public ushort Type;
        [FieldOffset(8)] public uint Number;
        [FieldOffset(8)] public nint Pointer;
    }

    [DllImport("ole32.dll", ExactSpelling = true)]
    private static extern int PropVariantClear(ref Variant value);

    [ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
    private class Enumerator { }

    [ComImport, Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IEnumeratorDevices
    {
        [PreserveSig] int EnumAudioEndpoints(int flow, uint state, out ICollectionDevices collection);
    }

    [ComImport, Guid("0BD7A1BE-7A1A-44DB-8397-CC5392387B5E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface ICollectionDevices
    {
        [PreserveSig] int GetCount(out uint count);
        [PreserveSig] int Item(uint index, out IDevice device);
    }

    [ComImport, Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IDevice
    {
        [PreserveSig] int Activate(ref Guid id, uint context, nint parameters, out IEndpointVolume volume);
        [PreserveSig] int OpenPropertyStore(uint access, out IStore store);
    }

    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IStore
    {
        void SkipGetCount();
        void SkipGetAt();
        [PreserveSig] int GetValue(ref Key key, out Variant value);
    }

    // Slots in endpointvolume.h order. Only the two read methods are callable with
    // their native signatures. Never set volume or mute to make a check pass.
    [ComImport, Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IEndpointVolume
    {
        void SkipRegister();
        void SkipUnregister();
        void SkipChannelCount();
        void SkipSetMaster();
        void SkipSetMasterScalar();
        void SkipGetMaster();
        void SkipGetMasterScalar();
        void SkipSetChannel();
        void SkipSetChannelScalar();
        void SkipGetChannel();
        void SkipGetChannelScalar();
        void SkipSetMute();
        [PreserveSig] int GetMute(out int muted);
        void SkipStepInfo();
        void SkipStepUp();
        void SkipStepDown();
        [PreserveSig] int QueryHardwareSupport(out uint flags);
    }
}
