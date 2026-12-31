# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import itertools
import logging
import re
import time
import typing as t
from dataclasses import replace

from sqlglot import Dialect, TokenType, exp, parse_one

from sqlmesh.core.engine_adapter.base import (
    EngineAdapter,
    _decoded_str,
    get_source_columns_to_types,
)
from sqlmesh.core.engine_adapter.mysql import MySQLEngineAdapter
from sqlmesh.core.engine_adapter.shared import (
    CatalogSupport,
    CommentCreationView,
    DataObject,
    DataObjectType,
    set_catalog,
    to_schema,
)
from sqlmesh.core.schema_diff import (
    TableAlterChangeColumnTypeOperation,
    TableAlterOperation,
)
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
_MV_REFRESH_RE = re.compile(
    r"^(?:REFRESH\s+)?(AUTO|COMPLETE|INCREMENTAL|PARTITIONS)\s+ON\s+"
    r"(?:(MANUAL|COMMIT)|SCHEDULE\s+EVERY\s+(\d+)\s+([A-Za-z]+)(?:\s+STARTS\s+['\"]([^'\"]+)['\"])?)$",
    re.IGNORECASE,
)
_MV_BUILD_MODES = {"IMMEDIATE", "DEFERRED"}
_MV_REFRESH_MODES = {"AUTO", "COMPLETE"}
_MV_REFRESH_SCHEDULE_UNITS = {"SECOND", "MINUTE", "HOUR", "DAY", "WEEK", "MONTH", "YEAR"}
_TABLE_ONLY_KEY_PROPERTIES = ("unique_key", "duplicate_key", "primary_key", "aggregate_key")

# sqlglot's Doris tokenizer does not recognize these UDTs inside nested types
# (ARRAY<...>, MAP<...>, STRUCT<...>) and drops them unless mapped via placeholders.
_NESTED_UDT_PLACEHOLDERS = (
    (
        re.compile(r"\bLARGEINT(?:\(\d+\)|\b)(?!\s*`?\s*:)", flags=re.IGNORECASE),
        "INT128",
        exp.DataType.Type.INT128,
        "LARGEINT",
    ),
    (
        re.compile(r"\bIPV4\b(?!\s*`?\s*:)", flags=re.IGNORECASE),
        "UINT128",
        exp.DataType.Type.UINT128,
        "IPV4",
    ),
    (
        re.compile(r"\bIPV6\b(?!\s*`?\s*:)", flags=re.IGNORECASE),
        "UINT256",
        exp.DataType.Type.UINT256,
        "IPV6",
    ),
)

_DDL_SKIP_TOKEN_TYPES = {
    TokenType.L_PAREN,
    TokenType.R_PAREN,
    TokenType.COMMA,
    TokenType.STRING,
    TokenType.NUMBER,
    TokenType.NULL,
    TokenType.TRUE,
    TokenType.FALSE,
}

# Doris forbids ALTER TABLE ... MODIFY COLUMN to these target types on KEY columns.
_NON_KEY_WIDENING_TYPES = {
    exp.DataType.Type.TEXT,
    exp.DataType.Type.FLOAT,
    exp.DataType.Type.DOUBLE,
}


def _build_doris_schema_differ_kwargs(dialect: str = "doris") -> t.Dict[str, t.Any]:
    tinyint_t = exp.DataType.build("TINYINT", dialect=dialect)
    smallint_t = exp.DataType.build("SMALLINT", dialect=dialect)
    int_t = exp.DataType.build("INT", dialect=dialect)
    bigint_t = exp.DataType.build("BIGINT", dialect=dialect)
    largeint_t = exp.DataType.build("LARGEINT", dialect=dialect, udt=True)
    float_t = exp.DataType.build("FLOAT", dialect=dialect)
    double_t = exp.DataType.build("DOUBLE", dialect=dialect)
    decimal_t = exp.DataType.build("DECIMAL", dialect=dialect)
    char_t = exp.DataType.build("CHAR", dialect=dialect)
    varchar_t = exp.DataType.build("VARCHAR", dialect=dialect)
    string_t = exp.DataType.build("STRING", dialect=dialect)
    date_t = exp.DataType.build("DATE", dialect=dialect)
    datetime_t = exp.DataType.build("DATETIME", dialect=dialect)
    datetime_prec_types = [
        exp.DataType.build(f"DATETIME({p})", dialect=dialect) for p in range(0, 7)
    ]

    return {
        "parameterized_type_defaults": {
            decimal_t.this: [(38, 9), (9, 0), (0,)],
            char_t.this: [(1,)],
            varchar_t.this: [(65533,)],
            datetime_t.this: [(0,)],
            tinyint_t.this: [(4,)],
            smallint_t.this: [(6,)],
            int_t.this: [(11,)],
            bigint_t.this: [(20,)],
        },
        # Exclude USERDEFINED so distinct UDTs (e.g. LARGEINT vs IPV4/IPV6) are not
        # matched by the generic same-DType precision-increase rule.
        "precision_increase_allowed_types": {
            char_t.this,
            varchar_t.this,
            datetime_t.this,
            decimal_t.this,
        },
        "types_with_unlimited_length": {
            string_t.this: {varchar_t.this, char_t.this, string_t.this},
            varchar_t.this: {varchar_t.this, char_t.this},
        },
        "compatible_types": {
            tinyint_t: {smallint_t, int_t, bigint_t, largeint_t, double_t, string_t},
            smallint_t: {int_t, bigint_t, largeint_t, double_t, string_t},
            int_t: {bigint_t, largeint_t, double_t, string_t},
            bigint_t: {largeint_t, string_t},
            largeint_t: {string_t},
            float_t: {double_t, string_t},
            double_t: {string_t},
            date_t: {datetime_t, *datetime_prec_types},
            datetime_t: set(datetime_prec_types),
            datetime_prec_types[0]: {datetime_t, *datetime_prec_types[1:]},
            **{datetime_prec_types[p]: set(datetime_prec_types[p + 1 :]) for p in range(1, 6)},
        },
    }


@set_catalog()
class DorisEngineAdapter(MySQLEngineAdapter):
    DIALECT = "doris"
    DEFAULT_BATCH_SIZE = 10000
    SUPPORTS_TRANSACTIONS = False
    SUPPORTS_INDEXES = False
    SUPPORTS_TUPLE_IN = False
    SUPPORTS_MATERIALIZED_VIEWS = True
    SUPPORTS_MATERIALIZED_VIEW_SCHEMA = True
    RECREATE_MATERIALIZED_VIEW_ON_EVALUATION = False
    COMMENT_CREATION_VIEW = CommentCreationView.IN_SCHEMA_DEF_NO_COMMANDS
    SCHEMA_DIFFER_KWARGS = _build_doris_schema_differ_kwargs(DIALECT)

    # Override: Base EngineAdapter.columns() parses DESCRIBE output without normalizing
    # Doris-specific type aliases (DECIMALV2/V3, DATETIMEV2, DATEV2, JSONB, TINYINT(1),
    # integer display widths, LARGEINT) or stripping STRUCT field quotes/NULL constraints.
    def columns(
        self, table_name: TableName, include_pseudo_columns: bool = False
    ) -> t.Dict[str, exp.DataType]:
        self.execute(exp.Describe(this=exp.to_table(table_name), kind="TABLE"))
        describe_output = self.cursor.fetchall()
        cols: t.Dict[str, exp.DataType] = {}
        for row in itertools.takewhile(
            lambda r: not _decoded_str(r[0]).startswith("#"),
            describe_output,
        ):
            column_name = _decoded_str(row[0]) if len(row) > 0 and row[0] else ""
            raw_type = _decoded_str(row[1]).strip() if len(row) > 1 and row[1] else ""
            if column_name.strip() and raw_type:
                cols[column_name] = self._parse_describe_type(raw_type)
        return cols

    @classmethod
    def _parse_describe_type(cls, raw_type: str) -> exp.DataType:
        # Negative lookahead prevents rewriting STRUCT field names (e.g. `datev2:INT`).
        normalized = re.sub(
            r"\bDECIMALV[23]\b(?!\s*`?\s*:)", "DECIMAL", raw_type, flags=re.IGNORECASE
        )
        normalized = re.sub(
            r"\bDATETIMEV2\b(?!\s*`?\s*:)", "DATETIME", normalized, flags=re.IGNORECASE
        )
        normalized = re.sub(r"\bDATEV2\b(?!\s*`?\s*:)", "DATE", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"\bJSONB\b(?!\s*`?\s*:)", "JSON", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"\bTINYINT\(1\)", "BOOLEAN", normalized, flags=re.IGNORECASE)
        normalized = re.sub(
            r"\b(TINYINT|SMALLINT|INT|BIGINT)\(\d+\)",
            r"\1",
            normalized,
            flags=re.IGNORECASE,
        )

        substituted_udts: t.List[t.Tuple[exp.DType, str]] = []
        for pattern, placeholder, placeholder_type, target_udt in _NESTED_UDT_PLACEHOLDERS:
            normalized, count = pattern.subn(placeholder, normalized)
            if count:
                substituted_udts.append((placeholder_type, target_udt))

        dtype = exp.DataType.build(normalized, dialect=cls.DIALECT, udt=True)

        for placeholder_type, target_udt in substituted_udts:
            udt_node = exp.DataType.build(target_udt, dialect=cls.DIALECT, udt=True)
            if dtype.is_type(placeholder_type):
                dtype = udt_node
            else:
                for node in list(dtype.find_all(exp.DataType)):
                    if node.is_type(placeholder_type):
                        node.replace(udt_node.copy())

        for col_def in dtype.find_all(exp.ColumnDef):
            if isinstance(col_def.this, exp.Identifier) and col_def.this.quoted:
                col_def.this.set("quoted", False)
            constraints = [
                c
                for c in (col_def.args.get("constraints") or [])
                if not (
                    isinstance(c, exp.NotNullColumnConstraint) and bool(c.args.get("allow_null"))
                )
                and not (
                    isinstance(getattr(c, "kind", None), exp.NotNullColumnConstraint)
                    and bool(c.kind.args.get("allow_null"))
                )
            ]
            col_def.set("constraints", constraints or None)

        if "<" in raw_type:
            for node in dtype.find_all(exp.DataType):
                if (
                    node.this in (exp.DataType.Type.ARRAY, exp.DataType.Type.STRUCT)
                    and not node.expressions
                ) or (node.this == exp.DataType.Type.MAP and len(node.expressions) < 2):
                    raise SQLMeshError(f"Failed to parse nested Doris column type: {raw_type!r}")

        return dtype

    # Override: Doris forbids ALTER TABLE ... MODIFY COLUMN on distribution, partition,
    # and MOW cluster-key columns, and restricts widening KEY columns to TEXT/FLOAT/DOUBLE.
    # Reclassify those column modifications as destructive so plans halt before apply.
    def get_alter_operations(
        self,
        current_table_name: TableName,
        target_table_name: TableName,
        *,
        ignore_destructive: bool = False,
        ignore_additive: bool = False,
    ) -> t.List[TableAlterOperation]:
        operations = t.cast(
            t.List[TableAlterOperation],
            self.schema_differ.compare_columns(
                current_table_name,
                self.columns(current_table_name),
                self.columns(target_table_name),
                ignore_destructive=ignore_destructive,
                ignore_additive=False,
            ),
        )
        if any(
            isinstance(op, TableAlterChangeColumnTypeOperation) and not op.is_destructive
            for op in operations
        ):
            immutable_cols, key_cols = self._get_table_constrained_columns(current_table_name)
            if immutable_cols or key_cols:
                operations = [
                    replace(op, is_part_of_destructive_change=True)
                    if (
                        isinstance(op, TableAlterChangeColumnTypeOperation)
                        and not op.is_destructive
                        and (
                            op.column_parts[0].name.lower() in immutable_cols
                            or (
                                op.column_parts[0].name.lower() in key_cols
                                and op.column_type.this in _NON_KEY_WIDENING_TYPES
                            )
                        )
                    )
                    else op
                    for op in operations
                ]

        return [
            op
            for op in operations
            if not (ignore_destructive and op.is_destructive)
            and not (ignore_additive and op.is_additive)
        ]

    def _get_table_constrained_columns(
        self, table_name: TableName
    ) -> t.Tuple[t.Set[str], t.Set[str]]:
        table_sql = exp.to_table(table_name).sql(dialect=self.dialect, identify=True)
        self.execute(f"SHOW CREATE TABLE {table_sql}")
        row = self.cursor.fetchone()
        if isinstance(row, (tuple, list)) and len(row) >= 2 and row[1]:
            return self._extract_ddl_constrained_columns(_decoded_str(row[1]))
        return set(), set()

    @classmethod
    def _extract_ddl_constrained_columns(
        cls, create_table_sql: str
    ) -> t.Tuple[t.Set[str], t.Set[str]]:
        """Extract immutable (distribution/partition/cluster-key) and KEY column names from CREATE TABLE DDL."""
        tokens = Dialect.get_or_raise(cls.DIALECT).tokenize(create_table_sql)
        n = len(tokens)
        i = 0
        while i < n and tokens[i].token_type != TokenType.L_PAREN:
            if tokens[i].token_type == TokenType.VIEW:
                return set(), set()
            i += 1
        if i >= n:
            return set(), set()

        depth = 0
        while i < n:
            tt = tokens[i].token_type
            if tt == TokenType.L_PAREN:
                depth += 1
            elif tt == TokenType.R_PAREN:
                depth -= 1
                if depth == 0:
                    i += 1
                    break
            i += 1

        def read_paren_columns(start: int) -> t.Tuple[t.Set[str], int]:
            if start >= n or tokens[start].token_type != TokenType.L_PAREN:
                return set(), start
            cols: t.Set[str] = set()
            d = 0
            j = start
            while j < n:
                tok = tokens[j]
                if tok.token_type == TokenType.L_PAREN:
                    d += 1
                elif tok.token_type == TokenType.R_PAREN:
                    d -= 1
                    if d == 0:
                        return cols, j + 1
                elif tok.token_type not in _DDL_SKIP_TOKEN_TYPES:
                    if not (j + 1 < n and tokens[j + 1].token_type == TokenType.L_PAREN):
                        cols.add(tok.text.lower())
                j += 1
            return cols, j

        immutable_cols: t.Set[str] = set()
        key_cols: t.Set[str] = set()
        while i < n:
            tok = tokens[i]
            word = tok.text.upper()
            if word == "PROPERTIES" and i + 1 < n and tokens[i + 1].token_type == TokenType.L_PAREN:
                break
            if (
                word == "DISTRIBUTED"
                and i + 3 < n
                and tokens[i + 1].text.upper() == "BY"
                and tokens[i + 2].text.upper() == "HASH"
            ):
                cols, i = read_paren_columns(i + 3)
                immutable_cols.update(cols)
                continue
            if (
                tok.token_type == TokenType.PARTITION_BY
                and i + 2 < n
                and tokens[i + 1].text.upper() in ("RANGE", "LIST")
            ):
                cols, i = read_paren_columns(i + 2)
                immutable_cols.update(cols)
                continue
            if tok.token_type == TokenType.ORDER_BY and i + 1 < n:
                cols, i = read_paren_columns(i + 1)
                immutable_cols.update(cols)
                continue
            if (
                word in ("UNIQUE", "DUPLICATE", "AGGREGATE")
                and i + 2 < n
                and tokens[i + 1].text.upper() == "KEY"
            ):
                cols, i = read_paren_columns(i + 2)
                key_cols.update(cols)
                continue
            i += 1

        return immutable_cols, key_cols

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
    # catalog with `SWITCH <catalog>` and clears the data object cache so unqualified
    # metadata misses from the prior catalog do not hide objects in the new catalog.
    def set_current_catalog(self, catalog: str) -> None:
        catalog_sql = exp.to_identifier(catalog, quoted=True).sql(dialect=self.dialect)
        self.execute(f"SWITCH {catalog_sql}")
        self._clear_data_object_cache()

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
        objects = [
            DataObject(
                catalog=catalog,
                schema=str(row.schema_name),
                name=str(row.name),
                type=DataObjectType.from_str(str(row.type)),
            )
            for row in df.itertuples()
        ]
        if catalog is None or catalog.lower() == "internal":
            table_names = {obj.name for obj in objects if obj.type == DataObjectType.TABLE}
            if table_names:
                mv_names = self._get_materialized_view_names(
                    schema_exp.db, object_names=table_names
                )
                if mv_names:
                    objects = [
                        DataObject(
                            catalog=obj.catalog,
                            schema=obj.schema_name,
                            name=obj.name,
                            type=DataObjectType.MATERIALIZED_VIEW,
                            clustering_key=obj.clustering_key,
                        )
                        if obj.type == DataObjectType.TABLE and obj.name in mv_names
                        else obj
                        for obj in objects
                    ]
        return objects

    def _get_materialized_view_names(
        self, db_name: str, object_names: t.Optional[t.Set[str]] = None
    ) -> t.Set[str]:
        db_literal = exp.Literal.string(db_name).sql(dialect=self.dialect)
        sql = f'SELECT Name FROM mv_infos("database"={db_literal})'
        if object_names:
            names_sql = ", ".join(
                exp.Literal.string(name).sql(dialect=self.dialect) for name in sorted(object_names)
            )
            sql += f" WHERE Name IN ({names_sql})"
        rows = self.fetchall(sql)
        return {_decoded_str(row[0]) for row in rows if row and row[0] is not None}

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

    # Override: Doris supports asynchronous materialized views via CREATE MATERIALIZED VIEW
    # with BUILD/REFRESH clauses, column comments without data types, and no CREATE OR REPLACE
    # syntax; base EngineAdapter.create_view has no capability flag for these clauses or async
    # initial build polling.
    def create_view(
        self,
        view_name: TableName,
        query_or_df: QueryOrDF,
        target_columns_to_types: t.Optional[t.Dict[str, exp.DataType]] = None,
        replace: bool = True,
        materialized: bool = False,
        materialized_properties: t.Optional[t.Dict[str, t.Any]] = None,
        table_description: t.Optional[str] = None,
        column_descriptions: t.Optional[t.Dict[str, str]] = None,
        view_properties: t.Optional[t.Dict[str, exp.Expr]] = None,
        source_columns: t.Optional[t.List[str]] = None,
        **create_kwargs: t.Any,
    ) -> None:
        if not materialized:
            return super().create_view(
                view_name=view_name,
                query_or_df=query_or_df,
                target_columns_to_types=target_columns_to_types,
                replace=replace,
                materialized=False,
                materialized_properties=materialized_properties,
                table_description=table_description,
                column_descriptions=column_descriptions,
                view_properties=view_properties,
                source_columns=source_columns,
                **create_kwargs,
            )

        import pandas as pd

        query_or_df = self._native_df_to_pandas_df(query_or_df)
        if isinstance(query_or_df, pd.DataFrame):
            values: t.List[t.Tuple[t.Any, ...]] = list(
                query_or_df.itertuples(index=False, name=None)
            )
            target_columns_to_types, source_columns = self._columns_to_types(
                query_or_df, target_columns_to_types, source_columns
            )
            if not target_columns_to_types:
                raise SQLMeshError("columns_to_types must be provided for dataframes")
            source_columns_to_types = get_source_columns_to_types(
                target_columns_to_types, source_columns
            )
            query_or_df = self._values_to_sql(
                values,
                source_columns_to_types,
                batch_start=0,
                batch_end=len(values),
            )

        source_queries, target_columns_to_types = self._get_source_queries_and_columns_to_types(
            query_or_df,
            target_columns_to_types,
            batch_size=0,
            target_table=view_name,
            source_columns=source_columns,
        )
        if len(source_queries) != 1:
            raise SQLMeshError("Only one source query is supported for creating views")

        create_kwargs.pop("properties", None)
        create_kwargs.pop("physical_cluster", None)

        properties_exp, build_mode = self._build_mv_properties_exp(
            view_properties=view_properties,
            partitioned_by=(materialized_properties or {}).get("partitioned_by"),
            table_description=table_description,
        )

        target_table = exp.to_table(view_name)
        previous_task_id = (
            self._get_latest_mv_task_id(target_table)
            if build_mode == "IMMEDIATE" and replace
            else None
        )

        if replace:
            self.drop_data_object_on_type_mismatch(
                self.get_data_object(view_name), DataObjectType.MATERIALIZED_VIEW
            )
            self.drop_view(view_name, ignore_if_not_exists=True, materialized=True)

        schema = self._build_mv_schema_exp(
            target_table,
            target_columns_to_types=target_columns_to_types,
            column_descriptions=column_descriptions if self.comments_enabled else None,
        )

        with source_queries[0] as query:
            self.execute(
                exp.Create(
                    this=schema,
                    kind="VIEW",
                    replace=False,
                    expression=query,
                    properties=properties_exp,
                    **create_kwargs,
                ),
                quote_identifiers=self.QUOTE_IDENTIFIERS_IN_VIEWS,
            )

        self._clear_data_object_cache(view_name)

        if build_mode == "IMMEDIATE":
            self._wait_for_mv_refresh(target_table, previous_task_id=previous_task_id)

    def refresh_materialized_view(
        self, view_name: TableName, mode: str = "AUTO", wait: bool = True
    ) -> None:
        """Trigger a refresh on an asynchronous Doris materialized view.

        Args:
            view_name: Name of the materialized view to refresh.
            mode: Doris refresh mode (`AUTO` or `COMPLETE`).
            wait: Whether to block until the async refresh task finishes.
        """
        mode_upper = mode.strip().upper()
        if mode_upper not in _MV_REFRESH_MODES:
            raise SQLMeshError(
                f"Unsupported Doris materialized view refresh mode: {mode!r}. "
                f"Expected one of {sorted(_MV_REFRESH_MODES)}."
            )

        target_table = exp.to_table(view_name)
        previous_task_id = self._get_latest_mv_task_id(target_table) if wait else None
        mv_sql = target_table.sql(dialect=self.dialect, identify=True)
        self.execute(f"REFRESH MATERIALIZED VIEW {mv_sql} {mode_upper}")

        if wait:
            self._wait_for_mv_refresh(target_table, previous_task_id=previous_task_id)

    def _build_mv_schema_exp(
        self,
        table: exp.Table,
        *,
        target_columns_to_types: t.Optional[t.Dict[str, exp.DataType]] = None,
        column_descriptions: t.Optional[t.Dict[str, str]] = None,
    ) -> t.Union[exp.Table, exp.Schema]:
        if not target_columns_to_types:
            return table

        columns = list(target_columns_to_types)
        column_descriptions = column_descriptions or {}
        expressions: t.List[exp.ColumnDef] = []
        for col in columns:
            constraints: t.List[exp.ColumnConstraint] = []
            comment = column_descriptions.get(col)
            if comment:
                constraints.append(
                    exp.ColumnConstraint(
                        kind=exp.CommentColumnConstraint(
                            this=exp.Literal.string(self._truncate_column_comment(comment))
                        )
                    )
                )
            expressions.append(
                exp.ColumnDef(
                    this=exp.to_identifier(col),
                    constraints=constraints,
                )
            )
        return exp.Schema(this=table, expressions=expressions)

    def _build_mv_properties_exp(
        self,
        *,
        view_properties: t.Optional[t.Dict[str, t.Any]] = None,
        partitioned_by: t.Optional[t.List[exp.Expr]] = None,
        table_description: t.Optional[str] = None,
    ) -> t.Tuple[exp.Properties, str]:
        props: t.Dict[str, t.Any] = dict(view_properties) if view_properties else {}
        for invalid_key in _TABLE_ONLY_KEY_PROPERTIES:
            if invalid_key in props:
                raise SQLMeshError(
                    f"Property `{invalid_key}` is not supported on Doris materialized views. "
                    "Use `'key' = (...)` in `physical_properties` instead."
                )

        build_mode = self._parse_mv_build(props.pop("build", "IMMEDIATE"))
        refresh_prop = self._parse_mv_refresh(props.pop("refresh", "AUTO ON MANUAL"))

        key_prop: t.Optional[exp.UniqueKeyProperty] = None
        if "key" in props:
            key_cols = self._parse_column_list(props.pop("key"), "key")
            key_prop = exp.UniqueKeyProperty(expressions=[exp.to_column(c) for c in key_cols])

        partition_by = props.pop("partition_by", None)
        if partition_by is not None and partitioned_by:
            raise SQLMeshError(
                "Cannot specify both model-level `partitioned_by` and `physical_properties (partition_by = ...)` "
                "on a Doris materialized view."
            )

        partition_prop: t.Optional[exp.PartitionedByProperty] = None
        if partition_by is not None:
            partition_prop = exp.PartitionedByProperty(this=self._parse_mv_partition(partition_by))
        elif partitioned_by:
            if len(partitioned_by) != 1:
                rendered = ", ".join(e.sql(dialect=self.dialect) for e in partitioned_by)
                raise SQLMeshError(
                    f"Doris materialized views support a single partition column or `date_trunc(...)` expression; "
                    f"got ({rendered})."
                )
            partition_prop = exp.PartitionedByProperty(
                this=self._parse_mv_partition(partitioned_by[0])
            )

        distributed_by = props.pop("distributed_by", None)
        distributed_prop = (
            self._parse_distributed_by(distributed_by)
            if distributed_by is not None
            else exp.DistributedByProperty(
                kind=exp.var("RANDOM"), expressions=[], buckets=exp.var("AUTO")
            )
        )

        properties: t.List[exp.Expr] = [
            exp.MaterializedProperty(),
            exp.BuildProperty(this=exp.var(build_mode)),
            refresh_prop,
        ]
        if key_prop is not None:
            properties.append(key_prop)
        if table_description and self.comments_enabled:
            properties.append(
                exp.SchemaCommentProperty(
                    this=exp.Literal.string(self._truncate_table_comment(table_description))
                )
            )
        if partition_prop is not None:
            properties.append(partition_prop)
        properties.append(distributed_prop)

        creatable_type = self._pop_creatable_type_from_properties(props)
        if creatable_type:
            properties.append(creatable_type)

        for key, value in props.items():
            properties.append(
                exp.Property(
                    this=exp.to_identifier(key),
                    value=self._to_property_string_literal(value),
                )
            )

        return exp.Properties(expressions=properties), build_mode

    def _parse_mv_build(self, value: t.Any) -> str:
        text = self._extract_mv_property_text(value, "build").upper()
        if text not in _MV_BUILD_MODES:
            raise SQLMeshError(
                f"Unsupported Doris materialized view `build` mode: {value!r}. "
                f"Expected one of {sorted(_MV_BUILD_MODES)}."
            )
        return text

    def _parse_mv_refresh(self, value: t.Any) -> exp.RefreshTriggerProperty:
        if isinstance(value, exp.RefreshTriggerProperty):
            return value
        text = self._extract_mv_property_text(value, "refresh")
        match = _MV_REFRESH_RE.match(text)
        if not match:
            raise SQLMeshError(
                f"Unsupported Doris materialized view `refresh` clause: {text!r}. "
                "Expected `<AUTO|COMPLETE|INCREMENTAL|PARTITIONS> ON <MANUAL|COMMIT|SCHEDULE EVERY <n> <unit> [STARTS '<timestamp>']>`."
            )

        method = match.group(1).upper()
        trigger_kind = match.group(2)
        if trigger_kind is not None:
            return exp.RefreshTriggerProperty(
                method=exp.var(method),
                kind=exp.var(trigger_kind.upper()),
            )

        every_num = int(match.group(3))
        if every_num <= 0:
            raise SQLMeshError(
                f"Invalid Doris materialized view refresh schedule interval {every_num}; must be positive."
            )
        unit = match.group(4).upper()
        if unit not in _MV_REFRESH_SCHEDULE_UNITS:
            raise SQLMeshError(
                f"Unsupported Doris materialized view refresh schedule unit: {unit!r}. "
                f"Expected one of {sorted(_MV_REFRESH_SCHEDULE_UNITS)}."
            )
        starts = match.group(5)
        return exp.RefreshTriggerProperty(
            method=exp.var(method),
            kind=exp.var("SCHEDULE"),
            every=exp.Literal.number(every_num),
            unit=exp.var(unit),
            starts=exp.Literal.string(starts) if starts else None,
        )

    def _parse_mv_partition(self, value: t.Any) -> exp.Expr:
        while isinstance(value, exp.Paren):
            value = value.this
        if isinstance(value, exp.Tuple):
            if len(value.expressions) != 1:
                raise SQLMeshError(
                    "Doris materialized view partitioning expects a single column or `date_trunc(...)` expression."
                )
            value = value.expressions[0]
        if isinstance(value, exp.Literal) and value.is_string:
            parsed: exp.Expr = parse_one(value.this, dialect=self.dialect)
        elif isinstance(value, str):
            parsed = parse_one(value, dialect=self.dialect)
        elif isinstance(value, exp.Expr):
            parsed = value
        else:
            raise SQLMeshError(
                f"Unsupported Doris materialized view `partition_by` value: {value!r}."
            )
        while isinstance(parsed, exp.Paren):
            parsed = parsed.this
        if isinstance(parsed, (exp.Column, exp.TimestampTrunc, exp.DateTrunc)) or (
            isinstance(parsed, exp.Anonymous) and parsed.name.upper() == "DATE_TRUNC"
        ):
            return parsed
        raise SQLMeshError(
            f"Unsupported Doris materialized view `partition_by` expression: "
            f"{parsed.sql(dialect=self.dialect)}. "
            "Expected a single column or `date_trunc(...)` expression."
        )

    @staticmethod
    def _extract_mv_property_text(value: t.Any, prop_name: str) -> str:
        while isinstance(value, exp.Paren):
            value = value.this
        if isinstance(value, exp.Literal) and value.is_string:
            return value.this.strip()
        if isinstance(value, (exp.Var, exp.Identifier, exp.Column)):
            return value.name.strip()
        if isinstance(value, str):
            return value.strip()
        raise SQLMeshError(f"Unsupported Doris `{prop_name}` value: {value!r}.")

    def _resolve_mv_database(self, table: exp.Table) -> str:
        if table.db:
            return table.db
        self.execute("SELECT DATABASE()")
        row = self.cursor.fetchone()
        db_name = _decoded_str(row[0]).strip() if row and row[0] is not None else ""
        if not db_name:
            raise SQLMeshError(
                f"Cannot determine database for Doris materialized view '{table.sql(dialect=self.dialect)}'; "
                "qualify the materialized view name with a database or set a default database."
            )
        return db_name

    def _get_latest_mv_task_id(self, table: exp.Table) -> t.Optional[str]:
        db_literal = exp.Literal.string(self._resolve_mv_database(table)).sql(dialect=self.dialect)
        mv_literal = exp.Literal.string(table.name).sql(dialect=self.dialect)
        self.execute(
            f'SELECT TaskId FROM tasks("type"="mv") '
            f"WHERE MvDatabaseName = {db_literal} AND MvName = {mv_literal} "
            "ORDER BY CreateTime DESC LIMIT 1"
        )
        row = self.cursor.fetchone()
        if row and row[0] is not None:
            return _decoded_str(row[0])
        return None

    def _wait_for_mv_refresh(
        self,
        table: exp.Table,
        *,
        previous_task_id: t.Optional[str] = None,
        timeout_seconds: t.Optional[float] = None,
        poll_interval: float = 0.25,
    ) -> None:
        timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else float(self._extra_config.get("schema_change_timeout", 60.0))
        )
        db_literal = exp.Literal.string(self._resolve_mv_database(table)).sql(dialect=self.dialect)
        mv_literal = exp.Literal.string(table.name).sql(dialect=self.dialect)
        where_clause = f"WHERE MvDatabaseName = {db_literal} AND MvName = {mv_literal}"
        if previous_task_id is not None:
            prev_literal = exp.Literal.string(previous_task_id).sql(dialect=self.dialect)
            where_clause += f" AND TaskId != {prev_literal}"
        status_sql = (
            f'SELECT TaskId, Status, ErrorMsg FROM tasks("type"="mv") '
            f"{where_clause} "
            "ORDER BY CreateTime DESC LIMIT 1"
        )
        deadline = time.monotonic() + timeout
        last_status = "UNKNOWN"

        while True:
            self.execute(status_sql)
            row = self.cursor.fetchone()
            if row and len(row) >= 2:
                task_id = _decoded_str(row[0]) if row[0] is not None else ""
                if previous_task_id is None or task_id != previous_task_id:
                    last_status = _decoded_str(row[1]).strip().upper()
                    if last_status == "SUCCESS":
                        return
                    if last_status in ("FAILED", "CANCELED", "CANCELLED"):
                        err_msg = (
                            _decoded_str(row[2]) if len(row) > 2 and row[2] is not None else ""
                        )
                        raise SQLMeshError(
                            f"Doris materialized view refresh on '{table.sql(dialect=self.dialect)}' "
                            f"ended with status {last_status}: {err_msg}"
                        )
            if time.monotonic() >= deadline:
                raise SQLMeshError(
                    f"Timed out waiting for Doris materialized view refresh on "
                    f"'{table.sql(dialect=self.dialect)}' (last status: {last_status})."
                )
            time.sleep(poll_interval)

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
