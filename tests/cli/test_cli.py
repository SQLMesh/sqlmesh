import json
import os
import pytest
import string
import time_machine
from os import getcwd, path, remove
from pathlib import Path
from shutil import rmtree
from unittest.mock import MagicMock

from click import ClickException
from click.testing import CliRunner
from sqlglot import __version__ as SQLGLOT_VERSION
from sqlglot import exp, parse as parse_sql
from sqlmesh import RuntimeEnv
from sqlmesh._version import __version__ as SQLMESH_VERSION
from sqlmesh.cli.project_init import ProjectTemplate, init_example_project
from sqlmesh.cli.main import cli
from sqlmesh.core.context import Context
from sqlmesh.core.state_sync.base import SCHEMA_VERSION
from sqlmesh.integrations.dlt import generate_dlt_models
from sqlmesh.utils import major_minor
from sqlmesh.utils.date import now_ds, time_like_to_str, timedelta, to_datetime, yesterday_ds
from sqlmesh.core.config.connection import DIALECT_TO_TYPE

FREEZE_TIME = "2023-01-01 00:00:00 UTC"

pytestmark = pytest.mark.slow


@pytest.fixture(autouse=True)
def mock_runtime_env(monkeypatch):
    monkeypatch.setattr("sqlmesh.RuntimeEnv.get", MagicMock(return_value=RuntimeEnv.TERMINAL))


@pytest.fixture(scope="session")
def runner() -> CliRunner:
    return CliRunner(env={"COLUMNS": "80"})


def create_example_project(temp_dir, template=ProjectTemplate.DEFAULT) -> None:
    """
    Sets up CLI tests requiring a real SQLMesh project by:
        - Creating the SQLMesh example project in the temp_dir directory
        - Overwriting the config.yaml file so the duckdb database file will be created in the temp_dir directory
    """
    init_example_project(temp_dir, engine_type="duckdb", template=template)
    with open(temp_dir / "config.yaml", "w", encoding="utf-8") as f:
        f.write(
            f"""gateways:
  local:
    connection:
      type: duckdb
      database: {temp_dir}/db.db

default_gateway: local

model_defaults:
  dialect: duckdb

plan:
  no_prompts: false
"""
        )


def add_incremental_model_test(temp_dir) -> None:
    with open(temp_dir / "tests" / "test_incremental_model.yaml", "w", encoding="utf-8") as f:
        f.write(
            """
test_example_incremental_model:
  model: sqlmesh_example.incremental_model
  vars:
    start: 2020-01-01
    end: 2020-01-02
  inputs:
    sqlmesh_example.seed_model:
      rows:
      - id: 1
        item_id: 1
        event_date: 2020-01-01
  outputs:
    query:
      rows:
      - id: 1
        item_id: 1
        event_date: 2020-01-01
"""
        )


def update_incremental_model(temp_dir) -> None:
    with open(temp_dir / "models" / "incremental_model.sql", "w", encoding="utf-8") as f:
        f.write(
            """
MODEL (
  name sqlmesh_example.incremental_model,
  kind INCREMENTAL_BY_TIME_RANGE (
    time_column event_date
  ),
  start '2020-01-01',
  cron '@daily',
  grain (id, event_date)
);

SELECT
  id,
  item_id,
  'a' as new_col,
  event_date,
FROM
  sqlmesh_example.seed_model
WHERE
  event_date between @start_date and @end_date
"""
        )


def update_full_model(temp_dir) -> None:
    with open(temp_dir / "models" / "full_model.sql", "w", encoding="utf-8") as f:
        f.write(
            """
MODEL (
  name sqlmesh_example.full_model,
  kind FULL,
  cron '@daily',
  grain item_id,
  audits (assert_positive_order_ids),
);

SELECT
  item_id + 1 as item_id,
  count(distinct id) AS num_orders,
FROM
  sqlmesh_example.incremental_model
GROUP BY item_id
"""
        )


def init_prod_and_backfill(runner, temp_dir) -> None:
    result = runner.invoke(
        cli, ["--log-file-dir", temp_dir, "--paths", temp_dir, "plan", "--auto-apply"]
    )
    assert_plan_success(result)
    assert path.exists(temp_dir / "db.db")


def assert_duckdb_test(result) -> None:
    assert "Successfully Ran 1 tests against duckdb" in result.output


def assert_new_env(result, new_env="prod", from_env="prod", initialize=True) -> None:
    assert (
        f"`{new_env}` environment will be initialized"
        if initialize
        else f"New environment `{new_env}` will be created from `{from_env}`"
    ) in result.output


def assert_model_batches_executed(result) -> None:
    assert "Model batches executed" in result.output


def assert_virtual_layer_updated(result) -> None:
    assert "Virtual layer updated" in result.output


def assert_backfill_success(result) -> None:
    assert_model_batches_executed(result)
    assert_virtual_layer_updated(result)


def assert_plan_success(result, new_env="prod", from_env="prod") -> None:
    assert result.exit_code == 0
    assert_duckdb_test(result)
    assert_new_env(result, new_env, from_env)
    assert_backfill_success(result)


def test_version(runner, tmp_path):
    from sqlmesh import __version__ as SQLMESH_VERSION

    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--version"])
    assert result.exit_code == 0
    assert SQLMESH_VERSION in result.output


def test_plan_no_config(runner, tmp_path):
    # Error if no SQLMesh project config is found
    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan"])
    assert result.exit_code == 1
    assert "Error: SQLMesh project config could not be found" in result.output


@time_machine.travel(FREEZE_TIME)
def test_plan(runner, tmp_path):
    create_example_project(tmp_path)

    # Example project models have start dates, so there are no date prompts
    # for the `prod` environment.
    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan"], input="y\n"
    )
    assert_plan_success(result)
    # 'Models needing backfill' section and eval progress bar should display the same inclusive intervals
    assert "sqlmesh_example.incremental_model: [2020-01-01 - 2022-12-31]" in result.output
    assert "sqlmesh_example.incremental_model   [insert 2020-01-01 - 2022-12-31]" in result.output


def test_plan_skip_tests(runner, tmp_path):
    create_example_project(tmp_path)

    # Successful test run message should not appear with `--skip-tests`
    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--skip-tests"], input="y\n"
    )
    assert result.exit_code == 0
    assert "Successfully Ran 1 tests against duckdb" not in result.output
    assert_new_env(result)
    assert_backfill_success(result)


def test_plan_no_changes_runs_tests_by_default(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)
    add_incremental_model_test(tmp_path)

    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--no-prompts"], input="\n"
    )
    assert result.exit_code == 0
    assert "Successfully Ran 2 tests against duckdb" in result.output
    assert "No changes to plan" in result.output or "No changes" in result.output


def test_plan_test_changed_only_with_no_changes(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "--test-changed-only",
            "--no-prompts",
        ],
        input="\n",
    )
    assert result.exit_code == 0
    assert "Successfully Ran" not in result.output


def test_plan_test_changed_only_runs_only_changed_model_tests(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)
    add_incremental_model_test(tmp_path)

    full_model_path = tmp_path / "models" / "full_model.sql"
    full_model_path.write_text(
        full_model_path.read_text().replace("COUNT(DISTINCT id)", "COUNT(id)")
    )

    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "--test-changed-only",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0
    assert "Successfully Ran 1 tests against duckdb" in result.output
    assert "Skipped 1 tests" in result.output


def test_plan_select_model_test_changed_only_scopes_tests(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)
    add_incremental_model_test(tmp_path)

    full_model_path = tmp_path / "models" / "full_model.sql"
    full_model_path.write_text(
        full_model_path.read_text().replace("COUNT(DISTINCT id)", "COUNT(id)")
    )
    incremental_model_path = tmp_path / "models" / "incremental_model.sql"
    incremental_model_path.write_text(
        incremental_model_path.read_text().replace(
            "  item_id,\n  event_date,",
            "  item_id,\n  'b' as new_col,\n  event_date,",
        )
    )

    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "--select-model",
            "sqlmesh_example.full_model",
            "--test-changed-only",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0
    assert "Successfully Ran 1 tests against duckdb" in result.output
    assert "Skipped 1 tests" in result.output


def test_plan_skip_linter(runner, tmp_path):
    create_example_project(tmp_path)

    with open(tmp_path / "config.yaml", "a", encoding="utf-8") as f:
        f.write(
            """linter:
        enabled: True
        rules: "ALL"
    """
        )

    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--skip-linter"], input="y\n"
    )

    assert result.exit_code == 0
    assert "Linter warnings" not in result.output
    assert_new_env(result)
    assert_backfill_success(result)


def test_plan_restate_model(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    # plan with no changes and full_model restated
    # Input: enter for backfill start date prompt, enter for end date prompt, `y` to apply and backfill
    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "--restate-model",
            "sqlmesh_example.full_model",
        ],
        input="\n\ny\n",
    )
    assert result.exit_code == 0
    assert_duckdb_test(result)
    assert "Models selected for restatement" in result.output
    assert "sqlmesh_example.full_model   [full refresh" in result.output
    assert_model_batches_executed(result)
    assert "Virtual layer updated" not in result.output


@pytest.mark.parametrize(
    "restate_args",
    [
        pytest.param(["--restate-model", "sqlmesh_example.full_model"], id="long-space"),
        pytest.param(["--restate-model=sqlmesh_example.full_model"], id="long-equals"),
        pytest.param(["-r", "sqlmesh_example.full_model"], id="short-space"),
        pytest.param(["-rsqlmesh_example.full_model"], id="short-attached"),
    ],
)
def test_plan_restate_model_without_local_definitions(runner, tmp_path, restate_args):
    """`plan --restate-model` should work against state alone, like `run`.

    Reproduces https://github.com/SQLMesh/sqlmesh/issues/3260. Each
    parametrization covers one of the spellings Click accepts for the
    option so the empty-project bypass tracks whatever form the user types.
    """
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    # Wipe every local project directory, keeping only config.yaml + db.db.
    for subdir in ("models", "seeds", "tests", "audits", "macros", ".cache"):
        rmtree(tmp_path / subdir, ignore_errors=True)
    assert not (tmp_path / "models").exists()

    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            *restate_args,
            "--start",
            "",
            "--end",
            "",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "doesn't seem to have any models" not in result.output
    assert "Models selected for restatement" in result.output
    assert "sqlmesh_example.full_model" in result.output
    assert_model_batches_executed(result)


def test_plan_without_restate_and_no_local_models_still_errors(runner, tmp_path):
    """A non-restatement plan against an empty project must still error out."""
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    for subdir in ("models", "seeds", "tests", "audits", "macros", ".cache"):
        rmtree(tmp_path / subdir, ignore_errors=True)

    result = runner.invoke(
        cli,
        ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan"],
    )
    assert result.exit_code == 1
    assert "doesn't seem to have any models" in result.output


def test_plan_restate_upstream_models_without_local_definitions(runner, tmp_path):
    """``-r '+<model>'`` should restate upstream deployed models even without local files."""
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    for subdir in ("models", "seeds", "tests", "audits", "macros", ".cache"):
        rmtree(tmp_path / subdir, ignore_errors=True)

    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "--restate-model",
            "+sqlmesh_example.full_model",
            "--start",
            "",
            "--end",
            "",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Models selected for restatement" in result.output
    # full_model depends on incremental_model, which depends on seed_model;
    # a `+` selector must pick both upstream dependencies from state.
    assert "sqlmesh_example.full_model" in result.output
    assert "sqlmesh_example.incremental_model" in result.output
    assert_model_batches_executed(result)


def test_plan_restate_model_with_backfill_model_and_skip_linter(runner, tmp_path):
    """Restatements with local models and ``--backfill-model`` must still expand selectors.

    With local model files present, ``plan --skip-linter --restate-model X
    --backfill-model Y`` has to run both selector expansions against the
    local project. Keeping local loading enabled for restate plans is what
    makes this case work.
    """
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "--skip-linter",
            "--restate-model",
            "sqlmesh_example.full_model",
            "--backfill-model",
            "sqlmesh_example.*",
            "--start",
            "",
            "--end",
            "",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Selector did not return any models" not in result.output
    assert "Models selected for restatement" in result.output
    assert "sqlmesh_example.full_model" in result.output
    assert_model_batches_executed(result)


@pytest.mark.parametrize("flag", ["--skip-backfill", "--dry-run"])
def test_plan_skip_backfill(runner, tmp_path, flag):
    create_example_project(tmp_path)

    # plan for `prod` errors if `--skip-backfill` is passed without --no-gaps
    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", flag])
    assert result.exit_code == 1
    assert "Skipping the backfill stage for production can lead to unexpected" in result.output

    # plan executes virtual update without executing model batches
    # Input: `y` to perform virtual update
    result = runner.invoke(
        cli,
        ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", flag, "--no-gaps"],
        input="y\n",
    )
    assert result.exit_code == 0
    assert_virtual_layer_updated(result)
    assert "Model batches executed" not in result.output


def test_plan_min_intervals(runner, tmp_path):
    create_example_project(tmp_path)

    # build prod so the dev plan below has a baseline to diff against
    runner.invoke(
        cli,
        ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--no-prompts", "--auto-apply"],
    )
    update_incremental_model(tmp_path)

    # --min-intervals must be coerced to int; otherwise the string reaches
    # range() in _calculate_start_override_per_model and raises TypeError
    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev",
            "--no-prompts",
            "--auto-apply",
            "--min-intervals",
            "1",
        ],
    )
    assert result.exit_code == 0, result.output

    # a non-integer value is rejected by click, not surfaced as a traceback
    result = runner.invoke(
        cli,
        ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "dev", "--min-intervals", "abc"],
    )
    assert result.exit_code == 2
    assert "is not a valid integer" in result.output


def test_plan_auto_apply(runner, tmp_path):
    create_example_project(tmp_path)

    # plan for `prod` runs end-to-end with no user input with `--auto-apply`
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--auto-apply"]
    )
    assert_plan_success(result)

    # confirm verbose output not present
    assert "sqlmesh_example.seed_model created" not in result.output
    assert "sqlmesh_example.seed_model updated" not in result.output


def test_plan_verbose(runner, tmp_path):
    create_example_project(tmp_path)

    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--verbose"], input="y\n"
    )
    assert_plan_success(result)
    assert "sqlmesh_example.seed_model         created" in result.output
    assert "sqlmesh_example.full_model         created" in result.output

    # confirm virtual layer action labels correct
    update_incremental_model(tmp_path)
    import os

    os.remove(tmp_path / "models" / "full_model.sql")

    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--verbose"], input="y\n"
    )
    assert result.exit_code == 0
    assert_backfill_success(result)
    assert "sqlmesh_example.incremental_model  updated" in result.output
    assert "sqlmesh_example.full_model         dropped" in result.output


def test_plan_very_verbose(runner, tmp_path, copy_to_temp_path):
    temp_path = copy_to_temp_path("examples/sushi")

    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli,
        ["--log-file-dir", temp_path[0], "--paths", temp_path[0], "plan", "-v"],
        input="y\n",
    )
    assert result.exit_code == 0
    # models needing backfill list is still abbreviated with regular VERBOSE, so this should not be present
    assert "sushi.customers: [full refresh]" not in result.output

    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli,
        ["--log-file-dir", temp_path[0], "--paths", temp_path[0], "plan", "-vv"],
        input="y\n",
    )
    assert result.exit_code == 0
    # models needing backfill list is complete with VERY_VERBOSE, so this should be present
    assert "sushi.customers: [full refresh]" in result.output


def test_plan_dev(runner, tmp_path):
    create_example_project(tmp_path)

    # Input: enter for backfill start date prompt, enter for end date prompt, `y` to apply and backfill
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "dev"], input="\n\ny\n"
    )
    assert_plan_success(result, "dev")


def test_plan_dev_start_date(runner, tmp_path):
    create_example_project(tmp_path)

    # Input: enter for backfill end date prompt, `y` to apply and backfill
    result = runner.invoke(
        cli,
        ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "dev", "--start", "2023-01-01"],
        input="\ny\n",
    )
    assert_plan_success(result, "dev")
    assert "sqlmesh_example__dev.full_model: [full refresh]" in result.output
    assert "sqlmesh_example__dev.incremental_model: [2023-01-01" in result.output


def test_plan_dev_end_date(runner, tmp_path):
    create_example_project(tmp_path)

    # Input: enter for backfill start date prompt, `y` to apply and backfill
    result = runner.invoke(
        cli,
        ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "dev", "--end", "2023-01-01"],
        input="\ny\n",
    )
    assert_plan_success(result, "dev")
    assert "sqlmesh_example__dev.full_model: [full refresh]" in result.output
    assert "sqlmesh_example__dev.incremental_model: [2020-01-01 - 2023-01-01]" in result.output


def test_plan_dev_create_from_virtual(runner, tmp_path):
    create_example_project(tmp_path)

    # create dev environment and backfill
    runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev",
            "--no-prompts",
            "--auto-apply",
        ],
    )

    # create dev2 environment from dev environment
    # Input: `y` to apply and virtual update
    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev2",
            "--create-from",
            "dev",
            "--include-unmodified",
        ],
        input="y\n",
    )
    assert result.exit_code == 0
    assert_new_env(result, "dev2", "dev", initialize=False)
    assert "SKIP: No physical layer updates to perform" in result.output
    assert "SKIP: No model batches to execute" in result.output
    assert_virtual_layer_updated(result)


def test_plan_dev_create_from(runner, tmp_path):
    create_example_project(tmp_path)

    # create dev environment and backfill
    runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    # make model change
    update_incremental_model(tmp_path)

    # create dev2 environment from dev
    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev2",
            "--create-from",
            "dev",
            "--no-prompts",
            "--auto-apply",
        ],
    )

    assert result.exit_code == 0
    assert_new_env(result, "dev2", "dev", initialize=False)
    assert "Differences from the `dev` environment:" in result.output


def test_plan_dev_bad_create_from(runner, tmp_path):
    create_example_project(tmp_path)

    # create dev environment and backfill
    runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    # make model change
    update_incremental_model(tmp_path)

    # create dev2 environment from non-existent dev3
    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev2",
            "--create-from",
            "dev3",
            "--no-prompts",
            "--auto-apply",
        ],
    )

    assert result.exit_code == 0
    assert_new_env(result, "dev2", "dev")
    assert (
        "[WARNING] The environment name 'dev3' was passed to the `plan` command's `--create-from` argument, but 'dev3' does not exist. Initializing new environment 'dev2' from scratch."
        in result.output.replace("\n", "")
    )


def test_plan_dev_no_prompts(runner, tmp_path):
    create_example_project(tmp_path)

    # plan for non-prod environment doesn't prompt for dates but prompts to apply
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "dev", "--no-prompts"]
    )
    assert "Apply - Backfill Tables [y/n]: " in result.output
    assert "Physical layer updated" not in result.output
    assert "Model batches executed" not in result.output
    assert "The target environment has been updated" not in result.output


def test_plan_dev_auto_apply(runner, tmp_path):
    create_example_project(tmp_path)

    # Input: enter for backfill start date prompt, enter for end date prompt
    result = runner.invoke(
        cli,
        ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "dev", "--auto-apply"],
        input="\n\n",
    )
    assert_plan_success(result, "dev")


def test_plan_dev_no_changes(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    # Error if no changes made and `--include-unmodified` is not passed
    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "dev"])
    assert result.exit_code == 1
    assert (
        "Error: Creating a new environment requires a change, but project files match the `prod` environment. Make a change or use the --include-unmodified flag to create a new environment without changes."
        in result.output
    )

    # No error if no changes made and `--include-unmodified` is passed
    # Input: `y` to apply and virtual update
    result = runner.invoke(
        cli,
        ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "dev", "--include-unmodified"],
        input="y\n",
    )
    assert result.exit_code == 0
    assert_new_env(result, "dev", initialize=False)
    assert_virtual_layer_updated(result)


def test_plan_dev_longnames(runner, tmp_path):
    create_example_project(tmp_path)

    long_model_names = {
        "full": f"full_{'a' * 80}",
        "incremental": f"incremental_{'b' * 80}",
        "seed": f"seed_{'c' * 80}",
    }
    for model_name in long_model_names:
        with open(tmp_path / "models" / f"{model_name}_model.sql", "r") as f:
            model_text = f.read()
            for more_model_names in long_model_names:
                model_text = model_text.replace(
                    f"sqlmesh_example.{more_model_names}_model",
                    f"sqlmesh_example.{long_model_names[more_model_names]}_model",
                )
        with open(tmp_path / "models" / f"{model_name}_model.sql", "w") as f:
            f.write(model_text)

    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev_butamuchlongerenvironmentname",
            "--skip-tests",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0
    assert (
        "sqlmesh_example__dev_butamuchlongerenvironmentname.seed_cccccccccccccccccccccccc\ncccccccccccccccccccccccccccccccccccccccccccccccccccccccc_model          [insert \nseed file]"
        in result.output
    )
    assert (
        "sqlmesh_example__dev_butamuchlongerenvironmentname.incremental_bbbbbbbbbbbbbbbbb\nbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb_model   [insert "
        in result.output
    )
    assert (
        "sqlmesh_example__dev_butamuchlongerenvironmentname.full_aaaaaaaaaaaaaaaaaaaaaaaa\naaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_model          [full \nrefresh"
        in result.output
    )
    assert_backfill_success(result)


def test_plan_nonbreaking(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    update_incremental_model(tmp_path)

    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan"], input="y\n"
    )
    assert result.exit_code == 0
    assert "Differences from the `prod` environment" in result.output
    assert "+  'a' AS new_col" in result.output
    assert "Directly Modified: sqlmesh_example.incremental_model (Non-breaking)" in result.output
    assert "sqlmesh_example.full_model (Indirect Non-breaking)" in result.output
    assert "sqlmesh_example.incremental_model   [insert" in result.output
    assert "sqlmesh_example.full_model   [full refresh" not in result.output
    assert_backfill_success(result)


def test_plan_nonbreaking_noautocategorization(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    update_incremental_model(tmp_path)

    # Input: `2` to classify change as non-breaking, `y` to apply and backfill
    result = runner.invoke(
        cli,
        ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--no-auto-categorization"],
        input="2\ny\n",
    )
    assert result.exit_code == 0
    assert (
        "[1] [Breaking] Backfill sqlmesh_example.incremental_model and indirectly \nmodified children"
        in result.output
    )
    assert (
        "[2] [Non-breaking] Backfill sqlmesh_example.incremental_model but not indirectly\nmodified children"
        in result.output
    )
    assert_backfill_success(result)


def test_plan_nonbreaking_nodiff(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    update_incremental_model(tmp_path)

    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--no-diff"], input="y\n"
    )
    assert result.exit_code == 0
    assert "+  'a' AS new_col" not in result.output
    assert_backfill_success(result)


def test_plan_breaking(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    update_full_model(tmp_path)

    # full_model change makes test fail, so we pass `--skip-tests`
    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--skip-tests"], input="y\n"
    )
    assert result.exit_code == 0
    assert "+  item_id + 1 AS item_id," in result.output
    assert "Directly Modified: sqlmesh_example.full_model (Breaking)" in result.output
    assert "sqlmesh_example.full_model   [full refresh" in result.output
    assert "sqlmesh_example.incremental_model   [insert" not in result.output
    assert_backfill_success(result)


def test_plan_dev_select(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    update_incremental_model(tmp_path)
    update_full_model(tmp_path)

    # full_model change makes test fail, so we pass `--skip-tests`
    # Input: enter for backfill start date prompt, enter for end date prompt, `y` to apply and backfill
    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev",
            "--skip-tests",
            "--select-model",
            "sqlmesh_example.incremental_model",
        ],
        input="\n\ny\n",
    )
    assert result.exit_code == 0
    # incremental_model diff present
    assert "+  'a' AS new_col" in result.output
    assert (
        "Directly Modified: sqlmesh_example__dev.incremental_model (Non-breaking)" in result.output
    )
    # full_model diff not present
    assert "+  item_id + 1 AS item_id," not in result.output
    assert "Directly Modified: sqlmesh_example__dev.full_model (Breaking)" not in result.output
    # only incremental_model backfilled
    assert "sqlmesh_example__dev.incremental_model   [insert" in result.output
    assert "sqlmesh_example__dev.full_model   [full refresh" not in result.output
    assert_backfill_success(result)


def test_plan_dev_backfill(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    update_incremental_model(tmp_path)
    update_full_model(tmp_path)

    # full_model change makes test fail, so we pass `--skip-tests`
    # Input: enter for backfill start date prompt, enter for end date prompt, `y` to apply and backfill
    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev",
            "--skip-tests",
            "--backfill-model",
            "sqlmesh_example.incremental_model",
        ],
        input="\n\ny\n",
    )
    assert result.exit_code == 0
    assert_new_env(result, "dev", initialize=False)
    # both model diffs present
    assert "+  item_id + 1 AS item_id," in result.output
    assert "Directly Modified: sqlmesh_example__dev.full_model (Breaking)" in result.output
    assert "+  'a' AS new_col" in result.output
    assert (
        "Directly Modified: sqlmesh_example__dev.incremental_model (Non-breaking)" in result.output
    )
    # only incremental_model backfilled
    assert "sqlmesh_example__dev.incremental_model   [insert" in result.output
    assert "sqlmesh_example__dev.full_model   [full refresh" not in result.output
    assert_backfill_success(result)


def test_run_no_prod(runner, tmp_path):
    create_example_project(tmp_path)

    # Error if no env specified and `prod` doesn't exist
    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "run"])
    assert result.exit_code == 1
    assert "Error: Environment 'prod' was not found." in result.output


@pytest.mark.parametrize("flag", ["--skip-backfill", "--dry-run"])
@time_machine.travel(FREEZE_TIME)
def test_run_dev(runner, tmp_path, flag):
    create_example_project(tmp_path)

    # Create dev environment but DO NOT backfill
    # Input: `y` for virtual update
    runner.invoke(
        cli,
        ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "dev", flag],
        input="y\n",
    )

    # Confirm backfill occurs when we run non-backfilled dev env
    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "run", "dev"])
    assert result.exit_code == 0
    assert_model_batches_executed(result)
    running_lines = [
        line for line in result.output.splitlines() if line.rstrip().endswith("Running")
    ]
    assert any("[1/1]" in line and "[insert " in line for line in running_lines)


@time_machine.travel(FREEZE_TIME)
def test_run_cron_not_elapsed(runner, tmp_path, caplog):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    # No error if `prod` environment exists and cron has not elapsed
    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "run"])
    assert result.exit_code == 0

    assert (
        "No models are ready to run. Please wait until a model `cron` interval has \nelapsed.\n\nNext run will be ready at "
        in result.output.strip()
    )


def test_run_cron_elapsed(runner, tmp_path):
    create_example_project(tmp_path)

    # Create and backfill `prod` environment
    with time_machine.travel("2023-01-01 23:59:00 UTC", tick=False) as traveler:
        runner = CliRunner()
        init_prod_and_backfill(runner, tmp_path)

        # Run `prod` environment with daily cron elapsed
        traveler.move_to("2023-01-02 00:01:00 UTC")
        result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "run"])

    assert result.exit_code == 0
    assert_model_batches_executed(result)


def test_clean(runner, tmp_path):
    # Create and backfill `prod` environment
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    # Confirm cache exists
    cache_path = Path(tmp_path) / ".cache"
    assert cache_path.exists()
    assert len(list(cache_path.iterdir())) > 0

    # Invoke the clean command
    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "clean"])

    # Confirm cache was cleared
    assert result.exit_code == 0
    assert not cache_path.exists()


def test_table_name(runner, tmp_path):
    # Create and backfill `prod` environment
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)
    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "table_name",
            "sqlmesh_example.full_model",
        ],
    )
    assert result.exit_code == 0
    assert result.output.startswith("db.sqlmesh__sqlmesh_example.sqlmesh_example__full_model__")


def test_info_on_new_project_does_not_create_state_sync(runner, tmp_path):
    create_example_project(tmp_path)

    # Invoke the info command
    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "info"])
    assert result.exit_code == 0

    context = Context(paths=tmp_path)

    # Confirm that the state sync tables haven't been created
    assert not context.engine_adapter.table_exists("sqlmesh._snapshots")
    assert not context.engine_adapter.table_exists("sqlmesh._environments")
    assert not context.engine_adapter.table_exists("sqlmesh._intervals")
    assert not context.engine_adapter.table_exists("sqlmesh._versions")


def test_info_state_versions(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "info"])
    assert result.exit_code == 0
    assert "State backend versions" not in result.output

    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "info", "-v"])
    assert result.exit_code == 0
    assert "State backend versions" in result.output
    assert f"Schema version: {SCHEMA_VERSION}" in result.output
    assert f"SQLGlot version: {SQLGLOT_VERSION}" in result.output
    assert f"SQLMesh version: {SQLMESH_VERSION}" in result.output


def test_rollback_state_versions(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    context = Context(paths=tmp_path)
    state_sync = context._new_state_sync()
    # Back up the current state, then pretend the state was migrated by a newer SQLMesh.
    state_sync.migrator._backup_state()
    state_sync.version_state.update_versions(
        schema_version=SCHEMA_VERSION + 1,
        sqlglot_version="9999.0.0",
        sqlmesh_version="9999.0.0",
    )
    context.close()

    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "rollback"])
    assert result.exit_code == 0
    assert "State backend versions" in result.output
    assert f"Schema version: {SCHEMA_VERSION + 1} -> {SCHEMA_VERSION}" in result.output
    assert f"SQLGlot version: 9999.0.0 -> {SQLGLOT_VERSION}" in result.output
    assert f"SQLMesh version: 9999.0.0 -> {SQLMESH_VERSION}" in result.output


def test_migrate_state_versions(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    context = Context(paths=tmp_path)
    # Pretend the state was written by an older patch release of the same minor version, which
    # is the case `migrate` used to leave untouched.
    major, minor = major_minor(SQLMESH_VERSION)
    older_sqlmesh = f"{major}.{minor}.dev0"
    context._new_state_sync().version_state.update_versions(
        sqlglot_version="0.0.1",
        sqlmesh_version=older_sqlmesh,
    )
    context.close()

    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "migrate"])
    assert result.exit_code == 0
    assert "State backend versions" in result.output
    assert f"SQLGlot version: 0.0.1 -> {SQLGLOT_VERSION}" in result.output
    assert f"SQLMesh version: {older_sqlmesh} -> {SQLMESH_VERSION}" in result.output


def test_migrate_updates_versions_after_a_patch_bump(runner, tmp_path):
    """A patch bump leaves the minor version equal, but the recorded versions must still move.

    Both minor versions have to match the installed ones, otherwise `_apply_migrations` reports
    rows to migrate and the early return this covers is never reached.
    """
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    sqlmesh_major, sqlmesh_minor = major_minor(SQLMESH_VERSION)
    sqlglot_major, sqlglot_minor = major_minor(SQLGLOT_VERSION)
    context = Context(paths=tmp_path)
    context._new_state_sync().version_state.update_versions(
        sqlglot_version=f"{sqlglot_major}.{sqlglot_minor}.dev0",
        sqlmesh_version=f"{sqlmesh_major}.{sqlmesh_minor}.dev0",
    )
    context.close()

    assert (
        runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "migrate"]).exit_code
        == 0
    )

    context = Context(paths=tmp_path)
    versions = context._new_state_sync().get_versions(validate=False)
    context.close()
    assert versions.sqlmesh_version == SQLMESH_VERSION
    assert versions.sqlglot_version == SQLGLOT_VERSION


def test_rollback_without_backup_does_not_print_state_versions(runner, tmp_path):
    create_example_project(tmp_path)
    init_prod_and_backfill(runner, tmp_path)

    result = runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "rollback"])
    assert result.exit_code == 1
    assert "There are no prior migrations to roll back to." in result.output
    assert "State backend versions" not in result.output


def test_dlt_pipeline_errors(runner, tmp_path):
    # Error if no pipeline is provided
    result = runner.invoke(cli, ["--paths", tmp_path, "init", "-t", "dlt", "duckdb"])
    assert (
        "Error: Please provide a DLT pipeline with the `--dlt-pipeline` flag to generate a SQLMesh project from DLT"
        in result.output
    )

    # Error if the pipeline provided is not correct
    result = runner.invoke(
        cli,
        ["--paths", tmp_path, "init", "-t", "dlt", "--dlt-pipeline", "missing_pipeline", "duckdb"],
    )
    assert "Error: Could not attach to pipeline" in result.output


def test_dlt_filesystem_pipeline(tmp_path):
    import dlt

    root_dir = path.abspath(getcwd())
    storage_path = root_dir + "/temp_storage"
    if path.exists(storage_path):
        rmtree(storage_path)

    filesystem_pipeline = dlt.pipeline(
        pipeline_name="filesystem_pipeline",
        destination=dlt.destinations.filesystem("file://" + storage_path),
    )
    info = filesystem_pipeline.run([{"item_id": 1}], table_name="equipment")
    assert not info.has_failed_jobs

    init_example_project(
        tmp_path, "athena", template=ProjectTemplate.DLT, pipeline="filesystem_pipeline"
    )

    # Validate generated sqlmesh config and models
    config_path = tmp_path / "config.yaml"
    equipment_model_path = tmp_path / "models/incremental_equipment.sql"
    dlt_loads_model_path = tmp_path / "models/incremental__dlt_loads.sql"

    assert config_path.exists()
    assert equipment_model_path.exists()
    assert dlt_loads_model_path.exists()

    expected_incremental_model = """MODEL (
  name filesystem_pipeline_dataset_sqlmesh.incremental_equipment,
  kind INCREMENTAL_BY_TIME_RANGE (
    time_column _dlt_load_time,
  ),
);

SELECT
  CAST(c.item_id AS BIGINT) AS item_id,
  CAST(c._dlt_load_id AS VARCHAR) AS _dlt_load_id,
  CAST(c._dlt_id AS VARCHAR) AS _dlt_id,
  TO_TIMESTAMP(CAST(c._dlt_load_id AS DOUBLE)) as _dlt_load_time
FROM
  filesystem_pipeline_dataset.equipment as c
WHERE
  TO_TIMESTAMP(CAST(c._dlt_load_id AS DOUBLE)) BETWEEN @start_ts AND @end_ts
"""

    with open(equipment_model_path) as file:
        incremental_model = file.read()

    assert incremental_model == expected_incremental_model

    expected_config = (
        "# --- Gateway Connection ---\n"
        "gateways:\n"
        "  athena:\n"
        "    connection:\n"
        "      # For more information on configuring the connection to your execution engine, visit:\n"
        "      # https://sqlmesh.readthedocs.io/en/stable/reference/configuration/#connection\n"
        "      # https://sqlmesh.readthedocs.io/en/stable/integrations/engines/athena/#connection-options\n"
        "      type: athena\n"
        "      # concurrent_tasks: 4\n"
        "      # register_comments: False\n"
        "      # pre_ping: False\n"
        "      # pretty_sql: False\n"
        "      # schema_differ_overrides: \n"
        "      # catalog_type_overrides: \n"
        "      # aws_access_key_id: \n"
        "      # aws_secret_access_key: \n"
        "      # role_arn: \n"
        "      # role_session_name: \n"
        "      # region_name: \n"
        "      # work_group: \n"
        "      # s3_staging_dir: \n"
        "      # schema_name: \n"
        "      # catalog_name: \n"
        "      # s3_warehouse_location: \n\n"
        "default_gateway: athena\n\n"
        "# --- Model Defaults ---\n"
        "# https://sqlmesh.readthedocs.io/en/stable/reference/model_configuration/#model-defaults\n\n"
        "model_defaults:\n"
        "  dialect: athena\n"
        f"  start: {yesterday_ds()} # Start date for backfill history\n"
        "  cron: '@daily'    # Run models daily at 12am UTC (can override per model)\n\n"
        "# --- Linting Rules ---\n"
        "# Enforce standards for your team\n"
        "# https://sqlmesh.readthedocs.io/en/stable/guides/linter/\n\n"
        "linter:\n"
        "  enabled: true\n"
        "  rules:\n"
        "    - ambiguousorinvalidcolumn\n"
        "    - invalidselectstarexpansion\n"
        "    - noambiguousprojections\n"
    )

    with open(config_path) as file:
        config = file.read()

    assert config == expected_config

    if path.exists(storage_path):
        rmtree(storage_path)


def test_dlt_pipeline(runner, tmp_path):
    from dlt.common.pipeline import get_dlt_pipelines_dir

    root_dir = path.abspath(getcwd())
    pipeline_path = root_dir + "/examples/sushi_dlt/sushi_pipeline.py"
    dataset_path = root_dir + "/sushi.duckdb"

    if path.exists(dataset_path):
        remove(dataset_path)

    with open(pipeline_path) as file:
        exec(file.read())

    # This should fail since it won't be able to locate the pipeline in this path
    with pytest.raises(ClickException, match=r".*Could not attach to pipeline*") as excinfo:
        init_example_project(
            tmp_path,
            "duckdb",
            template=ProjectTemplate.DLT,
            pipeline="sushi",
            dlt_path="./dlt2/pipelines",
        )

    # The error should surface where the pipeline was searched for and, since the
    # pipeline exists in the default working directory, a hint about --dlt-path
    error_message = str(excinfo.value)
    assert "Searched in: ./dlt2/pipelines" in error_message
    assert "Try omitting --dlt-path" in error_message

    # By setting the pipelines path where the pipeline directory is located, it should work
    dlt_path = get_dlt_pipelines_dir()
    init_example_project(
        tmp_path, "duckdb", template=ProjectTemplate.DLT, pipeline="sushi", dlt_path=dlt_path
    )

    expected_config = f"""# --- Gateway Connection ---
gateways:
  duckdb:
    connection:
      type: duckdb
      database: {dataset_path}
default_gateway: duckdb

# --- Model Defaults ---
# https://sqlmesh.readthedocs.io/en/stable/reference/model_configuration/#model-defaults

model_defaults:
  dialect: duckdb
  start: {yesterday_ds()} # Start date for backfill history
  cron: '@daily'    # Run models daily at 12am UTC (can override per model)

# --- Linting Rules ---
# Enforce standards for your team
# https://sqlmesh.readthedocs.io/en/stable/guides/linter/

linter:
  enabled: true
  rules:
    - ambiguousorinvalidcolumn
    - invalidselectstarexpansion
    - noambiguousprojections
"""

    with open(tmp_path / "config.yaml") as file:
        config = file.read()

    expected_incremental_model = """MODEL (
  name sushi_dataset_sqlmesh.incremental_sushi_types,
  kind INCREMENTAL_BY_TIME_RANGE (
    time_column _dlt_load_time,
  ),
  grain (id),
);

SELECT
  CAST(c.id AS BIGINT) AS id,
  CAST(c.name AS TEXT) AS name,
  CAST(c._dlt_load_id AS TEXT) AS _dlt_load_id,
  CAST(c._dlt_id AS TEXT) AS _dlt_id,
  TO_TIMESTAMP(CAST(c._dlt_load_id AS DOUBLE)) as _dlt_load_time
FROM
  sushi_dataset.sushi_types as c
WHERE
  TO_TIMESTAMP(CAST(c._dlt_load_id AS DOUBLE)) BETWEEN @start_ts AND @end_ts
"""

    dlt_sushi_types_model_path = tmp_path / "models/incremental_sushi_types.sql"
    dlt_loads_model_path = tmp_path / "models/incremental__dlt_loads.sql"
    dlt_waiters_model_path = tmp_path / "models/incremental_waiters.sql"
    dlt_sushi_fillings_model_path = tmp_path / "models/incremental_sushi_menu__fillings.sql"
    dlt_sushi_twice_nested_model_path = (
        tmp_path / "models/incremental_sushi_menu__details__ingredients.sql"
    )

    with open(dlt_sushi_types_model_path) as file:
        incremental_model = file.read()

    expected_dlt_loads_model = """MODEL (
  name sushi_dataset_sqlmesh.incremental__dlt_loads,
  kind INCREMENTAL_BY_TIME_RANGE (
    time_column _dlt_load_time,
  ),
);

SELECT
  CAST(c.load_id AS TEXT) AS load_id,
  CAST(c.schema_name AS TEXT) AS schema_name,
  CAST(c.status AS BIGINT) AS status,
  CAST(c.inserted_at AS TIMESTAMP) AS inserted_at,
  CAST(c.schema_version_hash AS TEXT) AS schema_version_hash,
  TO_TIMESTAMP(CAST(c.load_id AS DOUBLE)) as _dlt_load_time
FROM
  sushi_dataset._dlt_loads as c
WHERE
  TO_TIMESTAMP(CAST(c.load_id AS DOUBLE)) BETWEEN @start_ts AND @end_ts
"""

    with open(dlt_loads_model_path) as file:
        dlt_loads_model = file.read()

    expected_nested_fillings_model = """MODEL (
  name sushi_dataset_sqlmesh.incremental_sushi_menu__fillings,
  kind INCREMENTAL_BY_TIME_RANGE (
    time_column _dlt_load_time,
  ),
);

SELECT
  CAST(c.value AS TEXT) AS value,
  CAST(c._dlt_root_id AS TEXT) AS _dlt_root_id,
  CAST(c._dlt_parent_id AS TEXT) AS _dlt_parent_id,
  CAST(c._dlt_list_idx AS BIGINT) AS _dlt_list_idx,
  CAST(c._dlt_id AS TEXT) AS _dlt_id,
  TO_TIMESTAMP(CAST(p._dlt_load_id AS DOUBLE)) as _dlt_load_time
FROM
  sushi_dataset.sushi_menu__fillings as c
JOIN
  sushi_dataset.sushi_menu as p
ON
  c._dlt_parent_id = p._dlt_id
WHERE
  TO_TIMESTAMP(CAST(p._dlt_load_id AS DOUBLE)) BETWEEN @start_ts AND @end_ts
"""

    with open(dlt_sushi_fillings_model_path) as file:
        nested_model = file.read()

    # Validate generated config and models
    assert config == expected_config
    assert dlt_loads_model_path.exists()
    assert dlt_sushi_types_model_path.exists()
    assert dlt_waiters_model_path.exists()
    assert dlt_sushi_fillings_model_path.exists()
    assert dlt_sushi_twice_nested_model_path.exists()
    assert dlt_loads_model == expected_dlt_loads_model
    assert incremental_model == expected_incremental_model
    assert nested_model == expected_nested_fillings_model

    try:
        # Plan prod and backfill
        result = runner.invoke(
            cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan", "--auto-apply"]
        )

        assert result.exit_code == 0
        assert_backfill_success(result)

        # Remove and update with missing model
        remove(dlt_waiters_model_path)
        assert not dlt_waiters_model_path.exists()

        # Update with force = False will generate only the missing model
        context = Context(paths=tmp_path)
        assert generate_dlt_models(context, "sushi", [], False) == [
            "sushi_dataset_sqlmesh.incremental_waiters"
        ]
        assert dlt_waiters_model_path.exists()

        # Remove all models
        remove(dlt_waiters_model_path)
        remove(dlt_loads_model_path)
        remove(dlt_sushi_types_model_path)
        remove(dlt_sushi_fillings_model_path)
        remove(dlt_sushi_twice_nested_model_path)

        # Update to generate a specific model: sushi_types.
        # Also validate using the dlt_path that the pipelines are located.
        assert generate_dlt_models(context, "sushi", ["sushi_types"], False, dlt_path) == [
            "sushi_dataset_sqlmesh.incremental_sushi_types"
        ]

        # Only the sushi_types should be generated now
        assert not dlt_waiters_model_path.exists()
        assert not dlt_loads_model_path.exists()
        assert not dlt_sushi_fillings_model_path.exists()
        assert not dlt_sushi_twice_nested_model_path.exists()
        assert dlt_sushi_types_model_path.exists()

        # Update with force = True will generate all models and overwrite existing ones
        generate_dlt_models(context, "sushi", [], True)
        assert dlt_loads_model_path.exists()
        assert dlt_sushi_types_model_path.exists()
        assert dlt_waiters_model_path.exists()
        assert dlt_sushi_fillings_model_path.exists()
        assert dlt_sushi_twice_nested_model_path.exists()
    finally:
        remove(dataset_path)


@time_machine.travel(FREEZE_TIME)
def test_environments(runner, tmp_path):
    create_example_project(tmp_path)
    ttl = time_like_to_str(to_datetime(now_ds()) + timedelta(days=7))

    # create dev environment and backfill
    runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev",
            "--no-prompts",
            "--auto-apply",
        ],
    )

    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "environments",
        ],
    )
    assert result.exit_code == 0
    assert f"Number of SQLMesh environments are: 1\ndev - {ttl}\n" in result.output

    # # create dev2 environment from dev environment
    # # Input: `y` to apply and virtual update
    runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "plan",
            "dev2",
            "--create-from",
            "dev",
            "--include-unmodified",
        ],
        input="y\n",
    )

    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "environments",
        ],
    )
    assert result.exit_code == 0
    assert f"Number of SQLMesh environments are: 2\ndev - {ttl}\ndev2 - {ttl}\n" in result.output

    # Example project models have start dates, so there are no date prompts
    # for the `prod` environment.
    # Input: `y` to apply and backfill
    runner.invoke(cli, ["--log-file-dir", tmp_path, "--paths", tmp_path, "plan"], input="y\n")
    result = runner.invoke(
        cli,
        [
            "--log-file-dir",
            tmp_path,
            "--paths",
            tmp_path,
            "environments",
        ],
    )
    assert result.exit_code == 0
    assert (
        f"Number of SQLMesh environments are: 3\ndev - {ttl}\ndev2 - {ttl}\nprod - No Expiry\n"
        in result.output
    )


def test_lint(runner, tmp_path):
    create_example_project(tmp_path)

    with open(tmp_path / "config.yaml", "a", encoding="utf-8") as f:
        f.write(
            """linter:
    enabled: True
    rules: "ALL"
"""
        )

    result = runner.invoke(cli, ["--paths", tmp_path, "lint"])
    assert result.output.count("Linter errors for") == 2
    assert result.exit_code == 1

    # Test with specific model
    result = runner.invoke(
        cli, ["--paths", tmp_path, "lint", "--model", "sqlmesh_example.seed_model"]
    )
    assert result.output.count("Linter errors for") == 1
    assert result.exit_code == 1

    # Test with multiple models
    result = runner.invoke(
        cli,
        [
            "--paths",
            tmp_path,
            "lint",
            "--model",
            "sqlmesh_example.seed_model",
            "--model",
            "sqlmesh_example.incremental_model",
        ],
    )
    assert result.output.count("Linter errors for") == 2
    assert result.exit_code == 1


def test_lint_paths(runner, tmp_path):
    create_example_project(tmp_path)

    with open(tmp_path / "config.yaml", "a", encoding="utf-8") as f:
        f.write(
            """linter:
    enabled: True
    rules: "ALL"
"""
        )

    # A single model file only lints that model.
    result = runner.invoke(
        cli, ["--paths", tmp_path, "lint", str(tmp_path / "models" / "seed_model.sql")]
    )
    assert result.output.count("Linter errors for") == 1
    assert "seed_model.sql" in result.output.replace("\n", "")
    assert result.exit_code == 1

    # Multiple model files can be passed, as pre-commit does.
    result = runner.invoke(
        cli,
        [
            "--paths",
            tmp_path,
            "lint",
            str(tmp_path / "models" / "seed_model.sql"),
            str(tmp_path / "models" / "incremental_model.sql"),
        ],
    )
    assert result.output.count("Linter errors for") == 2
    assert result.exit_code == 1

    # Paths and --model can be combined, and overlapping selections lint once.
    result = runner.invoke(
        cli,
        [
            "--paths",
            tmp_path,
            "lint",
            "--model",
            "sqlmesh_example.seed_model",
            str(tmp_path / "models" / "seed_model.sql"),
            str(tmp_path / "models" / "incremental_model.sql"),
        ],
    )
    assert result.output.count("Linter errors for") == 2
    assert result.exit_code == 1

    # `--local` and `--use-project-index` keep working alongside paths.
    result = runner.invoke(
        cli,
        [
            "--paths",
            tmp_path,
            "lint",
            "--local",
            "--use-project-index",
            str(tmp_path / "models" / "seed_model.sql"),
        ],
    )
    assert result.output.count("Linter errors for") == 1
    assert result.exit_code == 1


def test_lint_relative_path(runner, tmp_path, monkeypatch):
    create_example_project(tmp_path)

    with open(tmp_path / "config.yaml", "a", encoding="utf-8") as f:
        f.write(
            """linter:
    enabled: True
    rules: "ALL"
"""
        )

    # Relative paths resolve against the current working directory, not the project path.
    # Running from elsewhere is what tells the two apart.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    result = runner.invoke(cli, ["--paths", tmp_path, "lint", "models/seed_model.sql"])
    assert result.exit_code == 1
    assert "No models were found at the following path(s)" in result.output
    assert "Linter errors for" not in result.output

    # Path-based tools such as pre-commit run from the directory they pass paths relative to.
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli, ["--paths", tmp_path, "lint", "models/seed_model.sql"])
    assert result.output.count("Linter errors for") == 1
    assert "seed_model.sql" in result.output.replace("\n", "")
    assert result.exit_code == 1


def test_lint_unknown_path(runner, tmp_path):
    create_example_project(tmp_path)

    with open(tmp_path / "config.yaml", "a", encoding="utf-8") as f:
        f.write(
            """linter:
    enabled: True
    rules: "ALL"
"""
        )

    # An unknown path errors out instead of falling back to linting the whole project.
    result = runner.invoke(
        cli, ["--paths", tmp_path, "lint", str(tmp_path / "models" / "missing.sql")]
    )
    assert result.exit_code == 1
    assert "No models were found at the following path(s)" in result.output
    assert "Linter errors for" not in result.output

    # A directory says so, rather than claiming it contains no models.
    result = runner.invoke(cli, ["--paths", tmp_path, "lint", str(tmp_path / "models")])
    assert result.exit_code == 1
    output = result.output.replace("\n", "")
    assert "Expected model files but got directory" in output
    assert "Pass the model files themselves." in output
    assert "Linter errors for" not in result.output


def test_lint_no_models(runner, tmp_path):
    with open(tmp_path / "config.yaml", "w", encoding="utf-8") as f:
        f.write("model_defaults:\n  dialect: duckdb\n")

    result = runner.invoke(cli, ["--paths", tmp_path, "lint"])
    assert result.exit_code == 1
    assert "doesn't seem to have any models" in result.output


def test_lint_model_scopes_validation_with_multiple_projects(runner, tmp_path):
    project_a = tmp_path / "project_a"
    project_b = tmp_path / "project_b"
    for project in (project_a, project_b):
        (project / "models").mkdir(parents=True)
        with open(project / "config.yaml", "w", encoding="utf-8") as f:
            f.write(
                f"project: {project.name}\n"
                "model_defaults:\n"
                "  dialect: duckdb\n"
                "linter:\n"
                "  enabled: true\n"
            )

    with open(project_a / "models" / "selected.sql", "w", encoding="utf-8") as f:
        f.write("MODEL(name selected); SELECT 1 AS col;")
    with open(project_b / "models" / "unrelated.sql", "w", encoding="utf-8") as f:
        f.write("MODEL(name unrelated, kind FULL, partitioned_by (col, col)); SELECT 1 AS col;")

    result = runner.invoke(
        cli,
        [
            "--paths",
            project_a,
            "--paths",
            project_b,
            "lint",
            "--use-project-index",
            "--model",
            "selected",
        ],
    )

    assert result.exit_code == 0, result.output

    # Selecting the same model by path scopes the load the same way.
    result = runner.invoke(
        cli,
        [
            "--paths",
            project_a,
            "--paths",
            project_b,
            "lint",
            "--use-project-index",
            str(project_a / "models" / "selected.sql"),
        ],
    )

    assert result.exit_code == 0, result.output


def test_state_export(runner: CliRunner, tmp_path: Path) -> None:
    create_example_project(tmp_path)

    state_export_file = tmp_path / "state_export.json"

    # create some state
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "plan",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0

    # export it
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "state", "export", "-o", str(state_export_file), "--no-confirm"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "Gateway: local" in result.output
    assert "Type: duckdb" in result.output
    assert "Exporting versions" in result.output
    assert "Exporting snapshots" in result.output
    assert "Exporting environments" in result.output
    assert "State exported successfully" in result.output

    assert state_export_file.exists()
    assert len(state_export_file.read_text()) > 0


def test_state_export_specific_environments(runner: CliRunner, tmp_path: Path) -> None:
    create_example_project(tmp_path)

    state_export_file = tmp_path / "state_export.json"

    # create prod
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "plan",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0

    (tmp_path / "models" / "new_model.sql").write_text(
        """
    MODEL (
        name sqlmesh_example.new_model,
        kind FULL
    );

    SELECT 1;
    """
    )

    # create dev env with new model
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "plan",
            "dev",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0

    # export non existent env - should fail
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "state",
            "export",
            "--environment",
            "nonexist",
            "-o",
            str(state_export_file),
            "--no-confirm",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 1
    assert "No such environment: nonexist" in result.output

    # export dev, should contain original snapshots + new one
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "state",
            "export",
            "--environment",
            "dev",
            "-o",
            str(state_export_file),
            "--no-confirm",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "Environment: dev" in result.output
    assert "State exported successfully" in result.output

    state = json.loads(state_export_file.read_text(encoding="utf8"))
    assert len(state["snapshots"]) == 4
    assert any("new_model" in s["name"] for s in state["snapshots"])
    assert len(state["environments"]) == 1
    assert "dev" in state["environments"]
    assert "prod" not in state["environments"]


def test_state_export_local(runner: CliRunner, tmp_path: Path) -> None:
    create_example_project(tmp_path)

    state_export_file = tmp_path / "state_export.json"

    # note: we have not plan+applied at all, we are just exporting local state
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "state",
            "export",
            "--local",
            "-o",
            str(state_export_file),
            "--no-confirm",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "Exporting local state" in result.output
    assert "the resulting file cannot be imported" in result.output
    assert "State exported successfully" in result.output

    state = json.loads(state_export_file.read_text(encoding="utf8"))
    assert len(state["snapshots"]) == 3
    assert not state["metadata"]["importable"]
    assert len(state["environments"]) == 0

    # test mutually exclusive with --environment
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "state",
            "export",
            "--environment",
            "foo",
            "--local",
            "-o",
            str(state_export_file),
            "--no-confirm",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 1

    assert "Cannot specify both --environment and --local" in result.output


def test_state_import(runner: CliRunner, tmp_path: Path) -> None:
    create_example_project(tmp_path)

    state_export_file = tmp_path / "state_export.json"

    # create some state
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "plan",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0

    # export it
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "state", "export", "-o", str(state_export_file), "--no-confirm"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0

    # import it back
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "state", "import", "-i", str(state_export_file), "--no-confirm"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0

    assert "Gateway: local" in result.output
    assert "Type: duckdb" in result.output
    assert "Importing versions" in result.output
    assert "Importing snapshots" in result.output
    assert "Importing environments" in result.output
    assert "State imported successfully" in result.output

    # plan should have no changes
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "plan",
        ],
    )
    assert result.exit_code == 0
    assert "No changes to plan" in result.output


def test_state_import_replace(runner: CliRunner, tmp_path: Path) -> None:
    create_example_project(tmp_path)

    state_export_file = tmp_path / "state_export.json"

    # prod
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "plan",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0

    (tmp_path / "models" / "new_model.sql").write_text(
        """
    MODEL (
        name sqlmesh_example.new_model,
        kind FULL
    );

    SELECT 1;
    """
    )

    # create dev with new model
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "plan",
            "dev",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0

    # prove both dev and prod exist
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "environments",
        ],
    )
    assert result.exit_code == 0
    assert "dev -" in result.output
    assert "prod -" in result.output

    # export just prod
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "state",
            "export",
            "--environment",
            "prod",
            "-o",
            str(state_export_file),
            "--no-confirm",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0

    # import it back with --replace
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "state",
            "import",
            "-i",
            str(state_export_file),
            "--replace",
            "--no-confirm",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    assert "State imported successfully" in result.output

    # prove only prod exists now
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "environments",
        ],
    )
    assert result.exit_code == 0
    assert "dev -" not in result.output
    assert "prod -" in result.output


def test_state_import_local(runner: CliRunner, tmp_path: Path) -> None:
    create_example_project(tmp_path)

    state_export_file = tmp_path / "state_export.json"

    # local state export
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "state",
            "export",
            "--local",
            "-o",
            str(state_export_file),
            "--no-confirm",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0

    # import should fail - local state is not importable
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "state", "import", "-i", str(state_export_file), "--no-confirm"],
        catch_exceptions=False,
    )
    assert result.exit_code == 1
    assert "State file is marked as not importable" in result.output
    assert "Aborting" in result.output


def test_ignore_warnings(runner: CliRunner, tmp_path: Path) -> None:
    create_example_project(tmp_path)

    # Add non-blocking audit to generate WARNING
    with open(tmp_path / "models" / "full_model.sql", "w", encoding="utf-8") as f:
        f.write("""
MODEL (
  name sqlmesh_example.full_model,
  kind FULL,
  cron '@daily',
  grain item_id,
  audits (full_nonblocking_audit),
);

SELECT
  item_id,
  COUNT(DISTINCT id) AS num_orders,
FROM
  sqlmesh_example.incremental_model
GROUP BY item_id;

AUDIT (
    name full_nonblocking_audit,
    blocking false,
);
select 1 as a;
""")

    audit_warning = "[WARNING] sqlmesh_example.full_model: 'full_nonblocking_audit' audit error: "

    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "plan", "--no-prompts", "--auto-apply", "--skip-tests"],
    )
    assert result.exit_code == 0
    assert audit_warning in result.output

    result = runner.invoke(
        cli,
        [
            "--ignore-warnings",
            "--paths",
            str(tmp_path),
            "plan",
            "--no-prompts",
            "--auto-apply",
            "--skip-tests",
        ],
    )
    assert result.exit_code == 0
    assert audit_warning not in result.output


def test_table_diff_schema_diff_ignore_case(runner: CliRunner, tmp_path: Path):
    from sqlmesh.core.engine_adapter import DuckDBEngineAdapter

    create_example_project(tmp_path)

    ctx = Context(paths=tmp_path)
    assert isinstance(ctx.engine_adapter, DuckDBEngineAdapter)

    ctx.engine_adapter.execute('create table t1 (id int, "naME" varchar)')
    ctx.engine_adapter.execute('create table t2 (id int, "name" varchar)')

    # default behavior (case sensitive)
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "table_diff", "t1:t2", "-o", "id"],
    )
    assert result.exit_code == 0
    stripped_output = "".join((x for x in result.output if x in string.printable))
    assert "Added Columns:\n    name (TEXT)" in stripped_output
    assert "Removed Columns:\n     naME (TEXT)" in stripped_output

    # ignore case
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "table_diff", "t1:t2", "-o", "id", "--schema-diff-ignore-case"],
    )
    assert result.exit_code == 0
    stripped_output = "".join((x for x in result.output if x in string.printable))
    assert "Schema Diff Between 'T1' and 'T2':\n Schemas match" in stripped_output


# passing an invalid engine_type errors
def test_init_bad_engine_type(runner: CliRunner, tmp_path: Path):
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init", "invalid"],
    )
    assert result.exit_code == 1
    assert "Invalid engine 'invalid'. Please specify one of " in result.output


# passing an invalid template errors
def test_init_bad_template(runner: CliRunner, tmp_path: Path):
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init", "-t", "invalid_template"],
    )
    assert result.exit_code == 1
    assert "Invalid project template 'invalid_template'. Please specify one of " in result.output


# empty template should not produce example project files
def test_init_empty_template(runner: CliRunner, tmp_path: Path):
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init", "duckdb", "-t", "empty"],
    )
    assert result.exit_code == 0

    # Directories should exist, but example project files should not.
    assert (tmp_path / "models").exists()
    assert not (tmp_path / "models" / "full_model.sql").exists()
    assert not (tmp_path / "models" / "incremental_model.sql").exists()
    assert not (tmp_path / "seeds" / "seed_data.csv").exists()


# interactive init begins when no engine_type is provided and template is not dbt
def test_init_interactive_start(runner: CliRunner, tmp_path: Path):
    # Input: 1 (DEFAULT template), 1 (duckdb engine), 1 (DEFAULT CLI mode)
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init"],
        input="1\n1\n1\n",
    )
    assert result.exit_code == 0
    assert "Choose your SQL engine" in result.output

    # dbt template passed, so no interactive
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init", "-t", "dbt"],
    )
    assert "Choose your SQL engine" not in result.output


# passing an invalid integer response displays error
def test_init_interactive_invalid_int(runner: CliRunner, tmp_path: Path):
    # First response is invalid (0) followed by valid selections.
    # Input: 0 (invalid), 1 (DEFAULT template), 1 (duckdb engine), 1 (DEFAULT CLI mode)
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init"],
        input="0\n1\n1\n1\n",
    )
    assert result.exit_code == 0
    assert (
        "'0' is not a valid project type number - please enter a number between 1" in result.output
    )


# interactive init template step should not appear if a template is passed
def test_init_interactive_template_passed(runner: CliRunner, tmp_path: Path):
    # Input: 1 (duckdb engine), 1 (DEFAULT CLI mode)
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init", "-t", "empty"],
        input="1\n1\n",
    )
    assert result.exit_code == 0
    assert "What type of project do you want to set up?" not in result.output


def test_init_interactive_cli_mode_default(runner: CliRunner, tmp_path: Path):
    # Input: 1 (DEFAULT template), 1 (duckdb engine), 1 (DEFAULT CLI mode)
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init"],
        input="1\n1\n1\n",
    )
    assert result.exit_code == 0

    config_path = tmp_path / "config.yaml"
    assert config_path.exists()
    assert "no_diff: true" not in config_path.read_text()


def test_init_interactive_cli_mode_simple(runner: CliRunner, tmp_path: Path):
    # Input: 1 (DEFAULT template), 1 (duckdb engine), 2 (SIMPLE CLI mode)
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init"],
        input="1\n1\n2\n",
    )
    assert result.exit_code == 0

    config_path = tmp_path / "config.yaml"
    assert config_path.exists()
    assert "no_diff: true" in config_path.read_text()


def test_init_interactive_engine_install_msg(runner: CliRunner, tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sqlmesh.utils.rich.console.width", 80)

    # Engine install text should not appear for built-in engines like DuckDB
    # Input: 1 (DEFAULT template), 1 (duckdb engine), 1 (DEFAULT CLI mode)
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init"],
        input="1\n1\n1\n",
    )
    assert result.exit_code == 0
    assert "Run command in CLI to install your SQL engine" not in result.output

    remove(tmp_path / "config.yaml")

    # Input: 1 (DEFAULT template), 13 (gcp postgres engine), 1 (DEFAULT CLI mode)
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init"],
        input="1\n13\n1\n",
    )
    assert result.exit_code == 0
    assert (
        'Run command in CLI to install your SQL engine\'s Python dependencies: pip \ninstall "sqlmesh[gcppostgres]"'
        in result.output
    )


# dbt template without dbt_project.yml in directory should error
def test_init_dbt_template_no_dbt_project(runner: CliRunner, tmp_path: Path):
    # template passed to init
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init", "-t", "dbt"],
    )
    assert result.exit_code == 1
    assert (
        "Required dbt project file 'dbt_project.yml' not found in the current directory."
        in result.output
    )

    # interactive init
    # Input: 2 (dbt template)
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init"],
        input="2\n",
    )
    assert result.exit_code == 1
    assert (
        "Required dbt project file 'dbt_project.yml' not found in the current directory."
        in result.output
    )


def test_init_dbt_template(runner: CliRunner, tmp_path: Path):
    Path(tmp_path / "dbt_project.yml").touch()
    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "init"],
        input="2\n",
    )
    assert result.exit_code == 0

    config_path = tmp_path / "sqlmesh.yaml"
    assert config_path.exists()

    config = config_path.read_text()

    assert "model_defaults" in config
    assert "start:" in config


@time_machine.travel(FREEZE_TIME)
def test_init_project_engine_configs(tmp_path):
    engine_type_to_config = {
        "redshift": "# concurrent_tasks: 4\n      # register_comments: True\n      # pre_ping: False\n      # pretty_sql: False\n      # schema_differ_overrides: \n      # catalog_type_overrides: \n      # user: \n      # password: \n      # database: \n      # host: \n      # port: \n      # source_address: \n      # unix_sock: \n      # ssl: \n      # sslmode: \n      # timeout: \n      # tcp_keepalive: \n      # application_name: \n      # preferred_role: \n      # principal_arn: \n      # credentials_provider: \n      # region: \n      # cluster_identifier: \n      # iam: \n      # db_user: \n      # is_serverless: \n      # serverless_acct_id: \n      # serverless_work_group: \n      # enable_merge: ",
        "bigquery": "# concurrent_tasks: 1\n      # register_comments: True\n      # pre_ping: False\n      # pretty_sql: False\n      # schema_differ_overrides: \n      # catalog_type_overrides: \n      # method: oauth\n      # project: \n      # execution_project: \n      # quota_project: \n      # location: \n      # keyfile: \n      # keyfile_json: \n      # token: \n      # refresh_token: \n      # client_id: \n      # client_secret: \n      # token_uri: \n      # scopes: \n      # impersonated_service_account: \n      # job_creation_timeout_seconds: \n      # job_execution_timeout_seconds: \n      # job_retries: 1\n      # job_retry_deadline_seconds: \n      # priority: \n      # maximum_bytes_billed: \n      # reservation: ",
        "snowflake": "account: \n      # concurrent_tasks: 4\n      # register_comments: True\n      # pre_ping: False\n      # pretty_sql: False\n      # schema_differ_overrides: \n      # catalog_type_overrides: \n      # user: \n      # password: \n      # warehouse: \n      # database: \n      # role: \n      # authenticator: \n      # token: \n      # host: \n      # port: \n      # application: Tobiko_SQLMesh\n      # private_key: \n      # private_key_path: \n      # private_key_passphrase: \n      # session_parameters: ",
        "databricks": "# concurrent_tasks: 1\n      # register_comments: True\n      # pre_ping: False\n      # pretty_sql: False\n      # schema_differ_overrides: \n      # catalog_type_overrides: \n      # server_hostname: \n      # http_path: \n      # access_token: \n      # auth_type: \n      # oauth_client_id: \n      # oauth_client_secret: \n      # catalog: \n      # http_headers: \n      # session_configuration: \n      # databricks_connect_server_hostname: \n      # databricks_connect_access_token: \n      # databricks_connect_cluster_id: \n      # databricks_connect_use_serverless: False\n      # force_databricks_connect: False\n      # disable_databricks_connect: False\n      # disable_spark_session: False\n      # force_shared_connection: False",
        "postgres": "host: \n      user: \n      password: \n      port: \n      database: \n      # concurrent_tasks: 4\n      # register_comments: True\n      # pre_ping: True\n      # pretty_sql: False\n      # schema_differ_overrides: \n      # catalog_type_overrides: \n      # keepalives_idle: \n      # connect_timeout: 10\n      # role: \n      # sslmode: \n      # application_name: ",
    }

    for engine_type, expected_config in engine_type_to_config.items():
        init_example_project(tmp_path, engine_type=engine_type)

        config_start = f"# --- Gateway Connection ---\ngateways:\n  {engine_type}:\n    connection:\n      # For more information on configuring the connection to your execution engine, visit:\n      # https://sqlmesh.readthedocs.io/en/stable/reference/configuration/#connection\n      # https://sqlmesh.readthedocs.io/en/stable/integrations/engines/{engine_type}/#connection-options\n      type: {engine_type}\n      "
        config_end = f"""

default_gateway: {engine_type}

# --- Model Defaults ---
# https://sqlmesh.readthedocs.io/en/stable/reference/model_configuration/#model-defaults

model_defaults:
  dialect: {DIALECT_TO_TYPE.get(engine_type)}
  start: {yesterday_ds()} # Start date for backfill history
  cron: '@daily'    # Run models daily at 12am UTC (can override per model)

# --- Linting Rules ---
# Enforce standards for your team
# https://sqlmesh.readthedocs.io/en/stable/guides/linter/

linter:
  enabled: true
  rules:
    - ambiguousorinvalidcolumn
    - invalidselectstarexpansion
    - noambiguousprojections
"""

        with open(tmp_path / "config.yaml") as file:
            config = file.read()

            assert config == f"{config_start}{expected_config}{config_end}"

            remove(tmp_path / "config.yaml")


def test_render(runner: CliRunner, tmp_path: Path):
    create_example_project(tmp_path)

    ctx = Context(paths=tmp_path)

    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "render",
            "sqlmesh_example.full_model",
            "--max-text-width",
            "10",
        ],
    )
    assert result.exit_code == 0

    cleaned_output = "\n".join(l.rstrip(" ") for l in result.output.split("\n"))
    expected = """SELECT
  "incremental_model"."item_id" AS "item_id",
  COUNT(
    DISTINCT "incremental_model"."id"
  ) AS "num_orders"
FROM "db"."sqlmesh_example"."incremental_model" AS "incremental_model"
GROUP BY
  "incremental_model"."item_id"
"""

    assert expected in cleaned_output

    indexed_result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "render",
            "sqlmesh_example.full_model",
            "--use-project-index",
            "--no-format",
        ],
    )
    assert indexed_result.exit_code == 0


@pytest.fixture
def render_audit_project(tmp_path: Path) -> Path:
    create_example_project(tmp_path, template=ProjectTemplate.EMPTY)
    (tmp_path / "models" / "orders.sql").write_text(
        """MODEL (
          name demo.orders,
          kind INCREMENTAL_BY_TIME_RANGE (time_column ds),
          columns (id INT, region TEXT, ds DATE),
          audits (
            minimum_id(minimum := 0, blocking := false),
            minimum_id(minimum := 10),
            not_null(columns := (id), condition := (region = 'us'))
          )
        );
        SELECT 1 AS id, 'us' AS region, CAST('2026-11-10' AS DATE) AS ds;
        """
    )
    (tmp_path / "audits").mkdir(exist_ok=True)
    (tmp_path / "audits" / "minimum_id.sql").write_text(
        """AUDIT (name minimum_id, defaults (minimum = -1));
        SELECT * FROM @this_model WHERE id <= @minimum;
        """
    )
    (tmp_path / "audits" / "check_orders.sql").write_text(
        """AUDIT (name check_orders, standalone TRUE);
        SELECT id, @execution_ds AS rendered_on FROM demo.orders WHERE id < 0;
        """
    )
    return tmp_path


@pytest.mark.parametrize("audit_name,count", [("MINIMUM_ID", 2), ("not_null", 1)])
def test_render_audit_attached(runner: CliRunner, render_audit_project: Path, audit_name, count):
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(render_audit_project),
            "render",
            "demo.orders",
            "--audit",
            audit_name,
            "--start",
            "2026-11-10",
            "--end",
            "2026-11-10",
            "--execution-time",
            "2026-11-11",
            "--dialect",
            "postgres",
            "--no-format",
        ],
    )
    assert result.exit_code == 0, result.output
    queries = parse_sql(result.stdout, read="postgres")
    assert len(queries) == count
    assert all(isinstance(query, exp.Query) for query in queries)
    assert result.stdout.count("-- Audit:") == count
    assert "2026-11-10" in result.stdout
    if count == 2:
        for query, minimum in zip(queries, (0, 10)):
            assert query is not None
            assert f"<= {minimum}" in query.sql()
    else:
        assert "'us'" in result.stdout
        assert "IS NULL" in result.stdout


def test_render_audit_standalone(runner: CliRunner, render_audit_project: Path):
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(render_audit_project),
            "render",
            "--audit",
            "CHECK_ORDERS",
            "--execution-time",
            "2026-11-11",
            "--no-format",
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(parse_sql(result.stdout, read="duckdb")) == 1
    assert "2026-11-11" in result.stdout


@pytest.mark.parametrize("audit_option", [["--audit", "check_orders"], ["--audit=check_orders"]])
def test_render_audit_project_without_models(
    runner: CliRunner, render_audit_project: Path, audit_option
):
    (render_audit_project / "models" / "orders.sql").unlink()
    result = runner.invoke(
        cli,
        ["--paths", str(render_audit_project), "render", *audit_option, "--no-format"],
    )
    assert result.exit_code == 0, result.output
    (query,) = parse_sql(result.stdout, read="duckdb")
    assert isinstance(query, exp.Query)


def test_render_audit_unattached_custom_audit_requires_model(
    runner: CliRunner, render_audit_project: Path
):
    (render_audit_project / "audits" / "unattached.sql").write_text(
        "AUDIT (name unattached); SELECT * FROM @this_model WHERE id < 0;"
    )
    result = runner.invoke(
        cli,
        ["--paths", str(render_audit_project), "render", "--audit", "unattached", "--no-format"],
    )
    assert result.exit_code != 0
    assert result.stdout == ""
    assert "Model-attached audits require MODEL" in result.stderr


def test_render_audit_with_configured_project_index(runner: CliRunner, render_audit_project: Path):
    with open(render_audit_project / "config.yaml", "a", encoding="utf-8") as f:
        f.write("\nrender:\n  use_project_index: true\n")

    result = runner.invoke(
        cli,
        ["--paths", str(render_audit_project), "render", "demo.orders", "--audit", "not_null"],
    )
    assert result.exit_code == 0, result.output
    assert "-- Audit: not_null" in result.stdout


@pytest.mark.parametrize(
    "arguments,message",
    [
        ([], "Missing argument 'MODEL'"),
        (["--audit", "minimum_id"], "requires a model"),
        (["--audit", "missing"], "standalone audit"),
        (["demo.orders", "--audit", "valid_http_method"], "not attached"),
        (["missing", "--audit", "minimum_id"], "Cannot find model"),
        (["demo.orders", "--audit", "minimum_id", "--expand", "True"], "--expand"),
        (["demo.orders", "--audit", "minimum_id", "--expand", "demo.orders"], "--expand"),
        (["demo.orders", "--audit", "minimum_id", "--use-project-index"], "--use-project-index"),
    ],
)
def test_render_audit_errors(runner: CliRunner, render_audit_project: Path, arguments, message):
    result = runner.invoke(cli, ["--paths", str(render_audit_project), "render", *arguments])
    assert result.exit_code != 0
    assert result.stdout == ""
    assert message in result.stderr


def test_render_audit_later_render_failure_has_no_output(
    runner: CliRunner, render_audit_project: Path
):
    (render_audit_project / "audits" / "minimum_id.sql").write_text(
        "AUDIT (name minimum_id); SELECT * FROM @this_model WHERE id <= @minimum;"
    )
    model_path = render_audit_project / "models" / "orders.sql"
    model_path.write_text(
        model_path.read_text().replace("minimum_id(minimum := 10)", "minimum_id()")
    )
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(render_audit_project),
            "render",
            "demo.orders",
            "--audit",
            "minimum_id",
            "--no-format",
        ],
    )
    assert result.exit_code != 0
    assert result.stdout == ""
    assert "minimum" in result.stderr


def test_render_audit_later_serialization_failure_has_no_output(
    runner: CliRunner, render_audit_project: Path, mocker
):
    invalid_query = mocker.Mock(spec=exp.Query)
    invalid_query.sql.side_effect = ValueError("cannot serialize second invocation")
    render_audit = Context.render_audit

    def render_audit_with_invalid_query(self, *args, **kwargs):
        return [render_audit(self, *args, **kwargs)[0], invalid_query]

    mocker.patch.object(
        Context, "render_audit", autospec=True, side_effect=render_audit_with_invalid_query
    )
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(render_audit_project),
            "render",
            "demo.orders",
            "--audit",
            "minimum_id",
            "--no-format",
        ],
    )
    assert result.exit_code != 0
    assert result.stdout == ""
    assert "second invocation" in result.stderr


@pytest.mark.parametrize("indent", [None, 2])
def test_render_audit_uses_owning_project_generator_options(
    runner: CliRunner, render_audit_project: Path, indent
):
    other = render_audit_project.with_name(render_audit_project.name + "_other")
    other.mkdir()
    create_example_project(other, template=ProjectTemplate.EMPTY)
    (other / "models" / "orders.sql").write_text(
        (render_audit_project / "models" / "orders.sql")
        .read_text()
        .replace("demo.orders", "other.orders")
    )
    (other / "audits").mkdir(exist_ok=True)
    (other / "audits" / "minimum_id.sql").write_text(
        (render_audit_project / "audits" / "minimum_id.sql").read_text()
    )
    config = other / "config.yaml"
    config.write_text(config.read_text() + "\nformat:\n  indent: 6\n")
    arguments = [
        "--paths",
        str(render_audit_project),
        "--paths",
        str(other),
        "render",
        "other.orders",
        "--audit",
        "minimum_id",
        "--no-format",
    ]
    if indent is not None:
        arguments.extend(["--indent", str(indent)])
    result = runner.invoke(cli, arguments)
    assert result.exit_code == 0, result.output
    assert f"FROM (\n{' ' * (indent or 6)}SELECT" in result.stdout
    assert len(parse_sql(result.stdout, read="duckdb")) == 2


def test_render_audit_labels_are_valid_comments(runner: CliRunner, render_audit_project: Path):
    name = "odd\n*/ SELECT 7; --"
    model_path = render_audit_project / "models" / "orders.sql"
    model_path.write_text(model_path.read_text().replace("minimum_id", f'"{name}"'))
    audit_path = render_audit_project / "audits" / "minimum_id.sql"
    audit_path.write_text(audit_path.read_text().replace("name minimum_id", f'name "{name}"'))
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(render_audit_project),
            "render",
            "demo.orders",
            "--audit",
            name,
            "--no-format",
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(parse_sql(result.stdout, read="duckdb")) == 2
    assert "-- Audit: odd */ select 7; --, invocation 1" in result.stdout


@pytest.mark.parametrize("output_dialect", [None, "duckdb"])
def test_render_audit_input_and_output_dialects(
    runner: CliRunner, render_audit_project: Path, output_dialect
):
    audit_path = render_audit_project / "audits" / "check_orders.sql"
    audit_path.write_text("""AUDIT (name check_orders, standalone TRUE, dialect spark);
        SELECT DATE_FORMAT(CAST('2026-11-10' AS DATE), 'yyyy-MM-dd') AS rendered_on;
    """)
    arguments = [
        "--paths",
        str(render_audit_project),
        "render",
        "--audit",
        "check_orders",
        "--no-format",
    ]
    if output_dialect is not None:
        arguments.extend(["--dialect", output_dialect])
    result = runner.invoke(cli, arguments)
    assert result.exit_code == 0, result.output
    (query,) = parse_sql(result.stdout, read=output_dialect or "spark")
    assert isinstance(query, exp.Query)
    assert ("STRFTIME" if output_dialect else "DATE_FORMAT") in result.stdout


@time_machine.travel(FREEZE_TIME)
def test_signals(runner: CliRunner, tmp_path: Path):
    create_example_project(tmp_path, template=ProjectTemplate.EMPTY)

    # Create signals module
    signals_dir = tmp_path / "signals"
    signals_dir.mkdir(exist_ok=True)

    # Create signal definitions
    (signals_dir / "signal.py").write_text(
        """from sqlmesh import signal
@signal()
def only_first_two_ready(batch):
    if len(batch) > 2:
        return batch[:2]
    return batch

@signal()
def none_ready(batch):
    return False
"""
    )

    # Create model with signals
    (tmp_path / "models" / "model_with_signals.sql").write_text(
        """MODEL (
  name sqlmesh_example.model_with_signals,
  kind INCREMENTAL_BY_TIME_RANGE (
    time_column ds
  ),
  start '2022-12-28',
  cron '@daily',
  signals [
    only_first_two_ready()
  ]
);

SELECT
  ds::DATE as ds,
  'test' as value
FROM VALUES
  ('2022-12-28'),
  ('2022-12-29'),
  ('2022-12-30'),
  ('2022-12-31'),
  ('2023-01-01')
AS t(ds)
WHERE ds::DATE BETWEEN @start_ds AND @end_ds
"""
    )

    # Create model with no ready intervals
    (tmp_path / "models" / "model_with_unready.sql").write_text(
        """MODEL (
  name sqlmesh_example.model_with_unready,
  kind INCREMENTAL_BY_TIME_RANGE (
    time_column ds
  ),
  start '2022-12-28',
  cron '@daily',
  signals [
    none_ready()
  ]
);

SELECT
  ds::DATE as ds,
  'unready' as value
FROM VALUES
  ('2022-12-28'),
  ('2022-12-29'),
  ('2022-12-30'),
  ('2022-12-31'),
  ('2023-01-01')
AS t(ds)
WHERE ds::DATE BETWEEN @start_ds AND @end_ds
"""
    )

    # Test 1: Normal plan flow with --no-prompts --auto-apply
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "plan",
            "--no-prompts",
            "--auto-apply",
        ],
    )
    assert result.exit_code == 0

    assert "Checking signals for sqlmesh_example.model_with_signals" in result.output
    assert "[1/1] only_first_two_ready" in result.output
    assert "Check: 2022-12-28 - 2022-12-31" in result.output
    assert "Some ready: 2022-12-28 - 2022-12-29" in result.output

    assert "Checking signals for sqlmesh_example.model_with_unready" in result.output
    assert "[1/1] none_ready" in result.output
    assert "None ready: no intervals" in result.output

    # Test 2: Run command with start and end dates
    result = runner.invoke(
        cli,
        [
            "--paths",
            str(tmp_path),
            "run",
            "--start",
            "2022-12-29",
            "--end",
            "2022-12-31",
        ],
    )
    assert result.exit_code == 0

    assert "Checking signals for sqlmesh_example.model_with_signals" in result.output
    assert "[1/1] only_first_two_ready" in result.output
    assert "Check: 2022-12-30 - 2022-12-31" in result.output
    assert "All ready: 2022-12-30 - 2022-12-31" in result.output

    assert "Checking signals for sqlmesh_example.model_with_unready" in result.output
    assert "[1/1] none_ready" in result.output
    assert "Check: 2022-12-29 - 2022-12-31" in result.output
    assert "None ready: no intervals" in result.output

    # Only one model was executed
    assert "100.0% • 1/1 • 0:00:00" in result.output

    rmtree(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)

    create_example_project(tmp_path)

    # Example project models have start dates, so there are no date prompts
    # for the `prod` environment.
    # Input: `y` to apply and backfill
    result = runner.invoke(
        cli, ["--log-file-dir", str(tmp_path), "--paths", str(tmp_path), "plan"], input="y\n"
    )
    assert_plan_success(result)

    assert "Checking signals" not in result.output


@pytest.mark.isolated
@time_machine.travel(FREEZE_TIME)
def test_format_leading_comma_default(runner: CliRunner, tmp_path: Path):
    """Test that format command respects leading_comma environment variable."""
    create_example_project(tmp_path, template=ProjectTemplate.EMPTY)

    # Create a SQL file with trailing comma format
    test_sql = tmp_path / "models" / "test_format.sql"
    test_sql.write_text("""MODEL (
  name sqlmesh_example.test_format,
  kind FULL
);

SELECT
  col1,
  col2,
  col3
FROM table1""")

    # Test 1: Default behavior (no env var set) - should not change the file
    result = runner.invoke(cli, ["--paths", str(tmp_path), "format", "--check"])
    assert result.exit_code == 0

    # Test 2: Set env var to true - should require reformatting to leading comma
    os.environ["SQLMESH__FORMAT__LEADING_COMMA"] = "true"
    try:
        result = runner.invoke(cli, ["--paths", str(tmp_path), "format", "--check"])
        # Should exit with 1 because formatting is needed
        assert result.exit_code == 1

        # Actually format the file
        result = runner.invoke(cli, ["--paths", str(tmp_path), "format"])
        assert result.exit_code == 0

        # Check that the file now has leading commas
        formatted_content = test_sql.read_text()
        assert ", col2" in formatted_content
        assert ", col3" in formatted_content

        # Now check should pass
        result = runner.invoke(cli, ["--paths", str(tmp_path), "format", "--check"])
        assert result.exit_code == 0
    finally:
        # Clean up env var
        del os.environ["SQLMESH__FORMAT__LEADING_COMMA"]

    # Test 3: Explicit command line flag overrides env var
    os.environ["SQLMESH__FORMAT__LEADING_COMMA"] = "false"
    try:
        # Write file with leading commas
        test_sql.write_text("""MODEL (
  name sqlmesh_example.test_format,
  kind FULL
);

SELECT
  col1
  , col2
  , col3
FROM table1""")

        # Check with --leading-comma flag (should pass)
        result = runner.invoke(
            cli,
            ["--paths", str(tmp_path), "format", "--check", "--leading-comma"],
        )
        assert result.exit_code == 0
    finally:
        del os.environ["SQLMESH__FORMAT__LEADING_COMMA"]


def _create_local_only_project(path: Path, project: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    create_example_project(path, template=ProjectTemplate.EMPTY)
    config_path = path / "config.yaml"
    existing = config_path.read_text(encoding="utf-8")
    config_path.write_text(f"project: {project}\n\n" + existing, encoding="utf-8")

    (path / "models" / "example.sql").write_text(
        f"MODEL(name {project}.example, dialect 'duckdb'); SELECT 1 AS col\n",
        encoding="utf-8",
    )


def _patch_state_access(mocker):
    return mocker.patch(
        "sqlmesh.core.state_sync.db.facade.EngineAdapterStateSync.get_versions",
        side_effect=RuntimeError("state should not be accessed"),
    )


def _setup_local_only_project(tmp_path, mocker):
    _create_local_only_project(tmp_path, "cli_test")
    return _patch_state_access(mocker)


def test_format_runs_without_state(runner: CliRunner, tmp_path: Path, mocker):
    mock = _setup_local_only_project(tmp_path, mocker)
    result = runner.invoke(cli, ["--paths", str(tmp_path), "format"])
    assert result.exit_code == 0, f"Format failed: {result.output}\nException: {result.exception}"
    mock.assert_not_called()


def test_format_runs_without_state_multi_repo_partial(runner: CliRunner, copy_to_temp_path, mocker):
    """Format one repo of a multi-repo project whose upstream models live only in prod state."""
    repo_2 = copy_to_temp_path("examples/multi")[0] / "repo_2"
    mock = _patch_state_access(mocker)

    result = runner.invoke(cli, ["--gateway", "memory", "--paths", str(repo_2), "format"])
    assert result.exit_code == 0, f"Format failed: {result.output}\nException: {result.exception}"
    mock.assert_not_called()


def test_lint_still_loads_state(runner: CliRunner, tmp_path: Path, mocker):
    """Guard that `lint` explicitly passes `load_state=True` and still reaches state sync."""
    mock = _setup_local_only_project(tmp_path, mocker)
    init_spy = mocker.spy(Context, "__init__")

    runner.invoke(cli, ["--paths", str(tmp_path), "lint"])

    assert init_spy.called, "Context was never constructed"
    for call in init_spy.call_args_list:
        assert "load_state" in call.kwargs, (
            "CLI didn't pass load_state= explicitly; missing kwarg defaults to True silently"
        )
        assert call.kwargs["load_state"] is True, (
            f"Context was constructed with load_state={call.kwargs['load_state']} for `lint`"
        )
    assert mock.called, "state-sync was never accessed during `lint`"


def test_lint_local_runs_without_state(runner: CliRunner, tmp_path: Path, mocker):
    mock = _setup_local_only_project(tmp_path, mocker)
    init_spy = mocker.spy(Context, "__init__")

    result = runner.invoke(cli, ["--paths", str(tmp_path), "lint", "--local"])

    assert result.exit_code == 0, f"Lint failed: {result.output}\nException: {result.exception}"
    assert init_spy.called, "Context was never constructed"
    for call in init_spy.call_args_list:
        assert "load_state" in call.kwargs, (
            "CLI didn't pass load_state= explicitly; missing kwarg defaults to True silently"
        )
        assert call.kwargs["load_state"] is False, (
            f"Context was constructed with load_state={call.kwargs['load_state']} for `lint --local`"
        )
    mock.assert_not_called()


def test_test_still_loads_state(runner: CliRunner, tmp_path: Path, mocker):
    """Guard that `test` explicitly passes `load_state=True` and still reaches state sync."""
    mock = _setup_local_only_project(tmp_path, mocker)
    init_spy = mocker.spy(Context, "__init__")

    runner.invoke(cli, ["--paths", str(tmp_path), "test"])

    assert init_spy.called, "Context was never constructed"
    for call in init_spy.call_args_list:
        assert "load_state" in call.kwargs, (
            "CLI didn't pass load_state= explicitly; missing kwarg defaults to True silently"
        )
        assert call.kwargs["load_state"] is True, (
            f"Context was constructed with load_state={call.kwargs['load_state']} for `test`"
        )
    assert mock.called, "state-sync was never accessed during `test`"


def test_test_local_runs_without_state(runner: CliRunner, tmp_path: Path, mocker):
    mock = _setup_local_only_project(tmp_path, mocker)
    init_spy = mocker.spy(Context, "__init__")

    result = runner.invoke(cli, ["--paths", str(tmp_path), "test", "--local"])

    assert result.exit_code == 0, f"Test failed: {result.output}\nException: {result.exception}"
    assert init_spy.called, "Context was never constructed"
    for call in init_spy.call_args_list:
        assert "load_state" in call.kwargs, (
            "CLI didn't pass load_state= explicitly; missing kwarg defaults to True silently"
        )
        assert call.kwargs["load_state"] is False, (
            f"Context was constructed with load_state={call.kwargs['load_state']} for `test --local`"
        )
    mock.assert_not_called()


def test_test_local_runs_without_state_multiple_paths(
    runner: CliRunner, tmp_path: Path, mocker
) -> None:
    """`--local` gating must hold for any number of --paths, matching `lint --local`."""
    project_a = tmp_path / "a"
    project_b = tmp_path / "b"
    _create_local_only_project(project_a, "proj_a")
    _create_local_only_project(project_b, "proj_b")
    mock = _patch_state_access(mocker)

    result = runner.invoke(
        cli, ["--paths", str(project_a), "--paths", str(project_b), "test", "--local"]
    )
    assert result.exit_code == 0, f"Test failed: {result.output}\nException: {result.exception}"
    mock.assert_not_called()


@pytest.mark.parametrize("command", ["format"])
def test_local_only_commands_skip_state_multiple_paths(
    runner: CliRunner, tmp_path: Path, mocker, command: str
):
    project_a = tmp_path / "a"
    project_b = tmp_path / "b"
    _create_local_only_project(project_a, "proj_a")
    _create_local_only_project(project_b, "proj_b")
    mock = _patch_state_access(mocker)

    result = runner.invoke(cli, ["--paths", str(project_a), "--paths", str(project_b), command])
    assert result.exit_code == 0, (
        f"{command} failed: {result.output}\nException: {result.exception}"
    )
    mock.assert_not_called()


def test_plan_still_loads_state(runner: CliRunner, tmp_path: Path, mocker):
    """Guard that `plan` explicitly passes `load_state=True` and still reaches state sync."""
    mock = _setup_local_only_project(tmp_path, mocker)
    init_spy = mocker.spy(Context, "__init__")

    runner.invoke(cli, ["--paths", str(tmp_path), "plan"], input="n\n")

    assert init_spy.called, "Context was never constructed"
    for call in init_spy.call_args_list:
        assert "load_state" in call.kwargs, (
            "CLI didn't pass load_state= explicitly; missing kwarg defaults to True silently"
        )
        assert call.kwargs["load_state"] is True, (
            f"Context was constructed with load_state={call.kwargs['load_state']} for `plan`"
        )
    assert mock.called, "state-sync was never accessed during `plan`"


def test_format_does_not_open_state_connection(
    runner: CliRunner, tmp_path: Path, mocker, monkeypatch
):
    """Format must not open a configured remote Postgres state connection when CI secrets are unset."""
    pytest.importorskip("psycopg2")

    for var in ("PG_HOST", "PG_USER", "PG_PASSWORD", "PG_DATABASE"):
        monkeypatch.delenv(var, raising=False)

    create_example_project(tmp_path, template=ProjectTemplate.EMPTY)
    (tmp_path / "config.yaml").write_text(
        """project: cli_test

gateways:
  prod:
    state_connection:
      type: postgres
      host: "{{ env_var('PG_HOST', 'postgres.internal.example.com') }}"
      port: 5432
      user: "{{ env_var('PG_USER') }}"
      password: "{{ env_var('PG_PASSWORD') }}"
      database: "{{ env_var('PG_DATABASE', 'sqlmesh_state') }}"
    connection:
      type: duckdb
      database: "warehouse.db"

default_gateway: prod

model_defaults:
  dialect: duckdb
""",
        encoding="utf-8",
    )
    (tmp_path / "models" / "example.sql").write_text(
        "MODEL(name local.example, dialect 'duckdb'); SELECT 1 AS col\n",
        encoding="utf-8",
    )

    mock = mocker.patch(
        "sqlmesh.core.state_sync.db.facade.EngineAdapterStateSync.get_versions",
        side_effect=RuntimeError("state should not be accessed"),
    )

    result = runner.invoke(cli, ["--paths", str(tmp_path), "format"])
    assert result.exit_code == 0, f"Format failed: {result.output}\nException: {result.exception}"
    mock.assert_not_called()


def test_test_accepts_model_paths(runner: CliRunner, tmp_path: Path) -> None:
    create_example_project(tmp_path)

    result = runner.invoke(
        cli, ["--paths", str(tmp_path), "test", str(tmp_path / "models" / "full_model.sql")]
    )
    assert result.exit_code == 0, f"Test failed: {result.output}\nException: {result.exception}"
    assert "Ran 1 test" in result.output


def test_test_unknown_path_fails(runner: CliRunner, tmp_path: Path) -> None:
    """A staged file that resolves to nothing must fail rather than silently run no tests."""
    create_example_project(tmp_path)

    result = runner.invoke(
        cli, ["--paths", str(tmp_path), "test", str(tmp_path / "models" / "nope.sql")]
    )
    assert result.exit_code != 0
    assert "is not a known model or test file" in result.output


def test_test_local_runs_project_unit_tests(runner: CliRunner, tmp_path: Path, mocker) -> None:
    """A real unit test from the project's YAML runs under `--local` without touching state."""
    create_example_project(tmp_path)
    mock = _patch_state_access(mocker)

    result = runner.invoke(cli, ["--paths", str(tmp_path), "test", "--local"])

    assert result.exit_code == 0, f"Test failed: {result.output}\nException: {result.exception}"
    assert "Successfully Ran 1 tests" in " ".join(result.output.split())
    mock.assert_not_called()


def test_test_local_does_not_open_state_connection(
    runner: CliRunner, tmp_path: Path, mocker, monkeypatch
) -> None:
    """`test --local` must not open a configured remote Postgres state connection."""
    pytest.importorskip("psycopg2")

    for var in ("PG_HOST", "PG_USER", "PG_PASSWORD", "PG_DATABASE"):
        monkeypatch.delenv(var, raising=False)

    create_example_project(tmp_path)
    (tmp_path / "config.yaml").write_text(
        """project: cli_test

gateways:
  prod:
    state_connection:
      type: postgres
      host: "{{ env_var('PG_HOST', 'postgres.internal.example.com') }}"
      port: 5432
      user: "{{ env_var('PG_USER') }}"
      password: "{{ env_var('PG_PASSWORD') }}"
      database: "{{ env_var('PG_DATABASE', 'sqlmesh_state') }}"
    connection:
      type: duckdb
      database: "warehouse.db"

default_gateway: prod

model_defaults:
  dialect: duckdb
""",
        encoding="utf-8",
    )

    mock = _patch_state_access(mocker)

    result = runner.invoke(cli, ["--paths", str(tmp_path), "test", "--local"])
    assert result.exit_code == 0, f"Test failed: {result.output}\nException: {result.exception}"
    mock.assert_not_called()


def test_test_local_multi_repo_partial(runner: CliRunner, copy_to_temp_path, mocker) -> None:
    """Run tests for one repo of a multi-repo project whose upstream models live only in state.

    Pins the behavioral difference against `lint --local`: a model that isn't loaded produces a
    warning and its test is skipped, rather than turning into an error.
    """
    repo_2 = copy_to_temp_path("examples/multi")[0] / "repo_2"

    # silver.c lives in repo_2 and its upstream bronze.a is supplied as a test input.
    (repo_2 / "tests" / "test_c.yaml").write_text(
        """test_silver_c:
  model: silver.c
  inputs:
    bronze.a:
      rows:
      - col_a: 1
      - col_a: 1
      - col_a: 2
  outputs:
    query:
      rows:
      - col_a: 1
      - col_a: 2
""",
        encoding="utf-8",
    )
    # bronze.a itself is defined in repo_1, so it is not loaded when only repo_2 is given.
    (repo_2 / "tests" / "test_a.yaml").write_text(
        """test_bronze_a:
  model: bronze.a
  outputs:
    query:
      rows:
      - col_a: 1
""",
        encoding="utf-8",
    )

    mock = _patch_state_access(mocker)
    args = ["--gateway", "memory", "--paths", str(repo_2), "test"]

    # Without --local the same run reaches the state backend.
    runner.invoke(cli, args)
    assert mock.called, "state-sync was never accessed during `test`"

    mock.reset_mock()

    result = runner.invoke(cli, [*args, "--local"])

    assert result.exit_code == 0, f"Test failed: {result.output}\nException: {result.exception}"
    # Console output wraps, so compare against whitespace-normalized text.
    output = " ".join(result.output.split())
    assert 'Model \'"memory"."bronze"."a"\' was not found' in output, (
        "the unloaded model should warn rather than fail"
    )
    assert "Successfully Ran 1 tests" in output, "the repo_2 test should still run"
    mock.assert_not_called()


def test_test_local_with_model_paths(runner: CliRunner, tmp_path: Path, mocker) -> None:
    """`--local` and model path selectors compose, which is the pre-commit hook case in #6020."""
    create_example_project(tmp_path)
    mock = _patch_state_access(mocker)

    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "test", "--local", str(tmp_path / "models" / "full_model.sql")],
    )

    assert result.exit_code == 0, f"Test failed: {result.output}\nException: {result.exception}"
    assert "Successfully Ran 1 tests" in " ".join(result.output.split())
    mock.assert_not_called()

    # An unresolvable path still fails loudly, without reaching state.
    result = runner.invoke(
        cli, ["--paths", str(tmp_path), "test", "--local", str(tmp_path / "models" / "nope.sql")]
    )
    assert result.exit_code != 0
    assert "is not a known model or test file" in result.output
    mock.assert_not_called()


def test_test_local_with_python_model_paths(runner: CliRunner, tmp_path: Path, mocker) -> None:
    """The `--local` + path-selector combination works for Python models too."""
    create_example_project(tmp_path)

    (tmp_path / "models" / "py_model.py").write_text(
        """
import pandas as pd  # noqa: TID253
from sqlmesh import model, ExecutionContext
import typing as t

@model(
  name="sqlmesh_example.py_model",
  columns={"id": "int"},
)
def execute(context: ExecutionContext, **kwargs: t.Any) -> pd.DataFrame:
  return pd.DataFrame([{"id": 1}])
""",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_py_model.yaml").write_text(
        """
test_py_model:
  model: sqlmesh_example.py_model
  outputs:
    query:
      rows:
      - id: 1
""",
        encoding="utf-8",
    )

    mock = _patch_state_access(mocker)

    result = runner.invoke(
        cli,
        ["--paths", str(tmp_path), "test", "--local", str(tmp_path / "models" / "py_model.py")],
    )

    assert result.exit_code == 0, f"Test failed: {result.output}\nException: {result.exception}"
    assert "Successfully Ran 1 tests" in " ".join(result.output.split())
    mock.assert_not_called()

    # A Python file that is not a model is still an error rather than a silent no-op.
    result = runner.invoke(
        cli, ["--paths", str(tmp_path), "test", "--local", str(tmp_path / "models" / "nope.py")]
    )
    assert result.exit_code != 0
    assert "is not a known model or test file" in result.output
    mock.assert_not_called()
