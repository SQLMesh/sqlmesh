# Azure SQL

[Azure SQL](https://azure.microsoft.com/en-us/products/azure-sql) is "a family of managed, secure, and intelligent products that use the SQL Server database engine in the Azure cloud."

## Local/Built-in Scheduler
**Engine Adapter Type**: `azuresql`

### Installation
#### User / Password Authentication:
```
pip install "sqlmesh[azuresql]"
```
#### Microsoft Entra ID / Azure Active Directory Authentication:
```
pip install "sqlmesh[azuresql-odbc]"
```
Set `driver: "pyodbc"` in your connection options.


#### Python Driver (Official Microsoft driver for Azure SQL):
See [`mssql-python`](https://pypi.org/project/mssql-python/) for more information.

```
pip install "sqlmesh[azuresql-mssql-python]"
```

Set `driver: "mssql-python"` in your connection options. This driver supports
[Entra ID auth](https://github.com/microsoft/mssql-python/wiki/Microsoft-Entra-ID-support),
for detailed connection options see [this link](https://github.com/microsoft/mssql-python/wiki/Connection-to-SQL-Database).  

!!! note
    The `mssql-python` driver [requires](https://pypi.org/project/mssql-python/) `python >= 3.10`.


### Connection options

| Option            | Description                                                                                                                                                                                                                                                                                                                                                            |     Type     | Required |
| ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :----------: | :------: |
| `type`            | Engine type name - must be `azuresql`                                                                                                                                                                                                                                                                                                                                  |    string    |    Y     |
| `host`            | The hostname of the Azure SQL server                                                                                                                                                                                                                                                                                                                                   |    string    |    Y     |
| `user`            | The username / client ID to use for authentication with the Azure SQL server                                                                                                                                                                                                                                                                                           |    string    |    N     |
| `password`        | The password / client secret to use for authentication with the Azure SQL server                                                                                                                                                                                                                                                                                       |    string    |    N     |
| `port`            | The port number of the Azure SQL server                                                                                                                                                                                                                                                                                                                                |     int      |    N     |
| `database`        | The target database                                                                                                                                                                                                                                                                                                                                                    |    string    |    N     |
| `charset`         | The character set used for the connection                                                                                                                                                                                                                                                                                                                              |    string    |    N     |
| `timeout`         | The query timeout in seconds. Default: no timeout                                                                                                                                                                                                                                                                                                                      |     int      |    N     |
| `login_timeout`   | The timeout for connection and login in seconds. Default: 60                                                                                                                                                                                                                                                                                                           |     int      |    N     |
| `login_attempts`  | The number of reconnection attempts before failing. Default: 1 <br><br>*This option only applies to the `mssql-python` driver.                                                                                                                                                                                                                                         |     int      |    N     |
| `appname`         | The application name to use for the connection                                                                                                                                                                                                                                                                                                                         |    string    |    N     |
| `conn_properties` | The list of connection properties                                                                                                                                                                                                                                                                                                                                      | list[string] |    N     |
| `tds_version`     | The TDS protocol version to use (e.g., *7.4*). <br><br>*This option only applies to the `pymssql` driver.                                                                                                                                                                                                                                                              |    string    |    N     |
| `autocommit`      | Is autocommit mode enabled. Default: false                                                                                                                                                                                                                                                                                                                             |     bool     |    N     |
| `driver`          | The driver to use for the connection. Default: pymssql                                                                                                                                                                                                                                                                                                                 |    string    |    N     |
| `driver_name`     | The driver name to use for the connection (e.g., *ODBC Driver 18 for SQL Server*).                                                                                                                                                                                                                                                                                     |    string    |    N     |
| `encrypt`         | Whether to encrypt the connection. Default: true <br><br>*This option only applies to the `pyodbc` and `mssql-python` drivers.                                                                                                                                                                                                                                         |     bool     |    N     |
| `trust_server_certificate` | Whether to trust the server certificate without validating it, for example a self-signed certificate. Default: false <br><br>*This option only applies to the `pyodbc` and `mssql-python` drivers.                                                                                                                                                                     |     bool     |    N     |
| `odbc_properties` | The dict of ODBC connection properties (e.g., *authentication: ActiveDirectoryServicePrincipal*). See more [here](https://learn.microsoft.com/en-us/sql/connect/odbc/dsn-connection-string-attribute?view=sql-server-ver16).<br><br>*For the `mssql-python` driver, please see [this link](https://github.com/microsoft/mssql-python/wiki/Connection-to-SQL-Database). |     dict     |    N     |

With the default `autocommit: false`, SQLMesh commits statements together, and if a full refresh of an existing table fails before the transaction commits, SQLMesh rolls it back and keeps the previous data. With `autocommit: true`, each statement commits on its own and SQLMesh does not use transactions, so a failed refresh can leave the table empty or partially refreshed.

The `pre_ping` option only takes effect with `autocommit: false`, because the ping runs inside transactions.
