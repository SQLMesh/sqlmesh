from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import threading
import typing as t
import uuid

import pandas as pd
from sqlglot import exp

from sqlmesh.core.dialect import schema_
from sqlmesh.core.engine_adapter import EngineAdapter
from sqlmesh.core.execution_observation import console_observer_scope


class AuditResultsRecorder:
    """Best-effort event collector for opt-in warehouse audit history.

    The observer callback only copies event data into a thread-safe buffer. The
    warehouse write happens at the outer execution boundary, never inside an
    audit/model transaction.
    """

    def __init__(
        self,
        adapter: EngineAdapter,
        table: str,
        *,
        retention: str = "4 weeks",
        gateway: str = "",
        include_query: bool = True,
        include_args: bool = True,
        include_error_message: bool = True,
        fail_on_error: bool = False,
    ) -> None:
        self.adapter = adapter
        self.table = table
        self.retention = retention
        self.gateway = gateway
        self.include_query = include_query
        self.include_args = include_args
        self.include_error_message = include_error_message
        self.fail_on_error = fail_on_error
        self.job_type = "run"
        self.job_id = str(uuid.uuid4())
        self.environment: t.Optional[str] = None
        self.is_dev: t.Optional[bool] = None
        self._lock = threading.Lock()
        self._started: t.Dict[int, dt.datetime] = {}
        self._rows: t.List[t.Dict[str, t.Any]] = []
        self._table_ready = False

    @staticmethod
    def _json(value: t.Any) -> str:
        return json.dumps(value, default=str, sort_keys=True)

    @staticmethod
    def _blocking(result: t.Any, metadata: t.Mapping[str, t.Any]) -> t.Optional[bool]:
        value = getattr(result, "blocking", metadata.get("blocking"))
        if isinstance(value, exp.Expr):
            return value == exp.true()
        return value

    def observe(
        self,
        phase: t.Literal["start", "finish"],
        metadata: t.Mapping[str, t.Any],
        error: t.Optional[BaseException],
    ) -> None:
        if metadata.get("kind") != "audit":
            return
        key = id(metadata)
        if phase == "start":
            with self._lock:
                self._started[key] = dt.datetime.now(dt.timezone.utc)
            return

        now = dt.datetime.now(dt.timezone.utc)
        with self._lock:
            started = self._started.pop(key, now)
            result = metadata.get("audit_result")
            snapshot = metadata.get("snapshot")
            audit = getattr(result, "audit", None)
            audit = audit or metadata.get("audit")
            query = getattr(result, "query", None) or metadata.get("query")
            count = getattr(result, "count", None)
            skipped = bool(getattr(result, "skipped", False))
            status = "error" if error else "skipped" if skipped else "failed" if count else "passed"
            audit_name = getattr(audit, "name", metadata.get("audit_name", "unknown"))
            model = getattr(snapshot, "name", None)
            is_model = bool(getattr(snapshot, "is_model", True))
            snapshot_id = getattr(snapshot, "snapshot_id", None)
            self._rows.append(
                {
                    "id": str(uuid.uuid4()),
                    "recorded_ts": now,
                    "started_ts": started,
                    "duration_ms": max(0, int((now - started).total_seconds() * 1000)),
                    "job_type": self.job_type,
                    "job_id": self.job_id,
                    "environment": self.environment,
                    "gateway": self.gateway,
                    "is_dev": self.is_dev,
                    "node_name": model,
                    "node_type": "model" if is_model else "standalone_audit",
                    "snapshot_identifier": str(snapshot_id) if snapshot_id else None,
                    "snapshot_version": getattr(snapshot, "version", None),
                    "audit_name": audit_name,
                    "definition_index": metadata.get("definition_index"),
                    "audit_args": (
                        self._json(metadata.get("audit_args", {})) if self.include_args else None
                    ),
                    "blocking": self._blocking(result, metadata),
                    "status": status,
                    "failed_row_count": count,
                    "error_message": str(error) if error and self.include_error_message else None,
                    "query": (
                        query.sql(self.adapter.dialect)
                        if query is not None and self.include_query
                        else None
                    ),
                    "query_dialect": self.adapter.dialect,
                    "interval_start_ts": metadata.get("start"),
                    "interval_end_ts": metadata.get("end"),
                    "execution_ts": metadata.get("execution_time"),
                    "sqlmesh_version": getattr(__import__("sqlmesh"), "__version__", None),
                }
            )

    @staticmethod
    def _columns() -> t.Dict[str, exp.DataType]:
        return {
            "id": exp.DataType.build("VARCHAR"),
            "recorded_ts": exp.DataType.build("TIMESTAMP"),
            "started_ts": exp.DataType.build("TIMESTAMP"),
            "duration_ms": exp.DataType.build("BIGINT"),
            "job_type": exp.DataType.build("VARCHAR"),
            "job_id": exp.DataType.build("VARCHAR"),
            "environment": exp.DataType.build("VARCHAR"),
            "gateway": exp.DataType.build("VARCHAR"),
            "is_dev": exp.DataType.build("BOOLEAN"),
            "node_name": exp.DataType.build("VARCHAR"),
            "node_type": exp.DataType.build("VARCHAR"),
            "snapshot_identifier": exp.DataType.build("VARCHAR"),
            "snapshot_version": exp.DataType.build("VARCHAR"),
            "audit_name": exp.DataType.build("VARCHAR"),
            "definition_index": exp.DataType.build("BIGINT"),
            "audit_args": exp.DataType.build("TEXT"),
            "blocking": exp.DataType.build("BOOLEAN"),
            "status": exp.DataType.build("VARCHAR"),
            "failed_row_count": exp.DataType.build("BIGINT"),
            "error_message": exp.DataType.build("TEXT"),
            "query": exp.DataType.build("TEXT"),
            "query_dialect": exp.DataType.build("VARCHAR"),
            "interval_start_ts": exp.DataType.build("TIMESTAMP"),
            "interval_end_ts": exp.DataType.build("TIMESTAMP"),
            "execution_ts": exp.DataType.build("TIMESTAMP"),
            "sqlmesh_version": exp.DataType.build("VARCHAR"),
        }

    def ensure_table(self) -> None:
        """Create the destination before model work starts (strict mode preflight)."""
        if self._table_ready:
            return
        table_expr = exp.to_table(self.table)
        if table_expr.db:
            self.adapter.create_schema(schema_(table_expr.db, table_expr.catalog))
        self.adapter.create_state_table(self.table, self._columns())
        self._table_ready = True

    def flush(self) -> None:
        with self._lock:
            if not self._rows:
                return
            rows, self._rows = self._rows, []
        columns = self._columns()
        try:
            self.ensure_table()
            if self.retention:
                from sqlmesh.utils.date import to_datetime

                cutoff = to_datetime(f"{self.retention} ago")
                self.adapter.delete_from(
                    self.table,
                    exp.LT(
                        this=exp.column("recorded_ts"),
                        expression=exp.Cast(
                            this=exp.Literal.string(cutoff.isoformat()),
                            to=exp.DataType.build("TIMESTAMP"),
                        ),
                    ),
                )
            self.adapter.insert_append(
                self.table, pd.DataFrame(rows), target_columns_to_types=columns
            )
        except Exception:
            # Restore rows so a caller can inspect/retry; strictness is applied
            # at the outer boundary and never masks a pre-existing workload error.
            with self._lock:
                self._rows = rows + self._rows
            if self.fail_on_error:
                raise
            logger.warning("Failed to persist SQLMesh audit results", exc_info=True)

logger = logging.getLogger(__name__)


@contextlib.contextmanager
def audit_results_scope(console: t.Any, recorder: t.Optional[AuditResultsRecorder]):
    """Install audit recording and flush without masking workload failures."""
    if recorder:
        try:
            recorder.ensure_table()
        except Exception:
            if recorder.fail_on_error:
                raise
            logger.warning(
                "Could not pre-create the audit results table; persistence will be retried "
                "after the workload.",
                exc_info=True,
            )
    try:
        with console_observer_scope(console, recorder.observe if recorder else None):
            yield
    except BaseException as workload_error:
        if recorder:
            try:
                recorder.flush()
            except Exception:
                logger.warning(
                    "Audit results persistence failed while another execution error was active; "
                    "preserving the original execution error.",
                    exc_info=True,
                )
        raise
    else:
        if recorder:
            recorder.flush()
