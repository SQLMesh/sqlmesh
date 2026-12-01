# SPDX-License-Identifier: Apache-2.0
from pathlib import Path
import os
import uuid
import json
import subprocess
import sys
from unittest.mock import patch

import duckdb  # noqa: TID253
import pytest
from sqlglot import exp

from sqlmesh.core.engine_adapter import create_engine_adapter
from sqlmesh.core.state_sync.db.version import VersionState
from sqlmesh.core.state_sync.db.facade import EngineAdapterStateSync
from sqlmesh.core.state_sync.protected import ProtectedRunIdentity
from sqlmesh.core.context import Context
from sqlmesh.core.config import Config, DuckDBConnectionConfig, GatewayConfig
from sqlmesh.core.config.model import ModelDefaultsConfig
from sqlmesh.core.config.run import RunConfig
from sqlmesh.core.scheduler import Scheduler
from sqlmesh.core.snapshot import SnapshotIntervals
from sqlmesh.core.snapshot import SnapshotEvaluator
from sqlmesh.core.state_sync import CachingStateSync
from sqlmesh.core.state_sync.base import DelegatingStateSync
from sqlmesh.utils.date import to_timestamp
import time_machine
from sqlmesh.utils.errors import SQLMeshError


@pytest.fixture
def pg_state(tmp_path):
    dsn = os.environ.get("SQLMESH_TEST_PROTECTED_PG_DSN")
    if not dsn:
        pytest.skip("Set SQLMESH_TEST_PROTECTED_PG_DSN to a private PostgreSQL instance")
    import psycopg2

    adapter = create_engine_adapter(lambda: psycopg2.connect(dsn), "postgres")
    schema = "protected_" + uuid.uuid4().hex
    state = EngineAdapterStateSync(adapter, schema=schema, cache_dir=tmp_path)
    state.migrate(skip_backup=True)
    warehouse = create_engine_adapter(
        lambda: duckdb.connect(str(tmp_path / "warehouse.db")), "duckdb"
    )
    warehouse.execute("SELECT 1")
    try:
        yield state, warehouse
    finally:
        adapter.drop_schema(schema, cascade=True)
        adapter.close()
        warehouse.close()


def test_activation_is_atomic_and_disabled_clients_refuse(pg_state):
    state, warehouse = pg_state
    assert state.protected_run_identity() is None
    native_rename = state.engine_adapter.rename_table

    def interrupted(*args, **kwargs):
        native_rename(*args, **kwargs)
        raise RuntimeError("activation interrupted")

    with patch.object(state.engine_adapter, "rename_table", side_effect=interrupted):
        with pytest.raises(RuntimeError, match="activation interrupted"):
            state.activate_protected_run(warehouse)
    assert state.protected_run_identity() is None
    identity = state.activate_protected_run(warehouse)
    assert state.protected_run_identity() == identity
    assert not state.engine_adapter.table_exists(exp.table_("_intervals", db=state.schema))
    with pytest.raises(SQLMeshError, match="enabled compatible"):
        with state.protected_run_scope(False, warehouse):
            pytest.fail("disabled client admitted")
    with pytest.raises(SQLMeshError, match="unsupported"):
        state.reset(None)
    state.version_state.update_versions()
    assert state.protected_run_identity() == identity


def test_outer_transaction_and_nested_admission_refuse(pg_state):
    state, warehouse = pg_state
    state.activate_protected_run(warehouse)
    with state.engine_adapter.transaction():
        with pytest.raises(SQLMeshError, match="outer state transaction"):
            with state.protected_run_scope(True, warehouse):
                pytest.fail("outer transaction admitted")
    with state.protected_run_scope(True, warehouse):
        with pytest.raises(SQLMeshError, match="local lifetime"):
            with state.protected_run_scope(True, warehouse):
                pytest.fail("nested run admitted")


@pytest.mark.parametrize("mismatch", ["null", "both", "missing_column", "missing_table"])
def test_layout_metadata_mismatch_refuses(pg_state, mismatch):
    state, warehouse = pg_state
    state.activate_protected_run(warehouse)
    if mismatch == "null":
        state.engine_adapter.update_table(
            state.version_state.versions_table, {"protected_run": None}, "TRUE"
        )
    elif mismatch == "both":
        state.engine_adapter.create_state_table(
            exp.table_("_intervals", db=state.schema).sql(dialect="postgres"),
            state.interval_state._interval_columns_to_types,
        )
    elif mismatch == "missing_column":
        state.engine_adapter.execute(
            "ALTER TABLE "
            + state.version_state.versions_table.sql(dialect="postgres")
            + " DROP COLUMN protected_run"
        )
    else:
        state.engine_adapter.drop_table(state.interval_state.intervals_table)
    with pytest.raises(SQLMeshError, match="Inconsistent protected run"):
        state.protected_run_identity()


@pytest.fixture
def protected_context(pg_state, tmp_path):
    state, warehouse = pg_state
    project = tmp_path / "project"
    (project / "models").mkdir(parents=True)
    upstream = """MODEL (name repro.upstream, kind INCREMENTAL_BY_TIME_RANGE (time_column ds, batch_size 1, lookback 1), start '2026-11-01', cron '@daily', audits (UNIQUE_VALUES(columns=(id)), NOT_NULL(columns=(id))));
    SELECT CAST(ds AS DATE) ds, CAST(id AS INT) id FROM (VALUES ('2026-11-01',1),('2026-11-02',2),('2026-11-03',3),('2026-11-04',4),('2026-11-05',5),('2026-11-06',6),('2026-11-07',7)) src(ds,id) WHERE CAST(ds AS DATE) BETWEEN @start_ds AND @end_ds;"""
    downstream = """MODEL (name repro.downstream, kind INCREMENTAL_BY_TIME_RANGE (time_column ds, batch_size 2, lookback 5), start '2026-11-01', cron '@daily', audits (UNIQUE_VALUES(columns=(id)), NOT_NULL(columns=(id)))); SELECT ds,id FROM repro.upstream WHERE ds BETWEEN @start_ds AND @end_ds;"""
    (project / "models" / "upstream.sql").write_text(upstream)
    (project / "models" / "downstream.sql").write_text(downstream)
    config = Config(
        gateways={
            "local": GatewayConfig(
                connection=DuckDBConnectionConfig(database=str(tmp_path / "warehouse.db"))
            )
        },
        default_gateway="local",
        model_defaults=ModelDefaultsConfig(dialect="duckdb"),
        disable_anonymized_analytics=True,
        run=RunConfig(),
    )
    context = Context(paths=[str(project)], config=config, state_sync=state)
    with time_machine.travel("2026-11-06T00:00:00Z", tick=False):
        context.apply(
            context.plan_builder("prod", execution_time="2026-11-06", skip_tests=True).build()
        )
    try:
        yield context, state, warehouse
    finally:
        context.close()


def _fresh_readback(state, warehouse):
    # Separate native connections plus fresh hydration, no Context snapshot cache.
    state_adapter = create_engine_adapter(
        state.engine_adapter._connection_pool.new_connection, "postgres"
    )
    path = next(row[2] for row in warehouse.fetchall("PRAGMA database_list") if row[2])
    warehouse_adapter = create_engine_adapter(lambda: duckdb.connect(path), "duckdb")
    try:
        fresh = EngineAdapterStateSync(
            state_adapter, schema=state.schema, cache_dir=Path(path).parent / "readback-cache"
        )
        snapshots = fresh.get_snapshots(fresh.get_environment("prod").snapshots)
        fresh.refresh_snapshot_intervals(snapshots.values())
        return {
            s.model.name.split(".")[-1].strip('"'): {
                "rows": warehouse_adapter.fetchall(
                    "SELECT ds,id FROM " + s.table_name() + " ORDER BY ds,id"
                ),
                "intervals": s.intervals,
                "last_altered_ts": s.last_altered_ts,
                "created_ts": s.created_ts,
                "updated_ts": s.updated_ts,
            }
            for s in snapshots.values()
        }
    finally:
        state_adapter.close()
        warehouse_adapter.close()


def _save_evidence(name, data):
    directory = os.environ.get("SQLMESH_PROTECTED_EVIDENCE_DIR")
    if directory:
        (Path(directory) / (name + ".json")).write_text(json.dumps(data, indent=2, default=str))


@pytest.mark.parametrize("clock", [1794096000000, 1])
def test_native_multibatch_recovery_and_idle_replay(protected_context, clock):
    context, state, warehouse = protected_context
    state.activate_protected_run(context.engine_adapter)
    context.config.run.protected_run = True
    initial = _fresh_readback(state, warehouse)
    events = []
    active = {}
    native_evaluate = Scheduler.evaluate
    adapter_type = type(warehouse)
    native_insert = adapter_type._insert_append_query
    phase = "failure"

    def evaluate(self, *args, **kwargs):
        snapshot = kwargs["snapshot"]
        active.update(
            model=snapshot.model.name.split(".")[-1].strip('"'),
            bounds=snapshot.inclusive_exclusive(
                kwargs["start"], kwargs["end"], strict=False, expand=False
            ),
        )
        events.append({"phase": phase, **active})
        return native_evaluate(self, *args, **kwargs)

    def insert(self, target, query, *args, **kwargs):
        if (
            phase == "failure"
            and active.get("model") == "upstream"
            and active["bounds"][0] == to_timestamp("2026-11-05")
        ):
            # Native DuckDB DELETE has committed; only the following INSERT is faulted.
            assert 5 not in [r[1] for r in _fresh_readback(state, warehouse)["upstream"]["rows"]]
            raise RuntimeError("injected insert failure after native DELETE")
        return native_insert(self, target, query, *args, **kwargs)

    with (
        time_machine.travel("2026-11-07T00:00:00Z", tick=False),
        patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=clock),
        patch.object(Scheduler, "evaluate", evaluate),
        patch.object(adapter_type, "_insert_append_query", insert),
    ):
        assert context.run(execution_time="2026-11-07", skip_janitor=True).is_failure
        failed = _fresh_readback(state, warehouse)
        assert [r[1] for r in failed["upstream"]["rows"]] == [1, 2, 3, 4, 6]
        missing = (to_timestamp("2026-11-05"), to_timestamp("2026-11-06"))
        assert not any(
            start <= missing[0] and end >= missing[1]
            for start, end in failed["upstream"]["intervals"]
        )
        phase = "retry"
        assert context.run(execution_time="2026-11-07", skip_janitor=True).is_success
        repaired = _fresh_readback(state, warehouse)
        assert all(
            [r[1] for r in value["rows"]] == [1, 2, 3, 4, 5, 6] for value in repaired.values()
        )
        assert all(
            value["last_altered_ts"] == to_timestamp("2026-11-07") for value in repaired.values()
        )
        assert all(
            (value["created_ts"], value["updated_ts"])
            == (initial[name]["created_ts"], initial[name]["updated_ts"])
            for name, value in repaired.items()
        )
        retry = [e["model"] for e in events if e["phase"] == "retry"]
        assert retry.index("upstream") < retry.index("downstream")
        phase = "idle"
        assert context.run(execution_time="2026-11-07", skip_janitor=True).is_nothing_to_do
        assert _fresh_readback(state, warehouse) == repaired
    _save_evidence(
        "native-recovery-" + str(clock),
        {
            "events": events,
            "failed": failed,
            "repaired": repaired,
            "raw": state.engine_adapter.fetchall(
                exp.select("*").from_(state.interval_state.intervals_table)
            ),
        },
    )


def test_order_restart_atomic_compaction_and_empty_reset(pg_state):
    state, warehouse = pg_state
    state.activate_protected_run(warehouse)
    sample = SnapshotIntervals(
        name="a",
        identifier="id",
        version="v",
        dev_version="d",
        intervals=[(0, 10)],
        last_altered_ts=42,
    )
    table = state.interval_state.intervals_table
    with state.protected_run_scope(True, warehouse):
        with patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=100):
            state.add_snapshots_intervals([sample])
        with patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=1):
            state.remove_intervals([(sample, (0, 10))])
        assert all(not s.intervals for s in state.interval_state.get_snapshot_intervals([sample]))
    restarted = EngineAdapterStateSync(state.engine_adapter, schema=state.schema)
    with restarted.protected_run_scope(True, warehouse):
        before = state.engine_adapter.fetchall(exp.select("*").from_(table).order_by("id"))
        native_delete = state.engine_adapter.delete_from

        def first_cleanup(*args, **kwargs):
            native_delete(*args, **kwargs)
            raise RuntimeError("interrupted first compaction DELETE")

        with patch.object(state.engine_adapter, "delete_from", side_effect=first_cleanup):
            with pytest.raises(RuntimeError, match="compaction DELETE"):
                restarted.compact_intervals()
        assert state.engine_adapter.fetchall(exp.select("*").from_(table).order_by("id")) == before
        assert not restarted.interval_state.get_snapshot_intervals([sample])
        restarted.compact_intervals()
        assert not state.engine_adapter.fetchall(exp.select("*").from_(table))
    empty_restart = EngineAdapterStateSync(state.engine_adapter, schema=state.schema)
    with empty_restart.protected_run_scope(True, warehouse):
        with patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=1):
            empty_restart.add_snapshots_intervals([sample])
        result = empty_restart.interval_state.get_snapshot_intervals([sample])[0]
        assert result.intervals == [(0, 10)]
        assert result.last_altered_ts == 42
        assert state.engine_adapter.fetchall(exp.select("created_ts").from_(table)) == [(1,)]
    _save_evidence(
        "ordering-compaction-reset",
        {
            "before_interruption": before,
            "after_reset": state.engine_adapter.fetchall(exp.select("*").from_(table)),
        },
    )


def test_preserved_dev_pending_batch_semantics(pg_state):
    state, warehouse = pg_state
    sample = SnapshotIntervals(
        name="a",
        identifier="id",
        version="v",
        dev_version="d",
        intervals=[(0, 10)],
        dev_intervals=[(20, 30)],
        pending_restatement_intervals=[(5, 10)],
        last_altered_ts=42,
        dev_last_altered_ts=43,
    )
    state.add_snapshots_intervals([sample])
    state.activate_protected_run(warehouse)
    with (
        state.protected_run_scope(True, warehouse),
        patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=1),
    ):
        state.remove_intervals([(sample, (0, 10))])
        state.add_snapshots_intervals(
            [
                sample.copy(
                    update={
                        "pending_restatement_intervals": [],
                        "dev_intervals": [],
                        "last_altered_ts": 44,
                    }
                )
            ]
        )
        before = state.interval_state.get_snapshot_intervals([sample])
        result = next(s for s in before if s.identifier == "id")
        assert result.intervals == [(0, 10)]
        assert result.dev_intervals == [(20, 30)]
        assert result.last_altered_ts == 44
        assert result.dev_last_altered_ts == 43
        assert all(not s.pending_restatement_intervals for s in before)
        state.compact_intervals()
        assert state.interval_state.get_snapshot_intervals([sample]) == before
    _save_evidence(
        "dev-pending-semantics",
        {
            "hydrated": [s.dict() for s in before],
            "raw": state.engine_adapter.fetchall(
                exp.select("*").from_(state.interval_state.intervals_table)
            ),
        },
    )


@pytest.mark.parametrize("wrapper", [DelegatingStateSync, CachingStateSync])
def test_supported_wrappers_preserve_admission(pg_state, wrapper):
    state, warehouse = pg_state
    state.activate_protected_run(warehouse)
    wrapped = wrapper(state)
    with pytest.raises(SQLMeshError):
        wrapped.check_protected_run()
    with wrapped.protected_run_scope(True, warehouse):
        wrapped.check_protected_run()
    with pytest.raises(SQLMeshError):
        wrapped.compact_intervals()


def test_loaded_disabled_context_and_direct_evaluator_refuse(protected_context):
    context, state, warehouse = protected_context
    # Both are retained before activation, like long-lived user sessions.
    evaluator = context.snapshot_evaluator
    snapshot = context.get_snapshot("repro.upstream", raise_if_missing=True)
    state.activate_protected_run(context.engine_adapter)
    before = _fresh_readback(state, warehouse)
    with pytest.raises(SQLMeshError, match="enabled compatible"):
        context.run(execution_time="2026-11-07")
    with pytest.raises(SQLMeshError, match="admission"):
        evaluator.evaluate(
            snapshot,
            start="2026-11-05",
            end="2026-11-05",
            execution_time="2026-11-07",
            snapshots={},
        )
    with pytest.raises(SQLMeshError, match="unsupported"):
        context.plan_builder("prod")
    assert _fresh_readback(state, warehouse) == before


@pytest.mark.parametrize("fault", ["persistence", "acknowledgment", "audit", "outer"])
def test_persistence_acknowledgment_and_blocking_audit(protected_context, fault):
    context, state, warehouse = protected_context
    state.activate_protected_run(context.engine_adapter)
    context.config.run.protected_run = True
    before = _fresh_readback(state, warehouse)
    native_invalidate = state.invalidate_before_evaluate
    # Use the actual audit query path for a blocking failure below.
    adapter_type = type(warehouse)
    native_insert = adapter_type._insert_append_query

    def invalidate(*args, **kwargs):
        if fault == "outer":
            with state.engine_adapter.transaction():
                return native_invalidate(*args, **kwargs)
        if fault == "persistence":
            raise RuntimeError("injected persistence refusal")
        native_invalidate(*args, **kwargs)
        raise RuntimeError("injected uncertain acknowledgment after owned commit")

    def duplicate(self, target, query, *args, **kwargs):
        result = native_insert(self, target, query, *args, **kwargs)
        if "upstream" in exp.to_table(target).name:
            self.execute(
                "INSERT INTO "
                + exp.to_table(target).sql(dialect="duckdb")
                + " SELECT ds,id FROM "
                + exp.to_table(target).sql(dialect="duckdb")
                + " WHERE id=5"
            )
        return result

    hook = (
        patch.object(adapter_type, "_insert_append_query", duplicate)
        if fault == "audit"
        else patch.object(state, "invalidate_before_evaluate", side_effect=invalidate)
    )
    with time_machine.travel("2026-11-07T00:00:00Z", tick=False), hook:
        assert context.run(execution_time="2026-11-07", skip_janitor=True).is_failure
    after = _fresh_readback(state, warehouse)
    if fault in ("persistence", "acknowledgment", "outer"):
        assert all(after[name]["rows"] == before[name]["rows"] for name in before)
    if fault in ("persistence", "outer"):
        assert after == before
    else:
        missing = (to_timestamp("2026-11-05"), to_timestamp("2026-11-06"))
        assert not any(
            start <= missing[0] and end >= missing[1]
            for start, end in after["upstream"]["intervals"]
        )
    assert context.run(execution_time="2026-11-07", skip_janitor=True).is_success
    assert all(
        [r[1] for r in value["rows"]] == [1, 2, 3, 4, 5, 6]
        for value in _fresh_readback(state, warehouse).values()
    )
    _save_evidence(
        fault,
        {
            "before": before,
            "after_failure": after,
            "raw": state.engine_adapter.fetchall(
                exp.select("*").from_(state.interval_state.intervals_table)
            ),
        },
    )


def test_loss_during_warehouse_work_keeps_local_lifetime(protected_context):
    context, state, warehouse = protected_context
    state.activate_protected_run(context.engine_adapter)
    context.config.run.protected_run = True
    adapter_type = type(warehouse)
    native_insert = adapter_type._insert_append_query
    events = []
    pins = []
    native_recycle = SnapshotEvaluator.recycle
    path = next(row[2] for row in warehouse.fetchall("PRAGMA database_list") if row[2])
    script = "import duckdb,sys; c=duckdb.connect(sys.argv[1]); c.execute('CREATE TABLE IF NOT EXISTS lifetime_write (id INT)'); c.close()"
    file_receipts = []

    def lose_session(self, target, query, *args, **kwargs):
        events.append("warehouse_query_entered")
        pins.append(state._protected_admission.warehouse_connection)
        state._protected_admission.session.close()
        with pytest.raises(SQLMeshError, match="local lifetime"):
            with state.protected_run_scope(True, context.engine_adapter):
                pytest.fail("new run admitted before query finished")
        result = native_insert(self, target, query, *args, **kwargs)
        events.append("warehouse_query_finished")
        return result

    def cleanup(self):
        native_recycle(self)
        if pins:
            self.adapter.close()
            warehouse.close()
            assert pins[0].execute("SELECT 1").fetchall() == [(1,)]
            receipt = subprocess.run(
                [sys.executable, "-c", script, path], capture_output=True, text=True
            )
            assert receipt.returncode != 0 and "lock" in receipt.stderr.lower()
            file_receipts.append(
                {
                    "phase": "cleanup_after_session_loss",
                    "returncode": receipt.returncode,
                    "stderr": receipt.stderr,
                }
            )
            events.append("synchronous_cleanup_finished")

    with (
        time_machine.travel("2026-11-07T00:00:00Z", tick=False),
        patch.object(adapter_type, "_insert_append_query", lose_session),
        patch.object(SnapshotEvaluator, "recycle", cleanup),
    ):
        assert context.run(execution_time="2026-11-07", skip_janitor=True).is_failure
    assert events == [
        "warehouse_query_entered",
        "warehouse_query_finished",
        "synchronous_cleanup_finished",
    ]
    with pytest.raises(duckdb.ConnectionException):
        pins[0].execute("SELECT 1")
    released = subprocess.run([sys.executable, "-c", script, path], capture_output=True, text=True)
    assert released.returncode == 0, released.stderr
    file_receipts.append(
        {
            "phase": "after_scope_release",
            "returncode": released.returncode,
            "stderr": released.stderr,
        }
    )
    after = _fresh_readback(state, warehouse)
    missing = (to_timestamp("2026-11-05"), to_timestamp("2026-11-06"))
    assert not any(
        start <= missing[0] and end >= missing[1] for start, end in after["upstream"]["intervals"]
    )
    assert context.run(execution_time="2026-11-07", skip_janitor=True).is_success
    _save_evidence(
        "admission-loss", {"events": events, "after_loss": after, "file_receipts": file_receipts}
    )


def test_retained_root_connection_keeps_native_file_lock(pg_state):
    state, warehouse = pg_state
    state.activate_protected_run(warehouse)
    path = next(row[2] for row in warehouse.fetchall("PRAGMA database_list") if row[2])
    script = "import duckdb,sys; c=duckdb.connect(sys.argv[1]); c.execute('CREATE TABLE IF NOT EXISTS lifetime_write (id INT)'); c.close()"
    with state.protected_run_scope(True, warehouse):
        warehouse.close()
        assert state._protected_admission.warehouse_connection.execute("SELECT 1").fetchall() == [
            (1,)
        ]
        result = subprocess.run(
            [sys.executable, "-c", script, path], capture_output=True, text=True
        )
        assert result.returncode != 0
        assert "lock" in result.stderr.lower()
    result_after = subprocess.run(
        [sys.executable, "-c", script, path], capture_output=True, text=True
    )
    assert result_after.returncode == 0, result_after.stderr
    _save_evidence(
        "native-file-lock",
        {
            "during": {"returncode": result.returncode, "stderr": result.stderr},
            "after": {"returncode": result_after.returncode, "stderr": result_after.stderr},
        },
    )


@pytest.mark.parametrize("invalid", ["concurrency", "hooks", "model", "cohort", "dependency"])
def test_supported_mode_refuses_before_warehouse_work(protected_context, invalid):
    context, state, warehouse = protected_context
    state.activate_protected_run(context.engine_adapter)
    context.config.run.protected_run = True
    if invalid == "concurrency":
        context._concurrent_tasks = 2
    elif invalid == "hooks":
        from sqlmesh.core.environment import EnvironmentStatements

        state.environment_state.update_environment_statements(
            "prod",
            state.get_environment("prod").plan_id,
            [
                EnvironmentStatements(
                    before_all=["DELETE FROM repro.upstream"], after_all=[], python_env={}
                )
            ],
        )
    elif invalid in ("model", "dependency"):
        from sqlmesh.core.model import FullKind

        snapshots = state.get_snapshots(state.get_environment("prod").snapshots)
        snapshot = next(s for s in snapshots.values() if "downstream" in s.name)
        if invalid == "model":
            snapshots[snapshot.snapshot_id] = snapshot.copy(
                update={"node": snapshot.node.copy(update={"kind": FullKind()})}
            )
        else:
            snapshots = {
                sid: value for sid, value in snapshots.items() if "downstream" in value.name
            }
        # Replace only the native snapshot reader's model input to exercise full-selection rejection.
        context.state_sync.snapshot_cache.clear()
        state.snapshot_state._snapshot_cache.clear()
        reader_patch = patch.object(state, "get_snapshots", return_value=snapshots)
    else:
        identity = state.protected_run_identity()
        from dataclasses import replace

        state.version_state.set_protected_run(replace(identity, host="another-host"))
    before = _fresh_readback(state, warehouse)
    from contextlib import nullcontext

    with reader_patch if invalid in ("model", "dependency") else nullcontext():
        with pytest.raises(SQLMeshError):
            context.run(execution_time="2026-11-07", skip_janitor=True)
    assert _fresh_readback(state, warehouse) == before


def test_raw_begin_refuses_without_committing_owner(pg_state):
    state, warehouse = pg_state
    state.activate_protected_run(warehouse)
    connection = state.engine_adapter.connection
    with connection.cursor() as cursor:
        cursor.execute("BEGIN")
    with pytest.raises(SQLMeshError, match="idle, tracked"):
        with state.protected_run_scope(True, warehouse):
            pytest.fail("raw transaction admitted")
    assert connection.get_transaction_status() != 0
    connection.rollback()


def test_prior_three_column_state_migrates_without_activation(pg_state):
    from sqlmesh.core.state_sync.base import SCHEMA_VERSION

    state, warehouse = pg_state
    table = state.version_state.versions_table.sql(dialect="postgres")
    state.engine_adapter.execute("ALTER TABLE " + table + " DROP COLUMN protected_run")
    state.version_state.update_versions(schema_version=SCHEMA_VERSION - 1)
    assert state.protected_run_identity() is None
    state.migrate(skip_backup=True)
    assert "protected_run" in state.engine_adapter.columns(state.version_state.versions_table)
    assert state.protected_run_identity() is None
    assert state.engine_adapter.table_exists(exp.table_("_intervals", db=state.schema))


@pytest.mark.parametrize("factory", ["failure", "same_handle"])
def test_lifetime_construction_failure_releases_admission(pg_state, factory):
    state, warehouse = pg_state
    state.activate_protected_run(warehouse)
    if factory == "failure":
        replacement = patch("duckdb.connect", side_effect=RuntimeError("root construction failed"))
        expected = RuntimeError
    else:
        replacement = patch("duckdb.connect", return_value=warehouse.connection)
        expected = SQLMeshError
    with replacement:
        with pytest.raises(expected):
            with state.protected_run_scope(True, warehouse):
                pytest.fail("invalid root admitted")
    assert warehouse.fetchall("SELECT 1") == [(1,)]
    with state.protected_run_scope(True, warehouse):
        state.check_protected_run()


def test_coarse_pg_schema_lock_and_unsupported_state_refusal(pg_state):
    from sqlmesh.core.state_sync.base import StateSync

    state, warehouse = pg_state
    state.activate_protected_run(warehouse)
    peer = state.engine_adapter._connection_pool.new_connection()
    peer.autocommit = True
    try:
        with state.protected_run_scope(True, warehouse):
            key = state._protected_admission.key
            with peer.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", (key,))
                assert cursor.fetchone() == (False,)
        with peer.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", (key,))
            assert cursor.fetchone() == (True,)
    finally:
        peer.close()
    unsupported = DelegatingStateSync(state)
    with pytest.raises(SQLMeshError, match="does not support"):
        with StateSync.protected_run_scope(unsupported, True, warehouse):
            pytest.fail("unsupported transport admitted")


def test_already_loaded_old_native_context_fails_mandatory_read(protected_context):
    import importlib.util
    import hashlib

    root = os.environ.get("SQLMESH_TEST_LEGACY_SOURCE")
    if not root:
        pytest.skip(
            "Set SQLMESH_TEST_LEGACY_SOURCE to frozen prior source for the compatibility proof"
        )
    root = Path(root)
    modules = {}
    hashes = {}
    for name, path in {
        "interval": "sqlmesh/core/state_sync/db/interval.py",
        "facade": "sqlmesh/core/state_sync/db/facade.py",
        "scheduler": "sqlmesh/core/scheduler.py",
        "context": "sqlmesh/core/context.py",
    }.items():
        source = root / path
        hashes[path] = hashlib.sha256(source.read_bytes()).hexdigest()
        spec = importlib.util.spec_from_file_location("legacy_" + name, source)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        # Execute frozen source without writing bytecode into accepted evidence.
        exec(compile(source.read_text(), str(source), "exec"), module.__dict__)
        modules[name] = module
    # Use the frozen native Context, facade, interval reader and scheduler. Unchanged
    # dependencies come from the worktree; none supplies the protected layout check.
    modules["facade"].IntervalState = modules["interval"].IntervalState
    modules["context"].Scheduler = modules["scheduler"].Scheduler
    context, state, warehouse = protected_context
    old_state = modules["facade"].EngineAdapterStateSync(
        state.engine_adapter, schema=state.schema, cache_dir=context.path / "legacy-cache"
    )
    old_context = modules["context"].Context(
        paths=[str(context.path)], config=context.config, state_sync=old_state
    )
    old_context.state_sync.get_versions()
    old_context.scheduler(environment="prod")
    state.activate_protected_run(context.engine_adapter)
    before = _fresh_readback(state, warehouse)
    import psycopg2

    with patch.object(
        modules["scheduler"].Scheduler,
        "evaluate",
        side_effect=AssertionError("legacy warehouse evaluation must not start"),
    ):
        with pytest.raises(psycopg2.errors.UndefinedTable, match="_intervals"):
            old_context.run(execution_time="2026-11-07", skip_janitor=True)
    assert _fresh_readback(state, warehouse) == before
    _save_evidence(
        "old-native-context",
        {
            "frozen_source_hashes": hashes,
            "before": before,
            "after": _fresh_readback(state, warehouse),
            "mandatory_interval_read_refused": True,
            "dependency_scope": "Frozen Context/facade/interval/scheduler with unchanged worktree imports",
        },
    )


def _restart_ordinary_run(project, schema, warehouse_path, result_path, mode):
    """Subprocess entrypoint for native restart/death checks on private fixture state."""
    import psycopg2

    adapter = create_engine_adapter(
        lambda: psycopg2.connect(os.environ["SQLMESH_TEST_PROTECTED_PG_DSN"]), "postgres"
    )
    state = EngineAdapterStateSync(adapter, schema=schema, cache_dir=Path(project) / "child-cache")
    config = Config(
        gateways={
            "local": GatewayConfig(connection=DuckDBConnectionConfig(database=warehouse_path))
        },
        default_gateway="local",
        model_defaults=ModelDefaultsConfig(dialect="duckdb"),
        disable_anonymized_analytics=True,
        run=RunConfig(protected_run=True),
    )
    context = Context(paths=[project], config=config, state_sync=state)
    native_evaluate = Scheduler.evaluate
    native_insert = type(context.engine_adapter)._insert_append_query
    events = []
    active = {}

    def evaluate(self, *args, **kwargs):
        snapshot = kwargs["snapshot"]
        active.update(
            model=snapshot.model.name.split(".")[-1].strip('"'),
            bounds=snapshot.inclusive_exclusive(
                kwargs["start"], kwargs["end"], strict=False, expand=False
            ),
        )
        events.append(dict(active))
        return native_evaluate(self, *args, **kwargs)

    def insert(self, target, query, *args, **kwargs):
        if (
            mode == "crash"
            and active["model"] == "upstream"
            and active["bounds"][0] == to_timestamp("2026-11-05")
        ):
            data = _fresh_readback(state, context.engine_adapter)
            assert 5 not in [row[1] for row in data["upstream"]["rows"]]
            Path(result_path).write_text(
                json.dumps({"events": events, "after_delete": data}, indent=2, default=str)
            )
            os._exit(86)
        return native_insert(self, target, query, *args, **kwargs)

    try:
        with (
            time_machine.travel("2026-11-07T00:00:00Z", tick=False),
            patch("sqlmesh.core.state_sync.db.interval.now_timestamp", return_value=1),
            patch.object(Scheduler, "evaluate", evaluate),
            patch.object(type(context.engine_adapter), "_insert_append_query", insert),
        ):
            assert context.run(execution_time="2026-11-07", skip_janitor=True).is_success
            repaired = _fresh_readback(state, context.engine_adapter)
            assert all(
                [row[1] for row in value["rows"]] == [1, 2, 3, 4, 5, 6]
                for value in repaired.values()
            )
            names = [event["model"] for event in events]
            assert names.index("upstream") < names.index("downstream")
            assert context.run(execution_time="2026-11-07", skip_janitor=True).is_nothing_to_do
            assert _fresh_readback(state, context.engine_adapter) == repaired
            Path(result_path).write_text(
                json.dumps(
                    {"events": events, "repaired": repaired, "idle": True}, indent=2, default=str
                )
            )
    finally:
        context.close()


def test_native_process_death_and_backward_clock_restart(protected_context):
    context, state, warehouse = protected_context
    state.activate_protected_run(context.engine_adapter)
    project = str(context.path)
    schema = state.schema
    path = next(row[2] for row in warehouse.fetchall("PRAGMA database_list") if row[2])
    context.close()
    warehouse.close()
    script = "import runpy,sys; runpy.run_path(sys.argv[1])['_restart_ordinary_run'](*sys.argv[2:])"
    crashed_path = Path(project) / "child-crash.json"
    crash = subprocess.run(
        [sys.executable, "-c", script, __file__, project, schema, path, str(crashed_path), "crash"],
        capture_output=True,
        text=True,
    )
    assert crash.returncode == 86, crash.stdout + crash.stderr
    crashed = json.loads(crashed_path.read_text())
    assert [row[1] for row in crashed["after_delete"]["upstream"]["rows"]] == [1, 2, 3, 4]
    repaired_path = Path(project) / "child-repair.json"
    repair = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            __file__,
            project,
            schema,
            path,
            str(repaired_path),
            "repair",
        ],
        capture_output=True,
        text=True,
    )
    assert repair.returncode == 0, repair.stdout + repair.stderr
    repaired = json.loads(repaired_path.read_text())
    _save_evidence(
        "native-process-death-restart",
        {
            "crash": crashed,
            "repair": repaired,
            "crash_process": {
                "returncode": crash.returncode,
                "stdout": crash.stdout,
                "stderr": crash.stderr,
            },
            "repair_process": {
                "returncode": repair.returncode,
                "stdout": repair.stdout,
                "stderr": repair.stderr,
            },
        },
    )


def test_loaded_schema_102_context_in_frozen_source_process(protected_context):
    import select
    import time

    source = os.environ.get("SQLMESH_TEST_LEGACY_SOURCE")
    python = os.environ.get("SQLMESH_TEST_LEGACY_PYTHON")
    if not source or not python:
        pytest.skip("Provide frozen legacy source and its verified private interpreter")
    context, state, warehouse = protected_context
    project, schema = str(context.path), state.schema
    path = next(row[2] for row in warehouse.fetchall("PRAGMA database_list") if row[2])
    table = state.version_state.versions_table.sql(dialect="postgres")
    state.engine_adapter.execute("ALTER TABLE " + table + " DROP COLUMN protected_run")
    state.version_state.update_versions(schema_version=102)
    context.close()
    warehouse.close()
    script = """
import json,os,sys,psycopg2,sqlmesh
from sqlmesh.core.context import Context
from sqlmesh.core.config import Config,GatewayConfig,DuckDBConnectionConfig
from sqlmesh.core.config.model import ModelDefaultsConfig
from sqlmesh.core.engine_adapter import create_engine_adapter
from sqlmesh.core.state_sync.db.facade import EngineAdapterStateSync
from sqlmesh.core.state_sync.base import SCHEMA_VERSION
from sqlmesh.core.scheduler import Scheduler
project,schema,path,result=sys.argv[1:]
assert SCHEMA_VERSION == 102
cfg=Config(gateways={'local':GatewayConfig(connection=DuckDBConnectionConfig(database=path))},default_gateway='local',model_defaults=ModelDefaultsConfig(dialect='duckdb'),disable_anonymized_analytics=True)
state=EngineAdapterStateSync(create_engine_adapter(lambda:psycopg2.connect(os.environ['SQLMESH_TEST_PROTECTED_PG_DSN']),'postgres'),schema=schema,cache_dir=__import__('pathlib').Path(project)/'old-process-cache')
ctx=Context(paths=[project],config=cfg,state_sync=state)
ctx.state_sync.get_versions()
ctx.scheduler(environment='prod')
ctx.engine_adapter.close()
print('READY',flush=True)
assert sys.stdin.readline().strip() == 'RUN'
def never(*args,**kwargs): raise AssertionError('old evaluator must not start')
Scheduler.evaluate=never
try:
 ctx.run(execution_time='2026-11-07',skip_janitor=True)
except psycopg2.errors.UndefinedTable as error:
 assert '_intervals' in str(error)
 __import__('pathlib').Path(result).write_text(json.dumps({'old_schema':SCHEMA_VERSION,'source':sqlmesh.__file__,'version':sqlmesh.__version__,'error':str(error),'loaded_before_migration':True},indent=2))
else: raise AssertionError('old ordinary run did not refuse')
finally: ctx.close()
"""
    result_path = Path(project) / "old-process.json"
    environment = dict(os.environ, PYTHONPATH=source, PYTHONDONTWRITEBYTECODE="1")
    child = subprocess.Popen(
        [python, "-c", script, project, schema, path, str(result_path)],
        env=environment,
        cwd=source,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lines = []
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if select.select([child.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                line = child.stdout.readline()
                lines.append(line)
                if line.strip() == "READY":
                    break
                if not line:
                    break
        if not lines or lines[-1].strip() != "READY":
            if child.poll() is None:
                child.kill()
            stdout, stderr = child.communicate(timeout=10)
            _save_evidence(
                "excluded-old-process-startup-failure",
                {
                    "stdout": "".join(lines) + stdout,
                    "stderr": stderr,
                    "returncode": child.returncode,
                },
            )
            pytest.fail("Old process did not initialize: " + stderr)
        state.migrate(skip_backup=True)
        state.activate_protected_run(context.engine_adapter)
        before = _fresh_readback(state, warehouse)
        stdout, stderr = child.communicate("RUN\n", timeout=20)
        assert child.returncode == 0, stdout + stderr
        assert _fresh_readback(state, warehouse) == before
        _save_evidence(
            "old-schema-102-process",
            {
                "result": json.loads(result_path.read_text()),
                "returncode": child.returncode,
                "stdout": "".join(lines) + stdout,
                "stderr": stderr,
                "before": before,
                "after": _fresh_readback(state, warehouse),
            },
        )
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=10)


def test_version_update_preserves_protection(tmp_path: Path):
    connection = duckdb.connect()
    adapter = create_engine_adapter(lambda: connection, "duckdb")
    versions = VersionState(adapter)
    adapter.create_state_table(
        versions.versions_table.sql(dialect="duckdb"), versions._version_columns_to_types
    )
    versions.update_versions()
    warehouse = tmp_path / "warehouse.db"
    warehouse.touch()
    identity = ProtectedRunIdentity.for_file(warehouse)
    versions.set_protected_run(identity)
    versions.update_versions(schema_version=123)
    assert versions.get_protected_run() == identity
    assert versions.get_versions().schema_version == 123
    adapter.close()


def test_prior_version_layout():
    connection = duckdb.connect()
    adapter = create_engine_adapter(lambda: connection, "duckdb")
    adapter.execute(
        "CREATE TABLE _versions (schema_version INT, sqlglot_version TEXT, sqlmesh_version TEXT)"
    )
    adapter.execute("INSERT INTO _versions VALUES (102, '30.8.0', '0.236.4')")
    versions = VersionState(adapter)
    assert versions.get_versions().schema_version == 102
    assert versions.get_protected_run() is None
    adapter.close()


@pytest.mark.parametrize(
    "value",
    [
        "{}",
        "not json",
        '{"protocol": 99, "host": "host", "warehouse": "/tmp/warehouse.db", "device": 1, "inode": 1}',
    ],
)
def test_bad_protected_metadata_refuses(value):
    connection = duckdb.connect()
    adapter = create_engine_adapter(lambda: connection, "duckdb")
    versions = VersionState(adapter)
    adapter.create_state_table(
        versions.versions_table.sql(dialect="duckdb"), versions._version_columns_to_types
    )
    versions.update_versions()
    adapter.update_table(versions.versions_table, {"protected_run": value}, "TRUE")
    with pytest.raises(SQLMeshError, match="protected run"):
        versions.get_protected_run()
    adapter.close()


@pytest.mark.parametrize(
    "operation",
    ["run", "disabled_run", "reset", "compact", "versions", "initial_context", "evaluator"],
)
def test_native_owner_transaction_read_boundary(protected_context, operation):
    context, state, warehouse = protected_context
    state.activate_protected_run(context.engine_adapter)
    context.config.run.protected_run = operation != "disabled_run"
    adapter = state.engine_adapter
    table = f'"{state.schema}".owner_sentinel'
    adapter.execute(f"CREATE TABLE {table} (id INT)")
    connection = adapter.connection
    with connection.cursor() as cursor:
        cursor.execute("BEGIN")
        cursor.execute(f"INSERT INTO {table} VALUES (124)")
    error = None
    try:
        with patch.object(Scheduler, "evaluate") as evaluate:
            try:
                if operation in ("run", "disabled_run"):
                    context.run(execution_time="2026-11-07", skip_janitor=True)
                elif operation == "reset":
                    state.reset(None)
                elif operation == "compact":
                    state.compact_intervals()
                elif operation == "versions":
                    CachingStateSync(DelegatingStateSync(state)).get_versions()
                elif operation == "initial_context":
                    context._state_sync = None
                    with patch.object(context, "_new_state_sync", return_value=state):
                        context.state_sync
                else:
                    state.check_protected_run()
            except SQLMeshError as ex:
                error = str(ex)
            evaluated = evaluate.call_count
        status = connection.get_transaction_status()
        connection.rollback()
        fresh = adapter._connection_pool.new_connection()
        try:
            with fresh.cursor() as cursor:
                cursor.execute(f"SELECT id FROM {table}")
                rows = cursor.fetchall()
        finally:
            fresh.close()
        _save_evidence(
            "owner-boundary-" + operation,
            {
                "error": error,
                "status_before_rollback": status,
                "rows_after_rollback": rows,
                "evaluated": evaluated,
            },
        )
        assert error is not None
        assert evaluated == 0
        assert status != 0
        assert rows == []
    finally:
        connection.rollback()
        context._state_sync = state


@pytest.mark.parametrize("schema", [None, ""])
def test_implicit_schema_refuses_activation_and_enabled_run(pg_state, schema):
    import psycopg2

    state, warehouse = pg_state
    front = state.schema + "_front"
    state.engine_adapter.create_schema(front)
    dsn = os.environ["SQLMESH_TEST_PROTECTED_PG_DSN"]
    adapter = create_engine_adapter(
        lambda: psycopg2.connect(dsn, options=f"-c search_path={front},{state.schema}"), "postgres"
    )
    implicit = EngineAdapterStateSync(adapter, schema=schema)
    try:
        # Disabled/unactivated implicit state remains supported.
        with implicit.protected_run_scope(False, warehouse):
            pass
        for operation in ("activate", "run"):
            with patch.object(warehouse, "fetchall") as warehouse_read:
                with pytest.raises(SQLMeshError, match="explicit.*schema"):
                    if operation == "activate":
                        implicit.activate_protected_run(warehouse)
                    else:
                        with implicit.protected_run_scope(True, warehouse):
                            pytest.fail("implicit state admitted")
                warehouse_read.assert_not_called()
        state.activate_protected_run(warehouse)
        with pytest.raises(SQLMeshError, match="explicit.*schema"):
            implicit.protected_run_identity()
        with pytest.raises(SQLMeshError):
            implicit.reset(None)
        _save_evidence(
            "implicit-refusal-" + str(schema),
            {"schema": schema, "search_path": [front, state.schema], "refused": True},
        )
    finally:
        adapter.close()
        state.engine_adapter.drop_schema(front, cascade=True)


@pytest.mark.parametrize("front_first", [True, False])
def test_explicit_schema_has_one_admission_domain(pg_state, front_first):
    import psycopg2
    import hashlib

    state, warehouse = pg_state
    state.activate_protected_run(warehouse)
    front = state.schema + "_front"
    state.engine_adapter.create_schema(front)
    path = [front, state.schema] if front_first else [state.schema, front]
    dsn = os.environ["SQLMESH_TEST_PROTECTED_PG_DSN"]
    adapter = create_engine_adapter(
        lambda: psycopg2.connect(dsn, options="-c search_path=" + ",".join(path)), "postgres"
    )
    explicit = EngineAdapterStateSync(adapter, schema=state.schema)
    peer = psycopg2.connect(dsn)
    peer.autocommit = True
    try:
        with explicit.protected_run_scope(True, warehouse):
            with peer.cursor() as cursor:
                cursor.execute("SELECT current_database()")
                database = cursor.fetchone()[0]
                key = int.from_bytes(
                    hashlib.sha256(
                        f"sqlmesh-protected-run:{database}:{state.schema}".encode()
                    ).digest()[:8],
                    "big",
                    signed=True,
                )
                cursor.execute("SELECT pg_try_advisory_lock(%s)", (key,))
                acquired = cursor.fetchone()[0]
            _save_evidence(
                "explicit-domain-" + str(front_first),
                {
                    "search_path": path,
                    "schema": state.schema,
                    "admitted_key": explicit._protected_admission.key,
                    "expected_key": key,
                    "peer_acquired": acquired,
                },
            )
            assert explicit._protected_admission.key == key
            assert not acquired
    finally:
        peer.close()
        adapter.close()
        state.engine_adapter.drop_schema(front, cascade=True)


def test_unactivated_tracked_nested_reads_and_intervals_preserve_owner(pg_state):
    state, warehouse = pg_state
    adapter = state.engine_adapter
    table = f'"{state.schema}".owner_sentinel'
    adapter.execute(f"CREATE TABLE {table} (id INT)")
    with pytest.raises(RuntimeError, match="caller rollback"):
        with adapter.transaction():
            adapter.execute(f"INSERT INTO {table} VALUES (124)")
            with adapter.transaction(), state.protected_run_scope(False, warehouse):
                assert state.get_versions().schema_version > 0
                state.compact_intervals()
                state.ensure_unprotected()
                assert adapter._connection_pool.is_transaction_active
            raise RuntimeError("caller rollback")
    assert adapter.fetchall(f"SELECT id FROM {table}") == []


@pytest.mark.parametrize("operation", ["cached_load", "cached_path_lint"])
def test_named_project_loading_preserves_raw_owner(protected_context, operation):
    context, state, warehouse = protected_context
    # Exercise the named-project remote-state branch in native Context.load.
    context.config.project = "qualification_project"
    context._projects = {"qualification_project"}
    state.activate_protected_run(context.engine_adapter)
    context.config.run.protected_run = True
    adapter = state.engine_adapter
    table = f'"{state.schema}".loading_owner'
    adapter.execute(f"CREATE TABLE {table} (id INT)")
    connection = adapter.connection
    source = next(context.path.glob("models/upstream.sql"))
    with connection.cursor() as cursor:
        cursor.execute("BEGIN")
        cursor.execute(f"INSERT INTO {table} VALUES (124)")
    error = None
    try:
        try:
            with (
                patch.object(
                    adapter, "execute", side_effect=AssertionError("owner read issued SQL")
                ),
                patch.object(
                    adapter._connection_pool,
                    "commit",
                    side_effect=AssertionError("owner committed"),
                ),
                patch.object(
                    adapter._connection_pool,
                    "rollback",
                    side_effect=AssertionError("owner rolled back"),
                ),
                patch.object(
                    adapter._connection_pool,
                    "_connection_factory",
                    side_effect=AssertionError("owner replaced"),
                ),
            ):
                if operation == "cached_load":
                    context.load(update_schemas=False)
                else:
                    context.lint_models(paths=[source], use_project_index=True)
        except Exception as ex:
            error = {"type": type(ex).__name__, "message": str(ex)}
        status = connection.get_transaction_status()
        connection.rollback()
        fresh = adapter._connection_pool.new_connection()
        try:
            with fresh.cursor() as cursor:
                cursor.execute(f"SELECT id FROM {table}")
                rows = cursor.fetchall()
        finally:
            fresh.close()
        _save_evidence(
            "named-project-" + operation,
            {
                "error": error,
                "status_before_rollback": status,
                "rows_after_rollback": rows,
                "project": context.config.project,
                "sql_commit_rollback_replacement_forbidden": True,
            },
        )
        assert error is not None and error["type"] == "SQLMeshError"
        assert status == 2
        assert rows == []
    finally:
        connection.rollback()


@pytest.mark.parametrize("operation", ["cached_load", "cached_path_lint"])
def test_named_project_unactivated_loading_preserves_tracked_owner(protected_context, operation):
    context, state, warehouse = protected_context
    context.config.project = "qualification_project"
    context._projects = {"qualification_project"}
    adapter = state.engine_adapter
    table = f'"{state.schema}".tracked_loading_owner'
    adapter.execute(f"CREATE TABLE {table} (id INT)")
    source = next(context.path.glob("models/upstream.sql"))
    with pytest.raises(RuntimeError, match="caller rollback"):
        with adapter.transaction():
            adapter.execute(f"INSERT INTO {table} VALUES (124)")
            if operation == "cached_load":
                context.load(update_schemas=False)
            else:
                context.lint_models(paths=[source], use_project_index=True)
            assert adapter._connection_pool.is_transaction_active
            raise RuntimeError("caller rollback")
    fresh = adapter._connection_pool.new_connection()
    try:
        with fresh.cursor() as cursor:
            cursor.execute(f"SELECT id FROM {table}")
            rows = cursor.fetchall()
            assert rows == []
    finally:
        fresh.close()
    _save_evidence(
        "tracked-named-project-" + operation,
        {"rows_after_rollback": rows, "native_tracked_nesting_preserved": True},
    )


@pytest.mark.parametrize("operation", ["migrate", "rollback"])
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("activated", [False, True])
def test_lifecycle_preserves_raw_owner_before_version_validation(
    protected_context, operation, cached, wrapped, activated
):
    context, state, warehouse = protected_context
    if activated:
        state.activate_protected_run(context.engine_adapter)
    handle = CachingStateSync(DelegatingStateSync(state)) if wrapped else state
    context._state_sync = handle if cached else None
    adapter = state.engine_adapter
    table = f'"{state.schema}".lifecycle_owner'
    adapter.execute(f"CREATE TABLE {table} (id INT)")
    connection = adapter.connection
    with connection.cursor() as cursor:
        cursor.execute("BEGIN")
        cursor.execute(f"INSERT INTO {table} VALUES (124)")
    error = None
    try:
        with (
            patch.object(context, "_new_state_sync", return_value=handle),
            patch.object(adapter, "execute", side_effect=AssertionError("owner SQL")),
            patch.object(adapter._connection_pool, "commit", side_effect=AssertionError("commit")),
            patch.object(
                adapter._connection_pool, "rollback", side_effect=AssertionError("rollback")
            ),
            patch.object(
                adapter._connection_pool,
                "_connection_factory",
                side_effect=AssertionError("replacement"),
            ),
            patch.object(context, "_load_materializations") as materializations,
        ):
            try:
                getattr(context, operation)()
            except SQLMeshError as ex:
                error = str(ex)
            materializations.assert_not_called()
        status = connection.get_transaction_status()
        connection.rollback()
        fresh = adapter._connection_pool.new_connection()
        try:
            with fresh.cursor() as cursor:
                cursor.execute(f"SELECT id FROM {table}")
                rows = cursor.fetchall()
        finally:
            fresh.close()
        _save_evidence(
            f"lifecycle-owner-{operation}-{cached}-{wrapped}-{activated}",
            {"error": error, "status_before_rollback": status, "rows_after_rollback": rows},
        )
        assert error and "idle, tracked PostgreSQL" in error
        assert status == 2
        assert rows == []
    finally:
        connection.rollback()
        context._state_sync = state


@pytest.mark.parametrize("operation", ["migrate", "rollback"])
def test_lifecycle_refuses_protected_state_before_version_validation(protected_context, operation):
    context, state, warehouse = protected_context
    state.activate_protected_run(context.engine_adapter)
    state.version_state.update_versions(schema_version=9999)
    with (
        patch.object(context, "_new_state_sync", return_value=state),
        patch.object(context, "_load_materializations") as materializations,
    ):
        with pytest.raises(SQLMeshError, match="unsupported on protected run state"):
            getattr(context, operation)()
        materializations.assert_not_called()
    assert state.get_versions(validate=False).schema_version == 9999
    assert state.protected_run_identity() is not None


def test_native_context_migration_and_rollback_accept_unactivated_prior_schema(protected_context):
    context, state, warehouse = protected_context
    adapter = state.engine_adapter
    adapter.execute(f'ALTER TABLE "{state.schema}"._versions DROP COLUMN protected_run')
    state.version_state.update_versions(schema_version=102)
    context._state_sync = None
    handle = CachingStateSync(DelegatingStateSync(state))
    with patch.object(context, "_new_state_sync", return_value=handle):
        context.migrate()
        assert state.get_versions(validate=False).schema_version == 103
        assert state.protected_run_identity() is None
        context.rollback()
    versions = state.get_versions(validate=False)
    assert versions.schema_version == 102
    assert "protected_run" not in adapter.columns(state.version_state.versions_table)
    assert state.protected_run_identity() is None
    _save_evidence(
        "native-context-migrate-rollback-102", {"restored_schema": versions.schema_version}
    )
    context._state_sync = state


@pytest.mark.parametrize("operation", ["migrate", "rollback"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_cached_lifecycle_refuses_raw_owner_before_fresh_handle(
    protected_context, operation, wrapped
):
    context, state, warehouse = protected_context
    context._state_sync = CachingStateSync(DelegatingStateSync(state)) if wrapped else state
    adapter = state.engine_adapter
    table = f'"{state.schema}".cached_lifecycle_owner'
    adapter.execute(f"CREATE TABLE {table} (id INT)")
    connection = adapter.connection
    with connection.cursor() as cursor:
        cursor.execute("BEGIN")
        cursor.execute(f"INSERT INTO {table} VALUES (124)")
    try:
        with patch.object(
            context, "_new_state_sync", side_effect=AssertionError("fresh handle constructed")
        ):
            with pytest.raises(SQLMeshError, match="idle, tracked PostgreSQL"):
                getattr(context, operation)()
        status = connection.get_transaction_status()
        connection.rollback()
        fresh = adapter._connection_pool.new_connection()
        try:
            with fresh.cursor() as cursor:
                cursor.execute(f"SELECT id FROM {table}")
                rows = cursor.fetchall()
        finally:
            fresh.close()
        assert status == 2
        assert rows == []
        _save_evidence(
            f"cached-lifecycle-before-factory-{operation}-{wrapped}",
            {"status_before_rollback": status, "rows_after_rollback": rows},
        )
    finally:
        connection.rollback()
        context._state_sync = state
