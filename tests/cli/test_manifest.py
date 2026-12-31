import json
from pathlib import Path

import jsonschema
import pytest
from click.testing import CliRunner

from sqlmesh.cli.main import cli


@pytest.fixture
def models(tmp_path: Path) -> Path:
    (tmp_path / "config.yaml").write_text(
        "project: shop\nmodel_defaults: {dialect: duckdb}\ndefault_connection: {type: duckdb}\n"
    )
    models = tmp_path / "models"
    models.mkdir()
    return models


def _export(tmp_path: Path, custom: bool = False) -> dict:
    args = ["-p", str(tmp_path), "manifest"]
    output = tmp_path / "target" / "manifest.json"
    if custom:
        output = tmp_path / "exports" / "graph.json"
        args.extend(["--output", str(output)])
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return json.loads(output.read_text())


@pytest.mark.parametrize("custom", [False, True])
def test_manifest(models: Path, custom: bool) -> None:
    (models / "orders.sql").write_text(
        "MODEL (name shop.orders, kind FULL, owner analytics); "
        "@DEF(region, 'west'); SELECT CAST(id AS INT) AS id, @region AS region FROM raw.sales;"
    )
    (models / "summary.sql").write_text("MODEL (name shop.summary); SELECT id FROM shop.orders;")
    (models.parent / "items.csv").write_text("id\n1\n")
    (models / "items.sql").write_text(
        "MODEL (name shop.items, owner ops, kind SEED (path '../items.csv'));"
    )
    artifact = _export(models.parent, custom)
    assert artifact["metadata"]["dbt_schema_version"] == (
        "https://schemas.getdbt.com/dbt/manifest/v12.json"
    )
    schema_path = Path(__file__).parents[1] / "fixtures" / "dbt" / "manifest-v12.json"
    jsonschema.validate(artifact, json.loads(schema_path.read_text(encoding="utf-8")))

    assert artifact["metadata"]["adapter_type"] == "duckdb"
    (source,) = artifact["sources"]
    assert artifact["sources"][source]["identifier"] == "sales"
    orders = "model.shop.orders"
    summary = "model.shop.summary"
    seed = "seed.shop.items"
    assert artifact["nodes"][seed]["depends_on"] == {"macros": []}
    assert "refs" not in artifact["nodes"][seed]
    assert artifact["parent_map"] == {seed: [], source: [], orders: [source], summary: [orders]}
    assert artifact["child_map"] == {seed: [], source: [orders], orders: [summary], summary: []}
    node = artifact["nodes"][orders]
    assert node["depends_on"]["nodes"] == [source]
    assert node["columns"]["id"]["data_type"] == "INT"
    assert node["config"]["materialized"] == "table"
    assert node["original_file_path"] == "models/orders.sql"
    assert node["meta"] == node["config"]["meta"] == {"owner": "analytics"}
    assert node["compiled"] is True
    assert "@region" in node["raw_code"].lower()
    assert "@region" not in node["compiled_code"].lower()
    assert "west" in node["compiled_code"]
    assert artifact["nodes"][summary]["meta"] == {}
    assert artifact["nodes"][seed]["meta"] == {"owner": "ops"}
    assert "compiled_code" not in artifact["nodes"][seed]


def test_manifest_stable_identifiers(models: Path) -> None:
    (models / "orders.sql").write_text("MODEL (name shop.orders); SELECT 1 AS id;")
    (models / "summary.sql").write_text("MODEL (name shop.summary); SELECT id FROM shop.orders;")

    before = _export(models.parent)
    (models / "other.sql").write_text("MODEL (name archive.orders); SELECT 2 AS id;")
    (models / "literal.sql").write_text(
        "MODEL (name shop.archive__orders); SELECT id FROM archive.orders;"
    )
    after = _export(models.parent)
    for uid in before["nodes"]:
        assert before["nodes"][uid] == after["nodes"][uid]
        assert before["parent_map"][uid] == after["parent_map"][uid]
        assert before["child_map"][uid] == after["child_map"][uid]
    archived = after["nodes"]["model.shop.archive__orders"]
    assert archived["alias"] == "orders"
    assert archived["schema"] == "archive"
    literal = after["nodes"]["model.shop.archive%5F%5Forders"]
    assert literal["alias"] == "archive__orders"
    assert literal["refs"][0]["name"] == archived["name"]
    assert literal["depends_on"]["nodes"] == [archived["unique_id"]]


def test_manifest_deferred_query(models: Path) -> None:
    (models.parent / "external_models.yaml").write_text(
        "- name: raw.sales\n  owner: finance\n  columns:\n    id: int\n"
    )
    (models / "late.sql").write_text(
        "MODEL (name shop.late, depends_on (raw.sales), columns (id int));\n"
        "JINJA_QUERY_BEGIN;\n"
        "{% if false %}SELECT id FROM raw.sales{% endif %}\n"
        "JINJA_END;"
    )
    artifact = _export(models.parent)
    (source,) = artifact["sources"].values()
    assert source["meta"] == source["config"]["meta"] == {"owner": "finance"}
    node = artifact["nodes"]["model.shop.late"]
    assert node["compiled"] is False
    assert "compiled_code" not in node
    assert node["depends_on"]["nodes"] == [source["unique_id"]]
