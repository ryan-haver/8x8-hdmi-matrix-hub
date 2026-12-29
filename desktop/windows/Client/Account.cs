using System.Security.Cryptography;
using System.Text.Json;
using MatrixHub.Display;

namespace MatrixHub.Client;

internal sealed record Selection(string Mode, Connector? Mirror, bool Audio, string? WindowKey);
internal sealed record Approval(string Scope, Selection Selection, DisplayTiming Timing,
                                DateTimeOffset Until, DisplayColor? Color = null)
{
    public bool Covers(string scope, Selection source, DisplayTiming timing, DateTimeOffset now) =>
        Color != null && Scope == scope && Selection == source && Until > now && Timing == timing &&
        source.Mode is "extend" or "mirror";
}

internal sealed record Account(string Server, Pairing Pair, Connector Output, DisplayTiming? Timing, Dictionary<string, Approval> Approvals)
{
    public bool Paused { get; set; }
    private static readonly string Folder = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "MatrixHub", "Desktop");
    private static readonly string FilePath = Path.Combine(Folder, "account.bin");

    public static Account? Load()
    {
        if (!File.Exists(FilePath)) return null;
        var bytes = ProtectedData.Unprotect(File.ReadAllBytes(FilePath), null, DataProtectionScope.CurrentUser);
        try { return JsonSerializer.Deserialize<Account>(bytes) ?? throw new InvalidDataException(); }
        finally { CryptographicOperations.ZeroMemory(bytes); }
    }

    public void Save()
    {
        Directory.CreateDirectory(Folder);
        var data = JsonSerializer.SerializeToUtf8Bytes(this);
        var staging = FilePath + ".new";
        try
        {
            File.WriteAllBytes(staging, ProtectedData.Protect(data, null, DataProtectionScope.CurrentUser));
            File.Move(staging, FilePath, true);
        }
        finally
        {
            CryptographicOperations.ZeroMemory(data);
            File.Delete(staging);
        }
    }

    public static void Forget()
    {
        File.Delete(FilePath);
        File.Delete(FilePath + ".new");
    }
}
