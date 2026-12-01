from __future__ import annotations

import logging
import typing as t

from sqlglot import __version__ as SQLGLOT_VERSION
from sqlglot import exp
from sqlglot.helper import seq_get

from sqlmesh.core.engine_adapter import EngineAdapter
from sqlmesh.core.state_sync.db.utils import (
    fetchone,
    SQLMESH_VERSION,
)
from sqlmesh.core.state_sync.base import (
    SCHEMA_VERSION,
    Versions,
)
from sqlmesh.utils.migration import index_text_type
from sqlmesh.core.state_sync.protected import ProtectedRunIdentity, refuse_untracked_transaction

logger = logging.getLogger(__name__)


class VersionState:
    def __init__(self, engine_adapter: EngineAdapter, schema: t.Optional[str] = None):
        self.engine_adapter = engine_adapter
        self.versions_table = exp.table_("_versions", db=schema)

        index_type = index_text_type(engine_adapter.dialect)
        self._version_columns_to_types = {
            "schema_version": exp.DataType.build("int"),
            "sqlglot_version": exp.DataType.build(index_type),
            "sqlmesh_version": exp.DataType.build(index_type),
            "protected_run": exp.DataType.build("text"),
        }

    def update_versions(
        self,
        schema_version: int = SCHEMA_VERSION,
        sqlglot_version: str = SQLGLOT_VERSION,
        sqlmesh_version: str = SQLMESH_VERSION,
    ) -> None:
        import pandas as pd

        values: t.Dict[str, t.Any] = {
            "schema_version": schema_version,
            "sqlglot_version": sqlglot_version,
            "sqlmesh_version": sqlmesh_version,
        }
        # UPDATE preserves protection even for nontransactional, unactivated backends.
        # Never delete the activated row and transiently expose an unactivated state.
        with self.engine_adapter.transaction():
            row = fetchone(
                self.engine_adapter, exp.select("schema_version").from_(self.versions_table)
            )
            if row:
                self.engine_adapter.update_table(self.versions_table, values, "TRUE")
            else:
                self.engine_adapter.insert_append(
                    self.versions_table,
                    pd.DataFrame([values]),
                    target_columns_to_types={k: self._version_columns_to_types[k] for k in values},
                    track_rows_processed=False,
                )

    def get_protected_run(self) -> t.Optional[ProtectedRunIdentity]:
        refuse_untracked_transaction(self.engine_adapter)
        if not self.engine_adapter.table_exists(self.versions_table):
            return None
        if "protected_run" not in self.engine_adapter.columns(self.versions_table):
            return None
        rows = self.engine_adapter.fetchall(exp.select("protected_run").from_(self.versions_table))
        if not rows:
            return None
        if len(rows) != 1:
            from sqlmesh.utils.errors import SQLMeshError

            raise SQLMeshError("Ambiguous protected run version metadata")
        return ProtectedRunIdentity.from_json(rows[0][0]) if rows[0][0] is not None else None

    def set_protected_run(self, identity: ProtectedRunIdentity) -> None:
        self.engine_adapter.update_table(
            self.versions_table, {"protected_run": identity.to_json()}, "TRUE"
        )

    def get_versions(self) -> Versions:
        refuse_untracked_transaction(self.engine_adapter)
        no_version = Versions()

        if not self.engine_adapter.table_exists(self.versions_table):
            return no_version

        query = exp.select("*").from_(self.versions_table)
        row = fetchone(self.engine_adapter, query)
        if not row:
            return no_version

        return Versions(
            schema_version=row[0], sqlglot_version=row[1], sqlmesh_version=seq_get(row, 2)
        )
