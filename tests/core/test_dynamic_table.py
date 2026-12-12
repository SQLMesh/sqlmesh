from contextlib import ExitStack
from unittest.mock import Mock

import pytest
from sqlglot import exp, parse_one

from sqlmesh.core.engine_adapter import TrinoEngineAdapter
from sqlmesh.core.model import DynamicTableKind
from sqlmesh.core.snapshot.evaluator import DynamicTableStrategy, _dynamic_partition_key
from sqlmesh.core.state_sync.checkpoint import RefreshCheckpoint, RefreshRun
from sqlmesh.core.table_changes import ChangeKind, TableChanges
from sqlmesh.utils.errors import SQLMeshError


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT day_id, sum(v) AS total FROM db.t GROUP BY day_id",
        "SELECT t.day_id AS day_id, v FROM db.t AS t WHERE v > 0",
    ],
)
def test_partition_local(sql):
    assert _dynamic_partition_key(parse_one(sql), [exp.column("day_id")]) == "day_id"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT day_id, row_number() OVER (ORDER BY v) AS n FROM db.t",
        "SELECT day_id FROM db.t LIMIT 1",
        "SELECT day_id FROM db.t WHERE v IN (SELECT v FROM db.other)",
        "SELECT day_id FROM db.t JOIN db.x USING (v)",
        "SELECT day_id + 1 AS day_id FROM db.t",
        "SELECT v AS day_id FROM db.t",
        "SELECT day_id FROM db.t GROUP BY ROLLUP(day_id)",
        "SELECT * FROM db.t",
        "SELECT day_id FROM db.t UNION ALL SELECT day_id FROM db.x",
    ],
)
def test_unsafe_partition_pushdown(sql):
    assert not _dynamic_partition_key(parse_one(sql), [exp.column("day_id")])


@pytest.mark.parametrize("mode", ["AUTO", "FULL"])
def test_scheduled_refresh(mode):
    adapter = TrinoEngineAdapter(lambda: None)
    reader = Mock()
    heads = {'"db"."t"': "100", "db.out": "10"}
    reader.current_version.side_effect = heads.__getitem__

    def discover(window):
        if window.previous == window.current:
            return TableChanges(window, ChangeKind.UNCHANGED)
        if not window.previous or not window.partition_column:
            return TableChanges.full(window, "Initial or full")
        return TableChanges(window, ChangeKind.PARTITIONS, frozenset({4}))

    reader.discover.side_effect = discover
    adapter.iceberg_change_reader = Mock(return_value=reader)
    adapter.replace_iceberg_partitions = Mock()
    strategy = DynamicTableStrategy(adapter)
    strategy._replace_query_for_model = Mock()
    model = Mock(kind=DynamicTableKind(refresh_mode=mode), partitioned_by=[exp.column("day_id")])
    state = Mock()
    state.get_refresh_checkpoint.return_value = None
    query = parse_one("SELECT a.day_id FROM db.t AS a")

    def evaluate(fail=False):
        with ExitStack() as stack:
            strategy.run = RefreshRun(state, "prod", stack)
            strategy.insert("db.out", query, model, False, {})
            if fail:
                raise SQLMeshError("blocking audit")
        if state.update_refresh_checkpoint.called:
            state.get_refresh_checkpoint.return_value = (
                state.update_refresh_checkpoint.call_args.args[-1]
            )
            state.update_refresh_checkpoint.reset_mock()

    evaluate()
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
    assert strategy._replace_query_for_model.call_count == (1 if mode == "AUTO" else 3)
    assert adapter.replace_iceberg_partitions.call_count == (2 if mode == "AUTO" else 0)


def test_view_input_always_refreshes():
    strategy = DynamicTableStrategy(TrinoEngineAdapter(lambda: None))
    strategy._replace_query_for_model = Mock()
    query = parse_one("SELECT v.id FROM db.v AS v JOIN db.t AS t ON t.id = v.id")
    strategy.insert(
        "db.out",
        query,
        Mock(),
        False,
        {},
        snapshots={"v": Mock(is_view=True), "t": Mock(is_view=False)},
    )
    strategy._replace_query_for_model.assert_called_once()
