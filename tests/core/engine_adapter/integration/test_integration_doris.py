# SPDX-License-Identifier: Apache-2.0

"""Live integration tests for the Apache Doris v1 engine adapter."""

from __future__ import annotations

import os
import typing as t
from functools import partial

import pandas as pd  # noqa: TID253
import pytest
from sqlglot import exp, parse_one

import sqlmesh.core.dialect as d
from sqlmesh.core.config import Config, GatewayConfig
from sqlmesh.core.config.connection import DorisConnectionConfig, DuckDBConnectionConfig
from sqlmesh.core.context import Context
from sqlmesh.core.engine_adapter.doris import DorisEngineAdapter
from sqlmesh.core.engine_adapter.shared import CatalogSupport, DataObject, DataObjectType
from sqlmesh.core.model.definition import load_sql_based_model
from sqlmesh.core.schema_diff import TableAlterOperation
from sqlmesh.utils.errors import SQLMeshError
from tests.core.engine_adapter.integration import TestContext
from tests.utils.pandas import compare_dataframes

pytestmark = [pytest.mark.doris, pytest.mark.docker, pytest.mark.engine]


@pytest.fixture(scope="module")
def doris_connection_config() -> t.Dict[str, t.Any]:
    return {
        "host": os.getenv("DOCKER_HOSTNAME", "localhost"),
        "port": int(os.getenv("DORIS_PORT", "9030")),
        "user": os.getenv("DORIS_USER", "root"),
        "password": os.getenv("DORIS_PASSWORD", ""),
        "autocommit": True,
    }


@pytest.fixture
def ctx(tmp_path, doris_connection_config) -> t.Generator[TestContext, None, None]:
    from pymysql import connect

    adapter = DorisEngineAdapter(partial(connect, **doris_connection_config))
    context = TestContext(
        "query", adapter, mark="doris", gateway="manual_doris", tmp_path=tmp_path, is_remote=False
    )
    context.init()
    try:
        yield context
    finally:
        context.cleanup()


def _create_sqlmesh_context(ctx: TestContext, tmp_path) -> Context:
    def _mutator(gateway: str, config: Config) -> None:
        config.gateways[gateway] = GatewayConfig(
            connection=DorisConnectionConfig(
                host=os.getenv("DOCKER_HOSTNAME", "localhost"),
                port=int(os.getenv("DORIS_PORT", "9030")),
                user=os.getenv("DORIS_USER", "root"),
                password=os.getenv("DORIS_PASSWORD", ""),
                concurrent_tasks=1,
            ),
            state_connection=DuckDBConnectionConfig(),
        )
        config.model_defaults.dialect = "doris"

    return ctx.create_context(path=tmp_path, config_mutator=_mutator)


def test_table_types_partitions_and_properties(ctx: TestContext):
    adapter = ctx.engine_adapter

    dup_tbl = ctx.table("dup_events")
    adapter.create_table(
        dup_tbl,
        {
            "payload": exp.DataType.build("VARCHAR(100)"),
            "ds": exp.DataType.build("DATE"),
            "id": exp.DataType.build("INT"),
        },
        table_properties={
            "duplicate_key": parse_one("(id, ds)"),
            "partition_by": parse_one("RANGE(ds)"),
            "partitions": parse_one("('PARTITION p2025 VALUES LESS THAN (\"2026-01-01\")')"),
            "distributed_by": exp.Literal.string("HASH(id) BUCKETS 2"),
            "replication_num": exp.Literal.string("1"),
        },
    )

    uniq_tbl = ctx.table("uniq_orders")
    adapter.create_table(
        uniq_tbl,
        {
            "amount": exp.DataType.build("DECIMAL(10, 2)"),
            "region": exp.DataType.build("VARCHAR(20)"),
            "order_id": exp.DataType.build("BIGINT"),
        },
        table_properties={
            "unique_key": parse_one("(order_id, region)"),
            "partition_by": parse_one("LIST(region)"),
            "partitions": parse_one(
                "('PARTITION p_us VALUES IN (\"us\")', 'PARTITION p_eu VALUES IN (\"eu\")')"
            ),
            "replication_num": exp.Literal.string("1"),
        },
    )

    assert list(adapter.columns(dup_tbl)) == ["id", "ds", "payload"]
    assert list(adapter.columns(uniq_tbl)) == ["order_id", "region", "amount"]

    uniq_ddl = adapter.fetchone(f"SHOW CREATE TABLE {uniq_tbl.sql(dialect='doris', identify=True)}")
    assert uniq_ddl is not None
    assert "UNIQUE KEY(`order_id`, `region`)" in uniq_ddl[1]
    assert "PARTITION BY LIST (`region`)" in uniq_ddl[1]


def test_composite_key_merge(ctx: TestContext):
    adapter = ctx.engine_adapter
    comp_tbl = ctx.table("merge_composite")
    cols_comp = {
        "id": exp.DataType.build("INT"),
        "tenant": exp.DataType.build("VARCHAR(20)"),
        "val": exp.DataType.build("INT"),
    }
    adapter.create_table(
        comp_tbl, cols_comp, table_properties={"unique_key": parse_one("(id, tenant)")}
    )
    adapter.merge(
        comp_tbl,
        pd.DataFrame([{"id": 1, "tenant": "t1", "val": 10}, {"id": 1, "tenant": "t2", "val": 20}]),
        target_columns_to_types=cols_comp,
        unique_key=[exp.column("id"), exp.column("tenant")],
    )
    adapter.merge(
        comp_tbl,
        pd.DataFrame([{"id": 1, "tenant": "t2", "val": 99}, {"id": 2, "tenant": "t1", "val": 30}]),
        target_columns_to_types=cols_comp,
        unique_key=[exp.column("id"), exp.column("tenant")],
    )
    ctx.compare_with_current(
        comp_tbl,
        pd.DataFrame(
            [
                {"id": 1, "tenant": "t1", "val": 10},
                {"id": 1, "tenant": "t2", "val": 99},
                {"id": 2, "tenant": "t1", "val": 30},
            ]
        ),
    )


def test_sequential_alter_table_and_comments(ctx: TestContext):
    adapter = ctx.engine_adapter
    tbl = ctx.table("alter_and_cmt")
    adapter.create_table(
        tbl,
        {"id": exp.DataType.build("INT"), "name": exp.DataType.build("VARCHAR(20)")},
        table_description="initial table comment",
        column_descriptions={"name": "initial col comment"},
    )
    adapter._create_table_comment(tbl, "updated table comment")
    adapter._create_column_comments(tbl, {"name": "updated col comment"})

    assert ctx.get_table_comment(tbl.db, tbl.name) == "updated table comment"
    assert ctx.get_column_comments(tbl.db, tbl.name).get("name") == "updated col comment"

    initial_cols = adapter.columns(tbl)
    with_extra = {**initial_cols, "extra": exp.DataType.build("INT")}
    widened_with_extra = {
        "id": initial_cols["id"],
        "name": exp.DataType.build("VARCHAR(100)"),
        "extra": exp.DataType.build("INT"),
    }
    widened = {"id": initial_cols["id"], "name": exp.DataType.build("VARCHAR(100)")}

    for target in (with_extra, widened_with_extra, widened):
        ops: t.List[TableAlterOperation] = list(
            adapter.schema_differ.compare_columns(tbl, adapter.columns(tbl), target)
        )
        adapter.alter_table(ops)
    cols = adapter.columns(tbl)
    assert list(cols) == ["id", "name"]
    assert cols["name"].sql(dialect="doris") == "VARCHAR(100)"

    view = ctx.table("cmt_view")
    adapter.create_view(
        view,
        exp.select("id", "name").from_(tbl),
        target_columns_to_types={
            "id": exp.DataType.build("INT"),
            "name": exp.DataType.build("VARCHAR(100)"),
        },
        table_description="view table comment",
        column_descriptions={"id": "view id comment"},
    )
    assert ctx.get_table_comment(view.db, view.name, table_kind="VIEW") == "view table comment"
    assert (
        ctx.get_column_comments(view.db, view.name, table_kind="VIEW").get("id")
        == "view id comment"
    )


def test_context_models_end_to_end(ctx: TestContext, tmp_path):
    src = ctx.table("raw_src")
    schema = src.db
    ctx.engine_adapter.create_table(
        src,
        {
            "id": exp.DataType.build("INT"),
            "name": exp.DataType.build("VARCHAR(50)"),
            "ds": exp.DataType.build("DATE"),
            "updated_at": exp.DataType.build("DATETIME"),
        },
        table_properties={"unique_key": parse_one("id")},
    )
    src_sql = src.sql(dialect="doris", identify=True)
    ctx.engine_adapter.execute(
        f"INSERT INTO {src_sql} (id, name, ds, updated_at) VALUES "
        "(1, 'alice', '2024-01-01', '2024-01-01 00:00:00'), "
        "(2, 'bob', '2024-01-02', '2024-01-02 00:00:00')"
    )

    sqlmesh = _create_sqlmesh_context(ctx, tmp_path)
    model_defs = [
        f"MODEL (name {schema}.full_m, kind FULL, dialect doris, start '2024-01-01'); SELECT id, name, ds FROM {src_sql};",
        f"MODEL (name {schema}.view_m, kind VIEW, dialect doris, start '2024-01-01', description 'Summary view', columns (id INT, name VARCHAR(50)), column_descriptions (id = 'User ID')); SELECT id, name FROM {schema}.full_m;",
        f"MODEL (name {schema}.inc_uk_m, kind INCREMENTAL_BY_UNIQUE_KEY (unique_key id), dialect doris, start '2024-01-01'); SELECT id, name, ds FROM {src_sql} WHERE ds BETWEEN @start_ds AND @end_ds;",
        f"MODEL (name {schema}.inc_tr_m, kind INCREMENTAL_BY_TIME_RANGE (time_column ds, partition_by_time_column false), dialect doris, start '2024-01-01', physical_properties (unique_key = (id, ds))); SELECT id, name, ds FROM {src_sql} WHERE ds BETWEEN @start_ds AND @end_ds;",
        f"MODEL (name {schema}.scd_time_m, kind SCD_TYPE_2_BY_TIME (unique_key id, updated_at_name updated_at), dialect doris, start '2024-01-01', physical_properties (unique_key = (id, valid_from))); SELECT id, name, updated_at FROM {src_sql};",
        f"MODEL (name {schema}.scd_col_m, kind SCD_TYPE_2_BY_COLUMN (unique_key id, columns (name)), dialect doris, start '2024-01-01', physical_properties (unique_key = (id, valid_from))); SELECT id, name FROM {src_sql};",
    ]
    for definition in model_defs:
        sqlmesh.upsert_model(load_sql_based_model(d.parse(definition)))

    sqlmesh.plan(execution_time="2024-01-03 00:00:00", auto_apply=True, no_prompts=True)

    for tbl_name in ("full_m", "view_m", "inc_uk_m", "inc_tr_m", "scd_time_m", "scd_col_m"):
        row = ctx.engine_adapter.fetchone(f"SELECT COUNT(*) FROM `{schema}`.`{tbl_name}`")
        assert row is not None and row[0] == 2

    assert ctx.get_table_comment(schema, "view_m", table_kind="VIEW") == "Summary view"
    physical_schema = f"sqlmesh__{schema}"
    physical_view_name = next(
        v for v in ctx.get_metadata_results(physical_schema).views if "view_m" in v
    )
    assert (
        ctx.get_column_comments(physical_schema, physical_view_name, table_kind="VIEW").get("id")
        == "User ID"
    )

    ctx.engine_adapter.execute(f"DELETE FROM {src_sql} WHERE id = 1")
    ctx.engine_adapter.execute(
        f"INSERT INTO {src_sql} (id, name, ds, updated_at) VALUES "
        "(2, 'bob_v2', '2024-01-03', '2024-01-03 00:00:00'), "
        "(3, 'carol', '2024-01-03', '2024-01-03 00:00:00')"
    )
    sqlmesh.run(execution_time="2024-01-04 00:00:00")

    compare_dataframes(
        ctx.engine_adapter.fetchdf(f"SELECT id, name FROM `{schema}`.`inc_uk_m` ORDER BY id"),
        pd.DataFrame(
            [{"id": 1, "name": "alice"}, {"id": 2, "name": "bob_v2"}, {"id": 3, "name": "carol"}]
        ),
    )
    compare_dataframes(
        ctx.engine_adapter.fetchdf(f"SELECT id, name FROM `{schema}`.`inc_tr_m` ORDER BY id, ds"),
        pd.DataFrame(
            [
                {"id": 1, "name": "alice"},
                {"id": 2, "name": "bob"},
                {"id": 2, "name": "bob_v2"},
                {"id": 3, "name": "carol"},
            ]
        ),
    )
    expected_scd = [(1, "alice", 1), (2, "bob", 0), (2, "bob_v2", 1), (3, "carol", 1)]
    for scd_tbl in ("scd_time_m", "scd_col_m"):
        rows = ctx.engine_adapter.fetchall(
            f"SELECT id, name, valid_to IS NULL AS is_current FROM `{schema}`.`{scd_tbl}` ORDER BY id, valid_from"
        )
        assert list(rows) == expected_scd

    with pytest.raises(SQLMeshError, match="requires a UNIQUE KEY table"):
        ctx.engine_adapter.adjust_physical_properties_for_incremental(
            {},
            requires_delete_capable_table=True,
            unique_key=None,
            model_name=f"{schema}.bad_inc_tr",
        )


def test_complex_types_and_type_widening(ctx: TestContext):
    adapter = ctx.engine_adapter

    complex_tbl = ctx.table("complex_types")
    complex_cols = {
        "id": exp.DataType.build("INT", dialect="doris"),
        "arr_col": exp.DataType.build("ARRAY<INT>", dialect="doris"),
        "arr_large_col": DorisEngineAdapter._parse_describe_type("array<largeint>"),
        "map_col": exp.DataType.build("MAP<STRING, INT>", dialect="doris"),
        "map_large_col": DorisEngineAdapter._parse_describe_type("map<string, largeint>"),
        "json_col": exp.DataType.build("JSON", dialect="doris"),
        "var_col": exp.DataType.build("VARIANT", dialect="doris"),
        "large_col": exp.DataType.build("LARGEINT", dialect="doris", udt=True),
    }
    adapter.create_table(
        complex_tbl,
        complex_cols,
        table_properties={"duplicate_key": parse_one("id")},
    )
    complex_sql = complex_tbl.sql(dialect="doris", identify=True)
    adapter.execute(
        f"INSERT INTO {complex_sql} VALUES "
        "(1, [1, 2], [170141183460469231731687303715884105727], {'a': 10}, "
        "{'k': 170141183460469231731687303715884105727}, "
        '\'{"k": "v"}\', \'{"x": 42}\', 170141183460469231731687303715884105727)'
    )

    described_complex = adapter.columns(complex_tbl)
    assert adapter.schema_differ.compare_columns(complex_tbl, described_complex, complex_cols) == []
    assert described_complex["arr_large_col"].sql(dialect="doris") == "ARRAY<LARGEINT>"
    assert described_complex["map_large_col"].sql(dialect="doris") == "MAP<STRING, LARGEINT>"
    row = adapter.fetchone(f"SELECT id, arr_col, large_col FROM {complex_sql}")
    assert row is not None and row[0] == 1

    arr_cur_tbl = ctx.table("arr_int_to_large_cur")
    arr_tgt_tbl = ctx.table("arr_int_to_large_tgt")
    adapter.create_table(
        arr_cur_tbl,
        {
            "id": exp.DataType.build("INT", dialect="doris"),
            "arr_val": exp.DataType.build("ARRAY<INT>", dialect="doris"),
        },
        table_properties={"duplicate_key": parse_one("id")},
    )
    adapter.create_table(
        arr_tgt_tbl,
        {
            "id": exp.DataType.build("INT", dialect="doris"),
            "arr_val": DorisEngineAdapter._parse_describe_type("array<largeint>"),
        },
        table_properties={"duplicate_key": parse_one("id")},
    )
    arr_ops = adapter.get_alter_operations(arr_cur_tbl, arr_tgt_tbl)
    assert [op.expression.sql(dialect="doris", identify=True) for op in arr_ops] == [
        f"ALTER TABLE {arr_cur_tbl.sql(dialect='doris', identify=True)} DROP COLUMN `arr_val`",
        f"ALTER TABLE {arr_cur_tbl.sql(dialect='doris', identify=True)} ADD COLUMN `arr_val` ARRAY<LARGEINT>",
    ]
    assert all(op.is_destructive for op in arr_ops)
    adapter.alter_table(arr_ops)
    assert adapter.columns(arr_cur_tbl)["arr_val"].sql(dialect="doris") == "ARRAY<LARGEINT>"

    struct_tbl = ctx.table("struct_tbl")
    struct_sql = struct_tbl.sql(dialect="doris", identify=True)
    adapter.execute(
        f"CREATE TABLE {struct_sql} (`id` INT, `profile` STRUCT<a:INT, b:VARCHAR(20)>) "
        "DUPLICATE KEY (`id`) DISTRIBUTED BY HASH (`id`) BUCKETS 1 "
        "PROPERTIES ('replication_num' = '1')"
    )
    struct_cols = adapter.columns(struct_tbl)
    assert struct_cols["profile"].sql(dialect="doris") == "STRUCT<a INT, b VARCHAR(20)>"

    widen_tbl = ctx.table("widen_tbl")
    initial_cols = {
        "id": exp.DataType.build("INT", dialect="doris"),
        "small_i": exp.DataType.build("TINYINT", dialect="doris"),
        "mid_i": exp.DataType.build("INT", dialect="doris"),
        "flt": exp.DataType.build("FLOAT", dialect="doris"),
        "txt": exp.DataType.build("VARCHAR(20)", dialect="doris"),
        "d": exp.DataType.build("DATE", dialect="doris"),
        "dt": exp.DataType.build("DATETIME(0)", dialect="doris"),
    }
    target_cols = {
        "id": initial_cols["id"],
        "small_i": exp.DataType.build("BIGINT", dialect="doris"),
        "mid_i": exp.DataType.build("LARGEINT", dialect="doris", udt=True),
        "flt": exp.DataType.build("DOUBLE", dialect="doris"),
        "txt": exp.DataType.build("STRING", dialect="doris"),
        "d": exp.DataType.build("DATETIME", dialect="doris"),
        "dt": exp.DataType.build("DATETIME(3)", dialect="doris"),
    }
    adapter.create_table(
        widen_tbl,
        initial_cols,
        table_properties={"duplicate_key": parse_one("id")},
    )
    widen_ops: t.List[TableAlterOperation] = list(
        adapter.schema_differ.compare_columns(widen_tbl, adapter.columns(widen_tbl), target_cols)
    )
    assert widen_ops
    assert all(not op.is_destructive for op in widen_ops)
    adapter.alter_table(widen_ops)
    assert (
        adapter.schema_differ.compare_columns(widen_tbl, adapter.columns(widen_tbl), target_cols)
        == []
    )

    # UNIQUE KEY tables distribute by the key columns: widening key `id` must be destructive,
    # while widening non-key `val` remains additive and succeeds with ignore_destructive=True.
    uk_cur_tbl = ctx.table("uk_widen_cur")
    uk_tgt_tbl = ctx.table("uk_widen_tgt")
    adapter.create_table(
        uk_cur_tbl,
        {"id": exp.DataType.build("INT"), "val": exp.DataType.build("INT")},
        table_properties={"unique_key": parse_one("id")},
    )
    adapter.create_table(
        uk_tgt_tbl,
        {"id": exp.DataType.build("BIGINT"), "val": exp.DataType.build("BIGINT")},
        table_properties={"unique_key": parse_one("id")},
    )
    uk_ops = adapter.get_alter_operations(uk_cur_tbl, uk_tgt_tbl)
    uk_by_col = {op.column_parts[0].name: op for op in uk_ops}  # type: ignore[attr-defined]
    assert uk_by_col["id"].is_destructive and not uk_by_col["id"].is_additive
    assert uk_by_col["val"].is_additive and not uk_by_col["val"].is_destructive
    uk_additive = adapter.get_alter_operations(uk_cur_tbl, uk_tgt_tbl, ignore_destructive=True)
    assert [op.column_parts[0].name for op in uk_additive] == ["val"]  # type: ignore[attr-defined]
    adapter.alter_table(uk_additive)
    assert adapter.columns(uk_cur_tbl)["val"] == exp.DataType.build("BIGINT")

    # Partition columns are immutable in Doris: widening `ds` must be marked destructive.
    part_cur_tbl = ctx.table("part_widen_cur")
    part_tgt_tbl = ctx.table("part_widen_tgt")
    adapter.create_table(
        part_cur_tbl,
        {
            "id": exp.DataType.build("INT"),
            "ds": exp.DataType.build("DATE"),
            "val": exp.DataType.build("INT"),
        },
        table_properties={
            "duplicate_key": parse_one("(id, ds)"),
            "partition_by": parse_one("RANGE(ds)"),
            "distributed_by": "HASH(id) BUCKETS 1",
        },
    )
    adapter.create_table(
        part_tgt_tbl,
        {
            "id": exp.DataType.build("INT"),
            "ds": exp.DataType.build("DATETIME"),
            "val": exp.DataType.build("BIGINT"),
        },
        table_properties={
            "duplicate_key": parse_one("(id, ds)"),
            "partition_by": parse_one("RANGE(ds)"),
            "distributed_by": "HASH(id) BUCKETS 1",
        },
    )
    part_ops = adapter.get_alter_operations(part_cur_tbl, part_tgt_tbl)
    part_by_col = {op.column_parts[0].name: op for op in part_ops}  # type: ignore[attr-defined]
    assert part_by_col["ds"].is_destructive and not part_by_col["ds"].is_additive
    assert part_by_col["val"].is_additive and not part_by_col["val"].is_destructive


def test_catalog_operations_and_connection_handshake(
    ctx: TestContext, doris_connection_config: t.Dict[str, t.Any]
):
    adapter = ctx.engine_adapter
    assert adapter.catalog_support == CatalogSupport.FULL_SUPPORT
    assert adapter.get_current_catalog() == "internal"
    assert adapter.default_catalog == "internal"

    adapter.set_current_catalog("internal")
    assert adapter.get_current_catalog() == "internal"

    tbl = ctx.table("cat_tbl")
    assert tbl.catalog == "internal"
    adapter.create_table(
        tbl,
        {"id": exp.DataType.build("INT")},
        table_properties={"unique_key": parse_one("id")},
    )
    objects = adapter.get_data_objects(f"internal.{tbl.db}", {"cat_tbl"})
    assert objects == [
        DataObject(catalog="internal", schema=tbl.db, name="cat_tbl", type=DataObjectType.TABLE)
    ]

    conn_cfg = DorisConnectionConfig(
        host=doris_connection_config["host"],
        port=doris_connection_config["port"],
        user=doris_connection_config["user"],
        password=doris_connection_config["password"],
        catalog="internal",
        database=tbl.db,
        concurrent_tasks=1,
    )
    cfg_adapter = conn_cfg.create_engine_adapter()
    try:
        row = cfg_adapter.fetchone("SELECT CURRENT_CATALOG(), DATABASE()")
        assert row == ("internal", tbl.db)
    finally:
        cfg_adapter.close()


def test_materialized_view(ctx: TestContext, tmp_path):
    adapter = t.cast(DorisEngineAdapter, ctx.engine_adapter)
    src = ctx.table("mv_src")
    mv = ctx.table("mv_summary")
    schema = src.db
    src_sql = src.sql(dialect="doris", identify=True)
    mv_sql = mv.sql(dialect="doris", identify=True)

    adapter.create_table(
        src,
        {
            "id": exp.DataType.build("INT"),
            "grp": exp.DataType.build("VARCHAR(20)"),
            "amount": exp.DataType.build("INT"),
        },
        table_properties={"duplicate_key": parse_one("(id, grp)"), "replication_num": "1"},
    )
    adapter.execute(
        f"INSERT INTO {src_sql} (id, grp, amount) VALUES (1, 'a', 10), (2, 'a', 20), (3, 'b', 5)"
    )

    adapter.create_view(
        mv,
        parse_one(
            f"SELECT grp, SUM(amount) AS total_amount FROM {src_sql} GROUP BY grp",
            read="doris",
        ),
        target_columns_to_types={
            "grp": exp.DataType.build("VARCHAR(20)"),
            "total_amount": exp.DataType.build("BIGINT"),
        },
        table_description="Group totals MV",
        column_descriptions={"grp": "Group name"},
        materialized=True,
        replace=True,
        view_properties={
            "key": parse_one("grp"),
            "distributed_by": exp.Literal.string("HASH(grp) BUCKETS 2"),
            "replication_num": exp.Literal.number(1),
        },
    )

    compare_dataframes(
        adapter.fetchdf(f"SELECT grp, total_amount FROM {mv_sql} ORDER BY grp"),
        pd.DataFrame([{"grp": "a", "total_amount": 30}, {"grp": "b", "total_amount": 5}]),
    )
    objects = adapter.get_data_objects(f"internal.{schema}", {"mv_summary"})
    assert objects == [
        DataObject(
            catalog="internal",
            schema=schema,
            name="mv_summary",
            type=DataObjectType.MATERIALIZED_VIEW,
        )
    ]

    # Replace existing MV and verify previous_task_id wait returns new query results immediately
    adapter.create_view(
        mv,
        parse_one(
            f"SELECT grp, COUNT(*) AS total_amount FROM {src_sql} GROUP BY grp",
            read="doris",
        ),
        target_columns_to_types={
            "grp": exp.DataType.build("VARCHAR(20)"),
            "total_amount": exp.DataType.build("BIGINT"),
        },
        materialized=True,
        replace=True,
        view_properties={
            "key": parse_one("grp"),
            "distributed_by": exp.Literal.string("HASH(grp) BUCKETS 2"),
            "replication_num": exp.Literal.number(1),
        },
    )
    compare_dataframes(
        adapter.fetchdf(f"SELECT grp, total_amount FROM {mv_sql} ORDER BY grp"),
        pd.DataFrame([{"grp": "a", "total_amount": 2}, {"grp": "b", "total_amount": 1}]),
    )

    # Deferred MV creation + manual COMPLETE refresh
    deferred_mv = ctx.table("mv_deferred")
    deferred_mv_sql = deferred_mv.sql(dialect="doris", identify=True)
    adapter.create_view(
        deferred_mv,
        parse_one(
            f"SELECT grp, SUM(amount) AS total_amount FROM {src_sql} GROUP BY grp",
            read="doris",
        ),
        materialized=True,
        replace=False,
        view_properties={
            "build": exp.Literal.string("DEFERRED"),
            "refresh": exp.Literal.string("COMPLETE ON MANUAL"),
            "replication_num": exp.Literal.number(1),
        },
    )
    adapter.execute(f"INSERT INTO {src_sql} (id, grp, amount) VALUES (4, 'b', 15)")
    adapter.refresh_materialized_view(deferred_mv, mode="COMPLETE", wait=True)
    compare_dataframes(
        adapter.fetchdf(f"SELECT grp, total_amount FROM {deferred_mv_sql} ORDER BY grp"),
        pd.DataFrame([{"grp": "a", "total_amount": 30}, {"grp": "b", "total_amount": 20}]),
    )

    adapter.drop_view(deferred_mv, materialized=True)
    assert adapter.get_data_objects(f"internal.{schema}", {"mv_deferred"}) == []

    # End-to-end SQLMesh Context plan & run with an audited materialized view model
    sqlmesh = _create_sqlmesh_context(ctx, tmp_path)
    base_def = (
        f"MODEL (name {schema}.mv_base_m, kind FULL, dialect doris, start '2024-01-01'); "
        f"SELECT id, grp, amount FROM {src_sql};"
    )
    mv_def = (
        f"MODEL (name {schema}.mv_model_m, kind VIEW (materialized true), dialect doris, "
        f"description 'Context MV', column_descriptions (grp = 'Group key'), "
        f"audits (number_of_rows(threshold := 1)), "
        f"physical_properties ('key' = (grp), distributed_by = 'HASH(grp) BUCKETS 2', replication_num = '1')); "
        f"SELECT grp, SUM(amount) AS total_amount FROM {schema}.mv_base_m GROUP BY grp;"
    )
    sqlmesh.upsert_model(load_sql_based_model(d.parse(base_def, default_dialect="doris")))
    sqlmesh.upsert_model(load_sql_based_model(d.parse(mv_def, default_dialect="doris")))
    sqlmesh.plan(execution_time="2024-01-03 00:00:00", auto_apply=True, no_prompts=True)

    compare_dataframes(
        adapter.fetchdf(f"SELECT grp, total_amount FROM `{schema}`.`mv_model_m` ORDER BY grp"),
        pd.DataFrame([{"grp": "a", "total_amount": 30}, {"grp": "b", "total_amount": 20}]),
    )

    # Routine sqlmesh.run must NOT drop or recreate existing Doris MVs
    physical_schema = f"sqlmesh__{schema}"
    physical_mv_name = next(
        o.name
        for o in adapter.get_data_objects(f"internal.{physical_schema}")
        if "mv_model_m" in o.name
    )
    before_row = adapter.fetchone(
        f'SELECT Id, JobName FROM mv_infos("database"="{physical_schema}") WHERE Name = \'{physical_mv_name}\''
    )
    sqlmesh.run(execution_time="2024-01-04 00:00:00")
    after_row = adapter.fetchone(
        f'SELECT Id, JobName FROM mv_infos("database"="{physical_schema}") WHERE Name = \'{physical_mv_name}\''
    )
    assert before_row is not None and after_row == before_row
