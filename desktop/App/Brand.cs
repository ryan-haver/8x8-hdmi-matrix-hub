using Avalonia.Controls;
using Avalonia.Media.Imaging;
using SkiaSharp;

namespace MatrixHub.Client;

internal enum Indicator { Idle, Connected, Pending, Live, Warning }

internal static class Brand
{
    // The same embedded multi-size artwork is used by both Windows shells.
    private static MemoryStream Artwork(int size)
    {
        using var source = typeof(Brand).Assembly.GetManifestResourceStream("MatrixHub.ico")!;
        using var reader = new BinaryReader(source);
        reader.ReadUInt32();
        int count = reader.ReadUInt16();
        for (int i = 0; i < count; i++)
        {
            source.Position = 6 + 16 * i;
            if (reader.ReadByte() != size) continue;
            source.Position += 7;
            int length = reader.ReadInt32();
            source.Position = reader.ReadInt32();
            return new MemoryStream(reader.ReadBytes(length), writable: false);
        }
        throw new InvalidDataException("Missing embedded icon.");
    }

    internal static Bitmap Logo()
    {
        using var stream = Artwork(128);
        return new Bitmap(stream);
    }

    internal static WindowIcon Icon(Indicator state)
    {
        using var source = Artwork(64);
        using var bitmap = SKBitmap.Decode(source);
        using var canvas = new SKCanvas(bitmap);
        using var paint = new SKPaint { IsAntialias = true, Color = SKColor.Parse("#081721") };
        canvas.DrawCircle(48, 48, 16, paint);
        paint.Color = SKColor.Parse(state switch
        {
            Indicator.Connected => "#50D9ED",
            Indicator.Pending => "#FFD493",
            Indicator.Live => "#72E2B9",
            Indicator.Warning => "#FF817D",
            _ => "#95A8BD"
        });
        if (state == Indicator.Live) canvas.DrawRoundRect(37, 37, 22, 22, 3, 3, paint);
        else canvas.DrawCircle(48, 48, 12, paint);
        using var image = SKImage.FromBitmap(bitmap);
        using var bytes = image.Encode(SKEncodedImageFormat.Png, 100);
        using var stream = bytes.AsStream();
        return new WindowIcon(stream);
    }
}
