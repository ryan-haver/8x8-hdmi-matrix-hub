# Multi-matrix registry contract v1

The registry persists installation and device identities, binding references, retired identities, explicit defaults, and aliases for existing clients. This P0 unit defines the [registry schema](multi-matrix-registry.schema.json) and [synthetic acceptance vectors](../../tests/fixtures/multi_matrix/registry_contract_v1.json) for P2. See the [identity and receipt contract](MULTI_MATRIX_CONTRACT_V1.md) for topology hashing and command authority.

## Persisted registry

Each version 1 document contains one `installation_id`, its `devices`, an explicit `default_device_id`, `legacy_aliases`, and `migration`. The new internal IDs use the conservative ASCII identifier syntax from the identity contract. The same device ID in two installations denotes two different device references. Record collection order has no effect on identity.

A device contains a stable `device_id`, a verified or explicitly supplied `model_id`, `lifecycle`, and `binding`. A registered device may have no binding while verification is pending. A non-null binding references either an operator binding or verified unique hardware evidence via its opaque `evidence_id`. Evidence IDs are unique among live bindings in the installation, regardless of binding kind. Runtime lookup must revalidate the evidence and endpoint before sending. A host, label, or matching model does not establish identity. Unknown binding, changed endpoint, and unavailable device observations stay separate from the persisted device identity. Preserve existing endpoint configuration and credential references in their established stores. The registry stores no address, observed state, raw hardware identifier, credential, or command.

Retirement retains the device ID and model as a `tombstoned` record, clears any live binding, and reserves the ID permanently. Historical provenance and queued-work reconciliation are handled separately. Aliases may retain a tombstoned device reference for correct error reporting. Never make that alias or the retired ID point at a replacement device.

### Defaults and aliases

A non-null default must name a device in this installation, including a tombstone when preserving a retired default. Null records that no default is configured. A valid bound and available default resolves to its persisted identity, subject to all later command guards. A tombstone returns `default_device_tombstoned`. A missing default returns `default_device_unavailable`. A registered default with absent or unverified binding returns `binding_unverified`, and a known bound default observed offline returns `default_device_unavailable`. Never choose another device on any of these failures.

Legacy aliases use a namespace, an exact `external_id`, the owning `device_id`, and a stable `target_id` in that namespace's collection. Preserve the original external string without folding case, removing punctuation, applying the new ID grammar, or recoding it into a topology ID. The registry maps an existing client ID to a target, while that client's existing ID and route contract remain intact. The alias target must exist in the same installation's atomic generation. A foreign installation, unknown owner, conflicting alias, or missing target prevents publication. Existing globally unscoped legacy calls use only the configured default under the same authority and binding checks.

### Validation layers

The JSON Schema validates closed object shape, version, lexical formats and tombstone binding rules. The registry loader then checks uniqueness of device IDs, active binding evidence and namespace/external-ID pairs, validates all local references, and validates alias targets against the same generation of versioned data. Exact repeated objects are also rejected by schema where the array uses unique items.

Validate semantic errors in this order for deterministic failures in the fixture examples.

1. Duplicate device ID (`duplicate_device_id`) or binding evidence (`duplicate_binding_evidence`).
2. Default points outside the registry (`unknown_default_device`).
3. Duplicate alias key (`duplicate_legacy_alias`).
4. Alias owner not in this registry (`unknown_alias_device`) or alias target absent from the same installation and generation (`unknown_alias_target`).

A schema or semantic error prevents startup writes for the affected installation. Its existing committed generation, original default and data remain available for recovery. Missing or ambiguous bindings on one affected device do not revoke independent verified devices. Unknown versions are never downgraded or overwritten.

## Migration publication and recovery

Reuse the existing [versioned persistence](../../src/hub/persistence/migrations.py) and [startup conflict checks](../../src/hub/persistence/startup.py). A successful per-file write does not make a multi-file migration atomic. This contract requires a single durable activation of a complete validated generation, while leaving the precise storage mechanism to P2.

1. Acquire exclusive ownership for this installation and read the authoritative original version and non-secret snapshot identity. Gather the existing immutable IDs, aliases, default, references and preserved legacy behavior. Refuse ambiguous or conflicting inputs before replacing any active data.
2. Prepare a distinct inactive generation containing the new registry, rewritten references, and the matching migration marker. Validate all cross-file references, original default, existing external IDs, credential references and binding evidence. An existing legacy default stays on its original identity even if unavailable. Never substitute a model or endpoint match. Keep the previous active generation recoverable through verification.
3. Durably activate that complete generation in one publish step after verifying the expected previous generation and source digest are still current. A registry snapshot's non-null marker contains its opaque `generation_id` and a lowercase SHA-256 `source_digest`. This digest represents a canonical non-secret source manifest with revision references. Sort the manifest records by name and the object keys by ASCII order, then hash compact UTF-8 JSON with no trailing newline. Use version references for protected stores. Never digest raw credential values as identity or include them in the contract vectors. Null denotes a starting registry with no completed migration marker.
4. After a crash before activation, the old generation remains authoritative, including if staging was written or unavailable. Quarantine or safely reconcile temporary state by positive evidence. After a crash or acknowledgement loss following activation, recover the committed marker, return the same generation on replay of the same source digest and preserve every allocated ID and alias. Changed source or an inconsistent marker holds for reconciliation rather than allocating new IDs or mixing generations.
5. Revalidate the current binding, authority and relevant journal before allowing device sends. Migration and recovery themselves issue zero device sends. Physical verification and later release evidence remain separate.

The fixture has structural and semantic registry cases, default resolution cases, a canonical synthetic source manifest and migration event cases. It contains no device addresses, raw credentials or production payloads. It treats revision references in the manifest as fictional version tokens. Exact independent review is required before this candidate becomes an authoritative interface or unblocks P2.
