from types import SimpleNamespace

import pandas as pd
import pytest
from sqlglot import exp

from sqlmesh.core.audit_results import AuditResultsRecorder


class _Adapter:
    dialect = "duckdb"

    def __init__(self):
        self.created = None
        self.inserted = None

    def create_schema(self, schema):
        self.schema = schema

    def create_state_table(self, table, columns):
        self.created = (table, columns)

    def delete_from(self, table, where):
        self.deleted = (table, where)

    def insert_append(self, table, df, target_columns_to_types=None):
        self.inserted = (table, df.copy(), target_columns_to_types)


def test_audit_results_recorder_persists_success_and_failure():
    adapter = _Adapter()
    recorder = AuditResultsRecorder(adapter, "sqlmesh.audit_results", gateway="warehouse")
    snapshot = SimpleNamespace(
        name="catalog.schema.model", is_model=True, snapshot_id="snapshot-id", version="v1"
    )
    query = exp.select("1")
    result = SimpleNamespace(
        audit=SimpleNamespace(name="not_null"), query=query, count=0, skipped=False, blocking=True
    )
    metadata = {
        "kind": "audit", "audit_name": "not_null", "snapshot": snapshot,
        "audit_args": {"column": "id"}, "audit_result": result,
    }

    recorder.observe("start", metadata, None)
    recorder.observe("finish", metadata, None)
    recorder.observe("start", metadata, None)
    recorder.observe("finish", metadata, RuntimeError("audit query failed"))
    recorder.flush()

    assert adapter.created[0] == "sqlmesh.audit_results"
    assert adapter.inserted[0] == "sqlmesh.audit_results"
    rows = adapter.inserted[1]
    assert list(rows["status"]) == ["passed", "error"]
    assert rows.iloc[0]["audit_name"] == "not_null"
    assert rows.iloc[0]["query"] == "SELECT 1"
    assert rows.iloc[1]["error_message"] == "audit query failed"
    assert rows.iloc[0]["gateway"] == "warehouse"


def test_audit_results_recorder_respects_sensitive_field_flags():
    adapter = _Adapter()
    recorder = AuditResultsRecorder(
        adapter, "audit_results", include_query=False, include_args=False,
        include_error_message=False,
    )
    metadata = {
        "kind": "audit", "audit_name": "sensitive_audit", "snapshot": None,
        "audit_args": {"secret": "value"},
    }
    recorder.observe("start", metadata, None)
    recorder.observe("finish", metadata, RuntimeError("private error"))
    recorder.flush()
    row = adapter.inserted[1].iloc[0]
    assert row["query"] is None
    assert row["audit_args"] is None
    assert row["error_message"] is None
    assert row["status"] == "error"


def test_audit_results_recorder_restores_rows_when_write_fails():
    adapter = _Adapter()

    def fail(*args, **kwargs):
        raise RuntimeError("warehouse unavailable")

    adapter.insert_append = fail
    recorder = AuditResultsRecorder(adapter, "audit_results")
    recorder.observe("start", {"kind": "audit", "audit_name": "x"}, None)
    recorder.observe("finish", {"kind": "audit", "audit_name": "x"}, None)
    recorder.flush()
    assert len(recorder._rows) == 1

    strict_recorder = AuditResultsRecorder(adapter, "audit_results", fail_on_error=True)
    strict_recorder.observe("start", {"kind": "audit", "audit_name": "x"}, None)
    strict_recorder.observe("finish", {"kind": "audit", "audit_name": "x"}, None)
    with pytest.raises(RuntimeError, match="warehouse unavailable"):
        strict_recorder.flush()


def test_audit_results_recorder_marks_standalone_audit():
    adapter = _Adapter()
    recorder = AuditResultsRecorder(adapter, "audit_results")
    snapshot = SimpleNamespace(
        name="audit_name", is_model=False, snapshot_id="audit-snapshot", version="v2"
    )
    metadata = {
        "kind": "audit",
        "audit_name": "audit_name",
        "definition_index": 2,
        "snapshot": snapshot,
        "audit_args": {},
    }
    recorder.observe("start", metadata, None)
    recorder.observe("finish", metadata, None)
    recorder.flush()
    row = adapter.inserted[1].iloc[0]
    assert row["node_type"] == "standalone_audit"
    assert row["definition_index"] == 2


def test_nested_observer_scope_composes_audit_recorder():
    from sqlmesh.core.execution_observation import action, console_observer_scope

    base_events = []
    additional_events = []

    class _Console:
        def get_execution_observer(self):
            return lambda phase, metadata, error: base_events.append(phase)

    with console_observer_scope(_Console()):
        with console_observer_scope(
            _Console(),
            lambda phase, metadata, error: additional_events.append(phase),
        ):
            with action("audit", "audit", audit_name="test"):
                pass

    assert base_events == ["start", "finish"]
    assert additional_events == ["start", "finish"]
