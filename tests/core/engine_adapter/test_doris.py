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
    assert adapter.SUPPORTS_MATERIALIZED_VIEWS is False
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

    mocker.patch.object(adapter, "get_current_catalog", return_value="internal")
    implicit_objects = adapter.get_data_objects("analytics")
    assert all(obj.catalog == "internal" for obj in implicit_objects)
    implicit_sql = fetchdf_mock.call_args.args[0].sql(dialect="doris", identify=True)
    assert "FROM `internal`.`information_schema`.`tables`" in implicit_sql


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
