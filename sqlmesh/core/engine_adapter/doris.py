# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import re
import time
import typing as t

from sqlglot import exp, parse_one

from sqlmesh.core.engine_adapter.base import EngineAdapter, _decoded_str
from sqlmesh.core.engine_adapter.mysql import MySQLEngineAdapter
from sqlmesh.core.engine_adapter.shared import (
    CatalogSupport,
    CommentCreationView,
    DataObject,
    DataObjectType,
    set_catalog,
    to_schema,
)
from sqlmesh.core.schema_diff import TableAlterOperation
from sqlmesh.utils import columns_to_types_all_known
from sqlmesh.utils.errors import SQLMeshError

if t.TYPE_CHECKING:
    from sqlmesh.core._typing import SchemaName, TableName
    from sqlmesh.core.engine_adapter._typing import DF, QueryOrDF
    from sqlmesh.core.engine_adapter.shared import SourceQuery
    from sqlmesh.core.node import IntervalUnit

logger = logging.getLogger(__name__)

_BUCKETS_RE = re.compile(r"^(.+?)(?:\s+BUCKETS\s+(\d+|AUTO))?$", re.IGNORECASE)
_HASH_RE = re.compile(r"^HASH\s*\((.+)\)$", re.IGNORECASE)
_PARTITION_FUNC_RE = re.compile(r"^(RANGE|LIST)\s*\((.+)\)$", re.IGNORECASE)


@set_catalog()
class DorisEngineAdapter(MySQLEngineAdapter):
    DIALECT = "doris"
    DEFAULT_BATCH_SIZE = 10000
    SUPPORTS_TRANSACTIONS = False
    SUPPORTS_INDEXES = False
    SUPPORTS_TUPLE_IN = False
    COMMENT_CREATION_VIEW = CommentCreationView.IN_SCHEMA_DEF_NO_COMMANDS
    SCHEMA_DIFFER_KWARGS = {
        "parameterized_type_defaults": {
            exp.DataType.build("DECIMAL", dialect=DIALECT).this: [(38, 9), (9, 0), (0,)],
            exp.DataType.build("CHAR", dialect=DIALECT).this: [(1,)],
            exp.DataType.build("VARCHAR", dialect=DIALECT).this: [(65533,)],
            exp.DataType.build("DATETIME", dialect=DIALECT).this: [(0,)],
        },
    }

    # Override: Base EngineAdapter defaults to CatalogSupport.UNSUPPORTED; Doris supports
    # 3-part catalog.database.table identifiers across internal and external catalogs.
    @property
    def catalog_support(self) -> CatalogSupport:
        return CatalogSupport.FULL_SUPPORT

    # Override: Base EngineAdapter raises NotImplementedError; Doris exposes the active
    # catalog via CURRENT_CATALOG() (sqlglot's exp.func("current_catalog") omits parens).
    def get_current_catalog(self) -> t.Optional[str]:
        result = self.fetchone(exp.select(exp.Anonymous(this="CURRENT_CATALOG")))
        if result and result[0] is not None:
            return _decoded_str(result[0])
        return None

    # Override: Base EngineAdapter raises NotImplementedError; Doris switches the active
    # catalog with `SWITCH <catalog>`.
    def set_current_catalog(self, catalog: str) -> None:
        catalog_sql = exp.to_identifier(catalog, quoted=True).sql(dialect=self.dialect)
        self.execute(f"SWITCH {catalog_sql}")

    # Override: PandasNativeFetchDFSupportMixin._fetch_native_df passes the raw pooled
    # connection to pandas without opening self.cursor, skipping _cursor_init
    # (SWITCH <catalog> / USE <database>) on a fresh thread. Touch self.cursor first so
    # the configured catalog and database are active before pandas executes the query.
    def _fetch_native_df(
        self, query: t.Union[exp.Expr, str], quote_identifiers: bool = False
    ) -> DF:
        _ = self.cursor
        return super()._fetch_native_df(query, quote_identifiers=quote_identifiers)

    # Override: MySQLEngineAdapter._get_data_objects queries unqualified
    # information_schema.tables and returns catalog=None; Doris exposes per-catalog
    # metadata via `<catalog>.information_schema.tables` and maps external tables as
    # `EXTERNAL TABLE`.
    def _get_data_objects(
        self, schema_name: SchemaName, object_names: t.Optional[t.Set[str]] = None
    ) -> t.List[DataObject]:
        schema_exp = to_schema(schema_name)
        catalog = schema_exp.catalog or self.get_current_catalog()
        query = (
            exp.select(
                exp.column("table_name").as_("name"),
                exp.column("table_schema").as_("schema_name"),
                exp.case(exp.column("table_type"))
                .when(
                    exp.Literal.string("BASE TABLE"),
                    exp.Literal.string("table"),
                )
                .when(
                    exp.Literal.string("EXTERNAL TABLE"),
                    exp.Literal.string("table"),
                )
                .when(
                    exp.Literal.string("VIEW"),
                    exp.Literal.string("view"),
                )
                .when(
                    exp.Literal.string("SYSTEM VIEW"),
                    exp.Literal.string("view"),
                )
                .when(
                    exp.Literal.string("MATERIALIZED VIEW"),
                    exp.Literal.string("materialized_view"),
                )
                .else_(exp.column("table_type"))
                .as_("type"),
            )
            .from_(exp.table_("tables", db="information_schema", catalog=catalog))
            .where(exp.column("table_schema").eq(schema_exp.db))
        )
        if object_names:
            query = query.where(exp.column("table_name").isin(*object_names))
        df = self.fetchdf(query)
        return [
            DataObject(
                catalog=catalog,
                schema=str(row.schema_name),
                name=str(row.name),
                type=DataObjectType.from_str(str(row.type)),
            )
            for row in df.itertuples()
        ]

    # Override: No capability flag converts unconditional DELETE ... WHERE TRUE
    # (emitted by replace_query / SCD_TYPE_2 when SUPPORTS_REPLACE_TABLE = False) to
    # TRUNCATE TABLE, and Doris rejects WHERE TRUE deletes on DUPLICATE KEY tables.
    def delete_from(
        self,
        table_name: TableName,
        where: t.Optional[t.Union[str, exp.Expr]] = None,
    ) -> None:
        where_expr = (
            parse_one(where, dialect=self.dialect) if isinstance(where, str) and where else where
        )
        if not where_expr or where_expr == exp.true():
            self._truncate_table(table_name)
            return

        super().delete_from(table_name, where_expr)

    # Override: MySQLEngineAdapter._replace_by_key uses MySQL's multi-table
    # 'DELETE _target FROM ... INNER JOIN' syntax for composite keys, which Doris rejects.
    # No capability flag disables that override, so delegate directly to
    # EngineAdapter._replace_by_key (CONCAT_WS IN subquery), which Doris supports on
    # UNIQUE KEY tables.
    def _replace_by_key(
        self,
        target_table: TableName,
        source_table: QueryOrDF,
        target_columns_to_types: t.Optional[t.Dict[str, exp.DataType]],
        key: t.Sequence[exp.Expr],
        is_unique_key: bool,
        source_columns: t.Optional[t.List[str]] = None,
    ) -> None:
        EngineAdapter._replace_by_key(
            self,
            target_table,
            source_table,
            target_columns_to_types,
            key,
            is_unique_key,
            source_columns=source_columns,
        )

    # Override: Dedicated EngineAdapter hook (no capability flag) to enforce engine
    # table-model requirements for incremental models. Doris rejects subquery DELETE
    # statements on DUPLICATE KEY tables, so incremental models require a UNIQUE KEY table.
    def adjust_physical_properties_for_incremental(
        self,
        physical_properties: t.Dict[str, t.Any],
        *,
        requires_delete_capable_table: bool,
        unique_key: t.Optional[t.List[exp.Expr]],
        model_name: str,
    ) -> t.Dict[str, t.Any]:
        if not requires_delete_capable_table or "unique_key" in physical_properties:
            return physical_properties

        if unique_key:
            invalid_keys = [
                k for k in unique_key if not isinstance(k, (exp.Column, exp.Identifier))
            ]
            if invalid_keys:
                raise SQLMeshError(
                    f"Doris incremental model '{model_name}' requires plain column names in `unique_key`; "
                    f"got expression(s): {[k.sql(dialect=self.dialect) for k in invalid_keys]}. "
                    "Project the expression as a named column or specify `physical_properties (unique_key = (...))`."
                )
            physical_properties["unique_key"] = (
                unique_key[0] if len(unique_key) == 1 else exp.Tuple(expressions=unique_key)
            )
            logger.info(
                "Model '%s' promoted to UNIQUE KEY table on Doris to support DELETE/MERGE operations.",
                model_name,
            )
            return physical_properties

        raise SQLMeshError(
            f"Doris incremental model '{model_name}' requires a UNIQUE KEY table. "
            "DUPLICATE KEY tables do not support the subquery DELETE operations used by "
            "incremental models. Specify `physical_properties (unique_key = (...))`, or set "
            "`unique_key` on INCREMENTAL_BY_UNIQUE_KEY models (for SCD_TYPE_2 models, include "
            "`valid_from` in `unique_key` so historical versions are preserved)."
        )

    # Override: Doris requires DUPLICATE KEY / UNIQUE KEY columns to appear as an ordered
    # prefix of the CREATE TABLE column list; no capability flag handles column reordering.
    def _create_table_from_columns(
        self,
        table_name: TableName,
        target_columns_to_types: t.Dict[str, exp.DataType],
        primary_key: t.Optional[t.Tuple[str, ...]] = None,
        exists: bool = True,
        table_description: t.Optional[str] = None,
        column_descriptions: t.Optional[t.Dict[str, str]] = None,
        **kwargs: t.Any,
    ) -> None:
        if primary_key:
            raise SQLMeshError(
                "Apache Doris does not support PRIMARY KEY tables in SQLMesh v1. "
                "Use `unique_key` or `duplicate_key` in `physical_properties` instead."
            )

        table_properties = kwargs.get("table_properties") or {}
        key_type, key_cols = self._extract_key_spec(table_properties)
        if key_cols:
            target_columns_to_types = self._reorder_columns_for_key(
                target_columns_to_types, key_cols, key_type or "key"
            )

        super()._create_table_from_columns(
            table_name=table_name,
            target_columns_to_types=target_columns_to_types,
            primary_key=None,
            exists=exists,
            table_description=table_description,
            column_descriptions=column_descriptions,
            **kwargs,
        )

    # Override: Doris requires DUPLICATE KEY / UNIQUE KEY columns to appear as an ordered
    # prefix in CTAS schemas and SELECT projections; no capability flag handles key reordering.
    def _create_table_from_source_queries(
        self,
        table_name: TableName,
        source_queries: t.List[SourceQuery],
        target_columns_to_types: t.Optional[t.Dict[str, exp.DataType]] = None,
        exists: bool = True,
        replace: bool = False,
        table_description: t.Optional[str] = None,
        column_descriptions: t.Optional[t.Dict[str, str]] = None,
        table_kind: t.Optional[str] = None,
        track_rows_processed: bool = True,
        **kwargs: t.Any,
    ) -> None:
        table_properties = kwargs.get("table_properties") or {}
        key_type, key_cols = self._extract_key_spec(table_properties)
        if key_cols:
            if target_columns_to_types:
                target_columns_to_types = self._reorder_columns_for_key(
                    target_columns_to_types, key_cols, key_type or "key"
                )
            if not (
                target_columns_to_types and columns_to_types_all_known(target_columns_to_types)
            ):
                resolved_key_type = key_type or "key"
                for source_query in source_queries:
                    source_query.add_transform(
                        lambda q: self._reorder_query_for_key(q, key_cols, resolved_key_type)
                    )

        super()._create_table_from_source_queries(
            table_name=table_name,
            source_queries=source_queries,
            target_columns_to_types=target_columns_to_types,
            exists=exists,
            replace=replace,
            table_description=table_description,
            column_descriptions=column_descriptions,
            table_kind=table_kind,
            track_rows_processed=track_rows_processed,
            **kwargs,
        )

    # Override: Base _build_table_properties_exp only handles table comments and
    # creatable_type; Doris requires ordered post-schema OLAP clauses (KEY, COMMENT,
    # PARTITION BY RANGE/LIST, DISTRIBUTED BY, PROPERTIES) that have no capability flags.
    def _build_table_properties_exp(
        self,
        catalog_name: t.Optional[str] = None,
        table_format: t.Optional[str] = None,
        storage_format: t.Optional[str] = None,
        partitioned_by: t.Optional[t.List[exp.Expr]] = None,
        partition_interval_unit: t.Optional[IntervalUnit] = None,
        clustered_by: t.Optional[t.List[exp.Expr]] = None,
        table_properties: t.Optional[t.Dict[str, exp.Expr]] = None,
        target_columns_to_types: t.Optional[t.Dict[str, exp.DataType]] = None,
        table_description: t.Optional[str] = None,
        table_kind: t.Optional[str] = None,
        **kwargs: t.Any,
    ) -> t.Optional[exp.Properties]:
        props: t.Dict[str, t.Any] = dict(table_properties) if table_properties else {}
        properties: t.List[exp.Expr] = []

        # 1. Table key clause (UNIQUE KEY / DUPLICATE KEY)
        key_type, key_cols = self._extract_key_spec(props)
        if key_type == "unique_key":
            props.pop("unique_key", None)
            properties.append(
                exp.UniqueKeyProperty(expressions=[exp.to_column(c) for c in key_cols])
            )
        elif key_type == "duplicate_key":
            props.pop("duplicate_key", None)
            properties.append(
                exp.DuplicateKeyProperty(expressions=[exp.to_column(c) for c in key_cols])
            )

        # 2. Table comment (must precede PARTITION BY / DISTRIBUTED BY / PROPERTIES)
        if table_description:
            properties.append(
                exp.SchemaCommentProperty(
                    this=exp.Literal.string(self._truncate_table_comment(table_description))
                )
            )

        # 3. Partition clause (requires explicit RANGE(...) / LIST(...); reject bare
        # partitioned_by columns rather than silently creating an unpartitioned table)
        partition_by = props.pop("partition_by", None)
        partitions_raw = props.pop("partitions", None)
        partition_spec = None
        if partition_by is not None:
            partition_spec = self._parse_partition_spec(partition_by)
            if partition_spec is None:
                raise SQLMeshError(
                    f"Unsupported Doris `partition_by` value: {partition_by!r}. "
                    "Expected `RANGE(...)` or `LIST(...)`."
                )
        elif partitioned_by:
            if len(partitioned_by) == 1:
                partition_spec = self._parse_partition_spec(partitioned_by[0])
            if partition_spec is None:
                rendered = ", ".join(e.sql(dialect=self.dialect) for e in partitioned_by)
                raise SQLMeshError(
                    f"Unsupported Doris `partitioned_by` value ({rendered}). "
                    "Use `physical_properties (partition_by = RANGE(...), partitions = (...))` "
                    "(or `LIST(...)`) to configure Doris partitioning, or set "
                    "`partition_by_time_column false` on `INCREMENTAL_BY_TIME_RANGE` models "
                    "for an unpartitioned table."
                )

        if partition_spec is not None:
            partition_kind, partition_cols = partition_spec
            create_expressions = self._parse_partitions(partitions_raw) if partitions_raw else None
            if partition_kind == "RANGE":
                properties.append(
                    exp.PartitionByRangeProperty(
                        partition_expressions=partition_cols,
                        create_expressions=create_expressions,
                    )
                )
            else:
                properties.append(
                    exp.PartitionByListProperty(
                        partition_expressions=partition_cols,
                        create_expressions=create_expressions,
                    )
                )

        # 4. Distribution clause (UNIQUE KEY tables require explicit HASH distribution)
        distributed_by = props.pop("distributed_by", None)
        if distributed_by is not None:
            properties.append(self._parse_distributed_by(distributed_by))
        elif key_type == "unique_key" and key_cols:
            properties.append(
                exp.DistributedByProperty(
                    kind=exp.var("HASH"),
                    expressions=[exp.to_column(c) for c in key_cols],
                    buckets=exp.var("AUTO"),
                )
            )

        # 5. Generic PROPERTIES (...)
        creatable_type = self._pop_creatable_type_from_properties(props)
        if creatable_type:
            properties.append(creatable_type)

        if key_type == "unique_key" and not any(
            k.lower() == "enable_unique_key_merge_on_write" for k in props
        ):
            props["enable_unique_key_merge_on_write"] = "true"

        for key, value in props.items():
            properties.append(
                exp.Property(
                    this=exp.to_identifier(key),
                    value=self._to_property_string_literal(value),
                )
            )

        return exp.Properties(expressions=properties) if properties else None

    # Override: MySQLEngineAdapter emits 'ALTER TABLE t COMMENT = ...', which Doris rejects;
    # Doris requires 'ALTER TABLE t MODIFY COMMENT ...'. No capability flag controls comment ALTER syntax.
    def _build_create_comment_table_exp(
        self, table: exp.Table, table_comment: str, table_kind: str = "TABLE"
    ) -> str:
        table_sql = table.sql(dialect=self.dialect, identify=True)
        comment_sql = exp.Literal.string(self._truncate_table_comment(table_comment)).sql(
            dialect=self.dialect
        )
        return f"ALTER TABLE {table_sql} MODIFY COMMENT {comment_sql}"

    # Override: MySQLEngineAdapter._create_column_comments parses SHOW CREATE TABLE and runs
    # 'ALTER TABLE MODIFY col type COMMENT ...', which Doris rejects (missing COLUMN keyword and
    # cannot re-specify distribution column types). Delegate to EngineAdapter._create_column_comments
    # with Doris's 'ALTER TABLE MODIFY COLUMN col COMMENT ...' syntax.
    def _create_column_comments(
        self,
        table_name: TableName,
        column_comments: t.Dict[str, str],
        table_kind: str = "TABLE",
        materialized_view: bool = False,
        table_format: t.Optional[str] = None,
    ) -> None:
        EngineAdapter._create_column_comments(
            self,
            table_name,
            column_comments,
            table_kind=table_kind,
            materialized_view=materialized_view,
            table_format=table_format,
        )

    # Override: EngineAdapter base generates standard COMMENT ON COLUMN, which Doris rejects;
    # Doris requires 'ALTER TABLE t MODIFY COLUMN c COMMENT ...'. No capability flag covers this.
    def _build_create_comment_column_exp(
        self,
        table: exp.Table,
        column_name: str,
        column_comment: str,
        table_kind: str = "TABLE",
    ) -> str:
        table_sql = table.sql(dialect=self.dialect, identify=True)
        column_sql = exp.to_identifier(column_name).sql(dialect=self.dialect, identify=True)
        comment_sql = exp.Literal.string(self._truncate_column_comment(column_comment)).sql(
            dialect=self.dialect
        )
        return f"ALTER TABLE {table_sql} MODIFY COLUMN {column_sql} COMMENT {comment_sql}"

    # Override: Doris runs ALTER TABLE schema changes asynchronously and rejects subsequent
    # ALTER or DROP statements while the table is in SCHEMA_CHANGE state. Additionally, Doris's
    # MODIFY COLUMN replaces the full column definition and drops existing column comments, so
    # comments on modified columns are fetched beforehand and re-applied after the schema change.
    def alter_table(
        self,
        alter_expressions: t.Union[t.List[exp.Alter], t.List[TableAlterOperation]],
        table_format: t.Optional[str] = None,
    ) -> None:
        for alter_expression in [
            x.expression if isinstance(x, TableAlterOperation) else x for x in alter_expressions
        ]:
            table = (
                alter_expression.this
                if isinstance(alter_expression, exp.Alter)
                and isinstance(alter_expression.this, exp.Table)
                else None
            )
            preserved_comments: t.Dict[str, str] = {}
            if table is not None:
                modified_columns = [
                    action.this.name
                    for action in (alter_expression.args.get("actions") or [])
                    if isinstance(action, exp.AlterColumn)
                    and action.args.get("dtype") is not None
                    and isinstance(action.this, (exp.Column, exp.Identifier))
                ]
                if modified_columns:
                    preserved_comments = self._get_column_comments(table, modified_columns)

            self.execute(alter_expression)
            if table is not None:
                self._wait_for_schema_change(table)
                if preserved_comments:
                    self._create_column_comments(table, preserved_comments)

    def _get_column_comments(
        self, table: exp.Table, column_names: t.Sequence[str]
    ) -> t.Dict[str, str]:
        if not column_names:
            return {}
        query = (
            exp.select(exp.column("column_name"), exp.column("column_comment"))
            .from_(exp.table_("columns", db="information_schema", catalog=table.catalog or None))
            .where(exp.column("table_name").eq(exp.Literal.string(table.name)))
            .where(
                exp.column("table_schema").eq(
                    exp.Literal.string(table.db) if table.db else exp.func("DATABASE")
                )
            )
            .where(exp.column("column_name").isin(*(exp.Literal.string(c) for c in column_names)))
        )
        rows = self.fetchall(query)
        return {str(col): str(comment) for col, comment in rows if comment}

    def _wait_for_schema_change(
        self,
        table: exp.Table,
        timeout_seconds: float = 60.0,
        poll_interval: float = 0.25,
    ) -> None:
        if table.catalog and table.catalog.lower() != "internal":
            return

        restore_catalog: t.Optional[str] = None
        if table.catalog:
            current_catalog = self.get_current_catalog()
            if current_catalog and current_catalog.lower() != "internal":
                self.set_current_catalog("internal")
                restore_catalog = current_catalog

        try:
            db_clause = (
                f" FROM {exp.to_identifier(table.db).sql(dialect=self.dialect, identify=True)}"
                if table.db
                else ""
            )
            table_literal = exp.Literal.string(table.name).sql(dialect=self.dialect)
            status_sql = (
                f"SHOW ALTER TABLE COLUMN{db_clause} "
                f"WHERE TableName = {table_literal} ORDER BY CreateTime DESC LIMIT 1"
            )
            deadline = time.monotonic() + timeout_seconds

            while True:
                self.execute(status_sql)
                row = self.cursor.fetchone()
                if not row:
                    return

                columns = [d[0].lower() for d in (self.cursor.description or []) if d]
                if "state" in columns:
                    state_idx = columns.index("state")
                    msg_idx = columns.index("msg") if "msg" in columns else None
                elif len(row) > 9:
                    state_idx = 9
                    msg_idx = 10 if len(row) > 10 else None
                else:
                    return

                state = str(row[state_idx]).upper()
                if state == "FINISHED":
                    return
                if state == "CANCELLED":
                    msg = row[msg_idx] if msg_idx is not None else ""
                    raise SQLMeshError(
                        f"Doris schema change on table '{table.sql(dialect=self.dialect)}' was cancelled: {msg}"
                    )
                if time.monotonic() >= deadline:
                    raise SQLMeshError(
                        f"Timed out waiting for Doris schema change on table '{table.sql(dialect=self.dialect)}' "
                        f"(last state: {state})."
                    )
                time.sleep(poll_interval)
        finally:
            if restore_catalog is not None:
                self.set_current_catalog(restore_catalog)

    def _extract_key_spec(
        self, table_properties: t.Mapping[str, t.Any]
    ) -> t.Tuple[t.Optional[str], t.List[str]]:
        if "primary_key" in table_properties:
            raise SQLMeshError(
                "Apache Doris does not support PRIMARY KEY tables in SQLMesh v1. "
                "Use `unique_key` or `duplicate_key` in `physical_properties` instead."
            )
        if "aggregate_key" in table_properties:
            raise SQLMeshError(
                "Apache Doris AGGREGATE KEY tables are not supported in SQLMesh v1. "
                "Use `unique_key` or `duplicate_key` in `physical_properties` instead."
            )

        has_unique = "unique_key" in table_properties
        has_duplicate = "duplicate_key" in table_properties
        if has_unique and has_duplicate:
            raise SQLMeshError(
                "Cannot specify both `unique_key` and `duplicate_key` on a Doris table."
            )

        if has_unique:
            return "unique_key", self._parse_column_list(
                table_properties["unique_key"], "unique_key"
            )
        if has_duplicate:
            return "duplicate_key", self._parse_column_list(
                table_properties["duplicate_key"], "duplicate_key"
            )
        return None, []

    def _reorder_columns_for_key(
        self,
        target_columns_to_types: t.Dict[str, exp.DataType],
        key_columns: t.Sequence[str],
        key_type: str,
    ) -> t.Dict[str, exp.DataType]:
        missing = [c for c in key_columns if c not in target_columns_to_types]
        if missing:
            raise SQLMeshError(
                f"{key_type} columns {missing} not found in table columns {list(target_columns_to_types)}."
            )

        key_set = set(key_columns)
        reordered = {col: target_columns_to_types[col] for col in key_columns}
        for col, dtype in target_columns_to_types.items():
            if col not in key_set:
                reordered[col] = dtype
        return reordered

    @staticmethod
    def _reorder_query_for_key(
        query: exp.Expr,
        key_columns: t.Sequence[str],
        key_type: str,
    ) -> exp.Query:
        if not isinstance(query, exp.Query) or query.parent is not None:
            return t.cast(exp.Query, query)

        named_selects = query.named_selects
        has_wildcard = "*" in named_selects
        selects = [col for col in named_selects if col != "*"]
        if not selects or (not has_wildcard and selects[: len(key_columns)] == list(key_columns)):
            return query
        if has_wildcard:
            if named_selects[: len(key_columns)] == list(key_columns):
                return query
            raise SQLMeshError(
                f"Cannot reorder Doris `{key_type}` columns {list(key_columns)} for a CTAS query "
                "containing wildcard (`*`) projections. Select columns explicitly or declare model column types."
            )

        missing = [c for c in key_columns if c not in selects]
        if missing:
            raise SQLMeshError(
                f"{key_type} columns {missing} not found in query output columns {selects}."
            )

        key_set = set(key_columns)
        ordered_cols = list(key_columns) + [c for c in selects if c not in key_set]
        query = query.copy()
        with_ = query.args.pop("with_", None)
        wrapped = exp.select(*[exp.column(c, quoted=True) for c in ordered_cols]).from_(
            query.subquery("_subquery", copy=False), copy=False
        )
        if with_:
            wrapped.set("with_", with_)
        return wrapped

    def _parse_column_list(self, value: t.Any, prop_name: str) -> t.List[str]:
        while isinstance(value, exp.Paren):
            value = value.this
        if isinstance(value, (exp.Tuple, exp.Array)):
            items: t.List[t.Any] = list(value.expressions)
        elif isinstance(value, (list, tuple)):
            items = list(value)
        elif isinstance(value, exp.Literal) and value.is_string:
            items = self._split_csv_string(value.this)
        elif isinstance(value, str):
            items = self._split_csv_string(value)
        else:
            items = [] if value is None else [value]

        cols = [self._extract_identifier_name(item, prop_name) for item in items]
        if not cols:
            raise SQLMeshError(f"Doris `{prop_name}` must specify at least one column.")
        return cols

    @staticmethod
    def _split_csv_string(text: str) -> t.List[str]:
        stripped = text.strip()
        if stripped.startswith("(") and stripped.endswith(")"):
            stripped = stripped[1:-1].strip()
        return [part.strip() for part in stripped.split(",") if part.strip()]

    @staticmethod
    def _extract_identifier_name(item: t.Any, prop_name: str) -> str:
        if isinstance(item, (exp.Column, exp.Identifier, exp.Var)):
            return item.name
        if isinstance(item, exp.Literal) and item.is_string:
            return item.this.strip().strip('`"')
        if isinstance(item, str):
            return item.strip().strip('`"')
        raise SQLMeshError(f"Invalid column reference {item!r} in Doris `{prop_name}`.")

    def _parse_partition_spec(self, expr: t.Any) -> t.Optional[t.Tuple[str, t.List[exp.Expr]]]:
        while isinstance(expr, exp.Paren):
            expr = expr.this
        if isinstance(expr, exp.Tuple) and len(expr.expressions) == 1:
            expr = expr.expressions[0]
        if isinstance(expr, exp.Literal) and expr.is_string:
            expr = expr.this
        if isinstance(expr, str):
            match = _PARTITION_FUNC_RE.match(expr.strip())
            if not match:
                return None
            str_cols: t.List[exp.Expr] = [
                exp.to_column(c) for c in self._split_csv_string(match.group(2))
            ]
            return (str(match.group(1)).upper(), str_cols) if str_cols else None
        if isinstance(expr, exp.List) or (
            isinstance(expr, exp.Anonymous) and str(expr.this).upper() in ("RANGE", "LIST")
        ):
            kind = "LIST" if isinstance(expr, exp.List) else str(expr.this).upper()
            ast_cols: t.List[exp.Expr] = [
                col if isinstance(col, exp.Column) else exp.to_column(col.name)
                for col in expr.expressions
            ]
            return (kind, ast_cols) if ast_cols else None
        return None

    def _parse_partitions(self, value: t.Any) -> t.List[exp.Var]:
        while isinstance(value, exp.Paren):
            value = value.this
        if isinstance(value, (exp.Tuple, exp.Array)):
            items: t.List[t.Any] = list(value.expressions)
        elif isinstance(value, (list, tuple)):
            items = list(value)
        else:
            items = [value]
        return [
            exp.Var(this=text.strip(), quoted=False)
            for item in items
            if (text := item.this if isinstance(item, exp.Literal) else str(item)).strip()
        ]

    def _parse_distributed_by(self, value: t.Any) -> exp.DistributedByProperty:
        while isinstance(value, exp.Paren):
            value = value.this
        if isinstance(value, exp.Literal) and value.is_string:
            text = value.this.strip()
        elif isinstance(value, (exp.Var, exp.Identifier, exp.Column)):
            text = value.name.strip()
        elif isinstance(value, str):
            text = value.strip()
        else:
            raise SQLMeshError(f"Unsupported Doris `distributed_by` value: {value!r}.")

        match = _BUCKETS_RE.match(text)
        body = match.group(1).strip() if match else ""
        buckets_str = match.group(2) if match else None
        if buckets_str is None:
            buckets_expr: t.Optional[exp.Expr] = None
        elif buckets_str.upper() == "AUTO":
            buckets_expr = exp.var("AUTO")
        elif buckets_str.isdigit():
            buckets_expr = exp.Literal.number(int(buckets_str))
        else:
            raise SQLMeshError(
                f"Invalid Doris `buckets` value {buckets_str!r}; expected an integer or AUTO."
            )

        if body.upper() == "RANDOM":
            return exp.DistributedByProperty(
                kind=exp.var("RANDOM"), expressions=[], buckets=buckets_expr
            )

        hash_match = _HASH_RE.match(body)
        if not hash_match:
            raise SQLMeshError(
                f"Unsupported Doris `distributed_by` clause: {text!r}. Expected `RANDOM` or `HASH(...) [BUCKETS ...]`."
            )
        cols = [
            exp.to_column(self._extract_identifier_name(c, "distributed_by"))
            for c in self._split_csv_string(hash_match.group(1))
        ]
        if not cols:
            raise SQLMeshError("Doris HASH distribution requires at least one column.")
        return exp.DistributedByProperty(
            kind=exp.var("HASH"), expressions=cols, buckets=buckets_expr
        )

    @staticmethod
    def _to_property_string_literal(value: t.Any) -> exp.Literal:
        if isinstance(value, exp.Literal):
            return exp.Literal.string(str(value.this))
        if isinstance(value, exp.Boolean):
            return exp.Literal.string("true" if value.this else "false")
        if isinstance(value, (exp.Identifier, exp.Var, exp.Column)):
            return exp.Literal.string(value.name)
        if isinstance(value, bool):
            return exp.Literal.string("true" if value else "false")
        return exp.Literal.string(str(value))
