# SPDX-License-Identifier: Apache-2.0

"""Verify a two-source refresh can recover after a blocking audit."""

import json
import typing as t
import secrets
import tempfile
from datetime import timedelta
from pathlib import Path

from sqlmesh import Context
from sqlmesh.core.engine_adapter import TrinoEngineAdapter
from sqlmesh.core.state_sync.checkpoint import RefreshCheckpoint

if t.TYPE_CHECKING or __package__:
    from examples.dynamic_tables.demo import ROOT, START, capture_refreshes, connect
else:
    from demo import ROOT, START, capture_refreshes, connect


def trial(path: Path, cursor: t.Any) -> t.Dict[str, t.Any]:
    schema = "retry_" + secrets.token_hex(4)
    name = f"{schema}.priced"

    def sql(query: str) -> t.List[t.Any]:
        return cursor.execute(query).fetchall()

    sql(f"CREATE SCHEMA {schema}")
    sql(f"CREATE TABLE {schema}.orders AS SELECT 1 AS id, 3 AS qty")
    sql(f"CREATE TABLE {schema}.prices AS SELECT 1 AS id, 10 AS price")
    (path / "models").mkdir()
    (path / "config.yaml").write_text(
        (ROOT / "config.yaml").read_text().replace("demo_run", schema)
    )
    (path / "models" / "priced.sql").write_text(f"""
        MODEL (name {name}, kind DYNAMIC_TABLE, audits (not_null(columns := (amount))));
        SELECT o.id, o.qty * p.price AS amount
        FROM {schema}.orders AS o JOIN {schema}.prices AS p ON o.id = p.id;
    """)
    ctx = Context(paths=path)
    try:
        ctx.plan("prod", execution_time=START, auto_apply=True, no_prompts=True)
        target = ctx.table_name(name, prod=True)
        assert isinstance(ctx.engine_adapter, TrinoEngineAdapter)
        reader = ctx.engine_adapter.iceberg_change_reader()

        def checkpoint() -> t.Optional[RefreshCheckpoint]:
            return ctx.state_reader.get_refresh_checkpoint(target)

        before = checkpoint()
        assert before and len(before.sources) == 2
        assert sql(f"SELECT amount FROM {name}")[0][0] == 30
        sql(f"UPDATE {schema}.prices SET price=NULL")
        clock = START + timedelta(days=1)
        assert not ctx.run(execution_time=clock, skip_janitor=True).is_success
        failed_version = reader.current_version(target)
        assert failed_version != before.output_version and checkpoint() == before
        assert sql(f"SELECT amount FROM {name}")[0][0] is None
        sql(f"UPDATE {schema}.prices SET price=20")
        assert ctx.run(execution_time=clock, skip_janitor=True).is_success
        after = checkpoint()
        assert after and after.output_version == reader.current_version(target) != failed_version
        assert len(set(after.sources) & set(before.sources)) == 1
        assert sql(f"SELECT amount FROM {name}")[0][0] == 60
        return dict(
            initial=before.output_version, failed=failed_version, retried=after.output_version
        )
    finally:
        ctx.close()


if __name__ == "__main__":
    with connect() as conn, tempfile.TemporaryDirectory() as temp:
        with capture_refreshes() as events:
            result = trial(Path(temp), conn.cursor())
        initial, failed, retried = events[1::2]
        assert initial["checkpoint"] == retried["checkpoint"] == "ADVANCED"
        assert failed["outcome"] == "FAILED" and failed["write_completed"]
        assert failed["checkpoint"] == "NOT_CONFIRMED"
        assert retried["decision"] == "FULL"
        result["events"] = events
        Path("report-retry.json").write_text(json.dumps(result, indent=2))
