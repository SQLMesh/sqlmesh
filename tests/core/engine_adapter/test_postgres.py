import re
import typing as t
from datetime import date
from decimal import Decimal

import numpy as np  # noqa: TID253
import pandas as pd  # noqa: TID253
import pytest
from pytest_mock import MockFixture
from pytest_mock.plugin import MockerFixture
from sqlglot import exp, parse_one
from sqlglot.helper import ensure_list

from sqlmesh.core.engine_adapter import PostgresEngineAdapter
from sqlmesh.utils.errors import SQLMeshError
from tests.core.engine_adapter import to_sql_calls

pytestmark = [pytest.mark.engine, pytest.mark.postgres]


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        (
            {
                "schema_name": "test_schema",
            },
            'DROP SCHEMA IF EXISTS "test_schema"',
        ),
        (
            {
                "schema_name": "test_schema",
                "ignore_if_not_exists": False,
            },
            'DROP SCHEMA "test_schema"',
        ),
        (
            {
                "schema_name": "test_schema",
                "cascade": True,
            },
            'DROP SCHEMA IF EXISTS "test_schema" CASCADE',
        ),
        (
            {
                "schema_name": "test_schema",
                "cascade": True,
                "ignore_if_not_exists": False,
            },
            'DROP SCHEMA "test_schema" CASCADE',
        ),
    ],
)
def test_drop_schema(kwargs, expected, make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)

    adapter.drop_schema(**kwargs)

    assert to_sql_calls(adapter) == ensure_list(expected)


def test_drop_schema_with_catalog(make_mocked_engine_adapter: t.Callable, mocker: MockFixture):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)

    adapter.get_current_catalog = mocker.MagicMock(return_value="other_catalog")

    with pytest.raises(
        SQLMeshError, match="requires that all catalog operations be against a single catalog"
    ):
        adapter.drop_schema("test_catalog.test_schema")


def test_comments(make_mocked_engine_adapter: t.Callable, mocker: MockerFixture):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)

    adapter.create_table(
        "test_table",
        {"a": exp.DataType.build("INT"), "b": exp.DataType.build("INT")},
        table_description="\\",
        column_descriptions={"a": "\\"},
    )

    sql_calls = to_sql_calls(adapter)
    assert sql_calls == [
        'CREATE TABLE IF NOT EXISTS "test_table" ("a" INT, "b" INT)',
        """COMMENT ON TABLE "test_table" IS '\\'""",
        """COMMENT ON COLUMN "test_table"."a" IS '\\'""",
    ]


def test_create_table_like(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)

    adapter.create_table_like("target_table", "source_table")
    adapter.cursor.execute.assert_called_once_with(
        'CREATE TABLE IF NOT EXISTS "target_table" (LIKE "source_table" INCLUDING ALL)'
    )


def test_merge_version_gte_15(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    adapter.server_version = (15, 0)

    adapter.merge(
        target_table="target",
        source_table=t.cast(exp.Select, parse_one('SELECT "ID", ts, val FROM source')),
        target_columns_to_types={
            "ID": exp.DataType.build("int"),
            "ts": exp.DataType.build("timestamp"),
            "val": exp.DataType.build("int"),
        },
        unique_key=[exp.to_identifier("ID", quoted=True)],
    )

    sql_calls = to_sql_calls(adapter)
    assert sql_calls == [
        """MERGE INTO "target" AS "__MERGE_TARGET__" USING (SELECT "ID", "ts", "val" FROM "source") AS "__MERGE_SOURCE__" ON "__MERGE_TARGET__"."ID" = "__MERGE_SOURCE__"."ID" WHEN MATCHED THEN UPDATE SET "ID" = "__MERGE_SOURCE__"."ID", "ts" = "__MERGE_SOURCE__"."ts", "val" = "__MERGE_SOURCE__"."val" WHEN NOT MATCHED THEN INSERT ("ID", "ts", "val") VALUES ("__MERGE_SOURCE__"."ID", "__MERGE_SOURCE__"."ts", "__MERGE_SOURCE__"."val")"""
    ]


def test_merge_version_lt_15(
    make_mocked_engine_adapter: t.Callable, make_temp_table_name: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    adapter.server_version = (14, 0)

    temp_table_mock = mocker.patch(
        "sqlmesh.core.engine_adapter.postgres.PostgresEngineAdapter._get_temp_table"
    )
    table_name = "test"
    temp_table_id = "abcdefgh"
    temp_table_mock.return_value = make_temp_table_name(table_name, temp_table_id)

    adapter.merge(
        target_table="target",
        source_table=t.cast(exp.Select, parse_one('SELECT "ID", ts, val FROM source')),
        target_columns_to_types={
            "ID": exp.DataType.build("int"),
            "ts": exp.DataType.build("timestamp"),
            "val": exp.DataType.build("int"),
        },
        unique_key=[exp.to_identifier("ID", quoted=True)],
    )

    sql_calls = to_sql_calls(adapter)
    assert sql_calls == [
        'CREATE TABLE "__temp_test_abcdefgh" AS SELECT CAST("ID" AS INT) AS "ID", CAST("ts" AS TIMESTAMP) AS "ts", CAST("val" AS INT) AS "val" FROM (SELECT "ID", "ts", "val" FROM "source") AS "_subquery"',
        'DELETE FROM "target" WHERE "ID" IN (SELECT "ID" FROM "__temp_test_abcdefgh")',
        'INSERT INTO "target" ("ID", "ts", "val") SELECT DISTINCT ON ("ID") "ID", "ts", "val" FROM "__temp_test_abcdefgh"',
        'DROP TABLE IF EXISTS "__temp_test_abcdefgh"',
    ]


def test_alter_table_drop_column_cascade(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)

    current_table_name = "test_table"
    target_table_name = "target_table"

    def table_columns(table_name: str) -> t.Dict[str, exp.DataType]:
        if table_name == current_table_name:
            return {"id": exp.DataType.build("int"), "test_column": exp.DataType.build("int")}
        return {"id": exp.DataType.build("int")}

    adapter.columns = table_columns

    adapter.alter_table(adapter.get_alter_operations(current_table_name, target_table_name))
    assert to_sql_calls(adapter) == [
        'ALTER TABLE "test_table" DROP COLUMN "test_column" CASCADE',
    ]


def test_server_version(make_mocked_engine_adapter: t.Callable, mocker: MockerFixture):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)

    fetchone_mock = mocker.patch.object(adapter, "fetchone")
    fetchone_mock.return_value = ("14.0",)
    assert adapter.server_version == (14, 0)

    del adapter.server_version
    fetchone_mock.return_value = ("15.8",)
    assert adapter.server_version == (15, 8)

    del adapter.server_version
    fetchone_mock.return_value = ("15.13 (Debian 15.13-1.pgdg120+1)",)
    assert adapter.server_version == (15, 13)


def _make_psycopg2_like_adapter(make_mocked_engine_adapter: t.Callable) -> PostgresEngineAdapter:
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter, pre_ping=True)
    # psycopg2 has no `begin`: the first statement of a transaction starts it implicitly
    connection = adapter._connection_pool.get()
    del connection.begin
    del connection.cursor.return_value.begin
    del connection.cursor.return_value.commit
    del connection.cursor.return_value.rollback
    return adapter


def _record_autocommit_on_execute(connection: t.Any) -> t.List[t.Tuple[str, bool]]:
    """Records `connection.autocommit` when each statement is executed."""
    executed: t.List[t.Tuple[str, bool]] = []
    connection.cursor.return_value.execute.side_effect = lambda sql, *_, **__: executed.append(
        (sql, connection.autocommit)
    )
    return executed


@pytest.mark.parametrize("autocommit", [False, True])
def test_pre_ping_runs_in_autocommit_mode(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, autocommit: bool
):
    adapter = _make_psycopg2_like_adapter(make_mocked_engine_adapter)
    connection = adapter._connection_pool.get()
    connection.autocommit = autocommit
    executed = _record_autocommit_on_execute(connection)

    adapter.execute("SELECT 'test'")

    # The ping doesn't leave a transaction open, and the previous mode is restored afterwards
    assert executed == [("SELECT 1", True), ("SELECT 'test'", autocommit)]
    assert connection.autocommit is autocommit
    call = mocker.call
    # Same calls as without `pre_ping`, apart from the ping itself
    assert connection.mock_calls == [
        call.cursor(),
        call.cursor().execute("SELECT 1"),
        call.cursor().close(),
        call.cursor(),
        call.cursor().execute("SELECT 'test'"),
        call.commit(),
    ]


def test_pre_ping_failure_closes_the_connection(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = _make_psycopg2_like_adapter(make_mocked_engine_adapter)
    connection = adapter._connection_pool.get()
    connection.autocommit = False
    connection.cursor.return_value.execute.side_effect = [RuntimeError("connection lost"), None]

    adapter.execute("SELECT 'test'")

    call = mocker.call
    assert connection.mock_calls == [
        call.cursor(),
        call.cursor().execute("SELECT 1"),
        call.cursor().close(),
        call.close(),
        call.cursor(),
        call.cursor().execute("SELECT 'test'"),
        call.commit(),
    ]


def test_pre_ping_failure_is_not_masked_by_closed_connection(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = _make_psycopg2_like_adapter(make_mocked_engine_adapter)
    connection = adapter._connection_pool.get()
    connection.autocommit = False
    closed = False

    def execute(*_: t.Any, **__: t.Any) -> None:
        nonlocal closed
        closed = True
        raise RuntimeError("terminating connection due to administrator command")

    def access_autocommit(*value: bool) -> None:
        # Only setting the attribute raises, like psycopg2 does on a closed connection
        if value and closed:
            raise RuntimeError("connection already closed")

    connection.cursor.return_value.execute.side_effect = execute
    type(connection).autocommit = mocker.PropertyMock(
        return_value=False, side_effect=access_autocommit
    )

    with pytest.raises(RuntimeError, match="terminating connection"):
        adapter.ping()

    connection.close.assert_called_once()


def test_ping_falls_back_to_plain_ping_if_autocommit_cannot_be_set(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = _make_psycopg2_like_adapter(make_mocked_engine_adapter)
    connection = adapter._connection_pool.get()

    def access_autocommit(*value: bool) -> bool:
        # psycopg2 raises when `autocommit` is set while a transaction is open on the connection
        if value:
            raise RuntimeError("set_session cannot be used inside a transaction")
        return False

    type(connection).autocommit = mocker.PropertyMock(side_effect=access_autocommit)
    executed = _record_autocommit_on_execute(connection)

    adapter.ping()

    assert executed == [("SELECT 1", False)]
    connection.close.assert_not_called()


def test_pre_ping_keyboard_interrupt_closes_the_connection(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = _make_psycopg2_like_adapter(make_mocked_engine_adapter)
    connection = adapter._connection_pool.get()
    connection.cursor.return_value.execute.side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        adapter.ping()

    connection.close.assert_called_once()


def test_ping_inside_transaction_does_not_toggle_autocommit(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = _make_psycopg2_like_adapter(make_mocked_engine_adapter)
    connection = adapter._connection_pool.get()
    # psycopg2 raises when `autocommit` is set while a transaction is in progress
    autocommit = mocker.PropertyMock(return_value=False)
    type(connection).autocommit = autocommit
    executed = _record_autocommit_on_execute(connection)

    with adapter.transaction():
        # `transaction` pings before it begins, which is the only place `autocommit` is toggled
        autocommit.reset_mock()

        adapter.ping()
        adapter.execute("SELECT 'test'")

    # A set is recorded as a call with the value, a get as a call without arguments
    assert [c for c in autocommit.mock_calls if c.args] == []
    assert [sql for sql, _ in executed] == ["SELECT 1", "SELECT 1", "SELECT 'test'"]
    assert connection.commit.call_count == 1


def test_sync_grants_config(make_mocked_engine_adapter: t.Callable, mocker: MockerFixture):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    relation = exp.to_table("test_schema.test_table", dialect="postgres")
    new_grants_config = {"SELECT": ["user1", "user2"], "INSERT": ["user3"]}

    current_grants = [("SELECT", "old_user"), ("UPDATE", "admin_user")]
    fetchall_mock = mocker.patch.object(adapter, "fetchall", return_value=current_grants)

    adapter.sync_grants_config(relation, new_grants_config)

    fetchall_mock.assert_called_once()
    executed_query = fetchall_mock.call_args[0][0]
    executed_sql = executed_query.sql(dialect="postgres")

    assert executed_sql == (
        "SELECT privilege_type, grantee FROM information_schema.role_table_grants "
        "WHERE table_schema = 'test_schema' AND table_name = 'test_table' "
        "AND grantor = current_role AND grantee <> current_role"
    )

    sql_calls = to_sql_calls(adapter)
    assert len(sql_calls) == 4

    assert 'GRANT SELECT ON "test_schema"."test_table" TO "user1", "user2"' in sql_calls
    assert 'GRANT INSERT ON "test_schema"."test_table" TO "user3"' in sql_calls
    assert 'REVOKE SELECT ON "test_schema"."test_table" FROM "old_user"' in sql_calls
    assert 'REVOKE UPDATE ON "test_schema"."test_table" FROM "admin_user"' in sql_calls


def test_sync_grants_config_with_overlaps(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    relation = exp.to_table("test_schema.test_table", dialect="postgres")
    new_grants_config = {"SELECT": ["user1", "user2", "user3"], "INSERT": ["user2", "user4"]}

    current_grants = [
        ("SELECT", "user1"),
        ("SELECT", "user5"),
        ("INSERT", "user2"),
        ("UPDATE", "user3"),
    ]
    fetchall_mock = mocker.patch.object(adapter, "fetchall", return_value=current_grants)

    adapter.sync_grants_config(relation, new_grants_config)

    fetchall_mock.assert_called_once()
    executed_query = fetchall_mock.call_args[0][0]
    executed_sql = executed_query.sql(dialect="postgres")

    assert executed_sql == (
        "SELECT privilege_type, grantee FROM information_schema.role_table_grants "
        "WHERE table_schema = 'test_schema' AND table_name = 'test_table' "
        "AND grantor = current_role AND grantee <> current_role"
    )

    sql_calls = to_sql_calls(adapter)
    assert len(sql_calls) == 4

    assert 'GRANT SELECT ON "test_schema"."test_table" TO "user2", "user3"' in sql_calls
    assert 'GRANT INSERT ON "test_schema"."test_table" TO "user4"' in sql_calls
    assert 'REVOKE SELECT ON "test_schema"."test_table" FROM "user5"' in sql_calls
    assert 'REVOKE UPDATE ON "test_schema"."test_table" FROM "user3"' in sql_calls


def test_diff_grants_configs(make_mocked_engine_adapter: t.Callable):
    new_grants = {"select": ["USER1", "USER2"], "insert": ["user3"]}
    old_grants = {"SELECT": ["user1", "user4"], "UPDATE": ["user5"]}

    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    additions, removals = adapter._diff_grants_configs(new_grants, old_grants)

    assert additions["select"] == ["USER2"]
    assert additions["insert"] == ["user3"]

    assert removals["SELECT"] == ["user4"]
    assert removals["UPDATE"] == ["user5"]


def test_sync_grants_config_with_default_schema(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    relation = exp.to_table("test_table", dialect="postgres")  # No schema
    new_grants_config = {"SELECT": ["user1"], "INSERT": ["user2"]}

    currrent_grants = [("UPDATE", "old_user")]
    fetchall_mock = mocker.patch.object(adapter, "fetchall", return_value=currrent_grants)
    get_schema_mock = mocker.patch.object(adapter, "_get_current_schema", return_value="public")

    adapter.sync_grants_config(relation, new_grants_config)

    get_schema_mock.assert_called_once()

    fetchall_mock.assert_called_once()
    executed_query = fetchall_mock.call_args[0][0]
    executed_sql = executed_query.sql(dialect="postgres")

    assert executed_sql == (
        "SELECT privilege_type, grantee FROM information_schema.role_table_grants "
        "WHERE table_schema = 'public' AND table_name = 'test_table' "
        "AND grantor = current_role AND grantee <> current_role"
    )


# --------------------------------------------------------------------------------------------
# DataFrame bulk loading via COPY
# --------------------------------------------------------------------------------------------

_NULL_MARKER_RE = re.compile(r"NULL '([^']+)'")


def _capture_copy_calls(adapter: PostgresEngineAdapter) -> t.List[t.Tuple[str, str]]:
    """Records (sql, payload) for every `copy_expert` call; the payload is read at call time."""
    calls: t.List[t.Tuple[str, str]] = []

    def _copy_expert(sql: str, file: t.Any) -> None:
        calls.append((sql, file.read()))

    adapter.cursor.copy_expert.side_effect = _copy_expert
    return calls


@pytest.fixture
def copy_adapter(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
) -> PostgresEngineAdapter:
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    mocker.patch.object(adapter, "table_exists", return_value=False)
    mocker.patch(
        "sqlmesh.core.engine_adapter.postgres.PostgresEngineAdapter._get_temp_table",
        return_value=make_temp_table_name("tbl", "abcdefgh"),
    )
    return adapter


def test_df_copy_chunks_sql_and_payload(copy_adapter: PostgresEngineAdapter):
    calls = _capture_copy_calls(copy_adapter)
    df = pd.DataFrame(
        {
            "a": [1, 2, 3],
            "b": ["x", None, 'q"uote, comma'],
            "c": [1.5, np.nan, 0.1],
            "d": [True, False, True],
            "e": pd.to_datetime(
                ["2020-01-01 00:00:00.123456", None, "1960-01-01 12:00:00"],  # type: ignore
                format="ISO8601",
            ),
        }
    )
    types = {
        "a": exp.DataType.build("int"),
        "b": exp.DataType.build("text"),
        "c": exp.DataType.build("double"),
        "d": exp.DataType.build("boolean"),
        "e": exp.DataType.build("timestamp"),
    }

    copy_adapter.DEFAULT_BATCH_SIZE = 2
    copy_adapter.insert_append("tbl", df, target_columns_to_types=types)

    # One COPY per chunk of `batch_size` rows
    assert len(calls) == 2
    marker = _NULL_MARKER_RE.search(calls[0][0]).group(1)  # type: ignore
    assert len(marker) <= 32  # pandas truncates longer `na_rep` values in float columns
    expected_sql = (
        'COPY "__temp_tbl_abcdefgh" ("a", "b", "c", "d", "e") '
        f"FROM STDIN WITH (FORMAT csv, NULL '{marker}')"
    )
    assert [sql for sql, _ in calls] == [expected_sql, expected_sql]
    assert (
        calls[0][1]
        == f"1,x,1.5,True,2020-01-01 00:00:00.123456\r\n2,{marker},{marker},False,{marker}\r\n"
    )
    assert calls[1][1] == '3,"q""uote, comma",0.1,True,1960-01-01 12:00:00\r\n'

    assert to_sql_calls(copy_adapter) == [
        'CREATE TABLE IF NOT EXISTS "__temp_tbl_abcdefgh" '
        '("a" BIGINT, "b" TEXT, "c" DECIMAL, "d" BOOLEAN, "e" TIMESTAMP)',
        'INSERT INTO "tbl" ("a", "b", "c", "d", "e") '
        'SELECT CAST("a" AS INT) AS "a", CAST("b" AS TEXT) AS "b", CAST("c" AS DOUBLE PRECISION) AS "c", '
        'CAST("d" AS BOOLEAN) AS "d", CAST("e" AS TIMESTAMP) AS "e" FROM "__temp_tbl_abcdefgh"',
        'DROP TABLE IF EXISTS "__temp_tbl_abcdefgh"',
    ]


def test_df_copy_batch_size_zero_is_single_chunk(copy_adapter: PostgresEngineAdapter):
    calls = _capture_copy_calls(copy_adapter)
    df = pd.DataFrame({"a": [1, 2, 3]})
    copy_adapter.DEFAULT_BATCH_SIZE = 0
    copy_adapter.insert_append("tbl", df, target_columns_to_types={"a": exp.DataType.build("int")})
    assert len(calls) == 1
    assert calls[0][1] == "1\r\n2\r\n3\r\n"


def test_df_copy_reorders_columns_and_skips_missing_source_columns(
    copy_adapter: PostgresEngineAdapter,
):
    calls = _capture_copy_calls(copy_adapter)
    df = pd.DataFrame({"b": ["x", "y"], "a": [1, 2], "unused": [9, 9]})
    copy_adapter.insert_append(
        "tbl",
        df,
        target_columns_to_types={
            "a": exp.DataType.build("int"),
            "b": exp.DataType.build("text"),
            "c": exp.DataType.build("int"),
        },
        source_columns=["b", "a"],
    )

    # Only the source columns are copied, in the source order
    assert len(calls) == 1
    assert calls[0][0].startswith('COPY "__temp_tbl_abcdefgh" ("b", "a") FROM STDIN')
    assert calls[0][1] == "x,1\r\ny,2\r\n"
    assert to_sql_calls(copy_adapter)[1] == (
        'INSERT INTO "tbl" ("a", "b", "c") SELECT CAST("a" AS INT) AS "a", CAST("b" AS TEXT) AS "b", '
        'CAST(NULL AS INT) AS "c" FROM "__temp_tbl_abcdefgh"'
    )


def test_df_copy_staging_table_is_created_once(
    copy_adapter: PostgresEngineAdapter, mocker: MockerFixture
):
    calls = _capture_copy_calls(copy_adapter)
    df = pd.DataFrame({"a": [1, 2]})
    source_queries = copy_adapter._df_to_source_queries(
        df, {"a": exp.DataType.build("int")}, 10000, "tbl"
    )
    assert len(source_queries) == 1

    # Once the staging table exists, calling the factory again must not reload the data
    with source_queries[0]:
        pass
    copy_adapter.table_exists.return_value = True  # type: ignore
    with source_queries[0]:
        pass
    assert len(calls) == 1


@pytest.mark.parametrize(
    "df, remove_copy_expert",
    [
        (pd.DataFrame({"a": [1, 2]}), True),  # driver without copy_expert (e.g. pg8000)
        (pd.DataFrame({"a": [{"k": 1}, {"k": 2}]}), False),  # dict values
        (pd.DataFrame({"a": [[1], [2]]}), False),  # list values
        (pd.DataFrame({"a": ["x", 1]}), False),  # mixed str / int
        (pd.DataFrame({"a": [b"x", b"y"]}), False),  # bytes
        (pd.DataFrame({"a": [Decimal("1.5"), Decimal("2")]}), False),  # Decimal
        (pd.DataFrame({"a": [date(2020, 1, 1), date(2020, 1, 2)]}), False),  # date objects
        (pd.DataFrame({"a": pd.Categorical(["x", "y"])}), False),  # unsupported dtype
        (pd.DataFrame({"a": pd.to_timedelta([1, 2], unit="s")}), False),  # unsupported dtype
        (pd.DataFrame({"a": np.array([1, 2], dtype="uint64")}), False),  # may exceed BIGINT
        (
            pd.DataFrame({"a": np.array([1, 2], dtype="float32")}),
            False,
        ),  # repr differs from float64
        (pd.DataFrame({"a": ["x", "\\."]}), False),  # `\.` can end COPY data in CSV format
    ],
)
def test_df_copy_falls_back_to_values(
    copy_adapter: PostgresEngineAdapter, df: pd.DataFrame, remove_copy_expert: bool
):
    if remove_copy_expert:
        del copy_adapter.cursor.copy_expert

    copy_adapter.insert_append("tbl", df, target_columns_to_types={"a": exp.DataType.build("text")})

    if not remove_copy_expert:
        copy_adapter.cursor.copy_expert.assert_not_called()
    sql_calls = to_sql_calls(copy_adapter)
    assert len(sql_calls) == 1
    assert "VALUES" in sql_calls[0]
    assert "__temp_" not in sql_calls[0]


def test_df_copy_falls_back_on_null_marker_collision(
    copy_adapter: PostgresEngineAdapter, mocker: MockerFixture
):
    mocker.patch("sqlmesh.core.engine_adapter.postgres.random_id", return_value="collide")
    marker = "__sqlmesh_null_collide__"
    df = pd.DataFrame({"a": ["x", marker]})

    copy_adapter.insert_append("tbl", df, target_columns_to_types={"a": exp.DataType.build("text")})

    copy_adapter.cursor.copy_expert.assert_not_called()
    sql_calls = to_sql_calls(copy_adapter)
    assert len(sql_calls) == 1
    assert "VALUES" in sql_calls[0]


def test_df_copy_not_used_for_empty_dataframe(copy_adapter: PostgresEngineAdapter):
    # The adapter itself must not create a staging table for an empty DataFrame
    df = pd.DataFrame({"a": pd.Series([], dtype="int64")})
    source_queries = copy_adapter._df_to_source_queries(
        df, {"a": exp.DataType.build("int")}, 10000, "tbl"
    )
    assert source_queries == []
    copy_adapter.cursor.copy_expert.assert_not_called()
    assert to_sql_calls(copy_adapter) == []


def test_df_copy_driver_call_is_isolated_in_copy_df(
    copy_adapter: PostgresEngineAdapter, mocker: MockerFixture
):
    """Only `_copy_df` may touch the driver's COPY API (keeps a psycopg3 migration small)."""
    copy_df = mocker.patch.object(copy_adapter, "_copy_df")
    df = pd.DataFrame({"a": [1, 2]})
    copy_adapter.insert_append("tbl", df, target_columns_to_types={"a": exp.DataType.build("int")})
    copy_df.assert_called_once()
    copy_adapter.cursor.copy_expert.assert_not_called()


def test_temp_table_name_respects_max_identifier_length(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    table = f"sqlmesh__schema.{'x' * 30}__{'y' * 28}"  # 60 character table name
    assert len(exp.to_table(table).name) == 60

    first = adapter._get_temp_table(table)
    second = adapter._get_temp_table(table)

    assert first.db == "sqlmesh__schema"
    for temp in (first, second):
        assert len(temp.name) <= 63
        assert temp.name.startswith("__temp_xxxxxx")  # head of the name is kept
        assert temp.name.rsplit("_", 1)[0].endswith("yyyyyy")  # tail of the name is kept
    assert first.name != second.name  # random suffix keeps names unique
    # Identifier-length validation on DDL must accept the staging name
    adapter._check_identifier_length(exp.Create(this=first, kind="TABLE"))


def test_temp_table_name_unchanged_when_short(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    name = "z" * 47  # 7 prefix + 47 + 1 + 8 suffix == 63
    temp = adapter._get_temp_table(f"s.{name}")
    assert temp.name.startswith(f"__temp_{name}_")
    assert len(temp.name) == 63


class _FakeDbError(Exception):
    def __init__(self, pgcode: t.Optional[str]) -> None:
        super().__init__("boom")
        self.pgcode = pgcode


@pytest.mark.parametrize(
    "pgcode, in_transaction, raises",
    [
        ("25P02", True, False),  # aborted transaction: its rollback removes the staging table
        ("25P02", False, True),
        ("42501", True, True),
        (None, True, True),
    ],
)
def test_drop_copy_staging_table_error_handling(
    copy_adapter: PostgresEngineAdapter,
    mocker: MockerFixture,
    pgcode: t.Optional[str],
    in_transaction: bool,
    raises: bool,
):
    mocker.patch.object(copy_adapter, "drop_table", side_effect=_FakeDbError(pgcode))
    mocker.patch.object(
        type(copy_adapter._connection_pool),
        "is_transaction_active",
        new_callable=mocker.PropertyMock,
        return_value=in_transaction,
    )
    table = exp.to_table("tbl")
    pool = copy_adapter._connection_pool
    if in_transaction:
        pool.set_attribute("transaction_token", object())
    creating_transaction = pool.transaction_token
    if raises:
        with pytest.raises(_FakeDbError):
            copy_adapter._drop_copy_staging_table(table, creating_transaction=creating_transaction)
    else:
        copy_adapter._drop_copy_staging_table(table, creating_transaction=creating_transaction)


def test_df_copy_failure_drops_staging_table_and_reraises(
    copy_adapter: PostgresEngineAdapter, mocker: MockerFixture
):
    mocker.patch.object(copy_adapter, "_copy_df", side_effect=ValueError("copy failed"))
    df = pd.DataFrame({"a": [1, 2]})
    source_queries = copy_adapter._df_to_source_queries(
        df, {"a": exp.DataType.build("int")}, 10000, "tbl"
    )
    # `replace_query` calls the factory outside of `with source_query`, so the factory must clean up
    with pytest.raises(ValueError, match="copy failed"):
        source_queries[0].query_factory()
    assert to_sql_calls(copy_adapter)[-1] == 'DROP TABLE IF EXISTS "__temp_tbl_abcdefgh"'


def test_temp_table_name_respects_max_identifier_length_utf8(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    # CJK: 20 characters * 3 bytes/char = 60 bytes
    cjk_table = f"s.{'界' * 10}__{'世' * 10}"
    first = adapter._get_temp_table(cjk_table)
    second = adapter._get_temp_table(cjk_table)
    for temp in (first, second):
        name_bytes = temp.name.encode("utf-8")
        assert len(name_bytes) <= 63
        assert temp.name.startswith("__temp_界")
        assert temp.name.rsplit("_", 1)[0].endswith("世")
        # Validate that the string is valid UTF-8 and code points are intact
        assert temp.name == name_bytes.decode("utf-8")
        adapter._check_identifier_length(exp.Create(this=temp, kind="TABLE"))
    assert first.name != second.name

    # 4-byte UTF-8 emojis
    emoji_table = f"s.{'🚀' * 16}"
    emoji_temp = adapter._get_temp_table(emoji_table)
    assert len(emoji_temp.name.encode("utf-8")) <= 63
    assert emoji_temp.name.startswith("__temp_🚀")
    assert emoji_temp.name.rsplit("_", 1)[0].endswith("🚀")
    adapter._check_identifier_length(exp.Create(this=emoji_temp, kind="TABLE"))

    # Accented Latin: 35 characters * 2 bytes/char = 70 bytes
    latin_table = f"s.{'é' * 35}"
    latin_temp = adapter._get_temp_table(latin_table)
    assert len(latin_temp.name.encode("utf-8")) <= 63
    assert latin_temp.name.startswith("__temp_é")
    adapter._check_identifier_length(exp.Create(this=latin_temp, kind="TABLE"))


def test_check_identifier_length_utf8_raises(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    # 22 CJK characters = 66 bytes > 63 bytes (even though char length is 22 < 63)
    long_utf8 = "界" * 22
    with pytest.raises(SQLMeshError, match="exceeds Postgres's max identifier limit of 63 bytes"):
        adapter._check_identifier_length(exp.Create(this=exp.to_table(long_utf8), kind="TABLE"))


def test_df_copy_incompatible_target_types_fall_back_to_values(
    copy_adapter: PostgresEngineAdapter,
):
    # BIGINT DataFrame column targeting BOOLEAN
    df_int = pd.DataFrame({"a": [0, 1]})
    copy_adapter.insert_append(
        "tbl",
        df_int,
        target_columns_to_types={"a": exp.DataType.build("boolean", dialect="postgres")},
    )
    copy_adapter.cursor.copy_expert.assert_not_called()
    assert "VALUES" in to_sql_calls(copy_adapter)[-1]

    # Object-dtype integer column targeting BOOLEAN
    df_obj_int = pd.DataFrame({"a": pd.Series([0, 1, None], dtype=object)})
    copy_adapter.insert_append(
        "tbl",
        df_obj_int,
        target_columns_to_types={"a": exp.DataType.build("boolean", dialect="postgres")},
    )
    copy_adapter.cursor.copy_expert.assert_not_called()
    assert "VALUES" in to_sql_calls(copy_adapter)[-1]

    # Huge integer (> 64-bit) staged as NUMERIC targeting BIT(4) or OID falls back to VALUES
    df_huge = pd.DataFrame({"a": pd.Series([2**64, None], dtype=object)})
    copy_adapter.insert_append(
        "tbl",
        df_huge,
        target_columns_to_types={"a": exp.DataType.build("bit(4)", dialect="postgres")},
    )
    copy_adapter.cursor.copy_expert.assert_not_called()
    assert "VALUES" in to_sql_calls(copy_adapter)[-1]

    copy_adapter.insert_append(
        "tbl", df_huge, target_columns_to_types={"a": exp.DataType.build("oid", dialect="postgres")}
    )
    copy_adapter.cursor.copy_expert.assert_not_called()
    assert "VALUES" in to_sql_calls(copy_adapter)[-1]

    # Float64 staged as NUMERIC targeting BIT(4) falls back to VALUES
    df_float = pd.DataFrame({"a": [1.5, 2.5]})
    copy_adapter.insert_append(
        "tbl",
        df_float,
        target_columns_to_types={"a": exp.DataType.build("bit(4)", dialect="postgres")},
    )
    copy_adapter.cursor.copy_expert.assert_not_called()
    assert "VALUES" in to_sql_calls(copy_adapter)[-1]

    # UNKNOWN target type falls back to VALUES
    copy_adapter.insert_append(
        "tbl",
        df_int,
        target_columns_to_types={"a": exp.DataType.build("unknown", dialect="postgres")},
    )
    copy_adapter.cursor.copy_expert.assert_not_called()
    assert "VALUES" in to_sql_calls(copy_adapter)[-1]


def test_df_copy_compatible_object_int_uses_copy(
    copy_adapter: PostgresEngineAdapter,
):
    # Object-dtype integer within 64-bit range targeting BIT(4) stages as BIGINT and uses COPY
    df_obj_int = pd.DataFrame({"a": pd.Series([1, 2, None], dtype=object)})
    copy_adapter.insert_append(
        "tbl",
        df_obj_int,
        target_columns_to_types={"a": exp.DataType.build("bit(4)", dialect="postgres")},
    )
    assert copy_adapter.cursor.copy_expert.call_count == 1
    assert "BIGINT" in to_sql_calls(copy_adapter)[0]


def test_df_copy_transaction_block_encloses_create_and_copy(
    copy_adapter: PostgresEngineAdapter, mocker: MockerFixture
):
    tx_spy = mocker.spy(copy_adapter, "transaction")
    df = pd.DataFrame({"a": [1, 2]})
    source_queries = copy_adapter._df_to_source_queries(
        df, {"a": exp.DataType.build("int", dialect="postgres")}, 10000, "tbl"
    )
    with source_queries[0]:
        pass
    assert tx_spy.call_count >= 1


def test_df_copy_csv_carriage_return_and_newline_quoting(
    copy_adapter: PostgresEngineAdapter,
):
    calls = _capture_copy_calls(copy_adapter)
    df = pd.DataFrame(
        {
            "id": [1, 2, 3, 4],
            "s": ["a\rb", "a\nb", "a\r\nb", "plain"],
        }
    )
    copy_adapter.insert_append(
        "tbl",
        df,
        target_columns_to_types={
            "id": exp.DataType.build("int", dialect="postgres"),
            "s": exp.DataType.build("text", dialect="postgres"),
        },
    )
    assert len(calls) == 1
    assert calls[0][1] == '1,"a\rb"\r\n2,"a\nb"\r\n3,"a\r\nb"\r\n4,plain\r\n'


@pytest.mark.parametrize("json_type", ["json", "jsonb"])
@pytest.mark.parametrize(
    "series, expect_copy",
    [
        (pd.Series([1, 2], dtype="int64"), False),
        (pd.Series([1.5, 2.5], dtype="float64"), False),
        (pd.Series([1, 2, None], dtype=object), False),
        (pd.Series([2**64, None], dtype=object), False),
        (pd.Series([1.5, None], dtype=object), False),
        (pd.Series([True, False], dtype=object), False),
        (pd.Series([True, False, None], dtype=object), False),
        (pd.Series(pd.to_datetime(["2020-01-01", "2020-01-02"])), False),
        (pd.Series(pd.to_datetime(["2020-01-01", "2020-01-02"]).tz_localize("UTC")), False),
        (pd.Series(['{"a": 1}', "[1, 2]", None], dtype=object), True),
        (pd.Series(['{"a": 1}', None], dtype="string"), True),
        (pd.Series([None, None], dtype=object), True),
    ],
)
def test_df_copy_json_and_jsonb_target_types(
    copy_adapter: PostgresEngineAdapter,
    json_type: str,
    series: pd.Series,
    expect_copy: bool,
):
    df = pd.DataFrame({"j": series})
    target_types = {"j": exp.DataType.build(json_type, dialect="postgres")}
    staging_types = copy_adapter._get_copy_staging_columns_to_types(
        df, "__sqlmesh_null_test__", target_types
    )
    if expect_copy:
        assert staging_types == {"j": exp.DataType.build("TEXT", dialect="postgres")}
        copy_adapter.insert_append("tbl", df, target_columns_to_types=target_types)
        assert copy_adapter.cursor.copy_expert.call_count == 1
        assert "__temp_tbl_abcdefgh" in to_sql_calls(copy_adapter)[0]
    else:
        assert staging_types is None
        copy_adapter.insert_append("tbl", df, target_columns_to_types=target_types)
        copy_adapter.cursor.copy_expert.assert_not_called()
        sql_calls = to_sql_calls(copy_adapter)
        assert len(sql_calls) == 1
        assert "VALUES" in sql_calls[0]
        assert "__temp_" not in sql_calls[0]

    # Numpy bool and nullable pandas dtypes also return None from staging type resolution
    for non_text_series in (
        pd.Series([True, False], dtype="bool"),
        pd.Series([True, None], dtype="boolean"),
        pd.Series([1, None], dtype="Int64"),
        pd.Series([1.5, None], dtype="Float64"),
    ):
        assert (
            copy_adapter._get_copy_staging_columns_to_types(
                pd.DataFrame({"j": non_text_series}), "__sqlmesh_null_test__", target_types
            )
            is None
        )


def test_df_high_level_operations_run_in_single_transaction(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
    make_temp_table_name: t.Callable,
):
    from sqlmesh.core.engine_adapter.shared import DataObject, DataObjectType

    df = pd.DataFrame({"id": [1, 2], "val": ["a", "b"]})
    types = {
        "id": exp.DataType.build("int", dialect="postgres"),
        "val": exp.DataType.build("text", dialect="postgres"),
    }

    for op in ("replace_new", "replace_existing", "ctas", "merge_15", "merge_14"):
        adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
        adapter.server_version = (14, 0) if op == "merge_14" else (15, 0)
        mocker.patch.object(adapter, "table_exists", return_value=False)
        mocker.patch(
            "sqlmesh.core.engine_adapter.postgres.PostgresEngineAdapter._get_temp_table",
            side_effect=[
                make_temp_table_name("tbl", "stage123"),
                make_temp_table_name("tbl", "merge123"),
            ],
        )
        if op == "replace_existing":
            mocker.patch.object(
                adapter,
                "get_data_object",
                return_value=DataObject(schema="public", name="tbl", type=DataObjectType.TABLE),
            )

        begin_spy = mocker.spy(adapter._connection_pool, "begin")
        commit_spy = mocker.spy(adapter._connection_pool, "commit")

        def _assert_in_tx(*_args: t.Any, **_kwargs: t.Any) -> None:
            assert adapter._connection_pool.is_transaction_active

        adapter.cursor.copy_expert.side_effect = _assert_in_tx

        if op in ("replace_new", "replace_existing"):
            adapter.replace_query("tbl", df, target_columns_to_types=types)
        elif op == "ctas":
            adapter.ctas("tbl", df, target_columns_to_types=types)
        else:
            adapter.merge(
                "tbl",
                df,
                target_columns_to_types=types,
                unique_key=[exp.to_column("id", quoted=True)],
            )

        # Entire staging CREATE + COPY + target write + staging DROP ran in a single transaction
        assert begin_spy.call_count == 1
        assert commit_spy.call_count == 1
        assert not adapter._connection_pool.is_transaction_active


def test_sql_query_operations_do_not_add_extra_dataframe_transaction(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture
):
    adapter = make_mocked_engine_adapter(PostgresEngineAdapter)
    adapter.server_version = (15, 0)
    query = t.cast(exp.Select, parse_one("SELECT 1 AS id, 'a' AS val"))
    types = {
        "id": exp.DataType.build("int", dialect="postgres"),
        "val": exp.DataType.build("text", dialect="postgres"),
    }

    tx_spy = mocker.spy(adapter, "transaction")
    adapter.merge("tbl", query, target_columns_to_types=types, unique_key=[exp.to_column("id")])
    # Outer DataFrame guard passes condition=False, so only `execute()` enters a transaction
    assert tx_spy.call_args_list[0].kwargs == {"condition": False}

    tx_spy.reset_mock()
    adapter.ctas("tbl", query, target_columns_to_types=types)
    assert tx_spy.call_args_list[0].kwargs == {"condition": False}

    tx_spy.reset_mock()
    adapter.replace_query("tbl", query, target_columns_to_types=types)
    assert tx_spy.call_args_list[0].kwargs == {"condition": False}


def test_drop_copy_staging_table_committed_standalone_aborted_tx(
    copy_adapter: PostgresEngineAdapter, mocker: MockerFixture
):
    df = pd.DataFrame({"a": [1, 2]})
    types = {"a": exp.DataType.build("int", dialect="postgres")}

    # 1. Standalone SourceQuery whose subsequent raw cursor query aborts the implicit tx (25P02):
    # cleanup rolls back the aborted implicit tx, drops the staging table in a committed tx,
    # and lets the caller's original exception propagate unmasked.
    source_queries = copy_adapter._df_to_source_queries(df, types, 10000, "tbl")
    rollback_spy = mocker.spy(copy_adapter._connection_pool, "rollback")
    commit_spy = mocker.spy(copy_adapter._connection_pool, "commit")
    real_drop = copy_adapter.drop_table
    drop_attempts = 0

    def _flaky_drop(table_name: t.Any, *args: t.Any, **kwargs: t.Any) -> None:
        nonlocal drop_attempts
        drop_attempts += 1
        if drop_attempts == 1:
            raise _FakeDbError("25P02")
        real_drop(table_name, *args, **kwargs)

    mocker.patch.object(copy_adapter, "drop_table", side_effect=_flaky_drop)

    with pytest.raises(RuntimeError, match="caller query failed"):
        with source_queries[0]:
            # Commit count is 1 from standalone staging table load
            assert commit_spy.call_count == 1
            assert not copy_adapter._connection_pool.is_transaction_active
            raise RuntimeError("caller query failed")

    assert drop_attempts == 2
    assert rollback_spy.call_count == 1
    assert commit_spy.call_count == 2  # retry drop_table was also committed
    assert to_sql_calls(copy_adapter)[-1] == 'DROP TABLE IF EXISTS "__temp_tbl_abcdefgh"'

    # 2. If the retry drop ALSO fails while an exception is propagating, the caller's original
    # exception is still preserved (never masked).
    source_queries_2 = copy_adapter._df_to_source_queries(df, types, 10000, "tbl")
    mocker.patch.object(copy_adapter, "drop_table", side_effect=_FakeDbError("25P02"))

    with pytest.raises(RuntimeError, match="original failure"):
        with source_queries_2[0]:
            raise RuntimeError("original failure")

    # 3. If no caller exception is propagating and the retry drop fails, the retry error raises.
    source_queries_3 = copy_adapter._df_to_source_queries(df, types, 10000, "tbl")
    with pytest.raises(_FakeDbError):
        with source_queries_3[0]:
            pass


def test_drop_copy_staging_table_non_25p02_does_not_mask_propagating_error(
    copy_adapter: PostgresEngineAdapter, mocker: MockerFixture
):
    """If the connection drops mid-load (OperationalError, pgcode=None), a secondary InterfaceError
    from `drop_table` during `SourceQuery.__exit__` must be logged rather than masking the root error."""

    class _FakeOperationalError(Exception):
        pass

    class _FakeInterfaceError(Exception):
        pass

    df = pd.DataFrame({"a": [1, 2]})
    types = {"a": exp.DataType.build("int", dialect="postgres")}
    source_queries = copy_adapter._df_to_source_queries(df, types, 10000, "tbl")
    mocker.patch.object(
        copy_adapter, "drop_table", side_effect=_FakeInterfaceError("cursor already closed")
    )

    with pytest.raises(_FakeOperationalError, match="SSL connection closed"):
        with source_queries[0]:
            raise _FakeOperationalError("SSL connection closed")


def test_df_ctas_comments_use_savepoint_inside_transaction(
    copy_adapter: PostgresEngineAdapter, mocker: MockerFixture
):
    df = pd.DataFrame({"a": [1, 2]})
    types = {"a": exp.DataType.build("int", dialect="postgres")}
    real_execute = copy_adapter._execute

    def _fail_table_comment(sql: str, *args: t.Any, **kwargs: t.Any) -> None:
        if sql.startswith("COMMENT ON TABLE"):
            raise _FakeDbError("42501")
        real_execute(sql, *args, **kwargs)

    mocker.patch.object(copy_adapter, "_execute", side_effect=_fail_table_comment)
    commit_spy = mocker.spy(copy_adapter._connection_pool, "commit")

    copy_adapter.ctas(
        "tbl",
        df,
        target_columns_to_types=types,
        table_description="tbl comment",
        column_descriptions={"a": "col comment"},
    )

    sql_calls = to_sql_calls(copy_adapter)
    assert "SAVEPOINT _sqlmesh_comment" in sql_calls
    assert "ROLLBACK TO SAVEPOINT _sqlmesh_comment" in sql_calls
    assert "RELEASE SAVEPOINT _sqlmesh_comment" in sql_calls
    assert """COMMENT ON COLUMN "tbl"."a" IS 'col comment'""" in sql_calls
    assert commit_spy.call_count == 1
