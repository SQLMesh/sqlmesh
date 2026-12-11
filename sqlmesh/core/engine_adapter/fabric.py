from __future__ import annotations

import contextlib
import typing as t
import logging
import requests
import time
from functools import cached_property
from sqlglot import exp
from tenacity import (
    Retrying,
    retry,
    retry_if_exception,
    retry_if_result,
    stop_after_attempt,
    wait_exponential,
)
from sqlmesh.core.engine_adapter.mssql import MSSQLEngineAdapter
from sqlmesh.core.dialect import make_drop_exp, to_schema
from sqlmesh.core.engine_adapter.shared import (
    CommentCreationTable,
    CommentCreationView,
    DataObject,
    InsertOverwriteStrategy,
)
from sqlmesh.utils.errors import SQLMeshError
from sqlmesh.utils.connection_pool import ConnectionPool
from sqlmesh.core.schema_diff import TableAlterOperation
from sqlmesh.utils import random_id

logger = logging.getLogger(__name__)

if t.TYPE_CHECKING:
    from sqlmesh.core._typing import TableName
    from sqlmesh.core.engine_adapter._typing import QueryOrDF


# time.monotonic() of the last warehouse deletion by any adapter in this process.
_last_warehouse_drop: t.Optional[float] = None
# Fabric rejects new logins to other warehouses for a short while after a delete.
_LOGIN_RETRY_WINDOW_SECONDS = 120
_DELETE_ATTEMPTS = 5
_DELETE_RETRY_WAIT_SECONDS = 5


def _login_retryable(error: BaseException) -> bool:
    # Match on text, since pyodbc and mssql-python raise different exception classes.
    return (
        "18456" in str(error)
        and _last_warehouse_drop is not None
        and time.monotonic() - _last_warehouse_drop < _LOGIN_RETRY_WINDOW_SECONDS
    )


class FabricEngineAdapter(MSSQLEngineAdapter):
    """
    Adapter for Microsoft Fabric.
    """

    DIALECT = "fabric"
    SUPPORTS_INDEXES = False
    # Set per instance in __init__.
    SUPPORTS_TRANSACTIONS = False
    SUPPORTS_CREATE_DROP_CATALOG = True
    INSERT_OVERWRITE_STRATEGY = InsertOverwriteStrategy.DELETE_INSERT
    # There is no standard method to handle comments in Fabric for now, so we disable it.
    # Otherwise, it would be inherited from MSSQL and would not work.
    COMMENT_CREATION_TABLE = CommentCreationTable.UNSUPPORTED
    COMMENT_CREATION_VIEW = CommentCreationView.UNSUPPORTED

    def __init__(
        self, connection_factory_or_pool: t.Union[t.Callable, t.Any], *args: t.Any, **kwargs: t.Any
    ) -> None:
        # Wrap connection factory to support changing the catalog dynamically at runtime
        if not isinstance(connection_factory_or_pool, ConnectionPool):
            original_connection_factory = connection_factory_or_pool

            def connection_factory(*args: t.Any, **kwargs: t.Any) -> t.Any:
                target_catalog = self._target_catalog
                try:
                    # Retries only apply right after this process dropped a warehouse,
                    # so bad credentials still fail on the first attempt. Keep the total wait
                    # short (about 30 seconds), because the pool holds its lock meanwhile.
                    for attempt in Retrying(
                        retry=retry_if_exception(_login_retryable),
                        wait=wait_exponential(multiplier=2, max=15),
                        stop=stop_after_attempt(5),
                        reraise=True,
                    ):
                        with attempt:
                            connection = original_connection_factory(
                                target_catalog=target_catalog, *args, **kwargs
                            )
                            # Record the warehouse only once a connection is really open.
                            self._connected_catalog = target_catalog
                            self._connection_open = True
                            return connection
                except Exception:
                    logger.warning(
                        "Failed to create Fabric connection to warehouse '%s'",
                        self._catalog_state_label(target_catalog),
                    )
                    raise

            connection_factory_or_pool = connection_factory

        super().__init__(connection_factory_or_pool, *args, **kwargs)
        # With autocommit each statement commits on its own, so begin / rollback do nothing.
        # A missing setting means autocommit is off, which is the MSSQL driver default.
        # Connection configs always pass the setting explicitly.
        self.SUPPORTS_TRANSACTIONS = not self._extra_config.get("autocommit")

    @property
    def _target_catalog(self) -> t.Optional[str]:
        return self._connection_pool.get_attribute("target_catalog")

    @_target_catalog.setter
    def _target_catalog(self, value: t.Optional[str]) -> None:
        self._connection_pool.set_attribute("target_catalog", value)

    @property
    def _connected_catalog(self) -> t.Optional[str]:
        """Catalog the currently-open thread-local connection is actually using."""
        return self._connection_pool.get_attribute("connected_catalog")

    @_connected_catalog.setter
    def _connected_catalog(self, value: t.Optional[str]) -> None:
        self._connection_pool.set_attribute("connected_catalog", value)

    @property
    def _connection_open(self) -> bool:
        """Whether this thread has an open connection. Cleared when the pool closes."""
        return bool(self._connection_pool.get_attribute("connection_open"))

    @_connection_open.setter
    def _connection_open(self, value: bool) -> None:
        self._connection_pool.set_attribute("connection_open", value)

    def _normalize_catalog(self, catalog_name: t.Optional[str]) -> t.Optional[str]:
        if not catalog_name:
            return None

        default_catalog = self._default_catalog or self._extra_config.get("database")
        if default_catalog and catalog_name == default_catalog:
            return None

        return catalog_name

    def _catalog_state_label(self, catalog_name: t.Optional[str]) -> str:
        return (
            catalog_name
            or self._default_catalog
            or self._extra_config.get("database")
            or "<default>"
        )

    def _resolved_catalog(self) -> t.Optional[str]:
        # A lazy restore sets the logical target back to the default but leaves
        # the open connection on the previous warehouse. Name that connection,
        # because that is the warehouse the query hits.
        connected_catalog = self._normalize_catalog(self._connected_catalog)
        if self._normalize_catalog(self._target_catalog) is None and connected_catalog:
            return connected_catalog
        return self.get_current_catalog()

    @property
    def api_client(self) -> FabricHttpClient:
        # the requests Session is not guaranteed to be threadsafe
        # so we create a http client per thread on demand
        if existing_client := self._connection_pool.get_attribute("api_client"):
            return existing_client

        tenant_id: t.Optional[str] = self._extra_config.get("tenant_id")
        workspace_id: t.Optional[str] = self._extra_config.get("workspace_id")
        client_id: t.Optional[str] = self._extra_config.get("user")
        client_secret: t.Optional[str] = self._extra_config.get("password")

        if not tenant_id or not client_id or not client_secret:
            raise SQLMeshError(
                "Service Principal authentication requires tenant_id, client_id, and client_secret "
                "in the Fabric connection configuration"
            )

        if not workspace_id:
            raise SQLMeshError(
                "Fabric requires the workspace_id to be configured in the connection configuration to create / drop catalogs"
            )

        client = FabricHttpClient(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            client_id=client_id,
            client_secret=client_secret,
        )

        self._connection_pool.set_attribute("api_client", client)
        return client

    def _create_catalog(self, catalog_name: exp.Identifier) -> None:
        """Create a catalog (warehouse) in Microsoft Fabric via REST API."""
        warehouse_name = catalog_name.sql(dialect=self.dialect, identify=False)
        logger.info(f"Creating Fabric warehouse: {warehouse_name}")

        self.api_client.create_warehouse(warehouse_name)

    def _drop_catalog(self, catalog_name: exp.Identifier) -> None:
        """Drop a catalog (warehouse) in Microsoft Fabric via REST API."""
        warehouse_name = catalog_name.sql(dialect=self.dialect, identify=False)

        logger.info(f"Deleting Fabric warehouse: {warehouse_name}")
        self.api_client.delete_warehouse(warehouse_name)

        # Close all connections if any thread may be using the dropped warehouse.
        # Fabric validates the DATABASE= connection argument and raises
        # 'Authentication Failed' when it points at a non-existent warehouse.
        # A thread that switched to this warehouse and lazily restored keeps its
        # connection open on it, and a thread's logical target can still name it.
        # Both are thread-local, so inspect the attributes of every thread, not
        # only the calling one. Neutral values fall back to the configured default.
        # The calling thread's current catalog is also checked because a thread with
        # no attributes yet still resolves to the default warehouse.
        # Closing resets every thread's catalog state, which is acceptable because
        # warehouses are only dropped during janitor / environment cleanup.
        default_db = self._extra_config.get("database")
        matched: t.List[str] = []
        if self.get_current_catalog() == warehouse_name:
            matched.append("current_catalog")
        try:
            for key in ("target_catalog", "connected_catalog"):
                if any(
                    (self._normalize_catalog(catalog) or default_db) == warehouse_name
                    for catalog in self._connection_pool.get_all_attributes(key)
                ):
                    matched.append(key)
        except RuntimeError:
            # get_all_attributes iterates without a lock, so a thread starting up
            # can resize the dict mid-iteration. Be conservative and close.
            logger.info(
                "Could not inspect all threads' catalog state; closing connections "
                "after dropping Fabric warehouse '%s'",
                warehouse_name,
            )
            matched.append("unknown")
        if matched:
            logger.info(
                "Closing all connections after dropping Fabric warehouse '%s' (matched: %s)",
                warehouse_name,
                ", ".join(matched),
            )
            self.close()

    def _get_current_catalog_for_set_catalog(self) -> t.Optional[str]:
        """Override of EngineAdapter._get_current_catalog_for_set_catalog.

        The base method returns get_current_catalog(). @set_catalog saves that
        value and writes it back with set_current_catalog. Fabric's public method
        returns the configured warehouse name, so restoring it would reconnect.
        This returns the normalized internal target instead. None is that default,
        and restoring None skips the reconnect.
        """
        return self._normalize_catalog(self._target_catalog)

    def get_current_catalog(self) -> t.Optional[str]:
        """Return the warehouse name for the current thread.

        The configured default stays None internally so set_current_catalog can
        skip a reconnect. Callers still receive that warehouse's name. None is
        returned only when no warehouse is configured.
        """
        explicit_catalog = self._normalize_catalog(self._target_catalog)
        if explicit_catalog:
            return explicit_catalog
        return self._default_catalog or self._extra_config.get("database")

    def set_current_catalog(self, catalog_name: t.Optional[str]) -> None:
        """
        Set the current catalog for Microsoft Fabric connections.

        Override to handle Fabric's stateless session limitation where USE statements
        don't persist across queries. Instead, we close existing connections and
        recreate them with the new catalog in the connection configuration.

        Args:
            catalog_name: The name of the catalog (warehouse) to switch to.
                The configured default catalog is treated as the neutral state.

        Note:
            Fabric doesn't support catalog switching via USE statements because each
            statement runs as an independent session. This method works around this
            limitation by updating the connection pool with new catalog configuration.

        See:
            https://learn.microsoft.com/en-us/fabric/data-warehouse/sql-query-editor#limitations
        """
        self._set_current_catalog(catalog_name, commit_before_close=True)

    def _set_current_catalog(
        self, catalog_name: t.Optional[str], *, commit_before_close: bool
    ) -> None:
        target_catalog = self._normalize_catalog(catalog_name)
        explicit_default_catalog = catalog_name is not None and target_catalog is None
        connected_catalog = self._normalize_catalog(self._connected_catalog)

        # Compare the internal sentinel, not get_current_catalog(). That method
        # returns the configured warehouse name when this sentinel is None.
        # An explicit request for the default catalog must also match the catalog
        # used by the open connection. A lazy restore with None only updates the
        # logical target and intentionally leaves that connection in place.
        if self._normalize_catalog(self._target_catalog) == target_catalog and (
            not explicit_default_catalog or connected_catalog is None
        ):
            logger.debug("Already using requested Fabric catalog state, no action needed")
            return

        # Decide whether the open connection needs to be replaced.
        #
        # The set_catalog decorator restores the previous catalog (often None)
        # after every catalog-scoped call.  For Fabric, a connection close +
        # reopen is expensive because each new connection goes through ODBC and
        # the Fabric gateway.  We therefore apply lazy connection management:
        #
        #  * When restoring to neutral (target=None): just update _target_catalog.
        #    The existing connection stays alive and will be reused or replaced
        #    on the next real switch, avoiding a pointless bounce through the
        #    default catalog.
        #
        #  * When switching to a non-neutral catalog: only close/reopen if the
        #    open connection is already on a different catalog.  If a previous
        #    restore-to-neutral left the connection on the right catalog, we
        #    skip the close entirely.
        needs_reconnect = (target_catalog is not None or explicit_default_catalog) and (
            connected_catalog != target_catalog
        )

        if needs_reconnect:
            # In autocommit mode each statement has already committed, so switching
            # warehouses cannot split a transaction. Mocks and unknown drivers count as
            # transactional unless they report autocommit as exactly True.
            if (
                self._connection_pool.is_transaction_active
                and getattr(self._connection_pool.get(), "autocommit", False) is not True
            ):
                raise SQLMeshError(
                    f"Cannot switch Fabric catalog from '{self._catalog_state_label(connected_catalog)}' "
                    f"to '{self._catalog_state_label(target_catalog)}' during an active transaction"
                )

            logger.info(
                "Switching connection from catalog '%s' to '%s'",
                self._catalog_state_label(connected_catalog),
                self._catalog_state_label(target_catalog),
            )
            if commit_before_close and self._connection_open:
                # Preserve the public switch's workaround for snapshot-isolation errors.
                # Skipped without an open connection, since committing would open one.
                self._connection_pool.commit()
            # note: close() on the pool (not self.close()) to only affect this
            # thread's connection rather than all threads.
            self._connection_pool.close()
        else:
            logger.debug(
                "Updating catalog target to '%s' (connection remains on '%s')",
                self._catalog_state_label(target_catalog),
                self._catalog_state_label(connected_catalog),
            )

        self._target_catalog = target_catalog

    @contextlib.contextmanager
    def transaction(
        self,
        condition: t.Optional[bool] = None,
        *,
        catalog: t.Optional[str] = None,
    ) -> t.Iterator[None]:
        if (
            catalog is None
            or not self.SUPPORTS_TRANSACTIONS
            or (condition is not None and not condition)
        ):
            # Without a transaction there is nothing to keep on one warehouse, and the
            # @set_catalog methods select the warehouse they need themselves.
            with super().transaction(condition):
                yield
            return

        previous_catalog = self._get_current_catalog_for_set_catalog()
        was_active = self._connection_pool.is_transaction_active
        self._set_current_catalog(catalog, commit_before_close=False)
        try:
            with super().transaction(condition, catalog=catalog):
                yield
        except BaseException:
            if not was_active:
                # A failed rollback can leave pending writes even after the pool clears its flag.
                # Closing also clears the catalog state, and no connection is open now, so the
                # finally block below restores the previous target on its own.
                self._connection_pool.close()
            raise
        finally:
            self._set_current_catalog(previous_catalog, commit_before_close=False)

    def _reset_connection_for_transaction(self, catalog: t.Optional[str]) -> None:
        # Closing the pool clears the catalog attributes used to open the next connection,
        # so restore the target. Without an explicit catalog, keep the previous target: a lazy
        # restore leaves it on the default warehouse, which must not become the thread's target.
        selected_catalog = self._normalize_catalog(
            self._target_catalog if catalog is None else catalog
        )
        super()._reset_connection_for_transaction(catalog)
        self._target_catalog = selected_catalog

    @contextlib.contextmanager
    def temp_table(
        self,
        query_or_df: QueryOrDF,
        name: TableName = "diff",
        target_columns_to_types: t.Optional[t.Dict[str, exp.DataType]] = None,
        source_columns: t.Optional[t.List[str]] = None,
        **kwargs: t.Any,
    ) -> t.Iterator[exp.Table]:
        # @set_catalog strips the warehouse from names before calling methods such as
        # replace_query(), which copies a self-referencing SCD2 target into a temp table.
        # The base method would qualify that name with the default warehouse instead of the
        # one the caller selected, reading the wrong table and reconnecting mid-transaction.
        table = exp.to_table(name)
        selected_catalog = self._normalize_catalog(self._target_catalog)
        if table.db and not table.catalog and selected_catalog:
            # Copy: the base method sets the catalog in place on the caller's expression.
            table = table.copy()
            table.set("catalog", exp.to_identifier(selected_catalog))
            name = table

        # Open the base method's transaction on the scratch table's warehouse, so a
        # pre-ping reconnect lands there rather than on the default warehouse.
        scratch_catalog = (table.catalog or self.default_catalog) if table.db else None
        with (
            self.transaction(catalog=scratch_catalog),
            super().temp_table(
                query_or_df,
                name=name,
                target_columns_to_types=target_columns_to_types,
                source_columns=source_columns,
                **kwargs,
            ) as temp_table,
        ):
            yield temp_table

    def _get_data_objects(
        self, schema_name: t.Union[str, exp.Table], object_names: t.Optional[t.Set[str]] = None
    ) -> t.List[DataObject]:
        objects = super()._get_data_objects(schema_name, object_names)
        # Runs before EngineAdapter.get_data_objects writes the cache. @set_catalog
        # has already stripped the catalog, so the lookup key is schema.table.
        # MSSQL stamps get_current_catalog() here, which is now the default warehouse
        # name, and that would store catalog.schema.table instead. Blank that name so the
        # stored key matches. get_data_objects puts it back on the objects it returns.
        default_catalog = self._default_catalog or self._extra_config.get("database")
        if not default_catalog:
            return objects
        return [
            DataObject(
                catalog=None if obj.catalog == default_catalog else obj.catalog,
                schema=obj.schema_name,
                name=obj.name,
                type=obj.type,
                clustering_key=obj.clustering_key,
            )
            for obj in objects
        ]

    def get_data_objects(
        self,
        schema_name: t.Union[str, exp.Table],
        object_names: t.Optional[t.Set[str]] = None,
        safe_to_cache: bool = False,
    ) -> t.List[DataObject]:
        catalog = to_schema(schema_name).catalog or self._resolved_catalog()
        default_catalog = self._default_catalog or self._extra_config.get("database")
        if catalog and catalog != default_catalog:
            objects = self._get_data_objects(schema_name, object_names)
        else:
            # Cache key is schema.table, so only the default warehouse may use it.
            objects = super().get_data_objects(schema_name, object_names, safe_to_cache)
        if not catalog:
            return objects
        return [
            DataObject(
                catalog=obj.catalog or catalog,
                schema=obj.schema_name,
                name=obj.name,
                type=obj.type,
                clustering_key=obj.clustering_key,
            )
            for obj in objects
        ]

    def alter_table(
        self,
        alter_expressions: t.Union[t.List[exp.Alter], t.List[TableAlterOperation]],
        table_format: t.Optional[str] = None,
    ) -> None:
        """
        Applies alter expressions to a table. Fabric has limited support for ALTER TABLE,
        so this method implements a workaround for column type changes.
        This method is self-contained and sets its own catalog context.
        """
        if not alter_expressions:
            return

        # Get the target table from the first expression to determine the correct catalog.
        first_op = alter_expressions[0]
        expression = first_op.expression if isinstance(first_op, TableAlterOperation) else first_op
        if not isinstance(expression, exp.Alter) or not expression.this.catalog:
            # Fallback for unexpected scenarios
            logger.warning(
                "Could not determine catalog from alter expression, executing with current context."
            )
            super().alter_table(alter_expressions)
            return

        target_catalog = expression.this.catalog
        self.set_current_catalog(target_catalog)

        with self.transaction():
            for op in alter_expressions:
                expression = op.expression if isinstance(op, TableAlterOperation) else op

                if not isinstance(expression, exp.Alter):
                    self.execute(expression)
                    continue

                for action in expression.actions:
                    table_name = expression.this

                    table_name_without_catalog = table_name.copy()
                    table_name_without_catalog.set("catalog", None)

                    is_type_change = isinstance(action, exp.AlterColumn) and action.args.get(
                        "dtype"
                    )

                    if is_type_change:
                        column_to_alter = action.this
                        new_type = action.args["dtype"]
                        temp_column_name_str = f"{column_to_alter.name}__{random_id(short=True)}"
                        temp_column_name = exp.to_identifier(temp_column_name_str)

                        logger.info(
                            "Applying workaround for column '%s' on table '%s' to change type to '%s'.",
                            column_to_alter.sql(),
                            table_name.sql(),
                            new_type.sql(),
                        )

                        # Step 1: Add a temporary column.
                        add_column_expr = exp.Alter(
                            this=table_name_without_catalog.copy(),
                            kind="TABLE",
                            actions=[
                                exp.ColumnDef(this=temp_column_name.copy(), kind=new_type.copy())
                            ],
                        )
                        add_sql = self._to_sql(add_column_expr)
                        self.execute(add_sql)

                        # Step 2: Copy and cast data.
                        update_sql = self._to_sql(
                            exp.Update(
                                this=table_name_without_catalog.copy(),
                                expressions=[
                                    exp.EQ(
                                        this=temp_column_name.copy(),
                                        expression=exp.Cast(
                                            this=column_to_alter.copy(), to=new_type.copy()
                                        ),
                                    )
                                ],
                            )
                        )
                        self.execute(update_sql)

                        # Step 3: Drop the original column.
                        drop_sql = self._to_sql(
                            exp.Alter(
                                this=table_name_without_catalog.copy(),
                                kind="TABLE",
                                actions=[make_drop_exp(column_to_alter.copy(), kind="COLUMN")],
                            )
                        )
                        self.execute(drop_sql)

                        # Step 4: Rename the temporary column.
                        old_name_qualified = f"{table_name_without_catalog.sql(dialect=self.dialect)}.{temp_column_name.sql(dialect=self.dialect)}"
                        new_name_unquoted = column_to_alter.sql(
                            dialect=self.dialect, identify=False
                        )
                        rename_sql = f"EXEC sp_rename '{old_name_qualified}', '{new_name_unquoted}', 'COLUMN'"
                        self.execute(rename_sql)
                    else:
                        # For other alterations, execute directly.
                        direct_alter_expr = exp.Alter(
                            this=table_name_without_catalog.copy(), kind="TABLE", actions=[action]
                        )
                        self.execute(direct_alter_expr)


class FabricHttpClient:
    def __init__(self, tenant_id: str, workspace_id: str, client_id: str, client_secret: str):
        self.tenant_id = tenant_id
        self.client_id = client_id
        self.client_secret = client_secret
        self.workspace_id = workspace_id

    def create_warehouse(
        self, warehouse_name: str, if_not_exists: bool = True, attempt: int = 0
    ) -> None:
        """Create a catalog (warehouse) in Microsoft Fabric via REST API."""

        # attempt count is arbitrary, it essentially equates to 5 minutes of 30 second waits
        if attempt > 10:
            raise SQLMeshError(
                f"Gave up waiting for Fabric warehouse {warehouse_name} to become available"
            )

        logger.info(f"Creating Fabric warehouse: {warehouse_name}")

        request_data = {
            "displayName": warehouse_name,
            "description": f"Warehouse created by SQLMesh: {warehouse_name}",
        }

        response = self.session.post(self._endpoint_url("warehouses"), json=request_data)

        if (
            if_not_exists
            and response.status_code in (400, 409)
            and (errorCode := response.json().get("errorCode", None))
        ):
            if errorCode == "ItemDisplayNameAlreadyInUse":
                logger.warning(f"Fabric warehouse {warehouse_name} already exists")
                return
            if errorCode == "ItemDisplayNameNotAvailableYet":
                logger.warning(f"Fabric warehouse {warehouse_name} is still spinning up; waiting")
                # Fabric error message is something like:
                #  - "Requested 'circleci_51d7087e__dev' is not available yet and is expected to become available in the upcoming minutes."
                # This seems to happen if a catalog is dropped and then a new one with the same name is immediately created.
                # There appears to be some delayed async process on the Fabric side that actually drops the warehouses and frees up the names to be used again
                time.sleep(30)
                return self.create_warehouse(
                    warehouse_name=warehouse_name, if_not_exists=if_not_exists, attempt=attempt + 1
                )

        try:
            response.raise_for_status()
        except:
            # the important information to actually debug anything is in the response body which Requests never prints
            logger.exception(
                f"Failed to create warehouse {warehouse_name}. status: {response.status_code}, body: {response.text}"
            )
            raise

        # Handle direct success (201) or async creation (202)
        if response.status_code == 201:
            logger.info(f"Successfully created Fabric warehouse: {warehouse_name}")
            return

        if response.status_code == 202 and (location_header := response.headers.get("location")):
            logger.info(f"Warehouse creation initiated for: {warehouse_name}")
            self._wait_for_completion(location_header, warehouse_name)
            logger.info(f"Successfully created Fabric warehouse: {warehouse_name}")
        else:
            logger.error(f"Unexpected response from Fabric API: {response}\n{response.text}")
            raise SQLMeshError(f"Unable to create warehouse: {response}")

    def delete_warehouse(self, warehouse_name: str, if_exists: bool = True) -> None:
        """Drop a catalog (warehouse) in Microsoft Fabric via REST API."""
        global _last_warehouse_drop

        logger.info(f"Deleting Fabric warehouse: {warehouse_name}")

        # TODO: handle continuationUri for pagination, ref: https://learn.microsoft.com/en-us/rest/api/fabric/warehouse/items/list-warehouses?tabs=HTTP#warehouses
        # After a delete + re-create with the same name, the listing can hold the old
        # (already deleted) id, so try every id and re-list until a DELETE is accepted.
        # The new id can take a while to be listed, so one listing without the name
        # doesn't prove that the warehouse is gone.
        for attempt in range(_DELETE_ATTEMPTS):
            if attempt > 0:
                time.sleep(_DELETE_RETRY_WAIT_SECONDS)

            response = self.session.get(self._endpoint_url("warehouses"))
            response.raise_for_status()
            warehouses = response.json().get("value", [])
            warehouse_ids = [
                w.get("id") for w in warehouses if w.get("displayName") == warehouse_name
            ]

            if not warehouse_ids and attempt == 0:
                available = ", ".join(str(w.get("displayName")) for w in warehouses)
                logger.warning(
                    f"Fabric warehouse does not exist: {warehouse_name}\n(available warehouses: {available})"
                )
                if if_exists:
                    return

                raise SQLMeshError(
                    f"Unable to delete Fabric warehouse {warehouse_name} as it doesnt exist"
                )

            for warehouse_id in warehouse_ids:
                response = self.session.delete(self._endpoint_url(f"warehouses/{warehouse_id}"))
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                _last_warehouse_drop = time.monotonic()
                logger.info(
                    f"Successfully deleted Fabric warehouse: {warehouse_name} (status: {response.status_code})"
                )
                return

        if not warehouse_ids:
            logger.info(f"Fabric warehouse is already gone: {warehouse_name}")
            return

        raise SQLMeshError(
            f"Unable to delete Fabric warehouse {warehouse_name}: Fabric kept returning 404 for its id"
        )

    @cached_property
    def session(self) -> requests.Session:
        s = requests.Session()

        access_token = self._get_access_token()
        s.headers.update({"Authorization": f"Bearer {access_token}"})

        return s

    def _endpoint_url(self, endpoint: str) -> str:
        if endpoint.startswith("/"):
            endpoint = endpoint[1:]

        return f"https://api.fabric.microsoft.com/v1/workspaces/{self.workspace_id}/{endpoint}"

    def _get_access_token(self) -> str:
        """Get access token using Service Principal authentication."""

        # Use Azure AD OAuth2 token endpoint
        token_url = f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token"

        data = {
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scope": "https://api.fabric.microsoft.com/.default",
        }

        response = requests.post(token_url, data=data)
        response.raise_for_status()
        token_data = response.json()
        return token_data["access_token"]

    def _wait_for_completion(self, location_url: str, operation_name: str) -> None:
        """Poll the operation status until completion."""

        @retry(
            wait=wait_exponential(multiplier=1, min=1, max=30),
            stop=stop_after_attempt(20),
            retry=retry_if_result(lambda result: result not in ["Succeeded", "Failed"]),
        )
        def _poll() -> str:
            response = self.session.get(location_url)
            response.raise_for_status()

            result = response.json()
            status = result.get("status", "Unknown")

            logger.debug(f"Operation {operation_name} status: {status}")

            if status == "Failed":
                error_msg = result.get("error", {}).get("message", "Unknown error")
                raise SQLMeshError(f"Operation {operation_name} failed: {error_msg}")
            elif status in ["InProgress", "Running"]:
                logger.debug(f"Operation {operation_name} still in progress...")
            elif status not in ["Succeeded"]:
                logger.warning(f"Unknown status '{status}' for operation {operation_name}")

            return status

        final_status = _poll()
        if final_status != "Succeeded":
            raise SQLMeshError(f"Operation {operation_name} completed with status: {final_status}")
