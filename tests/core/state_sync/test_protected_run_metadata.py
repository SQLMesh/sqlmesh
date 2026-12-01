# SPDX-License-Identifier: Apache-2.0
"""Own the nullable metadata foundation without importing the runtime protocol."""

import os
import uuid
from unittest.mock import patch

import duckdb  # noqa: TID253
import pytest

from sqlmesh.core.config.run import RunConfig
from sqlmesh.core.engine_adapter import create_engine_adapter
from sqlmesh.core.state_sync.db.version import VersionState
from sqlmesh.migrations.v0103_add_protected_run import migrate_schemas


@pytest.fixture(params=["duckdb", "postgres"])
def metadata_state(request):
    dialect = request.param
    if dialect == "postgres":
        dsn = os.environ.get("SQLMESH_METADATA_PG_DSN")
        if not dsn:
            pytest.skip("Private PostgreSQL metadata DSN not provided")
        import psycopg2

        adapter = create_engine_adapter(lambda: psycopg2.connect(dsn), dialect)
    else:
        adapter = create_engine_adapter(lambda: duckdb.connect(), dialect)
    schema = "metadata_" + uuid.uuid4().hex
    adapter.create_schema(schema)
    state = VersionState(adapter, schema)
    adapter.execute(
        f'CREATE TABLE "{schema}"._versions (schema_version INT, sqlglot_version TEXT, sqlmesh_version TEXT)'
    )
    adapter.execute(f'CREATE TABLE "{schema}"._intervals (id INT)')
    try:
        yield adapter, state, schema
    finally:
        adapter.drop_schema(schema, cascade=True)
        adapter.close()


def test_nullable_migration_keeps_state_unactivated(metadata_state):
    adapter, state, schema = metadata_state
    adapter.execute(f"INSERT INTO \"{schema}\"._versions VALUES (102, '30.8.0', '0.236.4')")
    migrate_schemas(adapter, schema)
    assert adapter.fetchall(f'SELECT protected_run FROM "{schema}"._versions') == [(None,)]
    assert adapter.table_exists(f"{schema}._intervals")
    assert not adapter.table_exists(f"{schema}._ordered_intervals")
    # This assembly has storage only. It cannot activate or enable the protocol.
    assert not getattr(RunConfig(), "protected_run", False)


@pytest.mark.parametrize("new_column", [False, True])
def test_update_versions_keeps_native_three_column_and_nullable_layout(metadata_state, new_column):
    adapter, state, schema = metadata_state
    if new_column:
        migrate_schemas(adapter, schema)
    state.update_versions(schema_version=102, sqlglot_version="30.8.0", sqlmesh_version="0.236.4")
    state.update_versions(
        schema_version=103, sqlglot_version="30.8.0", sqlmesh_version="foundation"
    )
    assert adapter.fetchall(
        f'SELECT schema_version,sqlglot_version,sqlmesh_version FROM "{schema}"._versions'
    ) == [(103, "30.8.0", "foundation")]
    if new_column:
        assert adapter.fetchall(f'SELECT protected_run FROM "{schema}"._versions') == [(None,)]


def test_existing_metadata_is_preserved_without_delete(metadata_state):
    adapter, state, schema = metadata_state
    migrate_schemas(adapter, schema)
    state.update_versions(schema_version=103)
    marker = '{"reserved_fixture_bytes":true}'
    adapter.update_table(state.versions_table, {"protected_run": marker}, "TRUE")
    with patch.object(
        adapter, "delete_from", side_effect=AssertionError("metadata row must not be deleted")
    ):
        state.update_versions(schema_version=103, sqlmesh_version="foundation-update")
    assert adapter.fetchall(f'SELECT protected_run FROM "{schema}"._versions') == [(marker,)]


def test_postgres_update_failure_preserves_entire_metadata_row(metadata_state):
    adapter, state, schema = metadata_state
    if adapter.dialect != "postgres":
        pytest.skip("Atomic owner commit is measured on PostgreSQL only")
    migrate_schemas(adapter, schema)
    state.update_versions(schema_version=103, sqlmesh_version="before")
    adapter.update_table(state.versions_table, {"protected_run": "fixture"}, "TRUE")
    before = adapter.fetchall(f'SELECT * FROM "{schema}"._versions')
    native = adapter.update_table

    def fail_after_update(*args, **kwargs):
        native(*args, **kwargs)
        raise RuntimeError("injected metadata update failure")

    with patch.object(adapter, "update_table", side_effect=fail_after_update):
        with pytest.raises(RuntimeError, match="metadata update failure"):
            state.update_versions(schema_version=999, sqlmesh_version="after")
    import psycopg2

    fresh = psycopg2.connect(os.environ["SQLMESH_METADATA_PG_DSN"])
    try:
        with fresh.cursor() as cursor:
            cursor.execute(f'SELECT * FROM "{schema}"._versions')
            assert cursor.fetchall() == before
    finally:
        fresh.close()
