# SPDX-License-Identifier: Apache-2.0
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
import pytest
from sqlmesh.core.dialect import parse_one
from sqlmesh.core.engine_adapter import create_engine_adapter
from sqlmesh.core.model import SqlModel
from sqlmesh.core.snapshot import Snapshot, SnapshotIntervals, SnapshotChangeCategory
from sqlmesh.core.state_sync import EngineAdapterStateSync
from sqlmesh.core.state_sync.cache import CachingStateSync
from sqlmesh.utils import random_id
from sqlmesh.utils.date import to_timestamp
from sqlmesh.utils.errors import SQLMeshError

DSN = os.environ.get("SQLMESH_REFRESH_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL state")
DAY = (to_timestamp("2026-11-05"), to_timestamp("2026-11-06"))


@pytest.fixture
def refresh_state(tmp_path):
    import psycopg2

    adapter = create_engine_adapter(lambda: psycopg2.connect(DSN), "postgres", multithreaded=True)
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


@pytest.mark.parametrize("failure", ["tracked_owner", "commit"])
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
        if failure == "commit":
            pool = state.engine_adapter._connection_pool

            def fail_commit():
                pool.rollback()
                raise RuntimeError("failed invalidation commit")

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
