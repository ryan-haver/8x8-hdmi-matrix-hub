using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;

namespace MatrixHub.Platforms;

// XIDs and EDID digests are local, session-scoped evidence. They are not
// persistent commissioning IDs. Never serialize these records to the hub.
internal sealed record RandrMode(string Id, int Width, int Height, decimal Hertz, string Modeline);
internal sealed record RandrSurface(RandrMode Mode, int X, int Y, int Crtc);
internal sealed record RandrOutput(string Name, string Id, bool Connected, bool Primary, string? Edid,
    string Properties, string Color, int[] Crtcs, RandrMode[] Modes, RandrSurface? Active)
{
    internal bool Hdmi => Regex.IsMatch(Name, @"\AHDMI-?(?:A-)?[0-9]+(?:-[0-9]+)?\z");
}

internal sealed record RandrSnapshot(int Width, int Height, int MaxWidth, int MaxHeight, RandrOutput[] Outputs)
{
    private static InvalidDataException Invalid() => new("Unrecognized or inconsistent XRandR state.");

    private static Match MatchLine(string text, string pattern)
    {
        var match = Regex.Match(text, pattern, RegexOptions.NonBacktracking | RegexOptions.CultureInvariant);
        return match.Success ? match : throw Invalid();
    }

    private static int Number(string value) =>
        ushort.TryParse(value, NumberStyles.None, CultureInfo.InvariantCulture, out var n) ? n : throw Invalid();

    internal static RandrSnapshot Parse(string text)
    {
        var lines = text.ReplaceLineEndings("\n").Split('\n', StringSplitOptions.RemoveEmptyEntries);
        if (lines.Length == 0) throw Invalid();
        var screen = MatchLine(lines[0], @"^Screen 0: minimum \d+ x \d+, current (\d+) x (\d+), maximum (\d+) x (\d+)$");
        var outputs = new List<RandrOutput>();
        for (int i = 1; i < lines.Length;)
        {
            var start = i++;
            while (i < lines.Length && char.IsWhiteSpace(lines[i][0])) i++;
            outputs.Add(ParseOutput(lines[start..i]));
        }
        if (outputs.Count == 0 || outputs.Select(o => o.Id).Distinct().Count() != outputs.Count ||
            outputs.Select(o => o.Name).Distinct().Count() != outputs.Count) throw Invalid();
        return new(Number(screen.Groups[1].Value), Number(screen.Groups[2].Value),
            Number(screen.Groups[3].Value), Number(screen.Groups[4].Value), outputs.ToArray());
    }

    private static RandrOutput ParseOutput(string[] lines)
    {
        // Fail closed for rotated, reflected, panning or non-identity layouts.
        var head = MatchLine(lines[0], @"^([A-Za-z0-9_.-]+) (connected|disconnected)( primary)?" +
            @"(?: (\d+)x(\d+)\+(\d+)\+(\d+) \((0x[0-9a-f]+)\) normal)? \([a-z ]*\)(?: \d+mm x \d+mm)?$");
        var connected = head.Groups[2].Value == "connected";
        var primary = head.Groups[3].Success;
        var active = head.Groups[8].Success;
        if ((!connected && active) || (primary && !active)) throw Invalid();

        string? Field(string prefix)
        {
            var matches = lines.Skip(1).Select(line => line.Trim()).Where(s => s.StartsWith(prefix, StringComparison.Ordinal)).ToArray();
            if (matches.Length > 1) throw Invalid();
            return matches.Length == 0 ? null : matches[0][prefix.Length..].Trim();
        }

        var id = MatchLine(Field("Identifier:") ?? "", @"^0x[1-9a-f][0-9a-f]{0,7}$").Value;
        var crtc = Field("CRTC:");
        var crtcs = (Field("CRTCs:") ?? throw Invalid()).Split(' ', StringSplitOptions.RemoveEmptyEntries)
            .Select(Number).ToArray();
        if (active != (crtc != null) || Field("Panning:") != null) throw Invalid();

        var properties = new StringBuilder();
        var modes = new List<RandrMode>();
        RandrMode? selected = null;
        string? edid = null;
        var transform = false;
        for (int i = 1; i < lines.Length; i++)
        {
            var line = lines[i].Trim();
            if (line == "EDID:")
            {
                if (edid != null) throw Invalid();
                var hex = new StringBuilder();
                while (i + 1 < lines.Length && Regex.IsMatch(lines[i + 1].Trim(), "^[a-fA-F0-9]{32}$"))
                    hex.Append(lines[++i].Trim());
                var bytes = Convert.FromHexString(hex.ToString());
                if (bytes.Length < 128 || bytes.Length != (1 + bytes[126]) * 128 ||
                    !bytes.AsSpan(0, 8).SequenceEqual(new byte[] { 0, 255, 255, 255, 255, 255, 255, 0 }) ||
                    bytes.Chunk(128).Any(block => block.Sum(b => (int)b) % 256 != 0)) throw Invalid();
                edid = Convert.ToHexString(SHA256.HashData(bytes));
            }
            else if (line.StartsWith("Transform:", StringComparison.Ordinal))
            {
                if (transform || i + 2 >= lines.Length) throw Invalid();
                transform = true;
                var matrix = string.Join(" ", line[10..], lines[++i], lines[++i]);
                if (Regex.Replace(matrix.Trim(), @"\s+", " ") !=
                    "1.000000 0.000000 0.000000 0.000000 1.000000 0.000000 0.000000 0.000000 1.000000")
                    throw Invalid();
            }
            else if (line.Contains(" (0x", StringComparison.Ordinal))
            {
                if (i + 2 >= lines.Length) throw Invalid();
                var mode = ParseMode(line, lines[++i].Trim(), lines[++i].Trim());
                if (line.Contains(" *current", StringComparison.Ordinal))
                {
                    if (selected != null) throw Invalid();
                    selected = mode;
                }
                modes.Add(mode);
            }
            else if (!Regex.IsMatch(line, @"^(Timestamp|CRTC|Gamma|Brightness|filter):"))
                properties.AppendLine(line);
        }
        if (modes.Select(m => m.Id).Distinct().Count() != modes.Count || active != (selected != null))
            throw Invalid();

        RandrSurface? surface = null;
        if (selected != null)
        {
            int index = Number(crtc!);
            if (!transform || !crtcs.Contains(index) || selected.Id != head.Groups[8].Value ||
                selected.Width != Number(head.Groups[4].Value) || selected.Height != Number(head.Groups[5].Value))
                throw Invalid();
            surface = new(selected, Number(head.Groups[6].Value), Number(head.Groups[7].Value), index);
        }
        return new(head.Groups[1].Value, id, connected, primary, edid,
            Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(properties.ToString()))),
            $"{Field("Gamma:")}/{Field("Brightness:")}/{Field("filter:")}", crtcs, modes.ToArray(), surface);
    }

    private static RandrMode ParseMode(string line, string horizontal, string vertical)
    {
        var mode = MatchLine(line, @"^\S+ \((0x[1-9a-f][0-9a-f]{0,7})\) +[0-9]+\.[0-9]+MHz(?: [+\-*A-Za-z0-9]+)*$");
        var h = MatchLine(horizontal, @"^h: width +(\d+) start +\d+ end +\d+ total +\d+ skew +\d+ clock +[\d.]+KHz$");
        var v = MatchLine(vertical, @"^v: height +(\d+) start +\d+ end +\d+ total +\d+ clock +([\d.]+)Hz$");
        if (!decimal.TryParse(v.Groups[2].Value, NumberStyles.AllowDecimalPoint, CultureInfo.InvariantCulture,
                out var hz) || hz <= 0) throw Invalid();
        // The printed Hz value is rounded. Select by server mode XID and pin all
        // reported timing fields, never let --rate pick the nearest mode.
        return new(mode.Groups[1].Value, Number(h.Groups[1].Value), Number(v.Groups[1].Value), hz,
            line.Replace(" *current", "", StringComparison.Ordinal) + "\n" + horizontal + "\n" + vertical);
    }
}
