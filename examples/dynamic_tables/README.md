# Dynamic table verification on Trino

Use a disposable local environment. From the repository root install the project with
its Trino and Postgres extras, then run these commands from this directory.

```sh
docker compose up -d
# Wait for Trino to finish starting and for SHOW SCHEMAS FROM iceberg to work.
python compatibility.py
python mixed.py
python retry.py
python partitions.py
```

The scripts use fresh schemas and write local JSON reports. They leave the generated
tables in the demo services for inspection. The configuration uses local credentials
and raises the Iceberg open partition writer limit to 500 for the 400-partition build.
Stop the disposable stack with `docker compose down` when finished.

- `compatibility.py` tests the default planning error and explicit `on_unsupported FULL`
  on DuckDB, PostgreSQL and a Trino join across Iceberg and the system connector.
  It checks that changed rows reach the output without creating a snapshot checkpoint.
- `mixed.py` checks an initial plan, a quiet run, a late change with an insert, and
  a deletion across dynamic, full, time-range, unique-key, embedded and view models.
  It asserts expected differences in downstream results. A separate view probe
  checks the explicit upstream view fallback.
- `retry.py` changes one of two joined inputs and deliberately fails a blocking
  audit. It checks that the target changed but the checkpoint did not advance,
  then fixes the input and retries the same interval.
- `partitions.py` builds 10 million rows across 400 identity partitions. Each update
  changes 80 rows distributed over 1, 10 or 80 partitions. Both arms read the same
  source, use partitioned targets and alternate execution order. Each step checks
  all 400 results against a fresh aggregation and confirms which writes executed.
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
