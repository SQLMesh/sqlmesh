# SPDX-License-Identifier: Apache-2.0

import duckdb  # noqa: TID253
import pytest

from sqlmesh.core.engine_adapter import create_engine_adapter
from sqlmesh.core.state_sync import CachingStateSync, EngineAdapterStateSync
from sqlmesh.core.state_sync.checkpoint import RefreshCheckpoint, checkpoint_refresh
from sqlmesh.core.table_changes import ChangeKind, TableChangeReader
from sqlmesh.utils.errors import SQLMeshError


class Reader(TableChangeReader):
    def __init__(self):
        self.versions = {"db.a": "a1", "db.b": "b1"}

    def current_version(self, table: str) -> str:
        return self.versions[table]


def open_state(path):
    adapter = create_engine_adapter(lambda: duckdb.connect(str(path / "state.db")), "duckdb")
    state = EngineAdapterStateSync(adapter, schema="mesh", cache_dir=path)
    state.migrate()
    return state


@pytest.fixture
def state(tmp_path):
    sync = open_state(tmp_path)
    try:
        yield sync
    finally:
        sync.close()


def test_refresh_restart_and_retry(tmp_path):
    reader = Reader()
    sources = {name: ("day", reader) for name in reader.versions}
    sync = CachingStateSync(open_state(tmp_path))
    with checkpoint_refresh(sync, "prod", "target", "v1", sources) as changes:
        assert all(c.kind == ChangeKind.FULL for c in changes.values())
        assert sync.get_refresh_checkpoint("target") is None
        reader.versions["db.a"] = "a2"
    sync.close()

    sync = CachingStateSync(open_state(tmp_path))
    try:
        original = sync.get_refresh_checkpoint("target")
        assert original == RefreshCheckpoint("v1", (("db.a", "day", "a1"), ("db.b", "day", "b1")))
        assert sync.get_refresh_checkpoint("other") is None
        with pytest.raises(RuntimeError, match="audit"):
            with checkpoint_refresh(sync, "prod", "target", "v1", sources) as changes:
                assert changes["db.a"].kind == ChangeKind.FULL
                assert changes["db.b"].kind == ChangeKind.UNCHANGED
                raise RuntimeError("audit failed")
        assert sync.get_refresh_checkpoint("target") == original
        with checkpoint_refresh(sync, "prod", "target", "v1", sources) as changes:
            assert changes["db.a"].kind == ChangeKind.FULL
            assert changes["db.a"].window.previous == "a1"
        with checkpoint_refresh(sync, "prod", "target", "v1", sources) as changes:
            assert all(c.kind == ChangeKind.UNCHANGED for c in changes.values())
    finally:
        sync.close()


def test_scope_changes(state):
    reader = Reader()
    sources = {"db.a": ("day", reader)}
    for fingerprint, column in [("v1", "day"), ("v2", "day"), ("v2", "month"), ("v3", "day")]:
        sources["db.a"] = (column, reader)
        with checkpoint_refresh(state, "prod", "target", fingerprint, sources) as changes:
            assert changes["db.a"].kind == ChangeKind.FULL
    sources["db.b"] = ("day", reader)
    with checkpoint_refresh(state, "prod", "target", "v3", sources) as changes:
        assert all(c.kind == ChangeKind.FULL for c in changes.values())


def test_stale_writer_and_invalidation(state):
    first = RefreshCheckpoint("v1", (("db.a", "day", "a1"),))
    second = RefreshCheckpoint("v1", (("db.a", "day", "a2"),))
    state.update_refresh_checkpoint("dev", "target", None, first)
    state.update_refresh_checkpoint("dev", "target", first, second)
    with pytest.raises(SQLMeshError, match="changed"):
        state.update_refresh_checkpoint("prod", "target", first, None)
    assert state.get_refresh_checkpoint("target") == second
    state.update_refresh_checkpoint("dev", "target", second, None)
    assert state.get_refresh_checkpoint("target") is None
    state.update_refresh_checkpoint("dev", "target", None, first)
    state.reset(default_catalog=None)
    assert state.get_refresh_checkpoint("target") is None


def test_upgrade_and_rollback(state):
    table = state.checkpoint_state.table
    state.engine_adapter.drop_table(table)
    state.version_state.update_versions(schema_version=102)
    state.migrate()
    checkpoint = RefreshCheckpoint("v1", (("db.a", "day", "a1"),))
    state.update_refresh_checkpoint("prod", "target", None, checkpoint)
    state.rollback()
    assert not state.engine_adapter.table_exists(table)
    state.migrate()
    assert state.get_refresh_checkpoint("target") is None
    state.update_refresh_checkpoint("prod", "target", None, checkpoint)
    state.migrator._backup_state()
    state.update_refresh_checkpoint("prod", "target", checkpoint, None)
    state.rollback()
    assert state.get_refresh_checkpoint("target") == checkpoint


def test_failed_initial_refresh_and_discovery(state):
    reader = Reader()
    sources = {"db.a": ("day", reader)}
    with pytest.raises(RuntimeError, match="write"):
        with checkpoint_refresh(state, "prod", "target", "v1", sources):
            raise RuntimeError("write failed")
    assert state.get_refresh_checkpoint("target") is None
    with checkpoint_refresh(state, "prod", "target", "v1", sources):
        pass
    previous = state.get_refresh_checkpoint("target")
    reader.versions["db.a"] = "a2"
    sources["db.missing"] = ("day", reader)
    with pytest.raises(KeyError, match="missing"):
        with checkpoint_refresh(state, "prod", "target", "v1", sources):
            pytest.fail("Refresh started without all sources")
    assert state.get_refresh_checkpoint("target") == previous


def test_checkpoint_tracks_published_output(state):
    reader = Reader()
    output = "initial"

    def refresh(force=False):
        return checkpoint_refresh(
            state,
            "prod",
            "target",
            "v1",
            {"db.a": ("day", reader)},
            output_version=lambda: output,
            force=force,
        )

    with refresh() as changes:
        assert changes["db.a"].kind == ChangeKind.FULL
        output = "written"
    with refresh() as changes:
        assert changes["db.a"].kind == ChangeKind.UNCHANGED
    output = "external-change"
    with refresh() as changes:
        assert changes["db.a"].kind == ChangeKind.FULL
    with refresh(force=True) as changes:
        assert changes["db.a"].kind == ChangeKind.FULL


def test_quiet_run_does_not_adopt_an_unrelated_target_version(state):
    reader = Reader()
    output = "published"

    def refresh():
        return checkpoint_refresh(
            state,
            "prod",
            "target",
            "v1",
            {"db.a": ("day", reader)},
            output_version=lambda: output,
        )

    with refresh():
        pass
    before = state.get_refresh_checkpoint("target")
    with pytest.raises(SQLMeshError, match="target changed"):
        with refresh() as changes:
            assert changes["db.a"].kind == ChangeKind.UNCHANGED
            output = "unrelated"
    assert state.get_refresh_checkpoint("target") == before
    with refresh() as changes:
        assert changes["db.a"].kind == ChangeKind.FULL


def test_target_claim_survives_competing_writer_and_releases_on_failure(state, tmp_path):
    other = CachingStateSync(open_state(tmp_path))
    try:
        with pytest.raises(RuntimeError, match="audit failed"):
            with state.lock_refresh_target("shared"):
                with pytest.raises(SQLMeshError, match="Concurrent refresh"):
                    with other.lock_refresh_target("shared"):
                        pytest.fail("Second writer entered")
                with other.lock_refresh_target("independent"):
                    pass
                with pytest.raises(SQLMeshError, match="Concurrent refresh"):
                    with other.lock_refresh_target("shared"):
                        pytest.fail("Losing writer released the original claim")
                raise RuntimeError("audit failed")
        with other.lock_refresh_target("shared"):
            pass
    finally:
        other.close()


def test_retire_target_keeps_other_versions_and_active_claims(state):
    checkpoint = RefreshCheckpoint("v1", (("db.a", "day", "a1"),))
    for target in ("retired", "active"):
        state.update_refresh_checkpoint("prod", target, None, checkpoint)
    with state.lock_refresh_target("retired"):
        state.delete_refresh_checkpoints("retired")
        with pytest.raises(SQLMeshError, match="Concurrent refresh"):
            with state.lock_refresh_target("retired"):
                pytest.fail("Cleanup removed a writer claim")
    assert state.get_refresh_checkpoint("retired") is None
    assert state.get_refresh_checkpoint("active") == checkpoint


@pytest.mark.parametrize("has_target", [False, True])
def test_draft_checkpoint_upgrade_and_rollback(state, has_target):
    table = state.checkpoint_state.table
    checkpoint = RefreshCheckpoint("v1", (("db.a", "day", "a1"),), "out1")
    state.update_refresh_checkpoint("prod", "target", None, checkpoint)
    if not has_target:
        state.engine_adapter.execute(f"ALTER TABLE {table} DROP COLUMN target")
    state.version_state.update_versions(schema_version=103)
    state.migrate()
    assert "target" in state.engine_adapter.columns(table)
    assert state.get_refresh_checkpoint("target") == (checkpoint if has_target else None)
    with state.lock_refresh_target("target"):
        pass
    state.rollback()
    assert state.get_versions(validate=False).schema_version == 103
    assert ("target" in state.engine_adapter.columns(table)) == has_target
    assert state.get_refresh_checkpoint("target") == checkpoint


def test_alternating_environments_share_physical_checkpoint(state):
    reader = Reader()
    sources = {"db.a": ("day", reader)}
    target = "iceberg.physical.orders"
    output = "initial"

    def refresh(env, fingerprint="v1", table=target):
        return checkpoint_refresh(
            state, env, table, fingerprint, sources, output_version=lambda: output
        )

    with refresh("prod") as changes:
        assert changes["db.a"].kind == ChangeKind.FULL
        output = "out1"
    for env in ("dev", "prod"):
        with refresh(env) as changes:
            assert changes["db.a"].kind == ChangeKind.UNCHANGED

    reader.versions["db.a"] = "a2"
    with refresh("dev") as changes:
        assert changes["db.a"].kind == ChangeKind.FULL
        output = "out2"
    with refresh("prod") as changes:
        assert changes["db.a"].kind == ChangeKind.UNCHANGED
    assert state.engine_adapter.fetchall(
        "SELECT environment_name FROM mesh._refresh_checkpoints"
    ) == [("dev",)]
    for other in ("other.physical.orders", "iceberg.other.orders"):
        with refresh("dev", table=other) as changes:
            assert changes["db.a"].kind == ChangeKind.FULL
    with refresh("dev", fingerprint="v2") as changes:
        assert changes["db.a"].kind == ChangeKind.FULL
    with refresh("prod") as changes:
        assert changes["db.a"].kind == ChangeKind.FULL


def test_migrate_shared_targets(state):
    import hashlib
    import json
    from dataclasses import asdict

    table = state.checkpoint_state.table
    for env, target in (("prod", "shared"), ("dev", "shared"), ("dev", "single")):
        key = hashlib.sha256(json.dumps([env, target]).encode()).hexdigest()
        checkpoint = RefreshCheckpoint("v1", (("db.a", "day", "a1"),), env)
        state.checkpoint_state._insert(key, env, target, json.dumps(asdict(checkpoint)))
    state.checkpoint_state._insert("owner", "", "single", "{}")
    state.version_state.update_versions(schema_version=104)
    state.migrate()
    assert state.get_refresh_checkpoint("shared") is None
    assert state.get_refresh_checkpoint("single") == checkpoint
    with pytest.raises(SQLMeshError, match="Concurrent refresh"):
        with state.lock_refresh_target("single"):
            pytest.fail("Migration removed a claim")
    assert state.engine_adapter.fetchone(f"SELECT COUNT(*) FROM {table}")[0] == 2
    state.rollback()
    assert state.get_versions(validate=False).schema_version == 104
    assert state.engine_adapter.fetchone(f"SELECT COUNT(*) FROM {table}")[0] == 4
