# Multi-matrix handoff

Updated 2026-12-23 for the next person or agent. It describes `wp-runtime-completion` (draft PR #38) at the commit
that last changed this page. The code is that of `218fbc35` with fixes for the Remote, described below.

## Where it stands

The hub can control several HDMI matrices together. It is off by default; `MULTI_MATRIX_ENABLED=true`
turns it on (see [Configuration](../CONFIGURATION.md)). Both development waves are integrated:

| Part | Where |
| --- | --- |
| Setup: matrices, devices, cables, rules | `src/hub/domain/installation_document.py`, [setup in the API](../api/MULTI_MATRIX_API_V1.md#setup) |
| Registry and migration, built but not connected | `src/hub/persistence/multi_matrix_registry.py`, `multi_matrix_migration.py`, [registry](../api/MULTI_MATRIX_REGISTRY_V1.md) |
| Planner, executor, journal, gate, sessions, triggers | `src/hub/domain/scene_*.py`, `src/hub/persistence/scene_journal.py`, `src/hub/runtime/command_gate.py`, `src/hub/runtime/device_sessions.py`, [engine](../api/MULTI_MATRIX_SCENE_ENGINE_V1.md) |
| Service and HTTP API | `src/hub/runtime/multi_matrix.py`, `src/rest_api/multi_matrix.py`, [API](../api/MULTI_MATRIX_API_V1.md) |
| Browser pages: Setup, Scenes, Buttons and schedules | `web/js/multi-matrix/` |
| Remote 3, Home Assistant, Flic, MCP | [Remote](../UNFOLDED_CIRCLE.md), [Home Assistant](../HOME_ASSISTANT.md), [Flic](../FLIC_SETUP.md), [MCP](../clients/MCP.md) |
| Linux install, upgrade, going back | [guide](../production/LINUX_INSTALL.md), `tools/linux_install_check.py` |

## What was checked

- Independent Codex review at the exact commits: all parts clean at `3e149abe`; the stop fix on top of it clean at `218fbc35`.
- Full core suite passed with each commit. [CI 51024413471](https://github.com/ryan-haver/8x8-hdmi-matrix-hub/actions/runs/51024413471)
  passed at `218fbc35`, with the Docker deployment tests, the browser tests and the Home Assistant container.
- [CI 51276050551](https://github.com/ryan-haver/8x8-hdmi-matrix-hub/actions/runs/51276050551) at `44176a65` failed one
  Remote test: the hub told the Remote `CONNECTED` before it had read the shared scenes, so they were missing in its list.
  It now reads them first, for at most five seconds, and an older reading no longer undoes a disconnect.
  `tests/test_runtime_uc_client_r3.py` checks this. Look at the checks of the newest
  commit on PR #38 before you build on it.
- **Everything ran against simulated matrices. No real matrix has been used with this code.**

To repeat it, start from the repository root with the development tools installed:

```sh
python -m pytest tests/sim -k multi_matrix                # simulated matrices, with faults
python -m tools.multi_matrix_stress --seconds 60          # random crashes, faults and cancels
npx playwright test -c tests/e2e/multi-matrix/playwright.config.ts
python tools/multi_matrix_stack.py                        # a demo with simulated matrices
```

## Rules that must stay

- A command is sent at most once. If it is unknown whether it arrived, the output is blocked until a person clears it.
- A step begins only when it is its turn at the matrix, so that a stop waits for at most one send per matrix.
- The person who pressed is kept with the plan and checked again before each send.
- Missed schedules are shown and not run late. A trigger whose last run has not ended is refused;
  other scenes can run at the same time.
- One network connection per login. Confirm on a real matrix that it accepts this.

## On hold: needs the owner

1. The first test on a real matrix. It starts with the read-only scenario `preset_read.catalog_matches_device`.
   No standby, CEC, EDID, reboot or preset overwrite in the first test. The addresses, wiring and
   protected outputs are private and are not in this repository; ask the owner.
2. The merge to `main`. A push to `main` publishes the Docker tag `latest`. Recommended: test on the real matrix
   first, then point #38 at `main`, merge once, and close #36 and #37, which it contains.
3. Whether an AI assistant may change scenes when the hub has an admin PIN. It may not today.
4. The release gates of the [master plan](UNIFIED_MASTER_PLAN.md): physical tests, 72-hour run, field week, visual decisions.

## Next work, not started

- Connect the registry and the migration from the single-matrix files to the running hub.
- Keep the shared-scene entities of Home Assistant available while the single matrix is offline.
- `web/js/components/confirm-dialog.js`: Enter confirms although Cancel has the focus.
- Tests for a cancel at the exact moment a step gets its turn, and for journal errors with two runs on one matrix.
- The Companion and UHD/multiview adapters are outside the approved plan and need a new decision.
