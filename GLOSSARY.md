# Ubuntu Insights Server K8s Charm

The Juju charm that runs the Ubuntu Insights web and ingest services on Kubernetes.

## Language

### Charm architecture

**Delta handling**:
A charm style where each event handler acts on what the event that fired implies has changed, rather than on the observed state.
_Avoid_: Event-driven handling

**Holistic charm**:
The charm architecture in which every routed event leads into one **Reconcile** path, instead of per-event **Delta handling**.
_Avoid_: Reconciler charm

**Desired state**:
The workload configuration, files, ports, and relation data the charm should have, derived purely from current config, relations, storage, and leadership.

**Reconcile**:
The single path that observes the current state and moves the unit toward the **Desired state**, regardless of which event fired. The opposite of **Delta handling**.
_Avoid_: Holistic handler, main hook (holistic names the architecture; reconcile is what its single path does)

**Migrated version**:
The workload version whose database migrations the leader last ran successfully, recorded in the database those migrations ran against. A unit that does not run the migrations itself starts the ingest service only when the Migrated version is the workload version it runs.
_Avoid_: Migration key, success key

Unit status uses the standard Juju/ops meanings (maintenance, waiting, blocked, active); this charm defines no status vocabulary of its own.
