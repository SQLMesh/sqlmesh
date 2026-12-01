# Postgres

## Local/Built-in Scheduler
**Engine Adapter Type**: `postgres`

### Installation
```
pip install "sqlmesh[postgres]"
```

### Connection options

| Option             | Description                                                                     | Type   | Required |
|--------------------|---------------------------------------------------------------------------------|:------:|:--------:|
| `type`             | Engine type name - must be `postgres`                                           | string | Y        |
| `host`             | The hostname of the Postgres server                                             | string | Y        |
| `user`             | The username to use for authentication with the Postgres server                 | string | Y        |
| `password`         | The password to use for authentication with the Postgres server                 | string | Y        |
| `port`             | The port number of the Postgres server                                          | int    | Y        |
| `database`         | The name of the database instance to connect to                                 | string | Y        |
| `keepalives_idle`  | The number of seconds between each keepalive packet sent to the server.         | int    | N        |
| `connect_timeout`  | The number of seconds to wait for the connection to the server. (Default: `10`) | int    | N        |
| `role`             | The role to use for authentication with the Postgres server                     | string | N        |
| `sslmode`          | The security of the connection to the Postgres server                           | string | N        |
| `application_name` | The name of the application to use for the connection                           | string | N        |

### DataFrame loading

SQLMesh uses `COPY ... FROM STDIN (FORMAT csv)` with `psycopg2` to bulk-load pandas DataFrames from Python models and seeds. It copies data into an ordinary `__temp_...` staging table in the target schema, then casts the values to the target column types. The connection needs `CREATE` on that schema.

The staging table is visible beyond the connection that created it once its creation commits. Roles that receive `SELECT` through applicable default privileges may be able to read the staged rows while the table exists. SQLMesh attempts to drop the table after use. A connection loss or process crash may leave it behind for operators to remove.

No configuration is required and there is no option to disable this behavior. SQLMesh automatically falls back to `INSERT ... VALUES` when:

- A column has a type or values that cannot be loaded with `COPY` identically. Supported columns are integers (up to 64 bits signed, up to 32 bits unsigned), `float64`, booleans, timestamps (with or without time zone), and strings. Other types, such as `float32`, 64-bit unsigned integers, `Decimal`, dates, bytes, dicts, lists, and categoricals, trigger the fallback.
- A column's staging type is incompatible with the target column's cast (for example, a non-text DataFrame column targeting `JSON` or `JSONB`, or an integer or numeric column targeting `BOOLEAN`, `BIT`, or `OID`/`REG*`).
- The DataFrame has a single column and one of its values is `\.`.
- The driver does not support `copy_expert` (for example, a driver other than `psycopg2`).

The RisingWave engine always uses `INSERT ... VALUES`.
