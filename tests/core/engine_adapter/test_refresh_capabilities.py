# SPDX-License-Identifier: Apache-2.0
import pytest
from sqlmesh.core.engine_adapter import (
    AthenaEngineAdapter,
    BigQueryEngineAdapter,
    ClickhouseEngineAdapter,
    DatabricksEngineAdapter,
    DorisEngineAdapter,
    DuckDBEngineAdapter,
    FabricEngineAdapter,
    MSSQLEngineAdapter,
    MySQLEngineAdapter,
    PostgresEngineAdapter,
    RedshiftEngineAdapter,
    RisingwaveEngineAdapter,
    SnowflakeEngineAdapter,
    SparkEngineAdapter,
    StarRocksEngineAdapter,
    TrinoEngineAdapter,
)


@pytest.mark.parametrize(
    "adapter_class,expected",
    [
        (DorisEngineAdapter, True),
        (DuckDBEngineAdapter, True),
        (FabricEngineAdapter, False),
        (RisingwaveEngineAdapter, True),
        (StarRocksEngineAdapter, True),
        (BigQueryEngineAdapter, False),
        (ClickhouseEngineAdapter, False),
        (DatabricksEngineAdapter, False),
        (MSSQLEngineAdapter, False),
        (MySQLEngineAdapter, False),
        (PostgresEngineAdapter, False),
        (RedshiftEngineAdapter, False),
        (SnowflakeEngineAdapter, False),
        (SparkEngineAdapter, False),
    ],
)
def test_effective_nonatomic_time_range_capability(
    make_mocked_engine_adapter, adapter_class, expected
):
    adapter = make_mocked_engine_adapter(adapter_class)
    assert adapter.requires_refresh_invalidation("test_model") is expected


@pytest.mark.parametrize(
    "catalog_type,expected", [("hive", False), ("iceberg", True), ("delta_lake", True)]
)
def test_trino_connector_specific_capability(
    make_mocked_engine_adapter, mocker, catalog_type, expected
):
    adapter = make_mocked_engine_adapter(TrinoEngineAdapter)
    mocker.patch.object(adapter, "get_catalog_type", return_value=catalog_type)
    assert adapter.requires_refresh_invalidation("test_catalog.test_schema.test_model") is expected


@pytest.mark.parametrize("table_type,expected", [("iceberg", True), ("hive", False), (None, False)])
def test_athena_table_specific_capability(make_mocked_engine_adapter, mocker, table_type, expected):
    adapter = make_mocked_engine_adapter(AthenaEngineAdapter)
    mocker.patch.object(adapter, "_query_table_type", return_value=table_type)
    assert adapter.requires_refresh_invalidation("test_schema.test_model") is expected


@pytest.mark.parametrize("contract", ["psycopg2", "psycopg3", "pg8000"])
def test_refresh_state_connection_contract(contract, tmp_path):
    from types import SimpleNamespace
    from sqlmesh.core.engine_adapter import create_engine_adapter
    from sqlmesh.core.state_sync import EngineAdapterStateSync

    connection = SimpleNamespace()
    if contract == "psycopg2":
        connection.get_transaction_status = lambda: 0
    elif contract == "psycopg3":
        connection.info = SimpleNamespace(transaction_status=0)
    else:
        connection._in_transaction = False
        connection.autocommit = True
    adapter = create_engine_adapter(lambda: connection, "postgres")
    state = EngineAdapterStateSync(adapter, schema=None, cache_dir=tmp_path)
    assert state.supports_refresh_invalidation is (contract != "pg8000")


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("close_fails", [False, True])
def test_owned_commit_failure_cleanup(make_mocked_engine_adapter, mocker, nested, close_fails):
    from sqlmesh.core.engine_adapter.base import EngineAdapter

    adapter = make_mocked_engine_adapter(EngineAdapter)
    pool = adapter._connection_pool
    close = mocker.patch.object(
        pool, "close", side_effect=RuntimeError("close failed") if close_fails else None
    )
    error = RuntimeError("commit failed")
    commit = mocker.patch.object(pool, "_do_commit", side_effect=error)
    if nested:
        pool.begin()
        with adapter.transaction():
            pass
        commit.assert_not_called()
        close.assert_not_called()
        assert pool.is_transaction_active
    else:
        with pytest.raises(RuntimeError) as raised:
            with adapter.transaction():
                pass
        assert raised.value is error
        close.assert_called_once()
