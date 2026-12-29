using MatrixHub.Display;
using Reading = MatrixHub.Display.AudioGuard.Reading;

internal static class AudioChecks
{
    public static void Run()
    {
        var speaker = new Reading(1, null, false, 0);
        var muted = new Reading(9, null, true, 2);
        AudioGuard.Check([]); // no active renders
        AudioGuard.Check([speaker, new(3, null, false, 0), muted]);
        Reject([speaker, muted with { Muted = false }]);
        Reject([muted, muted with { Hardware = 1 }]); // hardware volume only
        Reject([speaker with { Jack = new("D1B9CC2A-F519-417F-91C9-55FA65481001") }]);
        Reject([speaker with { Jack = new("E47E4031-3EA6-418D-8F9B-B73843CCBA97") }]);
        Reject([new(7, null, true, 2)]); // unknown passthrough
        Reject([new(10, null, true, 2)]);
        Reject(Interrupted());
        Console.WriteLine("Offline audio checks passed (9 cases).");
    }

    private static IEnumerable<Reading> Interrupted()
    {
        yield return new(1, null, false, 0);
        throw new IOException("render inventory interrupted");
    }

    private static void Reject(IEnumerable<Reading> endpoints)
    {
        try { AudioGuard.Check(endpoints); }
        catch (InvalidOperationException) { return; }
        throw new Exception("An uncertain audio path was accepted.");
    }
}
