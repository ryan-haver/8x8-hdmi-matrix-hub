# Multi-matrix API v1

One hub, several matrices, and scenes that span them. This is what the screens, the
Remote, Home Assistant, Flic and the MCP server use. How a scene is planned and sent is in
[MULTI_MATRIX_SCENE_ENGINE_V1.md](MULTI_MATRIX_SCENE_ENGINE_V1.md).

It is off by default. `MULTI_MATRIX_ENABLED=true` turns it on. The existing single-matrix
API remains available in mixed mode. Paired PCs require the exclusive
controller described in the [Windows guide](../../desktop/windows/README.md).

## Before you use it with real matrices

- **Protection rules cover shared scenes only.** The existing single-matrix API, the
  front panel and the matrix's own web page can still show a private source on a capture
  input. Do not rely on the rules while something else controls the same matrix.
- **A capture card in a PC is a separate device** from the PC's own outputs. Otherwise the
  hub reads the PC as a splitter that passes the captured picture on.
- **Keep private sources physically isolated from capture equipment.** Before each
  switch on a protected or private recording path the hub refreshes the affected
  selectors, including after a pause. A stale or incomplete path blocks the switch.
  A front panel or another controller can still switch between a read and a write.
- **No live updates yet.** A client reads the state again when it needs it: every second
  while a run goes on, every five seconds otherwise.

## Answers

Every answer is JSON. Success: `{"success": true, "data": ..., "error": null}`. Failure:
`{"success": false, "data": null, "error": "<text>", "code": "<code>", "details": {...}}`.
The access guard answers 401, 403, 415, 421 and 429 as it does for every other route.

| Status | `code` | Meaning |
| --- | --- | --- |
| 400 | `bad_request` | The body has a missing or unknown field |
| 404 | `not_found` | No such scene, trigger, run or block |
| 409 | `conflict` | `details.reason` is `changed` (somebody changed it meanwhile), `in_use` (with the `scene_id` or `trigger_id` that uses it), `blocked` (with the `device_id` and `port_id` of a blocked output) or `time_zone` (with the `time_zone` of the hub now) |
| 409 | a scene outcome such as `policy_rejected` | The scene is refused and nothing was sent; `details.subject` names the port or device |
| 422 | `invalid` | A mistake in a document; `details.path` names its place, such as `scene.steps[0].via` |
| 503 | `not_available` | Multi-matrix control is off or did not start |
| 503 | `storage` | The records could not be read or written, so nothing was started |

## Access

Paired Windows senders use [separate computer credentials and a restricted
catalog](../../desktop/windows/README.md#participant-protocol). Their three
POST endpoints have their own access checks. The rules below apply to the
general API.

Reading and previews need no PIN. `run`, `cancel` and `press` need the control level.
Everything else needs the admin level.

A caller acts as the **operator**, who may use every matrix. An API key whose ID is listed
in the setup's `clients` may use only the devices listed there, and sees only its own runs.
It may press a trigger only if every device of its scene is listed there. What needs the
admin level it cannot do at all, also when the hub has no admin PIN (403, `not_allowed`). A
key that the hub does not know is refused (401, `unknown_key`), also without a control PIN.
Without a control PIN the hub is open, so a client that leaves out its key is the operator.

## Revisions

Setup, scenes and triggers come with a `revision`. Send it back with a change; send `null`
to create something. Another revision answers `conflict`: load again and show both. A new
password also changes the revision of the setup.

## Requests

All paths begin with `/api/multi-matrix`.

| Request | Body | Data |
| --- | --- | --- |
| `GET ` (the prefix itself) | | `{enabled, running, installation_id, models}`; answers also when it is off |
| `GET /setup` | | `{revision, setup, logins, retired_device_ids}`; `logins` lists the devices with a saved login |
| `PUT /setup` | `{revision, setup, logins?}` | the same; `logins` is `{device_id: {user, password}}` |
| `GET /devices` | | see "Device state" |
| `POST /devices/identify` | `{host, port, user?, password?}` | `{found: true, model_id, firmware, hardware_address}` or `{found: false, problem}` with `auth`, `timeout`, `not_found`, `refused` or `other`. Only reads; saves nothing |
| `POST /devices/{device_id}/release` | `{port_id, run_id, step_id, reason, command_cannot_arrive: true}` | the device states |
| `GET /scenes` | | `[{revision, scene}]` |
| `GET /scenes/{scene_id}` | | `{revision, scene}` |
| `PUT /scenes/{scene_id}` | `{revision, scene}` | `{revision, scene}` |
| `DELETE /scenes/{scene_id}?revision=` | | `null` |
| `POST /preview` | `{scene}` | a preview of a scene that is not saved |
| `POST /scenes/{scene_id}/preview` | | a preview |
| `POST /scenes/{scene_id}/run` | `{idempotency_key, preview_digest?}` | 202 and a run |
| `GET /runs/{run_id}` | | a run |
| `POST /runs/{run_id}/cancel` | | a run; nothing is undone |
| `GET /triggers` | | `[{revision, trigger, next_run_at}]` |
| `PUT /triggers/{trigger_id}` | `{revision, trigger, time_zone?}` | `{revision, trigger, next_run_at}` |
| `DELETE /triggers/{trigger_id}?revision=` | | `null`; the history stays |
| `POST /triggers/{trigger_id}/press` | `{event_id, preview_digest?}` | an occurrence, when the run is over |
| `GET /triggers/{trigger_id}/history` | | occurrences, newest first |

### Setup

```json
{
  "time_zone": "America/New_York",
  "devices": [
    {"device_id": "bk-main", "name": "Main matrix", "model_id": "bk-808",
     "ports": [{"port_id": "in1", "name": "Console", "direction": "input", "number": 1}],
     "connection": {"host": "192.0.2.10", "port": 443, "hardware_address": "02:00:00:00:00:0A"}}
  ],
  "connections": [
    {"connection_id": "cable-1", "from": {"device_id": "console", "port_id": "out"},
     "to": {"device_id": "bk-main", "port_id": "in1"}}
  ],
  "policy": {"private_sources": [], "capture_inputs": [], "protected_inputs": []},
  "clients": [{"client_id": "0123456789abcdef", "device_ids": ["bk-main"]}]
}
```

- **IDs** have 1 to 64 lower-case letters, digits, `-` or `_`. They never change; names may.
  Saving a removal retires the device ID permanently. An explicit replacement in the
  existing slot keeps the logical ID and gets a fresh binding. Re-enter its login.
  The hub returns retired IDs so the editor can avoid them. Do not send that list in a PUT.
- **`model_id`**: the prefix request lists the models whose ports the hub knows. Any other
  ID, such as `hdmi-source`, is a source, a sink or a splitter, and has `connection: null`.
- **`hardware_address`** is the MAC address. A matrix that answers with another one is not
  used. Fill it in from `identify` and let the user confirm it. A replaced matrix needs a
  new one. No two devices may have the same address.
- **A cable** goes from an output to an input. An input has at most one.
- **`policy`** lists ports. A picture from `private_sources` never reaches a
  `capture_inputs` port, not even for a moment. No scene changes the picture at
  `protected_inputs`.
- **A login** belongs to one address. When host or port changes, the saved login is
  dropped, so send it again. Without one the hub uses its `OREI_USER` and `OREI_PASSWORD`.
- A saved setup counts at once. Commands that have begun end first, so the answer can take
  some seconds, and a running scene that no longer fits stops. Only changed devices connect
  again. It is refused while a scene names something it would remove.
- New devices, cables and rules are refused with `conflict` while an output is blocked: its
  last command could still arrive and break a rule. Names, network endpoints and logins can change.
  A blocked matrix must retain its hardware address and connection binding.
  A picture that breaks a new rule already stays until somebody
  changes it; until then other scenes are refused.

### Device state

`[{device_id, state, problem, observed_at, routes, fences}]` for every device that can be
controlled. `state` is `not_connected`, `connecting`, `ready` or `offline`. `routes` maps an
output to the input it shows, as last read. A `fence` `{port_id, run_id, step_id}` blocks an
output whose last command may still take effect. It is released by a person who has made
sure that the command can no longer arrive, for example by switching the matrix off and on.
What the output shows now is no proof. It is never released automatically.

If recording the outcome failed, a fence with `recovery_required: true` and
null `run_id` and `step_id` marks the output as blocked in memory. Do not
offer release for that entry. Restore journal access and restart the hub
to reconcile the unfinished run, then check the reported blocks again.

### Scene

```json
{
  "scene_id": "movie", "name": "Movie", "scope": "global", "device_ids": ["bk-main", "bk-room"],
  "steps": [
    {"kind": "show_source", "source": {"device_id": "console", "port_id": "out"},
     "destination": {"device_id": "tv", "port_id": "in"}, "via": ["cable-7"]}
  ]
}
```

- `scope` is `local` for exactly one matrix, else `global`. `device_ids` are the matrices the
  scene may change, including every matrix on the way.
- `via` names cables when more than one path exists. Otherwise it is empty, and the preview
  is refused with "more than one path leads to the sink".
- The other steps: `{"kind": "route", "device_id", "source_port_id", "destination_port_id"}`,
  `{"kind": "set_layout", "device_id", "output_port_id", "mode", "input_port_id"}` with
  `single` and an input or `quad` and `null`, `{"kind": "wait", "milliseconds"}` and
  `{"kind": "run_scene", "scene_id"}`.

### Preview

`{digest, expires_at, steps, changes, depends_on}`. Each step is `{step_id, command, wait_ms,
after}`. `changes` are the outputs the scene sets, `depends_on` other outputs it relies on. A
matrix that is not connected is not a reason to refuse the preview, so show its state too.

Send the `digest` as `preview_digest` when the user agreed to a preview. A new run
is refused if a cable, rule, scene or the set of upstream outputs it depends on has changed.

### Run

`{run_id, scene_id, finished, cancel_requested, steps}`. Each step is `{step_id, state, outcome,
detail}`; `state` is `pending`, `attempting`, `confirmed`, `failed`, `skipped`, `cancelled` or
`unknown`.

- Make a new `idempotency_key` for each time the user asks. Send the **same** key again when
  an answer got lost: it returns the same run and sends nothing twice.
- A scene is done well only when every step is `confirmed`. Show the others by name.
- `unknown` means the command may have worked. The hub never repeats it by itself.

### Trigger

`{trigger_id, name, scene_id, enabled, when}`. `when` is `{"kind": "button"}`, `{"kind": "event"}`,
`{"kind": "once", "date": "2026-12-24", "time": "19:30"}` or
`{"kind": "weekly", "days": [0, 4], "time": "07:00"}`, with Monday as 0 and times in the
setup's `time_zone`. It acts for whoever saved it, with the permissions that caller has when
it runs.

An occurrence is `{scene_id, state, recorded_at, event_id, due_at, outcome, detail, run}`;
With `preview_digest` in a press, only the scene of that preview runs. If the button starts something else by
now, the occurrence is `refused` with `policy_rejected`, and its event ID is used up.

With `time_zone` in the request, a schedule is saved only while the hub still has that time zone.

`state` is `claimed`, `finished`, `refused`, `missed` or `interrupted`. A time that passed while the
hub was off is `missed` and never run late. In the history a client gets `run` only for its
own runs, otherwise `null`.

## Files

Back up the entire `multi_matrix` folder while the hub is stopped. It includes
`installation.json`, `logins.json` (passwords in clear text), `scene_journal.sqlite3`,
`occurrences.sqlite3` and the `registry` folder. Restore them together with the configuration
as described in the [upgrade guide](../planning/MULTI_MATRIX_UPGRADE.md).
If a file is damaged or does not fit the others, multi-matrix control does not start, the
file is left as it is, and the rest of the hub works.

The same holds when `scene_journal.sqlite3` or `occurrences.sqlite3` is missing: without them the hub
does not know which outputs are blocked and what already ran. If there is no backup, switch every matrix
off and on again, so that no old command can still arrive, and create the empty file
`start_without_records` in the folder. The next start removes it.

## Not there yet

The [registry](MULTI_MATRIX_REGISTRY_V1.md) preserves imported IDs. Import does not bind
the old connection to a shared device or convert single-matrix scenes into shared ones.
UHD-808 and multiviewers
have no driver: they can be drawn, not controlled.
