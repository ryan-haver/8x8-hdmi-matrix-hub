# Matrix Hub correctness review, 28 December 2026

The review started from 955148b3. Two independent Codex readers checked the
reported failure paths against that revision before remediation. They agreed
on the 21 findings below. Both rejected a separate theory that buffered push
dispatch currently yields between the ownership check and the read.

The review used source inspection, automated checks and simulated devices.
This is a record of the scenarios covered. It does not certify the absence
of other bugs or establish physical device behavior.

| ID | Failure | Regression expectation |
| --- | --- | --- |
| T1 | Concurrent commands could let the push listener steal a reply | A queued or cancelled sender cannot undo the lock holder's read ownership |
| T2 | An incomplete exchange could leave a late reply for the next command | Retire the affected stream on deadline or cancellation after write, without resending |
| T3 | Exponential delay overflowed during a long outage | Delay stays capped with jitter beyond 1,024 attempts |
| T4 | A pending or queued connect could undo shutdown | Discard stale streams and still allow a subsequent deliberate connection |
| P1 | A rejected route could enable or unmute an earlier source | Suppress unsafe follow-up actions, preserve mute, disable and explicit overrides |
| H1 | Interrupts during restoration were lost | Finish cleanup and record evidence, then stop without running another test |
| H2 | The last read could contradict a successful restore | Count mismatches and missing reads as restoration failures |
| M1 | Connection changes could move a physical matrix outside its output block | Keep the same hardware bound while allowing endpoint maintenance |
| M2 | An incomplete journal record could hang sharing and shutdown | Stop following a run when execution ends, retain the recovery hold and never replay the send |
| M3 | An old preview could authorize different upstream dependencies | Include upstream outputs in the preview digest and preserve accepted receipts |
| M4 | A failed journal write could leave a hidden output block | Show the block immediately and withhold release until journal recovery |
| M5 | A scene referencing itself could prevent its own deletion | Check other scenes and triggers when deleting |
| D1 | A missed Windows poll lost the requester's Stop target | Retain the ID for explicit Stop until a fresh update reconciles it |
| D2 | A sender could stay on while its desktop was unavailable | Stop locally before the next poll and during a stalled exchange |
| D3 | Expired desktop replies could hide Stop | Validate the deadline before replacing the last known session |
| D4 | A late macOS bench frame could renew an expired preview | Enforce the deadline at presentation and completion |
| W1 | A kiosk name collision could overwrite an existing profile | Generate distinct IDs for new profiles |
| W2 | A failed macro lookup could erase assignments on rename | Omit unavailable fields and ignore late editor replies |
| W3 | A delayed creation could overwrite a different kiosk slot | Preserve the originating slot and respect newer choices |
| W4 | Manage Profiles could close without opening Edit | Open the selected profile through the registered editor |
| W5 | The macro editor offered unsupported CEC commands and targets | Offer valid combinations and recheck them on changes and save |

## Operator notes

Refresh previously unused previews after upgrading. If a device reports
`recovery_required`, check journal storage, restart the hub and inspect
the resulting blocks. An operator must verify the physical state before
manual release. A Telnet command that lost its reply may have taken effect.

The Windows tests use synthetic local services. The macOS frame deadline
check runs without capture. Physical HDMI isolation, signal quality, native
window capture, recovery on real hardware and release acceptance remain
separate checks.
