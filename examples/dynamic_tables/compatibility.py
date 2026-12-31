# SPDX-License-Identifier: Apache-2.0

"""Check ERROR and FULL with real unsupported connectors and mixed sources."""

import json
import typing as t
import secrets
import tempfile
from datetime import timedelta
from pathlib import Path

from ruamel.yaml import YAML
from sqlmesh import Context
from sqlmesh.utils.errors import PlanError

if t.TYPE_CHECKING or __package__:
    from examples.dynamic_tables.demo import ROOT, START
else:
    from demo import ROOT, START


def check(engine: str, fallback: bool) -> str:
    schema = "compat_" + secrets.token_hex(4)
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp)
        yaml = YAML(typ="safe")
        config = yaml.load((ROOT / "config.yaml").read_text())
        gateway = config["gateways"]["demo"]
        gateway["state_schema"] = schema + "_state"
        if engine == "duckdb":
            gateway["connection"] = {"type": "duckdb", "database": str(path / "test.db")}
            gateway.pop("state_connection")
        elif engine == "postgres":
            gateway["connection"] = gateway.pop("state_connection")
        config["model_defaults"]["dialect"] = engine
        yaml.dump(config, path / "config.yaml")
        (path / "models").mkdir()
        option = "(on_unsupported FULL)" if fallback else ""
        extra = (
            " CROSS JOIN (SELECT count(*) AS n FROM system.runtime.nodes) AS nodes"
            if engine == "trino"
            else ""
        )
        (path / "models" / "result.sql").write_text(f"""
            MODEL (name {schema}.result, kind DYNAMIC_TABLE {option});
            SELECT r.id AS id FROM {schema}.raw_data AS r{extra};
        """)
        ctx = Context(paths=path)
        adapter = ctx.engine_adapter
        try:
            adapter.execute(f"CREATE SCHEMA {schema}")
            adapter.execute(f"CREATE TABLE {schema}.raw_data AS SELECT 1 AS id")
            if not fallback:
                try:
                    ctx.plan_builder("prod", execution_time=START)
                except PlanError as error:
                    assert "on_unsupported FULL" in str(error)
                    assert not adapter.table_exists(f"{schema}.result")
                    return str(error)
                raise AssertionError("Expected planning failure")
            ctx.plan("prod", execution_time=START, auto_apply=True, no_prompts=True)
            row = adapter.fetchone(f"SELECT id FROM {schema}.result")
            assert row and row[0] == 1
            adapter.execute(f"UPDATE {schema}.raw_data SET id=2")
            assert ctx.run(execution_time=START + timedelta(days=1), skip_janitor=True).is_success
            row = adapter.fetchone(f"SELECT id FROM {schema}.result")
            assert row and row[0] == 2
            target = ctx.table_name(f"{schema}.result", prod=True)
            assert ctx.state_reader.get_refresh_checkpoint(target) is None
            return "FULL refreshed changed rows without a checkpoint"
        finally:
            ctx.close()


if __name__ == "__main__":
    results = {}
    for engine in ("duckdb", "postgres", "trino"):
        for fallback in (False, True):
            label = f"{engine} {'FULL' if fallback else 'ERROR'}"
            results[label] = check(engine, fallback)
            print(label, results[label], flush=True)
    Path("report-compatibility.json").write_text(json.dumps(results, indent=2))
