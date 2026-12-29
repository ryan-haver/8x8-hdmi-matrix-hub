# HDMI Hub acceptance checklist

Use this sequence for the shared controller and Windows sender. A passing
simulator or offline Windows build does not qualify a real display path.
Keep each result tied to the tested commit and package hash. Stop at the
first failed or unverified prerequisite. The checklist grants no permission
to touch equipment, merge, publish or release.

## 1. Offline candidate

- [ ] Record the exact draft PR head and confirm an unchanged checkout.
      Require independent review, a passing full hook, all registered routes
      covered and successful CI on that head. Record skips separately.
- [ ] From the repo root on Windows, use the developer environment with the
      .NET 10 SDK and the Python development dependencies. Use only local
      simulator endpoints. Build and run the contract test below.
- [ ] Verify installation files against the new archive. Discard older
      client builds from the test plan. Old clients lack the sender readiness
      confirmation and scene revision fields.
- [ ] Review the [Windows guide](../../desktop/windows/README.md) and
      [controller recovery procedure](../FIRST_SHARED_SCENE.md).
      Assign an observer and agree how to interrupt the HDMI path physically.

```powershell
.\desktop\windows\Build.ps1
$env:CHECK_WINDOWS_CLIENT = '1'
try {
    .\.venv\Scripts\python.exe -B -m pytest -q tests/sim/test_sim_computers.py tests/validation/test_preset_slots.py
    if ($LASTEXITCODE) { throw 'Offline rehearsal failed' }
} finally {
    Remove-Item Env:CHECK_WINDOWS_CLIENT -ErrorAction SilentlyContinue
}
```

The Windows checks executable exchanges a synthetic code over loopback with
the real REST handlers and simulated matrices. It asserts the grant, role,
activation protocol, route readback, Stop and release. It does not launch the
tray or manipulate displays. The preset tests use a simulator even when the
runner exercises its hardware adapter. The read-only rehearsal checks the
wire history for reads only. The separate recall test changes simulator
state only. Never point the test fixtures at a live device.

## 2. First physical check, read-only

- [ ] The operator confirms the intended BK-808 is powered, its current
      address is verified on site and its intended receiver is connected.
      Do not use an address or credential copied from a historical runbook.
      Identify the unit independently of its IP address. Leave inputs 1–4
      physically isolated from recording paths. Do not change routing.
- [ ] Save a private installation backup. Check for competing controllers,
      automation or another test in progress. Use a clean shell and a
      dedicated private results folder outside Git. Keep the hardware
      credentials, routes, identity and logs local. Use the operator's own
      attestation and existing access. Never use simulator evidence as V4.
- [ ] With explicit authorization for this unit only, confirm HTTPS and
      Telnet reachability. If either is unavailable or the identity is
      uncertain, stop. Do not guess a different target or change settings.
- [ ] Run only the API scenario below. Supply the variables privately.
      The runner accepts the password through `MATRIX_PASSWORD`. Confirm
      the correct login is available before starting. No record flag, write
      permission, preset recall, save, reset or recovery actions are included.

```powershell
if (!$ConfirmedMatrixHost -or !$Operator -or !$PrivateResults -or !$env:MATRIX_PASSWORD) {
    throw 'Confirm target, attesting operator, private results and credentials first'
}
.\.venv\Scripts\python.exe -B -m tools.validate run --target hardware --client api `
    --matrix-host $ConfirmedMatrixHost --operator $Operator --out $PrivateResults `
    --strict --scenario preset_read.catalog_matches_device
if ($LASTEXITCODE -ne 0) { throw "Catalog acceptance failed or is incomplete" }
```

Pass only on a single successful catalog scenario with all eight independent
slot reads matching, including empty slots, unchanged device state and no
protocol warnings. On hardware, the runner reports `NoCommand` and
`NoProtocolWarnings` as `n/a` because it has no simulator wire history.
Inspect the available hub logs and compare before and after readback
manually. If either cannot be verified, stop. A saved fallback, incomplete
slot, unexpected receiver change, identity mismatch, skipped required
check or timeout is a stop. Preserve
private evidence and investigate before any additional device operation.

## 3. Isolated bench, separate authorization for writes

Use a test-pattern PC with no personal material and a sacrificial receiver.
Leave all production outputs and recording equipment disconnected. Never
send protected inputs to a capture device. Use physical observation for
every negative result. A stale image or loss of sync alone proves neither
isolation nor correct routing.

| Test | Required observations |
| --- | --- |
| Host installation | Clean Windows 10 build 19041+ and Windows 11, matching x64 desktop runtime, per-user install, update, startup opt-in, restart, disable startup and uninstall. No spontaneous sharing. |
| Controller | Dedicated exclusive hub, verified TLS and origin, two distinct PCs, correct physical bindings, all selectors documented, no independent audio extraction, standby source selected. Confirm legacy controls cannot operate the same matrix. |
| Idle and Stop | Pair a secondary connector. Confirm the primary stays usable, remote receivers see no PC, and local Stop works without the network. Verify emergency shortcut or tray fallback, pause across sign-in, and hotplug detection. |
| Signal | Sweep each supported PC, adapter, cable and receiver. Try 1080p60, 4K60, 4K120 and 8K60 only on capable paths. Measure exact timing, color, bit depth, HDR, VRR, audio, latency and frame drops. Mark unverified combinations individually. |
| Consent | Test requester-only control, decline, valid 24-hour preapproval, expired approval, revoked access, changed wiring and scene, changed local display and stale responses. No switch until every sender is ready. |
| Content | Test extended desktop, mirror and one chosen window. Use a conspicuous unrelated test background and unrelated test audio. Avoid sensitive content. An independent guard must survive app failure. Check resize, minimization, overlays, lock, suspend, window closure and presenter termination. |
| Isolation | Test unintended fan-out, a newly enabled audio extractor, missing output, stale observation, protected sink and wrong device binding with simulators first. Each case must block activation or stop the session. Never create unsafe live paths to demonstrate a failure. |
| Changes during a wait | Simulator only. Move an upstream selector to a private source during a pause. The following capture switch must be refused with no send. Repeat with unchanged selectors and confirm the intended test route. |
| Recovery | Test lost network, stopped client, hub restart, unknown delivery and early off acknowledgment. Require physical disconnection before recovery clearance. Inspect the held participants, fences and readback. Never replay an uncertain send. |

Abort on any unintended frame or audio, local layout change, unverified
detach, unsupported fallback or unexplained switch. Physically isolate
the source first. Preserve the hold and collect diagnostics privately.
Restore only from the approved baseline after reconciling outstanding sends.

## Evidence and release

Record one result per case with timestamp, operator, witness, software SHA,
archive hash, test-only device aliases, Windows and driver versions, expected
and observed state, recovery result, and private evidence location. Use
pass, fail, blocked or untested. A skipped or unobservable case cannot pass.
Verify the 72-hour soak, field week and visual review separately. Keep
merge and release decisions separate from acceptance testing.
