from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlglot import exp, parse_one

from sqlmesh.core.engine_adapter import TrinoEngineAdapter
from sqlmesh.core.engine_adapter.iceberg import PyIcebergReader, TrinoIcebergReader
from sqlmesh.core.table_changes import ChangeKind, ChangeWindow
from sqlmesh.utils.errors import SQLMeshError

WINDOW = ChangeWindow('ice.db."daily orders"', "day_id", "10", "7")
DDL = "CREATE TABLE db.t (day_id bigint) WITH (partitioning=ARRAY['day_id'])"
HISTORY = [(10, None, {}), (7, 10, {"changed-partition-count": "2"})]


def reader(rows, *, history=HISTORY, ddl=DDL, head=7):
    adapter = Mock()
    adapter.fetchone.side_effect = [(7,), (ddl,), (head,)]
    adapter.fetchall.side_effect = [history, rows]
    return TrinoIcebergReader(adapter)


def test_pin():
    adapter = TrinoEngineAdapter(lambda: None)
    table = parse_one("SELECT * FROM db.t AS x", dialect="trino").find(exp.Table)
    pinned = adapter.pin_iceberg_snapshot(table, "7")
    assert pinned.sql("trino") == "db.t FOR VERSION AS OF 7 AS x"
    assert not table.args.get("version")
    with pytest.raises(SQLMeshError, match="already"):
        adapter.pin_iceberg_snapshot(pinned, "10")


def test_trino_move():
    source = reader([(7, 3, 0, 1), (7, 4, 0, 0)])
    changes = source.discover(WINDOW)
    assert changes.kind == ChangeKind.PARTITIONS
    assert changes.partitions == {3, 4}
    assert '"ice"."db"."daily orders$entries"' in source.adapter.fetchall.call_args.args[0]


def test_trino_crosses_commits():
    history = [
        (10, None, {}),
        (11, 10, {"changed-partition-count": "1"}),
        (7, 11, {"changed-partition-count": "1"}),
    ]
    source = reader([(7, 4, 0, 1), (11, 3, 0, 0)], history=history)
    assert source.discover(WINDOW).partitions == {3, 4}
    assert "$all_entries" in source.adapter.fetchall.call_args.args[0]


@pytest.mark.parametrize(
    "overrides",
    [
        {"history": HISTORY[1:]},
        {"history": [(7, None, {}), (10, 7, {})]},
        {"history": [(10, None, {}), (7, 10, {})]},
        {"history": [(7, 7, {"changed-partition-count": "1"})]},
        {"ddl": DDL.replace("['day_id']", "['bucket(day_id, 8)']")},
        {"ddl": DDL.replace("bigint", "varchar")},
        {"head": 11},
    ],
)
def test_trino_requires_rebuild(overrides):
    result = reader([(7, 3, 0, 1), (7, 4, 0, 0)], **overrides).discover(WINDOW)
    assert result.kind == ChangeKind.FULL and result.reason


@pytest.mark.parametrize("second", [(7, None, 0, 0), (7, 3, 0, 1), (7, 4, 1, 0), (7, 4, 0, 2)])
def test_trino_rejects_ambiguous_entries(second):
    assert reader([(7, 3, 0, 0), second]).discover(WINDOW).kind == ChangeKind.FULL


def test_missing_main():
    adapter = Mock()
    adapter.fetchone.return_value = None
    with pytest.raises(SQLMeshError, match="No main"):
        TrinoIcebergReader(adapter).current_version(WINDOW.table)


def test_manifest_comparison():
    pytest.importorskip("pyiceberg")
    from pyiceberg.manifest import DataFileContent
    from pyiceberg.transforms import IdentityTransform
    from pyiceberg.types import LongType

    def manifest(path, files):
        m = Mock(manifest_path=path, partition_spec_id=0)
        m.fetch_manifest_entry.return_value = [
            SimpleNamespace(
                data_file=SimpleNamespace(
                    file_path=f, partition=[day], content=DataFileContent.DATA
                )
            )
            for f, day in files
        ]
        return m

    catalog = Mock()
    catalog.name = "ice"
    table = catalog.load_table.return_value
    field = SimpleNamespace(transform=IdentityTransform(), source_id=1)
    table.spec.return_value = SimpleNamespace(spec_id=0, fields=[field])
    table.specs.return_value = {0: table.spec.return_value}
    table.schema.return_value.find_field.return_value = SimpleNamespace(
        name="day_id", field_type=LongType()
    )
    shared = manifest("shared", [])
    before, after = Mock(), Mock()
    before.manifests.return_value = [shared, manifest("a", [("same", 1), ("old", 2)])]
    after.manifests.return_value = [shared, manifest("b", [("same", 1), ("new", 3)])]
    table.snapshot_by_id.side_effect = {10: before, 7: after}.get
    source = PyIcebergReader(catalog)
    assert source.discover(WINDOW).partitions == {2, 3}
    catalog.load_table.assert_called_with(("db", "daily orders"))
    shared.fetch_manifest_entry.assert_not_called()
    assert source.discover(ChangeWindow(WINDOW.table, "day_id", "7", "10")).partitions == {2, 3}
    assert source.discover(ChangeWindow(WINDOW.table, "day_id", "5", "10")).kind == ChangeKind.FULL
