# Matrix Hub Desktop delivery plan

**In development · 28 December 2026** · [Project roadmap](../../ROADMAP.md#5-what-comes-next)

An operator should be able to move between Windows, macOS and Linux, pick
an authorized scene, see this computer's role and start or stop sharing
with the same controls. Maintain one codebase, one version and one release
workflow. Produce a native package for each supported OS and architecture.
Keep the existing controller and physical HDMI paths. Video stays on the
sender and leaves through HDMI.

## Current baseline and scope

At `0f7c7c87` the [Windows preview](../../desktop/windows/README.md) targets
Windows 10/11 and uses .NET 10, Windows Forms, native display configuration
and a Direct3D presenter. [CI](https://github.com/ryan-haver/8x8-hdmi-matrix-hub/actions/runs/52366615237)
exercises the compiled client against a loopback controller and simulated
matrices. Display, audio and capture devices are simulated in those checks.
That baseline predates the shared desktop app. The Linux controller
deployment is independent of Linux desktop support.

Use the [Windows design](WINDOWS_HDMI_CLIENT.md) for consent and recovery
semantics and the [acceptance checklist](../validation/HDMI_ACCEPTANCE.md)
for the current candidate. Keep the Windows client buildable until the
replacement passes parity checks. Continue Windows bench qualification
independently. This plan grants no permission for live display or matrix
changes, publication, merge or release.

## Delivery sequence

See the [desktop preview and test procedure](../../desktop/README.md).
The following table separates software delivered in this branch from
evidence still needed before closing a milestone. Keep incomplete
qualification items open until the actual build and signal path are recorded.

| Milestone | Implemented for evaluation | Remaining evidence |
| --- | --- | --- |
| D1 | [Core](../../desktop/Core/), Windows project reference, portable contract and lost-reply tests | Native sender shell parity and migration rehearsal |
| D2 | Expiring capabilities, source-free control enrollment, catalog filtering and recovery holds | Physical connector continuity, isolation and verified rollback |
| D3 | Avalonia control station, brand and tray states, secure local account, optional login, packaged Windows sender | Native focus, scaling, tray and keyring tests, consent parity and approved cutover |
| D4 | Core Graphics diagnostics, Keychain adapter and standalone single-window Metal experiment | Apple Silicon and Intel tests, supported output disable and verified restore |
| D5 | X11 and portal diagnostics, Secret Service, XRandR fixture adapter and PipeWire preview experiment | GNOME and KDE sessions, Wayland output control and fail-safe recovery |
| D6 | [Dashboard loopbacks](../../tests/sim/test_sim_portable_ui.py) against three simulated switches and separate Windows senders | Physical mixed-platform trials and signal measurements |
| D7 | Native package matrix, dependency inventory, archive extraction and checksum verification | Clean installs, upgrades, rollback, signing and distribution decisions |

The shared shell is provisional. It reuses the control protocol and
delegates sending to the existing Windows app. Its control identity cannot
take over an existing sender, sign in to a sender automatically or unlock
an unqualified connector. The native capture experiments are standalone
bench programs. No non-Windows sender is enabled by this work.

### D1 Extract the shared core

- [ ] **First change**. Capture the existing pairing, catalog, invitation,
  lease, readiness and Stop behavior in contract tests. Extract the HTTP
  client and portable records from [Account.cs](../../desktop/windows/Client/Account.cs)
  into the `desktop/Core` library targeting plain `net10.0`.
  Leave Windows account protection and connector handles in the adapter.
  Compare the existing Windows flow and the extracted core against the
  same controller responses, including expiry, denial and a lost reply.
- [ ] Move the session rules from `SessionActions` and `SessionFlow` behind
  UI-independent commands. Separate time, local consent, credential storage,
  display discovery and restore, audio verification, window presentation,
  interactive session events, tray, notifications, hotkeys and sign-in launch.
  Keep display and graphics work on the threads required by each OS.
- [ ] Have the current Windows app consume the library first. Require the
  core to compile and run tests on all three OS families without Windows
  desktop references. Keep the original Windows checks and all 13 loopback
  cases passing. Check that no second sender can control the same account
  and connector during migration.

### D2 Prove platform capabilities and compatibility

Start small native experiments alongside D1. Before replacing the UI,
demonstrate the riskiest operations on each candidate desktop. Record
whether each operation is supported, needs a local prompt, is unavailable
or remains unverified.

- [ ] Identify the commissioned physical connector across reboot, unplug,
  docking and identical displays. Prove disable, readback, enable and
  rollback without losing the primary or last local display. Treat a black
  frame, a sleeping screen and a disabled HDMI output as different states.
- [ ] Prototype one-window selection, capture, GPU presentation and loss of
  permission. Check whether local Stop remains available without a network,
  tray or global shortcut. Test lock, sleep, user switching and process loss.
- [ ] Define a versioned capability report for the existing Computers
  protocol. Include available modes, verified output control, audio policy,
  permission requirements and the current session's availability. Send no
  window titles, process lists, credentials or captured pixels. Invalidate
  the report on changes to displays, login session or permissions.
- [ ] Separate a computer that controls a particular scene from a computer
  that can never send. Legacy [pairing](../../src/hub/runtime/computers.py)
  requires a wired source. Add an explicit control-only enrollment with
  scoped grants and no output reservation. Test that it cannot advertise
  readiness, be recruited as a sender or gain send rights on upgrade.
  Require local commissioning and administrator approval to add a source.
  Hide this enrollment on older hubs rather than inventing a cable.
- [ ] Use capabilities to filter choices and explain unavailable modes.
  A report grants no rights. The hub must check grants, role, private paths
  and route isolation. The sender must recheck local evidence before enabling
  and before reporting ready. Reject stale or incompatible requests before
  a display change. Test old and new hub/client pairs. Keep the existing
  Windows contract where safe and require an upgrade for new unsupported
  operations. Never infer a capability from an OS name.
- [ ] For protocol changes, update the API contract, route inventory and
  validation registry. Regenerate the ledger and retain full route coverage.

**Decision point.** If the app cannot prove control of a dedicated output,
offer control-only operation with a reason. Do not commission it as a sender.
If only one source mode fails qualification, withhold that mode. Never
replace a rejected window with a desktop or an unavailable sender with
another computer.

### D3 Deliver one UI and prove Windows parity

Depends on D1 and the D2 capability contract. Evaluate
[Avalonia](https://docs.avaloniaui.net/docs/supported-platforms) with .NET 10
as the preferred shared UI. Before replacing the sender shell, prove native picker
integration, independent GPU presentation, keyboard navigation, scaling,
accessibility, background lifecycle and packaging on each OS. Record the
decision and any gaps. Keep video frames out of the shared UI render loop.

- [ ] Match the controller's styling, icon and terminology. Show controller
  contact, local HDMI state, and confirmed scene status separately. Include
  the computer's Send, Control only or Invited role, requester, recipients,
  capture destinations, invitation countdown, source and audio policy.
- [ ] Provide a tray or menu-bar indicator, quick Stop, visible warnings and
  opt-in sign-in launch. Where the desktop lacks a tray or global shortcut,
  keep a reachable control window. Refuse background sharing if there is no
  reliable local Stop. Closing the main window must not silently change a feed.
- [ ] Preserve local Windows pairing via the existing account store. Verify
  identity and connector before reuse. Never copy credentials or approvals
  between computers. Require fresh local confirmation after incompatible
  changes. Test upgrade, interrupted migration, revocation and rollback.
- [ ] Compare the same scenarios on Windows Forms and the new UI. Require
  matching permissions, route readback, session outcomes, failure handling
  and offline Stop. Obtain visual approval before replacing references.
  Retire the old shell only after an approved cutover with a tested rollback.

### D4 Add macOS support

After D2 and the shared shell, deliver control-only pairing and scene
requests first. Then qualify each sending mode separately.

- [ ] Start with Apple Silicon. Evaluate Core Graphics for display identity,
  exact modes and mirroring. Prove that the chosen output can be disabled
  and verified using supported APIs before offering sender operation.
- [ ] Evaluate [ScreenCaptureKit](https://developer.apple.com/documentation/screencapturekit/capturing-screen-content-in-macos?language=objc)
  with Metal for window-only output, Keychain for credentials and a menu-bar
  app for status. Exercise first-use permission prompts, revocation, app
  closure, sleep, display changes and sign-in behavior. Keep Intel support
  conditional on a tested OS, runtime and build runner.

### D5 Add Linux support

Use D4's acceptance cases. The Linux experiments can proceed independently
of macOS once D1–D3 supply the shared interfaces.

- [ ] Start with Ubuntu GNOME and KDE Plasma on x64. Record separate results
  for Wayland and X11. Evaluate each compositor's output controls and XRandR
  on X11 for persistent identity, exact modes, mirroring and verified disable.
- [ ] Evaluate the [ScreenCast portal](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.ScreenCast.html)
  and PipeWire for source selection and window capture, with local GPU
  rendering through Vulkan or OpenGL. Verify that the selection really
  identifies a single window. Respect every local permission prompt.
- [ ] Test Secret Service availability and locked keyrings, user-session
  startup, tray support and keyboard access. No plaintext credential fallback.
  Test ARM64 separately before listing it as supported.

### D6 Verify mixed-platform scenes and signal quality

Start automated tests with D1. Add each platform to the same suite as its
adapter lands. Run native UI tests on the target OS and simulator tests
against the real controller and three emulated BK-808s. Keep fake display,
capture and account providers confined to test executables.

| Scenario | Required result |
| --- | --- |
| A Windows operator invites a Mac and Linux PC | Each sees its own authorized role and destinations. Each sender selects its own source. No HDMI enable before all required approvals and verified isolation. No final route until every required sender is ready for that plan. |
| Preapproved repeat or changed plan | Preserve the existing opt-in 24-hour approval for extend or mirror only. Recheck the requester, installation, scene and setup revisions, source, timing, recipients and audio. Any change requires renewed consent. Always pick and approve a window locally for each run. |
| Decline, timeout, revoked grant, duplicate request or busy sender | No takeover, late enable or duplicate route. Cancel incomplete group preparation and verify cleanup. An invitation cannot expand permissions. |
| Controller loss, lock, hotplug, stalled frame, crash or reboot | Exercise local Stop and lease expiry. Revoke readiness, suppress output and verify disconnection. Keep unresolved holds visible through restart. Never acknowledge an unverified Stop or automatically resume sharing. |
| Older client or partially supported desktop | Explain the unavailable operation before starting. A control-only client can request authorized scenes without changing its displays. |

For hardware qualification, follow the owner-assisted Windows W8 procedure
on **each** target combination. Use nonprivate patterns and an independent
receiver observer. Record OS, desktop session, GPU and driver, connector,
EDID, matrix firmware, sink and package hash. For every tested mode record
requested and negotiated resolution and refresh, actual frame cadence,
end-to-end latency, dropped frames, GPU load, color, HDR, VRR, audio and
HDCP behavior. Include 1080p60, 4K60, 4K120 and 8K60 where the full path
supports them. Record unsupported and untested combinations explicitly.

- **Extend and mirror** use native display output without application
  encoding. Preserve the approved layout and timing. Refuse silent changes
  to resolution, refresh, scaling or color. Do not impose a software cap.
- **Window** uses local capture and GPU presentation. Measure integrated,
  discrete and cross-GPU paths against native output. Check source cadence
  separately from the HDMI link. Do not promise bit identity or native
  performance without measurements. Refuse protected or unavailable content.
- **Isolation** requires verified silence for window sharing and explicit
  consent for system audio in other modes. Test with unrelated audio and a
  conspicuous background during startup, failure and shutdown. Any unrelated
  frame or audio blocks qualification. Require a separately verified guard
  that survives presenter failure before handling sensitive content.

### D7 Package, release and recover

- [ ] From one versioned commit, automate builds in CI for each target.
  Proposed artifacts are Windows x64 and ARM64 EXE or MSI, macOS Apple
  Silicon and Intel DMG, and Linux x64 and ARM64 AppImage and DEB. Publish
  only the combinations that pass D6. A build alone proves packaging only.
- [ ] Test install, upgrade, opt-in startup, revocation, removal and rollback
  on clean systems. Verify artifact hashes, dependency and license records,
  signing and macOS notarization before distribution. Keep unsigned test
  packages clearly marked. Confirm minimum OS versions and runner availability.
- [ ] Publish a support table by OS, architecture, desktop, mode and tested
  signal path. Attach simulator logs, hardware observations and package hashes
  to the tested revision. Keep independent review, visual approval, the
  72-hour soak, field week, merge and release decisions separate.
- [ ] On rollback, stop sharing, verify the connector and downstream paths,
  retain unresolved holds and disable automatic launch. Revoke incompatible
  pairings before returning to the last verified build. Preserve journals
  and configuration backups using the [upgrade guide](MULTI_MATRIX_UPGRADE.md).
