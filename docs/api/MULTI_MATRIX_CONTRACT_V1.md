# Multi-matrix contract v1

This P0 contract defines the shared identity, revision, authority and receipt semantics for multi-matrix scenes. The [synthetic vectors](../../tests/fixtures/multi_matrix/contract_v1.json) are part of the contract. They use fictional installations and describe expected state and send counts for a single observed step. They provide no evidence about a live device, an adapter or a transport.

## Identity and migration

- An `installation_id` identifies one installation. Stable, opaque IDs identify devices, physical ports, logical sources and destinations, connections and scenes within that installation. IDs are allocated once and never recycled. Identifiers in hashed objects use lowercase ASCII letters, digits, underscores and hyphens, have 1–64 characters and start with a letter or digit.
- A device reference is `(installation_id, device_id)`. A physical port reference adds a `port_id` scoped to that device. Its direction and one-based physical number belong to the verified unit model. The same port number on two devices grants no interchangeability. An all-output selector expands to the verified output set and never allocates a physical port.
- Keep the binding, endpoint and display label separate. The registry may retain a device ID across an address move once an operator explicitly binds that unit or verified unique hardware evidence identifies it at the new endpoint. A matching address or model is insufficient. While a candidate binding is ambiguous, reject commands to the affected device. An endpoint change always requires fresh binding validation before sending, even if the topology revision is unchanged.
- Keep a tombstone when a device is removed. If the persisted default is unavailable, return `default_device_unavailable`. A tombstoned default returns `default_device_tombstoned`. Keep the original default ID until an operator explicitly chooses a replacement. Never fall through to another device.
- A versioned migration installs the IDs, references, default and migration marker atomically. On retry the same inputs resolve to the same stored identities. A failed migration leaves the old version authoritative and the affected installation read-only. Preserve existing scene/client IDs and credential references. Existing route paths and response envelopes keep their current meanings.

The current [matrix model](../../src/hub/core/models.py) is the source of port and capability bounds where verified. The [migration registry](../../src/hub/persistence/migrations.py) and [OpenAPI inventory](../../src/hub/openapi.py) are the integration seams for subsequent work.

## Revisions and freshness

A revision is lowercase hex SHA-256 of the canonical UTF-8 bytes for its versioned object. In v1, hashes cover projections constructed from validated fields, with the following encoding rules.

- Sort object keys by ASCII order. Use compact JSON with no whitespace outside strings and no trailing newline. Canonical strings use ASCII identifiers and enum values. Numbers are integers from 0 through 2^53−1 and are serialized in decimal without leading zeroes. Use JSON booleans for flags. Reject duplicate keys, duplicate IDs within a collection, invalid directions or numbers, unknown required values and dangling references before hashing. Optional fields in future projections require an explicit schema version.
- The topology projection includes `schema_version`, `installation_id`, `policy_revision`, and the installed `devices` and directed `connections`. Sort devices by `device_id`, ports within each device by `port_id`, and connections by `connection_id`. Each device contains its ID, verified model ID, capability flags, and physical ports with ID, direction and number. A connection contains its ID and two port references. The source endpoint must be an output and the destination endpoint an input. Both belong to the installation. The topology revision changes when a projected field changes. The policy layer supplies `policy_revision` as a 64-character lowercase SHA-256 digest. The topology projection embeds that verified digest verbatim.
- Store planned wiring, mutable endpoints, labels, polls, live routes and observation times outside the projection. Keep observation source, capture time and freshness independently. Freshness, scope and verified binding remain pre-send guards even when the revision is unchanged.
- The scene projection includes `schema_version`, `installation_id`, `scope`, `device_ids`, `dependency_ids` and `steps`. Local scope names one device. Global scope names the explicit affected devices. Sort the two ID sets, then preserve the order of executable steps. Legacy selectors and macros require a validated, typed projection before use. The scene revision covers executable content and declared dependencies. Preview pins additionally include the root scene ID and revision, every resolved dependency ID and revision, the installation, topology and policy revisions, authority epoch, principal and expiry.
- Revalidate the pins along with scope, freshness and binding at the command boundary. A preview from another installation, an expired preview, or a changed semantic dependency cannot authorize sends. Re-preview after a semantic change. A new observation alone does not require a new topology revision.

## Authority

Persist one ownership mode and a monotonically increasing authority epoch per installation. The configured modes are `standalone` and `delegated`. An unreadable or unverified mode is treated as `unknown`, with read-only behavior. Companion mode `observe`, `active` or `unknown` is a separate observation and can restrict delegated execution. It never confers standalone authority.

One gate at the actual session/device command boundary enforces the current epoch and all other pre-send guards for manual requests, retries, schedules and existing callers. Standalone may command only the verified, in-scope device. Delegated mode allows a configured Companion intent and zero direct device sends. A delegated operation never becomes a direct command when Companion is unavailable or feedback is uncertain. Before sending delegated work, verify the configured boundary, latest allowed Companion mode, topology and expected generation. External topology revision and generation remain distinct from hub revisions.

An operator can change ownership only once pending work can no longer apply. Persist the new mode and increment the epoch atomically, invalidating earlier previews. Refuse a change while unresolved in-flight work could still land. Before enabling startup writes, recover authority, policy and the journal for each affected device. Keep unrelated verified devices available when their resources do not depend on the affected state.

## Receipts and attribution

Use an atomic key `(installation_id, principal_id, idempotency_key)` bound to the canonical request digest. Persist receipt identity and planned intent before the first send. The same key and digest retrieves the original receipt. A different digest yields `idempotency_conflict` with zero new sends. Each step retains its confirmed, failed, skipped, cancelled or unknown state, with partial progress preserved.

| Outcome | Meaning |
| --- | --- |
| `accepted` | Local intent is durable and eligible for execution. |
| `delegated_accepted` | Companion accepted the intent. Application remains unconfirmed. |
| `simulated_not_applied` | An authorized Observe intent was simulated. There is no physical attribution. |
| `applied` | Verified fresh application feedback correlates to the installation, bound device, current run/step or intent, and its applicable authority, topology and generation pins. A transport acknowledgement alone cannot establish application. |
| `generation_conflict` | Companion refused the expected generation. Reconcile before a new preview. |
| `topology_conflict` | The hub or Companion topology pin does not match. Reconcile before a new preview. |
| `policy_rejected` | A scope, guard or policy disallows the requested effect. |
| `unreachable_before_send` | The recipient is unavailable and there is positive evidence that no send occurred. |
| `delivery_unknown` | A send might have applied and its outcome cannot be verified. Fence the affected resources and dependents. |
| `converged_unattributed` | Fresh readback matches desired state but does not correlate application to this intent. An existing uncertainty fence remains until its independent release condition is met. |
| `installation_mismatch` | The requested installation or preview binding differs. |
| `authority_unknown` | Ownership or required delegated mode is unverified. |
| `authority_conflict` | The preview epoch is stale or an authority transition is unsafe now. |
| `idempotency_conflict` | Reuse of a key for a different request digest. |

After restart, reconcile journaled in-flight steps without sending. Readback that shows the pre-state does not establish that a send can no longer land. A fence may clear on bounded, qualified evidence of the settled outcome or authorized operator reconciliation, including proof that any unresolved send can no longer land when relying on the pre-state. A live retry is limited to one and requires proof of non-send or a pinned replay-safe same-intent contract under unchanged guards. Readback alone is insufficient. This contract defines no native or Companion replay-safe operation. Unknown or expired observations cannot create applied attribution.

## Remaining acceptance gates

H1 requires pinned Studio protocol and conformance vectors, H2 reserves legacy authentication decisions, H3 requires verified unit bindings and authoritative native behavior, and H4 requires positive Option E installation, revision, mode and scope checks. Separate work owns transport versions, API handler schemas, lock keys and applicable validation. Exact-commit review of this two-file unit precedes use as an authoritative contract. The synthetic vectors are authored examples, with independent oracles and simulator, physical and release evidence required separately.
