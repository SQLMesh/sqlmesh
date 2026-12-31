# SPDX-License-Identifier: Apache-2.0

"""Exercise SQLMesh model boundaries against real Iceberg snapshots."""

import json
import typing as t
import secrets
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from sqlmesh import Context
from sqlmesh.core.engine_adapter import TrinoEngineAdapter

if t.TYPE_CHECKING or __package__:
    from examples.dynamic_tables.demo import ROOT, START, connect
else:
    from demo import ROOT, START, connect

DYNAMIC = "DYNAMIC_TABLE"
MODELS = {
    "live_orders": (DYNAMIC, "raw_orders"),
    "full_copy": ("FULL", "live_orders"),
    "by_key": ("INCREMENTAL_BY_UNIQUE_KEY (unique_key order_id)", "live_orders"),
    "by_date": ("INCREMENTAL_BY_TIME_RANGE (time_column ds)", "live_orders"),
    "read_view": ("VIEW", "live_orders"),
    "inline_orders": ("EMBEDDED", "live_orders"),
    "after_full": (DYNAMIC, "full_copy"),
    "after_key": (DYNAMIC, "by_key"),
    "after_date": (DYNAMIC, "by_date"),
    "after_inline": (DYNAMIC, "inline_orders"),
    "after_dynamic": (DYNAMIC, "live_orders"),
}


def project(path: Path, schema: str, models: t.Mapping[str, t.Tuple[str, str]] = MODELS) -> Context:
    (path / "models").mkdir()
    (path / "config.yaml").write_text(
        (ROOT / "config.yaml").read_text().replace("demo_run", schema)
    )
    for name, (kind, parent) in models.items():
        predicate = (
            " WHERE ds BETWEEN CAST(@start_ds AS DATE) AND CAST(@end_ds AS DATE)"
            if name == "by_date"
            else ""
        )
        (path / "models" / f"{name}.sql").write_text(f"""
            MODEL (name {schema}.{name}, kind {kind});
            SELECT order_id, ds, cents FROM {schema}.{parent}{predicate};
        """)
    return Context(paths=path)


def check(
    i: int,
    clock: datetime,
    results: t.Dict[str, t.Any],
    snapshots: t.Dict[str, str],
    changed: t.List[str],
    ends: t.Dict[str, int],
) -> None:
    if (
        None in snapshots.values()
        or len(ends) != len(results)
        or set(ends.values()) != {int(clock.timestamp() * 1000)}
    ):
        raise AssertionError((ends, snapshots))
    if i == 1:
        expected_changes = {
            "full_copy",
            "by_key",
            "by_date",
            "after_full",
            "after_key",
            "after_date",
        }
        if set(changed) != expected_changes:
            raise AssertionError(changed)
    current = [[[1, 100]], [[1, 100]], [[1, 150], [2, 200]], [[2, 200]]][i]
    for name, rows in results.items():
        expected = current
        if name in ("by_date", "after_date") and i >= 2:
            expected = [[1, 100], [2, 200]]
        if name in ("by_key", "after_key") and i == 3:
            expected = [[1, 150], [2, 200]]
        if rows != expected:
            raise AssertionError((name, rows, expected))


def view_probe(path: Path, cursor: t.Any) -> t.Dict[str, t.Any]:
    # A Trino view cannot supply Iceberg snapshot metadata.
    schema = "viewprobe_" + secrets.token_hex(4)
    cursor.execute(f"CREATE SCHEMA {schema}").fetchall()
    cursor.execute(
        f"CREATE TABLE {schema}.raw_orders AS SELECT 1 order_id, DATE '2025-01-01' ds, 100 cents"
    ).fetchall()
    ctx = project(
        path,
        schema,
        {
            "read_view": ("VIEW", "raw_orders"),
            "after_view": ("DYNAMIC_TABLE (on_unsupported FULL)", "read_view"),
        },
    )
    try:
        ctx.plan("prod", execution_time=START, auto_apply=True, no_prompts=True)
        table = ctx.table_name(f"{schema}.after_view", prod=True)
        assert isinstance(ctx.engine_adapter, TrinoEngineAdapter)
        reader = ctx.engine_adapter.iceberg_change_reader()
        versions = [reader.current_version(table)]
        for day in (1, 2):
            if day == 2:
                cursor.execute(f"UPDATE {schema}.raw_orders SET cents = 500").fetchall()
            status = ctx.run(execution_time=START + timedelta(days=day), skip_janitor=True)
            if not status.is_success:
                raise AssertionError(status)
            versions.append(reader.current_version(table))
            cents = cursor.execute(f"SELECT cents FROM {schema}.after_view").fetchone()[0]
            if cents != (100 if day == 1 else 500):
                raise AssertionError(cents)
        if len(set(versions)) != 3:
            raise AssertionError(versions)
        return dict(schema=schema, full_refresh_versions=versions)
    finally:
        ctx.close()


def trial(path: Path, cursor: t.Any) -> t.List[t.Dict[str, t.Any]]:
    schema = "mixed_" + secrets.token_hex(4)

    def sql(q: str) -> t.List[t.Any]:
        return cursor.execute(q).fetchall()

    raw = f"{schema}.raw_orders"
    sql(f"CREATE SCHEMA {schema}")
    sql(f"CREATE TABLE {raw} AS SELECT 1 AS order_id, DATE '2025-01-01' AS ds, 100 AS cents")
    ctx = project(path, schema)
    report = []
    previous: t.Dict[str, str] = {}
    try:
        for i, event in enumerate(["plan", "quiet", "late update and new order", "delete"]):
            clock = START + timedelta(days=i)
            if i == 2:
                sql(f"UPDATE {raw} SET cents=150 WHERE order_id=1")
                sql(f"INSERT INTO {raw} VALUES (2,DATE '2025-01-03',200)")
            if i == 3:
                sql(f"DELETE FROM {raw} WHERE order_id=1")
            if not i:
                ctx.plan("prod", execution_time=clock, auto_apply=True, no_prompts=True)
            else:
                status = ctx.run(execution_time=clock, skip_janitor=True)
                if not status.is_success:
                    raise AssertionError(status)
            ends = ctx.state_reader.max_interval_end_per_model("prod")
            snapshots = {}
            results = {}
            for name, (kind, parent) in MODELS.items():
                if kind == "EMBEDDED":
                    continue
                model = f"{schema}.{name}"
                results[name] = sql(f"SELECT order_id,cents FROM {model} ORDER BY order_id")
                if kind != "VIEW":
                    table = ctx.table_name(model, prod=True)
                    assert isinstance(ctx.engine_adapter, TrinoEngineAdapter)
                    snapshots[name] = ctx.engine_adapter.iceberg_change_reader().current_version(
                        table
                    )
            changed = [n for n, v in snapshots.items() if v != previous.get(n)]
            check(i, clock, results, snapshots, changed, ends)
            print(event, changed, flush=True)
            report.append(
                dict(
                    event=event, snapshots=snapshots, rows=results, changed=changed, intervals=ends
                )
            )
            previous = snapshots
    finally:
        ctx.close()
    return report


if __name__ == "__main__":
    with connect() as conn, tempfile.TemporaryDirectory() as temp:
        runs = trial(Path(temp), conn.cursor())
        with tempfile.TemporaryDirectory() as view_path:
            probe = view_probe(Path(view_path), conn.cursor())
        Path("report-mixed.json").write_text(
            json.dumps(dict(runs=runs, view_probe=probe), indent=2)
        )
