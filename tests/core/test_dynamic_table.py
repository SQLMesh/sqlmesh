# SPDX-License-Identifier: Apache-2.0

import re
import typing as t
from contextlib import ExitStack
from unittest.mock import Mock

import duckdb  # noqa: TID253
import pytest
from sqlglot import exp, parse_one

from sqlmesh.core.engine_adapter import TrinoEngineAdapter
from sqlmesh.core.model import DynamicTableKind
from sqlmesh.core.snapshot.evaluator import DynamicTableStrategy
from sqlmesh.core.refresh import _dynamic_partition_key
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
    adapter.get_catalog_type_from_table = Mock(return_value="iceberg")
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

    def evaluate(fail=False, concurrent_write=False):
        with ExitStack() as stack:
            strategy.run = RefreshRun(state, "prod", stack)
            strategy.insert("db.out", query, model, False, {})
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


class _Warehouse:
    """One Iceberg source and target. The target records which source version it holds."""

    SOURCE = '"db"."t"'
    TARGET = "db.out"

    def __init__(self) -> None:
        self.source = 1
        self.snapshot = 0
        self.data: t.Optional[str] = None

    def version(self, name: str) -> str:
        return str(self.source) if name == self.SOURCE else f"s{self.snapshot}"

    def replace(self, query: exp.Query) -> None:
        match = re.search(r"FOR VERSION AS OF (\d+)", query.sql("trino"))
        assert match
        self.snapshot += 1
        self.data = match.group(1)


class _Writer:
    """Drive one scheduled refresh through the strategy against real checkpoint state."""

    def __init__(self, state: t.Any, warehouse: _Warehouse, environment: str) -> None:
        adapter = TrinoEngineAdapter(lambda: None)
        adapter.get_catalog_type_from_table = Mock(return_value="iceberg")  # type: ignore
        reader = Mock()
        reader.current_version.side_effect = warehouse.version

        def discover(window: t.Any) -> TableChanges:
            if window.previous == window.current:
                return TableChanges(window, ChangeKind.UNCHANGED)
            return TableChanges.full(window, "Source snapshot changed")

        reader.discover.side_effect = discover
        adapter.iceberg_change_reader = Mock(return_value=reader)  # type: ignore
        self.strategy = DynamicTableStrategy(adapter)
        self.before_write: t.Callable[[], None] = lambda: None
        self.writes = 0

        def replace(model: t.Any, table: str, query: exp.Query, *args: t.Any, **kw: t.Any) -> None:
            self.before_write()
            self.writes += 1
            warehouse.replace(query)

        self.strategy._replace_query_for_model = replace  # type: ignore
        self.state = state
        self.environment = environment
        self.stack: t.Optional[ExitStack] = None

    def start(self) -> None:
        """Read the checkpoint, decide and write. Publication waits for finish."""
        self.stack = ExitStack()
        self.strategy.run = RefreshRun(self.state, self.environment, self.stack)
        model = Mock(kind=DynamicTableKind(), partitioned_by=[exp.column("x")])
        query = parse_one(f"SELECT a.x FROM {_Warehouse.SOURCE} AS a")
        self.strategy.insert(_Warehouse.TARGET, query, model, False, {})

    def finish(self) -> bool:
        """Publish the checkpoint after audits. Return whether publication succeeded."""
        assert self.stack
        try:
            self.stack.close()
        except SQLMeshError:
            return False
        return True

    def run(self) -> bool:
        self.start()
        return self.finish()


@pytest.fixture
def shared_state(tmp_path):
    from sqlmesh.core.engine_adapter import create_engine_adapter
    from sqlmesh.core.state_sync import EngineAdapterStateSync

    adapter = create_engine_adapter(lambda: duckdb.connect(str(tmp_path / "state.db")), "duckdb")
    state = EngineAdapterStateSync(adapter, schema="mesh", cache_dir=tmp_path)
    state.migrate()
    try:
        yield state
    finally:
        state.close()


def _assert_converges(state: t.Any, warehouse: _Warehouse) -> None:
    """After any overlap, one later run brings the table current and the next one skips."""
    follow_up = _Writer(state, warehouse, "prod")
    assert follow_up.run()
    assert warehouse.data == str(warehouse.source)
    settled = _Writer(state, warehouse, "dev")
    assert settled.run()
    assert settled.writes == 0
    checkpoint = state.get_refresh_checkpoint(_Warehouse.TARGET)
    assert checkpoint.output_version == warehouse.version(_Warehouse.TARGET)
    assert checkpoint.sources[0][2] == warehouse.data


def _assert_checkpoint_describes_table(state: t.Any, warehouse: _Warehouse) -> None:
    """A checkpoint naming the current target snapshot names the data it holds."""
    checkpoint = state.get_refresh_checkpoint(_Warehouse.TARGET)
    if checkpoint and checkpoint.output_version == warehouse.version(_Warehouse.TARGET):
        assert checkpoint.sources[0][2] == warehouse.data


@pytest.mark.parametrize("publish_first", ["a", "b"])
def test_overlapping_full_refreshes_both_write_before_either_publishes(shared_state, publish_first):
    warehouse = _Warehouse()
    _Writer(shared_state, warehouse, "prod").run()
    a, b = _Writer(shared_state, warehouse, "prod"), _Writer(shared_state, warehouse, "dev")
    warehouse.source = 2
    a.start()
    warehouse.source = 3
    b.start()
    first, second = (a, b) if publish_first == "a" else (b, a)
    results = [first.finish(), second.finish()]
    # Only the last writer can publish, and only one publication succeeds.
    assert results.count(True) == 1
    _assert_checkpoint_describes_table(shared_state, warehouse)
    _assert_converges(shared_state, warehouse)


@pytest.mark.parametrize("publish_first", ["inner", "outer"])
def test_overlapping_full_refresh_writes_between_decision_and_write(shared_state, publish_first):
    """The inner writer decides and writes after the outer one decided but before it writes."""
    warehouse = _Warehouse()
    _Writer(shared_state, warehouse, "prod").run()
    outer, inner = (
        _Writer(shared_state, warehouse, "prod"),
        _Writer(shared_state, warehouse, "dev"),
    )

    def inner_refresh() -> None:
        warehouse.source = 3
        inner.start()
        if publish_first == "inner":
            inner.finish()

    outer.before_write = inner_refresh
    warehouse.source = 2
    outer.start()
    outer_published = outer.finish()
    if publish_first == "outer":
        # The outer writer wrote last, so it publishes and the inner one fails.
        assert outer_published
        assert not inner.finish()
    else:
        # The inner writer already published, so the outer one fails at publication.
        assert not outer_published
    _assert_checkpoint_describes_table(shared_state, warehouse)
    _assert_converges(shared_state, warehouse)


def test_overlapping_skip_and_full_refresh(shared_state):
    """A writer that decides to skip must not publish over a concurrent rebuild."""
    warehouse = _Warehouse()
    _Writer(shared_state, warehouse, "prod").run()
    skipper, writer = (
        _Writer(shared_state, warehouse, "prod"),
        _Writer(shared_state, warehouse, "dev"),
    )
    skipper.start()
    assert skipper.writes == 0
    warehouse.source = 2
    assert writer.run()
    assert not skipper.finish()
    _assert_checkpoint_describes_table(shared_state, warehouse)
    _assert_converges(shared_state, warehouse)


def test_overlapping_publication_after_target_check(shared_state):
    """A writer that passed its target check still loses to one that published first."""
    warehouse = _Warehouse()
    _Writer(shared_state, warehouse, "prod").run()
    late, early = (
        _Writer(shared_state, warehouse, "prod"),
        _Writer(shared_state, warehouse, "dev"),
    )
    publish = shared_state.update_refresh_checkpoint

    def early_refresh_then_publish(*args: t.Any) -> None:
        shared_state.update_refresh_checkpoint = publish
        warehouse.source = 3
        assert early.run()
        publish(*args)

    warehouse.source = 2
    late.start()
    shared_state.update_refresh_checkpoint = early_refresh_then_publish
    assert not late.finish()
    _assert_checkpoint_describes_table(shared_state, warehouse)
    _assert_converges(shared_state, warehouse)


class _PartitionedWarehouse:
    """Commits touch partitions of one source. The target keeps a value per partition."""

    SOURCE = '"db"."t"'
    TARGET = "db.out"

    def __init__(self) -> None:
        # Version 0: p1=a0, p2=b0. Commit 1 touches p1. Commit 2 touches p1 and p2.
        self.versions = [{1: "a0", 2: "b0"}, {1: "a1", 2: "b0"}, {1: "a2", 2: "b2"}]
        self.touched = [set(), {1}, {1, 2}]
        self.source = 0
        self.snapshot = 0
        self.rows: t.Dict[int, str] = {}

    def version(self, name: str) -> str:
        return str(self.source) if name == self.SOURCE else f"s{self.snapshot}"

    def discover(self, window: t.Any) -> TableChanges:
        if window.previous is None:
            return TableChanges.full(window, "No previous version")
        if window.previous == window.current:
            return TableChanges(window, ChangeKind.UNCHANGED)
        keys = set().union(*self.touched[int(window.previous) + 1 : int(window.current) + 1])
        return TableChanges(window, ChangeKind.PARTITIONS, frozenset(keys))

    @staticmethod
    def pinned(query: exp.Query) -> int:
        match = re.search(r"FOR VERSION AS OF (\d+)", query.sql("trino"))
        assert match
        return int(match.group(1))

    def replace(self, query: exp.Query) -> None:
        self.snapshot += 1
        self.rows = dict(self.versions[self.pinned(query)])

    def merge(self, query: exp.Query, partitions: t.Set[int]) -> None:
        source = self.versions[self.pinned(query)]
        self.snapshot += 1
        for key in partitions:
            self.rows[key] = source[key]


class _PartitionWriter:
    def __init__(self, state: t.Any, warehouse: _PartitionedWarehouse, environment: str) -> None:
        adapter = TrinoEngineAdapter(lambda: None)
        adapter.get_catalog_type_from_table = Mock(return_value="iceberg")  # type: ignore
        reader = Mock()
        reader.current_version.side_effect = warehouse.version
        reader.discover.side_effect = warehouse.discover
        adapter.iceberg_change_reader = Mock(return_value=reader)  # type: ignore
        self.before_write: t.Callable[[], None] = lambda: None
        self.merges = 0
        self.writes = 0

        def merge(table: str, query: exp.Query, column: str, partitions: t.Set[int]) -> None:
            self.before_write()
            self.merges += 1
            self.writes += 1
            warehouse.merge(query, partitions)

        def replace(model: t.Any, table: str, query: exp.Query, *args: t.Any, **kw: t.Any) -> None:
            self.before_write()
            self.writes += 1
            warehouse.replace(query)

        adapter.replace_iceberg_partitions = merge  # type: ignore
        self.strategy = DynamicTableStrategy(adapter)
        self.strategy._replace_query_for_model = replace  # type: ignore
        self.state = state
        self.environment = environment
        self.stack: t.Optional[ExitStack] = None

    def start(self) -> None:
        self.stack = ExitStack()
        self.strategy.run = RefreshRun(self.state, self.environment, self.stack)
        model = Mock(kind=DynamicTableKind(), partitioned_by=[exp.column("day_id")])
        query = parse_one(f"SELECT a.day_id, a.v FROM {_PartitionedWarehouse.SOURCE} AS a")
        self.strategy.insert(_PartitionedWarehouse.TARGET, query, model, False, {})

    def finish(self) -> bool:
        assert self.stack
        try:
            self.stack.close()
        except SQLMeshError:
            return False
        return True

    def run(self) -> bool:
        self.start()
        return self.finish()


@pytest.mark.parametrize("publish_first", ["older", "newer"])
def test_overlapping_partition_refreshes_converge(shared_state, publish_first):
    """The newer writer merges first and the older one merges last over it."""
    warehouse = _PartitionedWarehouse()
    assert _PartitionWriter(shared_state, warehouse, "prod").run()
    older = _PartitionWriter(shared_state, warehouse, "prod")
    newer = _PartitionWriter(shared_state, warehouse, "dev")

    def newer_refresh() -> None:
        warehouse.source = 2
        newer.start()
        if publish_first == "newer":
            newer.finish()

    older.before_write = newer_refresh
    warehouse.source = 1
    older.start()
    older.finish()
    if publish_first == "older":
        newer.finish()
    assert older.merges == newer.merges == 1
    # The older merge overwrote p1 with a1 on top of the newer b2: no source version matches.
    assert warehouse.rows == {1: "a1", 2: "b2"}
    assert warehouse.rows not in warehouse.versions

    follow_up = _PartitionWriter(shared_state, warehouse, "prod")
    assert follow_up.run()
    assert warehouse.rows == warehouse.versions[2]
    settled = _PartitionWriter(shared_state, warehouse, "dev")
    assert settled.run()
    assert settled.writes == 0
