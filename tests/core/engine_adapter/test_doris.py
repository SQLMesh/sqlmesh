# SPDX-License-Identifier: Apache-2.0

# type: ignore
import typing as t
from unittest.mock import MagicMock, call

import pandas as pd  # noqa: TID253
import pytest
from pytest_mock.plugin import MockerFixture
from sqlglot import exp, parse_one

from sqlmesh.core.config.connection import DorisConnectionConfig
from sqlmesh.core.engine_adapter import DorisEngineAdapter
from sqlmesh.core.engine_adapter.shared import (
    CatalogSupport,
    CommentCreationTable,
    CommentCreationView,
    DataObject,
    DataObjectType,
)
from sqlmesh.utils.errors import SQLMeshError, UnsupportedCatalogOperationError
from tests.core.engine_adapter import to_sql_calls

pytestmark = [pytest.mark.doris, pytest.mark.engine]


def test_capability_flags(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    assert adapter.DIALECT == "doris"
    assert adapter.catalog_support == CatalogSupport.FULL_SUPPORT
    assert adapter.SUPPORTS_TRANSACTIONS is False
    assert adapter.SUPPORTS_INDEXES is False
    assert adapter.SUPPORTS_TUPLE_IN is False
    assert adapter.SUPPORTS_REPLACE_TABLE is False
    assert adapter.SUPPORTS_MATERIALIZED_VIEWS is True
    assert adapter.SUPPORTS_MATERIALIZED_VIEW_SCHEMA is True
    assert adapter.RECREATE_MATERIALIZED_VIEW_ON_EVALUATION is False
    assert adapter.COMMENT_CREATION_TABLE == CommentCreationTable.IN_SCHEMA_DEF_NO_CTAS
    assert adapter.COMMENT_CREATION_VIEW == CommentCreationView.IN_SCHEMA_DEF_NO_COMMANDS
    assert exp.DType.VARCHAR in adapter.SCHEMA_DIFFER_KWARGS["parameterized_type_defaults"]


def test_create_table_key_models_and_column_reordering(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)

    adapter.create_table(
        "db.events",
        {
            "payload": exp.DataType.build("VARCHAR(100)"),
            "ds": exp.DataType.build("DATE"),
            "id": exp.DataType.build("BIGINT"),
        },
        table_properties={
            "duplicate_key": parse_one("(id, ds)"),
            "distributed_by": exp.Var(this="RANDOM"),
        },
    )

    adapter.create_table(
        "db.metrics",
        {
            "val": exp.DataType.build("INT"),
            "ds": exp.DataType.build("DATE"),
            "id": exp.DataType.build("BIGINT"),
        },
        table_properties={
            "unique_key": parse_one("(id, ds)"),
            "replication_num": exp.Literal.number(1),
        },
    )

    adapter.create_table(
        "db.custom_unique",
        {"id": exp.DataType.build("INT"), "val": exp.DataType.build("INT")},
        table_properties={
            "unique_key": parse_one("id"),
            "distributed_by": exp.Literal.string("HASH(id) BUCKETS 4"),
            "enable_unique_key_merge_on_write": exp.Literal.string("false"),
        },
    )

    assert to_sql_calls(adapter) == [
        "CREATE TABLE IF NOT EXISTS `db`.`events` (`id` BIGINT, `ds` DATE, `payload` VARCHAR(100)) DUPLICATE KEY (`id`, `ds`) DISTRIBUTED BY RANDOM",
        "CREATE TABLE IF NOT EXISTS `db`.`metrics` (`id` BIGINT, `ds` DATE, `val` INT) UNIQUE KEY (`id`, `ds`) DISTRIBUTED BY HASH (`id`, `ds`) BUCKETS AUTO PROPERTIES ('replication_num'='1', 'enable_unique_key_merge_on_write'='true')",
        "CREATE TABLE IF NOT EXISTS `db`.`custom_unique` (`id` INT, `val` INT) UNIQUE KEY (`id`) DISTRIBUTED BY HASH (`id`) BUCKETS 4 PROPERTIES ('enable_unique_key_merge_on_write'='false')",
    ]


def test_ctas_reorders_key_columns_for_known_and_unknown_types(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)

    adapter.ctas(
        "db.known_ctas",
        parse_one("SELECT payload, ds, id FROM db.src"),
        {
            "payload": exp.DataType.build("VARCHAR(50)"),
            "ds": exp.DataType.build("DATE"),
            "id": exp.DataType.build("INT"),
        },
        table_properties={"unique_key": parse_one("(id, ds)")},
    )

    adapter.ctas(
        "db.unknown_ctas",
        parse_one("SELECT payload, ds, id FROM db.src LIMIT 0"),
        table_properties={"unique_key": parse_one("(id, ds)")},
    )

    assert to_sql_calls(adapter) == [
        "CREATE TABLE IF NOT EXISTS `db`.`known_ctas` UNIQUE KEY (`id`, `ds`) DISTRIBUTED BY HASH (`id`, `ds`) BUCKETS AUTO PROPERTIES ('enable_unique_key_merge_on_write'='true') AS SELECT CAST(`id` AS INT) AS `id`, CAST(`ds` AS DATE) AS `ds`, CAST(`payload` AS VARCHAR(50)) AS `payload` FROM (SELECT `payload`, `ds`, `id` FROM `db`.`src`) AS `_subquery`",
        "CREATE TABLE IF NOT EXISTS `db`.`unknown_ctas` UNIQUE KEY (`id`, `ds`) DISTRIBUTED BY HASH (`id`, `ds`) BUCKETS AUTO PROPERTIES ('enable_unique_key_merge_on_write'='true') AS SELECT `id`, `ds`, `payload` FROM (SELECT `payload`, `ds`, `id` FROM `db`.`src` LIMIT 0) AS `_subquery`",
    ]


def test_ctas_wildcard_projection_with_unique_key(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)

    adapter.ctas(
        "db.prefix_star",
        parse_one("SELECT id, s.* FROM db.src AS s"),
        table_properties={"unique_key": parse_one("id")},
    )
    assert to_sql_calls(adapter) == [
        "CREATE TABLE IF NOT EXISTS `db`.`prefix_star` UNIQUE KEY (`id`) DISTRIBUTED BY HASH (`id`) BUCKETS AUTO PROPERTIES ('enable_unique_key_merge_on_write'='true') AS SELECT `id`, `s`.* FROM `db`.`src` AS `s`",
    ]

    with pytest.raises(SQLMeshError, match="wildcard"):
        adapter.ctas(
            "db.non_prefix_star",
            parse_one("SELECT 1 AS version, 2 AS id, s.* FROM db.src AS s"),
            table_properties={"unique_key": parse_one("id")},
        )


def test_create_table_partitions_and_distribution(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)

    adapter.create_table(
        "db.ranged",
        {"id": exp.DataType.build("INT"), "ds": exp.DataType.build("DATE")},
        table_properties={
            "duplicate_key": exp.Literal.string("id, ds"),
            "partition_by": parse_one("RANGE(ds)"),
            "partitions": parse_one("('PARTITION p1 VALUES LESS THAN (\"2025-01-01\")')"),
            "distributed_by": exp.Literal.string("HASH(id) BUCKETS 8"),
        },
    )

    adapter.create_table(
        "db.listed",
        {"id": exp.DataType.build("INT"), "region": exp.DataType.build("VARCHAR(20)")},
        partitioned_by=[parse_one("id")],
        table_properties={
            "duplicate_key": parse_one("(id, region)"),
            "partition_by": parse_one("LIST(region)"),
            "partitions": exp.Literal.string('PARTITION p_us VALUES IN ("us")'),
            "distributed_by": exp.Literal.string("RANDOM"),
        },
    )

    assert to_sql_calls(adapter) == [
        'CREATE TABLE IF NOT EXISTS `db`.`ranged` (`id` INT, `ds` DATE) DUPLICATE KEY (`id`, `ds`) PARTITION BY RANGE (`ds`) (PARTITION p1 VALUES LESS THAN ("2025-01-01")) DISTRIBUTED BY HASH (`id`) BUCKETS 8',
        'CREATE TABLE IF NOT EXISTS `db`.`listed` (`id` INT, `region` VARCHAR(20)) DUPLICATE KEY (`id`, `region`) PARTITION BY LIST (`region`) (PARTITION p_us VALUES IN ("us")) DISTRIBUTED BY RANDOM',
    ]


def test_create_table_validation_errors(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    cols = {"id": exp.DataType.build("INT"), "val": exp.DataType.build("INT")}

    with pytest.raises(SQLMeshError, match="PRIMARY KEY"):
        adapter.create_table("t", cols, primary_key=("id",))

    with pytest.raises(SQLMeshError, match="PRIMARY KEY"):
        adapter.create_table("t", cols, table_properties={"primary_key": parse_one("id")})

    with pytest.raises(SQLMeshError, match="AGGREGATE KEY"):
        adapter.create_table("t", cols, table_properties={"aggregate_key": parse_one("id")})

    with pytest.raises(SQLMeshError, match="both `unique_key` and `duplicate_key`"):
        adapter.create_table(
            "t",
            cols,
            table_properties={"unique_key": parse_one("id"), "duplicate_key": parse_one("id")},
        )

    with pytest.raises(SQLMeshError, match="not found in table columns"):
        adapter.create_table("t", cols, table_properties={"unique_key": parse_one("missing_col")})

    with pytest.raises(SQLMeshError, match=r"physical_properties \(partition_by = RANGE"):
        adapter.create_table("t", cols, partitioned_by=[parse_one("id")])

    with pytest.raises(SQLMeshError, match=r"physical_properties \(partition_by = RANGE"):
        adapter.create_table("t", cols, partitioned_by=[parse_one("id"), parse_one("val")])


def test_delete_from_truncates_unconditional(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)

    adapter.delete_from("db.t", exp.true())
    adapter.delete_from("db.t", "TRUE")
    adapter.delete_from("db.t", "id = 1")

    assert to_sql_calls(adapter) == [
        "TRUNCATE TABLE `db`.`t`",
        "TRUNCATE TABLE `db`.`t`",
        "DELETE FROM `db`.`t` WHERE `id` = 1",
    ]


def test_replace_by_key_uses_concat_ws_subquery(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    """Doris must NOT emit MySQL's incompatible DELETE _target FROM ... INNER JOIN."""
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.base.EngineAdapter._get_temp_table")
    temp_table_mock.return_value = exp.to_table("db.temp_tbl")

    adapter.merge(
        target_table="db.target",
        source_table=t.cast(exp.Select, parse_one("SELECT id, ts, val FROM db.source")),
        target_columns_to_types={
            "id": exp.DataType.build("INT"),
            "ts": exp.DataType.build("DATETIME"),
            "val": exp.DataType.build("INT"),
        },
        unique_key=[parse_one("id"), parse_one("ts")],
    )

    sql_calls = to_sql_calls(adapter)
    assert any("INNER JOIN" in sql for sql in sql_calls) is False
    assert any("CONCAT_WS" in sql and " IN (" in sql for sql in sql_calls) is True
    adapter.cursor.execute.assert_has_calls(
        [
            call(
                "DELETE FROM `db`.`target` WHERE CONCAT_WS('__SQLMESH_DELIM__', `id`, `ts`) IN (SELECT CONCAT_WS('__SQLMESH_DELIM__', `id`, `ts`) FROM `db`.`temp_tbl`)"
            )
        ]
    )


def test_adjust_physical_properties_for_incremental(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)

    # Promotes unique_key for INCREMENTAL_BY_UNIQUE_KEY
    promoted = adapter.adjust_physical_properties_for_incremental(
        {},
        requires_delete_capable_table=True,
        unique_key=[exp.column("id"), exp.column("ds")],
        model_name="db.m",
    )
    assert isinstance(promoted["unique_key"], exp.Tuple)

    # Keeps explicit unique_key intact
    existing = {"unique_key": parse_one("(id)")}
    assert (
        adapter.adjust_physical_properties_for_incremental(
            existing,
            requires_delete_capable_table=True,
            unique_key=None,
            model_name="db.m",
        )
        is existing
    )

    # Non-delete-capable (append-only) skips requirement
    assert (
        adapter.adjust_physical_properties_for_incremental(
            {},
            requires_delete_capable_table=False,
            unique_key=None,
            model_name="db.m",
        )
        == {}
    )

    # Missing unique_key on incremental model fails clearly
    with pytest.raises(SQLMeshError, match="requires a UNIQUE KEY table"):
        adapter.adjust_physical_properties_for_incremental(
            {},
            requires_delete_capable_table=True,
            unique_key=None,
            model_name="db.m",
        )

    # Expression unique_key fails with an error naming the model
    with pytest.raises(SQLMeshError, match="db.m.*plain column names"):
        adapter.adjust_physical_properties_for_incremental(
            {},
            requires_delete_capable_table=True,
            unique_key=[parse_one("COALESCE(id, 0)")],
            model_name="db.m",
        )


def test_comments(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)

    adapter.create_table(
        "test_table",
        {"a": exp.DataType.build("INT"), "b": exp.DataType.build("INT")},
        table_description="table desc",
        column_descriptions={"a": "col desc"},
    )
    adapter.ctas(
        "test_ctas",
        parse_one("SELECT a, b FROM source_table"),
        {"a": exp.DataType.build("INT"), "b": exp.DataType.build("INT")},
        table_description="ctas desc",
        column_descriptions={"a": "ctas col desc"},
    )
    adapter.create_view(
        "test_view",
        parse_one("SELECT a, b FROM source_table"),
        target_columns_to_types={"a": exp.DataType.build("INT"), "b": exp.DataType.build("INT")},
        table_description="view desc",
        column_descriptions={"a": "view col desc"},
    )
    adapter._create_table_comment("test_table", "new table desc")
    adapter._create_column_comments("test_table", {"a": "new col desc"})

    assert to_sql_calls(adapter) == [
        "CREATE TABLE IF NOT EXISTS `test_table` (`a` INT COMMENT 'col desc', `b` INT) COMMENT 'table desc'",
        "CREATE TABLE IF NOT EXISTS `test_ctas` COMMENT 'ctas desc' AS SELECT CAST(`a` AS INT) AS `a`, CAST(`b` AS INT) AS `b` FROM (SELECT `a`, `b` FROM `source_table`) AS `_subquery`",
        "ALTER TABLE `test_ctas` MODIFY COLUMN `a` COMMENT 'ctas col desc'",
        "CREATE OR REPLACE VIEW `test_view` (`a` COMMENT 'view col desc', `b`) COMMENT 'view desc' AS SELECT `a`, `b` FROM `source_table`",
        "ALTER TABLE `test_table` MODIFY COMMENT 'new table desc'",
        "ALTER TABLE `test_table` MODIFY COLUMN `a` COMMENT 'new col desc'",
    ]


def test_create_index_noop_and_rename_table(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.create_index("db.t", "idx_a", ("a",))
    adapter.rename_table("db.old_t", "db.new_t")

    assert to_sql_calls(adapter) == [
        "ALTER TABLE `db`.`old_t` RENAME `new_t`",
    ]


def test_alter_table_waits_for_schema_change(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.cursor.description = [("JobId",), ("State",), ("Msg",)]
    adapter.cursor.fetchone.side_effect = [
        ("1", "RUNNING", ""),
        ("1", "FINISHED", ""),
        ("2", "FINISHED", ""),
    ]
    mocker.patch("sqlmesh.core.engine_adapter.doris.time.sleep")

    int_t = exp.DataType.build("INT")
    add_ops = adapter.schema_differ.compare_columns(
        "db.t", {"id": int_t, "old_c": int_t}, {"id": int_t, "old_c": int_t, "c": int_t}
    )
    drop_ops = adapter.schema_differ.compare_columns(
        "db.t", {"id": int_t, "old_c": int_t, "c": int_t}, {"id": int_t, "c": int_t}
    )
    adapter.alter_table(add_ops + drop_ops)

    assert to_sql_calls(adapter) == [
        "ALTER TABLE `db`.`t` ADD COLUMN `c` INT",
        "SHOW ALTER TABLE COLUMN FROM `db` WHERE TableName = 't' ORDER BY CreateTime DESC LIMIT 1",
        "SHOW ALTER TABLE COLUMN FROM `db` WHERE TableName = 't' ORDER BY CreateTime DESC LIMIT 1",
        "ALTER TABLE `db`.`t` DROP COLUMN `old_c`",
        "SHOW ALTER TABLE COLUMN FROM `db` WHERE TableName = 't' ORDER BY CreateTime DESC LIMIT 1",
    ]


def test_alter_table_raises_on_cancelled_schema_change(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.cursor.description = [("JobId",), ("State",), ("Msg",)]
    adapter.cursor.fetchone.return_value = ("1", "CANCELLED", "incompatible change")

    int_t = exp.DataType.build("INT")
    add_ops = adapter.schema_differ.compare_columns(
        "db.t", {"id": int_t}, {"id": int_t, "c": int_t}
    )
    with pytest.raises(SQLMeshError, match="cancelled"):
        adapter.alter_table(add_ops)


def test_alter_table_raises_on_timeout(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.cursor.description = [("JobId",), ("State",), ("Msg",)]
    adapter.cursor.fetchone.return_value = ("1", "RUNNING", "")
    mocker.patch("sqlmesh.core.engine_adapter.doris.time.sleep")
    mocker.patch("sqlmesh.core.engine_adapter.doris.time.monotonic", side_effect=[0.0, 100.0])

    int_t = exp.DataType.build("INT")
    add_ops = adapter.schema_differ.compare_columns(
        "db.t", {"id": int_t}, {"id": int_t, "c": int_t}
    )
    with pytest.raises(SQLMeshError, match="Timed out waiting for Doris schema change"):
        adapter.alter_table(add_ops)


def test_alter_table_preserves_column_comments(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.cursor.description = [("JobId",), ("State",), ("Msg",)]
    adapter.cursor.fetchall.return_value = [("x", "important")]
    adapter.cursor.fetchone.return_value = ("1", "FINISHED", "")

    alter_ops = adapter.schema_differ.compare_columns(
        "rv.cur",
        {"id": exp.DataType.build("INT"), "x": exp.DataType.build("VARCHAR(10)")},
        {"id": exp.DataType.build("INT"), "x": exp.DataType.build("VARCHAR(20)")},
    )
    adapter.alter_table(alter_ops)

    assert to_sql_calls(adapter) == [
        "SELECT column_name, column_comment FROM information_schema.`columns` WHERE (table_name = 'cur' AND table_schema = 'rv') AND column_name IN ('x')",
        "ALTER TABLE `rv`.`cur` MODIFY COLUMN `x` VARCHAR(20)",
        "SHOW ALTER TABLE COLUMN FROM `rv` WHERE TableName = 'cur' ORDER BY CreateTime DESC LIMIT 1",
        "ALTER TABLE `rv`.`cur` MODIFY COLUMN `x` COMMENT 'important'",
    ]


def test_alter_table_skips_empty_column_comments_and_uses_database_when_unqualified(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.cursor.description = [("JobId",), ("State",), ("Msg",)]
    adapter.cursor.fetchall.return_value = [("x", "")]
    adapter.cursor.fetchone.return_value = ("1", "FINISHED", "")

    alter_ops = adapter.schema_differ.compare_columns(
        "cur",
        {"id": exp.DataType.build("INT"), "x": exp.DataType.build("VARCHAR(10)")},
        {"id": exp.DataType.build("INT"), "x": exp.DataType.build("VARCHAR(20)")},
    )
    adapter.alter_table(alter_ops)

    assert to_sql_calls(adapter) == [
        "SELECT column_name, column_comment FROM information_schema.`columns` WHERE (table_name = 'cur' AND table_schema = DATABASE()) AND column_name IN ('x')",
        "ALTER TABLE `cur` MODIFY COLUMN `x` VARCHAR(20)",
        "SHOW ALTER TABLE COLUMN WHERE TableName = 'cur' ORDER BY CreateTime DESC LIMIT 1",
    ]


def test_columns_normalizes_doris_describe_types(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.cursor.fetchall.return_value = [
        ("flag", "tinyint(1)"),
        ("tiny", "tinyint(4)"),
        ("small", "smallint(6)"),
        ("num", b"int(11)"),
        ("big", "bigint(20)"),
        ("huge", "largeint(40)"),
        ("dec", "decimalv3(10, 2)"),
        ("dt_only", "datev2"),
        ("ts", "datetimev2(3)"),
        ("doc", "jsonb"),
        ("dyn", "variant"),
        ("tags", "array<varchar(20)>"),
        ("attrs", "map<text,int>"),
        ("profile", "struct<`a`:int NULL,`b`:varchar(20) NULL>"),
        (" spaced_col", "int(11)"),
        ("   ", "int(11)"),
        ("# index info", ""),
        ("ignored_after_hash", "int"),
    ]

    cols = adapter.columns("db.t")
    rendered = {k: v.sql(dialect="doris") for k, v in cols.items()}
    assert rendered == {
        "flag": "BOOLEAN",
        "tiny": "TINYINT",
        "small": "SMALLINT",
        "num": "INT",
        "big": "BIGINT",
        "huge": "LARGEINT",
        "dec": "DECIMAL(10, 2)",
        "dt_only": "DATE",
        "ts": "DATETIME(3)",
        "doc": "JSON",
        "dyn": "VARIANT",
        "tags": "ARRAY<VARCHAR(20)>",
        "attrs": "MAP<STRING, INT>",
        "profile": "STRUCT<a INT, b VARCHAR(20)>",
        " spaced_col": "INT",
    }
    assert cols["huge"] == exp.DataType.build("LARGEINT", dialect="doris", udt=True)


def test_create_table_complex_types(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.create_table(
        "db.complex_tbl",
        {
            "id": exp.DataType.build("BIGINT", dialect="doris"),
            "huge": exp.DataType.build("LARGEINT", dialect="doris", udt=True),
            "ids": exp.DataType.build("ARRAY<INT>", dialect="doris"),
            "tags": exp.DataType.build("ARRAY<VARCHAR(20)>", dialect="doris"),
            "attrs": exp.DataType.build("MAP<STRING, INT>", dialect="doris"),
            "payload": exp.DataType.build("JSON", dialect="doris"),
            "extra": exp.DataType.build("VARIANT", dialect="doris"),
        },
        table_properties={"duplicate_key": parse_one("id")},
    )

    assert to_sql_calls(adapter) == [
        "CREATE TABLE IF NOT EXISTS `db`.`complex_tbl` "
        "(`id` BIGINT, `huge` LARGEINT, `ids` ARRAY<INT>, `tags` ARRAY<VARCHAR(20)>, "
        "`attrs` MAP<STRING, INT>, `payload` JSON, `extra` VARIANT) "
        "DUPLICATE KEY (`id`)"
    ]


def test_schema_differ_type_widening(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    widenings = [
        ("c_tiny", "TINYINT", "INT"),
        ("c_int", "INT", "BIGINT"),
        ("c_int_large", "INT", "LARGEINT"),
        ("c_big", "BIGINT", "LARGEINT"),
        ("c_large", "LARGEINT", "STRING"),
        ("c_flt", "FLOAT", "DOUBLE"),
        ("c_dbl", "DOUBLE", "STRING"),
        ("c_vch", "VARCHAR(20)", "STRING"),
        ("c_vch_len", "VARCHAR(20)", "VARCHAR(100)"),
        ("c_chr", "CHAR(5)", "VARCHAR"),
        ("c_chr_len", "CHAR(5)", "CHAR(10)"),
        ("c_date", "DATE", "DATETIME"),
        ("c_dt0", "DATETIME(0)", "DATETIME(3)"),
    ]
    current = {col: exp.DataType.build(src, dialect="doris", udt=True) for col, src, _ in widenings}
    target = {col: exp.DataType.build(dst, dialect="doris", udt=True) for col, _, dst in widenings}

    ops = adapter.schema_differ.compare_columns("db.t", current, target)
    assert len(ops) == len(widenings)
    assert all(not op.is_destructive for op in ops)
    assert [op.expression.sql(dialect="doris", identify=True) for op in ops] == [
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_tiny` INT",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_int` BIGINT",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_int_large` LARGEINT",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_big` LARGEINT",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_large` STRING",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_flt` DOUBLE",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_dbl` STRING",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_vch` STRING",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_vch_len` VARCHAR(100)",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_chr` VARCHAR",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_chr_len` CHAR(10)",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_date` DATETIME",
        "ALTER TABLE `db`.`t` MODIFY COLUMN `c_dt0` DATETIME(3)",
    ]

    narrowing_ops = adapter.schema_differ.compare_columns(
        "db.t",
        {
            "a": exp.DataType.build("BIGINT", dialect="doris"),
            "b": exp.DataType.build("VARCHAR(100)", dialect="doris"),
        },
        {
            "a": exp.DataType.build("INT", dialect="doris"),
            "b": exp.DataType.build("VARCHAR(20)", dialect="doris"),
        },
    )
    assert all(op.is_destructive for op in narrowing_ops)
    assert len(narrowing_ops) == 4

    udt_ops = adapter.schema_differ.compare_columns(
        "db.t",
        {
            "u1": exp.DataType.build("LARGEINT", dialect="doris", udt=True),
            "u2": exp.DataType.build("IPV4", dialect="doris", udt=True),
            "u3": exp.DataType.build("LARGEINT", dialect="doris", udt=True),
        },
        {
            "u1": exp.DataType.build("IPV4", dialect="doris", udt=True),
            "u2": exp.DataType.build("IPV6", dialect="doris", udt=True),
            "u3": exp.DataType.build("IPV6", dialect="doris", udt=True),
        },
    )
    assert all(op.is_destructive for op in udt_ops)
    assert len(udt_ops) == 6


def test_columns_normalizes_nested_largeint_and_ip_types(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.cursor.fetchall.return_value = [
        ("arr_l", "array<largeint>"),
        ("arr_l40", "array<largeint(40)>"),
        ("map_l", "map<varchar(65533),largeint>"),
        ("struct_l", "struct<`a`:largeint NULL,`b`:int NULL>"),
        ("arr_struct_l", "array<struct<`largeint`:largeint NULL>>"),
        ("arr_v4", "array<ipv4>"),
        ("arr_v6", "array<ipv6>"),
    ]

    cols = adapter.columns("db.t")
    rendered = {k: v.sql(dialect="doris") for k, v in cols.items()}
    assert rendered == {
        "arr_l": "ARRAY<LARGEINT>",
        "arr_l40": "ARRAY<LARGEINT>",
        "map_l": "MAP<VARCHAR(65533), LARGEINT>",
        "struct_l": "STRUCT<a LARGEINT, b INT>",
        "arr_struct_l": "ARRAY<STRUCT<`largeint` LARGEINT>>",
        "arr_v4": "ARRAY<IPV4>",
        "arr_v6": "ARRAY<IPV6>",
    }

    diff_ops = adapter.schema_differ.compare_columns(
        "db.t",
        {"x": exp.DataType.build("ARRAY<INT>", dialect="doris")},
        {"x": cols["arr_l"]},
    )
    assert [op.expression.sql(dialect="doris", identify=True) for op in diff_ops] == [
        "ALTER TABLE `db`.`t` DROP COLUMN `x`",
        "ALTER TABLE `db`.`t` ADD COLUMN `x` ARRAY<LARGEINT>",
    ]
    assert all(op.is_destructive for op in diff_ops)

    with pytest.raises(SQLMeshError, match="Failed to parse nested Doris column type"):
        DorisEngineAdapter._parse_describe_type("array<unknown_future_type>")


def test_get_alter_operations_marks_constrained_columns_destructive(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    mocker.patch.object(
        adapter,
        "columns",
        side_effect=[
            {"id": exp.DataType.build("INT"), "val": exp.DataType.build("INT")},
            {"id": exp.DataType.build("BIGINT"), "val": exp.DataType.build("BIGINT")},
        ],
    )
    adapter.cursor.fetchone.return_value = (
        "t",
        "CREATE TABLE `t` (\n"
        "  `id` int NULL,\n"
        "  `val` int NULL\n"
        ") ENGINE=OLAP\n"
        "UNIQUE KEY(`id`)\n"
        "COMMENT 'DISTRIBUTED BY HASH(`val`)'\n"
        "DISTRIBUTED BY HASH(`id`) BUCKETS AUTO",
    )

    ops = adapter.get_alter_operations("db.t", "db.t_tmp")
    by_col = {op.column_parts[0].name: op for op in ops}
    assert by_col["id"].is_destructive and not by_col["id"].is_additive
    assert by_col["val"].is_additive and not by_col["val"].is_destructive
    assert to_sql_calls(adapter) == ["SHOW CREATE TABLE `db`.`t`"]

    # ignore_destructive=True drops only the destructive MODIFY (`id`) and keeps additive (`val`)
    mocker.patch.object(
        adapter,
        "columns",
        side_effect=[
            {"id": exp.DataType.build("INT"), "val": exp.DataType.build("INT")},
            {"id": exp.DataType.build("BIGINT"), "val": exp.DataType.build("BIGINT")},
        ],
    )
    adapter.cursor.fetchone.return_value = (
        "t",
        "CREATE TABLE `t` (`id` int, `val` int) UNIQUE KEY(`id`) DISTRIBUTED BY HASH(`id`)",
    )
    non_destructive = adapter.get_alter_operations("db.t", "db.t_tmp", ignore_destructive=True)
    assert [op.column_parts[0].name for op in non_destructive] == ["val"]
    assert all(op.is_additive for op in non_destructive)

    # ignore_additive=True keeps only the destructive MODIFY (`id`) and drops additive (`val`)
    mocker.patch.object(
        adapter,
        "columns",
        side_effect=[
            {"id": exp.DataType.build("INT"), "val": exp.DataType.build("INT")},
            {"id": exp.DataType.build("BIGINT"), "val": exp.DataType.build("BIGINT")},
        ],
    )
    adapter.cursor.fetchone.return_value = (
        "t",
        "CREATE TABLE `t` (`id` int, `val` int) UNIQUE KEY(`id`) DISTRIBUTED BY HASH(`id`)",
    )
    destructive_only = adapter.get_alter_operations("db.t", "db.t_tmp", ignore_additive=True)
    assert [op.column_parts[0].name for op in destructive_only] == ["id"]
    assert all(op.is_destructive for op in destructive_only)


def test_get_alter_operations_partitions_keys_and_no_show_on_add_only(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)

    # Range partition, auto range partition, list partition, and non-hash DUPLICATE KEY rules
    mocker.patch.object(
        adapter,
        "columns",
        side_effect=[
            {
                "k1": exp.DataType.build("INT"),
                "k2": exp.DataType.build("INT"),
                "k3": exp.DataType.build("VARCHAR(20)"),
                "ds": exp.DataType.build("DATE"),
            },
            {
                "k1": exp.DataType.build("BIGINT"),
                "k2": exp.DataType.build("BIGINT"),
                "k3": exp.DataType.build("STRING"),
                "ds": exp.DataType.build("DATETIME"),
            },
        ],
    )
    adapter.cursor.fetchone.return_value = (
        "t",
        "CREATE TABLE `t` (`k1` int, `k2` int, `k3` varchar(20), `ds` date) "
        "DUPLICATE KEY(`k1`, `k2`, `k3`, `ds`) "
        "AUTO PARTITION BY RANGE (date_trunc(`ds`, 'day')) () "
        "DISTRIBUTED BY HASH(`k1`) BUCKETS AUTO",
    )
    ops = adapter.get_alter_operations("db.t", "db.t_tmp")
    by_col = {op.column_parts[0].name: op for op in ops}
    assert by_col["k1"].is_destructive  # distribution column
    assert by_col["k2"].is_additive  # non-distribution key column INT -> BIGINT allowed
    assert by_col["k3"].is_destructive  # KEY column VARCHAR -> STRING forbidden
    assert by_col["ds"].is_destructive  # auto-partition column

    # LIST partition extraction
    immutable_cols, key_cols = DorisEngineAdapter._extract_ddl_constrained_columns(
        "CREATE TABLE `t` (`region` varchar(20), `v` int) "
        "AGGREGATE KEY(`region`) "
        "PARTITION BY LIST(`region`) () "
        "DISTRIBUTED BY RANDOM BUCKETS AUTO"
    )
    assert immutable_cols == {"region"}
    assert key_cols == {"region"}

    # Add-only alter must not issue SHOW CREATE TABLE
    adapter.cursor.reset_mock()
    mocker.patch.object(
        adapter,
        "columns",
        side_effect=[
            {"id": exp.DataType.build("INT")},
            {"id": exp.DataType.build("INT"), "extra": exp.DataType.build("INT")},
        ],
    )
    add_ops = adapter.get_alter_operations("db.t", "db.t_tmp")
    assert len(add_ops) == 1
    assert add_ops[0].is_additive
    assert to_sql_calls(adapter) == []


def test_catalog_get_and_set(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.cursor.fetchone.side_effect = [("internal",), (b"iceberg_cat",), None]

    assert adapter.get_current_catalog() == "internal"
    assert adapter.get_current_catalog() == "iceberg_cat"
    assert adapter.get_current_catalog() is None

    adapter.set_current_catalog("iceberg_cat")

    assert to_sql_calls(adapter) == [
        "SELECT CURRENT_CATALOG()",
        "SELECT CURRENT_CATALOG()",
        "SELECT CURRENT_CATALOG()",
        "SWITCH `iceberg_cat`",
    ]


def test_get_data_objects_catalog_qualified(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter, patch_get_data_objects=False)
    rows = pd.DataFrame(
        [
            {"name": "tbl", "schema_name": "analytics", "type": "table"},
            {"name": "ext_tbl", "schema_name": "analytics", "type": "table"},
            {"name": "vw", "schema_name": "analytics", "type": "view"},
            {"name": "mv", "schema_name": "analytics", "type": "materialized_view"},
        ]
    )
    fetchdf_mock = mocker.patch.object(adapter, "fetchdf", return_value=rows)

    objects = adapter.get_data_objects("iceberg.analytics", {"tbl", "ext_tbl", "vw", "mv"})
    assert objects == [
        DataObject(catalog="iceberg", schema="analytics", name="tbl", type=DataObjectType.TABLE),
        DataObject(
            catalog="iceberg", schema="analytics", name="ext_tbl", type=DataObjectType.TABLE
        ),
        DataObject(catalog="iceberg", schema="analytics", name="vw", type=DataObjectType.VIEW),
        DataObject(
            catalog="iceberg",
            schema="analytics",
            name="mv",
            type=DataObjectType.MATERIALIZED_VIEW,
        ),
    ]
    explicit_sql = fetchdf_mock.call_args.args[0].sql(dialect="doris", identify=True)
    assert "FROM `iceberg`.`information_schema`.`tables`" in explicit_sql
    assert "WHEN 'EXTERNAL TABLE' THEN 'table'" in explicit_sql
    assert "WHEN 'SYSTEM VIEW' THEN 'view'" in explicit_sql
    assert "WHEN 'MATERIALIZED VIEW' THEN 'materialized_view'" in explicit_sql
    assert "`table_schema` = 'analytics'" in explicit_sql
    assert "`table_name` IN (" in explicit_sql

    adapter.cursor.fetchall.return_value = []
    mocker.patch.object(adapter, "get_current_catalog", return_value="internal")
    implicit_objects = adapter.get_data_objects("analytics")
    assert all(obj.catalog == "internal" for obj in implicit_objects)
    implicit_sql = fetchdf_mock.call_args.args[0].sql(dialect="doris", identify=True)
    assert "FROM `internal`.`information_schema`.`tables`" in implicit_sql
    assert to_sql_calls(adapter) == [
        "SELECT Name FROM mv_infos(\"database\"='analytics') WHERE Name IN ('ext_tbl', 'tbl')"
    ]


def test_get_data_objects_reclassifies_internal_materialized_views(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter, patch_get_data_objects=False)
    rows = pd.DataFrame(
        [
            {"name": "base_tbl", "schema_name": "analytics", "type": "table"},
            {"name": "daily_mv", "schema_name": "analytics", "type": "table"},
            {"name": "vw", "schema_name": "analytics", "type": "view"},
        ]
    )
    mocker.patch.object(adapter, "fetchdf", return_value=rows)
    adapter.cursor.fetchall.return_value = [("daily_mv",)]

    objects = adapter.get_data_objects("internal.analytics")
    assert objects == [
        DataObject(
            catalog="internal", schema="analytics", name="base_tbl", type=DataObjectType.TABLE
        ),
        DataObject(
            catalog="internal",
            schema="analytics",
            name="daily_mv",
            type=DataObjectType.MATERIALIZED_VIEW,
        ),
        DataObject(catalog="internal", schema="analytics", name="vw", type=DataObjectType.VIEW),
    ]
    assert to_sql_calls(adapter) == [
        "SELECT Name FROM mv_infos(\"database\"='analytics') WHERE Name IN ('base_tbl', 'daily_mv')"
    ]

    ext_adapter = make_mocked_engine_adapter(DorisEngineAdapter, patch_get_data_objects=False)
    mocker.patch.object(ext_adapter, "fetchdf", return_value=rows)
    ext_objects = ext_adapter.get_data_objects("iceberg.analytics")
    assert [obj.type for obj in ext_objects] == [
        DataObjectType.TABLE,
        DataObjectType.TABLE,
        DataObjectType.VIEW,
    ]
    assert to_sql_calls(ext_adapter) == []


def test_catalog_qualified_ddl_and_schema_change_wait(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.create_table(
        "iceberg.analytics.events",
        {"id": exp.DataType.build("INT"), "val": exp.DataType.build("VARCHAR(20)")},
    )
    adapter.rename_table("internal.analytics.old_t", "internal.analytics.new_t")

    with pytest.raises(UnsupportedCatalogOperationError):
        adapter.rename_table("internal.analytics.t", "iceberg.analytics.t")

    int_t = exp.DataType.build("INT")
    ext_ops = adapter.schema_differ.compare_columns(
        "iceberg.analytics.events", {"id": int_t}, {"id": int_t, "c": int_t}
    )
    adapter.alter_table(ext_ops)

    adapter.cursor.description = [("JobId",), ("State",), ("Msg",)]
    adapter.cursor.fetchone.side_effect = [("internal",), ("1", "FINISHED", "")]
    mocker.patch("sqlmesh.core.engine_adapter.doris.time.sleep")
    int_ops = adapter.schema_differ.compare_columns(
        "internal.analytics.events", {"id": int_t}, {"id": int_t, "c": int_t}
    )
    adapter.alter_table(int_ops)

    assert to_sql_calls(adapter) == [
        "CREATE TABLE IF NOT EXISTS `iceberg`.`analytics`.`events` (`id` INT, `val` VARCHAR(20))",
        "ALTER TABLE `internal`.`analytics`.`old_t` RENAME `new_t`",
        "ALTER TABLE `iceberg`.`analytics`.`events` ADD COLUMN `c` INT",
        "ALTER TABLE `internal`.`analytics`.`events` ADD COLUMN `c` INT",
        "SELECT CURRENT_CATALOG()",
        "SHOW ALTER TABLE COLUMN FROM `analytics` WHERE TableName = 'events' ORDER BY CreateTime DESC LIMIT 1",
    ]


def test_alter_table_switches_to_internal_and_restores_external_catalog(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.cursor.description = [("JobId",), ("State",), ("Msg",)]
    adapter.cursor.fetchone.side_effect = [("iceberg",), ("1", "FINISHED", "")]

    int_t = exp.DataType.build("INT")
    ops = adapter.schema_differ.compare_columns(
        "internal.analytics.events", {"id": int_t}, {"id": int_t, "c": int_t}
    )
    adapter.alter_table(ops)

    assert to_sql_calls(adapter) == [
        "ALTER TABLE `internal`.`analytics`.`events` ADD COLUMN `c` INT",
        "SELECT CURRENT_CATALOG()",
        "SWITCH `internal`",
        "SHOW ALTER TABLE COLUMN FROM `analytics` WHERE TableName = 'events' ORDER BY CreateTime DESC LIMIT 1",
        "SWITCH `iceberg`",
    ]

    failing_adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    failing_adapter.cursor.description = [("JobId",), ("State",), ("Msg",)]
    failing_adapter.cursor.fetchone.side_effect = [("iceberg",), ("1", "CANCELLED", "incompatible")]

    with pytest.raises(SQLMeshError, match="cancelled"):
        failing_adapter.alter_table(ops)

    assert to_sql_calls(failing_adapter) == [
        "ALTER TABLE `internal`.`analytics`.`events` ADD COLUMN `c` INT",
        "SELECT CURRENT_CATALOG()",
        "SWITCH `internal`",
        "SHOW ALTER TABLE COLUMN FROM `analytics` WHERE TableName = 'events' ORDER BY CreateTime DESC LIMIT 1",
        "SWITCH `iceberg`",
    ]


def test_fetchdf_initializes_cursor_with_catalog_and_database(mocker: MockerFixture):
    cfg = DorisConnectionConfig(
        host="doris-fe",
        user="admin",
        catalog="iceberg",
        database="analytics",
        check_import=False,
    )
    events: t.List[str] = []
    cursor = MagicMock()
    cursor.execute.side_effect = lambda sql: events.append(f"cursor:{sql}")
    conn = MagicMock()
    conn.cursor.return_value = cursor

    def fake_read_sql_query(sql: str, con: t.Any, **kwargs: t.Any) -> pd.DataFrame:
        assert con is conn
        events.append(f"read_sql_query:{sql}")
        return pd.DataFrame({"x": [1]})

    mocker.patch("pandas.io.sql.read_sql_query", side_effect=fake_read_sql_query)

    adapter = DorisEngineAdapter(lambda: conn, cursor_init=cfg._cursor_init)
    df = adapter.fetchdf("SELECT 1")

    assert list(df["x"]) == [1]
    assert events == [
        "cursor:SWITCH `iceberg`",
        "cursor:USE `analytics`",
        "read_sql_query:SELECT 1",
    ]


def test_alter_table_preserves_column_comments_with_catalog(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    adapter.cursor.description = [("JobId",), ("State",), ("Msg",)]
    adapter.cursor.fetchall.return_value = [("x", "important")]
    adapter.cursor.fetchone.side_effect = [("iceberg",), ("1", "FINISHED", "")]

    alter_ops = adapter.schema_differ.compare_columns(
        "internal.rv.cur",
        {"id": exp.DataType.build("INT"), "x": exp.DataType.build("VARCHAR(10)")},
        {"id": exp.DataType.build("INT"), "x": exp.DataType.build("VARCHAR(20)")},
    )
    adapter.alter_table(alter_ops)

    assert to_sql_calls(adapter) == [
        "SELECT column_name, column_comment FROM internal.information_schema.`columns` WHERE (table_name = 'cur' AND table_schema = 'rv') AND column_name IN ('x')",
        "ALTER TABLE `internal`.`rv`.`cur` MODIFY COLUMN `x` VARCHAR(20)",
        "SELECT CURRENT_CATALOG()",
        "SWITCH `internal`",
        "SHOW ALTER TABLE COLUMN FROM `rv` WHERE TableName = 'cur' ORDER BY CreateTime DESC LIMIT 1",
        "SWITCH `iceberg`",
        "ALTER TABLE `internal`.`rv`.`cur` MODIFY COLUMN `x` COMMENT 'important'",
    ]

    ext_adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    ext_adapter.cursor.fetchall.return_value = [("x", "ext comment")]
    ext_ops = ext_adapter.schema_differ.compare_columns(
        "iceberg.rv.cur",
        {"id": exp.DataType.build("INT"), "x": exp.DataType.build("VARCHAR(10)")},
        {"id": exp.DataType.build("INT"), "x": exp.DataType.build("VARCHAR(20)")},
    )
    ext_adapter.alter_table(ext_ops)

    assert to_sql_calls(ext_adapter) == [
        "SELECT column_name, column_comment FROM iceberg.information_schema.`columns` WHERE (table_name = 'cur' AND table_schema = 'rv') AND column_name IN ('x')",
        "ALTER TABLE `iceberg`.`rv`.`cur` MODIFY COLUMN `x` VARCHAR(20)",
        "ALTER TABLE `iceberg`.`rv`.`cur` MODIFY COLUMN `x` COMMENT 'ext comment'",
    ]


def test_set_current_catalog_clears_data_object_cache(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter, patch_get_data_objects=False)
    current_catalog_mock = mocker.patch.object(
        adapter, "get_current_catalog", return_value="iceberg"
    )
    fetchdf_mock = mocker.patch.object(
        adapter,
        "fetchdf",
        return_value=pd.DataFrame(columns=["name", "schema_name", "type"]),
    )

    assert adapter.get_data_objects("analytics", {"events"}, safe_to_cache=True) == []
    assert adapter.table_exists("analytics.events") is False
    assert to_sql_calls(adapter) == []

    adapter.set_current_catalog("internal")
    current_catalog_mock.return_value = "internal"
    adapter.cursor.fetchall.return_value = []
    fetchdf_mock.return_value = pd.DataFrame(
        [{"name": "events", "schema_name": "analytics", "type": "table"}]
    )

    assert adapter.get_data_objects("analytics", {"events"}, safe_to_cache=True) == [
        DataObject(catalog="internal", schema="analytics", name="events", type=DataObjectType.TABLE)
    ]
    assert adapter.table_exists("analytics.events") is True
    assert to_sql_calls(adapter) == [
        "SWITCH `internal`",
        "SELECT Name FROM mv_infos(\"database\"='analytics') WHERE Name IN ('events')",
        "DESCRIBE `analytics`.`events`",
    ]


def test_create_materialized_view_default_and_replace(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    mocker.patch.object(adapter, "get_data_object", return_value=None)
    adapter.cursor.fetchone.side_effect = [
        None,
        ("task-101", "SUCCESS", ""),
    ]

    adapter.create_view(
        "db.daily_summary",
        parse_one("SELECT id, COUNT(*) AS cnt FROM db.events GROUP BY id"),
        target_columns_to_types={
            "id": exp.DataType.build("INT"),
            "cnt": exp.DataType.build("BIGINT"),
        },
        column_descriptions={"id": "Primary key"},
        materialized=True,
        replace=True,
    )

    assert to_sql_calls(adapter) == [
        "SELECT TaskId FROM tasks(\"type\"=\"mv\") WHERE MvDatabaseName = 'db' AND MvName = 'daily_summary' ORDER BY CreateTime DESC LIMIT 1",
        "DROP MATERIALIZED VIEW IF EXISTS `db`.`daily_summary`",
        "CREATE MATERIALIZED VIEW `db`.`daily_summary` (`id` COMMENT 'Primary key', `cnt`) BUILD IMMEDIATE REFRESH AUTO ON MANUAL DISTRIBUTED BY RANDOM BUCKETS AUTO AS SELECT `id`, COUNT(*) AS `cnt` FROM `db`.`events` GROUP BY `id`",
        "SELECT TaskId, Status, ErrorMsg FROM tasks(\"type\"=\"mv\") WHERE MvDatabaseName = 'db' AND MvName = 'daily_summary' ORDER BY CreateTime DESC LIMIT 1",
    ]


def test_create_materialized_view_custom_properties_and_deferred(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)

    adapter.create_view(
        "db.sched_mv",
        parse_one("SELECT id, ds, val FROM db.events"),
        target_columns_to_types={
            "id": exp.DataType.build("INT"),
            "ds": exp.DataType.build("DATE"),
            "val": exp.DataType.build("DOUBLE"),
        },
        replace=False,
        materialized=True,
        materialized_properties={"partitioned_by": [exp.column("ds")]},
        table_description="Hourly summary MV",
        column_descriptions={"id": "Event ID"},
        view_properties={
            "build": exp.Literal.string("DEFERRED"),
            "refresh": exp.Literal.string(
                "COMPLETE ON SCHEDULE EVERY 1 HOUR STARTS '2026-01-01 00:00:00'"
            ),
            "key": parse_one("(id, ds)"),
            "distributed_by": exp.Literal.string("HASH(id) BUCKETS 4"),
            "replication_num": exp.Literal.number(1),
        },
    )

    adapter.create_view(
        "db.commit_mv",
        parse_one("SELECT id, ds FROM db.events"),
        replace=False,
        materialized=True,
        column_descriptions={"id": "Event ID"},
        view_properties={
            "build": exp.Literal.string("DEFERRED"),
            "refresh": exp.Literal.string("AUTO ON COMMIT"),
            "partition_by": parse_one("DATE_TRUNC(ds, 'DAY')", read="doris"),
        },
    )

    assert to_sql_calls(adapter) == [
        "CREATE MATERIALIZED VIEW `db`.`sched_mv` (`id` COMMENT 'Event ID', `ds`, `val`) BUILD DEFERRED REFRESH COMPLETE ON SCHEDULE EVERY 1 HOUR STARTS '2026-01-01 00:00:00' KEY (`id`, `ds`) COMMENT 'Hourly summary MV' PARTITION BY (`ds`) DISTRIBUTED BY HASH (`id`) BUCKETS 4 PROPERTIES ('replication_num'='1') AS SELECT `id`, `ds`, `val` FROM `db`.`events`",
        "CREATE MATERIALIZED VIEW `db`.`commit_mv` BUILD DEFERRED REFRESH AUTO ON COMMIT PARTITION BY (DATE_TRUNC(`ds`, 'DAY')) DISTRIBUTED BY RANDOM BUCKETS AUTO AS SELECT `id`, `ds` FROM `db`.`events`",
    ]


def test_create_materialized_view_validation_before_drop(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    get_obj_mock = mocker.patch.object(adapter, "get_data_object", return_value=None)
    query = parse_one("SELECT id, ds FROM db.events")

    with pytest.raises(SQLMeshError, match="`unique_key` is not supported"):
        adapter.create_view(
            "db.bad_mv",
            query,
            materialized=True,
            replace=True,
            view_properties={"unique_key": parse_one("id")},
        )

    for invalid_key in ("duplicate_key", "primary_key", "aggregate_key"):
        with pytest.raises(SQLMeshError, match=f"`{invalid_key}` is not supported"):
            adapter.create_view(
                "db.bad_mv",
                query,
                materialized=True,
                replace=True,
                view_properties={invalid_key: parse_one("id")},
            )

    with pytest.raises(SQLMeshError, match="`build` mode"):
        adapter.create_view(
            "db.bad_mv",
            query,
            materialized=True,
            replace=True,
            view_properties={"build": exp.Literal.string("INVALID")},
        )

    with pytest.raises(SQLMeshError, match="`refresh` clause"):
        adapter.create_view(
            "db.bad_mv",
            query,
            materialized=True,
            replace=True,
            view_properties={"refresh": exp.Literal.string("EVERY HOUR")},
        )

    with pytest.raises(SQLMeshError, match="Cannot specify both model-level `partitioned_by`"):
        adapter.create_view(
            "db.bad_mv",
            query,
            materialized=True,
            replace=True,
            materialized_properties={"partitioned_by": [exp.column("ds")]},
            view_properties={"partition_by": exp.column("ds")},
        )

    with pytest.raises(SQLMeshError, match="refresh schedule unit"):
        adapter.create_view(
            "db.bad_mv",
            query,
            materialized=True,
            replace=True,
            view_properties={"refresh": exp.Literal.string("AUTO ON SCHEDULE EVERY 1 BANANA")},
        )

    for bad_partition_kwargs in (
        {"view_properties": {"partition_by": parse_one("ABS(ds)")}},
        {"view_properties": {"partition_by": exp.Literal.string("ABS(ds)")}},
        {"materialized_properties": {"partitioned_by": [parse_one("ABS(ds)")]}},
    ):
        with pytest.raises(
            SQLMeshError,
            match="Unsupported Doris materialized view `partition_by` expression",
        ):
            adapter.create_view(
                "db.bad_mv",
                query,
                materialized=True,
                replace=True,
                **bad_partition_kwargs,
            )

    get_obj_mock.assert_not_called()
    assert to_sql_calls(adapter) == []


def test_drop_and_refresh_materialized_view_and_task_polling(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DorisEngineAdapter)
    mocker.patch("sqlmesh.core.engine_adapter.doris.time.sleep")

    adapter.drop_view("db.my_mv", materialized=True)

    adapter.refresh_materialized_view("db.my_mv", mode="complete", wait=False)

    adapter.cursor.fetchone.side_effect = [
        ("task-old",),
        None,
        ("task-new", "PENDING", ""),
        ("task-new", "RUNNING", ""),
        ("task-new", "SUCCESS", ""),
    ]
    adapter.refresh_materialized_view("db.my_mv", mode="AUTO", wait=True)

    assert to_sql_calls(adapter) == [
        "DROP MATERIALIZED VIEW IF EXISTS `db`.`my_mv`",
        "REFRESH MATERIALIZED VIEW `db`.`my_mv` COMPLETE",
        "SELECT TaskId FROM tasks(\"type\"=\"mv\") WHERE MvDatabaseName = 'db' AND MvName = 'my_mv' ORDER BY CreateTime DESC LIMIT 1",
        "REFRESH MATERIALIZED VIEW `db`.`my_mv` AUTO",
        "SELECT TaskId, Status, ErrorMsg FROM tasks(\"type\"=\"mv\") WHERE MvDatabaseName = 'db' AND MvName = 'my_mv' AND TaskId != 'task-old' ORDER BY CreateTime DESC LIMIT 1",
        "SELECT TaskId, Status, ErrorMsg FROM tasks(\"type\"=\"mv\") WHERE MvDatabaseName = 'db' AND MvName = 'my_mv' AND TaskId != 'task-old' ORDER BY CreateTime DESC LIMIT 1",
        "SELECT TaskId, Status, ErrorMsg FROM tasks(\"type\"=\"mv\") WHERE MvDatabaseName = 'db' AND MvName = 'my_mv' AND TaskId != 'task-old' ORDER BY CreateTime DESC LIMIT 1",
        "SELECT TaskId, Status, ErrorMsg FROM tasks(\"type\"=\"mv\") WHERE MvDatabaseName = 'db' AND MvName = 'my_mv' AND TaskId != 'task-old' ORDER BY CreateTime DESC LIMIT 1",
    ]

    with pytest.raises(SQLMeshError, match="refresh mode"):
        adapter.refresh_materialized_view("db.my_mv", mode="INVALID")

    adapter.cursor.fetchone.side_effect = [("task-err", "FAILED", "syntax error")]
    with pytest.raises(SQLMeshError, match="FAILED: syntax error"):
        adapter._wait_for_mv_refresh(exp.to_table("db.my_mv"))

    adapter.cursor.fetchone.side_effect = [("task-cancel", "CANCELED", "user cancelled")]
    with pytest.raises(SQLMeshError, match="CANCELED: user cancelled"):
        adapter._wait_for_mv_refresh(exp.to_table("db.my_mv"))

    adapter.cursor.fetchone.return_value = ("task-stuck", "RUNNING", "")
    adapter.cursor.fetchone.side_effect = None
    mocker.patch("sqlmesh.core.engine_adapter.doris.time.monotonic", side_effect=[0.0, 100.0])
    with pytest.raises(SQLMeshError, match="Timed out waiting for Doris materialized view refresh"):
        adapter._wait_for_mv_refresh(exp.to_table("db.my_mv"), timeout_seconds=1.0)
