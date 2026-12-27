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
| Runner | `hub/domain/scene_runner.py` | Plans a scene from a fresh read and hands it to the executor; joins the parts of one installation | Sends |
| Triggers | `hub/domain/scene_triggers.py`, `hub/persistence/occurrences.py` | Turns buttons, events and schedules into runs | Plans or sends |

## Rules for all parts

1. Every step changes one output of one device. An all-outputs command does not exist here.
2. A layout change needs permission for the effect `output_setting` on the multiviewer.
3. The time comes from a function the caller passes in. Times are timezone-aware UTC.
4. An error names what was refused. It never contains an address, a login or a password.
5. Unknown is an answer. No part turns it into success, failure or another device.
6. These parts send directly and work in standalone mode only. Delegated runs through Companion need a separate gate, so `delegated_accepted` and `simulated_not_applied` cannot come from this one.
7. Observed routes map an output to the input it shows.
8. The types refuse invalid values, at the latest before they are hashed, so a revision always covers valid fields.

## Planning

- A scene is refused whole. The planner raises `SceneRefusedError` with the outcome and the subject, before anything is sent. A scene of another installation gives `installation_mismatch`, the permission check its own outcome, and every other refusal here `policy_rejected`.
- When several things are wrong, the subject may be any of them.
- `ShowSource` follows cables from a source's output to a sink's input. No path, or more than one without a deciding `via`, is refused with `policy_rejected`.
- `RunScene` is replaced by the steps of that scene, in place. A cycle, a missing scene, one of another installation or one that `dependency_ids` does not list is refused.
- Every step must stay on the devices the scene names in `device_ids`. A `local` scene names exactly one.
- Two steps that give one output different content are a conflict and are refused. The same content twice becomes one step.
- `after` keeps the scene's order for steps that share a path, and for every step around a `Wait`. Steps that do not depend on each other have no order. Two steps share a path when one signal, from a source to a sink, passes the outputs of both, either as observed before the scene or as it will be after it.
- The hops of one `ShowSource` run from the source to the sink.
- Steps are named `step-1`, `step-2` and so on in the order of the expanded scene, after repeated commands are removed; the first of them stays. `after` names only direct predecessors, without those that follow from others.
- `exclusive` holds each output that a step sets. `shared` holds each other matrix or multiviewer output on a path that the scene's pictures use.
- A `protected_inputs` sink must show the same picture after every step as before the scene.
- A `private_sources` picture must not reach a `capture_inputs` sink after any step, in any order that `after` allows, also as a tile of a quad.
- An unknown current state is refused when a step sets an output on a cable path from a private source to a capture input and any output on that path is unknown. A scene that sets nothing on such a path is not refused for it, so one offline matrix does not stop unrelated scenes.
- A device that has inputs and outputs but can neither route nor set a layout, such as a splitter, counts as showing any of its inputs on every output. No step can set it.
- A PC with a capture card and its own video outputs is entered as two devices, the card and the PC. As one device it would count as passing the captured picture on.
- An output with a fence counts as unknown, whatever was observed. Only a private picture that was seen on a capture input through it still counts as exposed. The caller names the fenced outputs, and leaves out observations that are too old.
- The caller also names the commands of other scenes that were under way at some time while the devices were read. Each may have arrived or not, and the plan must keep the rules about pictures either way. A scene that they cannot harm is not refused for them.
- The devices that the scene switches are read now. Another device that does not answer within 0.3 seconds counts with its last reading, if that is at most 10 seconds old; otherwise it is unknown. So a slow or busy device does not hold up scenes on the others. What the hub sent there meanwhile is not missed: every command is read back before it ends, and those under way are named.
- Where the scene's own order leaves two steps free but one order would break a rule about pictures, the planner adds the safe order to `after`. If no order is safe, it refuses.

## Sending

The gate checks these in order. The first one that fails decides, and nothing is sent. Whoever creates the gate sets how old an observation may be; exactly that age is still fresh, and a time in the future is not. A plan is valid before `expires_at`, not at it. The topology is compared before the other revisions, because it contains the policy revision.

| Check | Outcome |
| --- | --- |
| The plan and the current state name the same installation. | `installation_mismatch` |
| The caller, and whoever pressed the button if there is one, exists and may cause the effect, by the permission check. | its outcome; an unknown caller gives `policy_rejected` |
| The mode is `standalone`. In delegated mode nothing is ever sent directly. | `policy_rejected` |
| The plan has not expired. | `policy_rejected` |
| Topology, policy, scene and dependency revisions are the current ones. | `topology_conflict` for the topology, otherwise `policy_rejected` |
| No fence is on the output. Nothing is sent, so this adds no new fence. | `policy_rejected` |
| The device has a session, and it is ready. | `unreachable_before_send` |
| The session has a verified binding. | `binding_unverified` |
| The device's observation is fresh. | `unreachable_before_send` |
| The step belongs to the plan, and `claim_send` uses up its open intent. | `policy_rejected` |

The checks run before the claim, after it, and once more inside the session when nothing else uses the device any more. A poll can take seconds, and a permission, a plan or the caller's wish may end during it. Nothing is awaited between that last yes and the send.

The session asks the device which unit it is before every send, just before the last checks, and after every reading. If it is another one, or it does not say, nothing is sent and the reading does not count. For a BK-808, all requests of one login use the same network connection, and none is opened in its place: when it ends, the session is offline and connects and verifies again. So the unit that was asked is the one that was read and that gets the command, also when another one takes over the address in between. This needs a matrix that keeps its connection open; firmware V1.10.01 says that it does so for 200 seconds.

A session is ready only while its binding is verified. A lost login ends the connection, and only a new one with a new verification makes the session ready again, because another unit may answer at the address by then. Until then it is offline and its `last_error` says why, so the check of the binding is a second safeguard.

`refresh` does not raise when the device cannot be read. It returns the status with the older observation, so the gate compares times: only an observation from after the send is a readback, and it must be fresh by the same rule as before the send. A fast device can answer within one step of the clock. An equal time therefore counts if the session did not have that observation when the send returned.

A step can be sent once. `claim_send` answers yes only once per step, and only for the plan that the journal accepted, so a second call or another command is refused.

`acknowledged` means that the device itself answered that it carried out this command, and that the protocol ties the answer to it. That and the later readback together are the evidence for `applied`; neither is enough alone. When only the transport succeeded, or the device only received or queued the command, the report is `unknown`. The report is `refused` only for an answer that is known to mean a refusal; any other answer is `unknown`. Each adapter states what its device's answer proves.

After the send:

| Report | Then | Outcome |
| --- | --- | --- |
| `not_sent` | No readback. | `unreachable_before_send` |
| `refused` | No readback. | `policy_rejected` |
| `acknowledged` | A readback taken after the send, on the same binding, shows the wanted state. | `applied` |
| `acknowledged` | The readback fails, shows something else, or the binding changed. | `delivery_unknown` |
| `unknown` | A readback taken after the send, on the same binding, shows the wanted state. | `converged_unattributed` |
| `unknown` | Anything else. | `delivery_unknown` |

## Running

- The executor accepts the plan in the journal first. If the journal fails, nothing is sent.
- It takes all locks of a plan before the first step, in the order of the sorted ports, and holds them until the receipt is finished.
- With the locks held, it reads the fences. If one is on an output in `exclusive` or `shared`, nothing is sent and every step ends `failed` with `policy_rejected`. The late send could still change what this scene builds on.
- Then, and before the first step begins, it has the scene planned again from a fresh read of the devices. If that is refused, or its `request_digest`, `exclusive` or `shared` differ from the accepted plan, nothing is sent: every step ends `failed` with the outcome of the refusal, or `policy_rejected` for a difference. Two scenes that are each safe alone could otherwise show a private picture together.
- From then on the plan is valid for its waits and 30 seconds for each step, at most seven days, on top of the time of a new plan. A long scene or a long wait for the locks is no reason to stop halfway.
- After claiming a command that could affect a protected input or a private path to capture, the runner refreshes the switches along every possible cable path to that sink. It allows three seconds for the group of reads. A recent cached observation can support a preview but cannot replace a new reading here. A busy, unavailable or unverified path can block a step even after a successful preview.
- At the send permit it checks the latest observations, bindings, fences and other commands in progress against this one switch. A missing selector, a reading over ten seconds old or a failed picture check refuses the step before sending. Independent branches can continue. The devices have no atomic read and switch. Exclude other writers and physically isolate private paths.
- `begin_attempt` returns before the gate is called. A step whose intent could not be recorded is `failed` and not sent.
- A step runs only when every step in `after` is confirmed. Otherwise it is `skipped`. Independent branches go on. Steps that are ready together start in the order of the plan. A step begins only when the gate gives it its `turn`: with the BK-808 one at a time per device. So a cancel or the end of the hub waits for at most one send per device.
- After a cancel, steps that have not begun are `cancelled`; the journal refuses to begin them, and that refusal is a cancel, not a failure. A cancel comes before `after`: a step that has not begun is then `cancelled`, not `skipped`. `request_cancel` only records the wish; the executor ends the steps. A begun send runs to its end.
- A step that ends `unknown` puts a fence on its output, also with `converged_unattributed`: the late send could still land after a later change. If the end of a begun step cannot be recorded, there is no fence yet. The executor then treats the output as fenced until the restart, when `recover` adds the fence. The fence outlives restarts. Only `release_fence` removes it.
- After a restart, `recover` marks begun steps `unknown` and the others `cancelled`. Nothing is sent again by itself. It is called once, before the first run, and never while a run is going.
- The state of a finished step follows `STATE_OF_OUTCOME`. A step that ends without the gate or a refusal, such as a skipped or cancelled one, has no outcome. A step that sends must begin before it can be confirmed or unknown. A begun step cannot be cancelled.
- A repeated key is looked up before anything is planned. It finds its run also when the scene needs other steps by now, or cannot be planned, for example because that run left a fence. If the scene, one it runs, the topology, the policy or the authority changed since, the key belongs to another request: `idempotency_conflict`.
- A receipt that was dropped for its age keeps its key refused for a documented time, with `idempotency_conflict`.
- The journal records who releases a fence and why. The caller must check the permission.
- A `Wait` does not go to the gate. It ends `confirmed` without an outcome. A cancel ends a running wait at once as `cancelled`.

## Triggers

- One press or one external event has one event ID. The same event ID again gives the same receipt and no new sends. Once that record is no longer kept, the same ID is refused; it never runs again. A new press has a new ID.
- A schedule is once, or weekly on chosen days at a local time, in the hub's time zone. A schedule that ran once, or missed its time, never runs for that local date and time again, also not after a change of the time zone.
- A local time that the clock change skips runs at the first valid minute after it. A local time that occurs twice runs the first time only.
- A run missed by more than 60 seconds, for example while the hub was off, is recorded as missed and does not run late.
- If the previous run of the same trigger is not finished, the new one is refused and recorded.
- Each occurrence is claimed durably before it runs. Two schedulers never run the same occurrence. A claim whose run did not finish before a restart is not run again.
- Permission is checked when the scene runs, not only when the trigger was saved. The scene acts for the owner of the trigger. Whoever pressed a button must be allowed to use every device of the scene as it is planned then, also when the scene had to wait for its turn, and the device of each command when that is sent.
