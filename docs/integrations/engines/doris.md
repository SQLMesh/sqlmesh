# Apache Doris

!!! info
    The Apache Doris engine adapter is a community contribution. Due to this, only limited community support is available.

## Overview

[Apache Doris](https://doris.apache.org/) is an MPP analytical database based on columnar storage that supports real-time and batch analytics using the MySQL wire protocol.

SQLMesh connects to Apache Doris using `pymysql` and supports standard analytical workflows on internal OLAP tables (`DUPLICATE KEY` and `UNIQUE KEY` Merge-on-Write).

## Prerequisites

* Install SQLMesh with the Apache Doris extra:

```bash
pip install "sqlmesh[doris]"
```

* Configure a separate `state_connection` backend (Apache Doris is not supported as a SQLMesh `state_connection`; use DuckDB, Postgres, or MySQL instead).

## Connection Configuration Example

```yaml linenums="1" hl_lines="2 4-8 12-14"
gateways:
  doris:
    connection:
      type: doris
      host: doris-fe  # Frontend (FE) node address
      port: 9030      # MySQL query port (default: 9030)
      user: root
      password: your_password
      database: your_database
      # catalog: internal  # Optional catalog (for example, 'internal' or an external catalog)
      # Optional PyMySQL / TLS / session settings:
      # charset: utf8mb4
      # connect_timeout: 10
      # write_timeout: 60.0
      # schema_change_timeout: 120.0
      # ssl_ca: /path/to/ca.pem
      # ssl_verify_cert: true
      # session_variables:
      #   query_timeout: 600
      #   enable_profile: true
    state_connection:
      type: duckdb
      database: ./sqlmesh_state.db

default_gateway: doris

model_defaults:
  dialect: doris
```

### Connection Options

| Option                  | Description                                                                   |  Type  | Default | Required |
| ----------------------- | ----------------------------------------------------------------------------- | :----: | ------- | :------: |
| `type`                  | Engine type name — must be `doris`                                            | string | —       |    Y     |
| `host`                  | Hostname of the Doris FE node                                                 | string | —       |    Y     |
| `user`                  | Username for authentication                                                   | string | —       |    Y     |
| `password`              | Password for authentication                                                   | string | `""`    |    N     |
| `port`                  | Query port of the Doris FE node                                               |  int   | `9030`  |    N     |
| `database`              | Default database name                                                         | string | `None`  |    N     |
| `catalog`               | Default catalog name (e.g. `internal` or an external catalog)                 | string | `None`  |    N     |
| `charset`               | Character set for the connection                                              | string | `None`  |    N     |
| `collation`             | Collation for the connection                                                  | string | `None`  |    N     |
| `ssl_disabled`          | Whether to disable SSL                                                        |  bool  | `None`  |    N     |
| `ssl_ca`                | Path to CA certificate file for verifying the Doris FE server certificate     | string | `None`  |    N     |
| `ssl_cert`              | Path to client certificate file (for mutual TLS)                              | string | `None`  |    N     |
| `ssl_key`               | Path to client private key file (for mutual TLS)                              | string | `None`  |    N     |
| `ssl_key_password`      | Passphrase for an encrypted `ssl_key`                                         | string | `None`  |    N     |
| `ssl_verify_cert`       | Whether to verify the server certificate (defaults to True when `ssl_ca` is set) |  bool  | `None`  |    N     |
| `ssl_verify_identity`   | Whether to verify the server hostname matches the certificate (requires `ssl_ca`) |  bool  | `None`  |    N     |
| `connect_timeout`       | Connection timeout in seconds                                                 |  int   | `10`    |    N     |
| `read_timeout`          | Socket read timeout in seconds (must be longer than the slowest query, as PyMySQL drops the connection while a statement is still running) | float  | `None`  |    N     |
| `write_timeout`         | Socket write timeout in seconds                                               | float  | `None`  |    N     |
| `schema_change_timeout` | Maximum seconds to wait for async Doris `ALTER TABLE` schema-change jobs      | float  | `60.0`  |    N     |
| `session_variables`     | Map of session variable names to values applied via `SET SESSION <var> = ...` |  dict  | `None`  |    N     |
| `concurrent_tasks`      | Maximum concurrent tasks using this connection                                |  int   | `4`     |    N     |

### Single-Node Setup Note

On single-BE clusters (such as local Docker environments), Doris defaults to a replication factor of 3. Set `force_olap_table_replication_num = 1` in `fe.conf`, or specify `replication_num = '1'` in `physical_properties`.

## Supported Model Kinds & Table Types

| Model Kind                  | Default Table Type | Notes                                                                                     |
| --------------------------- | ------------------ | ----------------------------------------------------------------------------------------- |
| `FULL`                      | `DUPLICATE KEY`    | Supports optional `duplicate_key` or `unique_key` in `physical_properties`.               |
| `VIEW`                      | —                  | Supports table and column comments in `CREATE OR REPLACE VIEW`.                           |
| `SEED`                      | `DUPLICATE KEY`    | Loaded via batched `INSERT` statements.                                                   |
| `INCREMENTAL_BY_UNIQUE_KEY` | `UNIQUE KEY`       | Auto-promotes `unique_key` to a Doris `UNIQUE KEY` Merge-on-Write table (`DELETE`+`INSERT`). |
| `INCREMENTAL_BY_TIME_RANGE` | `UNIQUE KEY`       | Requires `physical_properties (unique_key = (...))`. Uses `DELETE` + `INSERT`.            |
| `SCD_TYPE_2_BY_TIME`        | `UNIQUE KEY`       | Requires `physical_properties (unique_key = (...))` including `valid_from`.               |
| `SCD_TYPE_2_BY_COLUMN`      | `UNIQUE KEY`       | Requires `physical_properties (unique_key = (...))` including `valid_from`.               |

### Why Incremental Models Require `UNIQUE KEY`

Apache Doris rejects subquery `DELETE` statements on `DUPLICATE KEY` tables. To ensure deletes generated by incremental and SCD Type 2 models execute cleanly, SQLMesh enforces `UNIQUE KEY` (with `enable_unique_key_merge_on_write = 'true'` and `DISTRIBUTED BY HASH(<key>) BUCKETS AUTO` by default) for incremental model kinds.

- For `INCREMENTAL_BY_UNIQUE_KEY`, SQLMesh automatically promotes the model's `unique_key`.
- For `INCREMENTAL_BY_TIME_RANGE` and `SCD_TYPE_2_*`, specify `physical_properties (unique_key = (...))`. Include `valid_from` in `unique_key` for SCD Type 2 models so historical versions remain distinct.

## Table Properties (`physical_properties`)

Configure Doris OLAP table clauses in `MODEL (physical_properties (...))`. Key columns are automatically ordered first in `CREATE TABLE` statements as required by Doris.

!!! note "Do not use model-level `partitioned_by`"
    Bare model-level `partitioned_by` (for example, `partitioned_by ds`) raises a `SQLMeshError` on Doris because Doris requires explicit `RANGE(...)` or `LIST(...)` partitioning with bounds or values. Use `physical_properties (partition_by = RANGE(...), partitions = (...))` (or `LIST(...)`) instead.

    Because `INCREMENTAL_BY_TIME_RANGE` models automatically inject `partitioned_by` from `time_column` by default (`partition_by_time_column = true`), you must either define `partition_by` in `physical_properties` or set `partition_by_time_column false` for an unpartitioned table.

| Property         | Example                                                                   | Notes                                                                    |
| ---------------- | ------------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| `unique_key`     | `unique_key = (user_id, event_date)`                                      | Sets `UNIQUE KEY` and defaults Merge-on-Write + `HASH` auto distribution.|
| `duplicate_key`  | `duplicate_key = (user_id, event_date)`                                   | Sets `DUPLICATE KEY` explicitly.                                         |
| `partition_by`   | `partition_by = RANGE(event_date)` / `LIST(region)`                       | `RANGE` or `LIST` partitioning (use `partitions` for initial partitions).|
| `partitions`     | `partitions = ('PARTITION p2025 VALUES LESS THAN ("2026-01-01")')`        | Initial partition definitions for `RANGE` / `LIST` tables.               |
| `distributed_by` | `'HASH(user_id) BUCKETS 8'` / `'HASH(user_id) BUCKETS AUTO'` / `'RANDOM'` | Distribution strategy and bucket count.                |
| Generic keys     | `replication_num = '1'`                                                   | Passed directly into Doris `PROPERTIES (...)` as string pairs.           |

### Example: Incremental Model

```sql
MODEL (
  name analytics.daily_events,
  kind INCREMENTAL_BY_TIME_RANGE (
    time_column event_date,
    partition_by_time_column false
  ),
  physical_properties (
    unique_key = (user_id, event_date),
    distributed_by = 'HASH(user_id) BUCKETS AUTO'
  )
);

SELECT
  user_id,
  event_date,
  event_count
FROM raw.events
WHERE event_date BETWEEN @start_ds AND @end_ds;
```

## Multi-Catalog Support

SQLMesh supports three-part `catalog.database.table` identifiers on Apache Doris across both the built-in `internal` catalog and configured Doris external catalogs (such as Iceberg or Hive).

- Set the optional `catalog` field on the Doris connection configuration to select the default catalog on connect (`SWITCH <catalog>`, followed by `USE <database>` if `database` is also configured). When `catalog` is omitted, Doris uses the server-selected default catalog (normally `internal`, or the user's `default_init_catalog` if configured in Doris 3.1+).
- Reference external catalog tables directly in model queries (for example, `SELECT * FROM iceberg_catalog.raw.events`), or declare models targeting writable catalogs using a three-part `MODEL (name my_catalog.my_db.my_model, ...)`.
- Write and DDL support in external catalogs depends on the underlying Doris catalog connector (for example, Iceberg/Hive catalogs vs. read-only JDBC/external catalogs).

## Scope & Limitations

- **Supported data types & widening:** Supports scalar types (`BOOLEAN`, `TINYINT`, `SMALLINT`, `INT`, `BIGINT`, `LARGEINT`, `FLOAT`, `DOUBLE`, `DECIMAL`, `CHAR`, `VARCHAR`, `STRING`/`TEXT`, `DATE`, `DATETIME`) as well as complex types (`ARRAY`, `MAP`, `JSON`, `VARIANT`), plus in-place type widening (`TINYINT` → `INT` → `BIGINT` → `LARGEINT` → `STRING`, `FLOAT` → `DOUBLE` → `STRING`, `VARCHAR` → `STRING`, `DATE` → `DATETIME`, and higher `DATETIME` precisions) via `ALTER TABLE ... MODIFY COLUMN`. Note that Doris does not allow modifying partition or bucketing columns (even for otherwise-supported widenings such as `INT` → `BIGINT`), and widening to `STRING` applies to value columns only since Doris does not allow `STRING` key columns (even with `RANDOM` distribution). `STRUCT` and `TIMESTAMPTZ` DDL generation await an upstream `sqlglot` upgrade (while `columns()` reads existing Doris `STRUCT` columns), and `AGGREGATE KEY` tables are not yet supported.
- **No materialized views yet:** Targets Doris internal/external tables and regular views (`kind VIEW`).
- **Non-atomic `FULL` replacement:** Doris does not support `CREATE OR REPLACE TABLE` or multi-statement DDL/DML transactions; `FULL` refreshes empty and repopulate the target table using separate statements.
- **No tuple `IN` or standalone `CREATE INDEX`:** Handled automatically via adapter capability flags (`SUPPORTS_TUPLE_IN = False`, `SUPPORTS_INDEXES = False`).
- **Async schema changes:** `alter_table` polls `SHOW ALTER TABLE COLUMN` for internal tables until each `ALTER TABLE` job completes so sequential alters do not conflict.
