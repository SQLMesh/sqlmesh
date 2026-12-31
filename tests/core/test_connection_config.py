import base64
import logging
import re
import typing as t
from unittest.mock import MagicMock, call, patch

import pytest
from _pytest.fixtures import FixtureRequest
from sqlglot import exp

from sqlmesh.core.config.connection import (
    INIT_DISPLAY_INFO_TO_TYPE,
    SUPPORTS_MSSQL_PYTHON_DRIVER,
    AthenaConnectionConfig,
    BigQueryConnectionConfig,
    ClickhouseConnectionConfig,
    ConnectionConfig,
    DatabricksConnectionConfig,
    DorisConnectionConfig,
    DuckDBAttachOptions,
    DuckDBConnectionConfig,
    FabricConnectionConfig,
    GCPPostgresConnectionConfig,
    MotherDuckConnectionConfig,
    MSSQLConnectionConfig,
    MySQLConnectionConfig,
    PostgresConnectionConfig,
    SnowflakeConnectionConfig,
    StarRocksConnectionConfig,
    TrinoAuthenticationMethod,
    _connection_config_validator,
    _get_engine_import_validator,
)
from sqlmesh.utils.errors import ConfigError
from sqlmesh.utils.pydantic import PydanticModel


@pytest.fixture
def make_config() -> t.Callable:
    def _make_function(**kwargs) -> ConnectionConfig:
        return _connection_config_validator(  # type: ignore
            None,  # type: ignore
            kwargs,
        )

    return _make_function


@pytest.fixture
def snowflake_key_no_passphrase_path() -> str:
    # openssl genrsa 2048 | openssl pkcs8 -topk8 -inform PEM -out rsa_key.p8
    return "tests/fixtures/snowflake/rsa_key_no_pass.p8"


@pytest.fixture
def snowflake_key_no_passphrase_pem(snowflake_key_no_passphrase_path) -> str:
    with open(snowflake_key_no_passphrase_path, "r", encoding="utf-8") as key:
        return key.read()


@pytest.fixture
def snowflake_key_no_passphrase_b64(snowflake_key_no_passphrase_pem) -> str:
    return "\n".join(snowflake_key_no_passphrase_pem.split("\n")[1:-2])


@pytest.fixture
def snowflake_key_no_passphrase_bytes(snowflake_key_no_passphrase_b64) -> bytes:
    return base64.b64decode(snowflake_key_no_passphrase_b64)


@pytest.fixture
def snowflake_key_passphrase_path() -> str:
    return "tests/fixtures/snowflake/rsa_key_pass.p8"


@pytest.fixture
def snowflake_key_passphrase_pem(snowflake_key_passphrase_path) -> str:
    with open(snowflake_key_passphrase_path, "r", encoding="utf-8") as key:
        return key.read()


@pytest.fixture
def snowflake_key_passphrase_b64() -> str:
    return "MIIEvAIBADANBgkqhkiG9w0BAQEFAASCBKYwggSiAgEAAoIBAQCIxN7HxKFBa9e4CXdm6/2iDBgKt0QWFqKXnRH1oY3m3LgLHuhgZWb6itQGpEoRSoW3xizw9GeLdM8Jwq9OvZAPLxipC/MWrK3/ksnulBVyntPumeSKvumpUcbpVocyTGyvtiw+pwHNOySZDfgCHY0qcp3FiIk5iKN1qbOxEEeeKjwzCmv5Yd4A32TiNjmMkFso3EGxdR7CRhzNJFE+iJZ5R5drF0CHVB9hZEomf73gdWgAbhDr2KzJvsDvEUwcIZSHj+XKAtOtGSXiqwVp9reX5wBlrgQlvPrm8gPi9fkm+lJahTpprrYLvQlj+ccmgXE43ANY3WKagsJUNxi9EFuvAgMBAAECggEACEBoeIECgaHyB+Z6T7lZOheks7DO6M5AzQjq9njiyNT0PaeFuZsklWUe2a+70ENAwg+w0nDMdnt7qkkWrpd9Q41B3aEc73dHoC3JBR3mFV5Dxxd91GkkS9TlPVq9GWnG/OruzHDjCPDSinFvTyFdTPxRTIOqU9BMnGK6tqoWyBIJrG62EMXiBFxuFW8GPqsDHyTaVtO7bX47UoRbVhgh442PdV3GyKyKZDYoiPujnkVxE780zq8H2YL1xGfacDnTwoqpQfaA45fAaZc9guPI4C/8SWGfM+SBeA66ZqOUxgl62GYsybpYSTZAZeFRYZO+AlPgmhK2iNCvWFQgI6zRkQKBgQDBaAx5VlActbc6BrTLQuPhs4j3WvbayjCAdTyBeEJAboEr6Az2X/bcmI3krYin/XlIZkNMkktktS/M0Vxj6zwK7zQ7bULitIXQ3JrFDNt3pYdKY4eFSd7ALxc6DB7P1VetqlotOSUX4lZYEcsQ0eQsuj+ELtKPAS+LoNQVYnATxQKBgQC1CFhMiSzEYrHqQE5NrStjLRJzJcz6eCvUfkFMUFg06cp/hc8aePx2qTTgBlskRAh3k+7oObVCWQF3+h8ptRZ8O+AlVilKT/BvORrMVUDRGxtwg4QUD8/lvKIK4jyW5DNa4x7uou6/eBiBqRaLq7AR/UJP52ZWBmfKxUphPxzE4wKBgGrXe+ybze3ORMX9ZmrTLOhGMefTjIMZJuoP2bj8Ij1NznXe3ypLoSgD7n7hjpie4h0owQzP1G5x2VIgZhWcobK4qfYaSdTLPRFAjQ9GJwdVngNuMDNlt3Qbj401nN/bT3BUpzRMWT10f5ZvXeqQyKgcy3HOG+t8EDPmSML3ekqxAoGARyJ4T9q3FJQThRCvtCYPnnDfhw+bc/A0iNLzpaEMh/4169YQgz53NclXVZAp0B5LlXEzt1y1tNR0l0hZZnIZ28dLVGB+6QxwVcQCm7gEOCaGqbeD9r4f2w48PjqXxFL3Owdz6CFt3x65wnlGuqtEDE2P+QXcWIE715memIfMLjECgYB4SA/YOopbGeYPzU9jj0RpykyRjGMNdUyHypjDswwvZc7MMB3dYjynwoTSuGBTVm7R3NWS/Uj54MdZhGvfyb+xmEHaorPJv9YT5/b48mr3rhzPkFoJdy85epVzLvuZzSTPg92tDIcdF/Uabc7eLEbB3H5mVYqk6qRecL4h1fNIqg=="


@pytest.fixture
def snowflake_key_passphrase_bytes(snowflake_key_passphrase_b64) -> bytes:
    return base64.b64decode(snowflake_key_passphrase_b64)


@pytest.fixture
def snowflake_oauth_access_token() -> str:
    return "eyJhbGciOiJSUzI1NiIsImtpZCI6ImFmZmM2MjkwN2E0NDYxODJhZGMxZmE0ZTgxZmRiYTYzMTBkY2U2M2YifQ.eyJhenAiOiIyNzIxOTYwNjkxNzMtZm81ZWI0MXQzbmR1cTZ1ZXRkc2pkdWdzZXV0ZnBtc3QuYXBwcy5nb29nbGV1c2VyY29udGVudC5jb20iLCJhdWQiOiIyNzIxOTYwNjkxNzMtZm81ZWI0MXQzbmR1cTZ1ZXRkc2pkdWdzZXV0ZnBtc3QuYXBwcy5nb29nbGV1c2VyY29udGVudC5jb20iLCJzdWIiOiIxMTc4NDc5MTI4NzU5MTM5MDU0OTMiLCJlbWFpbCI6ImFhcm9uLnBhcmVja2lAZ21haWwuY29tIiwiZW1haWxfdmVyaWZpZWQiOnRydWUsImF0X2hhc2giOiJpRVljNDBUR0luUkhoVEJidWRncEpRIiwiZXhwIjoxNTI0NTk5MDU2LCJpc3MiOiJodHRwczovL2FjY291bnRzLmdvb2dsZS5jb20iLCJpYXQiOjE1MjQ1OTU0NTZ9.ho2czp_1JWsglJ9jN8gCgWfxDi2gY4X5-QcT56RUGkgh5BJaaWdlrRhhN_eNuJyN3HRPhvVA_KJVy1tMltTVd2OQ6VkxgBNfBsThG_zLPZriw7a1lANblarwxLZID4fXDYG-O8U-gw4xb-NIsOzx6xsxRBdfKKniavuEg56Sd3eKYyqrMA0DWnIagqLiKE6kpZkaGImIpLcIxJPF0-yeJTMt_p1NoJF7uguHHLYr6752hqppnBpMjFL2YMDVeg3jl1y5DeSKNPh6cZ8H2p4Xb2UIrJguGbQHVIJvtm_AspRjrmaTUQKrzXDRCfDROSUU-h7XKIWRrEd2-W9UkV5oCg"


def test_snowflake(make_config, snowflake_key_passphrase_bytes, snowflake_oauth_access_token):
    # Authenticator and user/password is fine
    config = make_config(
        type="snowflake",
        account="test",
        user="test",
        password="test",
        authenticator="externalbrowser",
    )
    assert isinstance(config, SnowflakeConnectionConfig)
    # Auth with no user/password is fine
    config = make_config(type="snowflake", account="test", authenticator="externalbrowser")
    assert isinstance(config, SnowflakeConnectionConfig)
    # No auth and no user raises
    with pytest.raises(
        ConfigError, match="User and password must be provided if using default authentication"
    ):
        make_config(type="snowflake", account="test", password="test")
    # No auth and no password raises
    with pytest.raises(
        ConfigError, match="User and password must be provided if using default authentication"
    ):
        make_config(type="snowflake", account="test", user="test")
    # No auth and no user/password raises
    with pytest.raises(
        ConfigError, match="User and password must be provided if using default authentication"
    ):
        make_config(type="snowflake", account="test")
    # Private key and username with no authenticator is fine
    config = make_config(
        type="snowflake", account="test", private_key=snowflake_key_passphrase_bytes, user="test"
    )
    assert isinstance(config, SnowflakeConnectionConfig)
    # Private key with jwt auth is fine
    config = make_config(
        type="snowflake",
        account="test",
        private_key=snowflake_key_passphrase_bytes,
        authenticator="snowflake_jwt",
        user="test",
    )
    assert isinstance(config, SnowflakeConnectionConfig)
    # Private key without username raises
    with pytest.raises(
        ConfigError, match=r"User must be provided when using SNOWFLAKE_JWT authentication"
    ):
        make_config(
            type="snowflake",
            account="test",
            private_key=snowflake_key_passphrase_bytes,
            authenticator="snowflake_jwt",
        )
    # Private key with password raises
    with pytest.raises(
        ConfigError, match=r"Password cannot be provided when using SNOWFLAKE_JWT authentication"
    ):
        make_config(
            type="snowflake",
            account="test",
            private_key=snowflake_key_passphrase_bytes,
            user="test",
            password="test",
        )
    # Private key with different authenticator raise
    with pytest.raises(
        ConfigError,
        match=r"Private key or private key path can only be provided when using SNOWFLAKE_JWT authentication",
    ):
        make_config(
            type="snowflake",
            account="test",
            private_key=snowflake_key_passphrase_bytes,
            user="test",
            authenticator="externalbrowser",
        )
    # Private key and private key both combined raises
    with pytest.raises(
        ConfigError, match=r"Cannot specify both `private_key` and `private_key_path`"
    ):
        make_config(
            type="snowflake",
            account="test",
            private_key=snowflake_key_passphrase_bytes,
            private_key_path="test",
            user="test",
            authenticator="snowflake_jwt",
        )
    config = make_config(
        type="snowflake",
        account="test",
        user="test",
        password="test",
        authenticator="externalbrowser",
        database="test_catalog",
    )
    assert isinstance(config, SnowflakeConnectionConfig)
    assert config.get_catalog() == "test_catalog"
    with pytest.raises(ConfigError, match=r"Token must be provided if using oauth authentication"):
        make_config(
            type="snowflake",
            account="test",
            user="test",
            authenticator="oauth",
        )

    # Can pass in session parameters
    config = make_config(
        type="snowflake",
        account="test",
        user="test",
        password="test",
        authenticator="externalbrowser",
        session_parameters={"query_tag": "test", "timezone": "UTC"},
    )
    assert isinstance(config, SnowflakeConnectionConfig)


@pytest.mark.parametrize(
    "key_path_fixture, key_pem_fixture, key_b64_fixture, key_bytes_fixture, key_passphrase",
    [
        (
            "snowflake_key_no_passphrase_path",
            "snowflake_key_no_passphrase_pem",
            "snowflake_key_no_passphrase_b64",
            "snowflake_key_no_passphrase_bytes",
            None,
        ),
        (
            "snowflake_key_passphrase_path",
            "snowflake_key_passphrase_pem",
            "snowflake_key_passphrase_b64",
            "snowflake_key_passphrase_bytes",
            "insecure",
        ),
    ],
)
def test_snowflake_private_key_pass(
    make_config,
    key_path_fixture,
    key_pem_fixture,
    key_b64_fixture,
    key_bytes_fixture,
    key_passphrase,
    request: FixtureRequest,
):
    key_path = request.getfixturevalue(key_path_fixture)
    key_pem = request.getfixturevalue(key_pem_fixture)
    key_b64 = request.getfixturevalue(key_b64_fixture)
    key_bytes = request.getfixturevalue(key_bytes_fixture)
    common_kwargs = dict(
        type="snowflake",
        account="test",
        user="test",
        authenticator="snowflake_jwt",
        database="test_catalog",
    )

    config = make_config(
        private_key_path=key_path,
        private_key_passphrase=key_passphrase,
        **common_kwargs,
    )
    assert config.private_key == key_bytes

    config = make_config(
        private_key=key_pem,
        private_key_passphrase=key_passphrase,
        **common_kwargs,
    )
    assert config.private_key == key_bytes

    config = make_config(
        private_key=key_b64,
        **common_kwargs,
    )
    assert config.private_key == key_bytes

    config = make_config(
        private_key=key_bytes,
        **common_kwargs,
    )
    assert config.private_key == key_bytes


def test_validator():
    assert _connection_config_validator(None, None) is None

    snowflake_config = SnowflakeConnectionConfig(account="test", authenticator="externalbrowser")
    assert _connection_config_validator(None, snowflake_config) == snowflake_config

    assert (
        _connection_config_validator(
            None, dict(type="snowflake", account="test", authenticator="externalbrowser")
        )
        == snowflake_config
    )

    with pytest.raises(ConfigError, match="Missing connection type."):
        _connection_config_validator(None, dict(account="test", authenticator="externalbrowser"))

    with pytest.raises(ConfigError, match="Unknown connection type 'invalid'."):
        _connection_config_validator(
            None, dict(type="invalid", account="test", authenticator="externalbrowser")
        )


def test_trino(make_config):
    required_kwargs = dict(
        type="trino",
        user="user",
        host="host",
        catalog="catalog",
    )
    # Validate default behavior
    config = make_config(**required_kwargs)
    assert config.method == TrinoAuthenticationMethod.NO_AUTH
    assert config.user == "user"
    assert config.host == "host"
    assert config.catalog == "catalog"
    assert config.http_scheme == "https"
    assert config.port == 443
    assert config.get_catalog() == "catalog"
    assert config.is_recommended_for_state_sync is False

    # Validate Basic Auth
    config = make_config(method="basic", password="password", **required_kwargs)
    assert config.method == TrinoAuthenticationMethod.BASIC
    assert config.user == "user"
    assert config.password == "password"
    assert config.host == "host"
    assert config.catalog == "catalog"

    with pytest.raises(
        ConfigError, match="Username and Password must be provided if using basic authentication"
    ):
        make_config(method="basic", **required_kwargs)

    # Validate LDAP
    config = make_config(method="ldap", password="password", **required_kwargs)
    assert config.method == TrinoAuthenticationMethod.LDAP

    with pytest.raises(
        ConfigError, match="Username and Password must be provided if using ldap authentication"
    ):
        make_config(method="ldap", **required_kwargs)

    # Validate Kerberos
    config = make_config(
        method="kerberos",
        keytab="path/to/keytab.keytab",
        krb5_config="krb5.conf",
        principal="user@company.com",
        **required_kwargs,
    )
    assert config.method == TrinoAuthenticationMethod.KERBEROS

    with pytest.raises(
        ConfigError,
        match="Kerberos requires the following fields: principal, keytab, and krb5_config",
    ):
        make_config(method="kerberos", **required_kwargs)

    # Validate JWT
    config = make_config(method="jwt", jwt_token="blah", **required_kwargs)
    assert config.method == TrinoAuthenticationMethod.JWT

    with pytest.raises(ConfigError, match="JWT requires `jwt_token` to be set"):
        make_config(method="jwt", **required_kwargs)

    # Validate Certificate
    config = make_config(
        method="certificate",
        cert="blah",
        client_certificate="/tmp/client.crt",
        client_private_key="/tmp/client.key",
        **required_kwargs,
    )

    assert config.method == TrinoAuthenticationMethod.CERTIFICATE

    with pytest.raises(
        ConfigError,
        match="Certificate requires the following fields: cert, client_certificate, and client_private_key",
    ):
        make_config(method="certificate", **required_kwargs)

    # Validate OAuth
    config = make_config(method="oauth", **required_kwargs)
    assert config.method == TrinoAuthenticationMethod.OAUTH

    # Validate Port Behavior
    config = make_config(http_scheme="http", **required_kwargs)
    assert config.port == 80
    config = make_config(http_scheme="https", **required_kwargs)
    assert config.port == 443

    # Validate http is only for basic and no auth
    config = make_config(method="basic", password="password", http_scheme="http", **required_kwargs)
    assert config.method == TrinoAuthenticationMethod.BASIC
    assert config.http_scheme == "http"

    with pytest.raises(
        ConfigError, match="HTTP scheme can only be used with no-auth or basic method"
    ):
        make_config(method="ldap", http_scheme="http", **required_kwargs)


def test_trino_schema_location_mapping(make_config):
    required_kwargs = dict(
        type="trino",
        user="user",
        host="host",
        catalog="catalog",
    )

    with pytest.raises(
        ConfigError, match=r".*needs to include the '@\{schema_name\}' placeholder.*"
    ):
        make_config(**required_kwargs, schema_location_mapping={".*": "s3://foo"})

    config = make_config(
        **required_kwargs,
        schema_location_mapping={
            "^utils$": "s3://utils-bucket/@{schema_name}",
            "^staging.*$": "s3://bucket/@{schema_name}_dev",
            "^sqlmesh.*$": "s3://sqlmesh-internal/dev/@{schema_name}",
        },
    )

    assert config.schema_location_mapping is not None
    assert len(config.schema_location_mapping) == 3

    assert all((isinstance(k, re.Pattern) for k in config.schema_location_mapping))
    assert all((isinstance(v, str) for v in config.schema_location_mapping.values()))


def test_trino_catalog_type_override(make_config):
    required_kwargs = dict(
        type="trino",
        user="user",
        host="host",
        catalog="catalog",
    )

    config = make_config(
        **required_kwargs,
        catalog_type_overrides={"my_catalog": "iceberg"},
    )

    assert config.catalog_type_overrides is not None
    assert len(config.catalog_type_overrides) == 1

    assert config.catalog_type_overrides == {"my_catalog": "iceberg"}


def test_trino_timestamp_mapping(make_config):
    required_kwargs = dict(
        type="trino",
        user="user",
        host="host",
        catalog="catalog",
    )

    # Test config without timestamp_mapping
    config = make_config(**required_kwargs)
    assert config.timestamp_mapping is None

    # Test config with timestamp_mapping
    config = make_config(
        **required_kwargs,
        timestamp_mapping={
            "TIMESTAMP": "TIMESTAMP(6)",
            "TIMESTAMP(3)": "TIMESTAMP WITH TIME ZONE",
        },
    )

    assert config.timestamp_mapping is not None
    assert config.timestamp_mapping[exp.DataType.build("TIMESTAMP")] == exp.DataType.build(
        "TIMESTAMP(6)"
    )

    # Test with invalid source type
    with pytest.raises(ConfigError) as exc_info:
        make_config(
            **required_kwargs,
            timestamp_mapping={
                "INVALID_TYPE": "TIMESTAMP",
            },
        )
    assert "Invalid SQL type string" in str(exc_info.value)
    assert "INVALID_TYPE" in str(exc_info.value)

    # Test with invalid target type (not a valid SQL type)
    with pytest.raises(ConfigError) as exc_info:
        make_config(
            **required_kwargs,
            timestamp_mapping={
                "TIMESTAMP": "INVALID_TARGET_TYPE",
            },
        )
    assert "Invalid SQL type string" in str(exc_info.value)
    assert "INVALID_TARGET_TYPE" in str(exc_info.value)

    # Test with empty mapping
    config = make_config(
        **required_kwargs,
        timestamp_mapping={},
    )
    assert config.timestamp_mapping is not None
    assert config.timestamp_mapping == {}


def test_duckdb(make_config):
    config = make_config(
        type="duckdb",
        database="test",
        connector_config={"foo": "bar"},
        secrets=[
            {
                "type": "s3",
                "region": "aws_region",
                "key_id": "aws_access_key",
                "secret": "aws_secret",
            }
        ],
        filesystems=[
            {
                "protocol": "abfs",
                "storage_options": {
                    "account_name": "onelake",
                    "account_host": "onelake.blob.fabric.microsoft.com",
                    "anon": False,
                },
            }
        ],
    )
    assert config.connector_config
    assert config.secrets
    assert config.filesystems
    assert isinstance(config, DuckDBConnectionConfig)
    assert not config.is_recommended_for_state_sync


@patch("duckdb.connect")
def test_duckdb_multiple_secrets(mock_connect, make_config):
    """Test that multiple secrets are correctly converted to CREATE SECRET SQL statements."""
    mock_cursor = MagicMock()
    mock_connection = MagicMock()
    mock_connection.cursor.return_value = mock_cursor
    mock_connection.execute = mock_cursor.execute
    mock_connect.return_value = mock_connection

    # Create config with 2 secrets
    config = make_config(
        type="duckdb",
        secrets=[
            {
                "type": "s3",
                "region": "us-east-1",
                "key_id": "my_aws_key",
                "secret": "my_aws_secret",
            },
            {
                "type": "azure",
                "account_name": "myaccount",
                "account_key": "myaccountkey",
            },
        ],
    )

    assert isinstance(config, DuckDBConnectionConfig)
    assert len(config.secrets) == 2

    # Create cursor which triggers _cursor_init
    cursor = config.create_engine_adapter().cursor

    execute_calls = [call[0][0] for call in mock_cursor.execute.call_args_list]
    create_secret_calls = [
        call for call in execute_calls if call.startswith("CREATE OR REPLACE SECRET")
    ]

    # Should have exactly 2 CREATE SECRET calls
    assert len(create_secret_calls) == 2

    # Verify the SQL for the first secret (S3)
    assert (
        create_secret_calls[0]
        == "CREATE OR REPLACE SECRET  (type 's3', region 'us-east-1', key_id 'my_aws_key', secret 'my_aws_secret');"
    )

    # Verify the SQL for the second secret (Azure)
    assert (
        create_secret_calls[1]
        == "CREATE OR REPLACE SECRET  (type 'azure', account_name 'myaccount', account_key 'myaccountkey');"
    )


@patch("duckdb.connect")
def test_duckdb_named_secrets(mock_connect, make_config):
    """Test that named secrets are correctly converted to CREATE SECRET SQL statements."""
    mock_cursor = MagicMock()
    mock_connection = MagicMock()
    mock_connection.cursor.return_value = mock_cursor
    mock_connection.execute = mock_cursor.execute
    mock_connect.return_value = mock_connection

    # Create config with named secrets using dictionary format
    config = make_config(
        type="duckdb",
        secrets={
            "my_s3_secret": {
                "type": "s3",
                "region": "us-east-1",
                "key_id": "my_aws_key",
                "secret": "my_aws_secret",
            },
            "my_azure_secret": {
                "type": "azure",
                "account_name": "myaccount",
                "account_key": "myaccountkey",
            },
        },
    )

    assert isinstance(config, DuckDBConnectionConfig)
    assert len(config.secrets) == 2

    # Create cursor which triggers _cursor_init
    cursor = config.create_engine_adapter().cursor

    execute_calls = [call[0][0] for call in mock_cursor.execute.call_args_list]
    create_secret_calls = [
        call for call in execute_calls if call.startswith("CREATE OR REPLACE SECRET")
    ]

    # Should have exactly 2 CREATE SECRET calls
    assert len(create_secret_calls) == 2

    # Verify the SQL for the first secret (S3) includes the secret name
    assert (
        create_secret_calls[0]
        == "CREATE OR REPLACE SECRET my_s3_secret (type 's3', region 'us-east-1', key_id 'my_aws_key', secret 'my_aws_secret');"
    )

    # Verify the SQL for the second secret (Azure) includes the secret name
    assert (
        create_secret_calls[1]
        == "CREATE OR REPLACE SECRET my_azure_secret (type 'azure', account_name 'myaccount', account_key 'myaccountkey');"
    )


@pytest.mark.parametrize(
    "kwargs1, kwargs2, shared_adapter",
    [
        (
            {
                "database": "test.duckdb",
            },
            {
                "database": "test.duckdb",
            },
            True,
        ),
        (
            {},
            {},
            False,
        ),
        (
            {
                "database": "test1.duckdb",
            },
            {
                "database": "test2.duckdb",
            },
            False,
        ),
        (
            {
                "database": ":memory:",
            },
            {
                "database": ":memory:",
            },
            False,
        ),
        (
            {
                "database": ":memory:",
            },
            {
                "database": "test.duckdb",
            },
            False,
        ),
        (
            {
                "catalogs": {
                    "test": "test.duckdb",
                }
            },
            {
                "catalogs": {
                    "test": "test.duckdb",
                }
            },
            True,
        ),
        (
            {
                "catalogs": {
                    "test": ":memory:",
                }
            },
            {
                "catalogs": {
                    "test": ":memory:",
                }
            },
            False,
        ),
        (
            {
                "catalogs": {
                    "test1": ":memory:",
                    "test2": "test2.duckdb",
                }
            },
            {
                "catalogs": {
                    "test1": ":memory:",
                    "test2": "test2.duckdb",
                }
            },
            True,
        ),
        (
            {
                "catalogs": {
                    "test1": ":memory:",
                    "test2": "test2.duckdb",
                }
            },
            {
                "catalogs": {
                    "test1": "test2.duckdb",
                    "test2": ":memory:",
                }
            },
            True,
        ),
        (
            {
                "catalogs": {
                    "test1": "test1.duckdb",
                    "test2": "test2.duckdb",
                    "test3": "test3.duckdb",
                }
            },
            {
                "catalogs": {
                    "test1": "test1_miss.duckdb",
                    "test2": "test2_miss.duckdb",
                    "test3": "test3.duckdb",
                }
            },
            True,
        ),
    ],
)
def test_duckdb_shared(make_config, caplog, kwargs1, kwargs2, shared_adapter):
    config1 = make_config(
        type="duckdb",
        **kwargs1,
    )
    config2 = make_config(
        type="duckdb",
        **kwargs2,
    )
    assert isinstance(config1, DuckDBConnectionConfig)
    assert isinstance(config2, DuckDBConnectionConfig)
    adapter1 = config1.create_engine_adapter()
    adapter2 = config2.create_engine_adapter()
    if shared_adapter:
        assert id(adapter1) == id(adapter2)
        assert "Creating new DuckDB adapter" in caplog.messages[0]
        assert "Using existing DuckDB adapter" in caplog.messages[1]
    else:
        assert id(adapter1) != id(adapter2)
        assert "Creating new DuckDB adapter" in caplog.messages[0]
        assert "Creating new DuckDB adapter" in caplog.messages[1]


def test_duckdb_attach_catalog(make_config):
    config = make_config(
        type="duckdb",
        catalogs={
            "test1": "test1.duckdb",
            "test2": DuckDBAttachOptions(
                type="duckdb",
                path="test2.duckdb",
            ),
        },
    )
    assert isinstance(config, DuckDBConnectionConfig)
    assert config.get_catalog() == "test1"

    assert config.catalogs.get("test2").read_only is False
    assert config.catalogs.get("test2").path == "test2.duckdb"
    assert not config.is_recommended_for_state_sync


def test_duckdb_attach_catalog_path_with_apostrophe(make_config, tmp_path):
    path = tmp_path / "Pat's.duckdb"
    config = make_config(type="duckdb", catalogs={"test catalog": str(path)})
    adapter = config.create_engine_adapter()
    try:
        assert adapter.fetchone("SELECT current_database()") == ("test catalog",)
    finally:
        adapter.close()

    assert path.is_file()


def test_duckdb_attach_ducklake_catalog(make_config):
    config = make_config(
        type="duckdb",
        catalogs={
            "ducklake": DuckDBAttachOptions(
                type="ducklake",
                path="catalog.ducklake",
                data_path="/tmp/ducklake_data",
                override_data_path=False,
                encrypted=True,
                data_inlining_row_limit=10,
            ),
        },
    )
    assert isinstance(config, DuckDBConnectionConfig)
    ducklake_catalog = config.catalogs.get("ducklake")
    assert ducklake_catalog is not None
    assert ducklake_catalog.type == "ducklake"
    assert ducklake_catalog.path == "catalog.ducklake"
    assert ducklake_catalog.data_path == "/tmp/ducklake_data"
    assert ducklake_catalog.encrypted is True
    assert ducklake_catalog.data_inlining_row_limit == 10
    # Check that the generated SQL includes DATA_PATH
    generated_sql = ducklake_catalog.to_sql("ducklake")
    assert "DATA_PATH '/tmp/ducklake_data'" in generated_sql
    assert "ENCRYPTED" in generated_sql
    assert "DATA_INLINING_ROW_LIMIT 10" in generated_sql
    # Check that the ducklake: prefix is automatically added
    assert "ATTACH IF NOT EXISTS 'ducklake:catalog.ducklake'" in generated_sql

    # Test that a path with existing ducklake: prefix is preserved
    config_with_prefix = make_config(
        type="duckdb",
        catalogs={
            "ducklake": DuckDBAttachOptions(
                type="ducklake",
                path="ducklake:catalog.ducklake",
                data_path="/tmp/ducklake_data",
            ),
        },
    )
    ducklake_catalog_with_prefix = config_with_prefix.catalogs.get("ducklake")
    generated_sql_with_prefix = ducklake_catalog_with_prefix.to_sql("ducklake")
    assert "ATTACH IF NOT EXISTS 'ducklake:catalog.ducklake'" in generated_sql_with_prefix
    # Ensure we don't have double prefixes
    assert "'ducklake:catalog.ducklake" in generated_sql_with_prefix


def test_duckdb_attach_options():
    options = DuckDBAttachOptions(
        type="postgres", path="dbname=postgres user=postgres host=127.0.0.1", read_only=True
    )

    assert (
        options.to_sql(alias="db")
        == "ATTACH IF NOT EXISTS 'dbname=postgres user=postgres host=127.0.0.1' AS db (TYPE POSTGRES, READ_ONLY)"
    )

    options = DuckDBAttachOptions(type="duckdb", path="test.db", read_only=False)

    assert options.to_sql(alias="db") == "ATTACH IF NOT EXISTS 'test.db' AS db"


def test_ducklake_attach_add_ducklake_prefix():
    # Test that ducklake: prefix is automatically added when missing
    options = DuckDBAttachOptions(type="ducklake", path="catalog.ducklake")
    assert (
        options.to_sql(alias="my_ducklake")
        == "ATTACH IF NOT EXISTS 'ducklake:catalog.ducklake' AS my_ducklake"
    )

    # Test that ducklake: prefix is preserved when already present
    options = DuckDBAttachOptions(type="ducklake", path="ducklake:catalog.ducklake")
    assert (
        options.to_sql(alias="my_ducklake")
        == "ATTACH IF NOT EXISTS 'ducklake:catalog.ducklake' AS my_ducklake"
    )


def test_ducklake_metadata_schema():
    # Test that metadata_schema parameter is included when specified
    options = DuckDBAttachOptions(
        type="ducklake", path="catalog.ducklake", metadata_schema="custom_schema"
    )
    assert (
        options.to_sql(alias="my_ducklake")
        == "ATTACH IF NOT EXISTS 'ducklake:catalog.ducklake' AS my_ducklake (METADATA_SCHEMA 'custom_schema')"
    )

    # Test that metadata_schema is not included when not specified (default behavior)
    options = DuckDBAttachOptions(type="ducklake", path="catalog.ducklake")
    assert (
        options.to_sql(alias="my_ducklake")
        == "ATTACH IF NOT EXISTS 'ducklake:catalog.ducklake' AS my_ducklake"
    )

    # Test metadata_schema with other ducklake options
    options = DuckDBAttachOptions(
        type="ducklake",
        path="catalog.ducklake",
        data_path="/path/to/data",
        encrypted=True,
        metadata_schema="workspace_schema",
    )
    assert (
        options.to_sql(alias="my_ducklake")
        == "ATTACH IF NOT EXISTS 'ducklake:catalog.ducklake' AS my_ducklake (DATA_PATH '/path/to/data', ENCRYPTED, METADATA_SCHEMA 'workspace_schema')"
    )


def test_duckdb_config_json_strings(make_config):
    config = make_config(
        type="duckdb",
        extensions='["foo","bar"]',
        catalogs="""{
            "test1": "test1.duckdb",
            "test2": {
                "type": "duckdb",
                "path": "test2.duckdb"
            }
        }""",
    )
    assert isinstance(config, DuckDBConnectionConfig)

    assert config.extensions == ["foo", "bar"]

    assert config.get_catalog() == "test1"
    assert config.catalogs.get("test1") == "test1.duckdb"
    assert config.catalogs.get("test2").path == "test2.duckdb"


def test_motherduck_attach_catalog(make_config):
    config = make_config(
        type="motherduck",
        catalogs={
            "test1": "md:test1",
            "test2": DuckDBAttachOptions(
                type="motherduck",
                path="md:test2",
            ),
        },
    )
    assert isinstance(config, MotherDuckConnectionConfig)
    assert config.get_catalog() == "test1"

    assert config.catalogs.get("test2").read_only is False
    assert config.catalogs.get("test2").path == "md:test2"
    assert not config.is_recommended_for_state_sync


def test_motherduck_attach_options():
    options = DuckDBAttachOptions(
        type="postgres", path="dbname=postgres user=postgres host=127.0.0.1", read_only=True
    )

    assert (
        options.to_sql(alias="db")
        == "ATTACH IF NOT EXISTS 'dbname=postgres user=postgres host=127.0.0.1' AS db (TYPE POSTGRES, READ_ONLY)"
    )

    options = DuckDBAttachOptions(type="motherduck", path="md:test.db", read_only=False)

    # Here the alias should be ignored compared to duckdb
    assert options.to_sql(alias="db") == "ATTACH IF NOT EXISTS 'md:test.db'"


def test_duckdb_multithreaded_connection_factory(make_config):
    from threading import Thread

    from sqlmesh.core.engine_adapter import DuckDBEngineAdapter
    from sqlmesh.utils.connection_pool import ThreadLocalSharedConnectionPool

    config = make_config(type="duckdb")

    # defaults to 1, no issue
    assert config.concurrent_tasks == 1

    # check that the connection factory always returns the same connection in multithreaded mode
    # this sounds counter-intuitive but that's what DuckDB recommends here: https://duckdb.org/docs/guides/python/multiple_threads.html
    config = make_config(type="duckdb", concurrent_tasks=8)
    adapter = config.create_engine_adapter()
    assert isinstance(adapter, DuckDBEngineAdapter)
    assert isinstance(adapter._connection_pool, ThreadLocalSharedConnectionPool)

    threads = []
    connection_objects = []

    def _thread_connection():
        connection_objects.append(adapter.connection)

    for _ in range(8):
        threads.append(Thread(target=_thread_connection))

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join()

    assert len(connection_objects) == 8
    assert len(set(connection_objects)) == 1  # they should all be the same object

    # test that recycling the pool means we dont end up with unusable connections (eg check we havent cached a closed connection)
    assert adapter.fetchone("select 1") == (1,)
    adapter.recycle()
    assert adapter.fetchone("select 1") == (1,)


def test_motherduck_token_mask(make_config):
    config_1 = make_config(
        type="motherduck",
        token="short",
        database="whodunnit",
    )
    config_2 = make_config(
        type="motherduck",
        token="longtoken123456789",
        database="whodunnit",
    )
    config_3 = make_config(
        type="motherduck",
        token="secret1235",
        catalogs={
            "test1": DuckDBAttachOptions(
                type="motherduck",
                path="md:whodunnit",
            ),
        },
    )

    assert isinstance(config_1, MotherDuckConnectionConfig)
    assert isinstance(config_2, MotherDuckConnectionConfig)
    assert isinstance(config_3, MotherDuckConnectionConfig)

    # motherduck format
    assert config_1._mask_sensitive_data(config_1.database) == "whodunnit"
    assert (
        config_1._mask_sensitive_data(f"md:{config_1.database}?motherduck_token={config_1.token}")
        == "md:whodunnit?motherduck_token=********"
    )
    assert (
        config_1._mask_sensitive_data(
            f"md:{config_1.database}?attach_mode=single&motherduck_token={config_1.token}"
        )
        == "md:whodunnit?attach_mode=single&motherduck_token=********"
    )
    assert (
        config_2._mask_sensitive_data(f"md:{config_2.database}?motherduck_token={config_2.token}")
        == "md:whodunnit?motherduck_token=********"
    )
    assert (
        config_3._mask_sensitive_data(f"md:?motherduck_token={config_3.token}")
        == "md:?motherduck_token=********"
    )
    assert (
        config_1._mask_sensitive_data("?motherduck_token=secret1235")
        == "?motherduck_token=********"
    )
    assert (
        config_1._mask_sensitive_data("md:whodunnit?motherduck_token=short")
        == "md:whodunnit?motherduck_token=********"
    )
    assert (
        config_1._mask_sensitive_data("md:whodunnit?motherduck_token=longtoken123456789")
        == "md:whodunnit?motherduck_token=********"
    )
    assert (
        config_1._mask_sensitive_data("md:whodunnit?motherduck_token=")
        == "md:whodunnit?motherduck_token="
    )
    assert config_1._mask_sensitive_data(":memory:") == ":memory:"

    # postgres format
    assert (
        config_1._mask_sensitive_data(
            "postgres:dbname=mydb user=myuser password=secret123 host=localhost"
        )
        == "postgres:dbname=mydb user=myuser password=******** host=localhost"
    )

    assert (
        config_1._mask_sensitive_data(
            "dbname=postgres user=postgres password=pg_secret host=127.0.0.1"
        )
        == "dbname=postgres user=postgres password=******** host=127.0.0.1"
    )
    assert (
        config_1._mask_sensitive_data(
            "postgres:dbname=testdb password=verylongpassword123 user=admin"
        )
        == "postgres:dbname=testdb password=******** user=admin"
    )
    assert config_1._mask_sensitive_data("postgres:password=short") == "postgres:password=********"
    assert (
        config_1._mask_sensitive_data("postgres:host=localhost password=p@ssw0rd! dbname=db")
        == "postgres:host=localhost password=******** dbname=db"
    )

    assert (
        config_1._mask_sensitive_data("postgres:dbname=mydb user=myuser host=localhost")
        == "postgres:dbname=mydb user=myuser host=localhost"
    )

    assert (
        config_1._mask_sensitive_data("md:db?motherduck_token=token123 postgres:password=secret")
        == "md:db?motherduck_token=******** postgres:password=********"
    )

    # MySQL format
    assert (
        config_1._mask_sensitive_data("host=localhost user=root password=mysql123 database=mydb")
        == "host=localhost user=root password=******** database=mydb"
    )


def test_bigquery(make_config):
    config = make_config(
        type="bigquery",
        project="project",
        execution_project="execution_project",
        quota_project="quota_project",
        check_import=False,
    )

    assert isinstance(config, BigQueryConnectionConfig)
    assert config.project == "project"
    assert config.execution_project == "execution_project"
    assert config.quota_project == "quota_project"
    assert config.get_catalog() == "project"
    assert config.is_recommended_for_state_sync is False

    # Test reservation
    config_with_reservation = make_config(
        type="bigquery",
        project="project",
        reservation="projects/my-project/locations/us-central1/reservations/my-reservation",
        check_import=False,
    )
    assert isinstance(config_with_reservation, BigQueryConnectionConfig)
    assert (
        config_with_reservation.reservation
        == "projects/my-project/locations/us-central1/reservations/my-reservation"
    )

    # Test that reservation is included in _extra_engine_config
    extra_config = config_with_reservation._extra_engine_config
    assert "reservation" in extra_config
    assert (
        extra_config["reservation"]
        == "projects/my-project/locations/us-central1/reservations/my-reservation"
    )

    with pytest.raises(ConfigError, match="you must also specify the `project` field"):
        make_config(type="bigquery", execution_project="execution_project", check_import=False)

    with pytest.raises(ConfigError, match="you must also specify the `project` field"):
        make_config(type="bigquery", quota_project="quota_project", check_import=False)


def test_bigquery_config_json_string(make_config):
    config = make_config(
        type="bigquery",
        project="project",
        # these can be present as strings if they came from env vars
        scopes='["a","b","c"]',
        keyfile_json='{"foo":"bar"}',
    )

    assert isinstance(config, BigQueryConnectionConfig)

    assert config.scopes == ("a", "b", "c")
    assert config.keyfile_json == {"foo": "bar"}


def test_postgres(make_config):
    config = make_config(
        type="postgres",
        host="host",
        user="user",
        password="password",
        port=5432,
        database="database",
    )
    assert isinstance(config, PostgresConnectionConfig)
    assert config.is_recommended_for_state_sync is True
    assert config._static_connection_kwargs == {}


def test_postgres_role_is_set_per_transaction(make_config):
    import psycopg2.extensions
    from psycopg2.extensions import STATUS_BEGIN, STATUS_READY

    config = make_config(
        type="postgres",
        host="host",
        user="user",
        password="password",
        port=5432,
        database="database",
        role="test_role",
    )
    assert config._cursor_init is None
    assert issubclass(
        config._static_connection_kwargs["cursor_factory"],
        psycopg2.extensions.cursor,
    )

    class _FakeCursor:
        name = None

        def __init__(self, connection):
            self.connection = connection

        def execute(self, query, vars=None):
            if not self.connection.autocommit and self.connection.status == STATUS_READY:
                self.connection.status = STATUS_BEGIN
            self.connection.executed.append((query, self.connection.autocommit))

        def close(self):
            pass

    class _FakeConnection:
        def __init__(self, cursor_factory=None, **_kwargs):
            self.cursor_factory = cursor_factory
            self.autocommit = False
            self.status = STATUS_READY
            self.executed = []

        def cursor(self):
            return self.cursor_factory(self)

        def commit(self):
            self.status = STATUS_READY

        def rollback(self):
            self.status = STATUS_READY

        def close(self):
            pass

    connections = []

    def fake_connect(**kwargs):
        connection = _FakeConnection(**kwargs)
        connections.append(connection)
        return connection

    with (
        patch("psycopg2.connect", side_effect=fake_connect),
        patch("psycopg2.extensions.cursor", _FakeCursor),
    ):
        adapter = config.create_engine_adapter()
        with adapter.transaction():
            assert len(connections) == 1
            assert connections[0].status == STATUS_READY
            assert connections[0].executed == [("SELECT 1", True)]
            adapter.execute("SELECT 'first'")
            adapter.execute("SELECT 'second'")

        with adapter.transaction():
            assert connections[0].status == STATUS_READY
            adapter.execute("SELECT 'third'")

    assert len(connections) == 1
    assert connections[0].executed == [
        ("SELECT 1", True),
        ("SET ROLE test_role", False),
        ("SELECT 'first'", False),
        ("SELECT 'second'", False),
        ("SELECT 1", True),
        ("SET ROLE test_role", False),
        ("SELECT 'third'", False),
    ]


def test_gcp_postgres(make_config):
    config = make_config(
        type="gcp_postgres",
        instance_connection_string="something",
        user="user",
        password="password",
        db="database",
        check_import=False,
    )
    assert isinstance(config, GCPPostgresConnectionConfig)
    assert config.is_recommended_for_state_sync is True
    assert config.ip_type == "public"
    config = make_config(
        type="gcp_postgres",
        instance_connection_string="something",
        user="user",
        password="password",
        db="database",
        ip_type="private",
        check_import=False,
    )
    assert config.ip_type == "private"


def test_mysql(make_config):
    config = make_config(
        type="mysql",
        host="host",
        user="user",
        password="password",
        check_import=False,
    )
    assert isinstance(config, MySQLConnectionConfig)
    assert config.is_recommended_for_state_sync is True


def test_clickhouse(make_config):
    from sqlmesh import __version__

    config = make_config(
        type="clickhouse",
        host="localhost",
        username="default",
        password="default",
        cluster="default",
        use_compression=True,
        connection_settings={"this_setting": "1"},
        server_host_name="server_host_name",
        verify=True,
        ca_cert="ca_cert",
        client_cert="client_cert",
        client_cert_key="client_cert_key",
        https_proxy="https://proxy",
        connection_pool_options={"pool_option": "value"},
    )
    assert isinstance(config, ClickhouseConnectionConfig)
    assert config.cluster == "default"
    assert config.use_compression
    assert config._static_connection_kwargs["compress"]
    assert config._static_connection_kwargs["client_name"] == f"SQLMesh/{__version__}"
    assert config._static_connection_kwargs["this_setting"] == "1"
    assert config.is_recommended_for_state_sync is False
    assert config.is_forbidden_for_state_sync

    pool = config._connection_factory.keywords["pool_mgr"]
    assert pool.connection_pool_kw["server_hostname"] == "server_host_name"
    assert pool.connection_pool_kw["assert_hostname"] == "server_host_name"  # because verify=True
    assert pool.connection_pool_kw["ca_certs"] == "ca_cert"
    assert pool.connection_pool_kw["cert_file"] == "client_cert"
    assert pool.connection_pool_kw["key_file"] == "client_cert_key"
    assert pool.connection_pool_kw["pool_option"] == "value"

    config2 = make_config(
        type="clickhouse",
        host="localhost",
        username="default",
        password="default",
        compression_method="lz4",
    )

    assert config2.use_compression
    assert config2._static_connection_kwargs["compress"] == "lz4"

    config3 = make_config(
        type="clickhouse",
        host="localhost",
        username="default",
        password="default",
        use_compression=False,
        compression_method="lz4",
    )

    assert not config3.use_compression
    assert not config3._static_connection_kwargs["compress"]


def test_clickhouse_insert_quorum_user_setting(make_config):
    user_settings = {"insert_quorum": "0"}
    config = make_config(
        type="clickhouse",
        host="localhost",
        username="default",
        password="default",
        cluster="default",
        connection_settings=user_settings,
    )

    # A user-provided insert_quorum is respected in cluster mode
    assert config._static_connection_kwargs["insert_quorum"] == "0"
    # Building the connection kwargs does not write SQLMesh's settings back into the config
    assert config.connection_settings == {"insert_quorum": "0"}

    # Without a user value, cluster mode still defaults to "auto"
    config_default = make_config(
        type="clickhouse",
        host="localhost",
        username="default",
        password="default",
        cluster="default",
    )
    assert config_default._static_connection_kwargs["insert_quorum"] == "auto"


def test_athena(make_config):
    config = make_config(type="athena", work_group="primary")
    assert isinstance(config, AthenaConnectionConfig)


def test_athena_catalog(make_config):
    config = make_config(type="athena", work_group="primary", catalog_name="foo")
    assert isinstance(config, AthenaConnectionConfig)

    assert config.catalog_name == "foo"
    adapter = config.create_engine_adapter()
    assert adapter.default_catalog == "foo"

    config = make_config(type="athena", work_group="primary")
    assert isinstance(config, AthenaConnectionConfig)
    assert config.catalog_name is None
    adapter = config.create_engine_adapter()
    assert adapter.default_catalog == "awsdatacatalog"


def test_athena_s3_staging_dir_or_workgroup(make_config):
    with pytest.raises(
        ConfigError, match=r"At least one of work_group or s3_staging_dir must be set"
    ):
        config = make_config(type="athena")

    config = make_config(type="athena", s3_staging_dir="s3://foo")

    assert isinstance(config, AthenaConnectionConfig)
    assert config.work_group is None
    assert config.s3_staging_dir == "s3://foo/"  # validator appends trailing /

    config = make_config(type="athena", work_group="test")

    assert isinstance(config, AthenaConnectionConfig)
    assert config.work_group == "test"
    assert config.s3_staging_dir is None


def test_athena_s3_locations_valid(make_config):
    with pytest.raises(ConfigError, match=r".*must be a s3:// URI.*"):
        make_config(
            type="athena", work_group="primary", s3_warehouse_location="hdfs://legacy/location"
        )

    with pytest.raises(ConfigError, match=r".*must be a s3:// URI.*"):
        make_config(type="athena", s3_staging_dir="alskdjlskadgj")

    config = make_config(
        type="athena",
        s3_staging_dir="s3://bucket/query-results",
        s3_warehouse_location="s3://bucket/prod/warehouse/",
    )

    assert isinstance(config, AthenaConnectionConfig)
    assert config.s3_staging_dir == "s3://bucket/query-results/"
    assert config.s3_warehouse_location == "s3://bucket/prod/warehouse/"

    config = make_config(
        type="athena", work_group="primary", s3_staging_dir=None, s3_warehouse_location=None
    )

    assert isinstance(config, AthenaConnectionConfig)
    assert config.s3_staging_dir is None
    assert config.s3_warehouse_location is None


def test_databricks(make_config):
    # Personal Access Token
    oauth_pat_config = make_config(
        type="databricks",
        server_hostname="dbc-test.cloud.databricks.com",
        http_path="sql/test/foo",
        access_token="foo",
    )
    assert isinstance(oauth_pat_config, DatabricksConnectionConfig)
    assert oauth_pat_config.server_hostname == "dbc-test.cloud.databricks.com"
    assert oauth_pat_config.http_path == "sql/test/foo"
    assert oauth_pat_config.access_token == "foo"
    assert oauth_pat_config.auth_type is None
    assert oauth_pat_config.oauth_client_id is None
    assert oauth_pat_config.oauth_client_secret is None

    # OAuth (M2M)
    oauth_m2m_config = make_config(
        type="databricks",
        server_hostname="dbc-test.cloud.databricks.com",
        http_path="sql/test/foo",
        auth_type="databricks-oauth",
        oauth_client_id="client-id",
        oauth_client_secret="client-secret",
    )
    assert isinstance(oauth_m2m_config, DatabricksConnectionConfig)
    assert oauth_m2m_config.server_hostname == "dbc-test.cloud.databricks.com"
    assert oauth_pat_config.http_path == "sql/test/foo"
    assert oauth_m2m_config.access_token is None
    assert oauth_m2m_config.auth_type == "databricks-oauth"
    assert oauth_m2m_config.oauth_client_id == "client-id"
    assert oauth_m2m_config.oauth_client_secret == "client-secret"

    # OAuth (U2M)
    oauth_u2m_config = make_config(
        type="databricks",
        server_hostname="dbc-test.cloud.databricks.com",
        http_path="sql/test/foo",
        auth_type="databricks-oauth",
    )
    assert isinstance(oauth_u2m_config, DatabricksConnectionConfig)
    assert oauth_u2m_config.server_hostname == "dbc-test.cloud.databricks.com"
    assert oauth_pat_config.http_path == "sql/test/foo"
    assert oauth_u2m_config.access_token is None
    assert oauth_u2m_config.auth_type == "databricks-oauth"
    assert oauth_u2m_config.oauth_client_id is None
    assert oauth_u2m_config.oauth_client_secret is None

    # auth_type must match the AuthType enum if specified
    with pytest.raises(ConfigError, match=r".*nonexist does not match a valid option.*"):
        make_config(
            type="databricks", server_hostname="dbc-test.cloud.databricks.com", auth_type="nonexist"
        )

    # if client_secret is specified, client_id must also be specified
    with pytest.raises(ConfigError, match=r"`oauth_client_id` is required.*"):
        make_config(
            type="databricks",
            server_hostname="dbc-test.cloud.databricks.com",
            auth_type="databricks-oauth",
            oauth_client_secret="client-secret",
        )

    # http_path is still required when auth_type is specified
    with pytest.raises(ConfigError, match=r"`http_path` is still required.*"):
        make_config(
            type="databricks",
            server_hostname="dbc-test.cloud.databricks.com",
            auth_type="databricks-oauth",
        )


def test_databricks__u2m_oauth__connection_pool(make_config):
    """Databricks should use a connection per thread with U2M OAuth, sharing a single login.

    If each connection ran its own U2M OAuth flow then the browser flows would race on the
    CSRF state parameter and cause MismatchingStateError. Sharing a single connection avoids
    that but forces all queries to run sequentially. Instead, every connection is given the
    same credentials provider so the browser flow only runs once.

    See:
        https://github.com/tobymao/sqlmesh/issues/5646
        https://github.com/SQLMesh/sqlmesh/issues/5858
    """
    from sqlmesh.utils.connection_pool import ThreadLocalConnectionPool
    from sqlmesh.utils.databricks import SharedU2MCredentialsProvider

    config = make_config(
        type="databricks",
        server_hostname="dbc-test.cloud.databricks.com",
        http_path="sql/test/foo",
        auth_type="databricks-oauth",
        concurrent_tasks=4,
    )
    assert isinstance(config, DatabricksConnectionConfig)
    assert config.shared_connection is False

    adapter = config.create_engine_adapter()
    assert isinstance(adapter._connection_pool, ThreadLocalConnectionPool)

    connection_kwargs = config._connection_factory_with_kwargs.keywords
    assert connection_kwargs["auth_type"] == "databricks-oauth"
    credentials_provider = connection_kwargs["credentials_provider"]
    assert isinstance(credentials_provider, SharedU2MCredentialsProvider)

    # Separate engine adapters (and copies of the config) must reuse the same login
    other_config = make_config(
        type="databricks",
        server_hostname="dbc-test.cloud.databricks.com",
        http_path="sql/test/bar",
        auth_type="databricks-oauth",
    )
    assert (
        other_config._connection_factory_with_kwargs.keywords["credentials_provider"]
        is credentials_provider
    )


def test_databricks__u2m_oauth__incompatible_connector_shares_connection(make_config, caplog):
    """If a connector upgrade changes the internals the shared login builds on, U2M OAuth falls back to one shared
    connection and logs a warning rather than failing to connect."""
    from sqlmesh.utils import databricks
    from sqlmesh.utils.connection_pool import ThreadLocalSharedConnectionPool

    databricks.supports_shared_u2m_login.cache_clear()
    try:
        with (
            patch("databricks.sql.utils.build_client_context", lambda server_hostname: None),
            caplog.at_level(logging.WARNING, logger="sqlmesh.utils.databricks"),
        ):
            config = make_config(
                type="databricks",
                server_hostname="dbc-test.cloud.databricks.com",
                http_path="sql/test/foo",
                auth_type="databricks-oauth",
                concurrent_tasks=4,
            )
            assert isinstance(config, DatabricksConnectionConfig)
            assert config.shared_connection is True

            adapter = config.create_engine_adapter()
            assert isinstance(adapter._connection_pool, ThreadLocalSharedConnectionPool)

            connection_kwargs = config._connection_factory_with_kwargs.keywords
            assert connection_kwargs["auth_type"] == "databricks-oauth"
            assert "credentials_provider" not in connection_kwargs

        assert "not compatible with SQLMesh's shared U2M OAuth login" in caplog.text
    finally:
        databricks.supports_shared_u2m_login.cache_clear()


@pytest.mark.parametrize(
    "auth_kwargs",
    [
        {"auth_type": "databricks-oauth"},
        {"access_token": "foo"},
    ],
)
def test_databricks__force_shared_connection(make_config, auth_kwargs):
    """`force_shared_connection` runs every query over one connection, for connector backends that can't share a
    U2M OAuth login (the kernel backend runs its own browser flow for each connection)."""
    from sqlmesh.utils.connection_pool import ThreadLocalSharedConnectionPool

    config = make_config(
        type="databricks",
        server_hostname="dbc-test.cloud.databricks.com",
        http_path="sql/test/foo",
        concurrent_tasks=4,
        force_shared_connection=True,
        **auth_kwargs,
    )
    assert isinstance(config, DatabricksConnectionConfig)
    assert config.shared_connection is True

    adapter = config.create_engine_adapter()
    assert isinstance(adapter._connection_pool, ThreadLocalSharedConnectionPool)
    assert "credentials_provider" not in config._connection_factory_with_kwargs.keywords


@patch.object(DatabricksConnectionConfig, "_connection_factory_with_kwargs")
def test_databricks__m2m_oauth__connection_pool(mock_connection_factory_with_kwargs, make_config):
    from sqlmesh.utils.connection_pool import ThreadLocalConnectionPool

    config = make_config(
        type="databricks",
        server_hostname="dbc-test.cloud.databricks.com",
        http_path="sql/test/foo",
        auth_type="databricks-oauth",
        oauth_client_id="oauth_client_id",
        oauth_client_secret="oauth_client_secret",
        concurrent_tasks=4,
    )
    assert isinstance(config, DatabricksConnectionConfig)
    assert config.shared_connection is False

    adapter = config.create_engine_adapter()
    assert isinstance(adapter._connection_pool, ThreadLocalConnectionPool)


def test_databricks__access_token__connection_pool(make_config):
    from sqlmesh.utils.connection_pool import ThreadLocalConnectionPool

    config = make_config(
        type="databricks",
        server_hostname="dbc-test.cloud.databricks.com",
        http_path="sql/test/foo",
        access_token="any-token",
        concurrent_tasks=4,
    )
    assert isinstance(config, DatabricksConnectionConfig)
    assert config.shared_connection is False

    adapter = config.create_engine_adapter()
    assert isinstance(adapter._connection_pool, ThreadLocalConnectionPool)


def test_engine_import_validator():
    with pytest.raises(
        ConfigError,
        match=re.escape(
            "Failed to import the 'bigquery' engine library. This may be due to a missing "
            "or incompatible installation. Please ensure the required dependency is installed by "
            'running: `pip install "sqlmesh[bigquery]"`. For more details, check the logs '
            "in the 'logs/' folder, or rerun the command with the '--debug' flag."
        ),
    ):

        class TestConfigA(PydanticModel):
            _engine_import_validator = _get_engine_import_validator("missing", "bigquery")

        TestConfigA()

    with pytest.raises(
        ConfigError,
        match=re.escape(
            "Failed to import the 'bigquery' engine library. This may be due to a missing "
            "or incompatible installation. Please ensure the required dependency is installed by "
            'running: `pip install "sqlmesh[bigquery_extra]"`. For more details, check the logs '
            "in the 'logs/' folder, or rerun the command with the '--debug' flag."
        ),
    ):

        class TestConfigB(PydanticModel):
            _engine_import_validator = _get_engine_import_validator(
                "missing", "bigquery", "bigquery_extra"
            )

        TestConfigB()

    class TestConfigC(PydanticModel):
        _engine_import_validator = _get_engine_import_validator("sqlmesh", "bigquery")

    TestConfigC()


def test_engine_display_order():
    """
    Each engine's ConnectionConfig contains a display_order integer class var that is used to order the
    interactive `sqlmesh init` engine choices.

    This test ensures that those integers begin with 1, are unique, and are sequential.
    """
    display_numbers = [
        info[0] for info in sorted(INIT_DISPLAY_INFO_TO_TYPE.values(), key=lambda x: x[0])
    ]
    assert display_numbers == list(range(1, len(display_numbers) + 1))


def test_mssql_engine_import_validator():
    """Test that MSSQL import validator respects driver configuration."""

    # Test PyODBC driver suggests mssql-odbc extra when import fails
    with pytest.raises(ConfigError, match=r"pip install \"sqlmesh\[mssql-odbc\]\""):
        with patch("importlib.import_module") as mock_import:
            mock_import.side_effect = ImportError("No module named 'pyodbc'")
            MSSQLConnectionConfig(host="localhost", driver="pyodbc")

    # Test MSSQL Python driver suggests mssql-python extra when import fails
    if SUPPORTS_MSSQL_PYTHON_DRIVER:
        with pytest.raises(ConfigError, match=r"pip install \"sqlmesh\[mssql-python\]\""):
            with patch("importlib.import_module") as mock_import:
                mock_import.side_effect = ImportError("No module named 'mssql_python'")
                MSSQLConnectionConfig(host="localhost", driver="mssql-python")

    # Test PyMSSQL driver suggests mssql extra when import fails
    with pytest.raises(ConfigError, match=r"pip install \"sqlmesh\[mssql\]\""):
        with patch("importlib.import_module") as mock_import:
            mock_import.side_effect = ImportError("No module named 'pymssql'")
            MSSQLConnectionConfig(host="localhost", driver="pymssql")

    # Test default driver (pymssql) suggests mssql extra when import fails
    with pytest.raises(ConfigError, match=r"pip install \"sqlmesh\[mssql\]\""):
        with patch("importlib.import_module") as mock_import:
            mock_import.side_effect = ImportError("No module named 'pymssql'")
            MSSQLConnectionConfig(host="localhost")  # No driver specified

    # Test successful import works without error
    with patch("importlib.import_module") as mock_import:
        mock_import.return_value = None
        config = MSSQLConnectionConfig(host="localhost", driver="pyodbc")
        assert config.driver == "pyodbc"


def test_mssql_connection_config_parameter_validation(make_config):
    """Test MSSQL connection config parameter validation."""
    # Test default driver is pymssql
    config = make_config(type="mssql", host="localhost", check_import=False)
    assert isinstance(config, MSSQLConnectionConfig)
    assert config.driver == "pymssql"

    # Test explicit pyodbc driver
    config = make_config(type="mssql", host="localhost", driver="pyodbc", check_import=False)
    assert isinstance(config, MSSQLConnectionConfig)
    assert config.driver == "pyodbc"

    # Test explicit mssql-python driver
    if SUPPORTS_MSSQL_PYTHON_DRIVER:
        config = make_config(
            type="mssql", host="localhost", driver="mssql-python", check_import=False
        )
        assert isinstance(config, MSSQLConnectionConfig)
        assert config.driver == "mssql-python"

    # Test explicit pymssql driver
    config = make_config(type="mssql", host="localhost", driver="pymssql", check_import=False)
    assert isinstance(config, MSSQLConnectionConfig)
    assert config.driver == "pymssql"

    # Test pyodbc specific parameters
    config = make_config(
        type="mssql",
        host="localhost",
        driver="pyodbc",
        driver_name="ODBC Driver 18 for SQL Server",
        trust_server_certificate=True,
        encrypt=False,
        odbc_properties={"Authentication": "ActiveDirectoryServicePrincipal"},
        check_import=False,
    )
    assert isinstance(config, MSSQLConnectionConfig)
    assert config.driver_name == "ODBC Driver 18 for SQL Server"
    assert config.trust_server_certificate is True
    assert config.encrypt is False
    assert config.odbc_properties == {"Authentication": "ActiveDirectoryServicePrincipal"}

    # Test mssql-python specific parameters
    if SUPPORTS_MSSQL_PYTHON_DRIVER:
        config = make_config(
            type="mssql",
            host="localhost",
            driver="mssql-python",
            trust_server_certificate=True,
            encrypt=False,
            odbc_properties={"Authentication": "ActiveDirectoryServicePrincipal"},
            check_import=False,
        )
        assert isinstance(config, MSSQLConnectionConfig)
        assert config.trust_server_certificate is True
        assert config.encrypt is False
        assert config.odbc_properties == {"Authentication": "ActiveDirectoryServicePrincipal"}

    # Test pymssql specific parameters
    config = make_config(
        type="mssql",
        host="localhost",
        driver="pymssql",
        tds_version="7.4",
        conn_properties=["SET ANSI_NULLS ON"],
        check_import=False,
    )
    assert isinstance(config, MSSQLConnectionConfig)
    assert config.tds_version == "7.4"
    assert config.conn_properties == ["SET ANSI_NULLS ON"]


def test_mssql_connection_kwargs_keys():
    """Test _connection_kwargs_keys returns correct keys for each driver variant."""
    # Test pymssql driver keys
    config = MSSQLConnectionConfig(host="localhost", driver="pymssql", check_import=False)
    pymssql_keys = config._connection_kwargs_keys
    expected_pymssql_keys = {
        "password",
        "user",
        "database",
        "host",
        "timeout",
        "login_timeout",
        "charset",
        "appname",
        "port",
        "tds_version",
        "conn_properties",
        "autocommit",
    }
    assert pymssql_keys == expected_pymssql_keys

    # Test pyodbc driver keys
    config = MSSQLConnectionConfig(host="localhost", driver="pyodbc", check_import=False)
    pyodbc_keys = config._connection_kwargs_keys
    expected_pyodbc_keys = {
        "password",
        "user",
        "database",
        "host",
        "timeout",
        "login_timeout",
        "charset",
        "appname",
        "port",
        "autocommit",
        "driver_name",
        "trust_server_certificate",
        "encrypt",
        "odbc_properties",
    }
    assert pyodbc_keys == expected_pyodbc_keys

    # Verify pyodbc keys don't include pymssql-specific parameters
    assert "tds_version" not in pyodbc_keys
    assert "conn_properties" not in pyodbc_keys

    # Test mssql-python driver keys
    if SUPPORTS_MSSQL_PYTHON_DRIVER:
        config = MSSQLConnectionConfig(host="localhost", driver="mssql-python", check_import=False)
        mssql_python_keys = config._connection_kwargs_keys
        expected_mssql_python_keys = {
            "password",
            "user",
            "database",
            "host",
            "timeout",
            "login_timeout",
            "login_attempts",
            "charset",
            "appname",
            "port",
            "autocommit",
            "trust_server_certificate",
            "encrypt",
            "odbc_properties",
        }
        assert mssql_python_keys == expected_mssql_python_keys

        # Verify mssql-python keys don't include pymssql-specific parameters
        assert "tds_version" not in mssql_python_keys
        assert "conn_properties" not in mssql_python_keys


def test_mssql_pyodbc_connection_string_generation():
    """Test pyodbc.connect gets invoked with the correct ODBC connection string."""
    with patch("pyodbc.connect") as mock_pyodbc_connect:
        # Mock the return value to have the methods we need
        mock_connection = mock_pyodbc_connect.return_value

        # Create a pyodbc config
        config = MSSQLConnectionConfig(
            host="testserver.database.windows.net",
            port=1433,
            database="testdb",
            user="testuser",
            password="testpass",
            driver="pyodbc",
            driver_name="ODBC Driver 18 for SQL Server",
            trust_server_certificate=True,
            encrypt=True,
            login_timeout=30,
            check_import=False,
        )

        # Get the connection factory with kwargs and call it
        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        # Verify pyodbc.connect was called with the correct connection string
        mock_pyodbc_connect.assert_called_once()
        call_args = mock_pyodbc_connect.call_args

        # Check the connection string (first argument)
        conn_str = call_args[0][0]
        expected_parts = [
            "DRIVER={ODBC Driver 18 for SQL Server}",
            "SERVER=testserver.database.windows.net,1433",
            "DATABASE=testdb",
            "Encrypt=YES",
            "TrustServerCertificate=YES",
            "Connection Timeout=30",
            "UID=testuser",
            "PWD=testpass",
        ]

        for part in expected_parts:
            assert part in conn_str

        # Check autocommit parameter
        assert call_args[1]["autocommit"] is False


def test_mssql_pyodbc_connection_string_with_odbc_properties():
    """Test pyodbc connection string includes custom ODBC properties."""
    with patch("pyodbc.connect") as mock_pyodbc_connect:
        # Create a pyodbc config with custom ODBC properties
        config = MSSQLConnectionConfig(
            host="testserver.database.windows.net",
            database="testdb",
            user="client-id",
            password="client-secret",
            driver="pyodbc",
            odbc_properties={
                "Authentication": "ActiveDirectoryServicePrincipal",
                "ClientCertificate": "/path/to/cert.pem",
                "TrustServerCertificate": "NO",  # This should be ignored since we set it explicitly
            },
            trust_server_certificate=True,  # This should take precedence
            check_import=False,
        )

        # Get the connection factory with kwargs and call it
        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        # Verify pyodbc.connect was called
        mock_pyodbc_connect.assert_called_once()
        conn_str = mock_pyodbc_connect.call_args[0][0]

        # Check that custom ODBC properties are included
        assert "Authentication=ActiveDirectoryServicePrincipal" in conn_str
        assert "ClientCertificate=/path/to/cert.pem" in conn_str

        # Verify that explicit trust_server_certificate takes precedence
        assert "TrustServerCertificate=YES" in conn_str

        # Should not have the conflicting property from odbc_properties
        assert conn_str.count("TrustServerCertificate") == 1


def test_mssql_pyodbc_connection_string_minimal():
    """Test pyodbc connection string with minimal configuration."""
    with patch("pyodbc.connect") as mock_pyodbc_connect:
        config = MSSQLConnectionConfig(
            host="localhost",
            driver="pyodbc",
            autocommit=True,
            check_import=False,
        )

        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        mock_pyodbc_connect.assert_called_once()
        conn_str = mock_pyodbc_connect.call_args[0][0]

        # Check basic required parts
        assert "DRIVER={ODBC Driver 18 for SQL Server}" in conn_str
        assert "SERVER=localhost,1433" in conn_str
        assert "Encrypt=YES" in conn_str  # Default encrypt=True
        assert "Connection Timeout=60" in conn_str  # Default timeout

        # Check autocommit parameter
        assert mock_pyodbc_connect.call_args[1]["autocommit"] is True


@pytest.mark.xfail(not SUPPORTS_MSSQL_PYTHON_DRIVER, reason="mssql-python driver not supported")
def test_mssql_mssql_python_connection_string_generation():
    """Test mssql_python.connect gets invoked with the correct ODBC connection string."""
    with patch("mssql_python.connect") as mock_mssql_python_connect:
        # Mock the return value to have the methods we need
        mock_connection = mock_mssql_python_connect.return_value

        # Create a mssql-python config
        config = MSSQLConnectionConfig(
            host="testserver.database.windows.net",
            port=1433,
            database="testdb",
            user="testuser",
            password="testpass",
            driver="mssql-python",
            trust_server_certificate=True,
            encrypt=True,
            login_timeout=30,
            check_import=False,
        )

        # Get the connection factory with kwargs and call it
        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        # Verify mssql_python.connect was called with the correct connection string
        mock_mssql_python_connect.assert_called_once()
        call_args = mock_mssql_python_connect.call_args

        # Check the connection string (first argument)
        conn_str = call_args[0][0]
        expected_parts = [
            "Server=testserver.database.windows.net,1433",
            "Database=testdb",
            "Encrypt=yes",
            "TrustServerCertificate=yes",
            "ConnectRetryCount=1",
            "ConnectRetryInterval=30",
            "UID=testuser",
            "PWD=testpass",
        ]

        for part in expected_parts:
            assert part in conn_str

        # Check autocommit parameter
        assert call_args[1]["autocommit"] is False


@pytest.mark.xfail(not SUPPORTS_MSSQL_PYTHON_DRIVER, reason="mssql-python driver not supported")
def test_mssql_mssql_python_connection_string_with_odbc_properties():
    """Test mssql-python connection string includes custom ODBC properties."""
    with patch("mssql_python.connect") as mock_mssql_python_connect:
        # Create a mssql-python config with custom ODBC properties
        config = MSSQLConnectionConfig(
            host="testserver.database.windows.net",
            database="testdb",
            user="client-id",
            password="client-secret",
            driver="mssql-python",
            odbc_properties={
                "Authentication": "ActiveDirectoryServicePrincipal",
                "ClientCertificate": "/path/to/cert.pem",
                # These should be ignored since we set them explicitly:
                "TrustServerCertificate": "NO",
                "ConnectRetryCount": 3,
                "ConnectRetryInterval": 15,
            },
            check_import=False,
            # These should take precedence:
            trust_server_certificate=True,
            login_timeout=10,
            login_attempts=2,
        )

        # Get the connection factory with kwargs and call it
        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        # Verify mssql_python.connect was called
        mock_mssql_python_connect.assert_called_once()
        conn_str = mock_mssql_python_connect.call_args[0][0]

        # Check that custom ODBC properties are included
        assert "Authentication=ActiveDirectoryServicePrincipal" in conn_str
        assert "ClientCertificate=/path/to/cert.pem" in conn_str

        # Verify that explicit kwargs take precedence over odbc_properties
        assert "TrustServerCertificate=yes" in conn_str
        assert "ConnectRetryCount=2" in conn_str
        assert "ConnectRetryInterval=10" in conn_str

        # Should not have conflicting properties from odbc_properties
        assert conn_str.count("TrustServerCertificate") == 1
        assert conn_str.count("ConnectRetryCount") == 1
        assert conn_str.count("ConnectRetryInterval") == 1


@pytest.mark.xfail(not SUPPORTS_MSSQL_PYTHON_DRIVER, reason="mssql-python driver not supported")
def test_mssql_mssql_python_connection_string_minimal():
    """Test mssql-python connection string with minimal configuration."""
    with patch("mssql_python.connect") as mock_mssql_python_connect:
        config = MSSQLConnectionConfig(
            host="localhost",
            driver="mssql-python",
            autocommit=True,
            check_import=False,
        )

        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        mock_mssql_python_connect.assert_called_once()
        conn_str = mock_mssql_python_connect.call_args[0][0]

        # Check basic required parts
        assert "Server=localhost,1433" in conn_str
        assert "Encrypt=yes" in conn_str  # Default encrypt=True
        assert "ConnectRetryCount=1" in conn_str  # Default timeout
        assert "ConnectRetryInterval=60" in conn_str  # Default timeout

        # Check autocommit parameter
        assert mock_mssql_python_connect.call_args[1]["autocommit"] is True


def test_mssql_pymssql_connection_factory():
    """Test pymssql connection factory returns correct function."""
    # Mock the import of pymssql at the module level
    import sys
    from unittest.mock import MagicMock

    # Create a mock pymssql module
    mock_pymssql = MagicMock()
    sys.modules["pymssql"] = mock_pymssql

    try:
        config = MSSQLConnectionConfig(
            host="localhost",
            driver="pymssql",
            check_import=False,
        )

        factory = config._connection_factory

        # Verify the factory returns pymssql.connect
        assert factory is mock_pymssql.connect
    finally:
        # Clean up the mock module
        if "pymssql" in sys.modules:
            del sys.modules["pymssql"]


def test_mssql_pyodbc_connection_datetimeoffset_handling():
    """Test that the MSSQL pyodbc connection properly handles DATETIMEOFFSET conversion."""
    import struct
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock, patch

    with patch("pyodbc.connect") as mock_pyodbc_connect:
        # Track calls to add_output_converter
        converter_calls = []

        def mock_add_output_converter(sql_type, converter_func):
            converter_calls.append((sql_type, converter_func))

        # Create a mock connection that will be returned by pyodbc.connect
        mock_connection = Mock()
        mock_connection.add_output_converter = mock_add_output_converter
        mock_pyodbc_connect.return_value = mock_connection

        config = MSSQLConnectionConfig(
            host="localhost",
            driver="pyodbc",  # DATETIMEOFFSET handling is pyodbc-specific
            check_import=False,
        )

        # Get the connection factory and call it
        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        # Verify that add_output_converter was called for SQL type -155 (DATETIMEOFFSET)
        assert len(converter_calls) == 1
        sql_type, converter_func = converter_calls[0]
        assert sql_type == -155

        # Test the converter function with actual DATETIMEOFFSET binary data
        # Create a test DATETIMEOFFSET value: 2023-12-25 15:30:45.123456789 +05:30
        year, month, day = 2023, 12, 25
        hour, minute, second = 15, 30, 45
        nanoseconds = 123456789
        tz_hour_offset, tz_minute_offset = 5, 30

        # Pack the binary data according to the DATETIMEOFFSET format
        binary_data = struct.pack(
            "<6hI2h",
            year,
            month,
            day,
            hour,
            minute,
            second,
            nanoseconds,
            tz_hour_offset,
            tz_minute_offset,
        )

        # Convert using the registered converter
        result = converter_func(binary_data)

        # Verify the result
        expected_dt = datetime(
            2023,
            12,
            25,
            15,
            30,
            45,
            123456,  # microseconds = nanoseconds // 1000
            timezone(timedelta(hours=5, minutes=30)),
        )
        assert result == expected_dt
        assert result.tzinfo == timezone(timedelta(hours=5, minutes=30))


def test_mssql_pyodbc_connection_negative_timezone_offset():
    """Test DATETIMEOFFSET handling with negative timezone offset at connection level."""
    import struct
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock, patch

    with patch("pyodbc.connect") as mock_pyodbc_connect:
        converter_calls = []

        def mock_add_output_converter(sql_type, converter_func):
            converter_calls.append((sql_type, converter_func))

        mock_connection = Mock()
        mock_connection.add_output_converter = mock_add_output_converter
        mock_pyodbc_connect.return_value = mock_connection

        config = MSSQLConnectionConfig(
            host="localhost",
            driver="pyodbc",  # DATETIMEOFFSET handling is pyodbc-specific
            check_import=False,
        )

        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        # Get the converter function
        _, converter_func = converter_calls[0]

        # Test with negative timezone offset: 2023-01-01 12:00:00.0 -08:00
        year, month, day = 2023, 1, 1
        hour, minute, second = 12, 0, 0
        nanoseconds = 0
        tz_hour_offset, tz_minute_offset = -8, 0

        binary_data = struct.pack(
            "<6hI2h",
            year,
            month,
            day,
            hour,
            minute,
            second,
            nanoseconds,
            tz_hour_offset,
            tz_minute_offset,
        )

        result = converter_func(binary_data)

        expected_dt = datetime(2023, 1, 1, 12, 0, 0, 0, timezone(timedelta(hours=-8, minutes=0)))
        assert result == expected_dt
        assert result.tzinfo == timezone(timedelta(hours=-8))


@pytest.mark.xfail(not SUPPORTS_MSSQL_PYTHON_DRIVER, reason="mssql-python driver not supported")
def test_mssql_mssql_python_connection_datetimeoffset_handling():
    """Test that the MSSQL mssql-python connection properly handles DATETIMEOFFSET conversion."""
    import struct
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock, patch

    with patch("mssql_python.connect") as mock_mssql_python_connect:
        # Track calls to add_output_converter
        converter_calls = []

        def mock_add_output_converter(sql_type, converter_func):
            converter_calls.append((sql_type, converter_func))

        # Create a mock connection that will be returned by mssql_python.connect
        mock_connection = Mock()
        mock_connection.add_output_converter = mock_add_output_converter
        mock_mssql_python_connect.return_value = mock_connection

        config = MSSQLConnectionConfig(
            host="localhost",
            driver="mssql-python",  # DATETIMEOFFSET handling is mssql-python-specific
            check_import=False,
        )

        # Get the connection factory and call it
        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        # Verify that add_output_converter was called for SQL type -155 (DATETIMEOFFSET)
        assert len(converter_calls) == 1
        sql_type, converter_func = converter_calls[0]
        assert sql_type == -155

        # Test the converter function with actual DATETIMEOFFSET binary data
        # Create a test DATETIMEOFFSET value: 2023-12-25 15:30:45.123456789 +05:30
        year, month, day = 2023, 12, 25
        hour, minute, second = 15, 30, 45
        nanoseconds = 123456789
        tz_hour_offset, tz_minute_offset = 5, 30

        # Pack the binary data according to the DATETIMEOFFSET format
        binary_data = struct.pack(
            "<6hI2h",
            year,
            month,
            day,
            hour,
            minute,
            second,
            nanoseconds,
            tz_hour_offset,
            tz_minute_offset,
        )

        # Convert using the registered converter
        result = converter_func(binary_data)

        # Verify the result
        expected_dt = datetime(
            2023,
            12,
            25,
            15,
            30,
            45,
            123456,  # microseconds = nanoseconds // 1000
            timezone(timedelta(hours=5, minutes=30)),
        )
        assert result == expected_dt
        assert result.tzinfo == timezone(timedelta(hours=5, minutes=30))


@pytest.mark.xfail(not SUPPORTS_MSSQL_PYTHON_DRIVER, reason="mssql-python driver not supported")
def test_mssql_mssql_python_connection_negative_timezone_offset():
    """Test DATETIMEOFFSET handling with negative timezone offset at connection level."""
    import struct
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock, patch

    with patch("mssql_python.connect") as mock_mssql_python_connect:
        converter_calls = []

        def mock_add_output_converter(sql_type, converter_func):
            converter_calls.append((sql_type, converter_func))

        mock_connection = Mock()
        mock_connection.add_output_converter = mock_add_output_converter
        mock_mssql_python_connect.return_value = mock_connection

        config = MSSQLConnectionConfig(
            host="localhost",
            driver="mssql-python",  # DATETIMEOFFSET handling is mssql-python-specific
            check_import=False,
        )

        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        # Get the converter function
        _, converter_func = converter_calls[0]

        # Test with negative timezone offset: 2023-01-01 12:00:00.0 -08:00
        year, month, day = 2023, 1, 1
        hour, minute, second = 12, 0, 0
        nanoseconds = 0
        tz_hour_offset, tz_minute_offset = -8, 0

        binary_data = struct.pack(
            "<6hI2h",
            year,
            month,
            day,
            hour,
            minute,
            second,
            nanoseconds,
            tz_hour_offset,
            tz_minute_offset,
        )

        result = converter_func(binary_data)

        expected_dt = datetime(2023, 1, 1, 12, 0, 0, 0, timezone(timedelta(hours=-8, minutes=0)))
        assert result == expected_dt
        assert result.tzinfo == timezone(timedelta(hours=-8))


def test_fabric_connection_config_defaults(make_config):
    """Test Fabric connection config defaults to pyodbc and autocommit=True."""
    config = make_config(
        type="fabric",
        host="localhost",
        workspace_id="test-workspace-id",
        tenant_id="test-tenant-id",
        check_import=False,
    )
    assert isinstance(config, FabricConnectionConfig)
    assert config.driver == "pyodbc"
    assert config.autocommit is True

    # Ensure it creates the FabricEngineAdapter
    from sqlmesh.core.engine_adapter.fabric import FabricEngineAdapter

    assert isinstance(config.create_engine_adapter(), FabricEngineAdapter)


def test_fabric_pyodbc_connection_config_parameter_validation(make_config):
    """Test Fabric pyodbc connection config parameter validation."""
    # Test that FabricConnectionConfig correctly handles pyodbc-specific parameters.
    config = make_config(
        type="fabric",
        host="localhost",
        driver_name="ODBC Driver 18 for SQL Server",
        trust_server_certificate=True,
        encrypt=False,
        odbc_properties={"Authentication": "ActiveDirectoryServicePrincipal"},
        workspace_id="test-workspace-id",
        tenant_id="test-tenant-id",
        check_import=False,
    )
    assert isinstance(config, FabricConnectionConfig)
    assert config.driver == "pyodbc"  # Driver is fixed to pyodbc
    assert config.driver_name == "ODBC Driver 18 for SQL Server"
    assert config.trust_server_certificate is True
    assert config.encrypt is False
    assert config.odbc_properties == {"Authentication": "ActiveDirectoryServicePrincipal"}

    # Test that specifying a different driver for Fabric raises an error
    with pytest.raises(ConfigError, match=r"Input should be 'pyodbc' or 'mssql-python'"):
        make_config(type="fabric", host="localhost", driver="pymssql", check_import=False)


@pytest.mark.xfail(not SUPPORTS_MSSQL_PYTHON_DRIVER, reason="mssql-python driver not supported")
def test_fabric_mssql_python_connection_config_parameter_validation(make_config):
    """Test Fabric mssql-python connection config parameter validation."""
    # Test that FabricConnectionConfig correctly handles mssql-python-specific parameters.
    config = make_config(
        type="fabric",
        host="localhost",
        driver="mssql-python",
        trust_server_certificate=True,
        encrypt=False,
        odbc_properties={"Authentication": "ActiveDirectoryServicePrincipal"},
        workspace_id="test-workspace-id",
        tenant_id="test-tenant-id",
        check_import=False,
    )
    assert isinstance(config, FabricConnectionConfig)
    assert config.driver == "mssql-python"  # Driver is fixed to mssql-python
    assert config.trust_server_certificate is True
    assert config.encrypt is False
    assert config.odbc_properties == {"Authentication": "ActiveDirectoryServicePrincipal"}

    # Test that specifying a different driver for Fabric raises an error
    with pytest.raises(ConfigError, match=r"Input should be 'pyodbc' or 'mssql-python'"):
        make_config(type="fabric", host="localhost", driver="pymssql", check_import=False)


def test_fabric_pyodbc_connection_string_generation():
    """Test that the Fabric pyodbc connection gets invoked with the correct ODBC connection string."""
    with patch("pyodbc.connect") as mock_pyodbc_connect:
        # Create a Fabric config
        config = FabricConnectionConfig(
            host="testserver.datawarehouse.fabric.microsoft.com",
            port=1433,
            database="testdb",
            user="testuser",
            password="testpass",
            driver_name="ODBC Driver 18 for SQL Server",
            trust_server_certificate=True,
            encrypt=True,
            login_timeout=30,
            workspace_id="test-workspace-id",
            tenant_id="test-tenant-id",
            check_import=False,
        )

        # Get the connection factory with kwargs and call it
        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        # Verify pyodbc.connect was called with the correct connection string
        mock_pyodbc_connect.assert_called_once()
        call_args = mock_pyodbc_connect.call_args

        # Check the connection string (first argument)
        conn_str = call_args[0][0]
        expected_parts = [
            "DRIVER={ODBC Driver 18 for SQL Server}",
            "SERVER=testserver.datawarehouse.fabric.microsoft.com,1433",
            "DATABASE=testdb",
            "Encrypt=YES",
            "TrustServerCertificate=YES",
            "Connection Timeout=30",
            "UID=testuser",
            "PWD=testpass",
        ]

        for part in expected_parts:
            assert part in conn_str

        # Check autocommit parameter, should default to True for Fabric
        assert call_args[1]["autocommit"] is True


@pytest.mark.xfail(not SUPPORTS_MSSQL_PYTHON_DRIVER, reason="mssql-python driver not supported")
def test_fabric_mssql_python_connection_string_generation():
    """Test that the Fabric mssql-python connection gets invoked with the correct connection string."""
    with patch("mssql_python.connect") as mock_mssql_python_connect:
        # Create a Fabric config
        config = FabricConnectionConfig(
            driver="mssql-python",
            host="testserver.datawarehouse.fabric.microsoft.com",
            port=1433,
            database="testdb",
            user="testuser",
            password="testpass",
            trust_server_certificate=True,
            encrypt=True,
            login_timeout=30,
            workspace_id="test-workspace-id",
            tenant_id="test-tenant-id",
            check_import=False,
        )

        # Get the connection factory with kwargs and call it
        factory_with_kwargs = config._connection_factory_with_kwargs
        connection = factory_with_kwargs()

        # Verify mssql_python.connect was called with the correct connection string
        mock_mssql_python_connect.assert_called_once()
        call_args = mock_mssql_python_connect.call_args

        # Check the connection string (first argument)
        conn_str = call_args[0][0]
        expected_parts = [
            "Server=testserver.datawarehouse.fabric.microsoft.com,1433",
            "Database=testdb",
            "Encrypt=yes",
            "TrustServerCertificate=yes",
            "ConnectRetryCount=1",
            "ConnectRetryInterval=30",
            "UID=testuser",
            "PWD=testpass",
        ]

        for part in expected_parts:
            assert part in conn_str

        # Check autocommit parameter, should default to True for Fabric
        assert call_args[1]["autocommit"] is True


def test_schema_differ_overrides(make_config) -> None:
    default_config = make_config(type="duckdb")
    assert default_config.schema_differ_overrides is None
    default_adapter = default_config.create_engine_adapter()
    assert default_adapter._schema_differ_overrides is None
    assert default_adapter.schema_differ.parameterized_type_defaults != {}

    override: t.Dict[str, t.Any] = {"parameterized_type_defaults": {}}
    config = make_config(type="duckdb", schema_differ_overrides=override)
    assert config.schema_differ_overrides == override
    adapter = config.create_engine_adapter()
    assert adapter._schema_differ_overrides == override
    assert adapter.schema_differ.parameterized_type_defaults == {}


def test_starrocks(make_config):
    """Test StarRocksConnectionConfig basic functionality"""
    # Basic configuration
    config = make_config(
        type="starrocks",
        host="localhost",
        user="root",
        password="password",
        port=9030,
        database="testdb",
        check_import=False,
    )
    assert isinstance(config, StarRocksConnectionConfig)
    assert config.type_ == "starrocks"
    assert config.host == "localhost"
    assert config.user == "root"
    assert config.password == "password"
    assert config.port == 9030
    assert config.database == "testdb"
    assert config.DIALECT == "starrocks"
    assert config.DISPLAY_NAME == "StarRocks"
    assert config.DISPLAY_ORDER == 18
    assert config.is_recommended_for_state_sync is False

    # Test with minimal configuration (using default port)
    minimal_config = make_config(
        type="starrocks",
        host="starrocks-fe",
        user="starrocks_user",
        password="starrocks_pswd",
        check_import=False,
    )
    assert isinstance(minimal_config, StarRocksConnectionConfig)
    assert minimal_config.port == 9030  # Default StarRocks FE port
    assert minimal_config.host == "starrocks-fe"
    assert minimal_config.user == "starrocks_user"

    # Test with additional MySQL-compatible options
    advanced_config = make_config(
        type="starrocks",
        host="starrocks-fe",
        user="admin",
        password="admin123",
        port=9030,
        database="testdb",
        charset="utf8mb4",
        ssl_disabled=True,
        concurrent_tasks=10,
        check_import=False,
    )
    assert isinstance(advanced_config, StarRocksConnectionConfig)
    assert advanced_config.charset == "utf8mb4"
    assert advanced_config.ssl_disabled is True
    assert advanced_config.concurrent_tasks == 10


def test_doris(make_config, monkeypatch):
    """Test DorisConnectionConfig defaults, options, and state sync status."""
    from sqlmesh.core.engine_adapter import DorisEngineAdapter

    config = make_config(
        type="doris",
        host="doris-fe",
        user="admin",
        check_import=False,
    )
    assert isinstance(config, DorisConnectionConfig)
    assert config.type_ == "doris"
    assert config.port == 9030
    assert config.password == ""
    assert config.connect_timeout == 10
    assert config.DIALECT == "doris"
    assert config.DISPLAY_NAME == "Apache Doris"
    assert config.DISPLAY_ORDER == 20
    assert config.is_forbidden_for_state_sync is True
    assert config.is_recommended_for_state_sync is False
    monkeypatch.setattr(
        DorisConnectionConfig,
        "_connection_factory",
        property(lambda self: lambda **kwargs: None),
    )
    assert isinstance(config.create_engine_adapter(), DorisEngineAdapter)

    advanced_config = make_config(
        type="doris",
        host="doris-fe",
        user="admin",
        password="secret",
        port=9031,
        database="analytics",
        charset="utf8mb4",
        collation="utf8mb4_unicode_ci",
        ssl_disabled=True,
        connect_timeout=30,
        concurrent_tasks=8,
        check_import=False,
    )
    assert advanced_config.port == 9031
    assert advanced_config.database == "analytics"
    assert advanced_config.charset == "utf8mb4"
    assert advanced_config.collation == "utf8mb4_unicode_ci"
    assert advanced_config.ssl_disabled is True
    assert advanced_config.connect_timeout == 30
    assert advanced_config.concurrent_tasks == 8
    assert {
        "host",
        "user",
        "password",
        "port",
        "database",
        "charset",
        "collation",
        "ssl_disabled",
        "connect_timeout",
        "local_infile",
    }.issubset(advanced_config._connection_kwargs_keys)


def test_doris_catalog(make_config):
    """Test DorisConnectionConfig catalog option and cursor initialization handshake."""
    default_cfg = make_config(type="doris", host="doris-fe", user="admin", check_import=False)
    assert default_cfg.catalog is None
    assert default_cfg.get_catalog() is None
    assert default_cfg._cursor_init is None

    db_only_cfg = make_config(
        type="doris", host="doris-fe", user="admin", database="analytics", check_import=False
    )
    assert db_only_cfg.get_catalog() is None
    assert "database" in db_only_cfg._connection_kwargs_keys
    assert db_only_cfg._cursor_init is None

    cat_only_cfg = make_config(
        type="doris", host="doris-fe", user="admin", catalog="iceberg", check_import=False
    )
    assert cat_only_cfg.get_catalog() == "iceberg"
    assert "catalog" not in cat_only_cfg._connection_kwargs_keys
    assert "database" not in cat_only_cfg._connection_kwargs_keys
    assert cat_only_cfg._cursor_init is not None
    cursor = MagicMock()
    cat_only_cfg._cursor_init(cursor)
    assert cursor.execute.call_args_list == [call("SWITCH `iceberg`")]

    cat_and_db_cfg = make_config(
        type="doris",
        host="doris-fe",
        user="admin",
        catalog="iceberg",
        database="analytics",
        check_import=False,
    )
    assert cat_and_db_cfg.get_catalog() == "iceberg"
    assert "catalog" not in cat_and_db_cfg._connection_kwargs_keys
    assert "database" not in cat_and_db_cfg._connection_kwargs_keys
    assert cat_and_db_cfg._cursor_init is not None
    cursor = MagicMock()
    cat_and_db_cfg._cursor_init(cursor)
    assert cursor.execute.call_args_list == [call("SWITCH `iceberg`"), call("USE `analytics`")]


def test_doris_extended_connection_and_session_options(make_config):
    """Test TLS/SSL, timeout, schema_change_timeout, and session_variables options on DorisConnectionConfig."""
    default_cfg = make_config(type="doris", host="doris-fe", user="admin", check_import=False)
    assert default_cfg.schema_change_timeout == 60.0
    assert default_cfg._extra_engine_config == {"schema_change_timeout": 60.0}
    for unset_key in (
        "read_timeout",
        "write_timeout",
        "ssl_ca",
        "ssl_cert",
        "ssl_key",
        "ssl_key_password",
        "ssl_verify_cert",
        "ssl_verify_identity",
        "session_variables",
        "schema_change_timeout",
    ):
        assert unset_key not in default_cfg._connection_kwargs_keys

    tls_cfg = make_config(
        type="doris",
        host="doris-fe",
        user="admin",
        read_timeout=15.5,
        write_timeout=20,
        ssl_ca="/etc/ssl/ca.pem",
        ssl_cert="/etc/ssl/client.pem",
        ssl_key="/etc/ssl/client-key.pem",
        ssl_key_password="secret",
        ssl_verify_cert=True,
        ssl_verify_identity=False,
        schema_change_timeout=300.0,
        session_variables={"query_timeout": 600},
        check_import=False,
    )
    assert {
        "read_timeout",
        "write_timeout",
        "ssl_ca",
        "ssl_cert",
        "ssl_key",
        "ssl_key_password",
        "ssl_verify_cert",
        "ssl_verify_identity",
    }.issubset(tls_cfg._connection_kwargs_keys)
    assert "session_variables" not in tls_cfg._connection_kwargs_keys
    assert "schema_change_timeout" not in tls_cfg._connection_kwargs_keys
    assert tls_cfg._extra_engine_config == {"schema_change_timeout": 300.0}
    factory_kwargs = tls_cfg._connection_factory_with_kwargs.keywords
    assert factory_kwargs["read_timeout"] == 15.5
    assert factory_kwargs["write_timeout"] == 20.0
    assert factory_kwargs["ssl_ca"] == "/etc/ssl/ca.pem"
    assert factory_kwargs["ssl_cert"] == "/etc/ssl/client.pem"
    assert factory_kwargs["ssl_key"] == "/etc/ssl/client-key.pem"
    assert factory_kwargs["ssl_key_password"] == "secret"
    assert factory_kwargs["ssl_verify_cert"] is True
    assert factory_kwargs["ssl_verify_identity"] is False

    # Session variables without catalog keeps database in connect() kwargs and runs SET SESSION
    session_only_cfg = make_config(
        type="doris",
        host="doris-fe",
        user="admin",
        database="analytics",
        session_variables={
            "enable_profile": True,
            "query_timeout": 300,
            "exec_mem_limit": 1.5,
            "time_zone": "it's UTC",
        },
        check_import=False,
    )
    assert "database" in session_only_cfg._connection_kwargs_keys
    assert session_only_cfg._cursor_init is not None
    cursor = MagicMock()
    session_only_cfg._cursor_init(cursor)
    assert cursor.execute.call_args_list == [
        call("SET SESSION enable_profile = true"),
        call("SET SESSION query_timeout = 300"),
        call("SET SESSION exec_mem_limit = 1.5"),
        call("SET SESSION time_zone = 'it''s UTC'"),
    ]

    # Catalog + database + session_variables executes SWITCH, USE, then SET SESSION in order
    combined_cfg = make_config(
        type="doris",
        host="doris-fe",
        user="admin",
        catalog="iceberg",
        database="analytics",
        session_variables={"parallel_pipeline_task_num": 4, "enable_profile": False},
        check_import=False,
    )
    assert "database" not in combined_cfg._connection_kwargs_keys
    assert combined_cfg._cursor_init is not None
    cursor = MagicMock()
    combined_cfg._cursor_init(cursor)
    assert cursor.execute.call_args_list == [
        call("SWITCH `iceberg`"),
        call("USE `analytics`"),
        call("SET SESSION parallel_pipeline_task_num = 4"),
        call("SET SESSION enable_profile = false"),
    ]

    # Validation checks
    with pytest.raises(ConfigError, match="ssl_disabled=True"):
        make_config(
            type="doris",
            host="doris-fe",
            user="admin",
            ssl_disabled=True,
            ssl_ca="/etc/ssl/ca.pem",
            check_import=False,
        )

    with pytest.raises(ConfigError, match="ssl_cert.*ssl_key"):
        make_config(
            type="doris",
            host="doris-fe",
            user="admin",
            ssl_cert="/etc/ssl/client.pem",
            check_import=False,
        )

    with pytest.raises(ConfigError, match="ssl_cert.*ssl_key"):
        make_config(
            type="doris",
            host="doris-fe",
            user="admin",
            ssl_key="/etc/ssl/client-key.pem",
            check_import=False,
        )

    with pytest.raises(ConfigError, match="ssl_key_password"):
        make_config(
            type="doris",
            host="doris-fe",
            user="admin",
            ssl_key_password="secret",
            check_import=False,
        )

    for missing_ca_kwargs in (
        {"ssl_verify_identity": True},
        {"ssl_verify_identity": True, "ssl_verify_cert": True},
        {"ssl_verify_identity": True, "ssl_ca": ""},
        {"ssl_verify_identity": True, "ssl_ca": "   "},
    ):
        with pytest.raises(ConfigError, match=r"ssl_verify_identity=True.*ssl_ca"):
            make_config(
                type="doris",
                host="doris-fe",
                user="admin",
                check_import=False,
                **missing_ca_kwargs,
            )

    with pytest.raises(ConfigError, match="ssl_verify_cert=False"):
        make_config(
            type="doris",
            host="doris-fe",
            user="admin",
            ssl_ca="/etc/ssl/ca.pem",
            ssl_verify_identity=True,
            ssl_verify_cert=False,
            check_import=False,
        )

    ca_only_cfg = make_config(
        type="doris",
        host="doris-fe",
        user="admin",
        ssl_ca="/etc/ssl/ca.pem",
        check_import=False,
    )
    ca_only_kwargs = ca_only_cfg._connection_factory_with_kwargs.keywords
    assert ca_only_cfg.ssl_verify_cert is True
    assert ca_only_kwargs["ssl_ca"] == "/etc/ssl/ca.pem"
    assert ca_only_kwargs["ssl_verify_cert"] is True

    ca_no_verify_cfg = make_config(
        type="doris",
        host="doris-fe",
        user="admin",
        ssl_ca="/etc/ssl/ca.pem",
        ssl_verify_cert=False,
        check_import=False,
    )
    ca_no_verify_kwargs = ca_no_verify_cfg._connection_factory_with_kwargs.keywords
    assert ca_no_verify_cfg.ssl_verify_cert is False
    assert ca_no_verify_kwargs["ssl_ca"] == "/etc/ssl/ca.pem"
    assert ca_no_verify_kwargs["ssl_verify_cert"] is False

    verify_identity_cfg = make_config(
        type="doris",
        host="doris-fe",
        user="admin",
        ssl_ca="/etc/ssl/ca.pem",
        ssl_verify_identity=True,
        check_import=False,
    )
    verify_identity_kwargs = verify_identity_cfg._connection_factory_with_kwargs.keywords
    assert verify_identity_cfg.ssl_verify_cert is True
    assert verify_identity_kwargs["ssl_ca"] == "/etc/ssl/ca.pem"
    assert verify_identity_kwargs["ssl_verify_cert"] is True
    assert verify_identity_kwargs["ssl_verify_identity"] is True

    for bad_timeout in (
        {"connect_timeout": 0},
        {"read_timeout": -1},
        {"write_timeout": float("inf")},
        {"schema_change_timeout": 0},
    ):
        with pytest.raises(ConfigError):
            make_config(
                type="doris", host="doris-fe", user="admin", check_import=False, **bad_timeout
            )

    for bad_var_name in ("query_timeout; DROP TABLE t", "1bad", ""):
        with pytest.raises(ConfigError, match="Invalid Doris session variable name"):
            make_config(
                type="doris",
                host="doris-fe",
                user="admin",
                session_variables={bad_var_name: 1},
                check_import=False,
            )

    for non_finite in (float("nan"), float("inf")):
        with pytest.raises(ConfigError, match="must be a finite number"):
            make_config(
                type="doris",
                host="doris-fe",
                user="admin",
                session_variables={"exec_mem_limit": non_finite},
                check_import=False,
            )


def test_doris_tls_hostname_verification_driver_level(make_config, tmp_path):
    """Test PyMySQL enforces hostname and certificate verification when ssl_ca and ssl_verify_identity=True."""
    import datetime
    import socket
    import ssl
    import threading

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    pymysql = pytest.importorskip("pymysql")

    key = ec.generate_private_key(ec.SECP256R1())
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "expected-doris.local")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("expected-doris.local")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )

    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )

    cfg = make_config(
        type="doris",
        host="mismatched-doris.local",
        user="admin",
        ssl_ca=str(cert_path),
        ssl_verify_identity=True,
    )
    assert cfg.ssl_verify_cert is True
    assert cfg._connection_factory_with_kwargs.keywords["ssl_verify_cert"] is True
    conn = pymysql.connections.Connection(
        defer_connect=True, **cfg._connection_factory_with_kwargs.keywords
    )
    assert conn.ssl is True
    assert conn._ssl_required is True
    assert conn.ctx.verify_mode == ssl.CERT_REQUIRED
    assert conn.ctx.check_hostname is True

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_sock:
        server_sock.bind(("127.0.0.1", 0))
        server_sock.listen(2)
        port = server_sock.getsockname()[1]

        def serve() -> None:
            for _ in range(2):
                try:
                    raw_conn, _ = server_sock.accept()
                except OSError:
                    return
                with raw_conn:
                    try:
                        with server_ctx.wrap_socket(raw_conn, server_side=True):
                            pass
                    except ssl.SSLError:
                        pass

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()

        try:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as raw_client:
                with pytest.raises(ssl.SSLCertVerificationError):
                    with conn.ctx.wrap_socket(raw_client, server_hostname="mismatched-doris.local"):
                        pass

            with socket.create_connection(("127.0.0.1", port), timeout=5) as raw_client:
                with conn.ctx.wrap_socket(raw_client, server_hostname="expected-doris.local"):
                    pass
        finally:
            thread.join(timeout=5)
