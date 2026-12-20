# Changelog

All notable changes to the **8×8 HDMI Matrix Hub** are recorded here. The
format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and every entry is grouped under a phase that links to the worktrees and
PRs that produced it. Each release tag is paired with a snapshot of
[`docs/validation/LEDGER.md`](docs/validation/LEDGER.md) so the reader
sees what was proved, not only what was merged.

> **Spec for what counts as "done":** [`docs/validation/VALIDATION_PLAN.md`](docs/validation/VALIDATION_PLAN.md)
> (V0 claimed · V1 unit · V2 simulator · V3 real client · V4 hardware ·
> V5 field). A release tag is honest when its claims match the ledger at
> `git tag`'s commit; a feature below target is reported as such in the
> feature row, not hidden here.
>
> **Version alignment (DEP-06):** `src/hub/__init__.py::__version__` is canonical.
> Use `scripts/bump_version.py` to synchronize manifests and check the release tag.

## Unreleased — runtime completion (not a release)

- Compose the source and installed entry points through one shared runtime,
  matrix owner, REST/WebSocket state and action runner.
- Prepare persisted stores before manager construction; fail safely on corrupt,
  ambiguous or unsupported data rather than overwriting it with defaults.
- Keep per-output exclusions (`overrides`) sent when a scene is created with
  `POST /api/v2/scenes`. They were silently dropped, so the first run could
  switch an excluded output. An invalid map is now refused with `400`.
- Undo a scene deletion or exclusion change that could not be saved. It stayed
  in memory, so a later save could make it permanent. `DELETE` now reports the
  failed save instead of `404`.
- The scene editor keeps exclusion changes in the open draft until **Save**;
  **Cancel** discards them. Before, ticking one changed the hub at once. A new
  scene now offers exclusions before its first save, through the read-only
  `POST /api/v2/scenes/validate`.
- Refuse a scene override whose `profile_id` or `setting_key` is not text with
  `400` (was `500`), and an override map that names one output twice, such as
  `"1"` and `"01"` (one was silently dropped).
- Removing a profile from a scene removes its exclusions too, in the editor,
  with `DELETE /api/v2/scenes/{scene_id}/steps/{index}` and with a `PUT` that
  sends new `steps` without `overrides`. They used to stay and applied again if
  the profile was added back.
- Refuse a scene step whose `type` or `id` is not text, or whose `params` is
  not an object, with `400`. The public validate routes no longer return the
  text of internal errors.
- Save the description of a scene. The editor offered the field, but the hub
  dropped what was typed. `POST` and `PUT /api/v2/scenes` now keep
  `description`, and scenes report it.
- The scene and profile editors ask for the current passcode when a change
  needs it. Changing or removing a passcode there always failed before. A
  failed scene save now says why.
- A passcode typed in the profile editor is cleared when the editor closes,
  opens another profile or switches protection off. It used to carry over to the
  next profile opened.
- Closing the profile editor, or opening another profile, while a save or
  deletion is running no longer reports a false error or changes the other one.
- Deleting a protected profile or scene in the web UI asks for its passcode. It
  always failed before, without a message for a scene.
- A deletion refused by the hub shows the hub's reason instead of an HTTP code.
- Escape closes the scene editor, and a scene that cannot be loaded says why.
- The scene editor no longer offers a profile that is already in the scene. The
  hub refuses a scene that has one twice, so saving failed.
- Page shortcuts such as `n` and `?` do nothing while an editor is open. `n` used
  to replace an unsaved profile with an empty one.
- Tab stays inside an open scene, profile, CEC macro or CEC settings editor, and
  closing it returns the focus to the button that opened it.
- Closing the General settings clears typed PINs and the new API key shown there.
  Copy a new key before closing; it cannot be shown again.
- A scene name over 200 or description over 2000 characters, or a name that is
  not text, is refused with `400`.
- The debug panel masks passcodes, PINs, passwords, keys and tokens in the
  requests and answers it keeps. They used to stay readable in the page.
- The scene editor clears a typed passcode when it closes or protection is
  switched off, and keeps the cursor in place while it checks for conflicts.
- Run Remote 3 setup/reconfiguration through the shared runtime. Flic and
  Home Assistant discovery follow their startup flags and share the same hub
  client.
- Update operator guides for installed-entry requirements, integration flags,
  matrix address precedence, config/data paths and setup behavior.
- Fresh integrated campaign results, independent review, physical hardware,
  field and 72-hour soak evidence remain pending; see the
  [runtime validation index](docs/validation/RUNTIME_VALIDATION_INDEX.md).

### Fixed (audit remediation, unreviewed branch)

- `/api/auth/*` and `POST /api/settings/matrix-host` answer `400`, not `500`, to
  a body that is not a JSON object.
- PIN checks for one client address run one at a time, so parallel requests
  cannot pass the five-attempt lockout. Sessions, failure records, remembered
  devices (64) and API keys (64) have ceilings.
- CORS headers are present on `401`/`403`/`415`/`421`/`429` answers.
- Matrix host change: a new host or port needs the matrix password on the shared
  runtime too (was answered "updated" with nothing changed); configured hostnames
  are preserved and re-validated on every HTTP and Telnet connect/reconnect with
  HTTP redirects disabled and cloud metadata endpoints (`169.254.169.254`,
  `fd00:ec2::254`) blocked; a rolled-back change says so (`applied: false`).
  `/api/settings` reports `443` as the default matrix port.
- Note: `/ws` `get_status` admission wiring (`CR-01`) remains held out of this
  candidate pending separate provenance intake.
- Scene override and step routes report inherited PIN protection, answer `404`
  for an unknown scene (was `400`) and `400` for a malformed body (was `500`).
- Home Assistant: setup, Reconfigure and Options refuse an API key a locked hub
  does not accept (`invalid_auth`); the key is stored once, in the entry data.
- Web UI: `?`, `s` and `4` keyboard shortcuts; `clearOverride` sends its body;
  Power Cycle no longer reports a command that was not sent.

This section records unreleased work only. It does not change the canonical
version or assert that the release gates have passed.

---

## [1.0.0rc1] — Release candidate — Phases 6–7 — pending tag

- Consolidate packaging in `pyproject.toml`, synchronize release versions, and
  lock runtime/development dependencies with hashes.
- Harden Docker contexts and CI publication gates; check repository binaries,
  capture files and oversized non-LFS objects; configure Dependabot.
- Serve `/api/openapi.json` and `/api/docs`; document all 177 routes and the
  configuration variables with runtime/framework limitations.
- Replace unattributed device SVGs with reproducible original artwork; bundle
  runtime dependency license texts in distributions and images.
- Refresh operator/developer guides, architecture, roadmap and protocol reference;
  retain compatibility links to archived design and vendor documents.
- Hardware validation, the 72-hour soak and runtime framework consolidation remain
  pending. See [the validation report](docs/validation/VALIDATION_REPORT.md).

---

## [0.5.0] — Focused UI — Phase 5 (WP-E2) — *pending tag*

> **Runtime status:** all six WP-E2 child worktrees merged into
> `wp-e2-ui-simplification` and forwarded into
> `wp-g1-g2-release-and-docs` (this branch's base, `41094f4`).
>
> **Tag:** PR #36 is awaiting its final CI check before the `v0.5.0` tag.
> The Phase 6/7 RC synchronizes the previously separate package manifests.
>
> **Runtime wiring reality (don't be misled by the framework):** the
> Focused UI is the shipped web UI. OpenAPI serving is added in the
> Phase 6/7 candidate above. The
> following are still **library code in `src/hub/`** with unit-test
> coverage (`tests/test_hub_*`); they are **not** what `run.py` or
> `src/driver.py` instantiate:
>
> - `MatrixService`, `ActionRunner`, `VisibilityStore`,
> - the `Integration` / `IntegrationRegistry` / `IntegrationLoader`
>   framework,
> - the `hub.persistence.migrations` schema_version chain.
>
> The shipped run path goes through `OreiMatrix` and `RestApiServer`
> directly. See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) §2.
>
> **Evidence:** V1 unit + V3 browser scenarios recorded for every
> shipped surface (see
> [`docs/validation/LEDGER.md` — Web UI](docs/validation/LEDGER.md#web-ui-f-ui)).
> **No `V4` (hardware) and no `V5` (soak) evidence exists for any
> tag** — that gate is Phase 8 / WP-V3; see §"Pending hardware
> validation" below.

### Added — Focused UI core (`web/js/core/`)

- **ES module core** (`web/js/core/{api,ws,state,html,overlay,toast,index}.js`,
  Track 1, `SEC-08`, `UI-07`, `UI-09`) replaces the legacy global
  `api.js`/`state.js`/`websocket.js` bundle with first-class imports:
  ```js
  import { html, raw, api, ws, state, overlayStack, toast } from './core/index.js';
  ```
- **`html` tagged template** (`web/js/core/html.js`) auto-escapes
  interpolation; `raw()` is the only way to mark content as already-safe
  HTML.
- **`OverlayStack`** (`web/js/core/overlay.js`) — stack-aware overlay
  manager with focus restore, a single source of truth for the
  `#side-nav`, `#settings-drawer`, `#hardware-drawer`, confirm modals
  and the editor shell. The `UI-59` z-index token scale replaces the
  per-component z-index litter.

### Added — Focused UI components (`web/js/components/`)

- **`UnifiedSettingsController`** (`unified-settings-drawer.js`,
  Track 2, `DI-7`, `UI-05`, `UI-14`) — a 9-section `#settings/*` hash
  router replaces the per-section drawers.
- **`EditorShell`** (`editor-shell.js`, Track 3, `UI-19`) —
  searchable command / step picker in place of `window.prompt()`.
- **`CecRemote`** shared component (`cec-remote.js`, `UI-12`) plus a
  `cecMacroEditor` bridge so the macro editor and the quick-action
  card speak the same CEC vocabulary.
- **`KioskController`** (`kiosk-controller.js`, Track 4, `UI-11`,
  `D7`) with `switch` / `switch_all` live WebSocket updates and a
  remembered device PIN unlock.
- **Server-backed `DashboardStore`** (`dashboard-store.js`, `DI-5`,
  `UI-08`) — the one writer of the dashboard layout; the Quick
  Actions drawer, the main UI and the kiosk all read through it.

### Added — Tokens, accessibility, performance (`web/css/tokens.css`)

- **Design token sheet** (`tokens.css`, Track 5, `UI-20`) —
  semantic status colors, **44 px touch targets** (`UI-15`),
  `:focus-visible` outlines, `prefers-reduced-motion` fallback, and
  four Tron presets (`classic`, `neon`, `glass`, `matrix`).
- **30 fps background** cap (`tron-background.js`, `UI-16`) and a
  low-power mode that turns the Tron grid off when the tab loses
  focus.

### Added — PWA + shortcuts (`web/`)

- **`web/manifest.json`** (`UI-21`) — installable PWA; `start_url`
  and `scope` point at `/ui` and the kiosk route, with the icons
  sized for the standard 192/512 set.
- **Icon provenance record** (`web/assets/icons/PROVENANCE.md`,
  `UI-22`).
- **`api-copy.js` uses `window.location.origin`** at runtime
  (`UI-18`) so the copy-to-clipboard helper works behind a reverse
  proxy with a different public host.
- **`keyboard-shortcuts.js` text-input guard** (`UI-06`) — `/`, `?`
  and the navigation keys only fire outside `<input>`/`<textarea>` /
  `contenteditable` regions.

### Added — OpenAPI / Swagger UI mount (DOC-03)

- **`GET /api/openapi.json`** — the raw OpenAPI 3.1 document the
  shipped REST app exposes, generated from the live `aiohttp.web.
  Application` via `src/hub/openapi.py::build_openapi_spec`.
  Replaces the standalone, mount-less generator that v0.4.0 shipped
  as a library only.
- **`GET /api/docs`** — Swagger UI rendered from the same document.
- Generated reference: [`docs/API_REFERENCE.md`](docs/API_REFERENCE.md)
  (DOC-03, owned by `wp-g2-openapi-swagger-config-docs`). The
  generator still ships as a library, so external clients can
  produce their own OpenAPI 3.1 spec from a fork's app without
  re-running the hub.

### Changed

- **Visual baseline preserved** end-to-end (no approved visual
  regressions, `UI-32` / `UI-59` / `VAL-13` regression captures
  show every screenshot from the v0.4.0 baseline matches the
  v0.5.0 build).
- **Bundle:** `app.js` retained as the legacy entry; new code
  prefers ES modules via `web/js/core/index.js`. Lint:
  `npm run lint:js` and `npm run lint:css` report 0 new findings.

### Tests

- 26 ES-module / `html` escape tests (Track 1).
- 7 UnifiedSettingsController hash-routing tests (Track 2).
- 12 editor-shell / CEC-remote tests (Track 3).
- 10 KioskController / DashboardStore tests (Track 4).
- 52 tokens / a11y / perf tests (Track 5).
- 92 PWA / icon / shortcut tests (Track 6).
- **199 new tests across the Phase 5 surface**; Playwright
  `tests/e2e/{flows,kiosk-security,security-auth,c4-flows,smoke}.spec.ts`
  pass against the shipped image.

---

## [0.4.0] — Consolidate — Phase 4 (WP-C3) — **tagged**

> **Tag:** `v0.4.0` at commit `25233bb` (PR #35 merged, 13/13 CI
> green, `wp-c3-backend-consolidation` deleted).
>
> **What shipped:** the modular framework code under `src/hub/`
> (MatrixService, ActionRunner, VisibilityStore,
> IntegrationRegistry / IntegrationLoader,
> `HubClient` / `HubClientLocal` / `HubClientHttp`, Flic and HA
> discovery framework modules, `hub.persistence.migrations`,
> `hub.openapi.build_openapi_spec`, `hub.env` canonical env table).
> Each is unit-tested in isolation under `tests/test_hub_*`.
>
> **What did not ship:** wiring the framework into the runtime.
> `run.py` and `src/driver.py` still construct `OreiMatrix` and
> `RestApiServer` directly; the framework classes are import-only
> libraries until the next consolidation lands.
>
> **Evidence:** V2 for every REST contract row, V3 for the flows
> the browser/HA/UC scenarios cover. See
> [`docs/validation/LEDGER.md` — Domain features](docs/validation/LEDGER.md#domain-features-f-dom)
> and
> [REST/WS contract](docs/validation/LEDGER.md#restwebsocket-contract-f-api).
> No V4 yet — see §Pending hardware validation below.

### Added — Hub core framework (`src/hub/core/`)

- **`MatrixService`** (`hub.core.matrix_service`, `BE-16`, `UC-17`)
  — framework library implementing the *one* owner of matrix
  connection, last-known snapshot, and the state-change fan-out.
  Unit-tested; not wired into `run.py`.
- **`MatrixModel`** (`hub.core.models`, `BE-26`, `D9`) — port-count
  and capability table for the BK-808 and the 4-port BK-404.
- **`NameStore`** (`hub.core.name_store`, `BE-16`, `UC-08`) — one
  store of input, output and preset names; published on the `names`
  topic of the event bus. (The shipped REST handlers still read
  from `OreiMatrix.get_all_input_names` directly.)
- **`EventBus`** (`hub.core.event_bus`) — synchronous + async
  fan-out on the topics `hub_connection`, `routing`, `power`,
  `names`, `presets`, `signal`, `cable`, `display`.

### Added — Hub domain framework (`src/hub/domain/`)

- **`ActionRunner`** (`hub.domain.action_runner`, `API-19`) —
  framework library: the *one* executor design for `profile`,
  `scene`, `macro`, `shortcut` and `preset` actions. Each run
  returns the same `ActionRunResult` shape with the same normalised
  status code (`200` / `207` / `400` / `403` / `404` / `429` /
  `500` / `503`). Not wired into REST handlers; the per-kind
  managers are still called directly today.
- **`VisibilityStore`** (`hub.domain.visibility`, `DI-5`, `API-20`)
  — framework library: one view of the `favorite` /
  `dashboard_visible` flags of presets, profiles, scenes, macros
  and shortcuts.
- **Profile `scaler` / `arc` round-trip** (`API-22`) — save and
  recall preserves the per-output scaler mode and the ARC enable flag.

### Added — Integrations framework (`src/hub/integrations/`)

- **`IntegrationRegistry` / `IntegrationLoader`** (`base.py`,
  `BE-19`, `BE-20`, `DEP-07`, `D4`, `D11`) — opt-in discovery by env
  flag; `register(name, env_flag, import_path)` is the contract. The
  loader works in unit tests with a stub `HubClient`; the shipped
  UC integration is **not** this module — that is the legacy
  `src/integrations/unfolded_circle/` driven by `src/driver.py`.
- **`Integration`** abstract base — `start(hub)` / `stop()` /
  `health()` / `routes()` lifecycle.
- **`HubClient`** protocol (`hub_client.py`,
  `hub_client_local.py`, `hub_client_http.py`, `UC-18`) —
  transport-independent async surface: `snapshot`, `switch`,
  `cycle_input`, `recall_preset`, `save_preset`, `power`,
  `send_cec`, `run_action`, `subscribe`, `close`. **Not the
  transport between `OreiMatrix` and the REST app** — that's
  `src/orei_matrix.py` plus `RestApiServer`.

### Added — Persistence framework (`src/hub/persistence/`)

- **`migrations.py`** (`PER-04`, `API-12`) — framework library
  for versioned JSON. Defines `CURRENT_SCHEMA_VERSION`, the
  managed filenames (`scenes_v2.json`, `profiles.json`,
  `cec_macros.json`, `shortcuts.json`, `dashboard_layout.json`,
  `device_settings.json`, `flic_buttons.json`), the
  `<name>.v<old>.bak` backup pattern, and per-file migration
  chains. **Worth repeating: the shipped REST app persists via
  `src/persistence.py`, not via `hub.persistence.migrations`.**
  `hub.persistence` is for when the migration framework becomes the
  default.

### Added — OpenAPI framework (`src/hub/openapi.py`)

- **`build_openapi_spec(app)`** (`API-21`, `TD-09`, `DOC-03`) —
  OpenAPI 3.1 spec generated from a live `aiohttp.web.Application`.
  At v0.4.0 the generator ships as a library and the unit suite
  exercises it (`tests/test_hub_persistence_openapi_env.py`); the
  HTTP mount (`GET /api/openapi.json` + Swagger UI at `/api/docs`)
  lands in v0.5.0 via the `wp-g2-openapi-swagger-config-docs` track.
- **`validate_openapi_spec`** — re-checks the structural rules the
  3.1 schema requires.

### Added — Env framework (`src/hub/env.py`)

- **`CORE_ENV_VARS` / `INTEGRATION_ENV_VARS`** (`DI-12`) — one
  canonical table of every variable the hub reads, with defaults,
  meaning and retired-name aliases. **The shipped `run.py` keeps
  its own `RETIRED_ENV` warning table**; the migration to
  `hub.env.resolve_hub_env()` is in flight on the WP-G track.
- **Aliases that are *not* aliases:** `OREI_USER`, `OREI_PASSWORD`,
  `OREI_VERIFY_SSL`, `OREI_TELNET_PORT` and the `OREI_*` tuning
  knobs are read by the transport layer on purpose.

### Changed

- **Single entry point** — `run.py` is the runtime for both modes
  (core with `UC_ENABLED` unset, and UC with `UC_ENABLED=true`).
  `run_server.py` remains as the legacy alias for core-only.
- **Top-level modules deleted:** `src/hub/integrations/unfolded_circle/
  adapter.py` (replaced by `HubClient` indirection in the framework,
  not in the shipped legacy driver).

### Tests

- 56 unit tests for `MatrixService` + `MatrixModel` + `NameStore`.
- 99 unit tests for `ActionRunner` + `VisibilityStore`.
- 48 unit tests for the integrations framework + `HubClient`.
- 43 unit tests for the framework `unfolded_circle` integration
  (not the legacy driver).
- 46 unit tests for the Flic + HA integration framework modules.
- 106 unit tests for `migrations.py` + `openapi.py` + `env.py`.
- **398 new tests across the Phase 4 surface.** The pre-existing
  215 REST tests still pass; the suite was `122 passed` at the
  merge commit.

---

## [0.3.0] — Secure — Phase 3 (WP-F1) — **tagged**

> **Tag:** `v0.3.0` at commit `f3ad926` (PR #34 merged, 13/13 CI
> green, `wp-f1-v0.3.0-complete` deleted).
>
> **Evidence:** V3 reached on the simulator for the three auth
> configurations (no PIN, admin PIN, admin + control PIN), the
> three integration surfaces (kiosk, Flic, HA), and the SSRF guard,
> with the `SEC-01..SEC-08` findings either closed or with linked
> evidence showing the residual. See
> [`docs/validation/LEDGER.md` — Security controls](docs/validation/LEDGER.md#security-controls-f-sec).

### Added — Authentication and access

- **Two-level access model** (admin session cookie,
  `X-API-Key` header, `?key=` query for clients that cannot set
  headers) with the admin-only routes (`/api/auth/devices`,
  `/api/auth/api-keys`, `/api/settings/matrix-host`) gated at the
  aiohttp middleware level.
- **PBKDF2-HMAC-SHA256 PIN hashing** with the lockout window
  (`SEC-06`), the per-item profile/scene PIN envelope, and the
  `passcode_required` / `invalid_passcode` / `passcode_locked`
  codes.
- **`/api/auth/unlock`** — device passcode unlock; device-token
  rotation under `orei_device_token`.

### Added — Network and transport

- **SSRF guard on the matrix client** (`SEC-04`, `SEC-05`).
- **TLS fingerprint pinning** (`OREI_TLS_FINGERPRINT`) and optional
  verification (`OREI_VERIFY_SSL`).
- **`TRUSTED_PROXY_IPS` / `TRUST_PROXY_HEADERS`** for reverse
  proxy setups.
- **`MAX_WS_CLIENTS`** — a cap on simultaneous WebSocket subscribers.

### Added — Documentation

- **`SECURITY.md`** with the threat model, the two-level access
  model, the always-on protections and the private disclosure
  link (`security/advisories`).

### Closed findings

- `SEC-01..SEC-08` — see `SECURITY.md` §"Always-on protections" and
  the regression suite `tests/test_security_*`. The Phase 4 ledger
  refresh shows V3 evidence linked.

### Tests

- The Phase 3 surface added 200+ tests under `tests/test_security_*`
  (auth/access, hardening, SSRF/TLS, the v3 auth scenarios, the v3
  hardening scenarios, the doc contract tests in
  `tests/test_security_docs.py`). All CI checks green at PR #34.

---

## Pending hardware validation — what the changelog does *not* claim

> This section is here on purpose: anything not yet proved on a real
> OREI BK-808 in front of the operator stays reported as such, not
> as "works today".

- **V4 hardware for any release.** Not a single release tag has a
  recorded real-device V4 scenario. The Playwright / scripted Remote
  / HA-container scenarios prove the shipped binaries against the
  matrix **simulator**; the operator-present HIL campaign is the
  next concrete step.
- **V5 soak.** `python -m tools.validate run` against the simulator
  for 72 h with flat resource metrics is scheduled for Phase 8 /
  WP-V3 (HIL-D). Nothing has run yet.
- **CEC physical observation.** Power-on / power-off on real TVs is
  a yes/no observation the operator answers; today the answers on
  file are simulator answers (`V3`), not `V4`.
- **Other 8×8 HDMI 2.1 matrices** (Simplified MFG M88-8K,
  BZBGEAR BG-8K-88MA, WolfPack HDTVHDPMXC88A, A-NeuVideo
  ANI-8-8K60-S, HDCVT HDP-MXC88A itself) are listed as
  `Untested` in the README's "Supported Models" table — they
  are *probable* but not yet validated.
- **Flic hardware.** The REST handlers ship (V3 replay evidence on
  the endpoints), but no operator has run the Flic Twist against a
  real Flic Hub for v0.5.x.
- **Physical and field runtime proof.** The shared runtime composition is
  implemented and its software campaigns are indexed for commit `4adbc136`.
  Those source, image, simulator and disposable-container results do not
  establish physical matrix/CEC, Remote or Flic behavior, owner-deployed HA,
  field recovery or the 72-hour soak. See
  [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) §2 and the
  [runtime validation index](docs/validation/RUNTIME_VALIDATION_INDEX.md).

The roadmap ([`ROADMAP.md`](ROADMAP.md)) names the next concrete
milestones; the ledger ([`docs/validation/LEDGER.md`](docs/validation/LEDGER.md))
shows the row-by-row state of every feature in the registry. A
v1.0.0 tag will not be pushed until every row is at target with
fresh evidence and the required hardware/field gates are signed off.
