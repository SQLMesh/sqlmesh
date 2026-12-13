# SPDX-License-Identifier: Apache-2.0

import json
import secrets
import tempfile
import typing as t
from datetime import timedelta
from pathlib import Path

from sqlmesh import Context
from sqlmesh.core.engine_adapter.trino import TrinoEngineAdapter

if t.TYPE_CHECKING or __package__:
    from examples.dynamic_tables.demo import ROOT, START, connect, capture_refreshes
else:
    from demo import ROOT, START, connect, capture_refreshes

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, connect() as conn:
        path = Path(tmp)
        schema = "race_" + secrets.token_hex(4)
        name = schema + ".revenue"
        raw = schema + ".orders"

        def sql(query: str) -> t.List[t.List[t.Any]]:
            return conn.cursor().execute(query).fetchall()

        sql(f"CREATE SCHEMA {schema}")
        sql(
            f"CREATE TABLE {raw} WITH (partitioning=ARRAY['day_id']) AS SELECT * FROM (VALUES (1,10),(2,20),(2,5)) r(day_id,cents)"
        )
        (path / "models").mkdir()
        (path / "config.yaml").write_text(
            (ROOT / "config.yaml").read_text().replace("demo_run", schema)
        )
        query = f"SELECT day_id, SUM(cents) AS revenue FROM {raw} GROUP BY day_id"
        (path / "models/revenue.sql").write_text(
            f"MODEL (name {name}, kind DYNAMIC_TABLE, partitioned_by day_id); {query};"
        )
        ctx = Context(paths=path)
        results: t.List[t.Dict[str, object]] = []
        with capture_refreshes() as events:
            ctx.plan("prod", execution_time=START, auto_apply=True, no_prompts=True)
            target = ctx.table_name(name, prod=True)
            ctx.plan(
                "dev",
                include_unmodified=True,
                execution_time=START,
                auto_apply=True,
                no_prompts=True,
            )
            env = ctx.state_reader.get_environment("dev")
            assert env and env.snapshots[0].table_name() == target
            adapter = ctx.engine_adapter
            assert isinstance(adapter, TrinoEngineAdapter)
            reader = adapter.iceberg_change_reader()
            for i, (environment, expected) in enumerate(
                [
                    ("prod", "FULL"),
                    ("dev", "SKIPPED"),
                    ("prod", "SKIPPED"),
                    ("dev", "INCREMENTAL"),
                    ("prod", "SKIPPED"),
                ]
            ):
                if i == 3:
                    sql(f"UPDATE {raw} SET cents=15 WHERE day_id=1")
                if i:
                    events.clear()
                    assert ctx.run(
                        environment, execution_time=START + timedelta(days=i), skip_janitor=True
                    ).is_success
                print(i, events, flush=True)
                event = events[-1]
                assert event["environment"] == environment and event["decision"] == expected
                assert event["target"] == target
                current = reader.current_version(target)
                checkpoint = ctx.state_reader.get_refresh_checkpoint(target)
                assert checkpoint is not None and checkpoint.output_version == current
                if i:
                    assert (current == results[-1]["version"]) == (expected == "SKIPPED")
                assert sql(f"SELECT * FROM {target} ORDER BY 1") == sql(query + " ORDER BY 1")
                results.append(dict(version=current, event=event))
        Path("alternating.json").write_text(json.dumps(results, indent=2))
        sql(f"DROP TABLE {target}")
        with capture_refreshes() as events:
            assert ctx.run(
                "prod", execution_time=START + timedelta(days=5), skip_janitor=True
            ).is_success
            assert events[-1]["decision"] == "FULL"
            assert sql(f"SELECT * FROM {target} ORDER BY 1") == sql(query + " ORDER BY 1")
            checkpoint = ctx.state_reader.get_refresh_checkpoint(target)
            assert checkpoint is not None
            assert checkpoint.output_version == reader.current_version(target)
            Path("recreation.json").write_text(json.dumps(events, indent=2))
        ctx.close()
