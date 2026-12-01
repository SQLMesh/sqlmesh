# Local failed-refresh protection

`run.protected_run` enables an experimental, restricted ordinary-run protocol. Before each batch rewrites data, SQLMesh commits interval removal in PostgreSQL state. Successful materialization and blocking audits restore coverage. A failed batch leaves missing coverage for the next native run, which repairs upstream models before downstream models. The same execution cutoff then becomes idle after recovery.

Implicit schemas and search-path resolution are unsupported for activation and protected runs. Admission uses the explicitly named state schema, regardless of the connection search path. Disabled clients retain implicit-schema support on unactivated state.

The option defaults to `false`. Setting it to `true` requires already activated state. It never activates state implicitly.

## Supported execution

This protocol requires the native built-in scheduler, PostgreSQL state with an explicit nonempty state schema, one persistent local DuckDB database, and `concurrent_tasks=1`. Runs target `prod` with `skip_janitor=True` and automatic upstream selection. All selected models and their dependencies must have deployed tables and use native SQL `INCREMENTAL_BY_TIME_RANGE` materialization. External model references can describe local source tables.

The first version refuses environment or model hooks, automatic restatement, Python models/macros/signals, custom materializations, self dependencies, additional model gateways, and connection connectors or custom properties. Plans, apply, migrations, reset, import/export, janitor, table creation, and direct Context evaluator writes are unsupported after activation. Bootstrap and deployment happen before activation. State transports without the admission capability refuse enabled runs; caching and delegating wrappers forward the capability.

SQL and its source dependencies must execute locally. Remote warehouses, arbitrary direct SQL/state writers, unsupported plugins, and unsynchronized access to a Context already running are outside the protocol. No protection is claimed for them.

## Explicit state transition

Normal migration adds nullable `protected_run` TEXT to `_versions`. NULL leaves the ordinary `_intervals` layout unactivated. Version updates preserve this metadata in the existing row.

The explicit `EngineAdapterStateSync.activate_protected_run` primitive atomically records protocol version and host/file identity and renames `_intervals` to `_ordered_intervals`. Activation has only been validated in private local fixtures. There is no automatic discovery of a safe activation point.

Cutover requires stopped legacy launchers, drained operations, isolated PostgreSQL credentials, and an isolated same-host DuckDB file. An empty advisory lock does not prove those conditions. Persisted host, canonical path, device, and inode are eligibility checks; they do not establish isolation.

The missing legacy interval name causes an already loaded old ordinary scheduler to fail its mandatory interval read before evaluation. This barrier does not stop old operations already beyond that read, old janitor/plans/custom evaluators, or actors able to recreate the table. Fresh client version validation complements the barrier. Compatible disabled clients refuse protected state at each run; malformed metadata, unsupported protocols, and inconsistent table layouts also refuse.

## Admission and persistence

One nonblocking PostgreSQL session advisory lock covers the actual database and state schema for the entire ordinary run. A process-wide barrier excludes cooperating same-process runs and nested admission. A separately constructed native DuckDB root connection retains the file lock until synchronous evaluation and cleanup finish, including when the PostgreSQL admission session is lost. The session is never reconnected or reacquired within a run.

Invalidation uses an adapter-owned state transaction. Tracked outer transactions and non-idle supported-driver connections refuse admission or invalidation; SQLMesh never commits an owner's transaction. Protection and version reads inspect native transaction ownership before any adapter metadata query. Untracked non-idle PostgreSQL transactions refuse without SQL or connection replacement; tracked nested transactions retain ordinary unactivated behavior. Failed or uncertain invalidation acknowledgment prevents warehouse evaluation. Lost or uncertain admission prevents new destruction and coverage publication. The local lifetime remains held while already executing synchronous work finishes. A timeout is not evidence that work has stopped.

Every protected interval append, including compaction output, allocates `max(wall_input, MAX(created_ts) + 1)` under the admitted serialized scope. One append batch retains native tie semantics for production, development, and pending intervals. `created_ts` is consequently a logical ordering value, not a reliable creation time. `last_altered_ts` and snapshot timestamps keep their native wall-clock meanings. Historical interval migrations and unknown direct consumers must be assessed before any wider contribution or adoption.

Compaction is atomic on the supported PostgreSQL state backend. Restart uses surviving records as the high-water mark. If compaction leaves no records, the order can reset because no earlier effective record survives. This is not global monotonicity. MAX/read/append does not exclude concurrent or legacy writers; admission and cutover provide the explicitly limited boundary.

Different hosts/files, direct administrative writes, raw transactions outside the supported driver checks, remote query fencing, and automatic recovery of interrupted activation acknowledgment are not supported. Any broader backend/client support requires a separate compatibility and lifetime proof.
