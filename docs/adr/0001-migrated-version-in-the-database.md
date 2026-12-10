# The Migrated version is recorded in the database, and migrations use the peer relation only as a doorbell

The leader records the **Migrated version** in the database it migrated, in a charm-owned schema (`ubuntu_insights_charm.migrated_version`), and a non-leader unit starts the ingest service only when that record equals its own workload version. Keeping the record in the peer relation's application data let it outlive the database it described: after the app was re-related to a fresh database, or the database was restored from an older backup, non-leaders started ingest against an unmigrated schema. For migrations, the peer relation now serves only to wake the other units: after every successful migration the leader writes a fresh UUID to its own unit databag, which fires `relation-changed` on the other units but not on the leader, so it cannot loop. No unit reads that value.

## Considered Options

- **Migrated version in peer application data** (the previous design): it outlives the database it describes, which was the bug.
- **Derive "migrated" from goose's `goose_db_version`**: no new table, but it couples the charm to how the workload runs its migrations rather than to the workload version.
- **A table in the `public` schema**: a separate schema isolates the charm's bookkeeping from the workload's tables and migrations.
- **ops custom events as the wake-up**: they only run inside the emitting unit's dispatch, so they cannot reach other units. Pebble notices are per-unit too, and `secret-changed` only reaches units already tracking the secret.
- **Doorbell in peer application data**: Juju also fires the leader's own `relation-changed` for its peer app-data writes, so ringing on every migration would loop. Ringing only when the record changed avoided the loop, but missed the ring after a hook failed and was retried, because the record had already been committed.
- **Followers wait inside the hook** (the mediawiki-k8s pattern): this blocks the unit's hook queue while the leader migrates.

## Consequences

- Follower units reconcile once for every leader reconcile. That is accepted, because their reconcile is cheap and writes nothing.
- The charm never drops its schema, so a restored or re-related database carries its own Migrated version.
