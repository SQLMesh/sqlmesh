# Fabric

!!! info
    The Fabric engine adapter is a community contribution. Due to this, only limited community support is available.

## Local/Built-in Scheduler
**Engine Adapter Type**: `fabric`

NOTE: Fabric Warehouse is not recommended to be used for the SQLMesh [state connection](../../reference/configuration.md#connections).

### Installation
#### Microsoft Entra ID / Azure Active Directory Authentication:
```
pip install "sqlmesh[fabric]"
```

#### Python Driver (Official Microsoft driver for Fabric SQL databases):
See [`mssql-python`](https://pypi.org/project/mssql-python/) for more information.

```
pip install "sqlmesh[fabric-mssql-python]"
```

Set `driver: "mssql-python"` in your connection options. This driver supports
[Entra ID auth](https://github.com/microsoft/mssql-python/wiki/Microsoft-Entra-ID-support),
for detailed connection options see [this link](https://github.com/microsoft/mssql-python/wiki/Connection-to-SQL-Database). 


!!! note
    The `mssql-python` driver [requires](https://pypi.org/project/mssql-python/) `python >= 3.10`.

### Connection options

| Option            | Description                                                                                                                                                                                                                                                                                                                                                            |     Type     | Required |
| ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :----------: | :------: |
| `type`            | Engine type name - must be `fabric`                                                                                                                                                                                                                                                                                                                                    |    string    |    Y     |
| `host`            | The hostname of the Fabric Warehouse server                                                                                                                                                                                                                                                                                                                            |    string    |    Y     |
| `user`            | The client id to use for authentication with the Fabric Warehouse server                                                                                                                                                                                                                                                                                               |    string    |    N     |
| `password`        | The client secret to use for authentication with the Fabric Warehouse server                                                                                                                                                                                                                                                                                           |    string    |    N     |
| `port`            | The port number of the Fabric Warehouse server                                                                                                                                                                                                                                                                                                                         |     int      |    N     |
| `database`        | The target database                                                                                                                                                                                                                                                                                                                                                    |    string    |    N     |
| `charset`         | The character set used for the connection                                                                                                                                                                                                                                                                                                                              |    string    |    N     |
| `timeout`         | The query timeout in seconds. Default: no timeout                                                                                                                                                                                                                                                                                                                      |     int      |    N     |
| `login_timeout`   | The timeout for connection and login in seconds. Default: 60                                                                                                                                                                                                                                                                                                           |     int      |    N     |
| `login_attempts`  | The number of reconnection attempts before failing. Default: 1 <br><br>*This option only applies to the `mssql-python` driver.                                                                                                                                                                                                                                         |     int      |    N     |
| `appname`         | The application name to use for the connection                                                                                                                                                                                                                                                                                                                         |    string    |    N     |
| `conn_properties` | The list of connection properties                                                                                                                                                                                                                                                                                                                                      | list[string] |    N     |
| `autocommit`      | Defaults to `true`, which commits each statement independently. Set to `false` to commit statements together in a [transaction](#transactions).                                                                                                                                                                                                                        |     bool     |    N     |
| `driver`          | The driver to use for the connection. Default: pyodbc                                                                                                                                                                                                                                                                                                                  |    string    |    N     |
| `driver_name`     | The driver name to use for the connection. E.g., *ODBC Driver 18 for SQL Server*                                                                                                                                                                                                                                                                                       |    string    |    N     |
| `encrypt`         | Whether to encrypt the connection. Default: true <br><br>*This option only applies to the `pyodbc` and `mssql-python` drivers.                                                                                                                                                                                                                                         |     bool     |    N     |
| `trust_server_certificate` | Whether to trust the server certificate without validating it, for example a self-signed certificate. Default: false <br><br>*This option only applies to the `pyodbc` and `mssql-python` drivers.                                                                                                                                                                     |     bool     |    N     |
| `tenant_id`       | The Azure / Entra tenant UUID                                                                                                                                                                                                                                                                                                                                          |    string    |    Y     |
| `workspace_id`    | The Fabric workspace UUID. The preferred way to retrieve it is by running `notebookutils.runtime.context.get("currentWorkspaceId")` in a python notebook.                                                                                                                                                                                                              |    string    |    Y     |
| `odbc_properties` | The dict of ODBC connection properties (e.g., *authentication: ActiveDirectoryServicePrincipal*). See more [here](https://learn.microsoft.com/en-us/sql/connect/odbc/dsn-connection-string-attribute?view=sql-server-ver16).<br><br>*For the `mssql-python` driver, please see [this link](https://github.com/microsoft/mssql-python/wiki/Connection-to-SQL-Database). |     dict     |    N     |

### Transactions

Set `autocommit: false` in the Fabric connection to let SQLMesh commit statements together. If a full refresh of an existing table fails before the transaction commits, SQLMesh rolls back the refresh and leaves the previous data in place. With the default `autocommit: true`, each statement commits independently, so a failed refresh can leave the table empty or partially refreshed.

With `autocommit: false`, switching to a warehouse that requires reconnecting during an open transaction raises an error rather than committing pending work.

The `pre_ping` option only takes effect with `autocommit: false`, because the ping runs inside transactions.
