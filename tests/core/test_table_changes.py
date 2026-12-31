# SPDX-License-Identifier: Apache-2.0

import pytest

from sqlmesh.core.table_changes import ChangeKind, ChangeWindow, TableChangeReader, TableChanges


class Reader(TableChangeReader):
    def current_version(self, table):
        return "b"

    def _discover(self, window):
        raise OSError("metadata unavailable")


def test_discovery():
    reader = Reader()
    current = reader.current_version("db.t")
    first = ChangeWindow("db.t", "key", None, current)
    assert reader.discover(first).kind == ChangeKind.FULL
    same = ChangeWindow("db.t", "key", current, current)
    assert reader.discover(same).kind == ChangeKind.UNCHANGED
    with pytest.raises(OSError):
        reader.discover(ChangeWindow("db.t", "key", "a", current))


def test_invalid_change_decisions():
    window = ChangeWindow("db.t", "key", "a", "b")
    with pytest.raises(ValueError, match="identical"):
        TableChanges(window, ChangeKind.UNCHANGED)
    with pytest.raises(ValueError, match="nonempty"):
        TableChanges(window, ChangeKind.PARTITIONS)
    with pytest.raises(ValueError, match="reason"):
        TableChanges(window, ChangeKind.FULL)
    with pytest.raises(ValueError, match="nonempty"):
        TableChanges(window, ChangeKind.FULL, frozenset({1}), "unsupported")
