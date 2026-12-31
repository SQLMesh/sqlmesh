import typing as t
from datetime import date

import pandas as pd  # noqa: TID253
import pytest
from pytest_mock.plugin import MockerFixture
from sqlglot import expressions as exp
from sqlglot import parse_one
from sqlmesh.core.engine_adapter import DuckDBEngineAdapter, EngineAdapter
from tests.core.engine_adapter import to_sql_calls

pytestmark = [pytest.mark.duckdb, pytest.mark.engine]


@pytest.fixture
def adapter(duck_conn):
    duck_conn.execute("CREATE VIEW tbl AS SELECT 1 AS a")
    return DuckDBEngineAdapter(lambda: duck_conn)


def test_create_view(adapter: EngineAdapter, duck_conn):
    adapter.create_view("test_view", parse_one("SELECT a FROM tbl"))  # type: ignore
    adapter.create_view("test_view", parse_one("SELECT a FROM tbl"))  # type: ignore
    assert duck_conn.execute("SELECT * FROM test_view").fetchall() == [(1,)]

    with pytest.raises(Exception):
        adapter.create_view("test_view", parse_one("SELECT a FROM tbl"), replace=False)  # type: ignore


def test_create_schema(adapter: EngineAdapter, duck_conn):
    adapter.create_schema("test_schema")
    assert duck_conn.execute(
        "SELECT 1 FROM information_schema.schemata WHERE schema_name = 'test_schema'"
    ).fetchall() == [(1,)]
    with pytest.raises(Exception):
        adapter.create_schema("test_schema", ignore_if_exists=False, warn_on_error=False)


def test_table_exists(adapter: EngineAdapter, duck_conn):
    assert not adapter.table_exists("test_table")
    assert adapter.table_exists("tbl")


def test_create_table(adapter: EngineAdapter, duck_conn):
    columns_to_types = {
        "cola": exp.DataType.build("INT"),
        "colb": exp.DataType.build("TEXT"),
    }
    expected_columns = [
        ("cola", "INTEGER", "YES", None, None, None),
        ("colb", "VARCHAR", "YES", None, None, None),
    ]
    adapter.create_table("test_table", columns_to_types)
    assert duck_conn.execute("DESCRIBE test_table").fetchall() == expected_columns
    adapter.create_table(
        "test_table2",
        columns_to_types,
        storage_format="ICEBERG",
        partitioned_by=[exp.to_column("colb")],
    )
    assert duck_conn.execute("DESCRIBE test_table").fetchall() == expected_columns


@pytest.mark.parametrize("by_time", [True, False])
@pytest.mark.parametrize("use_dataframe", [True, False])
def test_scd_type_2_preserves_nulls(adapter: EngineAdapter, by_time: bool, use_dataframe: bool):
    columns_to_types = {
        name: exp.DataType.build(data_type)
        for name, data_type in {
            "id": "INT",
            "value": "TEXT",
            "tracked_value": "TEXT",
            "updated_at": "TIMESTAMP",
            "valid_from": "TIMESTAMP",
            "valid_to": "TIMESTAMP",
        }.items()
    }
    source_columns_to_types = {
        name: data_type
        for name, data_type in columns_to_types.items()
        if name not in {"valid_from", "valid_to"}
    }
    adapter.create_table("history", columns_to_types)
    scd_kwargs: t.Dict[str, t.Any] = {
        "unique_key": [exp.column("id")],
        "valid_from_col": exp.column("valid_from"),
        "valid_to_col": exp.column("valid_to"),
        "target_columns_to_types": columns_to_types,
    }
    loads: t.List[t.Tuple[str, t.List[t.Tuple[t.Any, ...]]]] = [
        (
            "2026-09-29",
            [
                (1, None, "initial", "2026-09-29"),
                (2, None, "stable", "2026-09-29"),
                (3, "C", "initial", "2026-09-29"),
                (4, "deleted", "stable", "2026-09-29"),
                (None, "null-key", "stable", "2026-09-29"),
            ],
        ),
        (
            "2026-09-30",
            [
                (1, "A", "next", "2026-09-30"),
                (2, "ignored", "stable", "2026-09-29"),
                (3, None, "next", "2026-09-30"),
                (5, "new", "stable", "2026-09-30"),
            ],
        ),
        (
            "2026-10-01",
            [
                (1, "B", "final", "2026-10-01"),
                (2, "ignored", "stable", "2026-09-29"),
                (3, None, "next", "2026-09-30"),
                (5, "new", "stable", "2026-09-30"),
            ],
        ),
    ]
    for execution_time, rows in loads:
        source = (
            pd.DataFrame(rows, columns=list(source_columns_to_types))
            if use_dataframe
            else adapter._values_to_sql(
                rows,
                target_columns_to_types=source_columns_to_types,
                batch_start=0,
                batch_end=len(rows),
            )
        )
        if by_time:
            adapter.scd_type_2_by_time(
                "history",
                source,
                execution_time=execution_time,
                updated_at_col=exp.column("updated_at"),
                updated_at_as_valid_from=True,
                **scd_kwargs,
            )
        else:
            adapter.scd_type_2_by_column(
                "history",
                source,
                execution_time=execution_time,
                check_columns=[exp.column("tracked_value")],
                execution_time_as_valid_from=True,
                **scd_kwargs,
            )

    assert adapter.fetchall(
        "SELECT id, value, CAST(valid_from AS DATE), CAST(valid_to AS DATE) "
        "FROM history ORDER BY id NULLS LAST, valid_from"
    ) == [
        (1, None, date(2026, 9, 29), date(2026, 9, 30)),
        (1, "A", date(2026, 9, 30), date(2026, 10, 1)),
        (1, "B", date(2026, 10, 1), None),
        (2, None, date(2026, 9, 29), None),
        (3, "C", date(2026, 9, 29), date(2026, 9, 30)),
        (3, None, date(2026, 9, 30), None),
        (4, "deleted", date(2026, 9, 29), date(2026, 9, 30)),
        (5, "new", date(2026, 9, 30), None),
        (None, "null-key", date(2026, 9, 29), date(2026, 9, 30)),
    ]


def test_scd_type_2_marker_collision(adapter: EngineAdapter):
    columns_to_types = {
        name: exp.DataType.build(column_type)
        for name, column_type in {
            "id": "INT",
            "T__EXISTS": "TEXT",
            "t__exists_2": "TEXT",
            "_exists_3": "TEXT",
            "updated_at": "TIMESTAMP",
            "valid_from": "TIMESTAMP",
            "valid_to": "TIMESTAMP",
        }.items()
    }
    source_columns_to_types = {
        name: column_type
        for name, column_type in columns_to_types.items()
        if name not in {"valid_from", "valid_to"}
    }
    adapter.create_table("history", columns_to_types)
    loads: t.List[t.Tuple[str, t.List[t.Tuple[t.Any, ...]]]] = [
        ("2026-09-29", [(1, "keep", "keep", "keep", "2026-09-29")]),
        (
            "2026-09-30",
            [
                (1, None, "keep", "keep", "2026-09-30"),
                (2, "keep", "keep", "keep", "2026-09-30"),
            ],
        ),
    ]
    for execution_time, rows in loads:
        adapter.scd_type_2_by_time(
            "history",
            adapter._values_to_sql(
                rows,
                target_columns_to_types=source_columns_to_types,
                batch_start=0,
                batch_end=len(rows),
            ),
            unique_key=[exp.column("id")],
            valid_from_col=exp.column("valid_from"),
            valid_to_col=exp.column("valid_to"),
            execution_time=execution_time,
            updated_at_col=exp.column("updated_at"),
            updated_at_as_valid_from=True,
            target_columns_to_types=columns_to_types,
        )
    assert adapter.fetchall(
        'SELECT id, "T__EXISTS", t__exists_2, _exists_3 FROM history ORDER BY id, valid_from'
    ) == [(1, "keep", "keep", "keep"), (1, None, "keep", "keep"), (2, "keep", "keep", "keep")]


@pytest.mark.parametrize("by_time", [True, False])
def test_scd_type_2_null_valid_from(adapter: EngineAdapter, by_time: bool):
    columns_to_types = {
        name: exp.DataType.build(data_type)
        for name, data_type in {
            "id": "INT",
            "value": "TEXT",
            "updated_at": "TIMESTAMP",
            "valid_from": "TIMESTAMP",
            "valid_to": "TIMESTAMP",
        }.items()
    }
    source_columns_to_types = {
        name: data_type
        for name, data_type in columns_to_types.items()
        if name not in {"valid_from", "valid_to"}
    }
    adapter.create_table("history", columns_to_types)
    scd_kwargs: t.Dict[str, t.Any] = {
        "unique_key": [exp.column("id")],
        "valid_from_col": exp.column("valid_from"),
        "valid_to_col": exp.column("valid_to"),
        "target_columns_to_types": columns_to_types,
    }
    for is_initial in [True, False]:
        rows: t.List[t.Tuple[t.Any, ...]] = (
            [(1, "keep", None)] if is_initial else [(2, "new", "2026-09-30")]
        )
        source = adapter._values_to_sql(
            rows,
            target_columns_to_types=source_columns_to_types,
            batch_start=0,
            batch_end=1,
        )
        if by_time:
            adapter.scd_type_2_by_time(
                "history",
                source,
                execution_time="2026-09-29" if is_initial else "2026-09-30",
                updated_at_col=exp.column("updated_at"),
                updated_at_as_valid_from=True,
                **scd_kwargs,
            )
        else:
            adapter.scd_type_2_by_column(
                "history",
                source,
                execution_time=exp.column("updated_at") if is_initial else "2026-09-30",
                check_columns=[exp.column("value")],
                execution_time_as_valid_from=True,
                **scd_kwargs,
            )
        assert adapter.fetchall("SELECT id, value FROM history ORDER BY id") == (
            [(1, "keep")] if is_initial else [(1, "keep"), (2, "new")]
        )


def test_replace_query_pandas(adapter: EngineAdapter, duck_conn):
    df = pd.DataFrame({"a": [1, 2, 3], "b": [4, 5, 6]})
    adapter.replace_query(
        "test_table", df, {"a": exp.DataType.build("long"), "b": exp.DataType.build("long")}
    )
    pd.testing.assert_frame_equal(adapter.fetchdf("SELECT * FROM test_table"), df)


def test_set_current_catalog(make_mocked_engine_adapter: t.Callable, duck_conn):
    adapter = make_mocked_engine_adapter(DuckDBEngineAdapter)
    adapter.set_current_catalog("test_catalog")

    assert to_sql_calls(adapter) == [
        'USE "test_catalog"',
    ]


def test_temporary_table(make_mocked_engine_adapter: t.Callable, mocker: MockerFixture):
    adapter = make_mocked_engine_adapter(DuckDBEngineAdapter)

    mocker.patch.object(adapter, "get_current_catalog", return_value="test_catalog")
    mocker.patch.object(adapter, "fetchone", return_value=("test_catalog",))

    adapter.create_table(
        "test_table",
        {"a": exp.DataType.build("INT"), "b": exp.DataType.build("INT")},
        table_properties={"creatable_type": exp.Column(this=exp.Identifier(this="Temporary"))},
    )

    assert to_sql_calls(adapter) == [
        'CREATE TEMPORARY TABLE IF NOT EXISTS "test_table" ("a" INT, "b" INT)',
    ]


def test_create_catalog(make_mocked_engine_adapter: t.Callable) -> None:
    adapter: DuckDBEngineAdapter = make_mocked_engine_adapter(DuckDBEngineAdapter)
    adapter.create_catalog(exp.to_identifier("foo"))

    assert to_sql_calls(adapter) == ["ATTACH IF NOT EXISTS 'foo.db' AS \"foo\""]


def test_create_catalog_motherduck(make_mocked_engine_adapter: t.Callable) -> None:
    adapter: DuckDBEngineAdapter = make_mocked_engine_adapter(
        DuckDBEngineAdapter, is_motherduck=True
    )
    adapter.create_catalog(exp.to_identifier("foo"))

    assert to_sql_calls(adapter) == ['CREATE DATABASE IF NOT EXISTS "foo"']


def test_drop_catalog(make_mocked_engine_adapter: t.Callable) -> None:
    adapter: DuckDBEngineAdapter = make_mocked_engine_adapter(DuckDBEngineAdapter)
    adapter.drop_catalog(exp.to_identifier("foo"))

    assert to_sql_calls(adapter) == ['DETACH DATABASE IF EXISTS "foo"']


def test_drop_catalog_motherduck(make_mocked_engine_adapter: t.Callable) -> None:
    adapter: DuckDBEngineAdapter = make_mocked_engine_adapter(
        DuckDBEngineAdapter, is_motherduck=True
    )
    adapter.drop_catalog(exp.to_identifier("foo"))

    assert to_sql_calls(adapter) == ['DROP DATABASE IF EXISTS "foo" CASCADE']


@pytest.fixture
def ducklake_conn(duck_conn):
    # Don't call install_extension here: on Windows it fails with "Access is denied"
    # once an earlier test in this process has loaded DuckLake. LOAD auto-installs it
    # when missing, and Windows CI pre-installs it before pytest.
    duck_conn.load_extension("ducklake")
    return duck_conn


@pytest.mark.xdist_group("ducklake_extension")
def test_ducklake_partitioning(adapter: EngineAdapter, ducklake_conn, tmp_path):
    catalog = "a_ducklake_db"

    ducklake_conn.execute(
        f"ATTACH 'ducklake:{tmp_path}/{catalog}.ducklake' AS {catalog} (DATA_PATH '{tmp_path}');"
    )

    # no partitions on catalog creation
    partition_info = ducklake_conn.execute(
        f"SELECT * FROM __ducklake_metadata_{catalog}.main.ducklake_partition_info"
    ).fetchdf()
    assert partition_info.empty

    adapter.set_current_catalog(catalog)
    adapter.create_schema("test_schema")
    adapter.create_table(
        "test_schema.test_table",
        {"a": exp.DataType.build("INT"), "b": exp.DataType.build("INT")},
        partitioned_by=[exp.to_column("a"), exp.to_column("b")],
    )

    # 1 partition after table creation
    partition_info = ducklake_conn.execute(
        f"SELECT * FROM __ducklake_metadata_{catalog}.main.ducklake_partition_info"
    ).fetchdf()
    assert partition_info.shape[0] == 1


@pytest.mark.xdist_group("ducklake_extension")
def test_drop_table_ducklake_no_cascade(adapter: EngineAdapter, ducklake_conn, tmp_path):
    # DuckLake does not implement DROP TABLE/VIEW ... CASCADE, so the adapter must
    # omit CASCADE for objects in a DuckLake catalog while keeping it for native catalogs.
    catalog = "a_ducklake_db"

    ducklake_conn.execute(
        f"ATTACH 'ducklake:{tmp_path}/{catalog}.ducklake' AS {catalog} (DATA_PATH '{tmp_path}');"
    )

    ducklake_conn.execute(f"CREATE SCHEMA {catalog}.phys")
    ducklake_conn.execute(f"CREATE SCHEMA {catalog}.virt")
    ducklake_conn.execute(f"CREATE TABLE {catalog}.phys.t (i INTEGER)")
    ducklake_conn.execute(f"CREATE VIEW {catalog}.virt.v AS SELECT * FROM {catalog}.phys.t")

    # native catalog, cascade is passed through
    ducklake_conn.execute("CREATE TABLE memory.main.native_t (i INTEGER)")
    ducklake_conn.execute("CREATE VIEW memory.main.native_v AS SELECT * FROM memory.main.native_t")

    adapter.drop_table(f"{catalog}.phys.t", cascade=True)
    adapter.drop_view(f"{catalog}.virt.v", cascade=True)
    adapter.drop_table("memory.main.native_t", cascade=True)
    adapter.drop_view("memory.main.native_v", cascade=True)

    assert not adapter.table_exists(f"{catalog}.phys.t")
    assert not adapter.table_exists(f"{catalog}.virt.v")
    assert not adapter.table_exists("memory.main.native_t")
    assert not adapter.table_exists("memory.main.native_v")


@pytest.mark.xdist_group("ducklake_extension")
def test_drop_table_ducklake_no_cascade_mixed_case_alias(
    adapter: EngineAdapter, ducklake_conn, tmp_path
):
    # Catalog aliases keep their case in duckdb_databases(), but SQLMesh normalizes
    # table names to lowercase, so the catalog type lookup must be case-insensitive.
    ducklake_conn.execute(
        f"ATTACH 'ducklake:{tmp_path}/my_lake.ducklake' AS \"MyLake\" (DATA_PATH '{tmp_path}');"
    )
    ducklake_conn.execute("CREATE SCHEMA MyLake.phys")
    ducklake_conn.execute("CREATE TABLE MyLake.phys.t (i INTEGER)")
    ducklake_conn.execute("CREATE VIEW MyLake.phys.v AS SELECT * FROM MyLake.phys.t")

    adapter.drop_table("mylake.phys.t", cascade=True)
    adapter.drop_view("mylake.phys.v", cascade=True)

    assert not adapter.table_exists("mylake.phys.t")
    assert not adapter.table_exists("mylake.phys.v")


def test_drop_object_cascade_by_catalog_type(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(DuckDBEngineAdapter)
    adapter.fetchone = lambda *_args, **_kwargs: ("ducklake",)  # type: ignore

    adapter.drop_table("lake.phys.t", cascade=True)
    adapter.drop_view("lake.virt.v", cascade=True)
    # schema cascade is supported by DuckLake and must be preserved
    adapter.drop_schema("lake.virt", cascade=True)

    adapter.fetchone = lambda *_args, **_kwargs: ("duckdb",)  # type: ignore
    adapter.drop_table("native.phys.t", cascade=True)

    assert to_sql_calls(adapter) == [
        'DROP TABLE IF EXISTS "lake"."phys"."t"',
        'DROP VIEW IF EXISTS "lake"."virt"."v"',
        'DROP SCHEMA IF EXISTS "lake"."virt" CASCADE',
        'DROP TABLE IF EXISTS "native"."phys"."t" CASCADE',
    ]


def test_get_data_objects_postgres_catalog(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    from sqlmesh.core.engine_adapter.shared import DataObject, DataObjectType

    adapter = make_mocked_engine_adapter(DuckDBEngineAdapter, patch_get_data_objects=False)
    mocker.patch.object(adapter, "get_current_catalog", return_value="pg_catalog_db")
    mocker.patch.object(adapter, "_get_catalog_type", return_value="postgres")
    fetchdf_mock = mocker.patch.object(
        adapter,
        "fetchdf",
        return_value=pd.DataFrame(
            [
                {"name": "my_table", "schema": "public", "type": "table"},
                {"name": "my_view", "schema": "public", "type": "view"},
                {"name": "my_matview", "schema": "public", "type": "materialized_view"},
            ]
        ),
    )

    data_objects = adapter._get_data_objects("public", {"my_view", "my_table"})

    assert data_objects == [
        DataObject(
            catalog="pg_catalog_db", schema="public", name="my_table", type=DataObjectType.TABLE
        ),
        DataObject(
            catalog="pg_catalog_db", schema="public", name="my_view", type=DataObjectType.VIEW
        ),
        DataObject(
            catalog="pg_catalog_db",
            schema="public",
            name="my_matview",
            type=DataObjectType.MATERIALIZED_VIEW,
        ),
    ]

    executed_sql = fetchdf_mock.call_args[0][0].sql(dialect="duckdb")
    assert "POSTGRES_QUERY('pg_catalog_db'," in executed_sql
    assert "pg_catalog.pg_tables" in executed_sql
    assert "pg_catalog.pg_views" in executed_sql
    assert "pg_catalog.pg_matviews" in executed_sql
    assert "schema_name = ''public''" in executed_sql
    assert "name IN (''my_table'', ''my_view'')" in executed_sql


def test_get_data_objects_native_duckdb_catalog_uses_information_schema(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DuckDBEngineAdapter, patch_get_data_objects=False)
    mocker.patch.object(adapter, "get_current_catalog", return_value="memory")
    mocker.patch.object(adapter, "_get_catalog_type", return_value="duckdb")
    fetchdf_mock = mocker.patch.object(
        adapter,
        "fetchdf",
        return_value=pd.DataFrame(columns=["name", "schema", "type"]),
    )

    assert adapter._get_data_objects("main", {"tbl"}) == []
    executed_sql = fetchdf_mock.call_args[0][0].sql(dialect="duckdb")
    assert "system.information_schema.tables" in executed_sql
    assert "POSTGRES_QUERY" not in executed_sql


def test_create_view_on_attached_postgres_catalog_does_not_drop_table(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DuckDBEngineAdapter, patch_get_data_objects=False)
    mocker.patch.object(adapter, "get_current_catalog", return_value="dm")
    mocker.patch.object(adapter, "_get_catalog_type", return_value="postgres")
    mocker.patch.object(
        adapter,
        "fetchdf",
        return_value=pd.DataFrame([{"name": "scm_contract", "schema": "dwd__dev", "type": "view"}]),
    )

    adapter.create_view("dm.dwd__dev.scm_contract", parse_one("SELECT 1 AS a"), replace=True)

    sql_calls = to_sql_calls(adapter)
    assert not any("DROP TABLE" in call for call in sql_calls)
    assert any(
        'CREATE OR REPLACE VIEW "dm"."dwd__dev"."scm_contract"' in call for call in sql_calls
    )


def test_drop_data_object_on_attached_postgres_view_uses_drop_view(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(DuckDBEngineAdapter, patch_get_data_objects=False)
    mocker.patch.object(adapter, "get_current_catalog", return_value="dm")
    mocker.patch.object(adapter, "_get_catalog_type", return_value="postgres")
    mocker.patch.object(
        adapter,
        "fetchdf",
        return_value=pd.DataFrame(
            [{"name": "corrected_tdata", "schema": "sqlmesh__telemetry", "type": "view"}]
        ),
    )

    data_object = adapter.get_data_object("dm.sqlmesh__telemetry.corrected_tdata")
    assert data_object is not None
    adapter.drop_data_object(data_object)

    sql_calls = to_sql_calls(adapter)
    assert sql_calls == ['DROP VIEW IF EXISTS "dm"."sqlmesh__telemetry"."corrected_tdata"']
