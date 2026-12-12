# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import hashlib
import json
import typing as t
from contextlib import contextmanager
from dataclasses import asdict
from uuid import uuid4

from sqlglot import exp

from sqlmesh.core.engine_adapter import EngineAdapter
from sqlmesh.core.state_sync.checkpoint import RefreshCheckpoint
from sqlmesh.core.state_sync.db.utils import fetchall, fetchone
from sqlmesh.utils.errors import SQLMeshError
from sqlmesh.utils.migration import blob_text_type, index_text_type


class CheckpointState:
    def __init__(self, engine_adapter: EngineAdapter, schema: t.Optional[str]):
        self.engine_adapter = engine_adapter
        self.table = exp.table_("_refresh_checkpoints", db=schema)

    @staticmethod
    def _key(target: str) -> str:
        return hashlib.sha256(target.encode()).hexdigest()

    def get(self, target: str, lock: bool = False) -> t.Optional[RefreshCheckpoint]:
        query = (
            exp.select("payload")
            .from_(self.table)
            .where(exp.column("checkpoint_id").eq(self._key(target)))
        )
        row = fetchone(self.engine_adapter, query.lock() if lock else query)
        if not row:
            return None
        payload = json.loads(row[0])
        return RefreshCheckpoint(
            payload["fingerprint"],
            tuple((name, column, version) for name, column, version in payload["sources"]),
            payload.get("output_version"),
        )

    def update(
        self,
        environment: str,
        target: str,
        expected: t.Optional[RefreshCheckpoint],
        checkpoint: t.Optional[RefreshCheckpoint],
    ) -> None:
        if self.get(target, lock=True) != expected:
            raise SQLMeshError("Refresh checkpoint changed during evaluation")
        key = self._key(target)
        where = exp.column("checkpoint_id").eq(key)
        if checkpoint is None:
            self.engine_adapter.delete_from(self.table, where)
            return
        payload = json.dumps(asdict(checkpoint))
        if expected is not None:
            self.engine_adapter.update_table(
                self.table, {"payload": payload, "environment_name": environment}, where=where
            )
            return
        self._insert(key, environment, target, payload)

    @contextmanager
    def lock(self, target: str) -> t.Iterator[None]:
        # Commit a distinct claim before checking for competitors. Even on state
        # engines without primary keys, only the first visible claimant can proceed.
        if self.engine_adapter._connection_pool.is_transaction_active:
            raise SQLMeshError("Refresh claims require an independent state transaction")
        owner = uuid4().hex
        claims = exp.column("target").eq(target).and_(exp.column("environment_name").eq(""))
        with self.engine_adapter.transaction():
            self._insert(owner, "", target, "{}")
        try:
            rows = fetchall(
                self.engine_adapter, exp.select("checkpoint_id").from_(self.table).where(claims)
            )
            if rows != [(owner,)]:
                raise SQLMeshError(f"Concurrent refresh or abandoned claim for {target}")
            yield
        finally:
            self.engine_adapter.delete_from(
                self.table, claims.and_(exp.column("checkpoint_id").eq(owner))
            )

    def delete_target(self, target: str) -> None:
        self.engine_adapter.delete_from(
            self.table, exp.column("checkpoint_id").eq(self._key(target))
        )

    def _insert(self, key: str, environment: str, target: str, payload: str) -> None:
        import pandas as pd

        dialect = self.engine_adapter.dialect
        self.engine_adapter.insert_append(
            self.table,
            pd.DataFrame(
                [
                    {
                        "checkpoint_id": key,
                        "environment_name": environment,
                        "target": target,
                        "payload": payload,
                    }
                ]
            ),
            target_columns_to_types={
                "checkpoint_id": exp.DataType.build(index_text_type(dialect)),
                "environment_name": exp.DataType.build("text"),
                "target": exp.DataType.build("text"),
                "payload": exp.DataType.build(blob_text_type(dialect)),
            },
            track_rows_processed=False,
        )
