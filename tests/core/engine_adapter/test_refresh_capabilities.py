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
        (FabricEngineAdapter, True),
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
