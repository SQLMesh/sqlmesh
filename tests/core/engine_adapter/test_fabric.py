# type: ignore

import threading
import time
import typing as t

import pandas as pd  # noqa: TID253
import pytest
import requests
from pytest_mock import MockerFixture
from sqlglot import exp, parse_one

from sqlmesh.core.config.connection import FabricConnectionConfig
from sqlmesh.core.engine_adapter import FabricEngineAdapter
from sqlmesh.core.engine_adapter import fabric as fabric_module
from sqlmesh.core.engine_adapter.fabric import FabricHttpClient
from tests.core.engine_adapter import to_sql_calls
from sqlmesh.core.engine_adapter.shared import CatalogSupport, DataObject, DataObjectType
from sqlmesh.utils.errors import SQLMeshError

pytestmark = [pytest.mark.engine, pytest.mark.fabric]


@pytest.fixture
def adapter(make_mocked_engine_adapter: t.Callable) -> FabricEngineAdapter:
    return make_mocked_engine_adapter(FabricEngineAdapter)


@pytest.fixture(autouse=True)
def _reset_last_warehouse_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    # The timestamp is process-wide, so keep it from leaking between tests.
    monkeypatch.setattr(fabric_module, "_last_warehouse_drop", None)


@pytest.fixture
def fabric_http_client(mocker: MockerFixture) -> FabricHttpClient:
    client = FabricHttpClient(
        tenant_id="tenant-id",
        workspace_id="workspace-id",
        client_id="client-id",
        client_secret="client-secret",
    )
    client.session = mocker.MagicMock()
    return client


def _conflict_response(mocker: MockerFixture, error_code: str) -> t.Any:
    resp = mocker.MagicMock()
    resp.status_code = 409
    resp.json.return_value = {"errorCode": error_code}
    resp.raise_for_status.side_effect = requests.HTTPError(response=resp)
    return resp


def _record_catalogs_at_execute(adapter: FabricEngineAdapter) -> t.List[t.Optional[str]]:
    catalogs: t.List[t.Optional[str]] = []
    real_execute = adapter.execute

    def execute(*args: t.Any, **kwargs: t.Any) -> None:
        catalogs.append(adapter._resolved_catalog())
        return real_execute(*args, **kwargs)

    adapter.execute = execute  # type: ignore[method-assign]
    return catalogs


def test_get_current_catalog_returns_configured_database_when_target_is_default(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        database="default_catalog",
    )

    current_catalog = adapter.get_current_catalog()
    assert current_catalog is not None
    assert current_catalog.lower() == "default_catalog"
    assert adapter._target_catalog is None

    adapter._target_catalog = "switched_catalog"

    assert adapter.get_current_catalog() == "switched_catalog"

    adapter._connection_pool.close()

    assert adapter._connection_pool.get_attribute("target_catalog") is None
    assert adapter.get_current_catalog() == "default_catalog"
    adapter.cursor.execute.assert_not_called()


def test_shared_catalog_operations_can_lowercase_the_default_warehouse(
    make_mocked_engine_adapter: t.Callable,
):
    """test_catalog_operations lowercases the current catalog, then restores it."""
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        database="ci_abc",
    )

    current_catalog = adapter.get_current_catalog().lower()
    assert current_catalog == "ci_abc"
    assert adapter._target_catalog is None

    adapter.set_current_catalog("testing")
    assert adapter.get_current_catalog().lower() == "testing"

    adapter.set_current_catalog(current_catalog)
    assert adapter.get_current_catalog().lower() == current_catalog
    assert adapter._target_catalog is None


def test_get_current_catalog_returns_none_without_target_or_database(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(FabricEngineAdapter)

    assert adapter.get_current_catalog() is None
    adapter.cursor.execute.assert_not_called()


def test_set_current_catalog_does_not_query_database(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        database="default_catalog",
    )

    adapter.set_current_catalog("new_catalog")

    assert adapter.get_current_catalog() == "new_catalog"
    adapter.cursor.execute.assert_not_called()


def test_set_current_catalog_to_default_clears_explicit_target(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="core",
        database="core",
    )

    adapter.set_current_catalog("planning")
    adapter.set_current_catalog("core")

    assert adapter._target_catalog is None
    assert adapter.get_current_catalog() == "core"
    adapter.cursor.execute.assert_not_called()


def test_catalog_scoped_call_restores_to_neutral_without_close(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
):
    """Decorator's restore-to-neutral must not close the existing connection."""
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="core",
        database="core",
    )
    close_spy = mocker.spy(adapter._connection_pool, "close")
    adapter.cursor.fetchone.return_value = (1,)

    adapter.table_exists("planning.db.table")

    # Decorator calls set_current_catalog("planning") then set_current_catalog(None).
    # Only the first call (None→planning) should trigger a connection close.
    assert close_spy.call_count == 1
    assert adapter._target_catalog is None
    assert adapter._connected_catalog == "planning"
    assert adapter.get_current_catalog() == "core"


def test_default_catalog_after_non_default_catalog_reconnects(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
):
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="core",
        database="core",
    )
    close_spy = mocker.spy(adapter._connection_pool, "close")
    adapter.cursor.fetchone.return_value = (1,)

    adapter.table_exists("planning.db.table")
    adapter.table_exists("core.db.table")

    assert close_spy.call_count == 2
    assert adapter._target_catalog is None
    assert adapter._connected_catalog is None
    assert adapter.get_current_catalog() == "core"


@pytest.mark.parametrize(
    ("source_catalog", "target_catalog"),
    [("default_catalog", "other_catalog"), ("other_catalog", "default_catalog")],
)
def test_set_current_catalog_rejects_reconnect_in_active_transaction(
    make_mocked_engine_adapter: t.Callable,
    source_catalog: str,
    target_catalog: str,
):
    adapter = make_mocked_engine_adapter(FabricEngineAdapter, default_catalog="default_catalog")
    adapter.set_current_catalog(source_catalog)
    pool = adapter._connection_pool
    connection = pool.get()
    # The fixture reuses the same mock after the setup switch closes it.
    connection.reset_mock()
    # Use DB-API connection methods rather than the cursor mock's generated methods.
    del adapter.cursor.commit
    del adapter.cursor.rollback
    connection.autocommit = False
    catalog_state = (adapter._target_catalog, adapter._connected_catalog)

    with pytest.raises(RuntimeError, match="abort transaction"):
        with adapter.transaction():
            adapter.execute("INSERT INTO db.tbl VALUES (1)")
            with pytest.raises(
                SQLMeshError, match=f"'{source_catalog}' to '{target_catalog}'.*active transaction"
            ):
                adapter.set_current_catalog(target_catalog)
            assert pool.is_transaction_active
            assert (adapter._target_catalog, adapter._connected_catalog) == catalog_state
            raise RuntimeError("abort transaction")

    connection.commit.assert_not_called()
    connection.close.assert_not_called()
    connection.rollback.assert_called_once_with()


def _fabric_adapter_from_config(mocker: MockerFixture, **config: t.Any) -> FabricEngineAdapter:
    connection = mocker.Mock()
    mocker.patch.object(
        FabricConnectionConfig,
        "_connection_factory_with_kwargs",
        new_callable=mocker.PropertyMock(return_value=lambda *args, **kwargs: connection),
    )
    adapter = FabricConnectionConfig(
        host="localhost",
        workspace_id="workspace",
        tenant_id="tenant",
        check_import=False,
        **config,
    ).create_engine_adapter()
    assert isinstance(adapter, FabricEngineAdapter)
    return adapter


@pytest.mark.parametrize(
    ("config", "transactional"),
    [({}, False), ({"autocommit": True}, False), ({"autocommit": False}, True)],
)
def test_transactions_follow_autocommit_setting(
    mocker: MockerFixture, config: t.Dict[str, t.Any], transactional: bool
):
    adapter = _fabric_adapter_from_config(mocker, **config)
    # Settings copies, such as the ones used by the evaluator, keep the behavior.
    for candidate in (adapter, adapter.with_settings()):
        assert candidate.SUPPORTS_TRANSACTIONS is transactional
        with candidate.transaction():
            assert candidate._connection_pool.is_transaction_active is transactional


def test_set_current_catalog_switches_in_autocommit_transaction(mocker: MockerFixture):
    # Each statement has already committed, so a switch cannot split a transaction.
    connections: t.Dict[t.Optional[str], t.Any] = {}

    def connect(target_catalog: t.Optional[str] = None) -> t.Any:
        connections[target_catalog] = mocker.Mock(autocommit=True)
        return connections[target_catalog]

    adapter = FabricEngineAdapter(
        mocker.Mock(side_effect=connect), default_catalog="default_catalog"
    )

    with adapter.transaction(catalog="other_catalog"):
        adapter.set_current_catalog("third_catalog")
        adapter.execute("SELECT 1")
        assert adapter._resolved_catalog() == "third_catalog"

    connections["other_catalog"].close.assert_called_once_with()
    connections["other_catalog"].cursor.return_value.execute.assert_not_called()
    connections["third_catalog"].cursor.return_value.execute.assert_called_once_with("SELECT 1")


def test_catalog_scoped_transaction_closes_stale_source_without_committing(mocker: MockerFixture):
    source = mocker.Mock()
    del source.cursor.return_value.commit
    source.commit.side_effect = RuntimeError("source connection lost")
    destination = mocker.Mock()
    connection_factory = mocker.Mock(side_effect=[source, destination])
    adapter = FabricEngineAdapter(
        connection_factory, default_catalog="default_catalog", pre_ping=True
    )
    assert adapter.cursor is source.cursor.return_value

    with adapter.transaction(catalog="other_catalog"):
        assert adapter.cursor is destination.cursor.return_value
        assert adapter._connection_pool.is_transaction_active

    connection_factory.assert_called_with(target_catalog="other_catalog")
    source.commit.assert_not_called()
    source.close.assert_called_once_with()
    destination.cursor.return_value.execute.assert_called_once_with("SELECT 1")
    destination.cursor.return_value.commit.assert_called_once_with()


def test_catalog_scoped_transaction_reconnects_to_target_after_failed_ping(mocker: MockerFixture):
    connection = mocker.Mock()
    connection.cursor.return_value.execute.side_effect = RuntimeError("connection lost")
    connection_factory = mocker.Mock(return_value=connection)
    adapter = FabricEngineAdapter(
        connection_factory, default_catalog="default_catalog", pre_ping=True
    )

    with adapter.transaction(catalog="other_catalog"):
        connection_factory.assert_called_with(target_catalog="other_catalog")
        assert adapter._target_catalog == adapter._connected_catalog == "other_catalog"

    assert adapter._target_catalog is None
    assert adapter._connected_catalog == "other_catalog"


def test_failed_ping_after_catalog_switch_reconnects_to_selected_catalog(mocker: MockerFixture):
    # E.g. the janitor dropped the selected warehouse. Falling back to the default
    # warehouse would silently run later statements against the wrong one.
    connection = mocker.Mock()
    connection_factory = mocker.Mock(return_value=connection)
    adapter = FabricEngineAdapter(
        connection_factory, default_catalog="default_catalog", pre_ping=True
    )
    adapter.set_current_catalog("other_catalog")
    connection.cursor.return_value.execute.side_effect = RuntimeError("connection lost")

    with adapter.transaction():
        connection_factory.assert_called_with(target_catalog="other_catalog")
        assert adapter._target_catalog == adapter._connected_catalog == "other_catalog"

    # The error surfaces if the reconnect fails, rather than moving to another warehouse.
    connection_factory.reset_mock()
    connection_factory.side_effect = RuntimeError("warehouse is gone")
    with pytest.raises(RuntimeError, match="warehouse is gone"):
        with adapter.transaction():
            pass
    assert connection_factory.call_args_list == [mocker.call(target_catalog="other_catalog")]
    assert adapter._target_catalog == "other_catalog"


def _lazily_restored_adapter(mocker: MockerFixture) -> t.Tuple[FabricEngineAdapter, t.Any]:
    """An autocommit-off adapter whose target is the default but whose open connection is on
    other_catalog, with a pre-ping that fails once."""
    connection_factory = mocker.Mock(side_effect=lambda target_catalog: mocker.Mock())
    adapter = FabricEngineAdapter(
        connection_factory, default_catalog="default_catalog", autocommit=False, pre_ping=True
    )
    adapter.set_current_catalog("other_catalog")
    connection = adapter._connection_pool.get()
    adapter.set_current_catalog(None)
    assert adapter._target_catalog is None
    assert adapter._connected_catalog == "other_catalog"
    connection.cursor.return_value.execute.side_effect = RuntimeError("connection lost")
    connection_factory.reset_mock()
    return adapter, connection_factory


def test_failed_ping_after_lazy_restore_reconnects_to_default_catalog(mocker: MockerFixture):
    adapter, connection_factory = _lazily_restored_adapter(mocker)

    adapter.execute("SELECT 1")

    # The target was the default, so the thread must not adopt the previous warehouse.
    assert connection_factory.call_args_list == [mocker.call(target_catalog=None)]
    assert adapter._target_catalog is None
    assert adapter._connected_catalog is None
    assert adapter.get_current_catalog() == "default_catalog"
    assert adapter._get_current_catalog_for_set_catalog() is None

    connection_factory.reset_mock()
    adapter.set_current_catalog("other_catalog")
    adapter.execute("SELECT 2")
    assert connection_factory.call_args_list == [mocker.call(target_catalog="other_catalog")]
    assert adapter._connected_catalog == "other_catalog"


def _adapter_with_dropped_warehouse(mocker: MockerFixture) -> t.Tuple[FabricEngineAdapter, t.Any]:
    """An autocommit-off adapter whose open connection on dropped_catalog fails its ping and
    cannot be reopened."""

    def connect(target_catalog: t.Optional[str] = None) -> t.Any:
        if target_catalog == "dropped_catalog":
            raise RuntimeError("warehouse is gone")
        return mocker.Mock()

    connection_factory = mocker.Mock(side_effect=connect)
    adapter = FabricEngineAdapter(
        connection_factory, default_catalog="default_catalog", autocommit=False, pre_ping=True
    )
    # Open the connection while the warehouse still exists, then drop it.
    connection_factory.side_effect = lambda target_catalog=None: mocker.Mock()
    adapter.set_current_catalog("dropped_catalog")
    adapter._connection_pool.get().cursor.return_value.execute.side_effect = RuntimeError("lost")
    connection_factory.side_effect = connect
    connection_factory.reset_mock()
    return adapter, connection_factory


def test_failed_reconnect_does_not_pin_thread_to_missing_warehouse(mocker: MockerFixture):
    adapter, connection_factory = _adapter_with_dropped_warehouse(mocker)

    with pytest.raises(RuntimeError, match="warehouse is gone"):
        with adapter.transaction():
            pass

    # No connection is open, so nothing may claim to be connected to the dropped warehouse.
    assert adapter._connected_catalog is None

    connection_factory.reset_mock()
    adapter.set_current_catalog("other_catalog")
    adapter.execute("SELECT 1")
    # Switching away must not reopen the dropped warehouse just to commit.
    assert connection_factory.call_args_list == [mocker.call(target_catalog="other_catalog")]
    assert adapter._connected_catalog == "other_catalog"


def test_failed_reconnect_allows_switch_back_to_default_catalog(mocker: MockerFixture):
    adapter, connection_factory = _adapter_with_dropped_warehouse(mocker)

    with pytest.raises(RuntimeError, match="warehouse is gone"):
        with adapter.transaction():
            pass

    connection_factory.reset_mock()
    adapter.set_current_catalog("default_catalog")
    adapter.execute("SELECT 2")
    assert connection_factory.call_args_list == [mocker.call(target_catalog=None)]
    assert adapter._target_catalog is None


def test_switch_with_open_connection_commits_before_closing(mocker: MockerFixture):
    connections = []

    def connect(target_catalog: t.Optional[str] = None) -> t.Any:
        connections.append(mocker.Mock())
        return connections[-1]

    adapter = FabricEngineAdapter(
        mocker.Mock(side_effect=connect), default_catalog="default_catalog", autocommit=False
    )
    adapter._connection_pool.get()

    adapter.set_current_catalog("other_catalog")

    connections[0].cursor.return_value.commit.assert_called_once_with()
    connections[0].close.assert_called_once_with()


def test_catalog_scoped_transaction_with_failed_connect_restores_previous_target(
    mocker: MockerFixture,
):
    def connect(target_catalog: t.Optional[str] = None) -> t.Any:
        if target_catalog == "other_catalog":
            raise RuntimeError("warehouse is gone")
        return mocker.Mock()

    connection_factory = mocker.Mock(side_effect=connect)
    adapter = FabricEngineAdapter(
        connection_factory, default_catalog="default_catalog", autocommit=False
    )

    with pytest.raises(RuntimeError, match="warehouse is gone"):
        with adapter.transaction(catalog="other_catalog"):
            pass

    assert connection_factory.call_args_list == [mocker.call(target_catalog="other_catalog")]
    assert adapter._target_catalog is None
    assert adapter._connected_catalog is None

    adapter.execute("SELECT 1")
    assert connection_factory.call_args == mocker.call(target_catalog=None)


def test_failed_catalog_scoped_transaction_from_default_does_not_poison_catalog_state(
    mocker: MockerFixture,
):
    connection_factory = mocker.Mock(side_effect=lambda target_catalog: mocker.Mock())
    adapter = FabricEngineAdapter(connection_factory, default_catalog="default_catalog")

    with pytest.raises(ValueError, match="boom"):
        with adapter.transaction(catalog="other_catalog"):
            raise ValueError("boom")

    # A default-warehouse statement opens a connection on the default warehouse.
    adapter.execute("SELECT 1")
    assert connection_factory.call_args == mocker.call(target_catalog=None)

    # Switching back must reconnect rather than reuse the default connection.
    adapter.set_current_catalog("other_catalog")
    adapter.execute("SELECT 2")
    assert connection_factory.call_args == mocker.call(target_catalog="other_catalog")


def test_catalog_scoped_transaction_with_autocommit_does_not_switch_warehouse(
    mocker: MockerFixture,
):
    connection_factory = mocker.Mock(side_effect=lambda target_catalog: mocker.Mock())
    adapter = FabricEngineAdapter(
        connection_factory, default_catalog="default_catalog", autocommit=True
    )
    adapter.execute("SELECT 1")
    connection_factory.assert_called_once_with(target_catalog=None)

    with adapter.transaction(catalog="other_catalog"):
        assert adapter._target_catalog is None
    with adapter.transaction(False, catalog="other_catalog"):
        assert adapter._target_catalog is None

    connection_factory.assert_called_once_with(target_catalog=None)


def test_catalog_scoped_transaction_restores_after_rollback(make_mocked_engine_adapter: t.Callable):
    adapter = make_mocked_engine_adapter(FabricEngineAdapter, default_catalog="default_catalog")
    adapter.set_current_catalog("other_catalog")
    cursor = adapter.cursor

    def check_rollback_catalog():
        assert adapter._resolved_catalog() == "default_catalog"
        assert adapter._connection_pool.is_transaction_active

    cursor.rollback.side_effect = check_rollback_catalog
    with pytest.raises(RuntimeError, match="abort transaction"):
        with adapter.transaction(catalog="default_catalog"):
            assert adapter._resolved_catalog() == "default_catalog"
            raise RuntimeError("abort transaction")

    cursor.rollback.assert_called_once_with()
    # The failed transaction closed the connection and nothing has reopened one yet.
    assert adapter._target_catalog == "other_catalog"
    assert adapter._connected_catalog is None


@pytest.mark.parametrize("previous_catalog", [None, "other_catalog"])
def test_catalog_scoped_transaction_discards_connection_after_failed_rollback(
    mocker: MockerFixture, previous_catalog: t.Optional[str]
):
    source = mocker.Mock()
    destination = mocker.Mock()
    connection_factory = mocker.Mock(
        side_effect=lambda target_catalog: destination
        if target_catalog == "third_catalog"
        else source
    )
    adapter = FabricEngineAdapter(connection_factory, default_catalog="default_catalog")
    adapter.set_current_catalog(previous_catalog)
    destination_cursor = destination.cursor.return_value
    del destination_cursor.commit
    del destination_cursor.rollback
    destination.rollback.side_effect = RuntimeError("rollback failed")

    with pytest.raises(RuntimeError, match="abort transaction") as exc_info:
        with adapter.transaction(catalog="third_catalog"):
            adapter.execute("INSERT INTO db.tbl VALUES (1)")
            raise RuntimeError("abort transaction")

    assert str(exc_info.value.__cause__) == "rollback failed"
    destination_cursor.execute.assert_called_once_with("INSERT INTO db.tbl VALUES (1)")
    destination.rollback.assert_called_once_with()
    destination.commit.assert_not_called()
    destination.close.assert_called_once_with()
    assert adapter._target_catalog == previous_catalog
    assert adapter._connection_pool.get() is source
    connection_factory.assert_called_with(target_catalog=previous_catalog)


@pytest.mark.parametrize("selected_catalog", [None, "other_catalog"])
def test_transaction_without_catalog_preserves_warehouse_after_failed_rollback(
    mocker: MockerFixture, selected_catalog: t.Optional[str]
):
    first_connection = mocker.Mock()
    second_connection = mocker.Mock()
    connections = iter([first_connection, second_connection])
    connection_factory = mocker.Mock(side_effect=lambda target_catalog: next(connections))
    adapter = FabricEngineAdapter(connection_factory, default_catalog="default_catalog")
    adapter.set_current_catalog(selected_catalog)
    first_cursor = first_connection.cursor.return_value
    del first_cursor.commit
    del first_cursor.rollback
    first_connection.rollback.side_effect = RuntimeError("rollback failed")

    with pytest.raises(RuntimeError, match="abort transaction") as exc_info:
        with adapter.transaction():
            adapter.execute("INSERT INTO db.tbl VALUES (1)")
            raise RuntimeError("abort transaction")

    assert str(exc_info.value.__cause__) == "rollback failed"
    first_cursor.execute.assert_called_once_with("INSERT INTO db.tbl VALUES (1)")
    first_connection.rollback.assert_called_once_with()
    first_connection.commit.assert_not_called()
    first_connection.close.assert_called_once_with()
    assert adapter._target_catalog == selected_catalog
    assert adapter._connected_catalog is None
    assert adapter._connection_pool.get() is second_connection
    assert connection_factory.call_args_list == [
        mocker.call(target_catalog=selected_catalog),
        mocker.call(target_catalog=selected_catalog),
    ]


def test_catalog_scoped_transaction_leaves_outer_connection_open_on_nested_error(
    make_mocked_engine_adapter: t.Callable,
):
    adapter = make_mocked_engine_adapter(FabricEngineAdapter, default_catalog="default_catalog")
    connection = adapter._connection_pool.get()
    cursor = adapter.cursor

    with adapter.transaction(catalog="default_catalog"):
        with pytest.raises(RuntimeError, match="nested error"):
            with adapter.transaction(catalog="default_catalog"):
                raise RuntimeError("nested error")
        assert adapter._connection_pool.is_transaction_active
        connection.close.assert_not_called()
        cursor.commit.assert_not_called()
        cursor.rollback.assert_not_called()

    cursor.commit.assert_called_once_with()


def _scd_type_2_adapter(
    mocker: MockerFixture,
) -> t.Tuple[FabricEngineAdapter, t.Any, t.Dict[t.Optional[str], t.Any]]:
    connections: t.Dict[t.Optional[str], t.Any] = {}

    def connect(target_catalog: t.Optional[str] = None) -> t.Any:
        return connections.setdefault(target_catalog, mocker.Mock(autocommit=False))

    connection_factory = mocker.Mock(side_effect=connect)
    adapter = FabricEngineAdapter(
        connection_factory,
        default_catalog="default_catalog",
        catalog_support=CatalogSupport.REQUIRES_SET_CATALOG,
    )
    # An existing target makes the self-referencing SCD2 query copy it into a scratch table.
    mocker.patch.object(
        adapter,
        "get_data_object",
        return_value=DataObject(schema="sqlmesh__db", name="history", type=DataObjectType.TABLE),
    )
    return adapter, connection_factory, connections


def _scd_type_2_by_column(adapter: FabricEngineAdapter, table_name: str) -> None:
    adapter.scd_type_2_by_column(
        table_name,
        exp.select("id", "status").from_("db.source"),
        unique_key=[exp.column("id")],
        valid_from_col=exp.column("valid_from"),
        valid_to_col=exp.column("valid_to"),
        execution_time="2026-12-03",
        check_columns=[exp.column("status")],
        target_columns_to_types={
            "id": exp.DataType.build("INT"),
            "status": exp.DataType.build("INT"),
            "valid_from": exp.DataType.build("DATETIME2(6)", dialect="fabric"),
            "valid_to": exp.DataType.build("DATETIME2(6)", dialect="fabric"),
        },
    )


@pytest.mark.parametrize("in_transaction", [True, False])
@pytest.mark.parametrize("catalog", ["default_catalog", "other_catalog"])
def test_scd_type_2_scratch_table_stays_in_target_catalog(
    mocker: MockerFixture, catalog: str, in_transaction: bool
):
    adapter, connection_factory, connections = _scd_type_2_adapter(mocker)
    table_name = f"{catalog}.sqlmesh__db.history"
    target_catalog = None if catalog == "default_catalog" else catalog

    if in_transaction:
        with adapter.transaction(catalog=catalog):
            _scd_type_2_by_column(adapter, table_name)
    else:
        _scd_type_2_by_column(adapter, table_name)

    # Outside a transaction, the public switch may first open an idle default connection
    # to commit it. No SQL may run on any connection other than the target warehouse.
    assert connection_factory.call_args == mocker.call(target_catalog=target_catalog)
    for connection_catalog, other_connection in connections.items():
        if connection_catalog != target_catalog:
            other_connection.cursor.return_value.execute.assert_not_called()
    connection = connections[target_catalog]
    connection.close.assert_not_called()
    cursor = connection.cursor.return_value
    cursor.rollback.assert_not_called()
    sql = "\n".join(call.args[0] for call in cursor.execute.call_args_list)
    scratch_table = f"[{catalog}].[sqlmesh__db].[__temp_history_"
    assert f"SELECT * INTO {scratch_table}" in sql
    assert f"FROM {scratch_table}" in sql


def test_explicit_cross_catalog_temp_table_is_rejected_in_transaction(mocker: MockerFixture):
    adapter, connection_factory, connections = _scd_type_2_adapter(mocker)

    with pytest.raises(
        SQLMeshError, match="from 'other_catalog' to 'default_catalog'.*active transaction"
    ):
        with adapter.transaction(catalog="other_catalog"):
            with adapter.temp_table(
                exp.select("1 AS id"), name="default_catalog.sqlmesh__db.history"
            ):
                pytest.fail("The cross-catalog temp table should not be created")

    connection_factory.assert_called_once_with(target_catalog="other_catalog")
    cursor = connections["other_catalog"].cursor.return_value
    cursor.commit.assert_not_called()
    cursor.rollback.assert_called_once_with()


def test_temp_table_without_selected_catalog_uses_default_catalog(mocker: MockerFixture):
    adapter, _, connections = _scd_type_2_adapter(mocker)
    # A lookup restores the default lazily, leaving the connection on other_catalog.
    adapter.set_current_catalog("other_catalog")
    other_catalog_cursor = adapter.cursor
    adapter.set_current_catalog(None)

    with adapter.temp_table(exp.select("1 AS id"), name="sqlmesh_temp.diff") as table:
        assert table.catalog == "default_catalog"

    other_catalog_cursor.execute.assert_not_called()
    sql = "\n".join(
        call.args[0] for call in connections[None].cursor.return_value.execute.call_args_list
    )
    assert "SELECT * INTO [default_catalog].[sqlmesh_temp].[__temp_diff_" in sql


def test_temp_table_reconnects_to_selected_catalog_after_failed_ping(mocker: MockerFixture):
    opened: t.List[t.Tuple[t.Optional[str], t.Any]] = []

    def connect(target_catalog: t.Optional[str] = None) -> t.Any:
        connection = mocker.Mock(autocommit=False)
        if target_catalog == "other_catalog" and all(c != "other_catalog" for c, _ in opened):
            connection.cursor.return_value.execute.side_effect = RuntimeError("connection lost")
        opened.append((target_catalog, connection))
        return connection

    adapter = FabricEngineAdapter(
        mocker.Mock(side_effect=connect),
        default_catalog="default_catalog",
        catalog_support=CatalogSupport.REQUIRES_SET_CATALOG,
        pre_ping=True,
    )
    adapter.set_current_catalog("other_catalog")

    with adapter.temp_table(exp.select("1 AS id"), name="sqlmesh_temp.diff") as table:
        assert table.catalog == "other_catalog"

    catalog, connection = opened[-1]
    assert catalog == "other_catalog"
    sql = "\n".join(call.args[0] for call in connection.cursor.return_value.execute.call_args_list)
    assert "SELECT * INTO [other_catalog].[sqlmesh_temp].[__temp_diff_" in sql
    connection.cursor.return_value.commit.assert_called_once_with()


def test_repeated_same_catalog_reuses_connection(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
):
    """Two consecutive operations on the same catalog share one connection."""
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="core",
        database="core",
    )
    close_spy = mocker.spy(adapter._connection_pool, "close")
    adapter.cursor.fetchone.return_value = (1,)

    adapter.table_exists("planning.db.table")
    with adapter.transaction():
        adapter.table_exists("planning.db.table")
        assert adapter._connection_pool.is_transaction_active
        assert adapter._target_catalog is None

    # Only the very first switch (None→planning) should close.
    # The restore to neutral keeps the connection alive and the second
    # planning operation reuses it without another close.
    assert close_spy.call_count == 1
    assert adapter._connected_catalog == "planning"


def test_switching_between_catalogs_closes_each_time(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
):
    """Switching to a different catalog always triggers a connection close."""
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="core",
        database="core",
    )
    close_spy = mocker.spy(adapter._connection_pool, "close")
    adapter.cursor.fetchone.return_value = (1,)

    adapter.table_exists("safran.db.table")  # None→safran: 1 close
    adapter.table_exists("planning.db.table")  # safran→planning: 2nd close

    assert close_spy.call_count == 2
    assert adapter._connected_catalog == "planning"


def test_columns(adapter: FabricEngineAdapter):
    adapter.cursor.fetchall.return_value = [
        ("decimal_ps", "decimal", None, 5, 4),
        ("decimal", "decimal", None, 18, 0),
        ("float", "float", None, 53, None),
        ("char_n", "char", 10, None, None),
        ("varchar_n", "varchar", 10, None, None),
        ("nvarchar_max", "nvarchar", -1, None, None),
    ]

    assert adapter.columns("db.table") == {
        "decimal_ps": exp.DataType.build("decimal(5, 4)", dialect=adapter.dialect),
        "decimal": exp.DataType.build("decimal(18, 0)", dialect=adapter.dialect),
        "float": exp.DataType.build("float(53)", dialect=adapter.dialect),
        "char_n": exp.DataType.build("char(10)", dialect=adapter.dialect),
        "varchar_n": exp.DataType.build("varchar(10)", dialect=adapter.dialect),
        "nvarchar_max": exp.DataType.build("nvarchar(max)", dialect=adapter.dialect),
    }

    # Verify that the adapter queries the uppercase INFORMATION_SCHEMA
    adapter.cursor.execute.assert_called_once_with(
        """SELECT [COLUMN_NAME], [DATA_TYPE], [CHARACTER_MAXIMUM_LENGTH], [NUMERIC_PRECISION], [NUMERIC_SCALE] FROM [INFORMATION_SCHEMA].[COLUMNS] WHERE [TABLE_NAME] = 'table' AND [TABLE_SCHEMA] = 'db';"""
    )


def test_table_exists(adapter: FabricEngineAdapter):
    adapter.cursor.fetchone.return_value = (1,)
    assert adapter.table_exists("db.table")
    # Verify that the adapter queries the uppercase INFORMATION_SCHEMA
    adapter.cursor.execute.assert_called_once_with(
        """SELECT 1 FROM [INFORMATION_SCHEMA].[TABLES] WHERE [TABLE_NAME] = 'table' AND [TABLE_SCHEMA] = 'db';"""
    )

    adapter.cursor.fetchone.return_value = None
    assert not adapter.table_exists("db.table")


def test_insert_overwrite_by_time_partition(adapter: FabricEngineAdapter):
    adapter.insert_overwrite_by_time_partition(
        "test_table",
        parse_one("SELECT a, b FROM tbl"),
        start="2022-01-01",
        end="2022-01-02",
        time_column="b",
        time_formatter=lambda x, _: exp.Literal.string(x.strftime("%Y-%m-%d")),
        target_columns_to_types={"a": exp.DataType.build("INT"), "b": exp.DataType.build("STRING")},
    )

    # Fabric adapter should use DELETE/INSERT strategy, not MERGE.
    assert to_sql_calls(adapter) == [
        """DELETE FROM [test_table] WHERE [b] BETWEEN '2022-01-01' AND '2022-01-02';""",
        """INSERT INTO [test_table] ([a], [b]) SELECT [a], [b] FROM (SELECT [a] AS [a], [b] AS [b] FROM [tbl]) AS [_subquery] WHERE [b] BETWEEN '2022-01-01' AND '2022-01-02';""",
    ]


def test_replace_query(adapter: FabricEngineAdapter, mocker: MockerFixture):
    mocker.patch.object(
        adapter,
        "_get_data_objects",
        return_value=[DataObject(schema="", name="test_table", type="table")],
    )
    adapter.replace_query(
        "test_table", parse_one("SELECT a FROM tbl"), {"a": exp.DataType.build("int")}
    )

    # This behavior is inherited from MSSQLEngineAdapter and should be TRUNCATE + INSERT
    assert to_sql_calls(adapter) == [
        "TRUNCATE TABLE [test_table];",
        "INSERT INTO [test_table] ([a]) SELECT [a] FROM [tbl];",
    ]


def test_alter_table_column_type_workaround(adapter: FabricEngineAdapter, mocker: MockerFixture):
    """
    Tests the alter_table method's workaround for changing a column's data type.
    """
    # Mock set_current_catalog to avoid connection pool side effects
    set_catalog_mock = mocker.patch.object(adapter, "set_current_catalog")
    # Mock random_id to have a predictable temporary column name
    mocker.patch("sqlmesh.core.engine_adapter.fabric.random_id", return_value="abcdef")

    alter_expression = exp.Alter(
        this=exp.to_table("my_db.my_schema.my_table"),
        actions=[
            exp.AlterColumn(
                this=exp.to_column("col_a"),
                dtype=exp.DataType.build("BIGINT"),
            )
        ],
    )

    adapter.alter_table([alter_expression])

    set_catalog_mock.assert_called_once_with("my_db")

    expected_calls = [
        "ALTER TABLE [my_schema].[my_table] ADD [col_a__abcdef] BIGINT;",
        "UPDATE [my_schema].[my_table] SET [col_a__abcdef] = CAST([col_a] AS BIGINT);",
        "ALTER TABLE [my_schema].[my_table] DROP COLUMN [col_a];",
        "EXEC sp_rename 'my_schema.my_table.col_a__abcdef', 'col_a', 'COLUMN'",
    ]

    assert to_sql_calls(adapter) == expected_calls


def test_alter_table_direct_alteration(adapter: FabricEngineAdapter, mocker: MockerFixture):
    """
    Tests the alter_table method for direct alterations like adding a column.
    """
    set_catalog_mock = mocker.patch.object(adapter, "set_current_catalog")

    alter_expression = exp.Alter(
        this=exp.to_table("my_db.my_schema.my_table"),
        actions=[exp.ColumnDef(this=exp.to_column("new_col"), kind=exp.DataType.build("INT"))],
    )

    adapter.alter_table([alter_expression])

    set_catalog_mock.assert_called_once_with("my_db")

    expected_calls = [
        "ALTER TABLE [my_schema].[my_table] ADD [new_col] INT;",
    ]

    assert to_sql_calls(adapter) == expected_calls


def test_merge_pandas(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    mocker.patch(
        "sqlmesh.core.engine_adapter.fabric.FabricEngineAdapter.table_exists",
        return_value=False,
    )

    adapter = make_mocked_engine_adapter(FabricEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    table_name = "target"
    temp_table_id = "abcdefgh"
    temp_table_mock.return_value = make_temp_table_name(table_name, temp_table_id)

    df = pd.DataFrame({"id": [1, 2, 3], "ts": [1, 2, 3], "val": [4, 5, 6]})

    # 1 key
    adapter.merge(
        target_table=table_name,
        source_table=df,
        target_columns_to_types={
            "id": exp.DataType.build("int"),
            "ts": exp.DataType.build("TIMESTAMP"),
            "val": exp.DataType.build("int"),
        },
        unique_key=[exp.to_identifier("id")],
    )
    adapter._connection_pool.get().bulk_copy.assert_called_with(
        f"__temp_target_{temp_table_id}", [(1, 1, 4), (2, 2, 5), (3, 3, 6)]
    )

    assert to_sql_calls(adapter) == [
        f"""IF NOT EXISTS (SELECT * FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME = '__temp_target_{temp_table_id}') EXEC('CREATE TABLE [__temp_target_{temp_table_id}] ([id] INT, [ts] DATETIME2(6), [val] INT)');""",
        f"MERGE INTO [target] AS [__MERGE_TARGET__] USING (SELECT CAST([id] AS INT) AS [id], CAST([ts] AS DATETIME2(6)) AS [ts], CAST([val] AS INT) AS [val] FROM [__temp_target_{temp_table_id}]) AS [__MERGE_SOURCE__] ON [__MERGE_TARGET__].[id] = [__MERGE_SOURCE__].[id] WHEN MATCHED THEN UPDATE SET [__MERGE_TARGET__].[ts] = [__MERGE_SOURCE__].[ts], [__MERGE_TARGET__].[val] = [__MERGE_SOURCE__].[val] WHEN NOT MATCHED THEN INSERT ([id], [ts], [val]) VALUES ([__MERGE_SOURCE__].[id], [__MERGE_SOURCE__].[ts], [__MERGE_SOURCE__].[val]);",
        f"DROP TABLE IF EXISTS [__temp_target_{temp_table_id}];",
    ]

    # 2 keys
    adapter.cursor.reset_mock()
    adapter._connection_pool.get().reset_mock()
    temp_table_mock.return_value = make_temp_table_name(table_name, temp_table_id)
    adapter.merge(
        target_table=table_name,
        source_table=df,
        target_columns_to_types={
            "id": exp.DataType.build("int"),
            "ts": exp.DataType.build("TIMESTAMP"),
            "val": exp.DataType.build("int"),
        },
        unique_key=[exp.to_identifier("id"), exp.to_column("ts")],
    )
    adapter._connection_pool.get().bulk_copy.assert_called_with(
        f"__temp_target_{temp_table_id}", [(1, 1, 4), (2, 2, 5), (3, 3, 6)]
    )

    assert to_sql_calls(adapter) == [
        f"""IF NOT EXISTS (SELECT * FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME = '__temp_target_{temp_table_id}') EXEC('CREATE TABLE [__temp_target_{temp_table_id}] ([id] INT, [ts] DATETIME2(6), [val] INT)');""",
        f"MERGE INTO [target] AS [__MERGE_TARGET__] USING (SELECT CAST([id] AS INT) AS [id], CAST([ts] AS DATETIME2(6)) AS [ts], CAST([val] AS INT) AS [val] FROM [__temp_target_{temp_table_id}]) AS [__MERGE_SOURCE__] ON [__MERGE_TARGET__].[id] = [__MERGE_SOURCE__].[id] AND [__MERGE_TARGET__].[ts] = [__MERGE_SOURCE__].[ts] WHEN MATCHED THEN UPDATE SET [__MERGE_TARGET__].[val] = [__MERGE_SOURCE__].[val] WHEN NOT MATCHED THEN INSERT ([id], [ts], [val]) VALUES ([__MERGE_SOURCE__].[id], [__MERGE_SOURCE__].[ts], [__MERGE_SOURCE__].[val]);",
        f"DROP TABLE IF EXISTS [__temp_target_{temp_table_id}];",
    ]


def test_merge_exists(
    make_mocked_engine_adapter: t.Callable, mocker: MockerFixture, make_temp_table_name: t.Callable
):
    mocker.patch(
        "sqlmesh.core.engine_adapter.fabric.FabricEngineAdapter.table_exists",
        return_value=False,
    )

    adapter = make_mocked_engine_adapter(FabricEngineAdapter)

    temp_table_mock = mocker.patch("sqlmesh.core.engine_adapter.EngineAdapter._get_temp_table")
    table_name = "target"
    temp_table_id = "abcdefgh"
    temp_table_mock.return_value = make_temp_table_name(table_name, temp_table_id)

    df = pd.DataFrame({"id": [1, 2, 3], "ts": [1, 2, 3], "val": [4, 5, 6]})

    # regular implementation
    adapter.merge(
        target_table=table_name,
        source_table=df,
        target_columns_to_types={
            "id": exp.DataType.build("int"),
            "ts": exp.DataType.build("TIMESTAMP"),
            "val": exp.DataType.build("int"),
        },
        unique_key=[exp.to_identifier("id")],
    )

    assert to_sql_calls(adapter) == [
        f"""IF NOT EXISTS (SELECT * FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME = '__temp_target_{temp_table_id}') EXEC('CREATE TABLE [__temp_target_{temp_table_id}] ([id] INT, [ts] DATETIME2(6), [val] INT)');""",
        f"MERGE INTO [target] AS [__MERGE_TARGET__] USING (SELECT CAST([id] AS INT) AS [id], CAST([ts] AS DATETIME2(6)) AS [ts], CAST([val] AS INT) AS [val] FROM [__temp_target_{temp_table_id}]) AS [__MERGE_SOURCE__] ON [__MERGE_TARGET__].[id] = [__MERGE_SOURCE__].[id] WHEN MATCHED THEN UPDATE SET [__MERGE_TARGET__].[ts] = [__MERGE_SOURCE__].[ts], [__MERGE_TARGET__].[val] = [__MERGE_SOURCE__].[val] WHEN NOT MATCHED THEN INSERT ([id], [ts], [val]) VALUES ([__MERGE_SOURCE__].[id], [__MERGE_SOURCE__].[ts], [__MERGE_SOURCE__].[val]);",
        f"DROP TABLE IF EXISTS [__temp_target_{temp_table_id}];",
    ]

    # merge exists implementation
    adapter.cursor.reset_mock()
    adapter._connection_pool.get().reset_mock()
    temp_table_mock.return_value = make_temp_table_name(table_name, temp_table_id)
    adapter.merge(
        target_table=table_name,
        source_table=df,
        target_columns_to_types={
            "id": exp.DataType.build("int"),
            "ts": exp.DataType.build("TIMESTAMP"),
            "val": exp.DataType.build("int"),
        },
        unique_key=[exp.to_identifier("id")],
        physical_properties={"mssql_merge_exists": True},
    )

    assert to_sql_calls(adapter) == [
        f"""IF NOT EXISTS (SELECT * FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME = '__temp_target_{temp_table_id}') EXEC('CREATE TABLE [__temp_target_{temp_table_id}] ([id] INT, [ts] DATETIME2(6), [val] INT)');""",
        f"MERGE INTO [target] AS [__MERGE_TARGET__] USING (SELECT CAST([id] AS INT) AS [id], CAST([ts] AS DATETIME2(6)) AS [ts], CAST([val] AS INT) AS [val] FROM [__temp_target_{temp_table_id}]) AS [__MERGE_SOURCE__] ON [__MERGE_TARGET__].[id] = [__MERGE_SOURCE__].[id] WHEN MATCHED AND EXISTS(SELECT [__MERGE_TARGET__].[ts], [__MERGE_TARGET__].[val] EXCEPT SELECT [__MERGE_SOURCE__].[ts], [__MERGE_SOURCE__].[val]) THEN UPDATE SET [__MERGE_TARGET__].[ts] = [__MERGE_SOURCE__].[ts], [__MERGE_TARGET__].[val] = [__MERGE_SOURCE__].[val] WHEN NOT MATCHED THEN INSERT ([id], [ts], [val]) VALUES ([__MERGE_SOURCE__].[id], [__MERGE_SOURCE__].[ts], [__MERGE_SOURCE__].[val]);",
        f"DROP TABLE IF EXISTS [__temp_target_{temp_table_id}];",
    ]

    # merge exists and all model columns are keys
    adapter.cursor.reset_mock()
    adapter._connection_pool.get().reset_mock()
    temp_table_mock.return_value = make_temp_table_name(table_name, temp_table_id)
    adapter.merge(
        target_table=table_name,
        source_table=df,
        target_columns_to_types={
            "id": exp.DataType.build("int"),
            "ts": exp.DataType.build("TIMESTAMP"),
        },
        unique_key=[exp.to_identifier("id"), exp.to_column("ts")],
        physical_properties={"mssql_merge_exists": True},
    )

    assert to_sql_calls(adapter) == [
        f"""IF NOT EXISTS (SELECT * FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME = '__temp_target_{temp_table_id}') EXEC('CREATE TABLE [__temp_target_{temp_table_id}] ([id] INT, [ts] DATETIME2(6))');""",
        f"MERGE INTO [target] AS [__MERGE_TARGET__] USING (SELECT CAST([id] AS INT) AS [id], CAST([ts] AS DATETIME2(6)) AS [ts] FROM [__temp_target_{temp_table_id}]) AS [__MERGE_SOURCE__] ON [__MERGE_TARGET__].[id] = [__MERGE_SOURCE__].[id] AND [__MERGE_TARGET__].[ts] = [__MERGE_SOURCE__].[ts] WHEN NOT MATCHED THEN INSERT ([id], [ts]) VALUES ([__MERGE_SOURCE__].[id], [__MERGE_SOURCE__].[ts]);",
        f"DROP TABLE IF EXISTS [__temp_target_{temp_table_id}];",
    ]


def test_comments(make_mocked_engine_adapter: t.Callable, mocker: MockerFixture):
    adapter = make_mocked_engine_adapter(FabricEngineAdapter)
    comment = "\\"

    create_table_comment_mock = mocker.patch.object(adapter, "_create_table_comment")
    create_column_comments_mock = mocker.patch.object(adapter, "_create_column_comments")
    mocker.patch.object(adapter, "_create_table")

    adapter.create_table(
        "test_table",
        {"a": exp.DataType.build("INT"), "b": exp.DataType.build("INT")},
        table_description=comment,
        column_descriptions={"a": comment},
    )

    create_table_comment_mock.assert_not_called()
    create_column_comments_mock.assert_not_called()
    assert to_sql_calls(adapter) == []


def test_concat_columns_uses_varchar_max(adapter: FabricEngineAdapter):
    # Inherited from MSSQL: a CAST to VARCHAR without a length truncates to 30 characters
    columns_to_types = {
        "id": exp.DataType.build("UNIQUEIDENTIFIER", dialect=adapter.dialect),
        "name": exp.DataType.build("VARCHAR(100)", dialect=adapter.dialect),
    }

    assert (
        adapter.concat_columns(columns_to_types).sql(dialect=adapter.dialect)
        == "COALESCE(CAST(id AS VARCHAR(MAX)), '') + ',' + COALESCE(CAST(name AS VARCHAR(MAX)), '')"
    )


def test_create_catalog_uses_raw_warehouse_name(
    adapter: FabricEngineAdapter, fabric_http_client: FabricHttpClient
) -> None:
    adapter._connection_pool.set_attribute("api_client", fabric_http_client)
    session = fabric_http_client.session
    session.post.return_value.status_code = 201

    adapter.create_catalog(exp.to_identifier("sales-west__dev", quoted=True))

    session.post.assert_called_once()
    assert session.post.call_args.kwargs["json"]["displayName"] == "sales-west__dev"


def test_create_warehouse_already_exists_is_noop(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
) -> None:
    fabric_http_client.session.post.return_value = _conflict_response(
        mocker, "ItemDisplayNameAlreadyInUse"
    )

    fabric_http_client.create_warehouse("my_warehouse")

    fabric_http_client.session.post.assert_called_once()


def test_create_warehouse_unrelated_conflict_still_raises(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
) -> None:
    fabric_http_client.session.post.return_value = _conflict_response(mocker, "SomeOtherError")

    with pytest.raises(requests.HTTPError):
        fabric_http_client.create_warehouse("my_warehouse")


def test_get_data_objects_uses_configured_default_catalog(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
) -> None:
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="ci_abc",
        database="ci_abc",
        patch_get_data_objects=False,
    )
    assert adapter._target_catalog is None
    assert adapter.get_current_catalog() == "ci_abc"

    mocker.patch.object(
        adapter,
        "fetchdf",
        return_value=pd.DataFrame([{"name": "test_table", "schema_name": "dbo", "type": "TABLE"}]),
    )

    assert adapter.get_data_objects("ci_abc.dbo") == [
        DataObject(
            catalog="ci_abc",
            schema="dbo",
            name="test_table",
            type=DataObjectType.TABLE,
        )
    ]


def test_get_data_objects_cache_hits_for_default_catalog(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
) -> None:
    """Listing fills catalog on the return value. Cache must still hit."""
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="ci_abc",
        database="ci_abc",
        patch_get_data_objects=False,
    )
    fetchdf = mocker.patch.object(
        adapter,
        "fetchdf",
        return_value=pd.DataFrame([{"name": "t", "schema_name": "dbo", "type": "TABLE"}]),
    )

    first = adapter.get_data_objects("ci_abc.dbo", {"t"}, safe_to_cache=True)
    second = adapter.get_data_objects("ci_abc.dbo", {"t"}, safe_to_cache=True)

    assert first[0].catalog == "ci_abc"
    assert second[0].catalog == "ci_abc"
    assert fetchdf.call_count == 1


def test_get_data_objects_labels_connected_warehouse_after_lazy_restore(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
) -> None:
    """Logical target is the default; the connection is still on planning.

    The public catalog is the configured warehouse. The unqualified list must
    still be planning, because that is the warehouse the query hits.
    ci_abc.dbo must still switch.
    """
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="ci_abc",
        database="ci_abc",
        patch_get_data_objects=False,
    )
    adapter.set_current_catalog("planning")
    adapter._connection_pool.get()
    adapter.set_current_catalog(None)
    assert adapter._target_catalog is None
    assert adapter._connected_catalog == "planning"
    assert adapter.get_current_catalog() == "ci_abc"

    fetchdf = mocker.patch.object(
        adapter,
        "fetchdf",
        return_value=pd.DataFrame([{"name": "t", "schema_name": "dbo", "type": "TABLE"}]),
    )

    objects = adapter.get_data_objects("dbo")

    assert objects == [
        DataObject(
            catalog="planning",
            schema="dbo",
            name="t",
            type=DataObjectType.TABLE,
        )
    ]

    assert adapter.get_data_objects("ci_abc.dbo") == [
        DataObject(
            catalog="ci_abc",
            schema="dbo",
            name="t",
            type=DataObjectType.TABLE,
        )
    ]
    assert fetchdf.call_count == 2


def test_get_data_objects_non_default_warehouse_skips_default_cache(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
) -> None:
    """dbo and ci_abc.dbo share the base cache key. planning must not use that entry."""
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="ci_abc",
        database="ci_abc",
        patch_get_data_objects=False,
    )
    frames = {
        "default": pd.DataFrame([{"name": "t", "schema_name": "dbo", "type": "TABLE"}]),
        "planning": pd.DataFrame([{"name": "t", "schema_name": "dbo", "type": "VIEW"}]),
    }
    current = {"warehouse": "default"}
    mocker.patch.object(
        adapter, "fetchdf", side_effect=lambda *_args, **_kwargs: frames[current["warehouse"]]
    )

    cached = adapter.get_data_objects("ci_abc.dbo", {"t"}, safe_to_cache=True)
    assert cached[0].type == DataObjectType.TABLE

    adapter.set_current_catalog("planning")
    adapter._connection_pool.get()
    adapter.set_current_catalog(None)
    current["warehouse"] = "planning"
    listed = adapter.get_data_objects("dbo", {"t"}, safe_to_cache=True)
    assert listed[0].catalog == "planning"
    assert listed[0].type == DataObjectType.VIEW

    again = adapter.get_data_objects("ci_abc.dbo", {"t"}, safe_to_cache=True)
    assert again[0].catalog == "ci_abc"
    assert again[0].type == DataObjectType.TABLE


def test_drop_data_object_default_catalog_drops_without_requalifying(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
) -> None:
    """DROP SQL has no warehouse. Prove it ran on ci_abc, without reconnecting."""
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="ci_abc",
        database="ci_abc",
    )
    close = mocker.spy(adapter._connection_pool, "close")
    catalogs_at_execute = _record_catalogs_at_execute(adapter)

    adapter.drop_data_object(
        DataObject(catalog="ci_abc", schema="dbo", name="v", type=DataObjectType.VIEW)
    )

    close.assert_not_called()
    assert catalogs_at_execute == ["ci_abc"]
    assert to_sql_calls(adapter) == ["DROP VIEW IF EXISTS [dbo].[v];"]


def test_drop_data_object_default_catalog_reconnects_when_connected_elsewhere(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
) -> None:
    """DROP SQL has no warehouse. Prove it ran on ci_abc, then restored planning."""
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="ci_abc",
        database="ci_abc",
    )
    adapter.set_current_catalog("planning")
    adapter._connection_pool.get()
    assert adapter.get_current_catalog() == "planning"
    close = mocker.spy(adapter._connection_pool, "close")
    catalogs_at_execute = _record_catalogs_at_execute(adapter)

    adapter.drop_data_object(
        DataObject(catalog="ci_abc", schema="dbo", name="v", type=DataObjectType.VIEW)
    )

    assert catalogs_at_execute == ["ci_abc"]
    assert adapter.get_current_catalog() == "planning"
    assert close.call_count == 2
    assert "DROP VIEW IF EXISTS [dbo].[v];" in to_sql_calls(adapter)


@pytest.mark.parametrize("restore_to_default", [False, True])
def test_drop_catalog_closes_connections_held_by_other_threads(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
    restore_to_default: bool,
):
    """Another thread's connection or target on the dropped warehouse must not survive."""
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="core",
        database="core",
        multithreaded=True,
    )
    pool = adapter._connection_pool

    def worker() -> None:
        pool.get()
        adapter.set_current_catalog("core__dev")
        pool.get()
        if restore_to_default:
            # Lazy restore: target goes back to default, connection stays on core__dev.
            adapter.set_current_catalog(None)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert "core__dev" in pool.get_all_attributes("connected_catalog")

    # The calling thread is on the default catalog and does not reference core__dev.
    assert adapter._connected_catalog is None
    assert adapter.get_current_catalog() == "core"

    api_client = mocker.MagicMock()
    pool.set_attribute("api_client", api_client)
    adapter._drop_catalog(exp.to_identifier("core__dev"))

    api_client.delete_warehouse.assert_called_once_with("core__dev")
    assert "core__dev" not in pool.get_all_attributes("connected_catalog")
    assert "core__dev" not in pool.get_all_attributes("target_catalog")


def test_drop_catalog_keeps_connections_when_unreferenced(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
):
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="core",
        database="core",
        multithreaded=True,
    )
    pool = adapter._connection_pool

    def worker() -> None:
        pool.get()
        adapter.set_current_catalog("planning")
        pool.get()

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()

    pool.set_attribute("api_client", mocker.MagicMock())
    close_all_spy = mocker.spy(pool, "close_all")

    adapter._drop_catalog(exp.to_identifier("core__dev"))

    close_all_spy.assert_not_called()
    assert "planning" in pool.get_all_attributes("connected_catalog")


def test_drop_catalog_clears_target_only_state_of_other_threads(mocker: MockerFixture):
    """A dead thread whose target names the dropped warehouse must not leak into new connections."""
    targets: t.List[t.Optional[str]] = []

    def factory(*args: t.Any, **kwargs: t.Any) -> t.Any:
        targets.append(kwargs.get("target_catalog"))
        return mocker.NonCallableMock()

    adapter = FabricEngineAdapter(
        factory,
        dialect="fabric",
        default_catalog="core",
        database="core",
        multithreaded=True,
    )
    pool = adapter._connection_pool

    def worker() -> None:
        # Switching closes this thread's connection and leaves only the target set.
        adapter.set_current_catalog("core__dev")

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert "core__dev" in pool.get_all_attributes("target_catalog")

    pool.set_attribute("api_client", mocker.MagicMock())
    adapter._drop_catalog(exp.to_identifier("core__dev"))

    assert "core__dev" not in pool.get_all_attributes("target_catalog")
    assert "core__dev" not in pool.get_all_attributes("connected_catalog")

    targets.clear()
    pool.get()
    assert targets == [None]


def test_drop_catalog_of_default_warehouse_closes_for_fresh_thread(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
):
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="core",
        database="core",
        multithreaded=True,
    )
    pool = adapter._connection_pool
    pool.set_attribute("api_client", mocker.MagicMock())
    close_all_spy = mocker.spy(pool, "close_all")

    adapter._drop_catalog(exp.to_identifier("core"))

    assert close_all_spy.call_count == 1


def test_drop_catalog_closes_when_thread_state_cannot_be_inspected(
    make_mocked_engine_adapter: t.Callable,
    mocker: MockerFixture,
):
    adapter = make_mocked_engine_adapter(
        FabricEngineAdapter,
        default_catalog="core",
        database="core",
        multithreaded=True,
    )
    pool = adapter._connection_pool
    pool.set_attribute("api_client", mocker.MagicMock())
    mocker.patch.object(
        pool, "get_all_attributes", side_effect=RuntimeError("dictionary changed size")
    )
    close_all_spy = mocker.spy(pool, "close_all")

    adapter._drop_catalog(exp.to_identifier("core__dev"))

    assert close_all_spy.call_count == 1


def test_connection_factory_failure_logs_target_warehouse(caplog: pytest.LogCaptureFixture):
    def factory(*args: t.Any, **kwargs: t.Any) -> t.Any:
        raise RuntimeError("boom")

    adapter = FabricEngineAdapter(
        factory, dialect="fabric", default_catalog="core", database="core"
    )
    adapter._target_catalog = "core__dev"

    with caplog.at_level("WARNING"), pytest.raises(RuntimeError, match="boom"):
        adapter._connection_pool.get()

    assert "core__dev" in caplog.text


LOGIN_REJECTED = RuntimeError(
    "('28000', '[28000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Could not login "
    "because the authentication failed. (18456) (SQLDriverConnect)')"
)


def _adapter_with_factory(factory: t.Callable) -> FabricEngineAdapter:
    return FabricEngineAdapter(factory, dialect="fabric", default_catalog="core", database="core")


def _drop_warehouse(client: FabricHttpClient, mocker: MockerFixture) -> None:
    client.session.get.return_value = _warehouses_response(mocker, ("core__dev", "id"))
    client.session.delete.return_value = _delete_response(mocker, 200)
    client.delete_warehouse("core__dev")


def test_login_rejection_is_retried_after_recent_drop_from_another_adapter(
    fabric_http_client: FabricHttpClient,
    mocker: MockerFixture,
):
    sleep = mocker.patch("time.sleep")
    _drop_warehouse(fabric_http_client, mocker)
    factory = mocker.MagicMock(side_effect=[LOGIN_REJECTED, LOGIN_REJECTED, "connection"])
    adapter = _adapter_with_factory(factory)

    assert adapter._connection_pool.get() == "connection"
    assert factory.call_count == 3
    assert sleep.call_count == 2


def test_login_rejection_is_not_retried_without_recent_drop(mocker: MockerFixture):
    sleep = mocker.patch("time.sleep")
    factory = mocker.MagicMock(side_effect=LOGIN_REJECTED)
    adapter = _adapter_with_factory(factory)

    with pytest.raises(RuntimeError, match="18456"):
        adapter._connection_pool.get()

    assert factory.call_count == 1
    sleep.assert_not_called()


def test_login_rejection_is_not_retried_after_drop_expires(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
):
    mocker.patch("time.sleep")
    _drop_warehouse(fabric_http_client, mocker)
    mocker.patch("time.monotonic", return_value=time.monotonic() + 3600)
    factory = mocker.MagicMock(side_effect=LOGIN_REJECTED)
    adapter = _adapter_with_factory(factory)

    with pytest.raises(RuntimeError, match="18456"):
        adapter._connection_pool.get()

    assert factory.call_count == 1


def test_other_connection_errors_are_not_retried_after_drop(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
):
    sleep = mocker.patch("time.sleep")
    _drop_warehouse(fabric_http_client, mocker)
    factory = mocker.MagicMock(side_effect=RuntimeError("network unreachable"))
    adapter = _adapter_with_factory(factory)

    with pytest.raises(RuntimeError, match="network unreachable"):
        adapter._connection_pool.get()

    assert factory.call_count == 1
    sleep.assert_not_called()


def test_login_rejection_is_retried_after_dropped_warehouse_is_recreated(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
):
    mocker.patch("time.sleep")
    _drop_warehouse(fabric_http_client, mocker)
    factory = mocker.MagicMock(side_effect=[LOGIN_REJECTED, "connection"])
    adapter = _adapter_with_factory(factory)
    adapter._connection_pool.set_attribute("api_client", mocker.MagicMock())
    adapter._create_catalog(exp.to_identifier("core__dev"))

    assert adapter._connection_pool.get() == "connection"
    assert factory.call_count == 2


def test_login_rejection_is_not_retried_when_there_was_no_warehouse_to_drop(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
):
    fabric_http_client.session.get.return_value = _warehouses_response(mocker)
    fabric_http_client.delete_warehouse("core__dev")
    factory = mocker.MagicMock(side_effect=LOGIN_REJECTED)
    adapter = _adapter_with_factory(factory)

    with pytest.raises(RuntimeError, match="18456"):
        adapter._connection_pool.get()

    assert factory.call_count == 1


def test_login_rejection_is_raised_when_retries_run_out(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    mocker.patch("time.sleep")
    _drop_warehouse(fabric_http_client, mocker)
    factory = mocker.MagicMock(side_effect=LOGIN_REJECTED)
    adapter = _adapter_with_factory(factory)
    adapter._target_catalog = "other"

    with caplog.at_level("WARNING"), pytest.raises(RuntimeError) as exc_info:
        adapter._connection_pool.get()

    assert exc_info.value is LOGIN_REJECTED
    assert factory.call_count > 1
    assert "other" in caplog.text


def _warehouses_response(mocker: MockerFixture, *warehouses: t.Tuple[str, str]) -> t.Any:
    resp = mocker.MagicMock()
    resp.json.return_value = {"value": [{"displayName": n, "id": i} for n, i in warehouses]}
    return resp


def _delete_response(mocker: MockerFixture, status_code: int) -> t.Any:
    resp = mocker.MagicMock()
    resp.status_code = status_code
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(response=resp)
    return resp


def test_drop_catalog_uses_raw_warehouse_name(
    adapter: FabricEngineAdapter, fabric_http_client: FabricHttpClient, mocker: MockerFixture
) -> None:
    warehouse_name = "sales-west__dev"
    pool = adapter._connection_pool
    adapter.set_current_catalog(warehouse_name)
    pool.get()
    adapter.set_current_catalog(None)
    assert adapter._connected_catalog == warehouse_name

    pool.set_attribute("api_client", fabric_http_client)
    session = fabric_http_client.session
    session.get.return_value = _warehouses_response(
        mocker, (f"[{warehouse_name}]", "bracketed-id"), (warehouse_name, "dev-id")
    )
    session.delete.return_value = _delete_response(mocker, 200)

    adapter.drop_catalog(exp.to_identifier(warehouse_name, quoted=True))

    session.delete.assert_called_once_with(fabric_http_client._endpoint_url("warehouses/dev-id"))
    assert adapter._connected_catalog is None


def test_delete_warehouse_tries_every_id_with_the_name(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    mocker.patch("time.sleep")
    session = fabric_http_client.session
    session.get.return_value = _warehouses_response(mocker, ("wh", "stale-id"), ("wh", "new-id"))
    session.delete.side_effect = [_delete_response(mocker, 404), _delete_response(mocker, 200)]

    with caplog.at_level("INFO"):
        fabric_http_client.delete_warehouse("wh")

    assert [c.args[0].rsplit("/", 1)[1] for c in session.delete.call_args_list] == [
        "stale-id",
        "new-id",
    ]
    assert "Successfully deleted Fabric warehouse: wh" in caplog.text
    assert "200" in caplog.text


def test_delete_warehouse_relists_when_only_stale_id_is_listed(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
) -> None:
    sleep = mocker.patch("time.sleep")
    session = fabric_http_client.session
    session.get.side_effect = [
        _warehouses_response(mocker, ("wh", "stale-id")),
        _warehouses_response(mocker),
        _warehouses_response(mocker, ("wh", "new-id")),
    ]
    session.delete.side_effect = [_delete_response(mocker, 404), _delete_response(mocker, 202)]

    fabric_http_client.delete_warehouse("wh")

    assert session.delete.call_count == 2
    assert session.delete.call_args.args[0].endswith("/new-id")
    assert sleep.call_count == 2


def test_delete_warehouse_succeeds_when_name_stays_absent_after_404(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
) -> None:
    mocker.patch("time.sleep")
    session = fabric_http_client.session
    session.get.side_effect = [
        _warehouses_response(mocker, ("wh", "stale-id")),
        *[_warehouses_response(mocker)] * (fabric_module._DELETE_ATTEMPTS - 1),
    ]
    session.delete.return_value = _delete_response(mocker, 404)

    fabric_http_client.delete_warehouse("wh")

    assert session.delete.call_count == 1


def test_delete_warehouse_raises_naming_warehouse_when_never_resolved(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
) -> None:
    mocker.patch("time.sleep")
    session = fabric_http_client.session
    session.get.return_value = _warehouses_response(mocker, ("wh", "stale-id"))
    session.delete.return_value = _delete_response(mocker, 404)

    with pytest.raises(SQLMeshError, match="wh"):
        fabric_http_client.delete_warehouse("wh")


def test_delete_warehouse_non_404_error_raises_immediately(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
) -> None:
    sleep = mocker.patch("time.sleep")
    session = fabric_http_client.session
    session.get.return_value = _warehouses_response(mocker, ("wh", "id-1"), ("wh", "id-2"))
    session.delete.return_value = _delete_response(mocker, 500)

    with pytest.raises(requests.HTTPError):
        fabric_http_client.delete_warehouse("wh")

    assert session.delete.call_count == 1
    sleep.assert_not_called()


def test_delete_warehouse_missing_name_respects_if_exists(
    fabric_http_client: FabricHttpClient, mocker: MockerFixture
) -> None:
    fabric_http_client.session.get.return_value = _warehouses_response(mocker, ("other", "id"))

    fabric_http_client.delete_warehouse("wh")
    with pytest.raises(SQLMeshError):
        fabric_http_client.delete_warehouse("wh", if_exists=False)

    fabric_http_client.session.delete.assert_not_called()
