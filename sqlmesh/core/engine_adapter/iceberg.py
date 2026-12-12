"""Iceberg discovery for one integer identity partition field and a fixed table layout."""

from __future__ import annotations

import typing as t

from sqlglot import exp, parse_one
from sqlglot.errors import ParseError

from sqlmesh.core.table_changes import ChangeKind, ChangeWindow, TableChangeReader, TableChanges
from sqlmesh.utils.errors import SQLMeshError

if t.TYPE_CHECKING:
    from pyiceberg.catalog import Catalog
    from pyiceberg.table import Table
    from sqlmesh.core.engine_adapter.trino import TrinoEngineAdapter


def _table(name: str) -> exp.Table:
    table = exp.to_table(name, dialect="trino")
    if not table.db or not all(isinstance(part, exp.Identifier) for part in table.parts):
        raise SQLMeshError("Expected a schema-qualified Iceberg table")
    return exp.table_(table.name, db=table.db, catalog=table.catalog or None, quoted=True)


def _partitions(window: ChangeWindow, keys: t.Set[int]) -> TableChanges:
    if not keys:
        return TableChanges.full(window, "No partition evidence for different snapshots")
    return TableChanges(window, ChangeKind.PARTITIONS, frozenset(keys))


def _metadata(table: exp.Table, suffix: str) -> str:
    return exp.table_(
        f"{table.name}${suffix}", db=table.db, catalog=table.catalog or None, quoted=True
    ).sql("trino")


def _identity(ddl: str, column: str) -> bool:
    try:
        create = parse_one(ddl, dialect="trino")
    except ParseError:
        return False
    properties = create.args.get("properties")
    if not properties or not isinstance(create.this, exp.Schema):
        return False
    return any(
        prop.name.lower() == "partitioning"
        and prop.args.get("value") == exp.Array(expressions=[exp.Literal.string(column)])
        for prop in properties.expressions
    ) and any(
        field.name == column and field.kind is not None and field.kind.is_type("INT", "BIGINT")
        for field in create.this.expressions
        if isinstance(field, exp.ColumnDef)
    )


class TrinoIcebergReader(TableChangeReader):
    """Use Trino's Iceberg metadata tables for retained forward snapshot paths."""

    def __init__(self, adapter: TrinoEngineAdapter):
        self.adapter = adapter

    def current_version(self, table: str) -> str:
        refs = _metadata(_table(table), "refs")
        row = self.adapter.fetchone(f"SELECT snapshot_id FROM {refs} WHERE name = 'main'")
        if not row or row[0] is None:
            raise SQLMeshError(f"No main snapshot for {table}")
        return str(row[0])

    def _discover(self, window: ChangeWindow) -> TableChanges:
        if not window.partition_column:
            return TableChanges.full(window, "Full refresh requested")
        table = _table(window.table)
        if self.current_version(window.table) != window.current:
            return TableChanges.full(window, "Current snapshot has moved")
        ddl = self.adapter.fetchone(f"SHOW CREATE TABLE {table.sql('trino')}")
        if not ddl or not _identity(ddl[0], window.partition_column):
            return TableChanges.full(window, "Expected one integer identity partition")
        snapshots = {
            str(sid): (parent, summary)
            for sid, parent, summary in self.adapter.fetchall(
                f"SELECT snapshot_id, parent_id, summary FROM {_metadata(table, 'snapshots')}"
            )
        }
        # Require independent evidence of completeness for every commit.
        counts: t.Dict[int, int] = {}
        current = window.current
        while current != window.previous:
            if current not in snapshots or int(current) in counts:
                return TableChanges.full(window, "Not a retained forward snapshot path")
            parent, summary = snapshots[current]
            count = (summary or {}).get("changed-partition-count")
            if not count or not str(count).isdigit() or int(count) == 0:
                return TableChanges.full(window, "Missing changed partition count")
            counts[int(current)] = int(count)
            current = str(parent)
        if current not in snapshots:
            return TableChanges.full(window, "Previous snapshot expired")

        # Current entries can omit files removed by earlier commits.
        entries = _metadata(table, "entries" if len(counts) == 1 else "all_entries")
        column = exp.to_identifier(window.partition_column, quoted=True).sql("trino")
        ids = ", ".join(map(str, counts))
        rows = self.adapter.fetchall(
            f"SELECT DISTINCT snapshot_id, data_file.partition.{column}, "
            f"data_file.spec_id, data_file.content FROM {entries} "
            f"WHERE status IN (1, 2) AND snapshot_id IN ({ids})"
        )
        if self.current_version(window.table) != window.current:
            return TableChanges.full(window, "Snapshot changed during discovery")
        found: t.Dict[int, t.Set[int]] = {sid: set() for sid in counts}
        for sid, key, spec, content in rows:
            if sid not in found or spec != 0 or content not in (0, 1) or type(key) is not int:
                return TableChanges.full(window, "Unsupported Iceberg file or partition")
            found[sid].add(key)
        if any(len(found[sid]) != count for sid, count in counts.items()):
            return TableChanges.full(window, "Incomplete Iceberg change entries")
        return _partitions(window, {key for keys in found.values() for key in keys})


class PyIcebergReader(TableChangeReader):
    """Read immutable endpoints through an explicitly supplied PyIceberg catalog."""

    def __init__(self, catalog: Catalog):
        self.catalog = catalog

    def _load(self, name: str) -> Table:
        table = _table(name)
        if table.catalog and table.catalog != self.catalog.name:
            raise SQLMeshError(f"Unexpected Iceberg catalog: {table.catalog}")
        return self.catalog.load_table((table.db, table.name))

    def current_version(self, table: str) -> str:
        snapshot = self._load(table).current_snapshot()
        if snapshot is None:
            raise SQLMeshError(f"No main snapshot for {table}")
        return str(snapshot.snapshot_id)

    def _discover(self, window: ChangeWindow) -> TableChanges:
        from pyiceberg.manifest import DataFileContent
        from pyiceberg.transforms import IdentityTransform
        from pyiceberg.types import IntegerType, LongType

        table = self._load(window.table)
        assert window.previous is not None
        old = table.snapshot_by_id(int(window.previous))
        new = table.snapshot_by_id(int(window.current))
        if old is None or new is None:
            return TableChanges.full(window, "Snapshot no longer available")
        spec = table.spec()
        if len(spec.fields) != 1 or len(table.specs()) != 1:
            return TableChanges.full(window, "Unsupported partition spec or evolution")
        field = spec.fields[0]
        source = table.schema().find_field(field.source_id)
        if (
            source.name != window.partition_column
            or not isinstance(field.transform, IdentityTransform)
            or not isinstance(source.field_type, (IntegerType, LongType))
        ):
            return TableChanges.full(window, "Expected one integer identity partition")

        left, right = [
            {m.manifest_path: m for m in snapshot.manifests(table.io)} for snapshot in (old, new)
        ]
        # Compaction can rewrite manifests while carrying unchanged files forward.
        # Cancel identical live files before projecting the remaining partition keys.
        delta: t.Set[t.Tuple[int, str, int]] = set()
        for path in left.keys() ^ right.keys():
            manifest = left.get(path) or right[path]
            if manifest.partition_spec_id != spec.spec_id:
                return TableChanges.full(window, "Partition spec changed")
            for entry in manifest.fetch_manifest_entry(table.io, discard_deleted=True):
                file = entry.data_file
                if file.content not in (DataFileContent.DATA, DataFileContent.POSITION_DELETES):
                    return TableChanges.full(window, "Unsupported delete file")
                key = file.partition[0]
                if type(key) is not int:
                    return TableChanges.full(window, "Unsupported partition value")
                delta.symmetric_difference_update([(int(file.content), file.file_path, key)])
        return _partitions(window, {key for _, _, key in delta})
