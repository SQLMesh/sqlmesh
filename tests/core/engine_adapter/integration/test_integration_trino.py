import typing as t
import pytest
from pytest import FixtureRequest
from pathlib import Path
from sqlmesh.core.engine_adapter import TrinoEngineAdapter
from tests.core.engine_adapter.integration import TestContext
from sqlglot import parse_one, exp
from tests.core.engine_adapter.integration import (
    TestContext,
    generate_pytest_params,
    ENGINES_BY_NAME,
    IntegrationTestEngine,
)


@pytest.fixture(params=list(generate_pytest_params(ENGINES_BY_NAME["trino"])))
def ctx(
    request: FixtureRequest,
    create_test_context: t.Callable[[IntegrationTestEngine, str, str], t.Iterable[TestContext]],
) -> t.Iterable[TestContext]:
    yield from create_test_context(*request.param)


@pytest.fixture
def engine_adapter(ctx: TestContext) -> TrinoEngineAdapter:
    assert isinstance(ctx.engine_adapter, TrinoEngineAdapter)
    return ctx.engine_adapter


def test_macros_in_physical_properties(
    tmp_path: Path, ctx: TestContext, engine_adapter: TrinoEngineAdapter
):
    if "iceberg" not in ctx.gateway:
        pytest.skip("This test only needs to be run once")

    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True)

    schema = ctx.schema()

    with open(models_dir / "test_model.sql", "w") as f:
        f.write(
            """
        MODEL (
            name SCHEMA.test,
            kind FULL,
            physical_properties (
                location = @resolve_template('s3://trino/@{catalog_name}/@{schema_name}/@{table_name}'),
                sorted_by = @if(@gateway = 'inttest_trino_iceberg', ARRAY['col_a'], ARRAY['col_b'])
            )
        );

        select 1 as col_a, 2 as col_b;
        """.replace("SCHEMA", schema)
        )

    context = ctx.create_context(path=tmp_path)
    assert len(context.models) == 1

    plan_result = context.plan(auto_apply=True, no_prompts=True)

    assert len(plan_result.new_snapshots) == 1

    snapshot = plan_result.new_snapshots[0]

    physical_table_str = snapshot.table_name()
    physical_table = exp.to_table(physical_table_str)
    create_sql = list(engine_adapter.fetchone(f"show create table {physical_table}") or [])[0]

    parsed_create_sql = parse_one(create_sql, dialect="trino")

    location_property = parsed_create_sql.find(exp.LocationProperty)
    assert location_property

    assert "@{table_name}" not in location_property.sql(dialect="trino")
    assert (
        location_property.text("this")
        == f"s3://trino/{physical_table.catalog}/{physical_table.db}/{physical_table.name}"
    )

    sorted_by_property = next(
        p for p in parsed_create_sql.find_all(exp.Property) if "sorted_by" in p.sql(dialect="trino")
    )
    assert sorted_by_property.sql(dialect="trino") == "sorted_by=ARRAY['col_a ASC NULLS FIRST']"


def test_iceberg_partition_move(ctx: TestContext, engine_adapter: TrinoEngineAdapter):
    from sqlmesh.core.table_changes import ChangeWindow

    if "iceberg" not in ctx.gateway:
        pytest.skip("Requires the Iceberg connector")

    schema = ctx.schema()
    engine_adapter.create_schema(schema)
    name = f"{schema}.partition_move"
    engine_adapter.execute(
        f"CREATE TABLE {name} WITH (partitioning = ARRAY['day_id']) AS SELECT 1 AS day_id, 42 AS id"
    )
    reader = engine_adapter.iceberg_change_reader()
    before = reader.current_version(name)
    engine_adapter.execute(f"UPDATE {name} SET day_id = 2 WHERE id = 42")
    after = reader.current_version(name)
    changes = reader.discover(ChangeWindow(name, "day_id", before, after))
    assert changes.partitions == {1, 2}
    pinned = engine_adapter.pin_iceberg_snapshot(exp.to_table(name), before)
    row = engine_adapter.fetchone(exp.select("day_id").from_(pinned))
    assert row and row[0] == 1
    row = engine_adapter.fetchone(exp.select("day_id").from_(name))
    assert row and row[0] == 2


def test_iceberg_partition_replace(ctx: TestContext, engine_adapter: TrinoEngineAdapter):
    if "iceberg" not in ctx.gateway:
        pytest.skip("Requires the Iceberg connector")
    schema = ctx.schema()
    engine_adapter.create_schema(schema)
    target = f"{schema}.orders_target"
    source = f"{schema}.orders_source"
    engine_adapter.execute(
        f"CREATE TABLE {target} WITH (partitioning = ARRAY['day_id']) AS "
        "SELECT * FROM (VALUES (1,1),(1,2),(2,3),(3,4)) r(day_id, id)"
    )
    engine_adapter.execute(
        f"CREATE TABLE {source} AS SELECT * FROM (VALUES (2,5),(2,6),(3,7),(4,8)) r(day_id,id)"
    )
    query = exp.select("day_id", "id").from_(source)
    for _ in range(2):
        engine_adapter.replace_iceberg_partitions(target, query, "day_id", {1, 2, 4})
        rows = engine_adapter.fetchall(f"SELECT day_id, id FROM {target} ORDER BY 1, 2")
        assert [tuple(row) for row in rows] == [(2, 5), (2, 6), (3, 4), (4, 8)]
