# SPDX-License-Identifier: Apache-2.0
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
import time
import os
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
    connection = config.gateways["inttest_postgres"].connection
    connection.port = int(os.getenv("SQLMESH_TEST_POSTGRES_PORT", connection.port))
    connection.host = os.getenv("SQLMESH_TEST_POSTGRES_HOST", connection.host)
    adapter = connection.create_engine_adapter()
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


@pytest.mark.parametrize("existing_day", [False, True])
def test_ordinary_timestamp_ms_load(refresh_state, tmp_path, existing_day):
    """An empty table and a new day both load through native DuckDB and PG state."""
    import duckdb
    from sqlglot import exp
    from sqlmesh.core.environment import EnvironmentNamingInfo
    from sqlmesh.core.model import IncrementalByTimeRangeKind
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot.evaluator import SnapshotEvaluator
    from sqlmesh.utils import CompletionStatus

    state, _ = refresh_state
    model = SqlModel(
        name="recovery.milliseconds",
        dialect="duckdb",
        start="2026-11-05",
        kind=IncrementalByTimeRangeKind(time_column="ds"),
        columns={
            "ds": exp.DataType.build("TIMESTAMP_MS", dialect="duckdb"),
            "id": exp.DataType.build("INT"),
        },
        query=parse_one("SELECT ds, id FROM timestamp_source"),
    )
    snapshot = Snapshot.from_node(model, nodes={model.fqn: model}, version="milliseconds")
    snapshot.change_category = SnapshotChangeCategory.BREAKING
    state.push_snapshots([snapshot])
    warehouse = create_engine_adapter(lambda: duckdb.connect(str(tmp_path / "ms.db")), "duckdb")
    evaluator = SnapshotEvaluator(warehouse)
    scheduler = Scheduler([snapshot], evaluator, state, default_catalog=None)
    try:
        warehouse.create_schema("sqlmesh__recovery")
        for table in ("timestamp_source", snapshot.table_name()):
            warehouse.create_table(table, model.columns_to_types_or_raise)
        if existing_day:
            warehouse.execute(
                f"INSERT INTO {snapshot.table_name()} VALUES ('2026-11-05 12:00:00.123', 5)"
            )
            state.add_interval(snapshot, "2026-11-05", "2026-11-05")
        day = "2026-11-06" if existing_day else "2026-11-05"
        warehouse.execute(f"INSERT INTO timestamp_source VALUES ('{day} 12:00:00.123', 6)")
        assert (
            scheduler.run(
                EnvironmentNamingInfo(name="prod"),
                start=day,
                end=day,
                execution_time="2026-11-08",
                ignore_cron=True,
                end_bounded=True,
            )
            == CompletionStatus.SUCCESS
        )
        assert warehouse.fetchall(f"SELECT id FROM {snapshot.table_name()} ORDER BY id") == (
            [(5,), (6,)] if existing_day else [(6,)]
        )
        assert read(state, snapshot).intervals == [
            (DAY[0], to_timestamp("2026-11-07") if existing_day else DAY[1])
        ]
    finally:
        evaluator.close()


@pytest.mark.parametrize(
    "data_type", ["TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP(3)", "TIMESTAMP", "TIMESTAMP_NS"]
)
def test_timestamp_refresh_half_open_failure(refresh_state, tmp_path, mocker, data_type):
    """A failed native DELETE/INSERT loses only the invalidated day, then repairs it."""
    import duckdb
    from sqlglot import exp
    from sqlmesh.core.environment import EnvironmentNamingInfo
    from sqlmesh.core.model import IncrementalByTimeRangeKind
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot.evaluator import SnapshotEvaluator
    from sqlmesh.utils import CompletionStatus

    state, _ = refresh_state
    model = SqlModel(
        name="recovery.half_open",
        dialect="duckdb",
        start="2026-11-04",
        kind=IncrementalByTimeRangeKind(time_column="ds"),
        columns={
            "ds": exp.DataType.build(data_type, dialect="duckdb"),
            "id": exp.DataType.build("INT"),
        },
        query=parse_one("SELECT ds, id FROM timestamp_source"),
    )
    snapshot = Snapshot.from_node(model, nodes={model.fqn: model}, version="half_open")
    snapshot.change_category = SnapshotChangeCategory.BREAKING
    state.push_snapshots([snapshot])
    state.add_interval(snapshot, "2026-11-04", "2026-11-06")
    warehouse = create_engine_adapter(lambda: duckdb.connect(str(tmp_path / "half.db")), "duckdb")
    evaluator = SnapshotEvaluator(warehouse)
    scheduler = Scheduler([snapshot], evaluator, state, default_catalog=None)
    try:
        warehouse.create_schema("sqlmesh__recovery")
        for table in ("timestamp_source", snapshot.table_name()):
            warehouse.create_table(table, model.columns_to_types_or_raise)
        warehouse.execute(
            f"INSERT INTO {snapshot.table_name()} VALUES "
            "('2026-11-04 23:59:59', 4), ('2026-11-05 00:00:00', 5), "
            "('2026-11-05 23:59:59', 6), ('2026-11-06 00:00:00', 7)"
        )
        warehouse.execute("INSERT INTO timestamp_source VALUES ('2026-11-05 00:00:00', 8)")
        failure = mocker.patch.object(
            evaluator.get_adapter(model.gateway),
            "_insert_append_query",
            side_effect=RuntimeError("INSERT failed after DELETE"),
        )
        args = (snapshot, "2026-11-05", "2026-11-05", "2026-11-08")
        from sqlmesh.core.snapshot import DeployabilityIndex

        with pytest.raises(RuntimeError, match="INSERT failed"):
            scheduler.evaluate(
                *args,
                DeployabilityIndex.all_deployable(),
                0,
                target_table_exists=True,
                invalidate_refresh=True,
            )
        assert warehouse.fetchall(f"SELECT id FROM {snapshot.table_name()} ORDER BY id") == [
            (4,),
            (7,),
        ]
        assert read(state, snapshot).intervals == [
            (to_timestamp("2026-11-04"), DAY[0]),
            (DAY[1], to_timestamp("2026-11-07")),
        ]
        state.compact_intervals()
        mocker.stop(failure)
        assert (
            scheduler.run(
                EnvironmentNamingInfo(name="prod"),
                start="2026-11-04",
                end="2026-11-06",
                execution_time="2026-11-08",
                ignore_cron=True,
                end_bounded=True,
            )
            == CompletionStatus.SUCCESS
        )
        assert warehouse.fetchall(f"SELECT id FROM {snapshot.table_name()} ORDER BY id") == [
            (4,),
            (7,),
            (8,),
        ]
        assert read(state, snapshot).intervals == [
            (to_timestamp("2026-11-04"), to_timestamp("2026-11-07"))
        ]
    finally:
        evaluator.close()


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
    connection = state.engine_adapter._connection_pool.get()
    with state.engine_adapter.transaction():
        with pytest.raises(SQLMeshError, match="caller-owned"):
            state.invalidate_interval_for_refresh(snapshot, DAY)
        assert state.engine_adapter._connection_pool.get() is connection
        assert state.engine_adapter._connection_pool.is_transaction_active
        assert not connection.closed
    connection = state.engine_adapter._connection_pool.get()
    connection.autocommit = False
    connection.cursor().execute("SELECT 1")
    with pytest.raises(SQLMeshError, match="caller-owned"):
        state.invalidate_interval_for_refresh(snapshot, DAY)
    assert connection.get_transaction_status() == 2
    connection.rollback()
    connection.autocommit = True
    connection.cursor().execute("BEGIN; SELECT 1")
    with pytest.raises(SQLMeshError, match="caller-owned"):
        state.invalidate_interval_for_refresh(snapshot, DAY)
    assert state.engine_adapter._connection_pool.get() is connection
    assert not connection.closed and connection.get_transaction_status() == 2
    connection.rollback()
    assert read(state, snapshot).intervals == [DAY]


@pytest.mark.parametrize("lost_ack", [False, True])
def test_commit_failure(refresh_state, mocker, lost_ack):
    state, snapshot = refresh_state
    state.add_interval(snapshot, "2026-11-05", "2026-11-05")
    pool = state.engine_adapter._connection_pool
    connection = pool.get()
    commit = pool._do_commit
    error = RuntimeError("commit failed")

    def fail():
        if lost_ack:
            commit()
        raise error

    patch = mocker.patch.object(pool, "_do_commit", side_effect=fail)
    with pytest.raises(RuntimeError) as raised:
        state.invalidate_interval_for_refresh(snapshot, DAY)
    assert raised.value is error
    mocker.stop(patch)
    # This independent session must acquire the exact writer lock without waiting.
    observer = state.engine_adapter._connection_pool._connection_factory()
    try:
        observer.cursor().execute("SET lock_timeout = '500ms'")
        observer.cursor().execute("BEGIN")
        observer.cursor().execute(
            f"LOCK TABLE {state.interval_state.intervals_table.sql(dialect='postgres')} "
            "IN SHARE ROW EXCLUSIVE MODE"
        )
        observer.rollback()
    finally:
        observer.close()
    assert connection.closed
    assert pool.get() is not connection
    assert read(state, snapshot).intervals == ([] if lost_ack else [DAY])
    state.invalidate_interval_for_refresh(snapshot, DAY)
    assert read(state, snapshot).intervals == []


def test_closed_cached_connection(refresh_state):
    state, snapshot = refresh_state
    state.add_interval(snapshot, "2026-11-05", "2026-11-05")
    pool = state.engine_adapter._connection_pool
    connection = pool.get()
    connection.close()
    state.invalidate_interval_for_refresh(snapshot, DAY)
    assert pool.get() is not connection
    assert read(state, snapshot).intervals == []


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
    captured, release, candidate_ready = Event(), Event(), Event()
    pids = {}
    push = state.interval_state._push_snapshot_intervals

    def paused(*args, **kwargs):
        pids["compactor"] = state.engine_adapter._connection_pool.get().get_backend_pid()
        captured.set()
        assert release.wait(10)
        return push(*args, **kwargs)

    def invalidate():
        pids["candidate"] = state.engine_adapter._connection_pool.get().get_backend_pid()
        candidate_ready.set()
        state.invalidate_interval_for_refresh(snapshot, DAY)

    mocker.patch.object(state.interval_state, "_push_snapshot_intervals", side_effect=paused)
    observer = state.engine_adapter._connection_pool._connection_factory()
    observer.autocommit = True
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            compact = executor.submit(state.compact_intervals)
            try:
                assert captured.wait(5)
                invalidation = executor.submit(invalidate)
                assert candidate_ready.wait(5)
                deadline = time.monotonic() + 3
                waiting = False
                with observer.cursor() as cursor:
                    while time.monotonic() < deadline:
                        cursor.execute(
                            "SELECT EXISTS (SELECT 1 FROM pg_locks "
                            "WHERE pid = %s AND relation = %s::regclass "
                            "AND mode = 'ShareRowExclusiveLock' AND NOT granted "
                            "AND %s = ANY(pg_blocking_pids(pid)))",
                            (
                                pids["candidate"],
                                state.interval_state.intervals_table.sql(dialect="postgres"),
                                pids["compactor"],
                            ),
                        )
                        waiting = cursor.fetchone()[0]
                        if waiting:
                            break
                        time.sleep(0.01)
                assert waiting, "candidate never waited for the compactor's interval writer lock"
            finally:
                release.set()
            compact.result(timeout=5)
            invalidation.result(timeout=5)
    finally:
        observer.close()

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
    adapter = evaluator.get_adapter(model.gateway)
    adapter.create_schema("sqlmesh__repro")
    adapter.create_table(snapshot.table_name(), model.columns_to_types_or_raise)
    materialize = mocker.patch.object(evaluator, "evaluate")
    scheduler = Scheduler([snapshot], evaluator, state, default_catalog=None)
    try:
        if failure in ("commit", "uncertain_ack"):
            pool = state.engine_adapter._connection_pool
            commit = pool._do_commit

            def fail_commit():
                if failure == "uncertain_ack":
                    commit()
                raise RuntimeError("failed invalidation commit acknowledgment")

            mocker.patch.object(pool, "_do_commit", side_effect=fail_commit)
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


@pytest.mark.parametrize("restatement", ["none", "unrelated", "same_model"])
def test_ordinary_run_repairs_failed_refresh_with_simulated_insert_failure(
    refresh_state, tmp_path, mocker, restatement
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

    restatements = {}

    def run(cutoff):
        return scheduler.run(
            EnvironmentNamingInfo(name="prod"),
            start=to_timestamp("2026-11-01"),
            end=to_timestamp(cutoff),
            execution_time=to_timestamp(cutoff),
            restatements=restatements,
            selected_snapshots={upstream.name} if restatements else None,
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

        if restatement == "unrelated":
            restatements[downstream.snapshot_id] = DAY
        elif restatement == "same_model":
            # Even this same-model removal is only in memory until invalidation commits.
            restatements[upstream.snapshot_id] = DAY
        failure = mocker.patch.object(type(warehouse), "_insert_append_query", new=fail_insert)
        assert run("2026-11-07") == CompletionStatus.FAILURE
        mocker.stop(failure)
        restatements.clear()
        # A later batch succeeded, but must not certify the failed, previously covered date.
        assert rows(upstream) == [
            (i,) for i in ((1, 2, 3, 4) if restatement == "same_model" else (1, 2, 3, 4, 6))
        ]
        expected = [(to_timestamp("2026-11-01"), DAY[0])]
        if restatement != "same_model":
            expected.append((DAY[1], to_timestamp("2026-11-07")))
        assert read(state, upstream).intervals == expected
        state.compact_intervals()
        assert read(state, upstream).intervals == expected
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


@pytest.mark.parametrize(
    "data_type,time_format,safe,physical_type",
    [
        ("DATE", None, False, None),
        ("TIMESTAMP", None, True, None),
        ("TEXT", "%Y-%m-%d", False, None),
        ("BIGINT", "%Y%m%d", False, None),
        ("DATE", None, False, "TIMESTAMP"),
    ],
)
def test_hourly_physical_precision_preserves_morning(
    refresh_state, tmp_path, mocker, data_type, time_format, safe, physical_type
):
    import duckdb
    from sqlglot import exp
    from sqlmesh.core.dialect import parse
    from sqlmesh.core.model import load_sql_based_model
    from sqlmesh.core.environment import EnvironmentNamingInfo
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot.evaluator import SnapshotEvaluator
    from sqlmesh.utils import CompletionStatus

    state, _ = refresh_state
    time_column = f"(ds, '{time_format}')" if time_format else "ds"
    model = load_sql_based_model(
        parse(
            f"MODEL(name recovery.hourly, dialect duckdb, cron '@hourly', start '2026-11-07', "
            f"kind INCREMENTAL_BY_TIME_RANGE(time_column {time_column}), "
            f"columns(ds {data_type}, id INT)); SELECT ds, id FROM hourly_source"
        )
    )
    snapshot = Snapshot.from_node(model, nodes={model.fqn: model}, version="hourly")
    snapshot.change_category = SnapshotChangeCategory.BREAKING
    state.push_snapshots([snapshot])
    morning = (to_timestamp("2026-11-07"), to_timestamp("2026-11-07 12:00:00"))
    state.add_interval(snapshot, *morning)
    warehouse = create_engine_adapter(
        lambda: duckdb.connect(str(tmp_path / "precision.db")), "duckdb"
    )
    evaluator = SnapshotEvaluator(warehouse)
    scheduler = Scheduler([snapshot], evaluator, state, default_catalog=None)
    try:
        warehouse.create_schema("sqlmesh__recovery")
        warehouse.create_table("hourly_source", model.columns_to_types_or_raise)
        physical_columns = model.columns_to_types_or_raise.copy()
        if physical_type:
            physical_columns["ds"] = exp.DataType.build(physical_type)
        warehouse.create_table(snapshot.table_name(), physical_columns)
        ds = model.convert_to_time_column("2026-11-07 06:00:00").sql(dialect="duckdb")
        for table in ("hourly_source", snapshot.table_name()):
            warehouse.execute(f"INSERT INTO {table} VALUES ({ds}, 5)")
        insert = mocker.patch.object(
            type(warehouse), "_insert_append_query", side_effect=RuntimeError("replacement failed")
        )
        result = scheduler.run(
            EnvironmentNamingInfo(name="prod"),
            start=morning[0],
            end=to_timestamp("2026-11-07 18:00:00"),
            execution_time=to_timestamp("2026-11-08"),
            ignore_cron=True,
            end_bounded=True,
        )
        assert result == CompletionStatus.FAILURE
        assert warehouse.fetchall(f"SELECT id FROM {snapshot.table_name()}") == [(5,)]
        assert read(state, snapshot).intervals == [morning]
        assert insert.call_count == (1 if safe else 0)
    finally:
        evaluator.close()


@pytest.mark.parametrize("max_workers", [1, 2])
def test_scheduler_owned_commit_failure_does_not_obstruct_other_batches(
    refresh_state, tmp_path, mocker, max_workers
):
    import duckdb
    from threading import local, Lock
    from sqlmesh.core.model import IncrementalByTimeRangeKind
    from sqlmesh.core.environment import EnvironmentNamingInfo
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot.evaluator import SnapshotEvaluator
    from sqlmesh.utils import CompletionStatus

    state, _ = refresh_state
    model = SqlModel(
        name="recovery.commit_batches",
        start="2026-11-05",
        kind=IncrementalByTimeRangeKind(time_column="ds", batch_size=1),
        query=parse_one("SELECT CAST(@start_ds AS DATE) AS ds, 1 AS id"),
    )
    snapshot = Snapshot.from_node(model, nodes={model.fqn: model}, version="commit_batches")
    snapshot.change_category = SnapshotChangeCategory.BREAKING
    state.push_snapshots([snapshot])
    warehouse = create_engine_adapter(
        lambda: duckdb.connect(str(tmp_path / "batches.db")), "duckdb", multithreaded=True
    )
    evaluator = SnapshotEvaluator(warehouse)
    adapter = evaluator.get_adapter(model.gateway)
    adapter.create_schema("sqlmesh__recovery")
    adapter.create_table(snapshot.table_name(), model.columns_to_types_or_raise)
    scheduler = Scheduler(
        [snapshot], evaluator, state, default_catalog=None, max_workers=max_workers
    )
    pool = state.engine_adapter._connection_pool
    factory = pool._connection_factory

    def bounded_connection():
        connection = factory()
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '1000ms'")
            cursor.execute("SET statement_timeout = '5000ms'")
        connection.commit()
        return connection

    pool.close()
    mocker.patch.object(pool, "_connection_factory", side_effect=bounded_connection)
    thread = local()
    failed = []
    mutex = Lock()
    invalidate = state.invalidate_interval_for_refresh
    commit = pool._do_commit
    materialize = mocker.patch.object(evaluator, "evaluate", return_value=None)
    mocker.patch.object(scheduler, "_audit_snapshot", return_value=[])

    def mark_invalidation(*args, **kwargs):
        thread.invalidating = True
        try:
            return invalidate(*args, **kwargs)
        finally:
            thread.invalidating = False

    def fail_first_commit():
        with mutex:
            if getattr(thread, "invalidating", False) and not failed:
                failed.append(pool.get())
                raise RuntimeError("unacknowledged owned invalidation")
        commit()

    mocker.patch.object(state, "invalidate_interval_for_refresh", side_effect=mark_invalidation)
    patch = mocker.patch.object(pool, "_do_commit", side_effect=fail_first_commit)
    try:
        result = scheduler.run(
            EnvironmentNamingInfo(name="prod"),
            start="2026-11-05",
            end="2026-11-06",
            execution_time="2026-11-08",
        )
        assert result == CompletionStatus.FAILURE
        assert len(failed) == 1 and failed[0].closed
        # Acknowledged second batch can evaluate; the first never reaches the warehouse.
        assert materialize.call_count == 1
        assert len(read(state, snapshot).intervals) == 1
        mocker.stop(patch)
        result = scheduler.run(
            EnvironmentNamingInfo(name="prod"),
            start="2026-11-05",
            end="2026-11-06",
            execution_time="2026-11-08",
        )
        assert result == CompletionStatus.SUCCESS
        assert read(state, snapshot).intervals == [(DAY[0], to_timestamp("2026-11-07"))]
    finally:
        evaluator.close()


@pytest.mark.parametrize(
    "formatter_type,physical_type,time_format,timezone,outside_day,outside_value,safe",
    [
        (
            "TIMESTAMP",
            "TIMESTAMPTZ",
            None,
            "America/New_York",
            "2026-11-06",
            "2026-11-06 02:00:00+00",
            False,
        ),
        (
            "TIMESTAMPTZ",
            "TIMESTAMPTZ",
            None,
            "America/New_York",
            "2026-11-06",
            "2026-11-06 02:00:00+00",
            True,
        ),
        (
            "TIMESTAMP",
            "TIMESTAMP",
            None,
            "America/New_York",
            "2026-11-06",
            "2026-11-06 02:00:00",
            True,
        ),
        (
            "TIMESTAMPTZ",
            "TIMESTAMP",
            None,
            "America/New_York",
            "2026-11-04",
            "2026-11-04 21:00:00",
            False,
        ),
        (
            "DATE",
            "TIMESTAMPTZ",
            None,
            "Pacific/Auckland",
            "2026-11-04",
            "2026-11-04 11:00:00+00",
            False,
        ),
        ("TIMESTAMPTZ", "DATE", None, "Pacific/Auckland", "2026-11-06", "2026-11-06", False),
        (
            "TEXT",
            "TIMESTAMPTZ",
            "%Y-%m-%d",
            "Pacific/Auckland",
            "2026-11-04",
            "2026-11-04 11:00:00+00",
            False,
        ),
    ],
)
def test_refresh_timezone_relationship_preserves_outside_coverage(
    refresh_state,
    tmp_path,
    mocker,
    caplog,
    formatter_type,
    physical_type,
    time_format,
    timezone,
    outside_day,
    outside_value,
    safe,
):
    """Native ordinary refresh must not shift DELETE into a completed outside day."""
    import duckdb
    from sqlglot import exp
    from sqlmesh.core.model import IncrementalByTimeRangeKind, TimeColumn
    from sqlmesh.core.environment import EnvironmentNamingInfo
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot.evaluator import SnapshotEvaluator
    from sqlmesh.utils import CompletionStatus
    from sqlmesh.utils.date import make_exclusive

    state, _ = refresh_state
    model = SqlModel(
        name="recovery.timezone",
        dialect="duckdb",
        start="2026-11-04",
        kind=IncrementalByTimeRangeKind(time_column=TimeColumn(column="ds", format=time_format)),
        columns={"ds": exp.DataType.build(formatter_type), "id": exp.DataType.build("INT")},
        query=parse_one("SELECT ds, id FROM timezone_source"),
    )
    snapshot = Snapshot.from_node(model, nodes={model.fqn: model}, version="timezone")
    snapshot.change_category = SnapshotChangeCategory.BREAKING
    state.push_snapshots([snapshot])
    state.add_interval(snapshot, outside_day, outside_day)
    outside = (to_timestamp(outside_day), to_timestamp(make_exclusive(outside_day)))
    warehouse = create_engine_adapter(
        lambda: duckdb.connect(str(tmp_path / "timezone.db")), "duckdb"
    )
    evaluator = SnapshotEvaluator(warehouse)
    adapter = evaluator.get_adapter(model.gateway)
    scheduler = Scheduler([snapshot], evaluator, state, default_catalog=None, max_workers=1)
    try:
        adapter.execute(f"SET TimeZone='{timezone}'")
        assert adapter.fetchone("SELECT current_setting('TimeZone')")[0] == timezone
        adapter.create_schema("sqlmesh__recovery")
        adapter.create_table("timezone_source", model.columns_to_types_or_raise)
        physical_columns = {
            "ds": exp.DataType.build(physical_type),
            "id": exp.DataType.build("INT"),
        }
        adapter.create_table(snapshot.table_name(), physical_columns)
        inside_sql = exp.cast(
            exp.Literal.string("2026-11-05 12:00:00+00"), physical_columns["ds"]
        ).sql(dialect="duckdb")
        outside_sql = exp.cast(exp.Literal.string(outside_value), physical_columns["ds"]).sql(
            dialect="duckdb"
        )
        adapter.execute(
            f"INSERT INTO {snapshot.table_name()} VALUES ({inside_sql}, 5), ({outside_sql}, 6)"
        )
        before = adapter.fetchall(f"SELECT id FROM {snapshot.table_name()} ORDER BY id")
        assert before == [(5,), (6,)]
        invalidate = mocker.spy(state, "invalidate_interval_for_refresh")
        delete = mocker.spy(adapter, "delete_from")
        insert = mocker.patch.object(
            adapter,
            "_insert_append_query",
            side_effect=RuntimeError("replacement failed after native DELETE"),
        )
        result = scheduler.run(
            EnvironmentNamingInfo(name="prod"),
            start="2026-11-05",
            end="2026-11-05",
            execution_time="2026-11-07",
            ignore_cron=True,
            end_bounded=True,
        )
        assert result == CompletionStatus.FAILURE
        assert adapter.fetchone("SELECT current_setting('TimeZone')")[0] == timezone
        after = adapter.fetchall(f"SELECT id FROM {snapshot.table_name()} ORDER BY id")
        hydrated = read(state, snapshot)
        state.refresh_snapshot_intervals([hydrated])
        assert hydrated.intervals == [outside]
        if safe:
            assert after == [(6,)]
            assert invalidate.call_count == delete.call_count == insert.call_count == 1
            assert invalidate.call_args.args[1] == DAY
        else:
            assert after == before
            invalidate.assert_not_called()
            delete.assert_not_called()
            insert.assert_not_called()
            assert "matching physical and formatter timezone semantics" in caplog.text
    finally:
        evaluator.close()
