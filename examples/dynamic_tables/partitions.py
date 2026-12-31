# SPDX-License-Identifier: Apache-2.0

"""Compare sparse changes at equal row counts and different partition fan-outs."""

import json
import typing as t
import re
import time
import secrets
import tempfile
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path

import requests
from sqlmesh import Context
from sqlmesh.core.engine_adapter import TrinoEngineAdapter

if t.TYPE_CHECKING or __package__:
    from examples.dynamic_tables.demo import ROOT, START, capture_refreshes, connect
else:
    from demo import ROOT, START, capture_refreshes, connect

SIZE = {unit: 1024**i for i, unit in enumerate(("B", "kB", "MB", "GB", "TB"))}


def parse(value: str, units: t.Mapping[str, int]) -> float:
    match = re.fullmatch(r"([0-9.]+)([A-Za-z]+)", value)
    if not match:
        raise ValueError(value)
    return float(match[1]) * units[match[2]]


def measure(
    sql: t.Callable[..., t.List[t.Any]],
    ctx: Context,
    schema: str,
    clock: datetime,
    event: str,
    previous: t.Dict[str, str],
    names: t.Tuple[str, ...],
    raw: str,
) -> t.Dict[str, t.Any]:
    marker = sql("SELECT current_timestamp")[0][0]
    start = time.monotonic()
    if event == "plan":
        ctx.plan("prod", execution_time=clock, auto_apply=True, no_prompts=True)
    else:
        status = ctx.run(execution_time=clock, skip_janitor=True)
        if not status.is_success:
            raise AssertionError(status)
    elapsed = time.monotonic() - start
    queries = sql(
        """SELECT query_id, query FROM system.runtime.queries
        WHERE created >= ? AND (strpos(query, ?) > 0 OR strpos(query, ?) > 0) AND state='FINISHED'
        ORDER BY created""",
        [marker, schema, raw.split(".")[0]],
    )
    stats = {}
    for qid, _ in queries:
        response = requests.get(
            f"http://127.0.0.1:18081/v1/query/{qid}", headers={"X-Trino-User": "demo"}, timeout=15
        )
        response.raise_for_status()
        data = response.json()["queryStats"]
        stats[qid] = {
            k: data[k]
            for k in (
                "totalCpuTime",
                "physicalInputDataSize",
                "physicalWrittenDataSize",
                "physicalInputPositions",
            )
        }
    ends = ctx.state_reader.max_interval_end_per_model("prod")
    if len(ends) != len(names) or set(ends.values()) != {int(clock.timestamp() * 1000)}:
        raise AssertionError(ends)
    outputs = {}
    for n in names:
        table = ctx.table_name(schema + "." + n, prod=True)
        assert isinstance(ctx.engine_adapter, TrinoEngineAdapter)
        outputs[n] = ctx.engine_adapter.iceberg_change_reader().current_version(table)
    changed = sorted(n for n in names if outputs[n] != previous.get(n))
    merges = sum("MERGE INTO" in q.upper() for _, q in queries)
    writes = merges + sum("CREATE OR REPLACE TABLE" in q.upper() for _, q in queries)
    if not queries or writes != len(changed) or None in outputs.values():
        raise AssertionError((writes, changed, outputs))
    return dict(
        merges=merges, seconds=round(elapsed, 4), metrics=stats, outputs=outputs, changed=changed
    )


def model(stack: ExitStack, raw: str, kind: str) -> t.Tuple[str, str, Context, t.Dict[str, str]]:
    schema = "arm_" + secrets.token_hex(4)
    path = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    (path / "models").mkdir()
    (path / "config.yaml").write_text(
        (ROOT / "config.yaml").read_text().replace("demo_run", schema)
    )
    (path / "models/revenue.sql").write_text(f"""
        MODEL (name {schema}.revenue, kind {kind}, partitioned_by day_id);
        SELECT day_id, COUNT(*) AS orders, SUM(cents) AS revenue FROM {raw} GROUP BY day_id;
    """)
    ctx = Context(paths=path)
    stack.callback(ctx.close)
    return kind, schema, ctx, {}


def seed_orders(sql: t.Callable[[str], t.List[t.Any]]) -> str:
    source = "days_" + secrets.token_hex(4)
    raw = source + ".orders"
    print("Creating", raw, flush=True)
    sql(f"CREATE SCHEMA {source}")
    sql(f"""CREATE TABLE {raw} (day_id integer, order_id integer, cents bigint)
         WITH (partitioning=ARRAY['day_id'],format='PARQUET')""")
    for start in range(0, 400, 50):
        sql(f"""INSERT INTO {raw}
             SELECT d, n, mod(CAST(n AS bigint)*7919+d*37,100003)
             FROM UNNEST(sequence({start},{start + 49})) AS days(d)
             CROSS JOIN UNNEST(sequence(0,4)) AS batches(b)
             CROSS JOIN UNNEST(sequence(1,5000)) AS ids(k)
             CROSS JOIN LATERAL (SELECT b*5000+k AS n)""")
    counts = sql(f'SELECT count(*), sum(record_count) FROM {source}."orders$partitions"')[0]
    if list(counts) != [400, 10000000]:
        raise AssertionError(counts)
    print("Seed verified", counts, flush=True)
    return raw


def main() -> None:
    with ExitStack() as stack:
        cursor = stack.enter_context(connect()).cursor()

        def sql(query: str, params: t.Optional[t.List[t.Any]] = None) -> t.List[t.Any]:
            return cursor.execute(query, params).fetchall()

        raw = seed_orders(sql)
        arms = [model(stack, raw, k) for k in ("DYNAMIC_TABLE", "FULL")]
        baseline: t.Dict[int, int] = {}
        records = []
        for i, width in enumerate([0, 0, 1, 10, 80, 80, 10, 1]):
            event = "plan" if not i else "quiet" if not width else "update"
            touched = [j * 400 // width for j in range(width)]
            if width:
                where = "day_id IN (" + ",".join(map(str, touched)) + ")"
                sql(f"UPDATE {raw} SET cents=cents+1 WHERE {where} AND order_id <= {80 // width}")
                if cursor.rowcount != 80:
                    raise AssertionError(cursor.rowcount)
            pair = []
            for kind, schema, ctx, previous in arms[:: 1 if i % 2 else -1]:
                with capture_refreshes() as events:
                    r = measure(
                        sql,
                        ctx,
                        schema,
                        START + timedelta(days=i),
                        event,
                        previous,
                        names=("revenue",),
                        raw=raw,
                    )
                if kind == "DYNAMIC_TABLE":
                    planned, done = events
                    expected = "FULL" if not i else "INCREMENTAL" if width else "SKIPPED"
                    assert planned["outcome"] == "PLANNED" and done["outcome"] == "SUCCEEDED"
                    assert planned["run_id"] == done["run_id"]
                    assert planned["decision"] == done["decision"] == expected
                    assert done["partition_count"] == (width or None)
                    assert done["write_completed"] == bool(r["changed"])
                    assert done["checkpoint"] == ("ADVANCED" if r["changed"] else "UNCHANGED")
                    r["refresh"] = done
                elif events:
                    raise AssertionError(events)
                if bool(r["changed"]) != (kind == "FULL" or event != "quiet"):
                    raise AssertionError(r)
                if r["merges"] != int(kind == "DYNAMIC_TABLE" and width > 0):
                    raise AssertionError(r)
                previous.update(r["outputs"])
                read = sum(parse(m["physicalInputDataSize"], SIZE) for m in r["metrics"].values())
                positions = sum(m["physicalInputPositions"] for m in r["metrics"].values())
                print(i, width, kind, r["seconds"], positions, read, flush=True)
                r.update(
                    kind=kind,
                    step=i,
                    partitions=width,
                    event=event,
                    read_bytes=read,
                    positions=positions,
                )
                pair.append(r)
            reference = sql(
                f"SELECT day_id,count(*),sum(cents) FROM {raw} GROUP BY day_id ORDER BY 1"
            )
            if i and any(
                n != 25000 or total != baseline[d] + (80 // width if d in touched else 0)
                for d, n, total in reference
            ):
                raise AssertionError("Unexpected daily total")
            baseline = {d: total for d, n, total in reference}
            if len(reference) != 400:
                raise AssertionError(len(reference))
            for _, schema, _, _ in arms:
                if sql(f"SELECT * FROM {schema}.revenue ORDER BY 1") != reference:
                    raise AssertionError(schema)
            if width:
                control = sql(
                    f"SELECT day_id,count(*),sum(cents) FROM {raw} WHERE {where} GROUP BY day_id ORDER BY 1"
                )
                if control != [row for row in reference if row[0] in touched]:
                    raise AssertionError(control)
                qid = cursor.query_id
                response = requests.get(
                    f"http://127.0.0.1:18081/v1/query/{qid}",
                    headers={"X-Trino-User": "demo"},
                    timeout=15,
                )
                response.raise_for_status()
                stats = response.json()["queryStats"]
                pair.append(
                    dict(
                        kind="FILTERED_SELECT",
                        step=i,
                        partitions=width,
                        query_id=qid,
                        read_bytes=parse(stats["physicalInputDataSize"], SIZE),
                        positions=stats["physicalInputPositions"],
                    )
                )
            records.extend(pair)
            Path("report-partitions.json").write_text(json.dumps(records, indent=2))


if __name__ == "__main__":
    main()
