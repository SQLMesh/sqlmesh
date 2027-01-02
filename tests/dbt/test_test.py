from pathlib import Path

import pytest

from sqlmesh.dbt.test import TestConfig
from sqlmesh.dbt.util import DBT_VERSION
from sqlmesh.utils.errors import PlanError


def test_multiline_test_kwarg() -> None:
    test = TestConfig(
        name="test",
        sql="{{ test(**_dbt_generic_test_kwargs) }}",
        test_kwargs={"test_field": "foo\nbar\n"},
    )
    assert test._kwargs() == 'test_field="foo\nbar"'


@pytest.mark.xdist_group("dbt_manifest")
def test_tests_get_unique_names(tmp_path: Path, create_empty_project) -> None:
    from sqlmesh.utils.yaml import YAML
    from sqlmesh.core.context import Context

    yaml = YAML()
    project_dir, model_dir = create_empty_project(project_name="local")

    model_file = model_dir / "my_model.sql"
    with open(model_file, "w", encoding="utf-8") as f:
        f.write("SELECT 1 as id, 'value1' as status")

    # Create schema.yml with:
    # 1. Same test on model and source, both with/without custom test name
    # 2. Same test on same model with different args, both with/without custom test name
    # 3. Versioned model with tests (both built-in and custom named)
    schema_yaml = {
        "version": 2,
        "sources": [
            {
                "name": "raw",
                "tables": [
                    {
                        "name": "my_source",
                        "columns": [
                            {
                                "name": "id",
                                "data_tests": [
                                    {"not_null": {"name": "custom_notnull_name"}},
                                    {"not_null": {}},
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
        "models": [
            {
                "name": "my_model",
                "columns": [
                    {
                        "name": "id",
                        "data_tests": [
                            {"not_null": {"name": "custom_notnull_name"}},
                            {"not_null": {}},
                        ],
                    },
                    {
                        "name": "status",
                        "data_tests": [
                            {"accepted_values": {"values": ["value1", "value2"]}},
                            {"accepted_values": {"values": ["value1", "value2", "value3"]}},
                            {
                                "accepted_values": {
                                    "name": "custom_accepted_values_name",
                                    "values": ["value1", "value2"],
                                }
                            },
                            {
                                "accepted_values": {
                                    "name": "custom_accepted_values_name",
                                    "values": ["value1", "value2", "value3"],
                                }
                            },
                        ],
                    },
                ],
            },
            {
                "name": "versioned_model",
                "columns": [
                    {
                        "name": "id",
                        "data_tests": [
                            {"not_null": {}},
                            {"not_null": {"name": "custom_versioned_notnull"}},
                        ],
                    },
                    {
                        "name": "amount",
                        "data_tests": [
                            {"accepted_values": {"values": ["low", "high"]}},
                        ],
                    },
                ],
                "versions": [
                    {"v": 1},
                    {"v": 2},
                ],
            },
        ],
    }

    schema_file = model_dir / "schema.yml"
    with open(schema_file, "w", encoding="utf-8") as f:
        yaml.dump(schema_yaml, f)

    # Create versioned model files
    versioned_model_v1_file = model_dir / "versioned_model_v1.sql"
    with open(versioned_model_v1_file, "w", encoding="utf-8") as f:
        f.write("SELECT 1 as id, 'low' as amount")

    versioned_model_v2_file = model_dir / "versioned_model_v2.sql"
    with open(versioned_model_v2_file, "w", encoding="utf-8") as f:
        f.write("SELECT 1 as id, 'low' as amount")

    context = Context(paths=project_dir)

    all_audit_names = list(context._audits.keys()) + list(context._standalone_audits.keys())
    assert sorted(all_audit_names) == [
        "local.accepted_values_my_model_status__value1__value2",
        "local.accepted_values_my_model_status__value1__value2__value3",
        "local.accepted_values_versioned_model_v1_amount__low__high",
        "local.accepted_values_versioned_model_v2_amount__low__high",
        "local.custom_accepted_values_name_my_model_status__value1__value2",
        "local.custom_accepted_values_name_my_model_status__value1__value2__value3",
        "local.custom_notnull_name_my_model_id",
        "local.custom_versioned_notnull_versioned_model_v1_id",
        "local.custom_versioned_notnull_versioned_model_v2_id",
        "local.not_null_my_model_id",
        "local.not_null_versioned_model_v1_id",
        "local.not_null_versioned_model_v2_id",
        "local.source_custom_notnull_name_raw_my_source_id",
        "local.source_not_null_raw_my_source_id",
    ]


@pytest.mark.xdist_group("dbt_manifest")
@pytest.mark.skipif(DBT_VERSION < (1, 5, 0), reason="Model versions were added in dbt 1.5")
def test_tests_of_versioned_models_are_run(tmp_path: Path, create_empty_project) -> None:
    from sqlmesh.utils.yaml import YAML
    from sqlmesh.core.context import Context

    yaml = YAML()
    project_dir, model_dir = create_empty_project(project_name="local")

    columns = [{"name": "id", "tests": ["not_null"]}]
    schema_yaml = {
        "version": 2,
        "models": [
            {"name": "my_model", "columns": columns},
            {"name": "versioned_model", "columns": columns, "versions": [{"v": 1}, {"v": 2}]},
        ],
    }
    with open(model_dir / "schema.yml", "w", encoding="utf-8") as f:
        yaml.dump(schema_yaml, f)

    (model_dir / "my_model.sql").write_text("SELECT 1 AS id", encoding="utf-8")
    (model_dir / "versioned_model_v1.sql").write_text("SELECT 1 AS id", encoding="utf-8")
    (model_dir / "versioned_model_v2.sql").write_text("SELECT NULL::INT AS id", encoding="utf-8")

    context = Context(paths=project_dir)

    models = {model.view_name: model for model in context.models.values()}
    assert {name: [audit for audit, _ in model.audits] for name, model in models.items()} == {
        "my_model": ["local.not_null_my_model_id"],
        "versioned_model_v1": ["local.not_null_versioned_model_v1_id"],
        "versioned_model_v2": ["local.not_null_versioned_model_v2_id"],
    }

    # A model's own tests must not turn it into a self-referencing model
    assert not any(model.depends_on_self for model in models.values())

    # Each version is checked by its own tests only
    context.plan(
        auto_apply=True, no_prompts=True, select_models=["*my_model", "*versioned_model_v1"]
    )
    with pytest.raises(PlanError):
        context.plan(auto_apply=True, no_prompts=True)
