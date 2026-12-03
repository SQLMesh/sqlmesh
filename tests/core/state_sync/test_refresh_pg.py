# SPDX-License-Identifier: Apache-2.0
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from threading import Event
import pytest
from sqlmesh.core.config import Config, load_config_from_paths
from sqlmesh.core.dialect import parse_one
from sqlmesh.core.engine_adapter import create_engine_adapter
from sqlmesh.core.model import SqlModel
from sqlmesh.core.snapshot import Snapshot, SnapshotIntervals, SnapshotChangeCategory
from sqlmesh.core.state_sync import EngineAdapterStateSync
from sqlmesh.core.state_sync.cache import CachingStateSync
from sqlmesh.utils import random_id
from sqlmesh.utils.date import to_timestamp
from sqlmesh.utils.errors import SQLMeshError

pytestmark = [pytest.mark.docker, pytest.mark.postgres]
DAY = (to_timestamp("2026-11-05"), to_timestamp("2026-11-06"))


@pytest.fixture
def refresh_state(tmp_path):
    # Use the same disposable service configuration as make postgres-test. Missing
    # configuration or an unavailable service must fail this selected CI suite.
    config = load_config_from_paths(
        Config,
        project_paths=[Path(__file__).parents[1] / "engine_adapter/integration/config.yaml"],
        personal_paths=[],
        variables={"tmp_path": str(tmp_path)},
    )
    adapter = config.gateways["inttest_postgres"].connection.create_engine_adapter()
    schema = "refresh_" + random_id()
    state = EngineAdapterStateSync(adapter, schema=schema, cache_dir=tmp_path)
    state.migrate()
    model = SqlModel(name="repro.upstream", query=parse_one("SELECT 1 AS id"))
    snapshot = Snapshot.from_node(model, nodes={model.fqn: model}, version="v")
    snapshot.change_category = SnapshotChangeCategory.BREAKING
    state.push_snapshots([snapshot])
    try:
        yield state, snapshot
    finally:
        adapter.drop_schema(schema, cascade=True)
        state.close()


def read(state, snapshot):
    return state.get_snapshots([snapshot])[snapshot.snapshot_id]


@pytest.mark.parametrize(
    "remove_clock,repair_clock", [(2000, 3000), (2000, 2000), (500, 600), (2000, 1500)]
)
def test_refresh_order_metadata(refresh_state, mocker, remove_clock, repair_clock):
    state, snapshot = refresh_state
    clock = [1000]
    mocker.patch("sqlmesh.core.state_sync.db.interval.now_timestamp", side_effect=lambda: clock[0])
    state.add_interval(snapshot, "2026-11-04", "2026-11-06", last_altered_ts=77)
    clock[0] = remove_clock
    state.invalidate_interval_for_refresh(snapshot, DAY)
    assert read(state, snapshot).intervals == [
        (to_timestamp("2026-11-04"), DAY[0]),
        (DAY[1], to_timestamp("2026-11-07")),
    ]
    clock[0] = repair_clock
    state.add_interval(snapshot, "2026-11-05", "2026-11-05", last_altered_ts=50)
    assert read(state, snapshot).intervals == [
        (to_timestamp("2026-11-04"), to_timestamp("2026-11-07"))
    ]
    assert read(state, snapshot).last_altered_ts == 77
    state.compact_intervals()
    assert read(state, snapshot).last_altered_ts == 77


def test_pending_backward_repair(refresh_state, mocker):
    state, snapshot = refresh_state
    mocker.patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=2000)
    state.add_interval(snapshot, "2026-11-05", "2026-11-05")
    pending = SnapshotIntervals(
        name=snapshot.name,
        identifier=snapshot.identifier,
        version=snapshot.version,
        dev_version=snapshot.dev_version,
        pending_restatement_intervals=[DAY],
    )
    state.add_snapshots_intervals([pending])
    mocker.patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=500)
    state.invalidate_interval_for_refresh(snapshot, DAY)
    assert read(state, snapshot).pending_restatement_intervals == [DAY]
    state.add_interval(snapshot, "2026-11-05", "2026-11-05")
    assert read(state, snapshot).pending_restatement_intervals == []
    state.compact_intervals()
    assert read(state, snapshot).intervals == [DAY]


def test_owner_refusal(refresh_state):
    state, snapshot = refresh_state
    state.add_interval(snapshot, "2026-11-05", "2026-11-05")
    with state.engine_adapter.transaction():
        with pytest.raises(SQLMeshError, match="caller-owned"):
            state.invalidate_interval_for_refresh(snapshot, DAY)
    connection = state.engine_adapter._connection_pool.get()
    connection.autocommit = False
    connection.cursor().execute("SELECT 1")
    with pytest.raises(SQLMeshError, match="caller-owned"):
        state.invalidate_interval_for_refresh(snapshot, DAY)
    assert connection.get_transaction_status() == 2
    connection.rollback()
    connection.autocommit = True
    assert read(state, snapshot).intervals == [DAY]


def test_commit_failure(refresh_state, mocker):
    state, snapshot = refresh_state
    state.add_interval(snapshot, "2026-11-05", "2026-11-05")
    pool = state.engine_adapter._connection_pool
    original = pool.commit

    def fail():
        pool.rollback()
        raise RuntimeError("commit failed")

    mocker.patch.object(pool, "commit", side_effect=fail)
    with pytest.raises(RuntimeError, match="commit failed"):
        state.invalidate_interval_for_refresh(snapshot, DAY)
    mocker.patch.object(pool, "commit", side_effect=original)
    assert read(state, snapshot).intervals == [DAY]


def test_shared_cache(refresh_state):
    state, snapshot = refresh_state
    model = SqlModel(name="repro.upstream", query=parse_one("SELECT 2 AS id"))
    other = Snapshot.from_node(model, nodes={model.fqn: model}, version="v")
    other.dev_version_ = snapshot.dev_version
    state.push_snapshots([other])
    state.add_interval(snapshot, "2026-11-05", "2026-11-05")
    state.add_interval(other, "2026-11-05", "2026-11-05", is_dev=True)
    cache = CachingStateSync(state)
    cache.get_snapshots([snapshot, other])
    cache.invalidate_interval_for_refresh(snapshot, DAY)
    assert not cache.snapshot_cache
    for hydrated in cache.get_snapshots([snapshot, other]).values():
        assert hydrated.intervals == []
        assert hydrated.dev_intervals == [DAY]
    cache.invalidate_interval_for_refresh(snapshot, DAY, is_dev=True)
    for hydrated in cache.get_snapshots([snapshot, other]).values():
        assert hydrated.dev_intervals == []


def test_compaction_lock_before_read(refresh_state, mocker):
    state, snapshot = refresh_state
    state.add_interval(snapshot, "2026-11-05", "2026-11-05")
    captured, release = Event(), Event()
    push = state.interval_state._push_snapshot_intervals

    def paused(*args, **kwargs):
        captured.set()
        assert release.wait(10)
        return push(*args, **kwargs)

    mocker.patch.object(state.interval_state, "_push_snapshot_intervals", side_effect=paused)
    with ThreadPoolExecutor(max_workers=2) as executor:
        compact = executor.submit(state.compact_intervals)
        assert captured.wait(10)
        invalidation = executor.submit(state.invalidate_interval_for_refresh, snapshot, DAY)
        try:
            with pytest.raises(TimeoutError):
                invalidation.result(timeout=0.1)
        finally:
            release.set()
        compact.result(timeout=10)
        invalidation.result(timeout=10)
    assert read(state, snapshot).intervals == []


def test_normalized_bounds_and_empty_metadata_limit(refresh_state):
    state, snapshot = refresh_state
    state.add_interval(snapshot, "2026-11-05", "2026-11-05", last_altered_ts=77)
    with pytest.raises(SQLMeshError, match="normalized"):
        state.invalidate_interval_for_refresh(snapshot, (DAY[0] + 1, DAY[1]))
    assert read(state, snapshot).intervals == [DAY]
    state.invalidate_interval_for_refresh(snapshot, DAY)
    state.add_interval(snapshot, "2026-11-05", "2026-11-05", last_altered_ts=50)
    assert read(state, snapshot).last_altered_ts == 77
    # Existing append-removal control: wholly missing compaction loses metadata history.
    state.remove_intervals([(snapshot, DAY)], remove_shared_versions=True)
    state.compact_intervals()
    state.add_interval(snapshot, "2026-11-05", "2026-11-05", last_altered_ts=50)
    assert read(state, snapshot).last_altered_ts == 50


def test_shared_dev_across_production_versions_and_pending(refresh_state, mocker):
    state, snapshot = refresh_state
    model = SqlModel(name="repro.upstream", query=parse_one("SELECT 3 AS id"))
    other = Snapshot.from_node(model, nodes={model.fqn: model}, version="other_version")
    other.dev_version_ = snapshot.dev_version
    state.push_snapshots([other])
    state.add_interval(snapshot, "2026-11-05", "2026-11-05", is_dev=True)
    state.add_interval(other, "2026-11-05", "2026-11-05", is_dev=True)
    pending = SnapshotIntervals(
        name=snapshot.name,
        identifier=snapshot.identifier,
        version=snapshot.version,
        dev_version=snapshot.dev_version,
        pending_restatement_intervals=[DAY],
    )
    state.add_snapshots_intervals([pending])
    mocker.patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=500)
    state.invalidate_interval_for_refresh(snapshot, DAY, is_dev=True)
    for hydrated in state.get_snapshots([snapshot, other]).values():
        assert hydrated.dev_intervals == []
    state.add_interval(other, "2026-11-05", "2026-11-05", is_dev=True)
    assert read(state, snapshot).pending_restatement_intervals == [DAY]
    assert read(state, other).dev_intervals == [DAY]


def test_batched_import_and_restart(refresh_state, tmp_path, mocker):
    from sqlmesh.core.snapshot import SnapshotChangeCategory

    state, snapshot = refresh_state
    snapshot.change_category = SnapshotChangeCategory.BREAKING
    state.snapshot_state.push_snapshots([snapshot], overwrite=True)
    state.add_interval(snapshot, "2026-11-05", "2026-11-05", last_altered_ts=77)
    state.invalidate_interval_for_refresh(snapshot, DAY)
    mocker.patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=500)
    state.add_interval(snapshot, "2026-11-05", "2026-11-05", last_altered_ts=50)
    from sqlmesh.core.environment import Environment

    state.promote(
        Environment(
            name="prod", snapshots=[snapshot.table_info], start_at="2026-11-01", plan_id="fixture"
        )
    )
    from sqlmesh.core.state_sync.export_import import export_state, import_state

    exported = tmp_path / "state.json"
    export_state(state, exported)
    import_state(state, exported, clear=False)
    assert read(state, snapshot).intervals == [DAY]
    import_state(state, exported, clear=True)
    assert read(state, snapshot).intervals == [DAY]
    restarted = EngineAdapterStateSync(
        state.engine_adapter,
        schema=state.interval_state.intervals_table.db,
        cache_dir=tmp_path / "restart",
    )
    assert read(restarted, snapshot).intervals == [DAY]
    restarted.compact_intervals()
    assert read(restarted, snapshot).last_altered_ts == 77


def test_postgres_atomic_warehouse_control(refresh_state, mocker):
    from sqlglot import exp
    from sqlmesh.core.engine_adapter.shared import SourceQuery

    state, snapshot = refresh_state
    adapter = state.engine_adapter
    table = exp.table_("atomic_rows", db=state.interval_state.intervals_table.db)
    columns = {"ds": exp.DataType.build("date"), "id": exp.DataType.build("int")}
    adapter.create_table(table, columns)
    adapter.execute(f"INSERT INTO {table.sql()} VALUES (DATE '2026-11-05', 5)")
    state.add_interval(snapshot, "2026-11-05", "2026-11-05")
    assert adapter.requires_refresh_invalidation(table) is False
    observed = []
    original = adapter._insert_append_query

    def insert(*args, **kwargs):
        observed.append(adapter.fetchone(exp.select(exp.func("COUNT", exp.Star())).from_(table))[0])
        return original(*args, **kwargs)

    mocker.patch.object(adapter, "_insert_append_query", side_effect=insert)
    query = parse_one("SELECT DATE '2026-11-05' AS ds, CAST('invalid_item233' AS INTEGER) AS id")
    with pytest.raises(Exception):
        adapter._insert_overwrite_by_condition(
            table,
            [SourceQuery(query_factory=lambda: query)],
            columns,
            where=exp.column("ds").eq(exp.cast(exp.Literal.string("2026-11-05"), "date")),
        )
    assert observed == [0]
    assert adapter.fetchall(exp.select("id").from_(table)) == [(5,)]
    assert read(state, snapshot).intervals == [DAY]


@pytest.mark.parametrize("failure", ["tracked_owner", "commit", "uncertain_ack"])
def test_scheduler_denies_materialization_before_invalidation_ack(refresh_state, mocker, failure):
    from sqlmesh.core.model import IncrementalByTimeRangeKind
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot import DeployabilityIndex
    from sqlmesh.core.snapshot.evaluator import SnapshotEvaluator
    import duckdb

    state, _ = refresh_state
    model = SqlModel(
        name="repro.refresh_gate",
        kind=IncrementalByTimeRangeKind(time_column="ds"),
        query=parse_one("SELECT CAST('2026-11-05' AS DATE) AS ds, 1 AS id"),
    )
    snapshot = Snapshot.from_node(model, nodes={model.fqn: model}, version="gate")
    snapshot.change_category = SnapshotChangeCategory.BREAKING
    state.push_snapshots([snapshot])
    state.add_interval(snapshot, "2026-11-05", "2026-11-05")
    warehouse = create_engine_adapter(lambda: duckdb.connect(), "duckdb")
    evaluator = SnapshotEvaluator(warehouse)
    materialize = mocker.patch.object(evaluator, "evaluate")
    scheduler = Scheduler([snapshot], evaluator, state, default_catalog=None)
    try:
        if failure in ("commit", "uncertain_ack"):
            pool = state.engine_adapter._connection_pool
            commit = pool.commit

            def fail_commit():
                if failure == "uncertain_ack":
                    commit()
                else:
                    pool.rollback()
                raise RuntimeError("failed invalidation commit acknowledgment")

            mocker.patch.object(pool, "commit", side_effect=fail_commit)
            with pytest.raises(RuntimeError, match="commit"):
                scheduler.evaluate(
                    snapshot,
                    DAY[0],
                    DAY[1],
                    DAY[1],
                    DeployabilityIndex.all_deployable(),
                    0,
                    target_table_exists=True,
                    invalidate_refresh=True,
                )
        else:
            with state.engine_adapter.transaction():
                with pytest.raises(SQLMeshError, match="caller-owned"):
                    scheduler.evaluate(
                        snapshot,
                        DAY[0],
                        DAY[1],
                        DAY[1],
                        DeployabilityIndex.all_deployable(),
                        0,
                        target_table_exists=True,
                        invalidate_refresh=True,
                    )
        materialize.assert_not_called()
        mocker.stopall()
        assert read(state, snapshot).intervals == ([] if failure == "uncertain_ack" else [DAY])
    finally:
        evaluator.close()


def test_ordinary_run_repairs_failed_refresh_with_simulated_insert_failure(
    refresh_state, tmp_path, mocker
):
    """Real PG state and native scheduler/evaluator; injected DuckDB INSERT failure."""
    import duckdb
    from sqlglot import exp
    from sqlmesh.core.environment import EnvironmentNamingInfo
    from sqlmesh.core.model import IncrementalByTimeRangeKind
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot import DeployabilityIndex
    from sqlmesh.core.snapshot.evaluator import SnapshotEvaluator
    from sqlmesh.utils import CompletionStatus

    state, _ = refresh_state
    upstream_model = SqlModel(
        name="recovery.upstream",
        start="2026-11-01",
        kind=IncrementalByTimeRangeKind(time_column="ds", batch_size=1, lookback=1),
        query=parse_one(
            "SELECT CAST(ds AS DATE) AS ds, id FROM (VALUES "
            "('2026-11-01',1),('2026-11-02',2),('2026-11-03',3),"
            "('2026-11-04',4),('2026-11-05',5),('2026-11-06',6)) AS src(ds,id) "
            "WHERE CAST(ds AS DATE) BETWEEN @start_ds AND @end_ds"
        ),
    )
    downstream_model = SqlModel(
        name="recovery.downstream",
        start="2026-11-01",
        kind=IncrementalByTimeRangeKind(time_column="ds", batch_size=2, lookback=5),
        query=parse_one(
            "SELECT ds, id FROM recovery.upstream WHERE ds BETWEEN @start_ds AND @end_ds"
        ),
    )
    nodes = {model.fqn: model for model in (upstream_model, downstream_model)}
    upstream, downstream = snapshots = [
        Snapshot.from_node(model, nodes=nodes, version="recovery")
        for model in (upstream_model, downstream_model)
    ]
    for snapshot in snapshots:
        snapshot.change_category = SnapshotChangeCategory.BREAKING
    state.push_snapshots(snapshots)
    warehouse = create_engine_adapter(
        lambda: duckdb.connect(str(tmp_path / "warehouse.db")), "duckdb", multithreaded=True
    )
    evaluator = SnapshotEvaluator(warehouse)
    deployability = DeployabilityIndex.all_deployable()
    scheduler = Scheduler(snapshots, evaluator, state, default_catalog=None, max_workers=2)
    events = []
    insert = type(warehouse)._insert_append_query

    evaluate = scheduler.evaluate

    def observe_evaluate(snapshot, *args, **kwargs):
        events.append(snapshot.snapshot_id)
        return evaluate(snapshot, *args, **kwargs)

    def rows(snapshot):
        return warehouse.fetchall(f"SELECT id FROM {snapshot.table_name()} ORDER BY id")

    def run(cutoff):
        return scheduler.run(
            EnvironmentNamingInfo(name="prod"),
            start=to_timestamp("2026-11-01"),
            end=to_timestamp(cutoff),
            execution_time=to_timestamp(cutoff),
        )

    try:
        warehouse.create_schema("sqlmesh__recovery")
        evaluator.create(snapshots, {s.snapshot_id: s for s in snapshots}, deployability)
        assert run("2026-11-06") == CompletionStatus.SUCCESS
        assert rows(upstream) == rows(downstream) == [(i,) for i in range(1, 6)]
        assert warehouse.requires_refresh_invalidation(upstream.table_name()) is True

        def fail_insert(adapter, table, query, *args, **kwargs):
            if exp.to_table(table).name == exp.to_table(upstream.table_name()).name:
                if any(row[1] == 5 for row in adapter.fetchall(query)):
                    # The native DELETE has already returned and the old date is gone.
                    assert rows(upstream) == [(i,) for i in range(1, 5)]
                    raise RuntimeError("simulated replacement INSERT failure after DELETE")
            return insert(adapter, table, query, *args, **kwargs)

        failure = mocker.patch.object(type(warehouse), "_insert_append_query", new=fail_insert)
        assert run("2026-11-07") == CompletionStatus.FAILURE
        mocker.stop(failure)
        # A later batch succeeded, but must not certify the failed, previously covered date.
        assert rows(upstream) == [(i,) for i in (1, 2, 3, 4, 6)]
        assert read(state, upstream).intervals == [
            (to_timestamp("2026-11-01"), DAY[0]),
            (DAY[1], to_timestamp("2026-11-07")),
        ]
        state.compact_intervals()
        assert read(state, upstream).intervals == [
            (to_timestamp("2026-11-01"), DAY[0]),
            (DAY[1], to_timestamp("2026-11-07")),
        ]
        mocker.patch.object(scheduler, "evaluate", side_effect=observe_evaluate)
        assert run("2026-11-07") == CompletionStatus.SUCCESS
        assert events[0] == upstream.snapshot_id
        assert downstream.snapshot_id in events[1:]
        assert rows(upstream) == rows(downstream) == [(i,) for i in range(1, 7)]
        events.clear()
        assert run("2026-11-07") == CompletionStatus.NOTHING_TO_DO
        assert events == []
    finally:
        evaluator.close()


@pytest.mark.parametrize("blocking", [True, False])
def test_ordinary_run_refresh_audit_certification(refresh_state, tmp_path, blocking):
    """Replacement must pass blocking audits before PG coverage can be certified."""
    import duckdb
    from sqlmesh.core.audit import ModelAudit
    from sqlmesh.core.environment import EnvironmentNamingInfo
    from sqlmesh.core.model import IncrementalByTimeRangeKind
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot import DeployabilityIndex
    from sqlmesh.core.snapshot.evaluator import SnapshotEvaluator
    from sqlmesh.utils import CompletionStatus

    state, _ = refresh_state
    audit = ModelAudit(
        name="positive_id",
        query="SELECT id FROM @this_model WHERE id < 0",
        blocking=blocking,
    )
    model = SqlModel(
        name="recovery.audited",
        start="2026-11-04",
        kind=IncrementalByTimeRangeKind(time_column="ds", batch_size=1, lookback=1),
        query=parse_one("SELECT ds, id FROM audit_source WHERE ds BETWEEN @start_ds AND @end_ds"),
        audits=[(audit.name, {})],
        audit_definitions={audit.name: audit},
    )
    snapshot = Snapshot.from_node(model, nodes={model.fqn: model}, version="audit_recovery")
    snapshot.change_category = SnapshotChangeCategory.BREAKING
    state.push_snapshots([snapshot])
    warehouse = create_engine_adapter(
        lambda: duckdb.connect(str(tmp_path / "warehouse.db")), "duckdb", multithreaded=True
    )
    evaluator = SnapshotEvaluator(warehouse)
    scheduler = Scheduler([snapshot], evaluator, state, default_catalog=None, max_workers=1)
    start = to_timestamp("2026-11-04")
    cutoff = to_timestamp("2026-11-07")

    def run(end):
        return scheduler.run(
            EnvironmentNamingInfo(name="prod"), start=start, end=end, execution_time=end
        )

    def rows():
        return warehouse.fetchall(f"SELECT id FROM {snapshot.table_name()} ORDER BY ds")

    try:
        warehouse.execute("CREATE TABLE audit_source (ds DATE, id INTEGER)")
        warehouse.execute(
            "INSERT INTO audit_source VALUES "
            "(DATE '2026-11-04', 4), (DATE '2026-11-05', 5), (DATE '2026-11-06', 6)"
        )
        warehouse.create_schema("sqlmesh__recovery")
        evaluator.create(
            [snapshot], {snapshot.snapshot_id: snapshot}, DeployabilityIndex.all_deployable()
        )
        assert warehouse.requires_refresh_invalidation(snapshot.table_name()) is True
        assert run(DAY[1]) == CompletionStatus.SUCCESS
        assert rows() == [(4,), (5,)]
        assert read(state, snapshot).intervals == [(start, DAY[1])]

        # The lookback replaces an already completed day with data that fails a real audit.
        warehouse.execute("UPDATE audit_source SET id = -5 WHERE ds = DATE '2026-11-05'")
        assert run(cutoff) == (CompletionStatus.FAILURE if blocking else CompletionStatus.SUCCESS)
        assert rows() == [(4,), (-5,), (6,)]
        expected = [(start, DAY[0]), (DAY[1], cutoff)] if blocking else [(start, cutoff)]
        assert read(state, snapshot).intervals == expected
        state.compact_intervals()
        assert read(state, snapshot).intervals == expected

        if blocking:
            warehouse.execute("UPDATE audit_source SET id = 5 WHERE ds = DATE '2026-11-05'")
            assert run(cutoff) == CompletionStatus.SUCCESS
            assert rows() == [(4,), (5,), (6,)]
            assert read(state, snapshot).intervals == [(start, cutoff)]
            state.compact_intervals()
            assert read(state, snapshot).intervals == [(start, cutoff)]

        assert run(cutoff) == CompletionStatus.NOTHING_TO_DO
    finally:
        evaluator.close()


@pytest.mark.parametrize("count", [1, 10000])
def test_allocator_query_bound_repeated_target(refresh_state, mocker, count):
    state, snapshot = refresh_state
    queries = []
    execute = state.engine_adapter.execute

    def capture(query, *args, **kwargs):
        sql = query if isinstance(query, str) else query.sql(dialect="postgres")
        if "MAX(created_ts)" in sql:
            queries.append(sql)
        return execute(query, *args, **kwargs)

    mocker.patch.object(state.engine_adapter, "execute", side_effect=capture)
    state.interval_state.add_snapshots_intervals(
        [
            SnapshotIntervals(
                name=snapshot.name,
                identifier=snapshot.identifier,
                version=snapshot.version,
                dev_version=snapshot.dev_version,
                intervals=[(10000 + i * 2, 10001 + i * 2) for i in range(count)],
            )
        ]
    )
    assert queries
    assert max(len(query.encode()) for query in queries) < 1024
    assert len(queries) <= 2


def test_allocator_query_bound_many_targets(refresh_state, mocker):
    state, _ = refresh_state
    size = state.interval_state.SNAPSHOT_BATCH_SIZE
    snapshots = [
        SnapshotIntervals(
            name=f"allocator_{i:04}",
            identifier="i",
            version="v",
            dev_version="d",
            intervals=[(10000, 10001)],
        )
        for i in range(size + 1)
    ]
    state.interval_state.add_snapshots_intervals(snapshots)
    queries = []
    execute = state.engine_adapter.execute

    def capture(query, *args, **kwargs):
        sql = query if isinstance(query, str) else query.sql(dialect="postgres")
        if "MAX(created_ts)" in sql:
            queries.append(sql)
        return execute(query, *args, **kwargs)

    mocker.patch.object(state.engine_adapter, "execute", side_effect=capture)
    mocker.patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=1)
    state.interval_state.add_snapshots_intervals(snapshots)
    assert len(queries) == 4
    assert max(len(query.encode()) for query in queries) < 100000
    rows = state.engine_adapter.fetchall(
        f"SELECT name, MIN(created_ts), MAX(created_ts), COUNT(*) "
        f"FROM {state.interval_state.intervals_table.sql(dialect='postgres')} GROUP BY name"
    )
    assert len(rows) == size + 1
    assert all(end == start + 1 and count == 2 for _, start, end, count in rows)


def test_allocator_cross_batch_shared_histories(refresh_state, mocker):
    state, snapshot = refresh_state
    from sqlmesh.core.snapshot import SnapshotNameVersion

    mocker.patch.object(state.interval_state, "SNAPSHOT_BATCH_SIZE", 1)
    mocker.patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=9000)
    first = SnapshotIntervals(
        name=snapshot.name, identifier="first", version="a", dev_version="z", intervals=[DAY]
    )
    state.interval_state.add_snapshots_intervals([first])
    mocker.patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=8000)
    second = SnapshotIntervals(
        name=snapshot.name, identifier="second", version="z", dev_version="a", dev_intervals=[DAY]
    )
    state.interval_state.add_snapshots_intervals([second])
    mocker.patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=500)
    incoming = [
        SnapshotIntervals(
            name=snapshot.name, identifier="repair", version="a", dev_version="a", intervals=[DAY]
        ),
        SnapshotIntervals(
            name=snapshot.name,
            identifier="other",
            version="z",
            dev_version="z",
            dev_intervals=[DAY],
        ),
        first.copy(update={"intervals": [], "pending_restatement_intervals": [DAY]}),
    ]
    state.interval_state.add_snapshots_intervals(incoming)
    table = state.interval_state.intervals_table.sql(dialect="postgres")
    rows = state.engine_adapter.fetchall(
        f"SELECT created_ts FROM {table} WHERE identifier IN ('repair', 'other')"
    )
    assert len(rows) == 2 and all(clock > 9000 for (clock,) in rows)
    selected = [SnapshotNameVersion(name=snapshot.name, version="a")]
    assert any(
        row.pending_restatement_intervals == [DAY]
        for row in state.interval_state.get_snapshot_intervals(selected)
    )
    mocker.patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=400)
    state.interval_state.add_snapshots_intervals([first])
    state.compact_intervals()
    hydrated = state.interval_state.get_snapshot_intervals(selected)
    assert all(not row.pending_restatement_intervals for row in hydrated)
    assert any(row.intervals == [DAY] for row in hydrated)
