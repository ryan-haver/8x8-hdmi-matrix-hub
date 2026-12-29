# Adding the registry to a working hub

## Backup and rollback

Stop all writers. Save a private copy of the complete data and Remote configuration
directories together, including the entire multi_matrix folder and SQLite files.
Keep the old executable and environment settings. Check that the copy can be read
before enabling multi-matrix control. The files can contain credentials.

To roll back before operating devices, stop the hub, preserve the failed upgrade
separately, restore the two directories together and start the previous build with
its previous settings. After any device activity, keep the newest journals and
occurrence history. Restoring a stale journal could clear a block or repeat a
schedule. Disable multi-matrix control and reconcile outstanding runs before a
restore. Never delete a pointer, generation or journal to force an import.

## Design

1. Leave the default single-matrix startup alone. When enabled, use the existing
   startup conflict checks and canonical catalogs. Take exclusive ownership of
   the installation before importing, before sessions, timers or requests.
2. Take a consistent snapshot. Preserve exact profile, scene, macro and shortcut
   IDs as aliases of a separate unverified legacy device. Keep Flic addresses,
   Remote settings, credentials, PINs and all editable content in their original
   stores. Use file version references for protected settings. Never infer a
   binding from an address or select the first configured matrix.
3. Seal a generation under `multi_matrix/registry`. Recheck the source at
   activation. Only ACTIVE.json publishes the import. Pin that generation and
   its seal in installation.json, upgrading that document from version 1 to
   version 2 in the same write. Older builds refuse this version. A missing
   registry in version 2 is damage. A crash before publication leaves the old files
   authoritative. If the acknowledgement was lost, reconcile against the
   unchanged source before pinning. Once pinned the import is historical.
   Normal legacy edits continue in their original catalogs and do not rerun it.
   On a first installation, `initial-import.json` holds just the generated
   installation ID across staging and retries. A failed import leaves the
   two journals and any acknowledgement of missing records untouched. The hub
   writes the first installation document after both journals are ready, then
   removes the temporary ID. Include any pending file in a stopped backup.
4. Save the current device records and retired IDs with the setup in the same
   atomic installation.json replacement. Validate that registry against the
   sealed aliases and the setup before using it. Never revive a retired ID.
   The operator's setup supplies the binding reference. Recheck the actual unit
   in the session before a send. Legacy control keeps its original API and
   connection. An imported alias grants no shared-scene command authority.
5. Fail closed on a missing or inconsistent pinned generation, a conflicting
   source during activation or missing records. Keep the single-matrix hub
   available. Migration itself contacts no device. Process interruption tests
   cannot establish power-loss durability or physical identity.
