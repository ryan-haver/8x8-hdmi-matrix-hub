# Scene engine interfaces v1

These rules connect the packages of the scene engine. The types are in `src/hub/domain/scene_types.py`. Meanings of revisions, authority and outcomes come from the [multi-matrix contract](MULTI_MATRIX_CONTRACT_V1.md), and permissions from the [permission check](MULTI_MATRIX_SCENE_PERMISSIONS_V1.md). Nothing in the running hub uses them yet.

## Who does what

| Part | Module | Does | Never does |
| --- | --- | --- | --- |
| Sessions | `hub/runtime/device_sessions.py` | Keeps one independent connection per device and reports its state and age | Decides whether a send is allowed |
| Gate | `hub/runtime/command_gate.py` | Checks everything again just before a send, sends at most once, reads back | Retries, or picks another device |
| Planner | `hub/domain/scene_plan.py` | Expands a scene into steps, finds paths, refuses conflicts | Reads or writes anything |
| Journal | `hub/persistence/scene_journal.py` | Keeps receipts, intents and fences durably | Sends |
| Executor | `hub/domain/scene_executor.py` | Orders, locks and runs the steps of a plan | Calls a session directly |
| Triggers | `hub/domain/scene_triggers.py`, `hub/persistence/occurrences.py` | Turns buttons, events and schedules into runs | Plans or sends |

## Rules for all parts

1. Every step changes one output of one device. An all-outputs command does not exist here.
2. A layout change needs permission for the effect `output_setting` on the multiviewer.
3. The time comes from a function the caller passes in. Times are timezone-aware UTC.
4. An error names what was refused. It never contains an address, a login or a password.
5. Unknown is an answer. No part turns it into success, failure or another device.

## Planning

- A scene is refused whole. The planner raises `SceneRefusedError` with the outcome and the subject, before anything is sent.
- `ShowSource` follows cables from a source's output to a sink's input. No path, or more than one without a deciding `via`, is refused with `policy_rejected`.
- `RunScene` is replaced by the steps of that scene, in place. A cycle, a missing scene or one of another installation is refused.
- Every step must stay on the devices the scene names in `device_ids`. A `local` scene names exactly one.
- Two steps that give one output different content are a conflict and are refused. The same content twice becomes one step.
- `after` keeps the scene's order for steps that share a path, and for every step around a `Wait`. Steps that do not depend on each other have no order.
- `exclusive` holds each output that a step sets. `shared` holds each other output on a path that the scene's pictures use.
- A `protected_inputs` sink must show the same picture after every step as before the scene.
- A `private_sources` picture must not reach a `capture_inputs` sink after any step, in any order that `after` allows, also as a tile of a quad. An unknown current state on such a path is refused.

## Sending

The gate checks these in order. The first one that fails decides, and nothing is sent.

| Check | Outcome |
| --- | --- |
| The plan and the current state name the same installation. | `installation_mismatch` |
| The caller exists and may cause the effect, by the permission check. | its outcome; an unknown caller gives `policy_rejected` |
| The mode is `standalone`. In delegated mode nothing is ever sent directly. | `policy_rejected` |
| The plan has not expired. | `policy_rejected` |
| Topology, policy, scene and dependency revisions are the current ones. | `topology_conflict` for the topology, otherwise `policy_rejected` |
| No fence is on the output. | `delivery_unknown` |
| The device has a session, and it is ready. | `unreachable_before_send` |
| The session has a verified binding. | `binding_unverified` |
| The device's observation is fresh. | `unreachable_before_send` |
| The journal has an open intent for this step. | `policy_rejected` |

After the send:

| Report | Then | Outcome |
| --- | --- | --- |
| `not_sent` | No readback. | `unreachable_before_send` |
| `refused` | No readback. | `policy_rejected` |
| `acknowledged` | A readback taken after the send, on the same binding, shows the wanted state. | `applied` |
| `acknowledged` | The readback fails, shows something else, or the binding changed. | `delivery_unknown` |
| `unknown` | The readback shows the wanted state. | `converged_unattributed` |
| `unknown` | Anything else. | `delivery_unknown` |

## Running

- The executor accepts the plan in the journal first. If the journal fails, nothing is sent.
- It takes all locks of a plan before the first step, in the order of the sorted ports, and holds them until the receipt is finished.
- `begin_attempt` returns before the gate is called. A step whose intent could not be recorded is `failed` and not sent.
- A step runs only when every step in `after` is confirmed. Otherwise it is `skipped`. Independent branches go on.
- After a cancel, steps that have not begun are `cancelled`. A begun send runs to its end.
- A step that ends `unknown` puts a fence on its output. The fence outlives restarts. Only `release_fence` removes it.
- After a restart, `recover` marks begun steps `unknown` and the others `cancelled`. Nothing is sent again by itself.
- The state of a finished step follows `STATE_OF_OUTCOME`.

## Triggers

- One press or one external event has one event ID. The same event ID again gives the same receipt and no new sends. A new press has a new ID.
- A schedule is once, or weekly on chosen days at a local time, in the hub's time zone.
- A local time that the clock change skips runs at the first valid minute after it. A local time that occurs twice runs the first time only.
- A run missed by more than 60 seconds, for example while the hub was off, is recorded as missed and does not run late.
- If the previous run of the same trigger is not finished, the new one is refused and recorded.
- Each occurrence is claimed durably before it runs. Two schedulers never run the same occurrence. A claim whose run did not finish before a restart is not run again.
- Permission is checked when the scene runs, not only when the trigger was saved.
