# SPDX-License-Identifier: Apache-2.0

from contextlib import ExitStack, contextmanager
from unittest.mock import Mock

import pytest
from sqlglot import exp, parse_one

from sqlmesh.core.engine_adapter import TrinoEngineAdapter
from sqlmesh.core.model import DynamicTableKind
from sqlmesh.core.snapshot.evaluator import DynamicTableStrategy
from sqlmesh.core.state_sync.checkpoint import RefreshCheckpoint, RefreshRun
from sqlmesh.core.table_changes import ChangeKind, TableChanges
from sqlmesh.utils.errors import SQLMeshError


@pytest.mark.parametrize("mode", ["AUTO", "FULL"])
def test_scheduled_refresh(mode):
    adapter = TrinoEngineAdapter(lambda: None)
    adapter.get_catalog_type_from_table = Mock(return_value="iceberg")
    reader = Mock()
    heads = {'"db"."t"': "100", "db.out": "10"}
    reader.current_version.side_effect = heads.__getitem__

    def discover(window):
        if window.previous == window.current:
            return TableChanges(window, ChangeKind.UNCHANGED)
        return TableChanges.full(window, "Source snapshot changed")

    reader.discover.side_effect = discover
    adapter.iceberg_change_reader = Mock(return_value=reader)
    strategy = DynamicTableStrategy(adapter)
    strategy._replace_query_for_model = Mock()
    model = Mock(kind=DynamicTableKind(refresh_mode=mode), partitioned_by=[exp.column("day_id")])

    state = Mock()
    held = set()

    @contextmanager
    def claim(target):
        assert target not in held
        held.add(target)
        try:
            yield
        finally:
            held.remove(target)

    state.lock_refresh_target.side_effect = claim
    state.get_refresh_checkpoint.return_value = None
    query = parse_one("SELECT a.day_id FROM db.t AS a")

    def evaluate(fail=False, concurrent_write=False):
        with ExitStack() as stack:
            strategy.run = RefreshRun(state, "prod", stack)
            strategy.insert("db.out", query, model, False, {})
            assert held == {"db.out"}
            if concurrent_write:
                heads["db.out"] = "other-writer"
            if fail:
                raise SQLMeshError("blocking audit")
        if state.update_refresh_checkpoint.called:
            state.get_refresh_checkpoint.return_value = (
                state.update_refresh_checkpoint.call_args.args[-1]
            )
            state.update_refresh_checkpoint.reset_mock()

    evaluate()
    assert not held
    checkpoint = state.get_refresh_checkpoint.return_value
    assert isinstance(checkpoint, RefreshCheckpoint)
    pinned = strategy._replace_query_for_model.call_args.args[2].sql("trino")
    assert "FOR VERSION AS OF 100 AS a" in pinned
    assert "VERSION" not in query.sql("trino")
    evaluate()
    assert strategy._replace_query_for_model.call_count == 1
    heads['"db"."t"'] = "101"
    with pytest.raises(SQLMeshError, match="blocking audit"):
        evaluate(fail=True)
    state.update_refresh_checkpoint.assert_not_called()
    evaluate()
    assert strategy._replace_query_for_model.call_count == 3

    heads['"db"."t"'] = "102"
    with pytest.raises(SQLMeshError, match="target changed"):
        evaluate(concurrent_write=True)
    state.update_refresh_checkpoint.assert_not_called()
    strategy._replace_query_for_model.reset_mock()
    evaluate()
    strategy._replace_query_for_model.assert_called_once()


def test_view_input_requires_explicit_fallback():
    strategy = DynamicTableStrategy(TrinoEngineAdapter(lambda: None))
    strategy._replace_query_for_model = Mock()
    query = parse_one("SELECT v.id FROM db.v AS v JOIN db.t AS t ON t.id = v.id")
    with pytest.raises(SQLMeshError, match="views have no snapshot"):
        strategy.insert(
            "db.out",
            query,
            Mock(kind=DynamicTableKind()),
            False,
            {},
            snapshots={"v": Mock(is_view=True)},
        )
    strategy.insert(
        "db.out",
        query,
        Mock(kind=DynamicTableKind(on_unsupported="FULL")),
        False,
        {},
        snapshots={"v": Mock(is_view=True), "t": Mock(is_view=False)},
    )
    strategy._replace_query_for_model.assert_called_once()


@pytest.mark.parametrize("connector", ["hive", "delta_lake", "postgresql"])
def test_mixed_connector_is_all_or_nothing(connector):
    adapter = TrinoEngineAdapter(lambda: None)
    adapter.get_catalog_type = lambda name: "iceberg" if name == "lake" else connector
    adapter.iceberg_change_reader = Mock()
    strategy = DynamicTableStrategy(adapter)
    strategy._replace_query_for_model = Mock()
    query = parse_one("SELECT a.id FROM lake.db.a AS a JOIN other.db.b AS b ON a.id=b.id")
    model = Mock(kind=DynamicTableKind())
    with pytest.raises(SQLMeshError, match=f"{connector} connector.*on_unsupported FULL"):
        strategy.insert("lake.db.out", query, model, False, {})
    strategy._replace_query_for_model.assert_not_called()
    model.kind = DynamicTableKind(on_unsupported="FULL")
    strategy.insert("lake.db.out", query, model, False, {})
    assert strategy._replace_query_for_model.call_args.args[2] == query
    adapter.iceberg_change_reader.assert_not_called()
    assert (
        connector in adapter.dynamic_table_support("other.db.out", ["lake.db.a"]).unsupported_reason
    )


def test_metadata_access_errors_are_not_format_fallbacks():
    adapter = TrinoEngineAdapter(lambda: None)
    adapter.get_catalog_type = Mock(return_value="iceberg")
    adapter.fetchone = Mock(side_effect=PermissionError("access denied"))
    strategy = DynamicTableStrategy(adapter)
    strategy._replace_query_for_model = Mock()
    with pytest.raises(PermissionError, match="access denied"):
        strategy.insert(
            "lake.db.out",
            parse_one("SELECT id FROM lake.db.a"),
            Mock(kind=DynamicTableKind(on_unsupported="FULL"), partitioned_by=[]),
            False,
            {},
        )
    strategy._replace_query_for_model.assert_not_called()


def test_adapter_refresh_hooks():
    from sqlmesh.core.table_changes import DynamicTableSupport

    adapter = TrinoEngineAdapter(lambda: None)
    strategy = DynamicTableStrategy(adapter)
    strategy._replace_query_for_model = Mock()
    model = Mock(kind=DynamicTableKind(), partitioned_by=[exp.column("day_id")])
    query = parse_one("SELECT day_id FROM db.a")
    adapter.dynamic_table_support = Mock()
    reader = Mock()
    reader.current_version.return_value = "123"
    adapter.dynamic_table_support.return_value = DynamicTableSupport(
        reader=reader, pin=adapter.pin_iceberg_snapshot
    )
    strategy.insert("db.target", query, model, False, {})
    sql = strategy._replace_query_for_model.call_args.args[2].sql("trino")
    assert "FOR VERSION AS OF 123" in sql


def test_unsupported_duckdb_plan(tmp_path):
    from sqlmesh import Context
    from sqlmesh.utils.errors import PlanError

    (tmp_path / "config.yaml").write_text(
        "gateways:\n  local:\n    connection:\n      type: duckdb\n"
        "model_defaults:\n  dialect: duckdb\n"
    )
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "orders.sql").write_text(
        "MODEL (name db.orders, kind DYNAMIC_TABLE); SELECT id FROM db.raw_orders"
    )
    ctx = Context(paths=tmp_path)
    try:
        with pytest.raises(PlanError, match="duckdb.*on_unsupported FULL"):
            ctx.plan_builder("prod")
    finally:
        ctx.close()
