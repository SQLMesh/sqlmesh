# SPDX-License-Identifier: Apache-2.0

import logging
from contextlib import ExitStack
from unittest.mock import Mock

import pytest
from sqlglot import exp, parse_one

from sqlmesh.core.engine_adapter import TrinoEngineAdapter
from sqlmesh.core.model import DynamicTableKind
from sqlmesh.core.refresh import RefreshAction, RefreshPlanner
from sqlmesh.core.snapshot.evaluator import DynamicTableStrategy
from sqlmesh.core.state_sync.checkpoint import RefreshRun
from sqlmesh.core.table_changes import ChangeKind, ChangeWindow, DynamicTableSupport, TableChanges


def planner(sql="SELECT day_id FROM db.src", mode="AUTO"):
    return RefreshPlanner.for_query(
        parse_one(sql),
        [exp.column("day_id")],
        mode,
        DynamicTableSupport(replace_partitions=Mock()),
        "db.out",
        "ERROR",
    )


@pytest.mark.parametrize(
    "sql,mode,reason",
    [
        ("SELECT day_id FROM db.src", "FULL", "requests FULL"),
        ("SELECT day_id FROM db.src JOIN db.b USING (day_id)", "AUTO", "Join"),
        ("SELECT day_id, sum(v) OVER () AS total FROM db.src", "AUTO", "Window"),
        ("SELECT day_id FROM db.src LIMIT 1", "AUTO", "preserve"),
    ],
)
def test_conservative_plan(sql, mode, reason):
    p = planner(sql, mode)
    before = ChangeWindow("db.src", "day_id", "1", "1")
    assert (
        p.plan({"db.src": TableChanges(before, ChangeKind.UNCHANGED)}).action
        == RefreshAction.SKIPPED
    )
    after = ChangeWindow("db.src", "day_id", "1", "2")
    change = TableChanges(after, ChangeKind.PARTITIONS, frozenset({42}))
    result = p.plan({"db.src": change})
    assert result.action == RefreshAction.FULL and reason in result.reason
    assert result.windows == (after,) and not result.partitions


def test_partition_evidence_and_expired_history():
    window = ChangeWindow("db.src", "day_id", "1", "2")
    changes = {"db.src": TableChanges(window, ChangeKind.PARTITIONS, frozenset({2, 4}))}
    result = planner().plan(changes)
    assert result.action == RefreshAction.INCREMENTAL
    assert result.partitions == {2, 4}
    changes["db.other"] = TableChanges.full(
        ChangeWindow("db.other", "day_id", "3", "5"), "Previous snapshot expired"
    )
    result = planner().plan(changes)
    assert result.action == RefreshAction.FULL
    assert result.reason == "Previous snapshot expired"
    assert len(result.windows) == 2


def test_refresh_events_follow_write_and_checkpoint(caplog):
    caplog.set_level(logging.INFO, logger="sqlmesh.core.refresh")
    adapter = TrinoEngineAdapter(lambda: None)
    adapter.get_catalog_type_from_table = Mock(return_value="iceberg")
    reader = Mock()
    heads = {'"db"."src"': "1", "db.out": "10"}
    reader.current_version.side_effect = heads.__getitem__
    reader.discover.side_effect = lambda w: (
        TableChanges(w, ChangeKind.UNCHANGED)
        if w.previous == w.current
        else TableChanges(w, ChangeKind.PARTITIONS, frozenset({7, 8}))
    )
    adapter.iceberg_change_reader = Mock(return_value=reader)
    adapter.replace_iceberg_partitions = Mock()
    strategy = DynamicTableStrategy(adapter)
    strategy._replace_query_for_model = Mock()
    model = Mock(kind=DynamicTableKind(), partitioned_by=[exp.column("day_id")])

    state = Mock()
    state.get_refresh_checkpoint.return_value = None
    state.update_refresh_checkpoint.side_effect = lambda *args: setattr(
        state.get_refresh_checkpoint, "return_value", args[-1]
    )
    notices = []

    def run(failure=None):
        caplog.clear()
        with ExitStack() as stack:
            strategy.run = RefreshRun(state, "dev", stack, notices.append)
            strategy.insert("db.out", parse_one("SELECT day_id FROM db.src"), model, False, {})
            assert events()[-1]["outcome"] == "PLANNED"
            if failure:
                raise failure

    def events():
        return [r.dynamic_refresh for r in caplog.records if hasattr(r, "dynamic_refresh")]

    run()
    start, end = events()
    assert start["run_id"] == end["run_id"]
    assert start["decision"] == "FULL" and not start["write_completed"]
    assert end["environment"] == "dev" and end["write_completed"]
    assert end["checkpoint"] == "ADVANCED" and end["outcome"] == "SUCCEEDED"
    run()
    end = events()[-1]
    assert end["decision"] == "SKIPPED" and end["checkpoint"] == "UNCHANGED"
    assert not end["write_completed"]
    heads['"db"."src"'] = "2"
    with pytest.raises(ValueError):
        run(ValueError("audit"))
    end = events()[-1]
    assert end["outcome"] == "FAILED" and end["write_completed"]
    assert end["checkpoint"] == "NOT_CONFIRMED"
    assert end["partition_count"] == 2 and end["decision"] == "INCREMENTAL"
    assert end["sources"] == [dict(table='"db"."src"', previous="1", current="2")]
    assert "FAILED" in notices[-1]
    adapter.replace_iceberg_partitions.side_effect = RuntimeError("merge")
    with pytest.raises(RuntimeError):
        run()
    assert not events()[-1]["write_completed"]
    adapter.replace_iceberg_partitions.side_effect = None
    state.update_refresh_checkpoint.side_effect = RuntimeError("state")
    with pytest.raises(RuntimeError):
        run()
    assert events()[-1]["checkpoint"] == "NOT_CONFIRMED"
    assert events()[-1]["outcome"] == "FAILED"
    assert len(notices) == 5
