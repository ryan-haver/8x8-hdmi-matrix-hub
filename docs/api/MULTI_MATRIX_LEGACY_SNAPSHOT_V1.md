# Saved-file snapshot v1

The multi-matrix migration needs one consistent view of a single-matrix installation's saved files. This snapshot provides that view and the source manifest described in the [registry contract](MULTI_MATRIX_REGISTRY_V1.md). The [vectors](../../tests/fixtures/multi_matrix/legacy_snapshot_v1.json) are part of it. The [runtime import](../planning/MULTI_MATRIX_UPGRADE.md) calls `src/hub/persistence/legacy_snapshot.py`.

The snapshot writes nothing, not even a lock file. It migrates nothing and does not decide which of two competing files wins.

## Files

Each file is named by its role and filename, in this order:

`config/profiles.json`, `config/cec_macros.json`, `config/scenes.json`, `data/scenes_v2.json`, `data/system_shortcuts.json`, `data/dashboard_layout.json`, `data/device_settings.json`, `data/flic_buttons.json`, `data/scenes.json`, `data/shortcuts.json`.

- The same filename under two roles is two files. When both roles are one directory, `scenes.json` is recorded once, as `config/scenes.json`.
- A missing file has no record. An installation without any of them gives a valid, empty snapshot.
- No other file is opened.

## Refusals

Any problem refuses the whole snapshot. Every problem is reported, by file and code and never with file content. The first matching code applies to a file.

| Code | Meaning |
| --- | --- |
| `unreadable` | The file cannot be read, is not a regular file, or lies behind a link that leads nowhere. |
| `invalid_json` | It is not UTF-8 JSON, repeats an object key, holds a number JSON does not allow, or holds half of a surrogate pair. |
| `unsupported_version` | Its `schema_version` is not a whole number from 0 to 2. |
| `invalid_records` | The existing validation for that file refuses it. |
| `changed_during_read` | It changed, appeared or vanished before the second read, also because a directory became another one. |

Every file is read, then every file is read again. The second read is compared only when the first found no problem.

## Revisions

A record's revision is the lowercase SHA-256 of the stored content in the registry contract's canonical JSON, with two differences.

- Every `passcode_hash`, at any depth, is replaced by whether one is set. Setting or removing a passcode changes the revision. Changing one to another does not, so a stored passcode cannot be guessed from a revision.
- The top-level `_runtime_imports` is left out. It holds digests of whole files, passcodes included.

## What the migration must add

- **Other stores.** The matrix address, the access PINs and the Remote settings are in files the snapshot does not open. The registry contract asks for version references to protected stores, so the migration must track changes to those itself.
- **Writers.** The snapshot does not stop the hub from saving afterwards, and a file that changes and changes back between the reads is not noticed. Activation must stop writers and read the manifest again.
- **Conflicts.** Two files that disagree, such as `shortcuts.json` and `system_shortcuts.json`, are both recorded. Ambiguous input still holds the migration.
