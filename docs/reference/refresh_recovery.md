# Recovery after a failed ordinary refresh

For ordinary native runs with PostgreSQL state, SQLMesh invalidates completion coverage before a time-range model performs a nontransactional DELETE/INSERT replacement. Invalidation commits in its own state transaction. A persistence error or uncertain acknowledgment prevents that evaluation from starting. Materialization and blocking audits must succeed before SQLMesh publishes completion again; nonblocking audits retain their normal behavior.

If an older covered date is deleted and its replacement fails, that date remains missing in state. A later successful batch retains its coverage. The next run at the same cutoff schedules the missing upstream interval before its dependent work. Plans, explicit restatements, promotion, atomic warehouse adapters and staged replacement paths retain their separate contracts.

This path supports PostgreSQL state and a compatible HTTP state server exposing the ordinary refresh operation. Other state backends retain their existing behavior and do not provide this recovery guarantee. The direct operation refuses caller-owned transactions; an HTTP client refuses an unknown operation or an unrecognized acknowledgment.

PostgreSQL interval writers use a short state-table write lock for allocation and compaction. The lock is released at state commit, before warehouse evaluation or audits. `created_ts` is an ordering value: it is at least the observed wall time and greater than earlier relevant production or shared-development events. `last_altered_ts` retains its existing metadata meaning. Compaction of entirely missing coverage still discards metadata-only history.

Use a coordinated runtime and state-server upgrade, including interval writers and janitor processes. Schema and major/minor version checks do not fence an older patch-level writer or an already running context. This change provides no guarantee for mixed legacy writers or raw state-table mutations.

A submitting client can die while a remote warehouse query is still running, and an error can leave query completion uncertain. This change does not fence such queries, serialize warehouse writes across all clients, or make every overlapping retry safe. Its recovery guarantee concerns confirmed terminal replacement failures under compatible state-writer behavior.
