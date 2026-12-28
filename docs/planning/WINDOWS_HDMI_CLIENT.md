# Windows HDMI client and shared scene participation

Design input, 2026-12-27. Base `82d50efcae7608a7668c4290a2b7f07423f17870`.
This document describes the proposed behavior. It is not evidence that a
PC, capture device, or physical matrix has passed these checks.

The [cross-platform desktop plan](CROSS_PLATFORM_DESKTOP.md) carries these
operator and safety requirements into the shared app. The Windows preview
remains the reference during that migration.

## Operator experience

1. Install the per-user tray app on Windows 10 or 11. Choose whether it
   opens at sign-in. Before pairing, it cannot change a display.
2. In **Computers** on the hub, an administrator creates a short-lived,
   single-use invitation for a named computer. Bind it to one source output
   in the installation and grant explicit scene IDs. The local operator
   verifies the controller and selects the physical HDMI connector once.
   Show the cable path and require confirmation. Never guess from a computer
   name, IP, monitor ordinal or matching display name.
3. Show a local list of authorized scenes with one of three roles for this
   computer. **Send** needs a selected source, **Control only** leaves HDMI
   alone, and **Invited** lets the user inspect the request before joining.
   Describe every destination and distinguish a recording input from a display.
   Screen contents, process lists and window titles stay on the PC.
4. Choose a secondary display, mirror a chosen monitor, or share a single
   window. Show the actual mode, audio choice, recipients and approval scope
   before starting. Record preapproval locally only by explicit choice.
5. Another authorized controller may request the scene. A matching preapproval
   starts the feed automatically. Otherwise show who asked, what will be
   shared, and where it will go. A user can invite another paired computer
   to the same run. The invitation cannot add scene rights or bypass a deny.
6. Keep a local live indicator and a one-action Stop in the tray and on a
   configurable hotkey. Stop must work without the network. An unavailable
   display, uncertain result or stale report must never appear as verified off.

## Display and media design

Use a per-user interactive process. A service running outside the console
session cannot reliably configure the user's displays. Target Windows 10
with the required capture APIs and Windows 11. Check support at runtime.

| Source | How pixels reach the connector | Limits to report |
| --- | --- | --- |
| Dedicated HDMI desktop | Enable only the chosen extended path. Let an application render its own fullscreen or projector output there. | Everything on that display may be visible. This mode has no client capture or compression. |
| Mirror | Configure a Windows clone of the chosen source onto the paired connector. | The driver may need a common mode. Validate before applying and refuse silent changes to local displays. |
| One window | Capture the chosen window with Windows Graphics Capture and present GPU textures via Direct3D 11 and a flip-model swap chain on the HDMI target. | The window cadence, compositor, scaling and color processing can differ from the HDMI timing. Capture restrictions apply. Never substitute desktop capture. |

The hub carries control messages only. Local HDMI needs no video codec,
network video stream or CPU frame readback. Prefer the adapter that drives
the connector. Measure cross-adapter transfer on hybrid systems and expose
the result. Do not force a discrete GPU when the integrated GPU owns the
connector. Use native application output when available. Never claim bit
identity for a captured window. Preserve aspect ratio, clear unused pixels
to black and use the current content size after a resize.

Do not impose an application resolution or refresh ceiling. Query active and
available paths, validate the resulting configuration without applying it,
then compare actual timing, monitor identity, HDR/color state and the rest
of the desktop with the approved state. Report refresh as a rational number.
A 120 Hz link cannot create 120 unique frames from a 60 fps source. Refuse
a required mode that cannot be verified. Do not silently change EDID, HDCP,
scaling, HDR, VRR or audio routing. Test passthrough and window modes separately.

Proposed audio defaults are silent for a window and unchanged local playback
for other modes. Require a separate explicit choice for HDMI audio. Never
fall back from requested per-app audio to system audio. A video-only mode
must establish that the output cannot leak unrelated audio or refuse to start.
Check audio endpoints again after hotplug and recovery.

## Control and consent

- Maintain an opt-in client registry separate from legacy operator privileges.
  Require authenticated administration and protected transport for pairing.
  Never send a matrix login, admin PIN or general operator key to a PC.
  Pair once, protect the local credential with the OS, store only a verifier
  on the controller, and support revocation, expiration and rate limits.
  A missing, revoked or unknown client never becomes the operator.
- Bind identity to the installation, client, source port, connector and
  interactive user. Invalidate approvals after replacement, re-pairing,
  rewiring or an ambiguous monitor match. A capture card is a distinct sink.
- Filter on the **server** before returning the catalog. A scene must be
  explicitly shared and all affected matrices allowed. Recheck on preview,
  invitation, accept, run and before each send. Isolate participant reads
  from operator setup, other runs and other client credentials. The existing
  general scene list and device grants alone cannot enforce this boundary.
- A local approval binds requester, installation, scene and dependency
  revisions, participant roles, source selection, audio, route destinations,
  capture flags and policy. Use explicit expiry and local revocation. A
  changed destination or replacement window requires fresh consent. No
  matching by window title alone. Local Stop cancels pending requests and
  blocks automatic retries until the user re-arms sharing.
- Derive recipients from the planned signal path through every matrix,
  including existing fan-out, direct routes, intermediate states and any
  unchanged outputs. Refuse unprovable paths. Preserve the existing absolute
  ban on protected sources reaching capture inputs. A preapproval cannot
  relax protection rules. Do not route private wiring into code or fixtures.
- Invitations name a run, initiating identity, allowed participant and expiry.
  A joining PC chooses its own source. Decline, timeout or loss of a required
  sender cancels preparation for the whole group. Do not commandeer a busy
  source, replace an ongoing session, or start an unrelated PC.

## Start, stop and recovery

| State | Required evidence and action |
| --- | --- |
| Unpaired | No authority and no display change. |
| Idle | A commissioned PC has a verified disabled target or displays an explicit warning. |
| Requested | Authenticate, preview and collect all required approvals. No enabling action yet. |
| Preparing | Reserve all affected sources and outputs. Verify isolation of every downstream route before enabling HDMI. Prepare the selected content and verify target, timing and audio behind that isolation. |
| Ready | All participants are ready for the same plan. Re-read routes, validate approvals, then execute the exact authorized scene and verify final readback. |
| Live | Renew short leases on both sides. Distinguish source-ready from confirmed routing and actual signal detection. |
| Stopping | Suppress content locally, disable the target, verify, isolate downstream routes and release reservations. Preserve unrelated changes. |
| Uncertain | Show a persistent warning. Fence unknown writes, suppress further starts, require reconciliation. Never repeat an unconfirmed switch. |

A fullscreen topmost window on a normal extended desktop can expose wallpaper
or another window if the presenter dies. It is insufficient as a privacy
boundary. Qualify a dedicated presentation surface without the Windows shell
or an independently verified hardware guard before enabling sensitive window
sharing. Check isolation during startup, crash, task switching and shutdown.
The single-matrix driver has `set_output_enable`, but the shared BK-808
transport currently sends only routes. Do not call the single-matrix writer
behind the scene gate. Any added blanking operation needs planning, readback,
a durable attempt, binding checks and fencing just like routing. Verify whether
blanking suppresses audio and video on the actual device before relying on it.

Handle disconnect, expiry, lock, switch user, suspend, wake, display changes,
device removal, graphics reset, protected content, lost frames and window
closure. On failure suppress output, revoke readiness and require a fresh
start. A reboot cannot resume a live grant. Preserve enough local recovery
state to detach the designated target without restoring stale layouts.
Boot firmware and pre-login video remain outside the tray app's control.

## Delivery order and acceptance

| Step | Deliverable | Evidence before moving on |
| --- | --- | --- |
| W1 | Executable source, consent and group state model with a simulated desktop and matrix | Prove no enable before all required parties and isolation, no escalation on invite, no stale approvals, no double starts and offline Stop. |
| W2 | Persistent hub pairing, filtered catalog, role preview, invitations and authenticated participant events | Test concurrent redemption, wrong installation, revocation, changed scenes, run visibility, malformed messages, expiry, restart and redaction. |
| W3 | Scene coordination and route isolation through the existing runner and journal | Exercise multiple matrix hops, persistent fan-out, concurrent operators, cancellation, lost acknowledgements, emergency stop and crash recovery with simulators. |
| W4 | Windows tray, pairing, source picker, status, approvals, invitations and recovery | Build on Windows with fake adapters. Exercise keyboard-only controls, disconnected state, stale replies and sign-in opt-in. Disable display writes by default until local commissioning. |
| W5 | Native extend and mirror adapters, window presenter and explicit audio policy | Validate paths before mutation, keep the last local screen, preserve topology, test selected content, colors, format refusal and loss of source. No fallback to a broader feed. |
| W6 | Hub Computers page, controller requests, access management and shared scene participant editor | Playwright with two paired simulated PCs. Verify grant changes, invitation decline, readiness, live indicators and stop. |
| W7 | Packaging, upgrade, removal, runbook, validation inventory and CI | Reproducible build and smoke tests on clean Windows 10/11. Uninstall removes startup registration and local credentials after confirmed stop. Document revocation and rollback. |
| W8 | Owner-assisted physical acceptance | Check simulator evidence first. Obtain separate authority for display and routing writes. Check each supported PC/GPU, cable, matrix and sink with safe test content. |

The lead owns the integration branch, contracts, registry changes and
release records. Work serially in the existing checkout. Require a fresh
independent background review of the staged tree before every commit.
For REST changes update the route tests and validation registry, generate the
ledger separately and retain full coverage. Run the existing pre-commit hook
and verify CI at the reviewed SHA. Preserve the current draft PR base.

For W8 use nonprivate test patterns and an independent observer. Test direct
and cloned displays at supported timings including 1080p60, 4K60, 4K120 and
8K60 where available. Record negotiated format, input and output frame cadence,
latency, dropped frames, HDR, VRR, audio and observed sink behavior separately.
Run window-only tests with a conspicuous unrelated background and unrelated
audio. Record the receiver through transitions and failures. Any unrelated
frame or audio is a blocker for that mode. Do not advertise an unverified mode.
Keep the existing 72-hour soak, field week, visual approval, merge and release
decisions separate.

Rollback stops all sharing, verifies disconnection, revokes client access,
disables the client feature and removes optional sign-in registration. Preserve
journals, fences and ownership records. Back up before schema changes and follow
the [existing upgrade rules](MULTI_MATRIX_UPGRADE.md). Never restore stale grants.

## Technical references

- Microsoft [display configuration](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-setdisplayconfig) and [target identity](https://learn.microsoft.com/en-us/windows/win32/api/wingdi/ns-wingdi-displayconfig_target_device_name).
- Microsoft [window capture](https://learn.microsoft.com/en-us/windows/apps/develop/media-authoring-processing/screen-capture), [flip model](https://learn.microsoft.com/en-us/windows/win32/direct3ddxgi/for-best-performance--use-dxgi-flip-model) and [specialized displays](https://learn.microsoft.com/en-us/windows-hardware/drivers/display/specialized-monitors).
- OREI [BK-808 capabilities and link requirements](https://support.orei.com/hc/en-us/articles/41705371803415-BK-808-Overview-and-Use-Cases).
