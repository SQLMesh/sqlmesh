# SPDX-License-Identifier: Apache-2.0

"""Check scheduled decisions against Iceberg writes and a fresh reference aggregation."""

import argparse
import json
import secrets
import typing as t
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path

if t.TYPE_CHECKING or __package__:
    from examples.dynamic_tables.demo import START, capture_refreshes, connect
    from examples.dynamic_tables.partitions import measure, model
else:
    from demo import START, capture_refreshes, connect
    from partitions import measure, model


def verify(expire: bool) -> None:
    with ExitStack() as stack:
        cursor = stack.enter_context(connect()).cursor()

        def sql(query: str, params: t.Optional[t.List[t.Any]] = None) -> t.List[t.Any]:
            return cursor.execute(query, params).fetchall()

        source = "verify_" + secrets.token_hex(6)
        raw = source + ".orders"
        sql(f"CREATE SCHEMA {source}")
        sql(
            f"CREATE TABLE {raw} WITH (partitioning=ARRAY['day_id']) AS "
            "SELECT * FROM (VALUES (1,1,10), (2,2,20)) r(day_id,id,cents)"
        )
        _, schema, ctx, previous = model(stack, raw, "DYNAMIC_TABLE")
        steps = [
            ("plan", "", "FULL", None),
            ("quiet", "", "SKIPPED", None),
            ("insert", f"INSERT INTO {raw} VALUES (3,3,30)", "INCREMENTAL", 1),
            ("late", f"UPDATE {raw} SET cents=15 WHERE id=1", "INCREMENTAL", 1),
            ("move", f"UPDATE {raw} SET day_id=4 WHERE id=2", "INCREMENTAL", 2),
            ("delete", f"DELETE FROM {raw} WHERE id=3", "INCREMENTAL", 1),
        ]
        if expire:
            steps.append(("expired", f"INSERT INTO {raw} VALUES (5,5,50)", "FULL", None))
        report: t.List[t.Dict[str, t.Any]] = []
        for i, (event, mutation, decision, count) in enumerate(steps):
            if mutation:
                sql(mutation)
            if event == "expired":
                prior = int(report[-1]["sources"][0]["current"])
                sql(f"ALTER TABLE {raw} EXECUTE expire_snapshots(retention_threshold => '0s')")
                assert not sql(
                    f'SELECT snapshot_id FROM {source}."orders$snapshots" WHERE snapshot_id={prior}'
                )
            with capture_refreshes() as events:
                actual = measure(
                    sql, ctx, schema, START + timedelta(days=i), event, previous, ("revenue",), raw
                )
            previous.update(actual["outputs"])
            planned, done = events
            assert planned["run_id"] == done["run_id"]
            assert done["decision"] == decision and done["partition_count"] == count, done
            assert done["outcome"] == "SUCCEEDED" and done["write_completed"] == bool(
                actual["changed"]
            )
            assert actual["merges"] == int(decision == "INCREMENTAL")
            assert bool(actual["changed"]) == (decision != "SKIPPED")
            expected = sql(
                f"SELECT day_id,count(*),sum(cents) FROM {raw} GROUP BY day_id ORDER BY 1"
            )
            assert sql(f"SELECT * FROM {schema}.revenue ORDER BY 1") == expected
            print(event, decision, done["reason"], flush=True)
            report.append(dict(event=event, **done))
        Path("report-refresh.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--expire",
        action="store_true",
        help="Expire history on the newly created demo source only. Requires a disposable catalog with zero minimum retention.",
    )
    verify(parser.parse_args().expire)
