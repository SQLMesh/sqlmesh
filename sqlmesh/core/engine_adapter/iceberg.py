# SPDX-License-Identifier: Apache-2.0

"""Read Iceberg snapshot IDs through Trino."""

from __future__ import annotations

import typing as t

from sqlglot import exp

from sqlmesh.core.table_changes import TableChangeReader
from sqlmesh.utils.errors import SQLMeshError

if t.TYPE_CHECKING:
    from sqlmesh.core.engine_adapter.trino import TrinoEngineAdapter


def _table(name: str) -> exp.Table:
    table = exp.to_table(name, dialect="trino")
    if not table.db or not all(isinstance(part, exp.Identifier) for part in table.parts):
        raise SQLMeshError("Expected a schema-qualified Iceberg table")
    return exp.table_(table.name, db=table.db, catalog=table.catalog or None, quoted=True)


def _metadata(table: exp.Table, suffix: str) -> str:
    return exp.table_(
        f"{table.name}${suffix}", db=table.db, catalog=table.catalog or None, quoted=True
    ).sql("trino")


class TrinoIcebergReader(TableChangeReader):
    """Resolve the snapshot on the main branch."""

    def __init__(self, adapter: TrinoEngineAdapter):
        self.adapter = adapter

    def current_version(self, table: str) -> str:
        refs = _metadata(_table(table), "refs")
        row = self.adapter.fetchone(f"SELECT snapshot_id FROM {refs} WHERE name = 'main'")
        if not row or row[0] is None:
            raise SQLMeshError(f"No main snapshot for {table}")
        return str(row[0])
