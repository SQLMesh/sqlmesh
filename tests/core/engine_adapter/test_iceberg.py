# SPDX-License-Identifier: Apache-2.0

from unittest.mock import Mock

import pytest
from sqlglot import exp, parse_one

from sqlmesh.core.engine_adapter import TrinoEngineAdapter
from sqlmesh.core.engine_adapter.iceberg import TrinoIcebergReader
from sqlmesh.utils.errors import SQLMeshError


def test_pin():
    adapter = TrinoEngineAdapter(lambda: None)
    table = parse_one("SELECT * FROM db.t AS x", dialect="trino").find(exp.Table)
    pinned = adapter.pin_iceberg_snapshot(table, "7")
    assert pinned.sql("trino") == "db.t FOR VERSION AS OF 7 AS x"
    assert not table.args.get("version")
    with pytest.raises(SQLMeshError, match="already"):
        adapter.pin_iceberg_snapshot(pinned, "10")


def test_missing_main():
    adapter = Mock()
    adapter.fetchone.return_value = None
    with pytest.raises(SQLMeshError, match="No main"):
        TrinoIcebergReader(adapter).current_version("ice.db.orders")
