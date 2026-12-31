# Dynamic table verification on Trino

Use a disposable local environment. From the repository root install the project with
its Trino and Postgres extras, then run these commands from this directory.

```sh
docker compose up -d
# Wait for Trino to finish starting and for SHOW SCHEMAS FROM iceberg to work.
python lifecycle.py
python compatibility.py
python mixed.py
python retry.py
python verify_refresh.py
python partitions.py
```

The scripts use fresh schemas and write local JSON reports. They leave the generated
tables in the demo services for inspection. The configuration uses local credentials
and raises the Iceberg open partition writer limit to 500 for the 400-partition build.
Stop the disposable stack with `docker compose down` when finished.

- `lifecycle.py` alternates prod and dev runs against one physical table, checks
  each result against a fresh aggregation, then drops the generated target and
  verifies that the next run rebuilds it. Use only with a disposable catalog.
- `compatibility.py` tests the default planning error and explicit `on_unsupported FULL`
  on DuckDB, PostgreSQL and a Trino join across Iceberg and the system connector.
  It checks that changed rows reach the output without creating a snapshot checkpoint.
- `mixed.py` checks an initial plan, a quiet run, a late change with an insert, and
  a deletion across dynamic, full, time-range, unique-key, embedded and view models.
  It asserts expected differences in downstream results. A separate view probe
  checks the explicit upstream view fallback.
- `verify_refresh.py` checks the reported decisions against Trino writes and a full
  reference query after a quiet run, insert, late correction, partition move and
  deletion. Use `--expire` only in a disposable catalog already configured to allow
  zero retention. This option expires the new fixture table’s history and checks
  the full rebuild. The default compose configuration keeps normal retention.
- `retry.py` changes one of two joined inputs and deliberately fails a blocking
  audit. It checks that the target changed but the checkpoint did not advance,
  then fixes the input and retries the same interval. Its report includes the planned and final events.
- `partitions.py` builds 10 million rows across 400 identity partitions. Each update
  changes 80 rows distributed over 1, 10 or 80 partitions. Both arms read the same
  source, use partitioned targets and alternate execution order. Each step checks
  all 400 results against a fresh aggregation and confirms which writes executed.
  The report pairs the final refresh decision with the measured writes.
  A separate filtered query provides a scan control.

## Local observations

Trino 475, Iceberg REST, MinIO and PostgreSQL on one host. The services ran locally
with MinIO in Docker. The compose stack is provided for reproduction. Elapsed time
covers the SQLMesh plan or run. Physical input includes matching finished Trino
queries in the run window, including metadata. It excludes the reference queries.
Values below use decimal MB. Updated cases are means of two trials each.

| Changed partitions | AUTO input MB | FULL input MB | AUTO seconds | FULL seconds |
| --- | ---: | ---: | ---: | ---: |
| Quiet (one check) | <0.001 | 39.66 | 0.89 | 4.42 |
| 1 | 0.73 | 39.70 | 2.28 | 3.17 |
| 10 | 1.64 | 39.71 | 1.77 | 3.30 |
| 80 | 8.76 | 39.72 | 2.96 | 3.44 |

At 80 partitions the two AUTO runs took 2.70 and 3.22 seconds. FULL took 4.16
and 2.72 seconds. Reduced physical input was consistent. Latency varied with run
order, caching and metadata costs. The sample is too small to predict production
latency or establish a crossover threshold.

## V1 retest with decision reporting

We repeated the same workload on a fresh table with the post-write version check
and refresh reporting enabled. The test matched the planned and final decision by
run ID, checked it against the Trino writes and compared the entire output to a
fresh aggregate after each step. All eight scheduled checks passed.

| Changed partitions | AUTO input MB | FULL input MB | AUTO seconds | FULL seconds |
| --- | ---: | ---: | ---: | ---: |
| Quiet (one check) | <0.001 | 39.66 | 0.26 | 2.51 |
| 1 | 0.73 | 39.70 | 1.06 | 1.90 |
| 10 | 1.64 | 39.71 | 1.24 | 1.98 |
| 80 | 8.76 | 39.72 | 1.94 | 1.99 |

The first check built the target. The quiet check read 246 bytes and issued no
target write. Each of the six updates issued one partition merge. At 80 changed
partitions, AUTO took 1.74 and 2.14 seconds, while FULL took 2.31 and 1.67 seconds.
The elapsed times illustrate run-to-run variation. Neither trial isolates the
overhead of reporting or the post-write check.
