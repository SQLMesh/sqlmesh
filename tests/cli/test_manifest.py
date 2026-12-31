import json
from pathlib import Path

import jsonschema
import pytest
from click.testing import CliRunner

from sqlmesh.cli.main import cli


@pytest.mark.parametrize("custom", [False, True])
def test_manifest(tmp_path: Path, custom: bool) -> None:
    (tmp_path / "config.yaml").write_text(
        "project: shop\nmodel_defaults: {dialect: duckdb}\ndefault_connection: {type: duckdb}\n"
    )
    models = tmp_path / "models"
    models.mkdir()
    (models / "orders.sql").write_text(
        "MODEL (name shop.orders, kind FULL); SELECT CAST(id AS INT) AS id FROM raw.sales;"
    )
    (models / "summary.sql").write_text("MODEL (name shop.summary); SELECT id FROM shop.orders;")
    (tmp_path / "items.csv").write_text("id\n1\n")
    (models / "items.sql").write_text("MODEL (name shop.items, kind SEED (path '../items.csv'));")
    args = ["-p", str(tmp_path), "manifest"]
    output = tmp_path / "target" / "manifest.json"
    if custom:
        output = tmp_path / "exports" / "graph.json"
        args.extend(["--output", str(output)])
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    artifact = json.loads(output.read_text())
    assert artifact["metadata"]["dbt_schema_version"] == (
        "https://schemas.getdbt.com/dbt/manifest/v12.json"
    )
    schema_path = Path(__file__).parents[1] / "fixtures" / "dbt" / "manifest-v12.json"
    jsonschema.validate(artifact, json.loads(schema_path.read_text(encoding="utf-8")))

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
