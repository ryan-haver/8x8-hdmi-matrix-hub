# Scene permission check v1

This check answers one question: may this caller cause all of these effects on this installation now? It uses the identities, authority modes and outcome names of the [multi-matrix contract](MULTI_MATRIX_CONTRACT_V1.md). The [vectors](../../tests/fixtures/multi_matrix/scene_permissions_v1.json) are part of it. The code is `src/hub/domain/scene_permissions.py`. Nothing in the running hub calls it yet.

The check is pure. It reads only its inputs and changes no existing PIN or single-matrix behavior. **Permission is not permission to send.** The command gate still checks binding, freshness, capability, Companion mode and ownership before every write.

## Inputs

- `installation_id` is the installation the check runs for.
- `authority` has the ownership `mode` and its `epoch`.
- `principal` is a verified caller, with `installation_id`, `principal_id`, `revoked` and `device_ids`. The caller may affect only the listed devices. An empty list permits nothing, and there is no wildcard.
- `request` has `installation_id`, `authority_epoch` and an ordered list of `effects`.

An effect names a `kind` and a `device_id`. The kinds are `route`, `select_audio`, `output_setting`, `power` and `cec`. A `group` holds the effects of a nested action and can nest again. Expand an all-outputs selector before the check. Any other kind is unknown.

## Rules

The first matching rule decides.

| Rule | Condition | Outcome |
| --- | --- | --- |
| 1 | The request or the principal belongs to another installation. | `installation_mismatch` |
| 2 | The principal is revoked. | `policy_rejected` |
| 3 | The mode is anything but `standalone` or `delegated`. | `authority_unknown` |
| 4 | The request's epoch differs from the current one, older or newer. | `authority_conflict` |
| 5 | An effect has an unknown kind or a device outside the principal's list. | `policy_rejected` |
| 6 | There is no effect at all, only empty groups or nothing. | `policy_rejected` |
| 7 | Nothing above applies. | `permitted` |

- A request is permitted or refused whole, never in part.
- Rule 5 reports where every refused effect is, as indexes from the root in document order. An unknown kind is reported once and not entered. The other rules report no positions.
- Rule 2 comes before rules 3 and 4, so that a revoked caller learns nothing about the mode or the epoch.
- Standalone and delegated mode give the same answer. In delegated mode the gate still allows no direct device send.
- `permitted` is an answer of this check. It is not a receipt outcome.
