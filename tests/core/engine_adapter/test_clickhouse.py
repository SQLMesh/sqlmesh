import pytest
from sqlmesh.core.engine_adapter import ClickhouseEngineAdapter
from sqlmesh.core.model.definition import load_sql_based_model
from sqlmesh.core.model.kind import ModelKindName
from sqlmesh.core.engine_adapter.shared import EngineRunMode, DataObject
from tests.core.engine_adapter import to_sql_calls
from sqlmesh.core.dialect import make_drop_exp, parse
from sqlglot import exp, parse_one
import typing as t
from datetime import datetime
from pytest_mock.plugin import MockerFixture
from sqlmesh.core import dialect as d
from sqlglot.optimizer.qualify_columns import quote_identifiers
from sqlmesh.utils.errors import SQLMeshError

pytestmark = [pytest.mark.clickhouse, pytest.mark.engine]

_HAS_REPLICATED_DATABASE_PROPERTY = ClickhouseEngineAdapter.__dict__["_has_replicated_database"]


@pytest.fixture(autouse=True)
def no_replicated_database_by_default(mocker) -> None:
    """Default every adapter in this module to a server with no `Replicated` database.

    That is the world these tests describe, and in it `ON CLUSTER` behaviour is exactly
    what it was before the Replicated-aware policy existed. Seeding the probe keeps the
    introspection query out of the asserted SQL and makes the assumption explicit.
    `test_on_cluster_*` re-patches this to cover the other side.
    """
    mocker.patch.object(ClickhouseEngineAdapter, "_has_replicated_database", False)


@pytest.fixture
def adapter(make_mocked_engine_adapter, mocker) -> ClickhouseEngineAdapter:
    mocker.patch.object(
        ClickhouseEngineAdapter,
        "engine_run_mode",
        new_callable=mocker.PropertyMock(return_value=EngineRunMode.STANDALONE),
    )

    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    return adapter


def test_create_schema(adapter: ClickhouseEngineAdapter, mocker):
    mocker.patch.object(
        ClickhouseEngineAdapter,
        "cluster",
        new_callable=mocker.PropertyMock(return_value="default"),
    )

    # ON CLUSTER not added because engine_run_mode.is_cluster=False
    adapter.create_schema("foo")

    mocker.patch.object(
        ClickhouseEngineAdapter,
        "engine_run_mode",
        new_callable=mocker.PropertyMock(return_value=EngineRunMode.CLUSTER),
    )
    adapter.create_schema("foo")

    assert to_sql_calls(adapter) == [
        'CREATE DATABASE IF NOT EXISTS "foo"',
        'CREATE DATABASE IF NOT EXISTS "foo" ON CLUSTER "default"',
    ]


def test_drop_schema(adapter: ClickhouseEngineAdapter, mocker):
    mocker.patch.object(
        ClickhouseEngineAdapter,
        "cluster",
        new_callable=mocker.PropertyMock(return_value="default"),
    )

    # ON CLUSTER not added because engine_run_mode.is_cluster=False
    adapter.drop_schema("foo")

    mocker.patch.object(
        ClickhouseEngineAdapter,
        "engine_run_mode",
        new_callable=mocker.PropertyMock(return_value=EngineRunMode.CLUSTER),
    )
    adapter.drop_schema("foo")

    assert to_sql_calls(adapter) == [
        'DROP DATABASE IF EXISTS "foo"',
        'DROP DATABASE IF EXISTS "foo" ON CLUSTER "default"',
    ]


def test_create_table(adapter: ClickhouseEngineAdapter, mocker):
    mocker.patch.object(
        ClickhouseEngineAdapter,
        "cluster",
        new_callable=mocker.PropertyMock(return_value="default"),
    )

    # ON CLUSTER not added because engine_run_mode.is_cluster=False
    adapter.create_table("foo", {"a": exp.DataType.build("Int8", dialect=adapter.dialect)})
    # adapter.create_table_like("target", "source")

    mocker.patch.object(
        ClickhouseEngineAdapter,
        "engine_run_mode",
        new_callable=mocker.PropertyMock(return_value=EngineRunMode.CLUSTER),
    )
    adapter.create_table("foo", {"a": exp.DataType.build("Int8", dialect=adapter.dialect)})
    # adapter.create_table_like("target", "source")

    assert to_sql_calls(adapter) == [
        'CREATE TABLE IF NOT EXISTS "foo" ("a" Int8) ENGINE=MergeTree ORDER BY ()',
        # "CREATE TABLE IF NOT EXISTS target AS source",
        'CREATE TABLE IF NOT EXISTS "foo" ON CLUSTER "default" ("a" Int8) ENGINE=MergeTree ORDER BY ()',
        # "CREATE TABLE IF NOT EXISTS target AS source",
    ]


def test_rename_table(adapter: ClickhouseEngineAdapter, mocker):
    mocker.patch.object(
        ClickhouseEngineAdapter,
        "cluster",
        new_callable=mocker.PropertyMock(return_value="default"),
    )

    # ON CLUSTER not added because engine_run_mode.is_cluster=False
    adapter.rename_table(exp.to_table("foo"), exp.to_table("bar"))

    mocker.patch.object(
        ClickhouseEngineAdapter,
        "engine_run_mode",
        new_callable=mocker.PropertyMock(return_value=EngineRunMode.CLUSTER),
    )
    adapter.rename_table(exp.to_table("foo"), exp.to_table("bar"))

    assert to_sql_calls(adapter) == [
        'RENAME TABLE "foo" TO "bar"',
        'RENAME TABLE "foo" TO "bar" ON CLUSTER "default" ',
    ]


def test_delete_from(adapter: ClickhouseEngineAdapter, mocker):
    mocker.patch.object(
        ClickhouseEngineAdapter,
        "cluster",
        new_callable=mocker.PropertyMock(return_value="default"),
    )

    # ON CLUSTER not added because engine_run_mode.is_cluster=False
    adapter.delete_from(exp.to_table("foo"), "a = 1")

    mocker.patch.object(
        ClickhouseEngineAdapter,
        "engine_run_mode",
        new_callable=mocker.PropertyMock(return_value=EngineRunMode.CLUSTER),
    )
    adapter.delete_from(exp.to_table("foo"), "a = 1")

    assert to_sql_calls(adapter) == [
        'DELETE FROM "foo" WHERE "a" = 1',
        'DELETE FROM "foo" ON CLUSTER "default" WHERE "a" = 1',
    ]


def test_alter_table(
    adapter: ClickhouseEngineAdapter,
    mocker,
):
    adapter.SCHEMA_DIFFER_KWARGS = {}
    current_table_name = "test_table"
    current_table = {"a": "Int8", "b": "String", "c": "Int8"}
    target_table_name = "target_table"
    target_table = {
        "a": "Int8",
        "b": "String",
        "f": "String",
    }

    def table_columns(table_name: str) -> t.Dict[str, exp.DataType]:
        if table_name == current_table_name:
            return {
                k: exp.DataType.build(v, dialect=adapter.dialect) for k, v in current_table.items()
            }
        return {k: exp.DataType.build(v, dialect=adapter.dialect) for k, v in target_table.items()}

    adapter.columns = table_columns  # type: ignore

    # ON CLUSTER not added because engine_run_mode.is_cluster=False
    adapter.alter_table(adapter.get_alter_operations(current_table_name, target_table_name))

    mocker.patch.object(
        ClickhouseEngineAdapter,
        "cluster",
        new_callable=mocker.PropertyMock(return_value="default"),
    )
    mocker.patch.object(
        ClickhouseEngineAdapter,
        "engine_run_mode",
        new_callable=mocker.PropertyMock(return_value=EngineRunMode.CLUSTER),
    )

    adapter.alter_table(adapter.get_alter_operations(current_table_name, target_table_name))

    assert to_sql_calls(adapter) == [
        'ALTER TABLE "test_table" DROP COLUMN "c"',
        'ALTER TABLE "test_table" ADD COLUMN "f" String',
        'ALTER TABLE "test_table" ON CLUSTER "default" DROP COLUMN "c"',
        'ALTER TABLE "test_table" ON CLUSTER "default" ADD COLUMN "f" String',
    ]


def test_nullable_datatypes_in_model_kind(adapter: ClickhouseEngineAdapter):
    model = load_sql_based_model(
        parse(
            """
        MODEL (
            name foo,
            kind SCD_TYPE_2_BY_TIME(unique_key id, time_data_type Nullable(DateTime64)),
        );

        select 1;
    """,
            default_dialect="clickhouse",
        )
    )

    assert model.kind.name == ModelKindName.SCD_TYPE_2_BY_TIME
    assert model.kind.time_data_type.sql(dialect="clickhouse") == "Nullable(DateTime64)"


def test_nullable_datatypes_in_model_columns(adapter: ClickhouseEngineAdapter):
    model = load_sql_based_model(
        parse(
            """
        MODEL (
            name foo,
            columns (
                id Int64,
                data Nullable(JSON),
                ts DateTime64,
                other Tuple(UInt16, String)
            )
        );

        select 1, 2, 3, 4;
    """,
            default_dialect="clickhouse",
        )
    )

    rendered_columns_to_types = {
        k: v.sql(dialect="clickhouse") for k, v in model.columns_to_types_or_raise.items()
    }

    assert rendered_columns_to_types["id"] == "Int64"
    assert rendered_columns_to_types["data"] == "Nullable(JSON)"
    assert rendered_columns_to_types["ts"] == "DateTime64"
    assert rendered_columns_to_types["other"] == "Tuple(UInt16, String)"


def test_model_properties(adapter: ClickhouseEngineAdapter):
    def build_properties_sql(storage_format="", order_by="", primary_key="", properties=""):
        model = load_sql_based_model(
            parse(
                f"""
        MODEL (
            name foo,
            dialect clickhouse,
            {storage_format}
            physical_properties (
              {order_by}
              {primary_key}
              {properties}
            ),
        );

        select
            *
        from bar;
    """,
                default_dialect="clickhouse",
            )
        )

        return adapter._build_table_properties_exp(
            storage_format=model.storage_format, table_properties=model.physical_properties
        ).sql("clickhouse")

    # no order by or primary key because table engine is not part of "MergeTree" engine family
    assert (
        build_properties_sql(
            storage_format="storage_format Log,",
            order_by="ORDER_BY = a,",
            primary_key="PRIMARY_KEY = a,",
        )
        == "ENGINE=Log"
    )

    assert (
        build_properties_sql(
            storage_format="storage_format ReplicatedMergeTree('/clickhouse/tables/{shard}/table_name', '{replica}', ver),",
            order_by="ORDER_BY = a,",
            primary_key="PRIMARY_KEY = a,",
        )
        == "ENGINE=ReplicatedMergeTree('/clickhouse/tables/{shard}/table_name', '{replica}', ver) ORDER BY (a) PRIMARY KEY (a)"
    )

    assert (
        build_properties_sql(order_by="ORDER_BY = a,", primary_key="PRIMARY_KEY = a,")
        == "ENGINE=MergeTree ORDER BY (a) PRIMARY KEY (a)"
    )

    assert (
        build_properties_sql(order_by='ORDER_BY = "a",', primary_key='PRIMARY_KEY = "a",')
        == 'ENGINE=MergeTree ORDER BY ("a") PRIMARY KEY ("a")'
    )

    assert (
        build_properties_sql(order_by="ORDER_BY = (a),", primary_key="PRIMARY_KEY = (a)")
        == "ENGINE=MergeTree ORDER BY (a) PRIMARY KEY (a)"
    )

    # A parenthesized single-column PRIMARY_KEY must be unwrapped regardless of the
    # ORDER_BY shape. Previously the PRIMARY_KEY branch checked ORDER_BY's expression,
    # so pairing PRIMARY_KEY = (a) with a non-parenthesized ORDER_BY emitted the
    # malformed "PRIMARY KEY ((a))".
    assert (
        build_properties_sql(order_by="ORDER_BY = a,", primary_key="PRIMARY_KEY = (a)")
        == "ENGINE=MergeTree ORDER BY (a) PRIMARY KEY (a)"
    )

    assert (
        build_properties_sql(order_by="ORDER_BY = (a, b),", primary_key="PRIMARY_KEY = (a)")
        == "ENGINE=MergeTree ORDER BY (a, b) PRIMARY KEY (a)"
    )

    assert (
        build_properties_sql(primary_key="PRIMARY_KEY = (a)")
        == "ENGINE=MergeTree ORDER BY () PRIMARY KEY (a)"
    )

    assert build_properties_sql(order_by="ORDER_BY = a + 1,") == "ENGINE=MergeTree ORDER BY (a + 1)"

    assert (
        build_properties_sql(order_by="ORDER_BY = (a + 1),") == "ENGINE=MergeTree ORDER BY (a + 1)"
    )

    assert (
        build_properties_sql(order_by="ORDER_BY = (a, b + 1),", primary_key="PRIMARY_KEY = (a, b)")
        == "ENGINE=MergeTree ORDER BY (a, b + 1) PRIMARY KEY (a, b)"
    )

    # Multiple physical_properties must be combined into a single comma-separated
    # SETTINGS clause. ClickHouse rejects repeated SETTINGS keywords with a syntax
    # error (see https://github.com/SQLMesh/sqlmesh/issues/5803).
    assert (
        build_properties_sql(
            order_by="ORDER_BY = (a, b + 1),",
            primary_key="PRIMARY_KEY = (a, b),",
            properties="PROP1 = 1, PROP2 = '2'",
        )
        == "ENGINE=MergeTree ORDER BY (a, b + 1) PRIMARY KEY (a, b) SETTINGS prop1 = 1, prop2 = '2'"
    )

    # Regression test for #5803: three or more SETTINGS entries also combine.
    assert (
        build_properties_sql(
            order_by="ORDER_BY = (orders_id),",
            properties=(
                "min_age_to_force_merge_seconds = 3600, "
                "min_age_to_force_merge_on_partition_only = 1, "
                "index_granularity = 8192"
            ),
        )
        == "ENGINE=MergeTree ORDER BY (orders_id) "
        "SETTINGS min_age_to_force_merge_seconds = 3600, "
        "min_age_to_force_merge_on_partition_only = 1, "
        "index_granularity = 8192"
    )

    assert (
        build_properties_sql(
            order_by="ORDER_BY = 'timestamp with fill to dateTrunc(\\'DAY\\', toDateTime64(\\'2024-07-11\\', 3)) step toIntervalDay(1) interpolate(price as price)',"
        )
        == "ENGINE=MergeTree ORDER BY (timestamp WITH FILL TO dateTrunc('DAY', toDateTime64('2024-07-11', 3)) STEP toIntervalDay(1) INTERPOLATE (price AS price))"
    )

    assert (
        build_properties_sql(
            order_by="ORDER_BY = (\"a\", 'timestamp with fill to dateTrunc(\\'DAY\\', toDateTime64(\\'2024-07-11\\', 3)) step toIntervalDay(1) interpolate(price as price)'),"
        )
        == "ENGINE=MergeTree ORDER BY (\"a\", timestamp WITH FILL TO dateTrunc('DAY', toDateTime64('2024-07-11', 3)) STEP toIntervalDay(1) INTERPOLATE (price AS price))"
    )

    assert (
        build_properties_sql(properties="TTL = time + INTERVAL 1 WEEK")
        == "ENGINE=MergeTree ORDER BY () TTL time + INTERVAL '1' WEEK"
    )


def test_view_properties_combine_settings(adapter: ClickhouseEngineAdapter):
    # View properties hit the same SettingsProperty code path as table
    # properties (#5803): multiple entries must collapse into one SETTINGS
    # clause rather than emit repeated SETTINGS keywords.
    view_properties_exp = adapter._build_view_properties_exp(
        view_properties={
            "prop1": exp.Literal.number(1),
            "prop2": exp.Literal.string("2"),
        }
    )
    assert view_properties_exp is not None
    assert view_properties_exp.sql("clickhouse") == "SETTINGS prop1 = 1, prop2 = '2'"


def test_create_view_settings_go_after_query(adapter: ClickhouseEngineAdapter):
    # ClickHouse has no SETTINGS clause in the CREATE VIEW header, so view
    # properties must become query-level settings (#6392).
    adapter.create_view(
        "db.v",
        parse_one("SELECT 1 AS a"),
        view_properties={
            "join_use_nulls": exp.Literal.number(1),
            "max_threads": exp.Literal.number(2),
        },
    )
    adapter.create_view(
        "db.u",
        parse_one("SELECT 1 AS a UNION ALL SELECT 2 AS a"),
        view_properties={"max_threads": exp.Literal.number(1)},
    )

    assert to_sql_calls(adapter) == [
        'CREATE OR REPLACE VIEW "db"."v" AS SELECT 1 AS "a" '
        "SETTINGS join_use_nulls = 1, max_threads = 2",
        'CREATE OR REPLACE VIEW "db"."u" AS SELECT 1 AS "a" UNION ALL SELECT 2 AS "a" '
        "SETTINGS max_threads = 1",
    ]


def test_create_view_settings_keep_query_settings(adapter: ClickhouseEngineAdapter):
    query = parse_one("SELECT 1 AS a SETTINGS max_threads = 4", dialect="clickhouse")
    adapter.create_view(
        "db.v",
        query,
        view_properties={
            "MAX_THREADS": exp.Literal.number(1),
            "join_use_nulls": exp.Literal.number(1),
        },
    )

    # A setting the query already has wins over the model property.
    assert to_sql_calls(adapter) == [
        'CREATE OR REPLACE VIEW "db"."v" AS SELECT 1 AS "a" '
        'SETTINGS "max_threads" = 4, join_use_nulls = 1'
    ]
    # The caller's query is not modified.
    assert query.sql("clickhouse") == "SELECT 1 AS a SETTINGS max_threads = 4"


def test_create_view_settings_keep_union_query_settings(adapter: ClickhouseEngineAdapter):
    # The parser puts a union's trailing SETTINGS on its last SELECT; the view
    # properties must join that clause rather than add a second one.
    query = parse_one(
        "SELECT 1 AS a UNION ALL SELECT 2 AS a SETTINGS max_threads = 4", dialect="clickhouse"
    )
    adapter.create_view(
        "db.v",
        query,
        view_properties={
            "max_threads": exp.Literal.number(1),
            "join_use_nulls": exp.Literal.number(1),
        },
    )

    assert to_sql_calls(adapter) == [
        'CREATE OR REPLACE VIEW "db"."v" AS SELECT 1 AS "a" UNION ALL SELECT 2 AS "a" '
        'SETTINGS "max_threads" = 4, join_use_nulls = 1'
    ]
    assert query.sql("clickhouse") == (
        "SELECT 1 AS a UNION ALL SELECT 2 AS a SETTINGS max_threads = 4"
    )


def test_partitioned_by_expr(make_mocked_engine_adapter: t.Callable):
    # user doesn't specify, unknown time column type
    model = load_sql_based_model(
        parse(
            """
        MODEL (
            name foo,
            dialect clickhouse,
            kind INCREMENTAL_BY_TIME_RANGE(
              time_column ds
            )
        );

        select
            *
        from bar;
        """,
            default_dialect="clickhouse",
        )
    )

    assert (
        model.partitioned_by[0].sql("clickhouse")
        == """dateTrunc('WEEK', CAST("ds" AS DateTime64(9, 'UTC')))"""
    )

    # user specifies without time column, unknown time column type
    model = load_sql_based_model(
        parse(
            """
        MODEL (
            name foo,
            dialect clickhouse,
            kind INCREMENTAL_BY_TIME_RANGE(
              time_column ds
            ),
            partitioned_by x
        );

        select
            *
        from bar;
        """,
            default_dialect="clickhouse",
        )
    )

    assert [p.sql("clickhouse") for p in model.partitioned_by] == [
        """dateTrunc('WEEK', CAST("ds" AS DateTime64(9, 'UTC')))""",
        '"x"',
    ]

    # user doesn't specify, conformable date/datetime time column type
    model = load_sql_based_model(
        parse(
            """
        MODEL (
            name foo,
            dialect clickhouse,
            kind INCREMENTAL_BY_TIME_RANGE(
              time_column ds
            )
        );

        select
            ds::DATE as ds
        from bar;
        """,
            default_dialect="clickhouse",
        )
    )

    assert model.partitioned_by[0].sql("clickhouse") == """dateTrunc('WEEK', "ds")"""

    # user doesn't specify, non-conformable time column type
    model = load_sql_based_model(
        parse(
            """
        MODEL (
            name foo,
            dialect clickhouse,
            kind INCREMENTAL_BY_TIME_RANGE(
              time_column ds
            )
        );

        select
            ds::String as ds
        from bar;
        """,
            default_dialect="clickhouse",
        )
    )

    assert (
        model.partitioned_by[0].sql("clickhouse")
        == """CAST(dateTrunc('WEEK', CAST("ds" AS DateTime64(9, 'UTC'))) AS String)"""
    )

    # user specifies partitioned_by with time column
    model = load_sql_based_model(
        parse(
            """
        MODEL (
            name foo,
            dialect clickhouse,
            kind INCREMENTAL_BY_TIME_RANGE(
              time_column ds
            ),
            partitioned_by toStartOfWeek(ds)
        );

        select
            *
        from bar;
        """,
            default_dialect="clickhouse",
        )
    )

    assert model.partitioned_by == [exp.func("toStartOfWeek", '"ds"')]


def test_nullable_partition_cols(make_mocked_engine_adapter: t.Callable, mocker):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    columns_to_types = {
        "cola": exp.DataType.build("INT"),
        "colb": exp.DataType.build("TEXT"),
    }

    adapter.create_table(
        "test_table",
        columns_to_types,
    )

    adapter.create_table(
        "test_table",
        columns_to_types,
        partitioned_by=[exp.to_column("colb")],
    )

    assert to_sql_calls(adapter) == [
        'CREATE TABLE IF NOT EXISTS "test_table" ("cola" Nullable(Int32), "colb" Nullable(String)) ENGINE=MergeTree ORDER BY ()',
        'CREATE TABLE IF NOT EXISTS "test_table" ("cola" Nullable(Int32), "colb" String) ENGINE=MergeTree ORDER BY () PARTITION BY ("colb")',
    ]


def test_create_table_properties(make_mocked_engine_adapter: t.Callable, mocker):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    mocker.patch(
        "sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone",
        return_value="1",
    )

    columns_to_types = {
        "cola": exp.DataType.build("INT", dialect="clickhouse"),
        "colb": exp.DataType.build("TEXT", dialect="clickhouse"),
        "colc": exp.DataType.build("TEXT", dialect="clickhouse"),
    }
    adapter.create_table(
        "test_table",
        columns_to_types,
        partitioned_by=[exp.to_column("colb")],
        storage_format="ReplicatedMergeTree",
        table_properties={
            "ORDER_BY": [exp.to_column("cola"), exp.to_column("colb")],
            "PRIMARY_KEY": [exp.to_column("cola"), exp.to_column("colb")],
        },
    )

    assert to_sql_calls(adapter) == [
        'CREATE TABLE IF NOT EXISTS "test_table" ("cola" Int32, "colb" String, "colc" String) ENGINE=ReplicatedMergeTree ORDER BY ("cola", "colb") PRIMARY KEY ("cola", "colb") PARTITION BY ("colb")',
    ]


def test_nulls_after_join(make_mocked_engine_adapter: t.Callable, mocker: MockerFixture):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    query = exp.select("col1").from_("table")

    assert (
        adapter.ensure_nulls_for_unmatched_after_join(query.copy()).sql(adapter.dialect)
        == "SELECT col1 FROM table SETTINGS join_use_nulls = 1"
    )

    # User already set the setting, so we should not override it
    query_with_setting = query.copy()
    query_with_setting.set(
        "settings",
        [
            exp.EQ(
                this=exp.var("join_use_nulls"),
                expression=exp.Literal(this="0", is_string=False),
            )
        ],
    )

    assert (
        adapter.use_server_nulls_for_unmatched_after_join(query_with_setting) == query_with_setting
    )

    # Server default of 0 != method default of 1, so we inject 0
    mocker.patch(
        "sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone",
        return_value="0",
    )

    assert (
        adapter.use_server_nulls_for_unmatched_after_join(query).sql(adapter.dialect)
        == "SELECT col1 FROM table SETTINGS join_use_nulls = 0"
    )


def test_scd_type_2_by_time(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    table_name = "target"
    temp_table_mock.side_effect = [
        make_temp_table_name(table_name, "efgh"),
        make_temp_table_name(table_name, "abcd"),
    ]

    mocker.patch.object(
        adapter,
        "get_data_objects",
        return_value=[DataObject(schema="", name=table_name, type="table")],
    )

    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.return_value = None

    # The SCD query we build must specify the setting join_use_nulls = 1. We need to ensure that our
    # setting on the outer query doesn't override the value the user expects.
    #
    # This test's user query does not contain a setting "join_use_nulls", so we determine whether or not
    # to inject it based on the current server value. The mocked server value is 1, so we should not
    # inject.
    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.return_value = "1"

    adapter.scd_type_2_by_time(
        target_table="target",
        source_table=t.cast(
            exp.Select, parse_one("SELECT id, name, price, test_UPDATED_at FROM source")
        ),
        unique_key=[
            parse_one("""COALESCE("id", '') || '|' || COALESCE("name", '')"""),
            parse_one("""COALESCE("name", '')"""),
        ],
        valid_from_col=exp.column("test_valid_from", quoted=True),
        valid_to_col=exp.column("test_valid_to", quoted=True),
        updated_at_col=exp.column("test_UPDATED_at", quoted=True),
        target_columns_to_types={
            "id": exp.DataType.build("INT"),
            "name": exp.DataType.build("VARCHAR"),
            "price": exp.DataType.build("DOUBLE"),
            "test_UPDATED_at": exp.DataType.build("TIMESTAMP"),
            "test_valid_from": exp.DataType.build("TIMESTAMP"),
            "test_valid_to": exp.DataType.build("TIMESTAMP"),
        },
        execution_time=datetime(2020, 1, 1, 0, 0, 0),
    )

    assert to_sql_calls(adapter)[3] == parse_one(
        """
INSERT INTO "__temp_target_abcd" ("id", "name", "price", "test_UPDATED_at", "test_valid_from", "test_valid_to")
WITH "source" AS (
  SELECT DISTINCT ON (COALESCE("id", '') || '|' || COALESCE("name", ''), COALESCE("name", ''))
    TRUE AS "_exists",
    "id",
    "name",
    "price",
    CAST("test_UPDATED_at" AS Nullable(DateTime)) AS "test_UPDATED_at"
  FROM (
    SELECT
      "id",
      "name",
      "price",
      "test_UPDATED_at"
    FROM "source"
  ) AS "raw_source"
), "static" AS (
  SELECT
    "id",
    "name",
    "price",
    "test_UPDATED_at",
    "test_valid_from",
    "test_valid_to",
    TRUE AS "_exists"
  FROM "__temp_target_efgh"
  WHERE
    NOT "test_valid_to" IS NULL
), "latest" AS (
  SELECT
    "id",
    "name",
    "price",
    "test_UPDATED_at",
    "test_valid_from",
    "test_valid_to",
    TRUE AS "_exists"
  FROM "__temp_target_efgh"
  WHERE
    "test_valid_to" IS NULL
), "deleted" AS (
  SELECT
    "static"."id",
    "static"."name",
    "static"."price",
    "static"."test_UPDATED_at",
    "static"."test_valid_from",
    "static"."test_valid_to"
  FROM "static"
  LEFT JOIN "latest"
    ON (
      COALESCE("static"."id", '') || '|' || COALESCE("static"."name", '')
    ) = (
      COALESCE("latest"."id", '') || '|' || COALESCE("latest"."name", '')
    )
    AND COALESCE("static"."name", '') = COALESCE("latest"."name", '')
  WHERE
    "latest"."test_valid_to" IS NULL
), "latest_deleted" AS (
  SELECT
    TRUE AS "_exists",
    COALESCE("id", '') || '|' || COALESCE("name", '') AS "_key0",
    COALESCE("name", '') AS "_key1",
    MAX("test_valid_to") AS "test_valid_to"
  FROM "deleted"
  GROUP BY
    COALESCE("id", '') || '|' || COALESCE("name", ''),
    COALESCE("name", '')
), "joined" AS (
  SELECT
    "source"."_exists" AS "_exists",
    "latest"."_exists" AS "t__exists",
    "latest"."id" AS "t_id",
    "latest"."name" AS "t_name",
    "latest"."price" AS "t_price",
    "latest"."test_UPDATED_at" AS "t_test_UPDATED_at",
    "latest"."test_valid_from" AS "t_test_valid_from",
    "latest"."test_valid_to" AS "t_test_valid_to",
    "source"."id" AS "id",
    "source"."name" AS "name",
    "source"."price" AS "price",
    "source"."test_UPDATED_at" AS "test_UPDATED_at"
  FROM "latest"
  LEFT JOIN "source"
    ON (
      COALESCE("latest"."id", '') || '|' || COALESCE("latest"."name", '')
    ) = (
      COALESCE("source"."id", '') || '|' || COALESCE("source"."name", '')
    )
    AND COALESCE("latest"."name", '') = COALESCE("source"."name", '')
  UNION ALL
  SELECT
    "source"."_exists" AS "_exists",
    "latest"."_exists" AS "t__exists",
    "latest"."id" AS "t_id",
    "latest"."name" AS "t_name",
    "latest"."price" AS "t_price",
    "latest"."test_UPDATED_at" AS "t_test_UPDATED_at",
    "latest"."test_valid_from" AS "t_test_valid_from",
    "latest"."test_valid_to" AS "t_test_valid_to",
    "source"."id" AS "id",
    "source"."name" AS "name",
    "source"."price" AS "price",
    "source"."test_UPDATED_at" AS "test_UPDATED_at"
  FROM "latest"
  RIGHT JOIN "source"
    ON (
      COALESCE("latest"."id", '') || '|' || COALESCE("latest"."name", '')
    ) = (
      COALESCE("source"."id", '') || '|' || COALESCE("source"."name", '')
    )
    AND COALESCE("latest"."name", '') = COALESCE("source"."name", '')
  WHERE
    "latest"."_exists" IS NULL
), "updated_rows" AS (
  SELECT
    CASE
      WHEN NOT "joined"."t__exists" IS NULL
      THEN "joined"."t_id"
      ELSE "joined"."id"
    END AS "id",
    CASE
      WHEN NOT "joined"."t__exists" IS NULL
      THEN "joined"."t_name"
      ELSE "joined"."name"
    END AS "name",
    CASE
      WHEN NOT "joined"."t__exists" IS NULL
      THEN "joined"."t_price"
      ELSE "joined"."price"
    END AS "price",
    CASE
      WHEN NOT "joined"."t__exists" IS NULL
      THEN "joined"."t_test_UPDATED_at"
      ELSE "joined"."test_UPDATED_at"
    END AS "test_UPDATED_at",
    CASE
      WHEN "t_test_valid_from" IS NULL AND NOT "latest_deleted"."_exists" IS NULL
      THEN CASE
        WHEN "latest_deleted"."test_valid_to" > "test_UPDATED_at"
        THEN "latest_deleted"."test_valid_to"
        ELSE "test_UPDATED_at"
      END
      WHEN "t_test_valid_from" IS NULL
      THEN CAST('1970-01-01 00:00:00' AS Nullable(DateTime64(6)))
      ELSE "t_test_valid_from"
    END AS "test_valid_from",
    CASE
      WHEN "joined"."test_UPDATED_at" > "joined"."t_test_UPDATED_at"
      THEN "joined"."test_UPDATED_at"
      WHEN "joined"."_exists" IS NULL
      THEN CAST('2020-01-01 00:00:00' AS Nullable(DateTime64(6)))
      ELSE "t_test_valid_to"
    END AS "test_valid_to"
  FROM "joined"
  LEFT JOIN "latest_deleted"
    ON (
      COALESCE("joined"."id", '') || '|' || COALESCE("joined"."name", '')
    ) = "latest_deleted"."_key0"
    AND COALESCE("joined"."name", '') = "latest_deleted"."_key1"
), "inserted_rows" AS (
  SELECT
    "id",
    "name",
    "price",
    "test_UPDATED_at",
    "test_UPDATED_at" AS "test_valid_from",
    CAST(NULL AS Nullable(DateTime64(6))) AS "test_valid_to"
  FROM "joined"
  WHERE
    "joined"."test_UPDATED_at" > "joined"."t_test_UPDATED_at"
)
SELECT "id", "name", "price", "test_UPDATED_at", "test_valid_from", "test_valid_to" FROM "static"
UNION ALL SELECT "id", "name", "price", "test_UPDATED_at", "test_valid_from", "test_valid_to" FROM "updated_rows"
UNION ALL SELECT "id", "name", "price", "test_UPDATED_at", "test_valid_from", "test_valid_to" FROM "inserted_rows"
SETTINGS join_use_nulls = 1
    """,
        dialect=adapter.dialect,
    ).sql(adapter.dialect)


def test_scd_type_2_by_column(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    table_name = "target"
    temp_table_mock.side_effect = [
        make_temp_table_name(table_name, "efgh"),
        make_temp_table_name(table_name, "abcd"),
    ]

    mocker.patch.object(
        adapter,
        "get_data_objects",
        return_value=[DataObject(schema="", name=table_name, type="table")],
    )

    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.return_value = None

    # The SCD query we build must specify the setting join_use_nulls = 1. We need to ensure that our
    # setting on the outer query doesn't override the value the user expects.
    #
    # This test's user query does not contain a setting "join_use_nulls", so we determine whether or not
    # to inject it based on the current server value. The mocked server value is 0, so we should inject.
    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.return_value = "0"

    adapter.scd_type_2_by_column(
        target_table="target",
        source_table=t.cast(exp.Select, parse_one("SELECT id, name, price FROM source")),
        unique_key=[exp.column("id")],
        valid_from_col=exp.column("test_VALID_from", quoted=True),
        valid_to_col=exp.column("test_valid_to", quoted=True),
        check_columns=[exp.column("name"), exp.column("price")],
        target_columns_to_types={
            "id": exp.DataType.build("INT"),
            "name": exp.DataType.build("VARCHAR"),
            "price": exp.DataType.build("DOUBLE"),
            "test_VALID_from": exp.DataType.build("TIMESTAMP"),
            "test_valid_to": exp.DataType.build("TIMESTAMP"),
        },
        execution_time=datetime(2020, 1, 1, 0, 0, 0),
    )

    assert to_sql_calls(adapter)[3] == parse_one(
        """
INSERT INTO "__temp_target_abcd" ("id", "name", "price", "test_VALID_from", "test_valid_to")
WITH "source" AS (
  SELECT DISTINCT ON ("id")
    TRUE AS "_exists",
    "id",
    "name",
    "price"
  FROM (
    SELECT
      "id",
      "name",
      "price"
    FROM "source"
    SETTINGS join_use_nulls = 0
  ) AS "raw_source"
), "static" AS (
  SELECT
    "id",
    "name",
    "price",
    "test_VALID_from",
    "test_valid_to",
    TRUE AS "_exists"
  FROM "__temp_target_efgh"
  WHERE
    NOT "test_valid_to" IS NULL
), "latest" AS (
  SELECT
    "id",
    "name",
    "price",
    "test_VALID_from",
    "test_valid_to",
    TRUE AS "_exists"
  FROM "__temp_target_efgh"
  WHERE
    "test_valid_to" IS NULL
), "deleted" AS (
  SELECT
    "static"."id",
    "static"."name",
    "static"."price",
    "static"."test_VALID_from",
    "static"."test_valid_to"
  FROM "static"
  LEFT JOIN "latest"
    ON "static"."id" = "latest"."id"
  WHERE
    "latest"."test_valid_to" IS NULL
), "latest_deleted" AS (
  SELECT
    TRUE AS "_exists",
    "id" AS "_key0",
    MAX("test_valid_to") AS "test_valid_to"
  FROM "deleted"
  GROUP BY
    "id"
), "joined" AS (
  SELECT
    "source"."_exists" AS "_exists",
    "latest"."_exists" AS "t__exists",
    "latest"."id" AS "t_id",
    "latest"."name" AS "t_name",
    "latest"."price" AS "t_price",
    "latest"."test_VALID_from" AS "t_test_VALID_from",
    "latest"."test_valid_to" AS "t_test_valid_to",
    "source"."id" AS "id",
    "source"."name" AS "name",
    "source"."price" AS "price"
  FROM "latest"
  LEFT JOIN "source"
    ON "latest"."id" = "source"."id"
  UNION ALL
  SELECT
    "source"."_exists" AS "_exists",
    "latest"."_exists" AS "t__exists",
    "latest"."id" AS "t_id",
    "latest"."name" AS "t_name",
    "latest"."price" AS "t_price",
    "latest"."test_VALID_from" AS "t_test_VALID_from",
    "latest"."test_valid_to" AS "t_test_valid_to",
    "source"."id" AS "id",
    "source"."name" AS "name",
    "source"."price" AS "price"
  FROM "latest"
  RIGHT JOIN "source"
    ON "latest"."id" = "source"."id"
  WHERE
    "latest"."_exists" IS NULL
), "updated_rows" AS (
  SELECT
    CASE
      WHEN NOT "joined"."t__exists" IS NULL
      THEN "joined"."t_id"
      ELSE "joined"."id"
    END AS "id",
    CASE
      WHEN NOT "joined"."t__exists" IS NULL
      THEN "joined"."t_name"
      ELSE "joined"."name"
    END AS "name",
    CASE
      WHEN NOT "joined"."t__exists" IS NULL
      THEN "joined"."t_price"
      ELSE "joined"."price"
    END AS "price",
    COALESCE("t_test_VALID_from", CAST('2020-01-01 00:00:00' AS Nullable(DateTime64(6)))) AS "test_VALID_from",
    CASE
      WHEN "joined"."_exists" IS NULL
      OR (
        (
          NOT "joined"."t_id" IS NULL AND NOT "joined"."id" IS NULL
        )
        AND (
          "joined"."name" <> "joined"."t_name"
          OR (
            "joined"."t_name" IS NULL AND NOT "joined"."name" IS NULL
          )
          OR (
            NOT "joined"."t_name" IS NULL AND "joined"."name" IS NULL
          )
          OR "joined"."price" <> "joined"."t_price"
          OR (
            "joined"."t_price" IS NULL AND NOT "joined"."price" IS NULL
          )
          OR (
            NOT "joined"."t_price" IS NULL AND "joined"."price" IS NULL
          )
        )
      )
      THEN CAST('2020-01-01 00:00:00' AS Nullable(DateTime64(6)))
      ELSE "t_test_valid_to"
    END AS "test_valid_to"
  FROM "joined"
  LEFT JOIN "latest_deleted"
    ON "joined"."id" = "latest_deleted"."_key0"
), "inserted_rows" AS (
  SELECT
    "id",
    "name",
    "price",
    CAST('2020-01-01 00:00:00' AS Nullable(DateTime64(6))) AS "test_VALID_from",
    CAST(NULL AS Nullable(DateTime64(6))) AS "test_valid_to"
  FROM "joined"
  WHERE
    (
      NOT "joined"."t_id" IS NULL AND NOT "joined"."id" IS NULL
    )
    AND (
      "joined"."name" <> "joined"."t_name"
      OR (
        "joined"."t_name" IS NULL AND NOT "joined"."name" IS NULL
      )
      OR (
        NOT "joined"."t_name" IS NULL AND "joined"."name" IS NULL
      )
      OR "joined"."price" <> "joined"."t_price"
      OR (
        "joined"."t_price" IS NULL AND NOT "joined"."price" IS NULL
      )
      OR (
        NOT "joined"."t_price" IS NULL AND "joined"."price" IS NULL
      )
    )
)
SELECT "id", "name", "price", "test_VALID_from", "test_valid_to" FROM "static" UNION ALL SELECT "id", "name", "price", "test_VALID_from", "test_valid_to" FROM "updated_rows" UNION ALL SELECT "id", "name", "price", "test_VALID_from", "test_valid_to" FROM "inserted_rows" SETTINGS join_use_nulls = 1
    """,
        dialect=adapter.dialect,
    ).sql(adapter.dialect)


def test_insert_overwrite_by_condition_replace_partitioned(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    table_name = "target"
    temp_table_mock.return_value = make_temp_table_name(table_name, "abcd")

    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.return_value = "dateTrunc('WEEK', ds)"

    insert_table_name = make_temp_table_name("new_records", "abcd")
    existing_table_name = make_temp_table_name("existing_records", "abcd")

    source_queries, columns_to_types = adapter._get_source_queries_and_columns_to_types(
        parse_one(f"SELECT * FROM {insert_table_name}"),
        {
            "id": exp.DataType.build("Int8", dialect="clickhouse"),
            "ds": exp.DataType.build("Date", dialect="clickhouse"),
        },
        existing_table_name,
    )

    adapter._insert_overwrite_by_condition(
        existing_table_name.sql(),
        source_queries,
        columns_to_types,
    )

    assert to_sql_calls(adapter) == [
        'CREATE TABLE "__temp_target_abcd" AS "__temp_existing_records_abcd"',
        'INSERT INTO "__temp_target_abcd" ("id", "ds") SELECT "id", "ds" FROM (SELECT * FROM "__temp_new_records_abcd") AS "_subquery"',
        'EXCHANGE TABLES "__temp_existing_records_abcd" AND "__temp_target_abcd"',
        'DROP TABLE IF EXISTS "__temp_target_abcd"',
    ]


def test_insert_overwrite_by_condition_replace(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    table_name = "target"
    temp_table_mock.return_value = make_temp_table_name(table_name, "abcd")

    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.return_value = None

    insert_table_name = make_temp_table_name("new_records", "abcd")
    existing_table_name = make_temp_table_name("existing_records", "abcd")

    source_queries, columns_to_types = adapter._get_source_queries_and_columns_to_types(
        parse_one(f"SELECT * FROM {insert_table_name}"),
        {
            "id": exp.DataType.build("Int8", dialect="clickhouse"),
            "ds": exp.DataType.build("Date", dialect="clickhouse"),
        },
        existing_table_name,
    )

    adapter._insert_overwrite_by_condition(
        existing_table_name.sql(),
        source_queries,
        columns_to_types,
    )

    assert to_sql_calls(adapter) == [
        'CREATE TABLE "__temp_target_abcd" AS "__temp_existing_records_abcd"',
        'INSERT INTO "__temp_target_abcd" ("id", "ds") SELECT "id", "ds" FROM (SELECT * FROM "__temp_new_records_abcd") AS "_subquery"',
        'EXCHANGE TABLES "__temp_existing_records_abcd" AND "__temp_target_abcd"',
        'DROP TABLE IF EXISTS "__temp_target_abcd"',
    ]


def test_insert_overwrite_by_condition_where_partitioned(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    table_name = "target"
    temp_table_mock.side_effect = lambda table, *args, **kwargs: make_temp_table_name(
        "affected_partitions" if exp.to_table(table).name == "_affected_partitions" else table_name,
        "abcd",
    )

    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.return_value = "dateTrunc('WEEK', ds)"

    fetchall_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchall")
    fetchall_mock.side_effect = [
        [("1",), ("2",), ("3",), ("4",)],
        [("1",), ("2",), ("4",)],
    ]

    insert_table_name = make_temp_table_name("new_records", "abcd")
    existing_table_name = make_temp_table_name("existing_records", "abcd")

    source_queries, columns_to_types = adapter._get_source_queries_and_columns_to_types(
        parse_one(f"SELECT * FROM {insert_table_name}"),
        {
            "id": exp.DataType.build("Int8", dialect="clickhouse"),
            "ds": exp.DataType.build("Date", dialect="clickhouse"),
        },
        existing_table_name,
    )

    adapter._insert_overwrite_by_condition(
        existing_table_name.sql(),
        source_queries,
        columns_to_types,
        exp.Between(
            this=exp.column("ds"),
            low=parse_one("'2024-02-15'"),
            high=parse_one("'2024-04-30'"),
        ),
    )

    assert to_sql_calls(adapter) == [
        'CREATE TABLE "__temp_target_abcd" AS "__temp_existing_records_abcd"',
        """INSERT INTO "__temp_target_abcd" ("id", "ds") SELECT "id", "ds" FROM (SELECT * FROM "__temp_new_records_abcd") AS "_subquery" WHERE "ds" BETWEEN '2024-02-15' AND '2024-04-30'""",
        '''CREATE TABLE IF NOT EXISTS "__temp_affected_partitions_abcd" ENGINE=MergeTree ORDER BY () AS SELECT DISTINCT "partition_id" FROM (SELECT "_partition_id" AS "partition_id" FROM "__temp_existing_records_abcd" WHERE "ds" BETWEEN '2024-02-15' AND '2024-04-30' UNION DISTINCT SELECT "_partition_id" AS "partition_id" FROM "__temp_target_abcd") AS "_affected_partitions"''',
        """INSERT INTO "__temp_target_abcd" SELECT "id", "ds" FROM "__temp_existing_records_abcd" WHERE NOT ("ds" BETWEEN '2024-02-15' AND '2024-04-30') AND "_partition_id" IN (SELECT "partition_id" FROM "__temp_affected_partitions_abcd")""",
        'DROP TABLE IF EXISTS "__temp_affected_partitions_abcd"',
        """ALTER TABLE "__temp_existing_records_abcd" REPLACE PARTITION ID '1' FROM "__temp_target_abcd", REPLACE PARTITION ID '2' FROM "__temp_target_abcd", REPLACE PARTITION ID '4' FROM "__temp_target_abcd", DROP PARTITION ID '3'""",
        'DROP TABLE IF EXISTS "__temp_target_abcd"',
    ]


def test_insert_overwrite_by_condition_by_key(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    table_name = "target"
    temp_table_mock.return_value = make_temp_table_name(table_name, "abcd")

    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.return_value = None

    insert_table_name = make_temp_table_name("new_records", "abcd")
    existing_table_name = make_temp_table_name("existing_records", "abcd")

    source_queries, columns_to_types = adapter._get_source_queries_and_columns_to_types(
        parse_one(f"SELECT * FROM {insert_table_name}"),
        {
            "id": exp.DataType.build("Int8", dialect="clickhouse"),
            "ds": exp.DataType.build("Date", dialect="clickhouse"),
        },
        existing_table_name,
    )
    adapter._insert_overwrite_by_condition(
        existing_table_name.sql(),
        source_queries,
        columns_to_types,
        dynamic_key=[exp.column("id")],
        dynamic_key_exp=exp.column("id"),
        dynamic_key_unique=True,
    )

    adapter._insert_overwrite_by_condition(
        existing_table_name.sql(),
        source_queries,
        columns_to_types,
        dynamic_key=[exp.column("id")],
        dynamic_key_exp=exp.column("id"),
        dynamic_key_unique=False,
    )

    assert to_sql_calls(adapter) == [
        'CREATE TABLE "__temp_target_abcd" AS "__temp_existing_records_abcd"',
        'INSERT INTO "__temp_target_abcd" ("id", "ds") SELECT "id", "ds" FROM (SELECT DISTINCT ON ("id") * FROM "__temp_new_records_abcd") AS "_subquery"',
        'INSERT INTO "__temp_target_abcd" SELECT "id", "ds" FROM "__temp_existing_records_abcd" WHERE NOT ("id" IN (SELECT "id" FROM "__temp_target_abcd"))',
        'EXCHANGE TABLES "__temp_existing_records_abcd" AND "__temp_target_abcd"',
        'DROP TABLE IF EXISTS "__temp_target_abcd"',
        'CREATE TABLE "__temp_target_abcd" AS "__temp_existing_records_abcd"',
        'INSERT INTO "__temp_target_abcd" ("id", "ds") SELECT "id", "ds" FROM (SELECT * FROM "__temp_new_records_abcd") AS "_subquery"',
        'INSERT INTO "__temp_target_abcd" SELECT "id", "ds" FROM "__temp_existing_records_abcd" WHERE NOT ("id" IN (SELECT DISTINCT "id" FROM "__temp_target_abcd"))',
        'EXCHANGE TABLES "__temp_existing_records_abcd" AND "__temp_target_abcd"',
        'DROP TABLE IF EXISTS "__temp_target_abcd"',
    ]


def test_insert_overwrite_by_condition_by_key_partitioned(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    table_name = "target"
    temp_table_mock.side_effect = lambda table, *args, **kwargs: make_temp_table_name(
        "affected_partitions" if exp.to_table(table).name == "_affected_partitions" else table_name,
        "abcd",
    )

    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.side_effect = ["dateTrunc('WEEK', ds)", "dateTrunc('WEEK', ds)"]

    fetchall_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchall")
    fetchall_mock.side_effect = [
        [("1",), ("2",), ("3",), ("4",)],
        [("1",), ("2",), ("4",)],
        [("1",), ("2",), ("3",), ("4",)],
        [("1",), ("2",), ("4",)],
    ]

    insert_table_name = make_temp_table_name("new_records", "abcd")
    existing_table_name = make_temp_table_name("existing_records", "abcd")

    source_queries, columns_to_types = adapter._get_source_queries_and_columns_to_types(
        parse_one(f"SELECT * FROM {insert_table_name}"),
        {
            "id": exp.DataType.build("Int8", dialect="clickhouse"),
            "ds": exp.DataType.build("Date", dialect="clickhouse"),
        },
        existing_table_name,
    )
    adapter._insert_overwrite_by_condition(
        existing_table_name.sql(),
        source_queries,
        columns_to_types,
        dynamic_key=[exp.column("id")],
        dynamic_key_exp=exp.column("id"),
        dynamic_key_unique=True,
    )

    adapter._insert_overwrite_by_condition(
        existing_table_name.sql(),
        source_queries,
        columns_to_types,
        dynamic_key=[exp.column("id")],
        dynamic_key_exp=exp.column("id"),
        dynamic_key_unique=False,
    )

    assert to_sql_calls(adapter) == [
        'CREATE TABLE "__temp_target_abcd" AS "__temp_existing_records_abcd"',
        'INSERT INTO "__temp_target_abcd" ("id", "ds") SELECT "id", "ds" FROM (SELECT DISTINCT ON ("id") * FROM "__temp_new_records_abcd") AS "_subquery"',
        'CREATE TABLE IF NOT EXISTS "__temp_affected_partitions_abcd" ENGINE=MergeTree ORDER BY () AS SELECT DISTINCT "partition_id" FROM (SELECT "_partition_id" AS "partition_id" FROM "__temp_existing_records_abcd" WHERE "id" IN (SELECT "id" FROM "__temp_target_abcd") UNION DISTINCT SELECT "_partition_id" AS "partition_id" FROM "__temp_target_abcd") AS "_affected_partitions"',
        'INSERT INTO "__temp_target_abcd" SELECT "id", "ds" FROM "__temp_existing_records_abcd" WHERE NOT ("id" IN (SELECT "id" FROM "__temp_target_abcd")) AND "_partition_id" IN (SELECT "partition_id" FROM "__temp_affected_partitions_abcd")',
        'DROP TABLE IF EXISTS "__temp_affected_partitions_abcd"',
        """ALTER TABLE "__temp_existing_records_abcd" REPLACE PARTITION ID '1' FROM "__temp_target_abcd", REPLACE PARTITION ID '2' FROM "__temp_target_abcd", REPLACE PARTITION ID '4' FROM "__temp_target_abcd", DROP PARTITION ID '3'""",
        'DROP TABLE IF EXISTS "__temp_target_abcd"',
        'CREATE TABLE "__temp_target_abcd" AS "__temp_existing_records_abcd"',
        'INSERT INTO "__temp_target_abcd" ("id", "ds") SELECT "id", "ds" FROM (SELECT * FROM "__temp_new_records_abcd") AS "_subquery"',
        'CREATE TABLE IF NOT EXISTS "__temp_affected_partitions_abcd" ENGINE=MergeTree ORDER BY () AS SELECT DISTINCT "partition_id" FROM (SELECT "_partition_id" AS "partition_id" FROM "__temp_existing_records_abcd" WHERE "id" IN (SELECT DISTINCT "id" FROM "__temp_target_abcd") UNION DISTINCT SELECT "_partition_id" AS "partition_id" FROM "__temp_target_abcd") AS "_affected_partitions"',
        'INSERT INTO "__temp_target_abcd" SELECT "id", "ds" FROM "__temp_existing_records_abcd" WHERE NOT ("id" IN (SELECT DISTINCT "id" FROM "__temp_target_abcd")) AND "_partition_id" IN (SELECT "partition_id" FROM "__temp_affected_partitions_abcd")',
        'DROP TABLE IF EXISTS "__temp_affected_partitions_abcd"',
        """ALTER TABLE "__temp_existing_records_abcd" REPLACE PARTITION ID '1' FROM "__temp_target_abcd", REPLACE PARTITION ID '2' FROM "__temp_target_abcd", REPLACE PARTITION ID '4' FROM "__temp_target_abcd", DROP PARTITION ID '3'""",
        'DROP TABLE IF EXISTS "__temp_target_abcd"',
    ]


def test_insert_overwrite_by_condition_inc_by_partition(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    table_name = "target"
    temp_table_mock.return_value = make_temp_table_name(table_name, "abcd")

    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.return_value = "dateTrunc('WEEK', ds)"

    fetchall_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchall")
    fetchall_mock.return_value = [("1",), ("2",), ("4",)]

    insert_table_name = make_temp_table_name("new_records", "abcd")
    existing_table_name = make_temp_table_name("existing_records", "abcd")

    source_queries, columns_to_types = adapter._get_source_queries_and_columns_to_types(
        parse_one(f"SELECT * FROM {insert_table_name}"),
        {
            "id": exp.DataType.build("Int8", dialect="clickhouse"),
            "ds": exp.DataType.build("Date", dialect="clickhouse"),
        },
        existing_table_name,
    )
    adapter._insert_overwrite_by_condition(
        existing_table_name.sql(),
        source_queries,
        columns_to_types,
        keep_existing_partition_rows=False,
    )

    assert to_sql_calls(adapter) == [
        'CREATE TABLE "__temp_target_abcd" AS "__temp_existing_records_abcd"',
        'INSERT INTO "__temp_target_abcd" ("id", "ds") SELECT "id", "ds" FROM (SELECT * FROM "__temp_new_records_abcd") AS "_subquery"',
        """ALTER TABLE "__temp_existing_records_abcd" REPLACE PARTITION ID '1' FROM "__temp_target_abcd", REPLACE PARTITION ID '2' FROM "__temp_target_abcd", REPLACE PARTITION ID '4' FROM "__temp_target_abcd\"""",
        'DROP TABLE IF EXISTS "__temp_target_abcd"',
    ]


def test_to_time_column():
    # we should get DateTime64(6) back for any temporal type other than explicit DateTime64
    expressions = d.parse(
        """
        MODEL (
            name db.table,
            kind INCREMENTAL_BY_TIME_RANGE(
                time_column (ds)
            ),
            dialect clickhouse
        );

        SELECT ds::datetime
    """
    )
    model = load_sql_based_model(expressions)
    assert (
        model.convert_to_time_column("2022-01-01 00:00:00.000001").sql("clickhouse")
        == "CAST('2022-01-01 00:00:00.000001' AS DateTime64(6))"
    )

    # We should respect the user's DateTime64 precision if specified
    expressions = d.parse(
        """
        MODEL (
            name db.table,
            kind INCREMENTAL_BY_TIME_RANGE(
                time_column (ds)
            ),
            dialect clickhouse
        );

        SELECT ds::DateTime64(4)
    """
    )
    model = load_sql_based_model(expressions)
    assert (
        model.convert_to_time_column("2022-01-01 00:00:00.000001").sql("clickhouse")
        == "CAST('2022-01-01 00:00:00.000001' AS DateTime64(4))"
    )

    # We should respect the user's DateTime64 precision if specified, even if we're making it nullable
    from sqlmesh.utils.date import to_time_column

    expressions = d.parse(
        """
        MODEL (
            name db.table,
            kind INCREMENTAL_BY_TIME_RANGE(
                time_column (ds)
            ),
            dialect clickhouse
        );

        SELECT ds::DateTime64(4)
    """
    )
    model = load_sql_based_model(expressions)
    assert (
        to_time_column(
            "2022-01-01 00:00:00.000001",
            exp.DataType.build("DateTime64(4)", dialect="clickhouse"),
            dialect="clickhouse",
            nullable=True,
        ).sql("clickhouse")
        == "CAST('2022-01-01 00:00:00.000001' AS Nullable(DateTime64(4)))"
    )


def test_exchange_tables(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    from clickhouse_connect.driver.exceptions import DatabaseError  # type: ignore

    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    temp_table_mock.return_value = make_temp_table_name("table1", "abcd")

    execute_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.execute")
    execute_mock.side_effect = [
        DatabaseError(
            "DB::Exception: Moving tables between databases of different engines is not supported. (NOT_IMPLEMENTED)"
        ),
        None,
        None,
        None,
    ]

    adapter._exchange_tables("table1", "table2")

    # The EXCHANGE TABLES call errored, so we RENAME TABLE instead
    assert [
        quote_identifiers(call.args[0]).sql("clickhouse")
        if isinstance(call.args[0], exp.Expr)
        else call.args[0]
        for call in execute_mock.call_args_list
    ] == [
        'EXCHANGE TABLES "table1" AND "table2"',
        'RENAME TABLE "table1" TO "__temp_table1_abcd"',
        'RENAME TABLE "table2" TO "table1"',
        'DROP TABLE IF EXISTS "__temp_table1_abcd"',
    ]


def _executed_sql(execute_mock: t.Any) -> t.List[str]:
    return [
        quote_identifiers(call.args[0]).sql("clickhouse")
        if isinstance(call.args[0], exp.Expr)
        else call.args[0]
        for call in execute_mock.call_args_list
    ]


def test_insert_overwrite_by_condition_replace_exchange_error_propagates(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    from clickhouse_connect.driver.exceptions import DatabaseError  # type: ignore

    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    temp_table_mock.return_value = make_temp_table_name("target", "abcd")

    fetchone_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone")
    fetchone_mock.return_value = None

    insert_table_name = make_temp_table_name("new_records", "abcd")
    existing_table_name = make_temp_table_name("existing_records", "abcd")

    source_queries, columns_to_types = adapter._get_source_queries_and_columns_to_types(
        parse_one(f"SELECT * FROM {insert_table_name}"),
        {
            "id": exp.DataType.build("Int8", dialect="clickhouse"),
            "ds": exp.DataType.build("Date", dialect="clickhouse"),
        },
        existing_table_name,
    )

    def execute_side_effect(sql: t.Any, *args: t.Any, **kwargs: t.Any) -> None:
        if str(sql).startswith("EXCHANGE TABLES"):
            raise DatabaseError("DB::Exception: Not enough privileges. (ACCESS_DENIED)")

    execute_mock = mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.execute")
    execute_mock.side_effect = execute_side_effect

    with pytest.raises(DatabaseError, match="ACCESS_DENIED"):
        adapter._insert_overwrite_by_condition(
            existing_table_name.sql(),
            source_queries,
            columns_to_types,
        )

    executed = _executed_sql(execute_mock)
    assert executed[-2:] == [
        'EXCHANGE TABLES "__temp_existing_records_abcd" AND "__temp_target_abcd"',
        'DROP TABLE IF EXISTS "__temp_target_abcd"',
    ]
    assert not any(sql.startswith("RENAME") for sql in executed)
    dropped = [sql for sql in executed if sql.startswith("DROP")]
    assert dropped == ['DROP TABLE IF EXISTS "__temp_target_abcd"']


def test_virtual_catalog_ddl_stripping(make_mocked_engine_adapter: t.Callable):
    """After inject_virtual_catalog(), create_schema() with the virtual catalog prefix must strip
    the catalog and execute without raising, and with a wrong catalog must raise SQLMeshError."""
    from sqlmesh.utils.errors import SQLMeshError

    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    assert adapter.supports_virtual_catalog() is True
    adapter.inject_virtual_catalog("clickhouse_gw")

    # catalog_support must switch to SINGLE_CATALOG_ONLY after injection
    from sqlmesh.core.engine_adapter.shared import CatalogSupport

    assert adapter.catalog_support == CatalogSupport.SINGLE_CATALOG_ONLY
    # The default synthetic virtual catalog wraps the gateway name in double underscores.
    assert adapter._default_catalog == "__clickhouse_gw__"

    # create_schema with the virtual catalog prefix must strip the catalog and not raise
    adapter.create_schema("__clickhouse_gw__.mydb")
    assert to_sql_calls(adapter) == ['CREATE DATABASE IF NOT EXISTS "mydb"']

    # create_schema with a wrong catalog must raise SQLMeshError
    with pytest.raises(SQLMeshError, match="__clickhouse_gw__"):
        adapter.create_schema("wrong_catalog.mydb")


def test_supports_virtual_catalog_returns_true():
    """ClickhouseEngineAdapter.supports_virtual_catalog() must return True without any connection."""
    from unittest.mock import MagicMock

    adapter = ClickhouseEngineAdapter(
        lambda *a, **k: MagicMock(),
        dialect="clickhouse",
    )
    assert adapter.supports_virtual_catalog() is True
    assert adapter._default_catalog is None


def test_inject_virtual_catalog_uses_custom_config(make_mocked_engine_adapter: t.Callable):
    """When virtual_catalog is set in _extra_config, inject_virtual_catalog uses that value
    instead of the synthetic __gateway_name__ default."""
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter,
        virtual_catalog="my_custom_catalog",
    )

    adapter.inject_virtual_catalog("clickhouse_gw")

    # The user-configured value must take precedence over the synthetic default.
    assert adapter._default_catalog == "my_custom_catalog"

    from sqlmesh.core.engine_adapter.shared import CatalogSupport

    assert adapter.catalog_support == CatalogSupport.SINGLE_CATALOG_ONLY


def test_clickhouse_connection_config_virtual_catalog_extra_engine_config():
    """virtual_catalog set on ClickhouseConnectionConfig must appear in _extra_engine_config
    so that the value reaches the adapter's _extra_config dict."""
    from sqlmesh.core.config.connection import ClickhouseConnectionConfig

    config = ClickhouseConnectionConfig(
        host="localhost", username="user", virtual_catalog="my_catalog"
    )
    assert config._extra_engine_config.get("virtual_catalog") == "my_catalog"


def test_clickhouse_connection_config_virtual_catalog_empty_string_rejected():
    """virtual_catalog: "" is a footgun — the empty string propagates to _default_catalog,
    which is falsy, so catalog_support stays UNSUPPORTED and the nesting error persists.
    Reject it at config parse time with a clear message."""
    import pytest

    from sqlmesh.core.config.connection import ClickhouseConnectionConfig
    from sqlmesh.utils.errors import ConfigError

    with pytest.raises(ConfigError, match="virtual_catalog cannot be an empty string"):
        ClickhouseConnectionConfig(host="localhost", username="user", virtual_catalog="")

    with pytest.raises(ConfigError, match="virtual_catalog cannot be an empty string"):
        ClickhouseConnectionConfig(host="localhost", username="user", virtual_catalog="   ")


def test_virtual_catalog_stripped_in_delete_from(make_mocked_engine_adapter: t.Callable):
    """delete_from() must strip the virtual catalog prefix before building the DELETE expression."""
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    adapter.inject_virtual_catalog("ch_gw")
    assert adapter._default_catalog == "__ch_gw__"

    adapter.delete_from("__ch_gw__.mydb.my_table", "a = 1")

    sql_calls = to_sql_calls(adapter)
    assert len(sql_calls) == 1
    assert "__ch_gw__" not in sql_calls[0]
    assert "mydb" in sql_calls[0]
    assert "my_table" in sql_calls[0]
    assert "DELETE FROM" in sql_calls[0]


def test_virtual_catalog_stripped_in_insert_overwrite_by_partition(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    """insert_overwrite_by_partition() must strip the virtual catalog prefix before any SQL is sent."""
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    adapter.inject_virtual_catalog("ch_gw")
    assert adapter._default_catalog == "__ch_gw__"

    # Patch _insert_overwrite_by_condition so we can inspect how table_name was passed.
    overwrite_mock = mocker.patch.object(adapter, "_insert_overwrite_by_condition")
    # Also patch _get_source_queries_and_columns_to_types to avoid needing a real query.
    source_query_mock = mocker.patch.object(
        adapter,
        "_get_source_queries_and_columns_to_types",
        return_value=([], {}),
    )

    adapter.insert_overwrite_by_partition(
        "__ch_gw__.mydb.my_table",
        parse_one("SELECT 1 AS col"),
        partitioned_by=[exp.column("ds")],
    )

    # The table_name passed to _insert_overwrite_by_condition must not contain the virtual catalog.
    assert overwrite_mock.called
    table_name_arg = overwrite_mock.call_args[0][0]
    table_name_sql = (
        table_name_arg.sql("clickhouse")
        if isinstance(table_name_arg, exp.Expression)
        else str(table_name_arg)
    )
    assert "__ch_gw__" not in table_name_sql

    # The target_table passed to _get_source_queries_and_columns_to_types must also be stripped.
    assert source_query_mock.called
    target_table_kwarg = source_query_mock.call_args[1].get(
        "target_table",
        source_query_mock.call_args[0][2] if len(source_query_mock.call_args[0]) > 2 else None,
    )
    if target_table_kwarg is not None:
        target_sql = (
            target_table_kwarg.sql("clickhouse")
            if isinstance(target_table_kwarg, exp.Expression)
            else str(target_table_kwarg)
        )
        assert "__ch_gw__" not in target_sql


def test_virtual_catalog_stripped_in_alter_table(make_mocked_engine_adapter: t.Callable):
    """alter_table() must strip the virtual catalog prefix from each ALTER TABLE statement."""
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    adapter.inject_virtual_catalog("ch_gw")
    assert adapter._default_catalog == "__ch_gw__"

    alter_expr = exp.Alter(
        this=exp.to_table("__ch_gw__.mydb.my_table"),
        kind="TABLE",
        actions=[make_drop_exp(exp.to_column("col_a"), kind="COLUMN")],
    )
    adapter.alter_table([alter_expr])

    sql_calls = to_sql_calls(adapter)
    assert len(sql_calls) == 1
    assert "__ch_gw__" not in sql_calls[0]
    assert "mydb" in sql_calls[0]
    assert "my_table" in sql_calls[0]
    assert "ALTER TABLE" in sql_calls[0]


@pytest.mark.parametrize(
    "query_sql, expected_sql",
    [
        (
            'INSERT INTO __ch_gw__.mydb.target ("id") '
            "SELECT __ch_gw__.mydb.source.id FROM __ch_gw__.mydb.source",
            'INSERT INTO "mydb"."target" ("id") SELECT "mydb"."source"."id" FROM "mydb"."source"',
        ),
        (
            "SELECT __ch_gw__.mydb.source.id, '__ch_gw__.literal' FROM __ch_gw__.mydb.source "
            "JOIN other_catalog.otherdb.source ON __ch_gw__.mydb.source.id = "
            "other_catalog.otherdb.source.id",
            'SELECT "mydb"."source"."id", \'__ch_gw__.literal\' FROM "mydb"."source" JOIN '
            '"other_catalog"."otherdb"."source" ON "mydb"."source"."id" = '
            '"other_catalog"."otherdb"."source"."id"',
        ),
    ],
)
def test_virtual_catalog_stripped_from_execute_queries(
    make_mocked_engine_adapter: t.Callable, query_sql: str, expected_sql: str
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    adapter.inject_virtual_catalog("ch_gw")
    query = parse_one(query_sql, dialect="clickhouse")
    original_sql = query.sql(dialect="clickhouse")

    adapter.execute(query)

    assert query.sql(dialect="clickhouse") == original_sql
    assert to_sql_calls(adapter) == [expected_sql]


def test_virtual_catalog_stripped_from_ctas_and_delete(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    adapter.inject_virtual_catalog("ch_gw")

    adapter.ctas(
        "__ch_gw__.mydb.target",
        parse_one("SELECT __ch_gw__.mydb.source.id FROM __ch_gw__.mydb.source"),
        {"id": exp.DataType.build("Int32")},
    )
    adapter.delete_from(
        "__ch_gw__.mydb.target",
        "__ch_gw__.mydb.target.id IN (SELECT id FROM __ch_gw__.mydb.source)",
    )
    adapter.delete_from(
        "__ch_gw__.mydb.target",
        "EXISTS (SELECT 1 FROM __ch_gw__.mydb.source "
        "WHERE __ch_gw__.mydb.target.id = __ch_gw__.mydb.source.id)",
    )

    assert to_sql_calls(adapter) == [
        'CREATE TABLE IF NOT EXISTS "mydb"."target" ENGINE=MergeTree ORDER BY () AS '
        'SELECT CAST("id" AS Nullable(Int32)) AS "id" FROM '
        '(SELECT "mydb"."source"."id" FROM "mydb"."source") AS "_subquery"',
        'DELETE FROM "mydb"."target" WHERE "mydb"."target"."id" IN '
        '(SELECT "id" FROM "mydb"."source")',
        'DELETE FROM "mydb"."target" WHERE EXISTS(SELECT 1 FROM "mydb"."source" WHERE '
        '"mydb"."target"."id" = "mydb"."source"."id")',
    ]


def test_virtual_catalog_stripped_from_insert_overwrite(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    adapter.inject_virtual_catalog("ch_gw")
    mocker.patch(
        "sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table",
        return_value=exp.to_table("__ch_gw__.mydb.__temp_target_abcd"),
    )
    mocker.patch("sqlmesh.core.engine_adapter.ClickhouseEngineAdapter.fetchone", return_value=None)

    source_queries, columns_to_types = adapter._get_source_queries_and_columns_to_types(
        parse_one("SELECT * FROM __ch_gw__.mydb.source"),
        {"id": exp.DataType.build("Int8", dialect="clickhouse")},
        "__ch_gw__.mydb.target",
    )
    adapter._insert_overwrite_by_condition(
        "__ch_gw__.mydb.target", source_queries, columns_to_types
    )

    assert [call.args[0] for call in adapter.cursor.execute.call_args_list] == [
        'CREATE TABLE "mydb"."__temp_target_abcd" AS "mydb"."target"',
        'INSERT INTO "mydb"."__temp_target_abcd" ("id") SELECT "id" FROM '
        '(SELECT * FROM "mydb"."source") AS "_subquery"',
        'EXCHANGE TABLES "mydb"."target" AND "mydb"."__temp_target_abcd"',
        'DROP TABLE IF EXISTS "mydb"."__temp_target_abcd"',
    ]


def test_virtual_catalog_stripped_from_rename_table(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    adapter.inject_virtual_catalog("ch_gw")

    adapter.rename_table("__ch_gw__.mydb.old_table", "__ch_gw__.mydb.new_table")

    assert [call.args[0] for call in adapter.cursor.execute.call_args_list] == [
        'RENAME TABLE "mydb"."old_table" TO "mydb"."new_table"',
    ]


def test_virtual_catalog_stripped_from_comments(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    adapter.inject_virtual_catalog("ch_gw")

    adapter._create_table_comment("__ch_gw__.mydb.target", "table comment")
    adapter._create_column_comments("__ch_gw__.mydb.target", {"id": "column comment"})

    assert [call.args[0] for call in adapter.cursor.execute.call_args_list] == [
        'ALTER TABLE "mydb"."target" MODIFY COMMENT \'table comment\'',
        'ALTER TABLE "mydb"."target" COMMENT COLUMN "id" \'column comment\'',
    ]


def test_three_part_names_unchanged_without_virtual_catalog(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)

    adapter.execute(parse_one("SELECT * FROM __ch_gw__.mydb.source", dialect="clickhouse"))

    assert to_sql_calls(adapter) == ['SELECT * FROM "__ch_gw__"."mydb"."source"']


def test_virtual_catalog_stripped_from_create_view_source(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter,
        cluster="my_cluster",
    )
    adapter.inject_virtual_catalog("clickhouse_gw")
    query = parse_one("SELECT * FROM __clickhouse_gw__.my_db.my_db__connection_test__1234567890")

    adapter.create_view(
        "__clickhouse_gw__.my_db.connection_test__dev",
        query,
    )

    assert to_sql_calls(adapter) == [
        'CREATE OR REPLACE VIEW "my_db"."connection_test__dev" '
        'ON CLUSTER "my_cluster" AS SELECT * FROM '
        '"my_db"."my_db__connection_test__1234567890"'
    ]
    assert query.sql() == (
        "SELECT * FROM __clickhouse_gw__.my_db.my_db__connection_test__1234567890"
    )


def test_create_view_source_rejects_unexpected_virtual_catalog(
    make_mocked_engine_adapter: t.Callable,
):
    from sqlmesh.utils.errors import SQLMeshError

    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    adapter.inject_virtual_catalog("clickhouse_gw")

    with pytest.raises(
        SQLMeshError,
        match="Provided catalog: unexpected_catalog",
    ):
        adapter.create_view(
            "__clickhouse_gw__.my_db.connection_test__dev",
            parse_one("SELECT * FROM unexpected_catalog.my_db.physical_view"),
        )


# Replicated-aware ON CLUSTER policy.
#
# Inside a `Replicated` database Keeper already propagates object DDL, so emitting
# `ON CLUSTER` fans the statement out a second time and double-applies it. The policy is
# per target database, because one connection can hold both an Atomic and a `Replicated`
# database and objects in the Atomic one still need `ON CLUSTER`.


def _on_cluster_adapter(
    make_mocked_engine_adapter: t.Callable,
    mocker,
    engines: t.Dict[str, t.Optional[str]],
    connection_database: t.Optional[str] = "default",
) -> ClickhouseEngineAdapter:
    """An adapter on a cluster whose databases have the given engines."""
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter, cluster="my_cluster")
    mocker.patch.object(ClickhouseEngineAdapter, "_has_replicated_database", True)
    mocker.patch.object(ClickhouseEngineAdapter, "_connection_database", connection_database)
    mocker.patch.object(
        ClickhouseEngineAdapter,
        "_database_engine",
        lambda self, database: engines.get(database),
    )
    return adapter


def test_on_cluster_predicate(make_mocked_engine_adapter: t.Callable, mocker):
    adapter = _on_cluster_adapter(
        make_mocked_engine_adapter,
        mocker,
        {"atomic_db": "Atomic", "replicated_db": "Replicated", "memory_db": "Memory"},
    )

    # A Replicated target is the only case that suppresses.
    assert adapter._should_use_on_cluster(exp.to_table("atomic_db.t")) is True
    assert adapter._should_use_on_cluster(exp.to_table("replicated_db.t")) is False
    assert adapter._should_use_on_cluster(exp.to_table("memory_db.t")) is True

    # Fails open: an unknown target or an unresolvable database keeps today's behaviour.
    assert adapter._should_use_on_cluster(None) is True
    assert adapter._should_use_on_cluster(exp.to_table("absent_db.t")) is True

    # A bare name resolves to the connection's database rather than counting as unknown.
    mocker.patch.object(ClickhouseEngineAdapter, "_connection_database", "replicated_db")
    assert adapter._should_use_on_cluster(exp.to_table("t")) is False


def test_on_cluster_predicate_off_cluster_never_emits(
    make_mocked_engine_adapter: t.Callable, mocker
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    assert adapter._should_use_on_cluster(exp.to_table("any_db.t")) is False


def test_on_cluster_predicate_short_circuits_without_a_replicated_database(
    make_mocked_engine_adapter: t.Callable,
):
    """The no-op guarantee: no Replicated database means no lookup and no behaviour change."""
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter, cluster="my_cluster")

    assert adapter._should_use_on_cluster(exp.to_table("any_db.t")) is True
    assert to_sql_calls(adapter) == []


def test_on_cluster_predicate_strips_the_virtual_catalog(
    make_mocked_engine_adapter: t.Callable, mocker
):
    adapter = _on_cluster_adapter(make_mocked_engine_adapter, mocker, {"my_db": "Replicated"})
    adapter.inject_virtual_catalog("clickhouse_gw")

    assert adapter._should_use_on_cluster(exp.to_table("__clickhouse_gw__.my_db.t")) is False


def test_database_engine_lookup_is_cached_and_fails_open(
    make_mocked_engine_adapter: t.Callable, mocker
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter, cluster="my_cluster")

    fetchone = mocker.patch.object(ClickhouseEngineAdapter, "fetchone", return_value=("Atomic",))
    assert adapter._database_engine("some_db") == "Atomic"
    assert adapter._database_engine("some_db") == "Atomic"
    assert fetchone.call_count == 1, "engine lookup should be cached per database"

    # An introspection failure resolves to None, which the predicate treats as "emit".
    mocker.patch.object(ClickhouseEngineAdapter, "fetchone", side_effect=Exception("boom"))
    assert adapter._database_engine("other_db") is None
    mocker.patch.object(ClickhouseEngineAdapter, "_has_replicated_database", True)
    mocker.patch.object(ClickhouseEngineAdapter, "_connection_database", "default")
    assert adapter._should_use_on_cluster(exp.to_table("other_db.t")) is True


@pytest.mark.parametrize(
    ("target", "metadata_results", "expected_diagnostic"),
    [
        pytest.param(
            "replicated_db.t",
            [RuntimeError("probe unavailable"), (1,), ("Replicated",)],
            "Failed to check for Replicated ClickHouse databases; keeping ON CLUSTER: probe unavailable",
            id="replicated-database-probe",
        ),
        pytest.param(
            "replicated_db.t",
            [(1,), RuntimeError("engine unavailable"), ("Replicated",)],
            "Failed to determine engine for ClickHouse database 'replicated_db'; keeping ON CLUSTER: engine unavailable",
            id="database-engine",
        ),
        pytest.param(
            "t",
            [
                (1,),
                RuntimeError("current database unavailable"),
                ("replicated_db",),
                ("Replicated",),
            ],
            "Failed to determine current ClickHouse database; keeping ON CLUSTER: current database unavailable",
            id="current-database",
        ),
    ],
)
def test_object_ddl_retries_failed_metadata_lookups(
    make_mocked_engine_adapter: t.Callable,
    mocker,
    caplog,
    target: str,
    metadata_results: t.List[t.Any],
    expected_diagnostic: str,
):
    """A transient metadata failure warns once, then a successful result is cached."""
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter, cluster="my_cluster")
    # Restore the real probe because the module fixture stubs it for other tests.
    mocker.patch.object(
        ClickhouseEngineAdapter,
        "_has_replicated_database",
        _HAS_REPLICATED_DATABASE_PROPERTY,
    )

    fetchone = mocker.patch.object(adapter, "fetchone", side_effect=metadata_results)
    caplog.set_level("WARNING", logger="sqlmesh.core.engine_adapter.clickhouse")
    caplog.clear()

    adapter.drop_table(target)
    assert [record.getMessage() for record in caplog.records] == [expected_diagnostic]

    adapter.drop_table(target)
    adapter.drop_table(target)
    assert [record.getMessage() for record in caplog.records] == [expected_diagnostic]

    target_sql = '"replicated_db"."t"' if "." in target else '"t"'
    assert to_sql_calls(adapter) == [
        f'DROP TABLE IF EXISTS {target_sql} ON CLUSTER "my_cluster"',
        f"DROP TABLE IF EXISTS {target_sql}",
        f"DROP TABLE IF EXISTS {target_sql}",
    ]
    assert fetchone.call_count == len(metadata_results)


def test_on_cluster_suppressed_for_replicated_object_ddl(
    make_mocked_engine_adapter: t.Callable, mocker
):
    """Per-site rendering: the same statement against Atomic and Replicated targets."""
    adapter = _on_cluster_adapter(
        make_mocked_engine_adapter, mocker, {"a_db": "Atomic", "r_db": "Replicated"}
    )

    adapter.delete_from(exp.to_table("a_db.t"), "x = 1")
    adapter.delete_from(exp.to_table("r_db.t"), "x = 1")
    adapter.drop_table("a_db.t")
    adapter.drop_table("r_db.t")
    adapter._create_table_like("a_db.copy", "a_db.t", exists=False)
    adapter._create_table_like("r_db.copy", "r_db.t", exists=False)

    assert to_sql_calls(adapter) == [
        'DELETE FROM "a_db"."t" ON CLUSTER "my_cluster" WHERE "x" = 1',
        'DELETE FROM "r_db"."t" WHERE "x" = 1',
        'DROP TABLE IF EXISTS "a_db"."t" ON CLUSTER "my_cluster"',
        'DROP TABLE IF EXISTS "r_db"."t"',
        # The doubled space is pre-existing: _on_cluster_sql renders a padded clause.
        'CREATE TABLE "a_db"."copy" ON CLUSTER "my_cluster"  AS "a_db"."t"',
        'CREATE TABLE "r_db"."copy" AS "r_db"."t"',
    ]


def test_on_cluster_suppressed_for_replicated_create_table_and_view(
    make_mocked_engine_adapter: t.Callable, mocker
):
    """Covers the two shared-code property builders, which get their target from base."""
    adapter = _on_cluster_adapter(
        make_mocked_engine_adapter, mocker, {"a_db": "Atomic", "r_db": "Replicated"}
    )
    columns_to_types = {"id": exp.DataType.build("UInt64", dialect="clickhouse")}

    adapter.create_table("a_db.t", columns_to_types)
    adapter.create_table("r_db.t", columns_to_types)
    adapter.create_view("a_db.v", parse_one("SELECT 1 AS id"))
    adapter.create_view("r_db.v", parse_one("SELECT 1 AS id"))

    calls = to_sql_calls(adapter)
    assert 'ON CLUSTER "my_cluster"' in calls[0]
    assert "ON CLUSTER" not in calls[1]
    assert 'ON CLUSTER "my_cluster"' in calls[2]
    assert "ON CLUSTER" not in calls[3]


def test_on_cluster_suppressed_for_replicated_comments(
    make_mocked_engine_adapter: t.Callable, mocker
):
    adapter = _on_cluster_adapter(
        make_mocked_engine_adapter, mocker, {"a_db": "Atomic", "r_db": "Replicated"}
    )

    assert 'ON CLUSTER "my_cluster"' in adapter._build_create_comment_table_exp(
        exp.to_table("a_db.t"), "hi", "TABLE"
    )
    assert "ON CLUSTER" not in adapter._build_create_comment_table_exp(
        exp.to_table("r_db.t"), "hi", "TABLE"
    )
    assert 'ON CLUSTER "my_cluster"' in adapter._build_create_comment_column_exp(
        exp.to_table("a_db.t"), "id", "hi"
    )
    assert "ON CLUSTER" not in adapter._build_create_comment_column_exp(
        exp.to_table("r_db.t"), "id", "hi"
    )


def test_database_ddl_is_always_on_cluster(make_mocked_engine_adapter: t.Callable, mocker):
    """Carve-out. Creating or dropping the database itself is never Keeper-propagated.

    `CREATE DATABASE` is how a `Replicated` database comes into existence, so there is no
    engine to consult, and a database's own DDL log cannot propagate its own removal.
    """
    adapter = _on_cluster_adapter(make_mocked_engine_adapter, mocker, {"r_db": "Replicated"})

    adapter.create_schema("r_db")
    adapter.drop_schema("r_db")

    for call in to_sql_calls(adapter):
        assert 'ON CLUSTER "my_cluster"' in call, call


def test_alter_table_decides_on_cluster_per_expression(
    make_mocked_engine_adapter: t.Callable, mocker
):
    """One call can carry alters against both kinds of database; it cannot be hoisted."""
    adapter = _on_cluster_adapter(
        make_mocked_engine_adapter, mocker, {"a_db": "Atomic", "r_db": "Replicated"}
    )

    adapter.alter_table(
        [
            parse_one("ALTER TABLE a_db.t ADD COLUMN x UInt64", dialect="clickhouse").assert_is(
                exp.Alter
            ),
            parse_one("ALTER TABLE r_db.t ADD COLUMN x UInt64", dialect="clickhouse").assert_is(
                exp.Alter
            ),
        ]
    )

    calls = to_sql_calls(adapter)
    assert 'ON CLUSTER "my_cluster"' in calls[0]
    assert "ON CLUSTER" not in calls[1]


@pytest.mark.parametrize("cluster", [None, "my_cluster"])
@pytest.mark.parametrize("database_engine", ["Atomic", "Replicated"])
@pytest.mark.parametrize("operation", ["drop", "replace", "both"])
def test_alter_partition_keeps_on_cluster(
    make_mocked_engine_adapter: t.Callable, mocker, cluster, database_engine, operation
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter, cluster=cluster)
    mocker.patch.object(ClickhouseEngineAdapter, "_has_replicated_database", True)
    mocker.patch.object(ClickhouseEngineAdapter, "_database_engine", return_value=database_engine)

    # Use the same AST builder as incremental partition overwrites.
    alter = adapter._build_alter_partition_exp(
        exp.to_table("my_db.target"),
        exp.to_table("my_db.source"),
        {"1"} if operation in ("replace", "both") else set(),
        {"2"} if operation in ("drop", "both") else set(),
    )
    adapter.alter_table([alter])

    actions = []
    if operation in ("replace", "both"):
        actions.append('REPLACE PARTITION ID \'1\' FROM "my_db"."source"')
    if operation in ("drop", "both"):
        actions.append("DROP PARTITION ID '2'")
    cluster_sql = ' ON CLUSTER "my_cluster"' if cluster else ""
    assert to_sql_calls(adapter) == [
        f'ALTER TABLE "my_db"."target"{cluster_sql} {", ".join(actions)}'
    ]


def test_cross_engine_rename_and_exchange_are_refused(
    make_mocked_engine_adapter: t.Callable, mocker
):
    """A single statement cannot be both cluster-wide and Keeper-propagated."""
    adapter = _on_cluster_adapter(
        make_mocked_engine_adapter, mocker, {"a_db": "Atomic", "r_db": "Replicated"}
    )

    with pytest.raises(SQLMeshError, match="RENAME TABLE between a Replicated database"):
        adapter._rename_table("a_db.t", "r_db.t")

    with pytest.raises(SQLMeshError, match="EXCHANGE TABLES between a Replicated database"):
        adapter._exchange_tables("a_db.t", "r_db.t")


def test_creating_a_database_invalidates_the_engine_cache(
    make_mocked_engine_adapter: t.Callable, mocker
):
    """A database that resolved as absent may exist, with an engine, after CREATE."""
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter, cluster="my_cluster")
    adapter.__dict__["_has_replicated_database"] = True
    adapter._database_engine_cache["new_db"] = None

    adapter.create_schema("new_db")

    assert "new_db" not in adapter._database_engine_cache
    assert "_has_replicated_database" not in adapter.__dict__


def test_clickhouse_datalake_catalog_mapping_config_is_forwarded():
    from sqlmesh.core.config.connection import ClickhouseConnectionConfig

    mapping = {"lake": "iceberg"}
    config = ClickhouseConnectionConfig(
        host="localhost", username="user", datalake_catalog_mapping=mapping
    )

    assert config._extra_engine_config["datalake_catalog_mapping"] == mapping


@pytest.mark.parametrize(
    "mapping",
    [
        {"": "iceberg"},
        {"lake.schema": "iceberg"},
        {"lake": ""},
        {"lake": "iceberg.db"},
    ],
)
def test_clickhouse_datalake_catalog_mapping_rejects_invalid_identifiers(
    mapping: t.Dict[str, str],
):
    from sqlmesh.core.config.connection import ClickhouseConnectionConfig
    from sqlmesh.utils.errors import ConfigError

    with pytest.raises(ConfigError, match="datalake_catalog_mapping"):
        ClickhouseConnectionConfig(
            host="localhost", username="user", datalake_catalog_mapping=mapping
        )


@pytest.mark.parametrize("inject_catalog", [False, True])
@pytest.mark.parametrize(
    "query_sql, expected_sql",
    [
        (
            "SELECT e.id FROM lake.source.events AS e",
            'SELECT "e"."id" FROM "iceberg"."source.events" AS "e"',
        ),
        (
            "SELECT lake.source.events.id FROM lake.source.events",
            'SELECT "iceberg"."source.events"."id" FROM "iceberg"."source.events"',
        ),
        (
            "WITH events AS (SELECT id FROM lake.source.events) "
            "SELECT id FROM events UNION ALL SELECT id FROM lake.source.other",
            'WITH "events" AS (SELECT "id" FROM "iceberg"."source.events") '
            'SELECT "id" FROM "events" UNION ALL SELECT "id" FROM '
            '"iceberg"."source.other"',
        ),
        (
            "SELECT nested.id FROM (SELECT id FROM lake.source.events) AS nested",
            'SELECT "nested"."id" FROM (SELECT "id" FROM "iceberg"."source.events") AS "nested"',
        ),
        (
            "SELECT lake.source.events.* FROM lake.source.events",
            'SELECT "iceberg"."source.events".* FROM "iceberg"."source.events"',
        ),
    ],
)
def test_clickhouse_datalake_mapping_rewrites_direct_query_sources(
    make_mocked_engine_adapter: t.Callable,
    inject_catalog: bool,
    query_sql: str,
    expected_sql: str,
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    if inject_catalog:
        adapter.inject_virtual_catalog("clickhouse_gw")

    query = parse_one(query_sql, dialect="clickhouse")
    original = query.copy()
    adapter.fetchall(query, quote_identifiers=True)

    assert to_sql_calls(adapter) == [expected_sql]
    assert query == original


@pytest.mark.parametrize(
    ("target", "target_alias", "predicate_sql", "expected_sql"),
    [
        (
            "db.target",
            None,
            "id IN (SELECT id FROM lake.analytics.events)",
            'DELETE FROM "db"."target" WHERE "id" IN '
            '(SELECT "id" FROM "iceberg"."analytics.events")',
        ),
        (
            "lake.analytics.target",
            None,
            "id IN (SELECT id FROM lake.analytics.events)",
            'DELETE FROM "lake"."analytics"."target" WHERE "id" IN '
            '(SELECT "id" FROM "iceberg"."analytics.events")',
        ),
        (
            "db.target",
            None,
            "id IN (SELECT id FROM lake.analytics.events "
            "UNION ALL SELECT id FROM lake.analytics.archive)",
            'DELETE FROM "db"."target" WHERE "id" IN '
            '(SELECT "id" FROM "iceberg"."analytics.events" UNION ALL '
            'SELECT "id" FROM "iceberg"."analytics.archive")',
        ),
        (
            "db.target",
            None,
            "id IN (SELECT nested.id FROM (SELECT id FROM lake.analytics.events) AS nested)",
            'DELETE FROM "db"."target" WHERE "id" IN '
            '(SELECT "nested"."id" FROM (SELECT "id" FROM '
            '"iceberg"."analytics.events") AS "nested")',
        ),
        (
            "db.target",
            "lake",
            "EXISTS (SELECT lake.analytics.events.id FROM lake.analytics.events)",
            'DELETE FROM "db"."target" AS "lake" WHERE EXISTS(SELECT '
            '"iceberg"."analytics.events"."id" FROM "iceberg"."analytics.events")',
        ),
        (
            "db.target",
            "lake",
            "EXISTS (SELECT lake.payload.user.id FROM lake.analytics.events AS lake)",
            'DELETE FROM "db"."target" AS "lake" WHERE EXISTS(SELECT '
            '"lake"."payload"."user"."id" FROM "iceberg"."analytics.events" AS "lake")',
        ),
    ],
)
def test_clickhouse_datalake_mapping_rewrites_delete_subquery_sources(
    make_mocked_engine_adapter: t.Callable,
    target: str,
    target_alias: t.Optional[str],
    predicate_sql: str,
    expected_sql: str,
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    predicate = parse_one(predicate_sql, dialect="clickhouse")
    original_predicate = predicate.copy()
    delete_target = exp.to_table(target)
    if target_alias:
        delete_target.set("alias", exp.TableAlias(this=exp.to_identifier(target_alias)))

    adapter.delete_from(delete_target, predicate)

    assert to_sql_calls(adapter) == [expected_sql]
    assert predicate == original_predicate


def test_clickhouse_datalake_mapping_leaves_raw_delete_sql_unchanged(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    statement = "DELETE FROM db.target WHERE id IN (SELECT id FROM lake.analytics.events)"

    adapter.execute(statement)

    assert to_sql_calls(adapter) == [statement]


@pytest.mark.parametrize("mapping", [{}, {"lake": "iceberg"}])
def test_clickhouse_datalake_mapping_preserves_unmapped_foreign_read_catalogs(
    make_mocked_engine_adapter: t.Callable, mapping: t.Dict[str, str]
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter, datalake_catalog_mapping=mapping)
    adapter.inject_virtual_catalog("clickhouse_gw")
    query = parse_one(
        "SELECT foreign_catalog.source.events.id FROM foreign_catalog.source.events",
        dialect="clickhouse",
    )
    original = query.copy()

    adapter.fetchall(query, quote_identifiers=True)

    assert to_sql_calls(adapter) == [
        'SELECT "foreign_catalog"."source"."events"."id" FROM "foreign_catalog"."source"."events"'
    ]
    assert query == original


@pytest.mark.parametrize("fetch_method", ["fetchall", "fetchdf"])
def test_clickhouse_datalake_mapping_leaves_raw_sql_strings_unchanged(
    make_mocked_engine_adapter: t.Callable, fetch_method: str
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    query = "SELECT id, value FROM lake.analytics.events ORDER BY id"

    if fetch_method == "fetchall":
        adapter.fetchall(query)
        adapter.cursor.execute.assert_called_once_with(query)
    else:
        import pandas as pd

        adapter.cursor.client.query_df.return_value = pd.DataFrame()
        adapter.fetchdf(query)
        adapter.cursor.client.query_df.assert_called_once_with(query, use_extended_dtypes=True)


@pytest.mark.parametrize("inject_catalog", [False, True])
def test_clickhouse_datalake_mapping_rewrites_insert_select_source(
    make_mocked_engine_adapter: t.Callable, inject_catalog: bool
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    if inject_catalog:
        adapter.inject_virtual_catalog("clickhouse_gw")
    target = "lake.analytics.target"
    statement = parse_one(
        f"INSERT INTO {target} (id) SELECT lake.source.events.id FROM lake.source.events",
        dialect="clickhouse",
    )
    original = statement.copy()

    adapter.execute(statement)

    assert to_sql_calls(adapter) == [
        'INSERT INTO "lake"."analytics"."target" ("id") '
        'SELECT "iceberg"."source.events"."id" FROM "iceberg"."source.events"'
    ]
    assert statement == original


def test_clickhouse_insert_values_keeps_generic_virtual_catalog_rendering(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    adapter.inject_virtual_catalog("clickhouse_gw")
    statement = parse_one(
        "INSERT INTO __clickhouse_gw__.analytics.target (id) VALUES (1)",
        dialect="clickhouse",
    )
    original = statement.copy()

    adapter.execute(statement)

    assert to_sql_calls(adapter) == ['INSERT INTO "analytics"."target" ("id") VALUES ((1))']
    assert statement == original


@pytest.mark.parametrize("inject_catalog", [False, True])
@pytest.mark.parametrize("operation", ["ctas", "insert", "replace"])
def test_clickhouse_datalake_mapping_rewrites_materialized_query_sources(
    make_mocked_engine_adapter: t.Callable, inject_catalog: bool, operation: str
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    if inject_catalog:
        adapter.inject_virtual_catalog("clickhouse_gw")
    target = "__clickhouse_gw__.analytics.target" if inject_catalog else "analytics.target"
    query = parse_one("SELECT lake.source.events.id FROM lake.source.events", dialect="clickhouse")
    original = query.copy()
    columns_to_types = {"id": exp.DataType.build("Int64", dialect="clickhouse")}

    if operation == "ctas":
        adapter.ctas(target, query, columns_to_types)
    elif operation == "insert":
        adapter.insert_append(target, query, columns_to_types, track_rows_processed=False)
    else:
        adapter.get_data_object = lambda *args, **kwargs: None  # type: ignore[method-assign]
        adapter.replace_query(target, query, columns_to_types)

    rendered = "\n".join(to_sql_calls(adapter))
    assert '"iceberg"."source.events"' in rendered
    assert '"lake"."source"."events"' not in rendered
    assert query == original


@pytest.mark.parametrize(
    "alias,virtual_catalog",
    [
        ("t", None),
        ("lake", None),
        ("t", "t"),
        ("__clickhouse_gw__", None),
    ],
)
def test_clickhouse_datalake_mapping_preserves_nested_fields_qualified_by_alias(
    make_mocked_engine_adapter: t.Callable,
    alias: str,
    virtual_catalog: t.Optional[str],
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter,
        virtual_catalog=virtual_catalog,
        datalake_catalog_mapping={"lake": "iceberg"},
    )
    adapter.inject_virtual_catalog("clickhouse_gw")
    query = parse_one(
        f"SELECT {alias}.payload.user.id FROM db.src AS {alias}", dialect="clickhouse"
    )
    original = query.copy()

    adapter.insert_append(
        "analytics.target",
        query,
        {"id": exp.DataType.build("Int64", dialect="clickhouse")},
        track_rows_processed=False,
    )

    assert any(
        f'SELECT "{alias}"."payload"."user"."id" FROM "db"."src" AS "{alias}"' in call
        for call in to_sql_calls(adapter)
    )
    assert query == original


@pytest.mark.parametrize(
    "virtual_catalog,alias",
    [
        ("t", "t"),
        ("__clickhouse_gw__", "__clickhouse_gw__"),
    ],
)
def test_clickhouse_virtual_catalog_keeps_direct_read_alias_nested_fields(
    make_mocked_engine_adapter: t.Callable,
    virtual_catalog: str,
    alias: str,
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter,
        virtual_catalog=virtual_catalog,
        datalake_catalog_mapping={"lake": "iceberg"},
    )
    query = parse_one(
        f"SELECT {alias}.payload.user.id FROM db.src AS {alias}", dialect="clickhouse"
    )
    original = query.copy()

    adapter.fetchall(query, quote_identifiers=True)

    assert to_sql_calls(adapter) == [
        f'SELECT "{alias}"."payload"."user"."id" FROM "db"."src" AS "{alias}"'
    ]
    assert query == original


@pytest.mark.parametrize(
    "query_sql,expected_sql",
    [
        (
            "WITH t AS (SELECT payload FROM db.src) SELECT t.payload.user.id FROM t",
            'INSERT INTO "analytics"."target" ("id") WITH "t" AS '
            '(SELECT "payload" FROM "db"."src") SELECT '
            '"t"."payload"."user"."id" FROM "t"',
        ),
        (
            "SELECT sub.payload.user.id FROM (SELECT payload FROM db.src) AS sub",
            'INSERT INTO "analytics"."target" ("id") SELECT '
            '"sub"."payload"."user"."id" FROM '
            '(SELECT "payload" FROM "db"."src") AS "sub"',
        ),
        (
            "SELECT t.payload.user.id FROM db.src AS t WHERE EXISTS ("
            "SELECT 1 FROM db.other WHERE t.payload.user.id = 1)",
            'INSERT INTO "analytics"."target" ("id") SELECT '
            '"t"."payload"."user"."id" FROM "db"."src" AS "t" '
            'WHERE EXISTS(SELECT 1 FROM "db"."other" WHERE '
            '"t"."payload"."user"."id" = 1)',
        ),
        (
            "SELECT lake.source.events.id FROM lake.source.events WHERE EXISTS ("
            "SELECT 1 FROM db.src AS lake WHERE lake.payload.user.id = 1)",
            'INSERT INTO "analytics"."target" ("id") SELECT '
            '"iceberg"."source.events"."id" FROM "iceberg"."source.events" '
            'WHERE EXISTS(SELECT 1 FROM "db"."src" AS "lake" WHERE '
            '"lake"."payload"."user"."id" = 1)',
        ),
        (
            "SELECT lake.id FROM db.src AS lake WHERE EXISTS ("
            "SELECT lake.source.events.id FROM lake.source.events)",
            'INSERT INTO "analytics"."target" ("id") SELECT "lake"."id" '
            'FROM "db"."src" AS "lake" WHERE EXISTS(SELECT '
            '"iceberg"."source.events"."id" FROM "iceberg"."source.events")',
        ),
        (
            "SELECT payload.user.event.id FROM db.src",
            'INSERT INTO "analytics"."target" ("id") SELECT '
            '"payload"."user"."event"."id" FROM "db"."src"',
        ),
    ],
)
def test_clickhouse_datalake_mapping_resolves_nested_paths_in_query_scope(
    make_mocked_engine_adapter: t.Callable, query_sql: str, expected_sql: str
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    query = parse_one(query_sql, dialect="clickhouse")
    original = query.copy()

    adapter.insert_append(
        "analytics.target",
        query,
        {"id": exp.DataType.build("Int64", dialect="clickhouse")},
        track_rows_processed=False,
    )

    assert to_sql_calls(adapter) == [expected_sql]
    assert query == original


@pytest.mark.parametrize("operation", ["insert", "ctas", "replace", "view"])
def test_clickhouse_datalake_mapping_rejects_unconfigured_write_sources(
    make_mocked_engine_adapter: t.Callable, operation: str
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    query = parse_one("SELECT id FROM foreign_catalog.source.events", dialect="clickhouse")
    columns_to_types = {"id": exp.DataType.build("Int64", dialect="clickhouse")}

    with pytest.raises(SQLMeshError, match="Provided catalog: foreign_catalog"):
        if operation == "insert":
            adapter.insert_append(
                "analytics.target", query, columns_to_types, track_rows_processed=False
            )
        elif operation == "ctas":
            adapter.ctas("analytics.target", query, columns_to_types)
        elif operation == "replace":
            adapter.get_data_object = lambda *args, **kwargs: None  # type: ignore[method-assign]
            adapter.replace_query("analytics.target", query, columns_to_types)
        else:
            adapter.create_view("analytics.target", query)


def test_clickhouse_datalake_mapping_rejects_foreign_write_source_when_virtual_catalog_exists(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    adapter.inject_virtual_catalog("clickhouse_gw")
    query = parse_one("SELECT id FROM foreign_catalog.source.events", dialect="clickhouse")

    with pytest.raises(SQLMeshError, match="Provided catalog: foreign_catalog"):
        adapter._get_source_queries(query, None, "analytics.target")


def test_clickhouse_without_mapping_or_virtual_catalog_preserves_query_source(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(ClickhouseEngineAdapter)
    query = parse_one("SELECT id FROM foreign_catalog.source.events", dialect="clickhouse")
    original = query.copy()

    source_queries = adapter._get_source_queries(query, None, "analytics.target")

    assert source_queries[0].query_factory() == original
    assert query == original


def test_clickhouse_datalake_mapping_gives_virtual_catalog_precedence_over_mapping_key(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter,
        virtual_catalog="css_data",
        datalake_catalog_mapping={"css_data": "iceberg"},
    )
    adapter.inject_virtual_catalog("clickhouse_gw")
    query = parse_one("SELECT id FROM css_data.source.events", dialect="clickhouse")

    source_queries = adapter._get_source_queries(query, None, "analytics.target")
    rendered = adapter._to_sql(source_queries[0].query_factory())

    assert rendered == 'SELECT "id" FROM "source"."events"'


def test_clickhouse_datalake_mapping_rewrites_create_view_query_source(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    query = parse_one("SELECT id FROM lake.source.events", dialect="clickhouse")
    original = query.copy()

    adapter.create_view("analytics.events_view", query)

    assert any('"iceberg"."source.events"' in call for call in to_sql_calls(adapter))
    assert query == original


def test_clickhouse_datalake_mapping_does_not_bypass_injected_create_view_catalog_validation(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter, datalake_catalog_mapping={"lake": "iceberg"}
    )
    adapter.inject_virtual_catalog("clickhouse_gw")
    query = parse_one("SELECT id FROM lake.source.events", dialect="clickhouse")
    original = query.copy()

    with pytest.raises(
        SQLMeshError,
        match="requires that all catalog operations be against a single catalog: __clickhouse_gw__",
    ):
        adapter.create_view("analytics.events_view", query)

    assert to_sql_calls(adapter) == []
    assert query == original


@pytest.mark.parametrize("mapping", [{}, {"configured_catalog": "iceberg"}])
def test_virtual_catalog_execute_uses_configured_catalog_fallback(
    make_mocked_engine_adapter: t.Callable, mapping: t.Dict[str, str]
):
    adapter = make_mocked_engine_adapter(
        ClickhouseEngineAdapter,
        virtual_catalog="configured_catalog",
        datalake_catalog_mapping=mapping,
    )
    query = parse_one(
        "SELECT configured_catalog.mydb.source.id, other_catalog.otherdb.source.id, "
        "'configured_catalog.literal' FROM configured_catalog.mydb.source "
        "JOIN other_catalog.otherdb.source ON configured_catalog.mydb.source.id = "
        "other_catalog.otherdb.source.id",
        dialect="clickhouse",
    )
    original = query.copy()

    adapter.execute(query)

    assert to_sql_calls(adapter) == [
        'SELECT "mydb"."source"."id", "other_catalog"."otherdb"."source"."id", '
        '\'configured_catalog.literal\' FROM "mydb"."source" JOIN '
        '"other_catalog"."otherdb"."source" ON "mydb"."source"."id" = '
        '"other_catalog"."otherdb"."source"."id"'
    ]
    assert query == original
