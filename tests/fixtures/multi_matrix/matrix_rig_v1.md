# Simulated rig rules v1

These are the rules of `tests/sim/matrix_rig.py`. The [vectors](matrix_rig_v1.json) are worked out from them by hand. Identities, the topology revision and the outcome names follow the [multi-matrix contract](../../../docs/api/MULTI_MATRIX_CONTRACT_V1.md).

The rig is test code only, in memory. Nothing listens on a port and the running hub never uses it. Its devices are fictional. The retro switch's and the multiviewer's command names and value orders are made up for the test and say nothing about real hardware.

## Map

- A rig is built from {installation_id, topology_revision, devices, cables}. devices is a list of {id, kind}. cables is a list of {from: [device, port], to: [device, port]}, always output to input.
- Kinds and ports. "bk": inputs in1..in8, outputs out1..out8. "retro": the same ports. "multiview": inputs in1..in4, outputs out1, out2. "source": one output, out. "sink": inputs in1..in8.
- The map is refused, and no rig is built, for: an empty topology_revision; a repeated device id; an unknown kind; a cable naming an unknown device, a port its kind does not have, or a port of the wrong direction; two cables into one input; two cables from one output.

## State

Every device and every multiview output has its own.
- Start, as the source input of outputs 1 to 8. Each bk: 2, 2, 1, 1, 5, 6, 1, 1. Each retro: 1, 2, 3, 4, 5, 6, 7, 8. Each multiview output: layout single, input 1.

## Requests

- route: {installation_id, topology_revision, device_id, source: [device, port], destination: [device, port]}. For bk and retro devices.
- layout: {installation_id, topology_revision, device_id, output: [device, port], mode, input}. For multiview devices. mode "single" needs input [device, port]; mode "quad" needs input null.

## Checks

The first match wins. A refused request makes no attempt and changes nothing.

1. Another installation_id: installation_mismatch.
2. Another topology_revision: topology_conflict.
3. Anything else that is not exactly right: policy_rejected. That is an unknown device; a request of the wrong type for the device's kind; a port that belongs to another device, does not exist or has the wrong direction, so "all outputs" is not expressible; an unknown mode; single without an input; quad with one.
4. Otherwise one attempt is recorded, the state changes and the outcome is applied. Repeating a request that changes nothing is still applied and still an attempt.

## Attempts

One ordered list for the whole rig, each {device_id, command, values}.

- bk route: command "video switch", values [output number, input number].
- retro route: command "retro route", values [input number, output number]. The order is reversed on purpose.
- multiview layout: command "layout". single: values [output number, 1, input number]. quad: values [output number, 4].

## Picture

What arrives at an input of any device:

- No cable into it: null.
- From a source: that source's device id.
- From an output of a bk or retro: the picture at that device's selected input.
- From a multiview output: single gives the picture at the selected input; quad gives a list of the pictures at in1, in2, in3, in4, in that order. A null stays in its place, and a list may contain lists.
- If the trace comes back to an input it is already passing through, the picture there is null. Two tiles may still show the same source.

## Simpler than the contract

The rig is the devices, not the hub, so it leaves these contract rules to the code under test:

- Authority, epochs, permissions, binding and freshness are not checked. `applied` means that the simulated device changed.
- There is no idempotency key. A repeated request is another attempt, so a test can count unwanted repeats.
- The topology revision is any text that is not empty. It is not computed from the map.
- An all-outputs request must be expanded before it reaches the rig.
