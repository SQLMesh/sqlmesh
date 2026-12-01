# SPDX-License-Identifier: Apache-2.0
"""Admission for explicitly activated, serialized local ordinary runs."""

from __future__ import annotations

import json
import socket
import hashlib
import threading
import typing as t
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from sqlmesh.utils.errors import SQLMeshError

if t.TYPE_CHECKING:
    from sqlmesh.core.engine_adapter import EngineAdapter

_LOCAL_LIFETIME = threading.Lock()


@dataclass(frozen=True)
class ProtectedRunIdentity:
    protocol: int
    host: str
    warehouse: str
    device: int
    inode: int

    @classmethod
    def for_file(cls, path: Path) -> ProtectedRunIdentity:
        path = path.resolve(strict=True)
        stat = path.stat()
        if not path.is_file():
            raise SQLMeshError("A protected run requires a persistent local DuckDB file")
        return cls(1, socket.gethostname(), str(path), stat.st_dev, stat.st_ino)

    @classmethod
    def from_json(cls, value: str) -> ProtectedRunIdentity:
        try:
            data = json.loads(value)
            if not isinstance(data, dict) or set(data) != set(cls.__dataclass_fields__):
                raise ValueError("unexpected identity fields")
            for key in ("protocol", "device", "inode"):
                if type(data[key]) is not int:
                    raise ValueError(f"invalid {key}")
            for key in ("host", "warehouse"):
                if not isinstance(data[key], str) or not data[key]:
                    raise ValueError(f"invalid {key}")
            if data["protocol"] != 1 or not Path(data["warehouse"]).is_absolute():
                raise ValueError("unsupported protocol or noncanonical warehouse")
            return cls(**data)
        except (TypeError, ValueError) as ex:
            raise SQLMeshError("Invalid or unsupported protected run metadata") from ex

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


class ProtectedRunAdmission:
    """A fixed PG session and a retained DuckDB file handle, never reacquired."""

    def __init__(self, session: t.Any, key: int, warehouse_connection: t.Any):
        self.session = session
        self.key = key
        self.warehouse_connection = warehouse_connection
        self.lost = False

    def check(self) -> None:
        if self.lost:
            raise SQLMeshError("Protected run admission was lost")
        try:
            with self.session.cursor() as cursor:
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                    "AND pid = pg_backend_pid() AND granted AND objsubid = 1 "
                    "AND classid = %s::oid AND objid = %s::oid)",
                    ((self.key >> 32) & 0xFFFFFFFF, self.key & 0xFFFFFFFF),
                )
                if not cursor.fetchone()[0]:
                    raise SQLMeshError("Protected run admission lock was lost")
        except Exception as ex:
            self.lost = True
            raise SQLMeshError("Protected run admission was lost or is uncertain") from ex


def refuse_untracked_transaction(adapter: EngineAdapter) -> None:
    """Inspect ownership without SQL, before adapter reads can begin/commit a transaction.

    Ordinary unactivated state may join a tracked SQLMesh transaction. Raw driver
    transactions cannot safely enter adapter-owned metadata reads.
    """
    if adapter.dialect == "postgres" and not adapter._connection_pool.is_transaction_active:
        connection = adapter.connection
        if (
            not hasattr(connection, "get_transaction_status")
            or connection.get_transaction_status() != 0
        ):
            raise SQLMeshError("State metadata requires an idle, tracked PostgreSQL connection")


def require_explicit_schema(schema: t.Optional[str]) -> None:
    if not schema or not schema.strip():
        raise SQLMeshError("Protected runs require an explicit nonempty PostgreSQL state schema")


def refuse_outer_transaction(adapter: EngineAdapter) -> None:
    if adapter._connection_pool.is_transaction_active:
        raise SQLMeshError("A protected run cannot join an outer state transaction")
    refuse_untracked_transaction(adapter)


@contextmanager
def admit_protected_run(
    state_adapter: EngineAdapter,
    schema: t.Optional[str],
    warehouse_adapter: EngineAdapter,
    identity: ProtectedRunIdentity,
) -> t.Iterator[ProtectedRunAdmission]:
    from sqlmesh.core.engine_adapter import PostgresEngineAdapter, DuckDBEngineAdapter

    if (
        type(state_adapter) is not PostgresEngineAdapter
        or type(warehouse_adapter) is not DuckDBEngineAdapter
    ):
        raise SQLMeshError("Protected runs require PostgreSQL state and persistent local DuckDB")
    require_explicit_schema(schema)
    refuse_outer_transaction(state_adapter)
    if not _LOCAL_LIFETIME.acquire(blocking=False):
        raise SQLMeshError(
            "Another protected run owns the local lifetime; nested admission is unsupported"
        )
    session = None
    warehouse_connection = None
    try:
        # Retain the native connection until all synchronous scheduler work/cleanup ends.
        # Inspect the actual adapter database, not only the configured path.
        databases = warehouse_adapter.fetchall("PRAGMA database_list")
        paths = [Path(row[2]).resolve() for row in databases if row[2]]
        if (
            paths != [Path(identity.warehouse)]
            or ProtectedRunIdentity.for_file(paths[0]) != identity
        ):
            raise SQLMeshError("Protected run warehouse cohort does not match activated state")
        # Construct a native root explicitly. An opaque factory could return a dependent
        # cursor, which closes with its parent despite being a distinct Python object.
        import duckdb

        warehouse_connection = duckdb.connect(identity.warehouse)
        if warehouse_connection is warehouse_adapter.connection:
            warehouse_connection = None
            raise SQLMeshError("Protected runs require an independent DuckDB lifetime connection")
        databases = warehouse_connection.execute("PRAGMA database_list").fetchall()
        paths = [Path(row[2]).resolve() for row in databases if row[2]]
        if (
            paths != [Path(identity.warehouse)]
            or ProtectedRunIdentity.for_file(paths[0]) != identity
        ):
            raise SQLMeshError("Protected run warehouse cohort does not match activated state")
        session = state_adapter._connection_pool.new_connection()
        if session is state_adapter.connection:
            session = None
            raise SQLMeshError("Protected runs require an independent PostgreSQL admission session")
        session.autocommit = True
        with session.cursor() as cursor:
            cursor.execute("SELECT current_database()")
            database = cursor.fetchone()[0]
            domain = f"sqlmesh-protected-run:{database}:{schema}"
            key = int.from_bytes(hashlib.sha256(domain.encode()).digest()[:8], "big", signed=True)
            cursor.execute("SELECT pg_try_advisory_lock(%s)", (key,))
            if not cursor.fetchone()[0]:
                raise SQLMeshError("Another protected operation owns the PostgreSQL state schema")
        admission = ProtectedRunAdmission(session, key, warehouse_connection)
        admission.check()
        yield admission
    finally:
        # Closing this fixed session releases admission, even on a failed/uncertain check.
        # The process barrier outlives query execution and scheduler cleanup.
        try:
            if session is not None:
                session.close()
        finally:
            try:
                if warehouse_connection is not None:
                    warehouse_connection.close()
            finally:
                _LOCAL_LIFETIME.release()
