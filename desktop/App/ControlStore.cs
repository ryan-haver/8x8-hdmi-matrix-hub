using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Runtime.Versioning;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Win32;

namespace MatrixHub.Client;

// Call only after an explicit local action. A keyring may prompt or be locked.
// This account is separate from commissioned Windows HDMI sender credentials.
internal sealed class ControlStore : IControlStore
{
    private const string Service = "io.matrixhub.desktop.control";
    private const string Account = "control-v1";
    private const int Limit = 64 * 1024;
    private enum Operation { Save, Load, Forget }
    private static readonly SemaphoreSlim Gate = new(1, 1);

    public Task Save(ControlAccount account) => Access(Operation.Save, account);
    public Task<ControlAccount?> Load() => Access(Operation.Load);
    public Task Forget() => Access(Operation.Forget);

    internal static void Validate(ControlAccount account)
    {
        if (account.Credential == null || string.IsNullOrWhiteSpace(account.Server))
            throw new InvalidDataException("Invalid control account.");
        Hub.Validate(account.Server);
        account.Credential.Validate();
    }

    private static async Task<ControlAccount?> Access(Operation operation, ControlAccount? account = null)
    {
        await Gate.WaitAsync().ConfigureAwait(false);
        byte[]? data = null;
        byte[]? result = null;
        try
        {
            if (operation == Operation.Save)
            {
                Validate(account!);
                data = JsonSerializer.SerializeToUtf8Bytes(account);
                if (data.Length > Limit) throw new InvalidDataException();
            }

            if (OperatingSystem.IsLinux())
                result = await SecretService(operation, data).ConfigureAwait(false);
            else
                result = await Task.Run(() =>
                {
                    if (OperatingSystem.IsWindows()) return WindowsStore(operation, data);
                    if (OperatingSystem.IsMacOS()) return Keychain.Access(operation, data);
                    throw new PlatformNotSupportedException();
                }).ConfigureAwait(false);

            if (result == null) return null;
            if (result.Length > Limit) throw new InvalidDataException();
            var saved = JsonSerializer.Deserialize<ControlAccount>(result) ?? throw new InvalidDataException();
            Validate(saved);
            return saved;
        }
        catch (Exception)
        {
            // Never propagate helper output, malformed payloads or native diagnostics.
            throw new InvalidOperationException(
                "Could not access the saved control account. Check your system credential store and unlock it.");
        }
        finally
        {
            if (data != null) CryptographicOperations.ZeroMemory(data);
            if (result != null) CryptographicOperations.ZeroMemory(result);
            Gate.Release();
        }
    }

    [SupportedOSPlatform("windows")]
    private static byte[]? WindowsStore(Operation operation, byte[]? data)
    {
        const string path = @"Software\MatrixHub\Desktop";
        using var key = operation == Operation.Save
            ? Registry.CurrentUser.CreateSubKey(path)
            : Registry.CurrentUser.OpenSubKey(path, writable: operation == Operation.Forget);
        if (key == null) return null;
        if (operation == Operation.Save)
        {
            var protectedBytes = ProtectedData.Protect(data!, null, DataProtectionScope.CurrentUser);
            key.SetValue(Account, protectedBytes, RegistryValueKind.Binary);
        }
        else if (operation == Operation.Forget)
            key.DeleteValue(Account, throwOnMissingValue: false);
        else if (key.GetValue(Account) is object value)
            return ProtectedData.Unprotect((byte[])value, null, DataProtectionScope.CurrentUser);
        return null;
    }

    private static async Task<byte[]?> SecretService(Operation operation, byte[]? data)
    {
        using var process = new Process
        {
            StartInfo = new ProcessStartInfo("/usr/bin/secret-tool")
            {
                UseShellExecute = false, RedirectStandardInput = true, RedirectStandardOutput = true,
                RedirectStandardError = true, StandardInputEncoding = new UTF8Encoding(false)
            }
        };
        var args = process.StartInfo.ArgumentList;
        args.Add(operation switch
        {
            Operation.Save => "store",
            Operation.Load => "lookup",
            Operation.Forget => "clear",
            _ => throw new InvalidOperationException()
        });
        if (operation == Operation.Save) args.Add("--label=Matrix Hub control account");
        args.Add("application");
        args.Add(Service);
        args.Add("account");
        args.Add(Account);

        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(60));
        var token = timeout.Token;
        if (!process.Start()) throw new IOException();
        var buffer = new byte[Limit + 1];
        try
        {
            // Service prompts may take time. Never block the UI or retain stderr.
            async Task<bool> HasErrors()
            {
                var stream = process.StandardError.BaseStream;
                if (await stream.ReadAsync(new byte[1], token).ConfigureAwait(false) == 0) return false;
                await stream.CopyToAsync(Stream.Null, token).ConfigureAwait(false);
                return true;
            }
            async Task SendInput()
            {
                try
                {
                    if (data != null)
                        await process.StandardInput.BaseStream.WriteAsync(data, token).ConfigureAwait(false);
                }
                finally { process.StandardInput.Close(); } // EOF terminates the exact UTF-8 bytes.
            }
            var errors = HasErrors();
            var read = process.StandardOutput.BaseStream.ReadAtLeastAsync(buffer, buffer.Length,
                throwOnEndOfStream: false, cancellationToken: token).AsTask();
            await Task.WhenAll(errors, read, SendInput(), process.WaitForExitAsync(token)).ConfigureAwait(false);
            if (process.ExitCode == 1 && operation == Operation.Load && read.Result == 0 && !errors.Result)
                return null;
            if (process.ExitCode != 0 || read.Result > Limit) throw new IOException();
            return operation == Operation.Load ? buffer[..read.Result] : null;
        }
        finally
        {
            CryptographicOperations.ZeroMemory(buffer);
            if (!process.HasExited) process.Kill();
        }
    }

    [SupportedOSPlatform("macos")]
    private static class Keychain
    {
        private const string Security = "/System/Library/Frameworks/Security.framework/Security";
        private const string Core = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation";
        private const int Missing = -25300; // errSecItemNotFound
        private static readonly nint SecurityHandle = NativeLibrary.Load(Security);
        private static readonly nint CoreHandle = NativeLibrary.Load(Core);

        private static nint SecurityKey(string symbol) =>
            Marshal.ReadIntPtr(NativeLibrary.GetExport(SecurityHandle, symbol));

        private static nint CreateDictionary() => Require(CFDictionaryCreateMutable(0, 0,
            NativeLibrary.GetExport(CoreHandle, "kCFTypeDictionaryKeyCallBacks"),
            NativeLibrary.GetExport(CoreHandle, "kCFTypeDictionaryValueCallBacks")));

        private static nint Require(nint value) => value != 0 ? value : throw new InvalidOperationException();

        private static void SetString(nint query, string key, string value)
        {
            var text = Require(CFStringCreateWithCString(0, value, 0x08000100)); // UTF-8
            try { CFDictionarySetValue(query, SecurityKey(key), text); }
            finally { CFRelease(text); }
        }

        internal static byte[]? Access(Operation operation, byte[]? data)
        {
            var query = CreateDictionary();
            try
            {
                CFDictionarySetValue(query, SecurityKey("kSecClass"), SecurityKey("kSecClassGenericPassword"));
                SetString(query, "kSecAttrService", Service);
                SetString(query, "kSecAttrAccount", Account);
                if (operation == Operation.Forget)
                {
                    if (SecItemDelete(query) is not (0 or Missing)) throw new IOException();
                    return null;
                }
                if (operation == Operation.Save)
                {
                    SaveSecret(query, data!);
                    return null;
                }
                var yes = Marshal.ReadIntPtr(NativeLibrary.GetExport(CoreHandle, "kCFBooleanTrue"));
                CFDictionarySetValue(query, SecurityKey("kSecReturnData"), yes);
                var status = SecItemCopyMatching(query, out var result);
                if (status == Missing) return null;
                if (status != 0 || result == 0) throw new IOException();
                try
                {
                    var length = CFDataGetLength(result);
                    if (length is <= 0 or > Limit) throw new InvalidDataException();
                    var bytes = new byte[(int)length];
                    Marshal.Copy(CFDataGetBytePtr(result), bytes, 0, bytes.Length);
                    return bytes;
                }
                finally { CFRelease(result); }
            }
            finally { CFRelease(query); }
        }

        private static void SaveSecret(nint query, byte[] data)
        {
            var values = CreateDictionary();
            try
            {
                var secret = Require(CFDataCreate(0, data, data.Length));
                try
                {
                    CFDictionarySetValue(values, SecurityKey("kSecValueData"), secret);
                    var status = SecItemUpdate(query, values);
                    if (status == Missing)
                    {
                        CFDictionarySetValue(query, SecurityKey("kSecValueData"), secret);
                        status = SecItemAdd(query, 0);
                    }
                    if (status != 0) throw new IOException();
                }
                finally { CFRelease(secret); }
            }
            finally { CFRelease(values); }
        }

        [DllImport(Security)] private static extern int SecItemCopyMatching(nint query, out nint result);
        [DllImport(Security)] private static extern int SecItemAdd(nint item, nint result);
        [DllImport(Security)] private static extern int SecItemUpdate(nint query, nint changes);
        [DllImport(Security)] private static extern int SecItemDelete(nint query);
        [DllImport(Core)] private static extern nint CFDictionaryCreateMutable(nint a, nint capacity, nint keys, nint values);
        [DllImport(Core)] private static extern void CFDictionarySetValue(nint dictionary, nint key, nint value);
        [DllImport(Core)] private static extern nint CFStringCreateWithCString(nint a,
            [MarshalAs(UnmanagedType.LPUTF8Str)] string text, uint encoding);
        [DllImport(Core)] private static extern nint CFDataCreate(nint a, byte[] bytes, nint length);
        [DllImport(Core)] private static extern nint CFDataGetLength(nint data);
        [DllImport(Core)] private static extern nint CFDataGetBytePtr(nint data);
        [DllImport(Core)] private static extern void CFRelease(nint value);
    }
}
