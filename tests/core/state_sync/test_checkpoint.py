import duckdb  # noqa: TID253
import pytest

from sqlmesh.core.engine_adapter import create_engine_adapter
from sqlmesh.core.state_sync import CachingStateSync, EngineAdapterStateSync
from sqlmesh.core.state_sync.checkpoint import RefreshCheckpoint, checkpoint_refresh
from sqlmesh.core.table_changes import ChangeKind, ChangeWindow, TableChangeReader, TableChanges
from sqlmesh.utils.errors import SQLMeshError


class Reader(TableChangeReader):
    def __init__(self):
        self.versions = {"db.a": "a1", "db.b": "b1"}
        self.expired = False

    def current_version(self, table: str) -> str:
        return self.versions[table]

    def _discover(self, window: ChangeWindow) -> TableChanges:
        if self.expired:
            return TableChanges.full(window, "Expired snapshot")
        return TableChanges(window, ChangeKind.PARTITIONS, frozenset({42}))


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
        assert sync.get_refresh_checkpoint("prod", "target") is None
        reader.versions["db.a"] = "a2"
    sync.close()

    sync = CachingStateSync(open_state(tmp_path))
    try:
        original = sync.get_refresh_checkpoint("prod", "target")
        assert original == RefreshCheckpoint("v1", (("db.a", "day", "a1"), ("db.b", "day", "b1")))
        assert sync.get_refresh_checkpoint("dev", "target") is None
        assert sync.get_refresh_checkpoint("prod", "other") is None
        with pytest.raises(RuntimeError, match="audit"):
            with checkpoint_refresh(sync, "prod", "target", "v1", sources) as changes:
                assert changes["db.a"].partitions == {42}
                assert changes["db.b"].kind == ChangeKind.UNCHANGED
                raise RuntimeError("audit failed")
        assert sync.get_refresh_checkpoint("prod", "target") == original
        reader.expired = True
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
        state.update_refresh_checkpoint("dev", "target", first, None)
    assert state.get_refresh_checkpoint("dev", "target") == second
    state.update_refresh_checkpoint("dev", "target", second, None)
    assert state.get_refresh_checkpoint("dev", "target") is None
    state.update_refresh_checkpoint("dev", "target", None, first)
    state.reset(default_catalog=None)
    assert state.get_refresh_checkpoint("dev", "target") is None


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
    assert state.get_refresh_checkpoint("prod", "target") is None
    state.update_refresh_checkpoint("prod", "target", None, checkpoint)
    state.migrator._backup_state()
    state.update_refresh_checkpoint("prod", "target", checkpoint, None)
    state.rollback()
    assert state.get_refresh_checkpoint("prod", "target") == checkpoint


def test_failed_initial_refresh_and_discovery(state):
    reader = Reader()
    sources = {"db.a": ("day", reader)}
    with pytest.raises(RuntimeError, match="write"):
        with checkpoint_refresh(state, "prod", "target", "v1", sources):
            raise RuntimeError("write failed")
    assert state.get_refresh_checkpoint("prod", "target") is None
    with checkpoint_refresh(state, "prod", "target", "v1", sources):
        pass
    previous = state.get_refresh_checkpoint("prod", "target")
    reader.versions["db.a"] = "a2"
    sources["db.missing"] = ("day", reader)
    with pytest.raises(KeyError, match="missing"):
        with checkpoint_refresh(state, "prod", "target", "v1", sources):
            pytest.fail("Refresh started without all sources")
    assert state.get_refresh_checkpoint("prod", "target") == previous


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
    before = state.get_refresh_checkpoint("prod", "target")
    with pytest.raises(SQLMeshError, match="target changed"):
        with refresh() as changes:
            assert changes["db.a"].kind == ChangeKind.UNCHANGED
            output = "unrelated"
    assert state.get_refresh_checkpoint("prod", "target") == before
    with refresh() as changes:
        assert changes["db.a"].kind == ChangeKind.FULL
