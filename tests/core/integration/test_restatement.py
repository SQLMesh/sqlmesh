from __future__ import annotations

import typing as t
import pandas as pd  # noqa: TID253
import pytest
from pathlib import Path
from sqlmesh.core.console import (
    MarkdownConsole,
    set_console,
    get_console,
    CaptureTerminalConsole,
)
import time_machine
from sqlglot import exp
import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import time
import queue

from sqlmesh.core import constants as c
from sqlmesh.core.config import (
    Config,
    GatewayConfig,
    ModelDefaultsConfig,
    DuckDBConnectionConfig,
    PlanConfig,
)
from sqlmesh.core.context import Context
from sqlmesh.core.model import (
    IncrementalByTimeRangeKind,
    IncrementalUnmanagedKind,
    SqlModel,
)
from sqlmesh.core.plan import SnapshotIntervals
from sqlmesh.core.snapshot import (
    Snapshot,
    SnapshotId,
)
from sqlmesh.utils.date import to_timestamp
from sqlmesh.utils.errors import (
    ConflictingPlanError,
    PlanError,
)
from sqlmesh.core.snapshot import SnapshotChangeCategory
from tests.core.integration.utils import add_projection_to_model, plan_choice

pytestmark = pytest.mark.slow


@time_machine.travel("2023-01-08 15:00:00 UTC")
def test_restatement_plan_ignores_changes(init_and_plan_context: t.Callable):
    context, plan = init_and_plan_context("examples/sushi")
    context.apply(plan)

    restated_snapshot = context.get_snapshot("sushi.top_waiters")

    # Simulate a change.
    model = context.get_model("sushi.waiter_revenue_by_day")
    context.upsert_model(add_projection_to_model(t.cast(SqlModel, model)))

    plan = context.plan_builder(restate_models=["sushi.top_waiters"]).build()
    assert plan.snapshots != context.snapshots

    assert not plan.directly_modified
    assert not plan.has_changes
    assert not plan.new_snapshots
    assert plan.requires_backfill
    assert plan.restatements == {
        restated_snapshot.snapshot_id: (to_timestamp("2023-01-01"), to_timestamp("2023-01-09"))
    }
    assert plan.missing_intervals == [
        SnapshotIntervals(
            snapshot_id=restated_snapshot.snapshot_id,
            intervals=[
                (to_timestamp("2023-01-01"), to_timestamp("2023-01-02")),
                (to_timestamp("2023-01-02"), to_timestamp("2023-01-03")),
                (to_timestamp("2023-01-03"), to_timestamp("2023-01-04")),
                (to_timestamp("2023-01-04"), to_timestamp("2023-01-05")),
                (to_timestamp("2023-01-05"), to_timestamp("2023-01-06")),
                (to_timestamp("2023-01-06"), to_timestamp("2023-01-07")),
                (to_timestamp("2023-01-07"), to_timestamp("2023-01-08")),
            ],
        )
    ]

    context.apply(plan)


@time_machine.travel("2023-01-08 15:00:00 UTC")
def test_prod_restatement_with_unbackfilled_dev_version(init_and_plan_context: t.Callable):
    """
    Scenario:
        Prod is built. A breaking change is planned to `dev` with `--skip-backfill`,
        so `dev` holds a different snapshot version with no interval rows. Prod is
        then restated.
    Outcome:
        RestatementStage tries to clear `dev` intervals for that other version, finds
        none in `_intervals`, and no-ops instead of crashing on an empty insert. Prod
        restatement still applies; the un-backfilled `dev` snapshot still has no
        intervals.
    """
    context, plan = init_and_plan_context("examples/sushi")
    context.apply(plan)

    prod_snapshot_id = context.get_snapshot("sushi.waiter_revenue_by_day").snapshot_id

    context.upsert_model(
        add_projection_to_model(t.cast(SqlModel, context.get_model("sushi.waiter_revenue_by_day")))
    )
    context.plan("dev", skip_backfill=True, auto_apply=True, no_prompts=True)

    dev_snapshot_id = context.get_snapshot("sushi.waiter_revenue_by_day").snapshot_id
    assert dev_snapshot_id != prod_snapshot_id
    assert not context.state_sync.get_snapshots([dev_snapshot_id])[dev_snapshot_id].intervals

    context.plan(
        restate_models=["sushi.waiter_revenue_by_day"],
        start="2023-01-07",
        end="2023-01-08",
        auto_apply=True,
        no_prompts=True,
    )

    assert not context.state_sync.get_snapshots([dev_snapshot_id])[dev_snapshot_id].intervals


@time_machine.travel("2023-01-08 15:00:00 UTC")
def test_restatement_plan_across_environments_snapshot_with_shared_version(
    init_and_plan_context: t.Callable,
):
    context, _ = init_and_plan_context("examples/sushi")

    # Change kind to incremental unmanaged
    model = context.get_model("sushi.waiter_revenue_by_day")
    previous_kind = model.kind.copy(update={"forward_only": True})
    assert isinstance(previous_kind, IncrementalByTimeRangeKind)

    model = model.copy(
        update={
            "kind": IncrementalUnmanagedKind(),
            "physical_version": "pinned_version_12345",
            "partitioned_by_": [exp.column("event_date")],
        }
    )
    context.upsert_model(model)
    context.plan("prod", auto_apply=True, no_prompts=True)

    # Make some change and deploy it to both dev and prod environments
    model = add_projection_to_model(t.cast(SqlModel, model))
    context.upsert_model(model)
    context.plan("dev_a", auto_apply=True, no_prompts=True)
    context.plan("prod", auto_apply=True, no_prompts=True)

    # Change the kind back to incremental by time range and deploy to prod
    model = model.copy(update={"kind": previous_kind})
    context.upsert_model(model)
    context.plan("prod", auto_apply=True, no_prompts=True)

    # Restate the model and verify that the interval hasn't been expanded because of the old snapshot
    # with the same version
    context.plan(
        restate_models=["sushi.waiter_revenue_by_day"],
        start="2023-01-06",
        end="2023-01-08",
        auto_apply=True,
        no_prompts=True,
    )

    assert (
        context.fetchdf(
            "SELECT COUNT(*) AS cnt FROM sushi.waiter_revenue_by_day WHERE one IS NOT NULL AND event_date < '2023-01-06'"
        )["cnt"][0]
        == 0
    )
    plan = context.plan_builder("prod").build()
    assert not plan.missing_intervals


def test_restatement_plan_hourly_with_downstream_daily_restates_correct_intervals(tmp_path: Path):
    model_a = """
    MODEL (
        name test.a,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01 00:00:00',
        cron '@hourly'
    );

    select account_id, ts from test.external_table;
    """

    model_b = """
    MODEL (
        name test.b,
        kind FULL,
        cron '@daily'
    );

    select account_id, ts from test.a;
    """

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    for path, defn in {"a.sql": model_a, "b.sql": model_b}.items():
        with open(models_dir / path, "w") as f:
            f.write(defn)

    config = Config(model_defaults=ModelDefaultsConfig(dialect="duckdb"))
    ctx = Context(paths=[tmp_path], config=config)

    engine_adapter = ctx.engine_adapter
    engine_adapter.create_schema("test")

    # source data
    df = pd.DataFrame(
        {
            "account_id": [1001, 1002, 1003, 1004],
            "ts": [
                "2024-01-01 00:30:00",
                "2024-01-01 01:30:00",
                "2024-01-01 02:30:00",
                "2024-01-02 00:30:00",
            ],
        }
    )
    columns_to_types = {
        "account_id": exp.DataType.build("int"),
        "ts": exp.DataType.build("timestamp"),
    }
    external_table = exp.table_(table="external_table", db="test", quoted=True)
    engine_adapter.create_table(table_name=external_table, target_columns_to_types=columns_to_types)
    engine_adapter.insert_append(
        table_name=external_table, query_or_df=df, target_columns_to_types=columns_to_types
    )

    # plan + apply
    ctx.plan(auto_apply=True, no_prompts=True)

    def _dates_in_table(table_name: str) -> t.List[str]:
        return [
            str(r[0]) for r in engine_adapter.fetchall(f"select ts from {table_name} order by ts")
        ]

    # verify initial state
    for tbl in ["test.a", "test.b"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-01 01:30:00",
            "2024-01-01 02:30:00",
            "2024-01-02 00:30:00",
        ]

    # restate A
    engine_adapter.execute("delete from test.external_table where ts = '2024-01-01 01:30:00'")
    ctx.plan(
        restate_models=["test.a"],
        start="2024-01-01 01:00:00",
        end="2024-01-01 02:00:00",
        auto_apply=True,
        no_prompts=True,
    )

    # verify result
    for tbl in ["test.a", "test.b"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-01 02:30:00",
            "2024-01-02 00:30:00",
        ], f"Table {tbl} wasnt cleared"

    # Put some data
    df = pd.DataFrame(
        {
            "account_id": [1001, 1002, 1003, 1004],
            "ts": [
                "2024-01-01 01:30:00",
                "2024-01-01 23:30:00",
                "2024-01-02 03:30:00",
                "2024-01-03 12:30:00",
            ],
        }
    )
    engine_adapter.replace_query(
        table_name=external_table, query_or_df=df, target_columns_to_types=columns_to_types
    )

    # Restate A across a day boundary with the expectation that two day intervals in B are affected
    ctx.plan(
        restate_models=["test.a"],
        start="2024-01-01 02:00:00",
        end="2024-01-02 04:00:00",
        auto_apply=True,
        no_prompts=True,
    )

    for tbl in ["test.a", "test.b"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",  # present already
            # "2024-01-01 02:30:00", #removed in last restatement
            "2024-01-01 23:30:00",  # added in last restatement
            "2024-01-02 03:30:00",  # added in last restatement
        ], f"Table {tbl} wasnt cleared"


def test_restatement_plan_respects_disable_restatements(tmp_path: Path):
    model_a = """
    MODEL (
        name test.a,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01',
        cron '@daily'
    );

    select account_id, ts from test.external_table;
    """

    model_b = """
    MODEL (
        name test.b,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts",
            disable_restatement true,
        ),
        start '2024-01-01',
        cron '@daily'
    );

    select account_id, ts from test.a;
    """

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    for path, defn in {"a.sql": model_a, "b.sql": model_b}.items():
        with open(models_dir / path, "w") as f:
            f.write(defn)

    config = Config(model_defaults=ModelDefaultsConfig(dialect="duckdb"))
    ctx = Context(paths=[tmp_path], config=config)

    engine_adapter = ctx.engine_adapter
    engine_adapter.create_schema("test")

    # source data
    df = pd.DataFrame(
        {
            "account_id": [1001, 1002, 1003, 1004],
            "ts": [
                "2024-01-01 00:30:00",
                "2024-01-01 01:30:00",
                "2024-01-01 02:30:00",
                "2024-01-02 00:30:00",
            ],
        }
    )
    columns_to_types = {
        "account_id": exp.DataType.build("int"),
        "ts": exp.DataType.build("timestamp"),
    }
    external_table = exp.table_(table="external_table", db="test", quoted=True)
    engine_adapter.create_table(table_name=external_table, target_columns_to_types=columns_to_types)
    engine_adapter.insert_append(
        table_name=external_table, query_or_df=df, target_columns_to_types=columns_to_types
    )

    # plan + apply
    ctx.plan(auto_apply=True, no_prompts=True)

    def _dates_in_table(table_name: str) -> t.List[str]:
        return [
            str(r[0]) for r in engine_adapter.fetchall(f"select ts from {table_name} order by ts")
        ]

    def get_snapshot_intervals(snapshot_id):
        return list(ctx.state_sync.get_snapshots([snapshot_id]).values())[0].intervals

    # verify initial state
    for tbl in ["test.a", "test.b"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-01 01:30:00",
            "2024-01-01 02:30:00",
            "2024-01-02 00:30:00",
        ]

    # restate A and expect b to be ignored
    starting_b_intervals = get_snapshot_intervals(ctx.snapshots['"memory"."test"."b"'].snapshot_id)
    engine_adapter.execute("delete from test.external_table where ts = '2024-01-01 01:30:00'")
    ctx.plan(
        restate_models=["test.a"],
        start="2024-01-01",
        end="2024-01-02",
        auto_apply=True,
        no_prompts=True,
    )

    # verify A was changed and not b
    assert _dates_in_table("test.a") == [
        "2024-01-01 00:30:00",
        "2024-01-01 02:30:00",
        "2024-01-02 00:30:00",
    ]
    assert _dates_in_table("test.b") == [
        "2024-01-01 00:30:00",
        "2024-01-01 01:30:00",
        "2024-01-01 02:30:00",
        "2024-01-02 00:30:00",
    ]

    # Verify B intervals were not touched
    b_intervals = get_snapshot_intervals(ctx.snapshots['"memory"."test"."b"'].snapshot_id)
    assert starting_b_intervals == b_intervals


def test_restatement_plan_clears_correct_intervals_across_environments(tmp_path: Path):
    model1 = """
    MODEL (
        name test.incremental_model,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "date"
        ),
        start '2024-01-01',
        cron '@daily'
    );

    select account_id, date from test.external_table;
    """

    model2 = """
    MODEL (
        name test.downstream_of_incremental,
        kind FULL
    );

    select account_id, date from test.incremental_model;
    """

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    with open(models_dir / "model1.sql", "w") as f:
        f.write(model1)

    with open(models_dir / "model2.sql", "w") as f:
        f.write(model2)

    config = Config(model_defaults=ModelDefaultsConfig(dialect="duckdb"))
    ctx = Context(paths=[tmp_path], config=config)

    engine_adapter = ctx.engine_adapter
    engine_adapter.create_schema("test")

    # source data
    df = pd.DataFrame(
        {
            "account_id": [1001, 1002, 1003, 1004, 1005],
            "name": ["foo", "bar", "baz", "bing", "bong"],
            "date": ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"],
        }
    )
    columns_to_types = {
        "account_id": exp.DataType.build("int"),
        "name": exp.DataType.build("varchar"),
        "date": exp.DataType.build("date"),
    }
    external_table = exp.table_(table="external_table", db="test", quoted=True)
    engine_adapter.create_table(table_name=external_table, target_columns_to_types=columns_to_types)
    engine_adapter.insert_append(
        table_name=external_table, query_or_df=df, target_columns_to_types=columns_to_types
    )

    # first, create the prod models
    ctx.plan(auto_apply=True, no_prompts=True)
    assert engine_adapter.fetchone("select count(*) from test.incremental_model") == (5,)
    assert engine_adapter.fetchone("select count(*) from test.downstream_of_incremental") == (5,)
    assert not engine_adapter.table_exists("test__dev.incremental_model")

    # then, make a dev version
    model1 = """
    MODEL (
        name test.incremental_model,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "date"
        ),
        start '2024-01-01',
        cron '@daily'
    );

    select 1 as account_id, date from test.external_table;
    """
    with open(models_dir / "model1.sql", "w") as f:
        f.write(model1)
    ctx.load()

    ctx.plan(environment="dev", auto_apply=True, no_prompts=True)
    assert engine_adapter.table_exists("test__dev.incremental_model")
    assert engine_adapter.fetchone("select count(*) from test__dev.incremental_model") == (5,)

    # drop some source data so when we restate the interval it essentially clears it which is easy to verify
    engine_adapter.execute("delete from test.external_table where date = '2024-01-01'")
    assert engine_adapter.fetchone("select count(*) from test.external_table") == (4,)

    # now, restate intervals in dev and verify prod is NOT affected
    ctx.plan(
        environment="dev",
        start="2024-01-01",
        end="2024-01-02",
        restate_models=["test.incremental_model"],
        auto_apply=True,
        no_prompts=True,
    )
    assert engine_adapter.fetchone("select count(*) from test.incremental_model") == (5,)
    assert engine_adapter.fetchone(
        "select count(*) from test.incremental_model where date = '2024-01-01'"
    ) == (1,)
    assert engine_adapter.fetchone("select count(*) from test__dev.incremental_model") == (4,)
    assert engine_adapter.fetchone(
        "select count(*) from test__dev.incremental_model where date = '2024-01-01'"
    ) == (0,)

    # prod still should not be affected by a run because the restatement only happened in dev
    ctx.run()
    assert engine_adapter.fetchone("select count(*) from test.incremental_model") == (5,)
    assert engine_adapter.fetchone(
        "select count(*) from test.incremental_model where date = '2024-01-01'"
    ) == (1,)

    # drop another interval from the source data
    engine_adapter.execute("delete from test.external_table where date = '2024-01-02'")

    # now, restate intervals in prod and verify that dev IS affected
    ctx.plan(
        start="2024-01-01",
        end="2024-01-03",
        restate_models=["test.incremental_model"],
        auto_apply=True,
        no_prompts=True,
    )
    assert engine_adapter.fetchone("select count(*) from test.incremental_model") == (3,)
    assert engine_adapter.fetchone(
        "select count(*) from test.incremental_model where date = '2024-01-01'"
    ) == (0,)
    assert engine_adapter.fetchone(
        "select count(*) from test.incremental_model where date = '2024-01-02'"
    ) == (0,)
    assert engine_adapter.fetchone(
        "select count(*) from test.incremental_model where date = '2024-01-03'"
    ) == (1,)

    # dev not affected yet until `sqlmesh run` is run
    assert engine_adapter.fetchone("select count(*) from test__dev.incremental_model") == (4,)
    assert engine_adapter.fetchone(
        "select count(*) from test__dev.incremental_model where date = '2024-01-01'"
    ) == (0,)
    assert engine_adapter.fetchone(
        "select count(*) from test__dev.incremental_model where date = '2024-01-02'"
    ) == (1,)
    assert engine_adapter.fetchone(
        "select count(*) from test__dev.incremental_model where date = '2024-01-03'"
    ) == (1,)

    # the restatement plan for prod should have cleared dev intervals too, which means this `sqlmesh run` re-runs 2024-01-01 and 2024-01-02
    ctx.run(environment="dev")
    assert engine_adapter.fetchone("select count(*) from test__dev.incremental_model") == (3,)
    assert engine_adapter.fetchone(
        "select count(*) from test__dev.incremental_model where date = '2024-01-01'"
    ) == (0,)
    assert engine_adapter.fetchone(
        "select count(*) from test__dev.incremental_model where date = '2024-01-02'"
    ) == (0,)
    assert engine_adapter.fetchone(
        "select count(*) from test__dev.incremental_model where date = '2024-01-03'"
    ) == (1,)

    # the downstream full model should always reflect whatever the incremental model is showing
    assert engine_adapter.fetchone("select count(*) from test.downstream_of_incremental") == (3,)
    assert engine_adapter.fetchone("select count(*) from test__dev.downstream_of_incremental") == (
        3,
    )


def test_prod_restatement_plan_clears_correct_intervals_in_derived_dev_tables(tmp_path: Path):
    """
    Scenario:
        I have models A[hourly] <- B[daily] <- C in prod
        I create dev and add 2 new models D and E so that my dev DAG looks like A <- B <- C <- D[daily] <- E
        I prod, I restate *one hour* of A
    Outcome:
        D and E should be restated in dev despite not being a part of prod
        since B and D are daily, the whole day should be restated even though only 1hr of the upstream model was restated
    """

    model_a = """
    MODEL (
        name test.a,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01 00:00:00',
        cron '@hourly'
    );

    select account_id, ts from test.external_table;
    """

    def _derived_full_model_def(name: str, upstream: str) -> str:
        return f"""
        MODEL (
            name test.{name},
            kind FULL
        );

        select account_id, ts from test.{upstream};
        """

    def _derived_incremental_model_def(name: str, upstream: str) -> str:
        return f"""
        MODEL (
            name test.{name},
            kind INCREMENTAL_BY_TIME_RANGE (
                time_column ts
            ),
            cron '@daily'
        );

        select account_id, ts from test.{upstream} where ts between @start_ts and @end_ts;
        """

    model_b = _derived_incremental_model_def("b", upstream="a")
    model_c = _derived_full_model_def("c", upstream="b")

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    for path, defn in {"a.sql": model_a, "b.sql": model_b, "c.sql": model_c}.items():
        with open(models_dir / path, "w") as f:
            f.write(defn)

    config = Config(model_defaults=ModelDefaultsConfig(dialect="duckdb"))
    ctx = Context(paths=[tmp_path], config=config)

    engine_adapter = ctx.engine_adapter
    engine_adapter.create_schema("test")

    # source data
    df = pd.DataFrame(
        {
            "account_id": [1001, 1002, 1003, 1004],
            "ts": [
                "2024-01-01 00:30:00",
                "2024-01-01 01:30:00",
                "2024-01-01 02:30:00",
                "2024-01-02 00:30:00",
            ],
        }
    )
    columns_to_types = {
        "account_id": exp.DataType.build("int"),
        "ts": exp.DataType.build("timestamp"),
    }
    external_table = exp.table_(table="external_table", db="test", quoted=True)
    engine_adapter.create_table(table_name=external_table, target_columns_to_types=columns_to_types)
    engine_adapter.insert_append(
        table_name=external_table, query_or_df=df, target_columns_to_types=columns_to_types
    )

    # plan + apply A, B, C in prod
    ctx.plan(auto_apply=True, no_prompts=True)

    # add D[daily], E in dev
    model_d = _derived_incremental_model_def("d", upstream="c")
    model_e = _derived_full_model_def("e", upstream="d")

    for path, defn in {
        "d.sql": model_d,
        "e.sql": model_e,
    }.items():
        with open(models_dir / path, "w") as f:
            f.write(defn)

    # plan + apply dev
    ctx.load()
    ctx.plan(environment="dev", auto_apply=True, no_prompts=True)

    def _dates_in_table(table_name: str) -> t.List[str]:
        return [
            str(r[0]) for r in engine_adapter.fetchall(f"select ts from {table_name} order by ts")
        ]

    # verify initial state
    for tbl in ["test.a", "test.b", "test.c", "test__dev.d", "test__dev.e"]:
        assert engine_adapter.table_exists(tbl)
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-01 01:30:00",
            "2024-01-01 02:30:00",
            "2024-01-02 00:30:00",
        ]

    for tbl in ["test.d", "test.e"]:
        assert not engine_adapter.table_exists(tbl)

    # restate A in prod
    engine_adapter.execute("delete from test.external_table where ts = '2024-01-01 01:30:00'")
    ctx.plan(
        restate_models=["test.a"],
        start="2024-01-01 01:00:00",
        end="2024-01-01 02:00:00",
        auto_apply=True,
        no_prompts=True,
    )

    # verify result
    for tbl in ["test.a", "test.b", "test.c"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-01 02:30:00",
            "2024-01-02 00:30:00",
        ], f"Table {tbl} wasnt cleared"

    # dev shouldnt have been affected yet
    for tbl in ["test__dev.d", "test__dev.e"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-01 01:30:00",
            "2024-01-01 02:30:00",
            "2024-01-02 00:30:00",
        ], f"Table {tbl} was prematurely cleared"

    # run dev to trigger the processing of the prod restatement
    ctx.run(environment="dev")

    # data should now be cleared from dev
    # note that D is a daily model, so clearing an hour interval from A should have triggered the full day in D
    for tbl in ["test__dev.d", "test__dev.e"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-01 02:30:00",
            "2024-01-02 00:30:00",
        ], f"Table {tbl} wasnt cleared"


def test_prod_restatement_plan_clears_unaligned_intervals_in_derived_dev_tables(tmp_path: Path):
    """
    Scenario:
        I have a model A[hourly] in prod
        I create dev and add a model B[daily]
        I prod, I restate *one hour* of A

    Outcome:
        The whole day for B should be restated. The restatement plan for prod has no hints about B's cadence because
        B only exists in dev and there are no other downstream models in prod that would cause the restatement intervals
        to be widened.

        Therefore, this test checks that SQLMesh does the right thing when an interval is partially cleared
    """

    model_a = """
    MODEL (
        name test.a,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01 00:00:00',
        cron '@hourly'
    );

    select account_id, ts from test.external_table;
    """

    model_b = """
        MODEL (
            name test.b,
            kind INCREMENTAL_BY_TIME_RANGE (
                time_column ts
            ),
            cron '@daily'
        );

        select account_id, ts from test.a where ts between @start_ts and @end_ts;
        """

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    with open(models_dir / "a.sql", "w") as f:
        f.write(model_a)

    config = Config(model_defaults=ModelDefaultsConfig(dialect="duckdb"))
    ctx = Context(paths=[tmp_path], config=config)

    engine_adapter = ctx.engine_adapter
    engine_adapter.create_schema("test")

    # source data
    df = pd.DataFrame(
        {
            "account_id": [1001, 1002, 1003, 1004],
            "ts": [
                "2024-01-01 00:30:00",
                "2024-01-01 01:30:00",
                "2024-01-01 02:30:00",
                "2024-01-02 00:30:00",
            ],
        }
    )
    columns_to_types = {
        "account_id": exp.DataType.build("int"),
        "ts": exp.DataType.build("timestamp"),
    }
    external_table = exp.table_(table="external_table", db="test", quoted=True)
    engine_adapter.create_table(table_name=external_table, target_columns_to_types=columns_to_types)
    engine_adapter.insert_append(
        table_name=external_table, query_or_df=df, target_columns_to_types=columns_to_types
    )

    # plan + apply A[hourly] in prod
    ctx.plan(auto_apply=True, no_prompts=True)

    # add B[daily] in dev
    with open(models_dir / "b.sql", "w") as f:
        f.write(model_b)

    # plan + apply dev
    ctx.load()
    ctx.plan(environment="dev", auto_apply=True, no_prompts=True)

    def _dates_in_table(table_name: str) -> t.List[str]:
        return [
            str(r[0]) for r in engine_adapter.fetchall(f"select ts from {table_name} order by ts")
        ]

    # verify initial state
    for tbl in ["test.a", "test__dev.b"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-01 01:30:00",
            "2024-01-01 02:30:00",
            "2024-01-02 00:30:00",
        ]

    # restate A in prod
    engine_adapter.execute("delete from test.external_table where ts = '2024-01-01 01:30:00'")
    ctx.plan(
        restate_models=["test.a"],
        start="2024-01-01 01:00:00",
        end="2024-01-01 02:00:00",
        auto_apply=True,
        no_prompts=True,
    )

    # verify result
    assert _dates_in_table("test.a") == [
        "2024-01-01 00:30:00",
        "2024-01-01 02:30:00",
        "2024-01-02 00:30:00",
    ]

    # dev shouldnt have been affected yet
    assert _dates_in_table("test__dev.b") == [
        "2024-01-01 00:30:00",
        "2024-01-01 01:30:00",
        "2024-01-01 02:30:00",
        "2024-01-02 00:30:00",
    ]

    # mess with A independently of SQLMesh to prove a whole day gets restated for B instead of just 1hr
    snapshot_table_name = ctx.table_name("test.a", "dev")
    engine_adapter.execute(
        f"delete from {snapshot_table_name} where cast(ts as date) == '2024-01-01'"
    )
    engine_adapter.execute(
        f"insert into {snapshot_table_name} (account_id, ts) values (1007, '2024-01-02 01:30:00')"
    )

    assert _dates_in_table("test.a") == ["2024-01-02 00:30:00", "2024-01-02 01:30:00"]

    # run dev to trigger the processing of the prod restatement
    ctx.run(environment="dev")

    # B should now have no data for 2024-01-01
    # To prove a single day was restated vs the whole model, it also shouldnt have the '2024-01-02 01:30:00' record
    assert _dates_in_table("test__dev.b") == ["2024-01-02 00:30:00"]


def test_prod_restatement_plan_causes_dev_intervals_to_be_processed_in_next_dev_plan(
    tmp_path: Path,
):
    """
    Scenario:
        I have a model A[hourly] in prod
        I create dev and add a model B[daily]
        I prod, I restate *one hour* of A
        In dev, I run a normal plan instead of a cadence run

    Outcome:
        The whole day for B should be restated as part of a normal plan
    """

    model_a = """
    MODEL (
        name test.a,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01 00:00:00',
        cron '@hourly'
    );

    select account_id, ts from test.external_table;
    """

    model_b = """
        MODEL (
            name test.b,
            kind INCREMENTAL_BY_TIME_RANGE (
                time_column ts
            ),
            cron '@daily'
        );

        select account_id, ts from test.a where ts between @start_ts and @end_ts;
        """

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    with open(models_dir / "a.sql", "w") as f:
        f.write(model_a)

    config = Config(model_defaults=ModelDefaultsConfig(dialect="duckdb"))
    ctx = Context(paths=[tmp_path], config=config)

    engine_adapter = ctx.engine_adapter
    engine_adapter.create_schema("test")

    # source data
    df = pd.DataFrame(
        {
            "account_id": [1001, 1002, 1003, 1004],
            "ts": [
                "2024-01-01 00:30:00",
                "2024-01-01 01:30:00",
                "2024-01-01 02:30:00",
                "2024-01-02 00:30:00",
            ],
        }
    )
    columns_to_types = {
        "account_id": exp.DataType.build("int"),
        "ts": exp.DataType.build("timestamp"),
    }
    external_table = exp.table_(table="external_table", db="test", quoted=True)
    engine_adapter.create_table(table_name=external_table, target_columns_to_types=columns_to_types)
    engine_adapter.insert_append(
        table_name=external_table, query_or_df=df, target_columns_to_types=columns_to_types
    )

    # plan + apply A[hourly] in prod
    ctx.plan(auto_apply=True, no_prompts=True)

    # add B[daily] in dev
    with open(models_dir / "b.sql", "w") as f:
        f.write(model_b)

    # plan + apply dev
    ctx.load()
    ctx.plan(environment="dev", auto_apply=True, no_prompts=True)

    def _dates_in_table(table_name: str) -> t.List[str]:
        return [
            str(r[0]) for r in engine_adapter.fetchall(f"select ts from {table_name} order by ts")
        ]

    # verify initial state
    for tbl in ["test.a", "test__dev.b"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-01 01:30:00",
            "2024-01-01 02:30:00",
            "2024-01-02 00:30:00",
        ]

    # restate A in prod
    engine_adapter.execute("delete from test.external_table where ts = '2024-01-01 01:30:00'")
    ctx.plan(
        restate_models=["test.a"],
        start="2024-01-01 01:00:00",
        end="2024-01-01 02:00:00",
        auto_apply=True,
        no_prompts=True,
    )

    # verify result
    assert _dates_in_table("test.a") == [
        "2024-01-01 00:30:00",
        "2024-01-01 02:30:00",
        "2024-01-02 00:30:00",
    ]

    # dev shouldnt have been affected yet
    assert _dates_in_table("test__dev.b") == [
        "2024-01-01 00:30:00",
        "2024-01-01 01:30:00",
        "2024-01-01 02:30:00",
        "2024-01-02 00:30:00",
    ]

    # plan dev which should trigger the missing intervals to get repopulated
    ctx.plan(environment="dev", auto_apply=True, no_prompts=True)

    # dev should have the restated data
    for tbl in ["test.a", "test__dev.b"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-01 02:30:00",
            "2024-01-02 00:30:00",
        ]


def test_prod_restatement_plan_causes_dev_intervals_to_be_widened_on_full_restatement_only_model(
    tmp_path,
):
    """
    Scenario:
        I have am INCREMENTAL_BY_TIME_RANGE model A[daily] in prod
        I create dev and add a INCREMENTAL_BY_UNIQUE_KEY model B (which supports full restatement only)
        I prod, I restate one day of A which should cause intervals in dev to be cleared (but not processed)
        In dev, I run a plan

    Outcome:
        In the dev plan, the entire model for B should be rebuilt because it does not support partial restatement
    """

    model_a = """
    MODEL (
        name test.a,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01 00:00:00',
        cron '@daily'
    );

    select account_id, ts from test.external_table where ts between @start_ts and @end_ts;
    """

    model_b = """
        MODEL (
            name test.b,
            kind INCREMENTAL_BY_UNIQUE_KEY (
                unique_key (account_id, ts)
            ),
            cron '@daily'
        );

        select account_id, ts from test.a where ts between @start_ts and @end_ts;
        """

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    with open(models_dir / "a.sql", "w") as f:
        f.write(model_a)

    config = Config(model_defaults=ModelDefaultsConfig(dialect="duckdb"))
    ctx = Context(paths=[tmp_path], config=config)

    engine_adapter = ctx.engine_adapter
    engine_adapter.create_schema("test")

    # source data
    df = pd.DataFrame(
        {
            "account_id": [1001, 1002, 1003, 1004],
            "ts": [
                "2024-01-01 00:30:00",
                "2024-01-02 01:30:00",
                "2024-01-03 02:30:00",
                "2024-01-04 00:30:00",
            ],
        }
    )
    columns_to_types = {
        "account_id": exp.DataType.build("int"),
        "ts": exp.DataType.build("timestamp"),
    }
    external_table = exp.table_(table="external_table", db="test", quoted=True)
    engine_adapter.create_table(table_name=external_table, target_columns_to_types=columns_to_types)
    engine_adapter.insert_append(
        table_name=external_table, query_or_df=df, target_columns_to_types=columns_to_types
    )

    # plan + apply A[daily] in prod
    ctx.plan(auto_apply=True)

    # add B[daily] in dev
    with open(models_dir / "b.sql", "w") as f:
        f.write(model_b)

    # plan + apply dev
    ctx.load()
    ctx.plan(environment="dev", auto_apply=True)

    def _dates_in_table(table_name: str) -> t.List[str]:
        return [
            str(r[0]) for r in engine_adapter.fetchall(f"select ts from {table_name} order by ts")
        ]

    # verify initial state
    for tbl in ["test.a", "test__dev.b"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-02 01:30:00",
            "2024-01-03 02:30:00",
            "2024-01-04 00:30:00",
        ]

    # restate A in prod
    engine_adapter.execute("delete from test.external_table where ts = '2024-01-02 01:30:00'")
    ctx.plan(
        restate_models=["test.a"],
        start="2024-01-02 00:00:00",
        end="2024-01-03 00:00:00",
        auto_apply=True,
        no_prompts=True,
    )

    # verify result
    assert _dates_in_table("test.a") == [
        "2024-01-01 00:30:00",
        "2024-01-03 02:30:00",
        "2024-01-04 00:30:00",
    ]

    # dev shouldnt have been affected yet
    assert _dates_in_table("test__dev.b") == [
        "2024-01-01 00:30:00",
        "2024-01-02 01:30:00",
        "2024-01-03 02:30:00",
        "2024-01-04 00:30:00",
    ]

    # plan dev which should trigger the missing intervals to get repopulated
    ctx.plan(environment="dev", auto_apply=True)

    # dev should have fully refreshed
    # this is proven by the fact that INCREMENTAL_BY_UNIQUE_KEY cant propagate deletes, so if the
    # model was not fully rebuilt, the deleted record would still be present
    for tbl in ["test.a", "test__dev.b"]:
        assert _dates_in_table(tbl) == [
            "2024-01-01 00:30:00",
            "2024-01-03 02:30:00",
            "2024-01-04 00:30:00",
        ]


def test_prod_restatement_plan_missing_model_in_dev(
    tmp_path: Path,
):
    """
    Scenario:
        I have a model B in prod but only model A in dev
        I restate B in prod

    Outcome:
        The A model should be ignore and the plan shouldn't fail
    """

    model_a = """
    MODEL (
        name test.a,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01 00:00:00',
        cron '@hourly'
    );

    select account_id, ts from test.external_table;
    """

    model_b = """
        MODEL (
            name test.b,
            kind INCREMENTAL_BY_TIME_RANGE (
                time_column ts
            ),
            cron '@daily'
        );

        select account_id, ts from test.external_table where ts between @start_ts and @end_ts;
        """

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    with open(models_dir / "a.sql", "w") as f:
        f.write(model_a)

    config = Config(model_defaults=ModelDefaultsConfig(dialect="duckdb"))
    ctx = Context(paths=[tmp_path], config=config)

    engine_adapter = ctx.engine_adapter
    engine_adapter.create_schema("test")

    # source data
    df = pd.DataFrame(
        {
            "account_id": [1001, 1002, 1003, 1004],
            "ts": [
                "2024-01-01 00:30:00",
                "2024-01-01 01:30:00",
                "2024-01-01 02:30:00",
                "2024-01-02 00:30:00",
            ],
        }
    )
    columns_to_types = {
        "account_id": exp.DataType.build("int"),
        "ts": exp.DataType.build("timestamp"),
    }
    external_table = exp.table_(table="external_table", db="test", quoted=True)
    engine_adapter.create_table(table_name=external_table, target_columns_to_types=columns_to_types)
    engine_adapter.insert_append(
        table_name=external_table, query_or_df=df, target_columns_to_types=columns_to_types
    )

    # plan + apply A[hourly] in dev
    ctx.plan("dev", auto_apply=True, no_prompts=True)

    # add B[daily] in prod and remove A
    with open(models_dir / "b.sql", "w") as f:
        f.write(model_b)
    Path(models_dir / "a.sql").unlink()

    # plan + apply dev
    ctx.load()
    ctx.plan(auto_apply=True, no_prompts=True)

    # restate B in prod
    ctx.plan(
        restate_models=["test.b"],
        start="2024-01-01",
        end="2024-01-02",
        auto_apply=True,
        no_prompts=True,
    )


def test_prod_restatement_plan_includes_related_unpromoted_snapshots(tmp_path: Path):
    """
    Scenario:
        - I have models A <- B in prod
        - I have models A <- B <- C in dev
        - Both B and C have gone through a few iterations in dev so multiple snapshot versions exist
          for them but not all of them are promoted / active
        - I restate A in prod

    Outcome:
        - Intervals should be cleared for all of the versions of B and C, regardless
          of if they are active in any particular environment, in case they ever get made
          active
    """

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    (models_dir / "a.sql").write_text("""
    MODEL (
        name test.a,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01 00:00:00',
        cron '@daily'
    );

    select 1 as a, now() as ts;
    """)

    (models_dir / "b.sql").write_text("""
    MODEL (
        name test.b,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01 00:00:00',
        cron '@daily'
    );

    select a, ts from test.a
    """)

    config = Config(model_defaults=ModelDefaultsConfig(dialect="duckdb", start="2024-01-01"))
    ctx = Context(paths=[tmp_path], config=config)

    def _all_snapshots() -> t.Dict[SnapshotId, Snapshot]:
        all_snapshot_ids = [
            SnapshotId(name=name, identifier=identifier)
            for (name, identifier) in ctx.state_sync.state_sync.engine_adapter.fetchall(  # type: ignore
                "select name, identifier from sqlmesh._snapshots"
            )
        ]
        return ctx.state_sync.get_snapshots(all_snapshot_ids)

    # plan + apply prod
    ctx.plan(environment="prod", auto_apply=True)
    assert len(_all_snapshots()) == 2

    # create dev with new version of B
    (models_dir / "b.sql").write_text("""
    MODEL (
        name test.b,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01 00:00:00',
        cron '@daily'
    );

    select a, ts, 'b dev 1' as change from test.a
    """)

    ctx.load()
    ctx.plan(environment="dev", auto_apply=True)
    assert len(_all_snapshots()) == 3

    # update B (new version) and create C
    (models_dir / "b.sql").write_text("""
    MODEL (
        name test.b,
        kind INCREMENTAL_BY_TIME_RANGE (
            time_column "ts"
        ),
        start '2024-01-01 00:00:00',
        cron '@daily'
    );

    select a, ts, 'b dev 2' as change from test.a
    """)

    (models_dir / "c.sql").write_text("""
    MODEL (
        name test.c,
        kind FULL,
        cron '@daily'
    );

    select *, 'c initial' as val from test.b
    """)

    ctx.load()
    ctx.plan(environment="dev", auto_apply=True)
    assert len(_all_snapshots()) == 5

    # update C (new version), create D (unrelated)
    (models_dir / "c.sql").write_text("""
    MODEL (
        name test.c,
        kind FULL,
        cron '@daily'
    );

    select *, 'c updated' as val from test.b
    """)

    (models_dir / "d.sql").write_text("""
    MODEL (
        name test.d,
        cron '@daily'
    );

    select 1 as unrelated
    """)

    ctx.load()
    ctx.plan(environment="dev", auto_apply=True)
    all_snapshots_prior_to_restatement = _all_snapshots()
    assert len(all_snapshots_prior_to_restatement) == 7

    def _snapshot_instances(lst: t.Dict[SnapshotId, Snapshot], name_match: str) -> t.List[Snapshot]:
        return [s for s_id, s in lst.items() if name_match in s_id.name]

    # verify initial state

    # 1 instance of A (prod)
    assert len(_snapshot_instances(all_snapshots_prior_to_restatement, '"a"')) == 1

    # 3 instances of B (original in prod + 2 updates in dev)
    assert len(_snapshot_instances(all_snapshots_prior_to_restatement, '"b"')) == 3

    # 2 instances of C (initial + update in dev)
    assert len(_snapshot_instances(all_snapshots_prior_to_restatement, '"c"')) == 2

    # 1 instance of D (initial - dev)
    assert len(_snapshot_instances(all_snapshots_prior_to_restatement, '"d"')) == 1

    # restate A in prod
    ctx.plan(environment="prod", restate_models=['"memory"."test"."a"'], auto_apply=True)

    all_snapshots_after_restatement = _all_snapshots()

    # All versions of B and C in dev should have had intervals cleared
    # D in dev should not be touched and A + B in prod shoud also not be touched
    a = _snapshot_instances(all_snapshots_after_restatement, '"a"')
    assert len(a) == 1

    b = _snapshot_instances(all_snapshots_after_restatement, '"b"')
    # the 1 B instance in prod should be populated and 2 in dev (1 active) should be cleared
    assert len(b) == 3
    assert len([s for s in b if not s.intervals]) == 2

    c = _snapshot_instances(all_snapshots_after_restatement, '"c"')
    # the 2 instances of C in dev (1 active) should be cleared
    assert len(c) == 2
    assert len([s for s in c if not s.intervals]) == 2

    d = _snapshot_instances(all_snapshots_after_restatement, '"d"')
    # D should not be touched since it's in no way downstream of A in prod
    assert len(d) == 1
    assert d[0].intervals


@time_machine.travel("2023-01-08 15:00:00 UTC")
def test_dev_restatement_of_prod_model(init_and_plan_context: t.Callable):
    context, plan = init_and_plan_context("examples/sushi")
    context.apply(plan)

    model = context.get_model("sushi.waiter_revenue_by_day")
    context.upsert_model(add_projection_to_model(t.cast(SqlModel, model)))

    context.plan("dev", auto_apply=True, no_prompts=True, skip_tests=True)

    restatement_plan = context.plan_builder("dev", restate_models=["*"]).build()
    assert set(restatement_plan.restatements) == {
        context.get_snapshot("sushi.waiter_revenue_by_day").snapshot_id,
        context.get_snapshot("sushi.top_waiters").snapshot_id,
    }


@time_machine.travel("2023-01-08 15:00:00 UTC")
def test_restatement_of_full_model_with_start(init_and_plan_context: t.Callable):
    context, plan = init_and_plan_context("examples/sushi")
    context.apply(plan)

    restatement_plan = context.plan(
        restate_models=["sushi.customers"],
        start="2023-01-07",
        auto_apply=True,
        no_prompts=True,
    )

    sushi_customer_interval = restatement_plan.restatements[
        context.get_snapshot("sushi.customers").snapshot_id
    ]
    assert sushi_customer_interval == (to_timestamp("2023-01-01"), to_timestamp("2023-01-09"))
    waiter_by_day_interval = restatement_plan.restatements[
        context.get_snapshot("sushi.waiter_as_customer_by_day").snapshot_id
    ]
    assert waiter_by_day_interval == (to_timestamp("2023-01-07"), to_timestamp("2023-01-08"))


@time_machine.travel("2023-01-08 15:00:00 UTC")
def test_restatement_should_not_override_environment_statements(init_and_plan_context: t.Callable):
    context, _ = init_and_plan_context("examples/sushi")
    context.config.before_all = ["SELECT 'test_before_all';", *context.config.before_all]
    context.load()

    context.plan("prod", auto_apply=True, no_prompts=True, skip_tests=True)

    prod_env_statements = context.state_reader.get_environment_statements(c.PROD)
    assert prod_env_statements[0].before_all[0] == "SELECT 'test_before_all';"

    context.plan(
        restate_models=["sushi.waiter_revenue_by_day"],
        start="2023-01-07",
        auto_apply=True,
        no_prompts=True,
    )

    prod_env_statements = context.state_reader.get_environment_statements(c.PROD)
    assert prod_env_statements[0].before_all[0] == "SELECT 'test_before_all';"


@time_machine.travel("2023-01-08 15:00:00 UTC")
def test_restatement_shouldnt_backfill_beyond_prod_intervals(init_and_plan_context: t.Callable):
    context, _ = init_and_plan_context("examples/sushi")

    model = context.get_model("sushi.top_waiters")
    context.upsert_model(SqlModel.parse_obj({**model.dict(), "cron": "@hourly"}))

    context.plan("prod", auto_apply=True, no_prompts=True, skip_tests=True)
    context.run()

    with time_machine.travel("2023-01-09 02:00:00 UTC"):
        # It's time to backfill the waiter_revenue_by_day model but it hasn't run yet
        restatement_plan = context.plan(
            restate_models=["sushi.waiter_revenue_by_day"],
            no_prompts=True,
            skip_tests=True,
        )
        intervals_by_id = {i.snapshot_id: i for i in restatement_plan.missing_intervals}
        # Make sure the intervals don't go beyond the prod intervals
        assert intervals_by_id[context.get_snapshot("sushi.top_waiters").snapshot_id].intervals[-1][
            1
        ] == to_timestamp("2023-01-08 15:00:00 UTC")
        assert intervals_by_id[
            context.get_snapshot("sushi.waiter_revenue_by_day").snapshot_id
        ].intervals[-1][1] == to_timestamp("2023-01-08 00:00:00 UTC")


def test_restatement_plan_interval_external_visibility(tmp_path: Path):
    """
    Scenario:
        - `prod` environment exists, models A <- B
        - `dev` environment created, models A <- B(dev) <- C (dev)
        - Restatement plan is triggered against `prod` for model A
        - During restatement, a new dev environment `dev_2` is created with a new version of B(dev_2)

    Outcome:
        - At no point are the prod_intervals considered "missing" from state for A
        - The intervals for B(dev) and C(dev) are cleared
        - The intervals for B(dev_2) are also cleared even though the environment didnt exist at the time the plan was started,
          because they are based on the data from a partially restated version of A
    """

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    lock_file_path = tmp_path / "test.lock"  # python model blocks while this file is present

    evaluation_lock_file_path = (
        tmp_path / "evaluation.lock"
    )  # python model creates this file if it's in the wait loop and deletes it once done

    # Note: to make execution block so we can test stuff, we use a Python model that blocks until it no longer detects the presence of a file
    (models_dir / "model_a.py").write_text(f"""
from sqlmesh.core.model import model
from sqlmesh.core.macros import MacroEvaluator

@model(
    "test.model_a",
    is_sql=True,
    kind="FULL"
)
def entrypoint(evaluator: MacroEvaluator) -> str:
    from pathlib import Path
    import time

    if evaluator.runtime_stage == 'evaluating':
        while True:
            if Path("{str(lock_file_path)}").exists():
                Path("{str(evaluation_lock_file_path)}").touch()
                print("lock exists; sleeping")
                time.sleep(2)
            else:
                Path("{str(evaluation_lock_file_path)}").unlink(missing_ok=True)
                break

    return "select 'model_a' as m"
""")

    (models_dir / "model_b.sql").write_text("""
    MODEL (
        name test.model_b,
        kind FULL
    );

    select a.m as m, 'model_b' as mb from test.model_a as a
    """)

    config = Config(
        gateways={
            "": GatewayConfig(
                connection=DuckDBConnectionConfig(database=str(tmp_path / "db.db")),
                state_connection=DuckDBConnectionConfig(database=str(tmp_path / "state.db")),
            )
        },
        model_defaults=ModelDefaultsConfig(dialect="duckdb", start="2024-01-01"),
    )
    ctx = Context(paths=[tmp_path], config=config)

    ctx.plan(environment="prod", auto_apply=True)

    assert len(ctx.snapshots) == 2
    assert all(s.intervals for s in ctx.snapshots.values())

    prod_model_a_snapshot_id = ctx.snapshots['"db"."test"."model_a"'].snapshot_id
    prod_model_b_snapshot_id = ctx.snapshots['"db"."test"."model_b"'].snapshot_id

    # dev models
    # new version of B
    (models_dir / "model_b.sql").write_text("""
    MODEL (
        name test.model_b,
        kind FULL
    );

    select a.m as m, 'model_b' as mb, 'dev' as dev_version from test.model_a as a
    """)

    # add C
    (models_dir / "model_c.sql").write_text("""
    MODEL (
        name test.model_c,
        kind FULL
    );

    select b.*, 'model_c' as mc from test.model_b as b
    """)

    ctx.load()
    ctx.plan(environment="dev", auto_apply=True)

    dev_model_b_snapshot_id = ctx.snapshots['"db"."test"."model_b"'].snapshot_id
    dev_model_c_snapshot_id = ctx.snapshots['"db"."test"."model_c"'].snapshot_id

    assert dev_model_b_snapshot_id != prod_model_b_snapshot_id

    # now, we restate A in prod but touch the lockfile so it hangs during evaluation
    # we also have to do it in its own thread due to the hang
    lock_file_path.touch()

    def _run_restatement_plan(tmp_path: Path, config: Config, q: queue.Queue):
        q.put("thread_started")

        # give this thread its own Context object to prevent segfaulting the Python interpreter
        restatement_ctx = Context(paths=[tmp_path], config=config)

        # dev2 not present before the restatement plan starts
        assert restatement_ctx.state_sync.get_environment("dev2") is None

        q.put("plan_started")
        plan = restatement_ctx.plan(
            environment="prod", restate_models=['"db"."test"."model_a"'], auto_apply=True
        )
        q.put("plan_completed")

        # dev2 was created during the restatement plan
        assert restatement_ctx.state_sync.get_environment("dev2") is not None

        return plan

    executor = ThreadPoolExecutor()
    q: queue.Queue = queue.Queue()
    restatement_plan_future = executor.submit(_run_restatement_plan, tmp_path, config, q)
    assert q.get() == "thread_started"

    try:
        if e := restatement_plan_future.exception(timeout=1):
            # abort early if the plan thread threw an exception
            raise e
    except TimeoutError:
        # that's ok, we dont actually expect the plan to have finished in 1 second
        pass

    # while that restatement is running, we can simulate another process and check that it sees no empty intervals
    assert q.get() == "plan_started"

    # dont check for potentially missing intervals until the plan is in the evaluation loop
    attempts = 0
    while not evaluation_lock_file_path.exists():
        time.sleep(2)
        attempts += 1
        if attempts > 10:
            raise ValueError("Gave up waiting for evaluation loop")

    ctx.clear_caches()  # get rid of the file cache so that data is re-fetched from state
    prod_models_from_state = ctx.state_sync.get_snapshots(
        snapshot_ids=[prod_model_a_snapshot_id, prod_model_b_snapshot_id]
    )

    # prod intervals should be present still
    assert all(m.intervals for m in prod_models_from_state.values())

    # so should dev intervals since prod restatement is still running
    assert all(m.intervals for m in ctx.snapshots.values())

    # now, lets create a new dev environment "dev2", while the prod restatement plan is still running,
    # that changes model_b while still being based on the original version of model_a
    (models_dir / "model_b.sql").write_text("""
    MODEL (
        name test.model_b,
        kind FULL
    );

    select a.m as m, 'model_b' as mb, 'dev2' as dev_version from test.model_a as a
    """)
    ctx.load()
    ctx.plan(environment="dev2", auto_apply=True)

    dev2_model_b_snapshot_id = ctx.snapshots['"db"."test"."model_b"'].snapshot_id
    assert dev2_model_b_snapshot_id != dev_model_b_snapshot_id
    assert dev2_model_b_snapshot_id != prod_model_b_snapshot_id

    # as at this point, everything still has intervals
    ctx.clear_caches()
    assert all(
        s.intervals
        for s in ctx.state_sync.get_snapshots(
            snapshot_ids=[
                prod_model_a_snapshot_id,
                prod_model_b_snapshot_id,
                dev_model_b_snapshot_id,
                dev_model_c_snapshot_id,
                dev2_model_b_snapshot_id,
            ]
        ).values()
    )

    # now, we finally let that restatement plan complete
    # first, verify it's still blocked where it should be
    assert not restatement_plan_future.done()

    lock_file_path.unlink()  # remove lock file, plan should be able to proceed now

    if e := restatement_plan_future.exception():  # blocks until future complete
        raise e

    assert restatement_plan_future.result()
    assert q.get() == "plan_completed"

    ctx.clear_caches()

    # check that intervals in prod are present
    assert all(
        s.intervals
        for s in ctx.state_sync.get_snapshots(
            snapshot_ids=[
                prod_model_a_snapshot_id,
                prod_model_b_snapshot_id,
            ]
        ).values()
    )

    # check that intervals in dev have been cleared, including the dev2 env that
    # was created after the restatement plan started
    assert all(
        not s.intervals
        for s in ctx.state_sync.get_snapshots(
            snapshot_ids=[
                dev_model_b_snapshot_id,
                dev_model_c_snapshot_id,
                dev2_model_b_snapshot_id,
            ]
        ).values()
    )

    executor.shutdown()


def test_restatement_plan_detects_prod_deployment_during_restatement(tmp_path: Path):
    """
    Scenario:
        - `prod` environment exists, model A
        - `dev` environment created, model A(dev)
        - Restatement plan is triggered against `prod` for model A
        - During restatement, someone else deploys A(dev) to prod, replacing the model that is currently being restated.

    Outcome:
        - The deployment plan for dev -> prod should succeed in deploying the new version of A
        - The prod restatement plan should fail with a ConflictingPlanError and warn about the model that got updated while undergoing restatement
        - The new version of A should have no intervals cleared. The user needs to rerun the restatement if the intervals should still be cleared
    """
    orig_console = get_console()
    console = CaptureTerminalConsole()
    set_console(console)

    models_dir = tmp_path / "models"
    models_dir.mkdir()

    lock_file_path = tmp_path / "test.lock"  # python model blocks while this file is present

    evaluation_lock_file_path = (
        tmp_path / "evaluation.lock"
    )  # python model creates this file if it's in the wait loop and deletes it once done

    # Note: to make execution block so we can test stuff, we use a Python model that blocks until it no longer detects the presence of a file
    (models_dir / "model_a.py").write_text(f"""
from sqlmesh.core.model import model
from sqlmesh.core.macros import MacroEvaluator

@model(
    "test.model_a",
    is_sql=True,
    kind="FULL"
)
def entrypoint(evaluator: MacroEvaluator) -> str:
    from pathlib import Path
    import time

    if evaluator.runtime_stage == 'evaluating':
        while True:
            if Path("{str(lock_file_path)}").exists():
                Path("{str(evaluation_lock_file_path)}").touch()
                print("lock exists; sleeping")
                time.sleep(2)
            else:
                Path("{str(evaluation_lock_file_path)}").unlink(missing_ok=True)
                break

    return "select 'model_a' as m"
""")

    config = Config(
        gateways={
            "": GatewayConfig(
                connection=DuckDBConnectionConfig(database=str(tmp_path / "db.db")),
                state_connection=DuckDBConnectionConfig(database=str(tmp_path / "state.db")),
            )
        },
        model_defaults=ModelDefaultsConfig(dialect="duckdb", start="2024-01-01"),
    )
    ctx = Context(paths=[tmp_path], config=config)

    # create prod
    ctx.plan(environment="prod", auto_apply=True)
    original_prod = ctx.state_sync.get_environment("prod")
    assert original_prod

    # update model_a for dev
    (models_dir / "model_a.py").unlink()
    (models_dir / "model_a.sql").write_text("""
    MODEL (
        name test.model_a,
        kind FULL
    );

    select 1 as changed
    """)

    # create dev
    ctx.load()
    plan = ctx.plan(environment="dev", auto_apply=True)
    assert len(plan.modified_snapshots) == 1
    new_model_a_snapshot_id = list(plan.modified_snapshots)[0]

    # now, trigger a prod restatement plan in a different thread and block it to simulate a long restatement
    thread_console = None

    def _run_restatement_plan(tmp_path: Path, config: Config, q: queue.Queue):
        nonlocal thread_console
        q.put("thread_started")

        # Give this thread its own markdown console to avoid Rich LiveError
        thread_console = MarkdownConsole()
        set_console(thread_console)

        # give this thread its own Context object to prevent segfaulting the Python interpreter
        restatement_ctx = Context(paths=[tmp_path], config=config)

        # ensure dev is present before the restatement plan starts
        assert restatement_ctx.state_sync.get_environment("dev") is not None

        expected_error = None
        try:
            restatement_ctx.plan(
                environment="prod", restate_models=['"db"."test"."model_a"'], auto_apply=True
            )
        except ConflictingPlanError as e:
            expected_error = e

        q.put("plan_completed")
        return expected_error

    executor = ThreadPoolExecutor()
    q: queue.Queue = queue.Queue()
    lock_file_path.touch()

    restatement_plan_future = executor.submit(_run_restatement_plan, tmp_path, config, q)
    restatement_plan_future.add_done_callback(lambda _: executor.shutdown())

    assert q.get() == "thread_started"

    # wait until the original model is blocked inside the restatement's evaluation
    deadline = time.monotonic() + 30
    while not evaluation_lock_file_path.exists():
        if restatement_plan_future.done():
            if e := restatement_plan_future.exception():
                raise e
            raise AssertionError("Restatement plan finished before it blocked on the model")
        assert time.monotonic() < deadline, "Restatement plan never entered the evaluation lock"
        time.sleep(0.1)

    # ok, now the prod restatement plan is running, let's deploy dev to prod
    ctx.plan(environment="prod", auto_apply=True)

    new_prod = ctx.state_sync.get_environment("prod")
    assert new_prod
    assert new_prod.plan_id != original_prod.plan_id
    assert new_prod.previous_plan_id == original_prod.plan_id

    # new prod is deployed but restatement plan is still running
    assert not restatement_plan_future.done()

    # allow restatement plan to complete
    lock_file_path.unlink()

    plan_error = restatement_plan_future.result()
    assert isinstance(plan_error, ConflictingPlanError)
    assert "please re-apply your plan" in repr(plan_error).lower()

    output = " ".join(re.split("\\s+", thread_console.captured_output, flags=re.UNICODE))  # type: ignore
    assert (
        f"The following models had new versions deployed while data was being restated: └── test.model_a"
        in output
    )

    # check that no intervals have been cleared from the model_a currently in prod
    model_a = ctx.state_sync.get_snapshots(snapshot_ids=[new_model_a_snapshot_id])[
        new_model_a_snapshot_id
    ]
    assert isinstance(model_a.node, SqlModel)
    assert model_a.node.render_query_or_raise().sql() == 'SELECT 1 AS "changed"'
    assert len(model_a.intervals)

    set_console(orig_console)


@time_machine.travel("2023-01-08 15:00:00 UTC")
def test_restatement_plan_outside_parent_date_range(init_and_plan_context: t.Callable):
    context, _ = init_and_plan_context("examples/sushi")

    context.upsert_model("sushi.items", start="2023-01-06")
    context.upsert_model("sushi.orders", start="2023-01-06")
    # One of the parents should derive the start from its own parents for the issue
    # to reproduce
    context.upsert_model("sushi.order_items", start=None)
    context.upsert_model("sushi.waiter_revenue_by_day", start="2023-01-01", audits=[])

    context.plan("prod", auto_apply=True, no_prompts=True, skip_tests=True)

    restated_snapshot = context.get_snapshot("sushi.waiter_revenue_by_day")
    downstream_snapshot = context.get_snapshot("sushi.top_waiters")

    plan = context.plan_builder(
        restate_models=["sushi.waiter_revenue_by_day"],
        start="2023-01-01",
        end="2023-01-01",
        min_intervals=0,
    ).build()
    assert plan.snapshots != context.snapshots

    assert plan.requires_backfill
    assert plan.restatements == {
        restated_snapshot.snapshot_id: (to_timestamp("2023-01-01"), to_timestamp("2023-01-02")),
        downstream_snapshot.snapshot_id: (to_timestamp("2023-01-01"), to_timestamp("2023-01-09")),
    }
    assert plan.missing_intervals == [
        SnapshotIntervals(
            snapshot_id=downstream_snapshot.snapshot_id,
            intervals=[
                (to_timestamp("2023-01-01"), to_timestamp("2023-01-02")),
                (to_timestamp("2023-01-02"), to_timestamp("2023-01-03")),
                (to_timestamp("2023-01-03"), to_timestamp("2023-01-04")),
                (to_timestamp("2023-01-04"), to_timestamp("2023-01-05")),
                (to_timestamp("2023-01-05"), to_timestamp("2023-01-06")),
                (to_timestamp("2023-01-06"), to_timestamp("2023-01-07")),
                (to_timestamp("2023-01-07"), to_timestamp("2023-01-08")),
            ],
        ),
        SnapshotIntervals(
            snapshot_id=restated_snapshot.snapshot_id,
            intervals=[
                (to_timestamp("2023-01-01"), to_timestamp("2023-01-02")),
            ],
        ),
    ]

    context.apply(plan)


def _write_full_model(models_dir: Path, name: str, query: str) -> None:
    (models_dir / f"{name}.sql").write_text(f"MODEL (name test.{name}, kind FULL);\n{query};\n")


def _restatement_context_with_deployed_a_and_b(tmp_path: Path) -> t.Tuple[Context, Path]:
    """Deploys `a`, `b` (reads `a`) and an unrelated `other` to prod."""
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    _write_full_model(models_dir, "a", "SELECT 1 AS x")
    _write_full_model(models_dir, "b", "SELECT x FROM test.a")
    _write_full_model(models_dir, "other", "SELECT 1 AS x")

    config = Config(model_defaults=ModelDefaultsConfig(dialect="duckdb"))
    context = Context(paths=tmp_path, config=config)
    context.plan(auto_apply=True, no_prompts=True)
    return context, models_dir


@pytest.mark.parametrize(
    "selection, expected",
    [
        ("+test.a", {'"memory"."test"."a"', '"memory"."test"."b"'}),
        ("test.other+", {'"memory"."test"."other"'}),
    ],
)
def test_restatement_selection_ignores_local_dependency_cycle(
    tmp_path: Path, selection: str, expected: t.Set[str]
):
    """
    Locally deleting `b` and making `a` read `b` is cyclic only when local and deployed
    definitions are merged. Restatement selection must use the deployed graph, so it neither
    crashes on `+a` nor on a downstream selection of an unrelated model.
    """
    context, models_dir = _restatement_context_with_deployed_a_and_b(tmp_path)

    (models_dir / "b.sql").unlink()
    _write_full_model(models_dir, "a", "SELECT x FROM test.b")
    context.load()

    plan = context.plan_builder(restate_models=[selection]).build()

    restated = {snapshot_id.name for snapshot_id in plan.restatements}
    assert restated == expected


def test_restatement_downstream_selection_excludes_undeployed_local_model(tmp_path: Path):
    """
    A new local model that reads a deployed model is not in the target environment, so a
    downstream restatement selection (`b+`) must not select it or fail with "Model does not exist".
    """
    context, models_dir = _restatement_context_with_deployed_a_and_b(tmp_path)

    _write_full_model(models_dir, "c", "SELECT x FROM test.b")
    context.load()

    plan = context.plan_builder(restate_models=["test.b+"]).build()

    restated = {snapshot_id.name for snapshot_id in plan.restatements}
    assert restated == {'"memory"."test"."b"'}


def test_restatement_upstream_selection_follows_deployed_parent(tmp_path: Path):
    """
    Locally `b` no longer reads `a`, but the deployed `b` does. Restating `+b` must still select
    the deployed parent `a`; the downstream restatement cascade never adds parents.
    """
    context, models_dir = _restatement_context_with_deployed_a_and_b(tmp_path)

    _write_full_model(models_dir, "b", "SELECT 1 AS x")
    context.load()

    plan = context.plan_builder(restate_models=["+test.b"]).build()

    restated = {snapshot_id.name for snapshot_id in plan.restatements}
    assert restated == {'"memory"."test"."a"', '"memory"."test"."b"'}


# --- Start extension (#4837): moving a model's `start` earlier must refresh downstream intervals ---


_EXTENSION_NOW = "2023-01-04 12:00:00 UTC"


def _extension_model(
    name: str,
    source: str,
    start: str,
    *,
    kind: str = "INCREMENTAL_BY_TIME_RANGE (time_column ds)",
    cron: str = "@daily",
    extra_columns: str = "",
    query: t.Optional[str] = None,
) -> str:
    query = query or f"SELECT ds::DATE AS ds{extra_columns} FROM {source}"
    if "FULL" not in kind:
        query += " WHERE ds BETWEEN @start_ds AND @end_ds"
    return f"MODEL (name s.{name}, kind {kind}, start '{start}', cron '{cron}');\n{query}"


class _ExtensionProject:
    """A scratch project of models reading from `s.src` that can be rewritten between plans."""

    def __init__(self, tmp_path: Path, models: t.Dict[str, str]) -> None:
        self.models_dir = tmp_path / "models"
        self.models_dir.mkdir()
        self.write(models)
        config = Config(
            model_defaults=ModelDefaultsConfig(dialect="duckdb"),
            default_connection=DuckDBConnectionConfig(),
        )
        self.context = Context(paths=[tmp_path], config=config)
        adapter = self.context.engine_adapter
        adapter.create_schema("s")
        adapter.execute(
            "CREATE TABLE s.src AS SELECT range::DATE AS ds FROM "
            "range(DATE '2022-12-25', DATE '2023-01-06', INTERVAL 1 DAY)"
        )

    def write(self, models: t.Dict[str, str]) -> None:
        for name, definition in models.items():
            (self.models_dir / f"{name}.sql").write_text(definition)

    def update(self, models: t.Dict[str, str]) -> None:
        self.write(models)
        self.context.load()

    def ds(self, table: str) -> t.List[str]:
        rows = self.context.engine_adapter.fetchall(f"SELECT ds FROM {table} ORDER BY ds")
        return [str(r[0]) for r in rows]


@pytest.fixture
def capture_console() -> t.Iterator[CaptureTerminalConsole]:
    original = get_console()
    console = CaptureTerminalConsole()
    set_console(console)
    yield console
    set_console(original)


def _chain(a_start: str, b_start: str = "2020-01-01", c_start: str = "2023-01-02", **b_kwargs):
    return {
        "a": _extension_model("a", "s.src", a_start),
        "b": _extension_model("b", "s.a", b_start, **b_kwargs),
        "c": _extension_model("c", "s.b", c_start),
    }


@time_machine.travel(_EXTENSION_NOW, tick=False)
@pytest.mark.parametrize(
    "c_start_before, c_start_after", [("2023-01-02", "2023-01-01"), ("2020-01-01", "2020-01-01")]
)
def test_start_extension_refreshes_downstream_intervals(
    tmp_path: Path, c_start_before: str, c_start_after: str
):
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start=c_start_before))
    project.context.plan(auto_apply=True, no_prompts=True)
    for table in ("a", "b", "c"):
        assert project.ds(f"s.{table}") == ["2023-01-02", "2023-01-03"]

    project.update(_chain("2023-01-01", c_start=c_start_after))
    plan = project.context.plan(auto_apply=True, no_prompts=True)

    # b (and c, if its history already covers the range) are restated for the added range only.
    restated = {s_id.name: interval for s_id, interval in plan.restatements.items()}
    day = (to_timestamp("2023-01-01"), to_timestamp("2023-01-02"))
    assert restated['"memory"."s"."b"'] == day
    for table in ("a", "b", "c"):
        assert project.ds(f"s.{table}") == ["2023-01-01", "2023-01-02", "2023-01-03"], table

    # Nothing is left to do.
    assert not project.context.plan_builder().build().requires_backfill


@time_machine.travel("2023-01-02 12:00:00 UTC", tick=False)
def test_start_extension_restates_whole_coarser_downstream_interval(tmp_path: Path):
    hourly_a = (
        "MODEL (name s.a, kind INCREMENTAL_BY_TIME_RANGE (time_column ts), start '{start}', "
        "cron '@hourly');\nSELECT ts FROM s.hours WHERE ts BETWEEN @start_ts AND @end_ts"
    )
    daily_b = (
        "MODEL (name s.b, kind INCREMENTAL_BY_TIME_RANGE (time_column ds), start '2023-01-01', "
        "cron '@daily');\nSELECT ts::DATE AS ds, count(*) AS n FROM s.a "
        "WHERE ts BETWEEN @start_ts AND @end_ts GROUP BY 1"
    )
    project = _ExtensionProject(
        tmp_path, {"a": hourly_a.format(start="2023-01-01 06:00:00"), "b": daily_b}
    )
    project.context.engine_adapter.execute(
        "CREATE TABLE s.hours AS SELECT range AS ts FROM "
        "range(TIMESTAMP '2023-01-01 00:00:00', TIMESTAMP '2023-01-02 12:00:00', INTERVAL 1 HOUR)"
    )
    project.context.plan(auto_apply=True, no_prompts=True)
    count = "SELECT n FROM s.b WHERE ds = '2023-01-01'"
    assert project.context.engine_adapter.fetchone(count) == (18,)

    project.update({"a": hourly_a.format(start="2023-01-01 00:00:00")})
    plan = project.context.plan(auto_apply=True, no_prompts=True)

    assert list(plan.restatements.values()) == [
        (to_timestamp("2023-01-01"), to_timestamp("2023-01-02"))
    ]
    assert project.context.engine_adapter.fetchone(count) == (24,)


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_rebuilds_full_downstream_model(tmp_path: Path):
    models = {
        "a": _extension_model("a", "s.src", "2023-01-02"),
        "b": _extension_model("b", "s.a", "2023-01-01", kind="FULL"),
    }
    project = _ExtensionProject(tmp_path, models)
    project.context.plan(auto_apply=True, no_prompts=True)
    assert project.ds("s.b") == ["2023-01-02", "2023-01-03"]

    project.update({"a": _extension_model("a", "s.src", "2023-01-01")})
    plan = project.context.plan(auto_apply=True, no_prompts=True)

    assert len(plan.restatements) == 1
    assert project.ds("s.b") == ["2023-01-01", "2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_skips_downstream_with_disabled_restatement(
    tmp_path: Path, capture_console: CaptureTerminalConsole
):
    kind = "INCREMENTAL_BY_TIME_RANGE (time_column ds, disable_restatement true)"
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", kind=kind))
    project.context.plan(auto_apply=True, no_prompts=True)

    project.update(_chain("2023-01-01", kind=kind))
    plan = project.context.plan(auto_apply=True, no_prompts=True)

    assert not plan.restatements
    assert "Restatement is disabled for this model" in capture_console.captured_warnings
    assert project.ds("s.a") == ["2023-01-01", "2023-01-02", "2023-01-03"]
    assert project.ds("s.b") == ["2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_with_non_breaking_change_restates_extension_only(tmp_path: Path):
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start="2020-01-01"))
    project.context.plan(auto_apply=True, no_prompts=True)

    # Add a column to `a` (non-breaking) and move its start earlier.
    project.update({"a": _extension_model("a", "s.src", "2023-01-01", extra_columns=", 1 AS one")})
    plan_builder = project.context.plan_builder(no_auto_categorization=True)
    plan_choice(plan_builder, SnapshotChangeCategory.NON_BREAKING)
    plan = plan_builder.build()
    project.context.apply(plan)

    day = (to_timestamp("2023-01-01"), to_timestamp("2023-01-02"))
    assert {s_id.name: i for s_id, i in plan.restatements.items()} == {
        '"memory"."s"."b"': day,
        '"memory"."s"."c"': day,
    }
    for table in ("a", "b", "c"):
        assert project.ds(f"s.{table}") == ["2023-01-01", "2023-01-02", "2023-01-03"], table


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_with_breaking_change_needs_no_restatement(tmp_path: Path):
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start="2020-01-01"))
    project.context.plan(auto_apply=True, no_prompts=True)

    project.update({"a": _extension_model("a", "s.src", "2023-01-01", extra_columns=", 1 AS one")})
    plan_builder = project.context.plan_builder(no_auto_categorization=True)
    plan_choice(plan_builder, SnapshotChangeCategory.BREAKING)
    plan = plan_builder.build()
    project.context.apply(plan)

    assert not plan.restatements
    for table in ("a", "b", "c"):
        assert project.ds(f"s.{table}") == ["2023-01-01", "2023-01-02", "2023-01-03"], table


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_moved_later_does_not_restate(tmp_path: Path):
    project = _ExtensionProject(tmp_path, _chain("2023-01-01"))
    project.context.plan(auto_apply=True, no_prompts=True)

    project.update(_chain("2023-01-02"))
    plan = project.context.plan(auto_apply=True, no_prompts=True)
    assert not plan.restatements


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_with_select_model_warns_about_stale_models(
    tmp_path: Path, capture_console: CaptureTerminalConsole
):
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start="2020-01-01"))
    project.context.plan(auto_apply=True, no_prompts=True)

    project.update(_chain("2023-01-01", c_start="2020-01-01"))
    plan = project.context.plan(select_models=["s.a"], auto_apply=True, no_prompts=True)

    assert not plan.restatements
    warnings = capture_console.captured_warnings
    assert '"memory"."s"."b"' in warnings and "--restate-model" in warnings
    assert project.ds("s.b") == ["2023-01-02", "2023-01-03"]

    # Following the advice from the warning fixes the downstream data.
    project.context.plan(
        restate_models=["s.b"],
        start="2023-01-01",
        end="2023-01-01",
        auto_apply=True,
        no_prompts=True,
    )
    assert project.ds("s.b") == ["2023-01-01", "2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_clears_intervals_of_derived_dev_versions(tmp_path: Path):
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start="2020-01-01"))
    context = project.context
    context.plan(auto_apply=True, no_prompts=True)

    # dev gets its own version of b, which has the (soon to be stale) intervals of its own.
    project.update(_chain("2023-01-02", c_start="2020-01-01", extra_columns=", 1 AS one"))
    context.plan("dev", auto_apply=True, no_prompts=True)
    dev_b = context.get_snapshot("s.b")
    assert dev_b is not None
    assert dev_b.intervals

    # Back to prod's version of b, with the extended start of a.
    project.update(_chain("2023-01-01", c_start="2020-01-01"))
    context.plan("prod", auto_apply=True, no_prompts=True)

    day = (to_timestamp("2023-01-01"), to_timestamp("2023-01-02"))
    state_b = context.state_sync.get_snapshots([dev_b.snapshot_id])[dev_b.snapshot_id]
    assert not any(start <= day[0] and day[1] <= end for start, end in state_b.intervals)


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_is_explained_in_plan_output(
    tmp_path: Path, capture_console: CaptureTerminalConsole
):
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start="2020-01-01"))
    project.context.plan(auto_apply=True, no_prompts=True)
    capture_console.consume_captured_output()

    project.update(_chain("2023-01-01", c_start="2020-01-01"))
    project.context.plan(auto_apply=True, no_prompts=True, skip_tests=True)
    output = capture_console.consume_captured_output()

    assert "Differences from the `prod` environment" in output
    assert "restated because the start of an upstream model moved earlier" in output
    assert "s.b" in output and "s.c" in output


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_in_dev_does_not_rewrite_prod_tables(tmp_path: Path):
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start="2020-01-01"))
    context = project.context
    context.plan(auto_apply=True, no_prompts=True)

    project.update(_chain("2023-01-01", c_start="2020-01-01"))
    dev_plan = context.plan("dev", auto_apply=True, no_prompts=True, skip_tests=True)

    # b and c share their tables with prod, so the dev plan leaves them alone.
    assert not dev_plan.restatements
    assert project.ds("s.a") == ["2023-01-01", "2023-01-02", "2023-01-03"]
    assert project.ds("s.b") == ["2023-01-02", "2023-01-03"]
    assert project.ds("s.c") == ["2023-01-02", "2023-01-03"]

    # They are restated when the change is deployed to prod.
    prod_plan = context.plan("prod", auto_apply=True, no_prompts=True, skip_tests=True)
    assert {s_id.name for s_id in prod_plan.restatements} == {
        '"memory"."s"."b"',
        '"memory"."s"."c"',
    }
    assert project.ds("s.b") == ["2023-01-01", "2023-01-02", "2023-01-03"]
    assert project.ds("s.c") == ["2023-01-01", "2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_flows_through_view(tmp_path: Path):
    models = {
        "a": _extension_model("a", "s.src", "2023-01-02"),
        "b": "MODEL (name s.b, kind VIEW);\nSELECT ds FROM s.a",
        "c": _extension_model("c", "s.b", "2020-01-01"),
    }
    project = _ExtensionProject(tmp_path, models)
    project.context.plan(auto_apply=True, no_prompts=True)
    assert project.ds("s.c") == ["2023-01-02", "2023-01-03"]

    project.update({"a": _extension_model("a", "s.src", "2023-01-01")})
    project.context.plan(auto_apply=True, no_prompts=True)
    assert project.ds("s.c") == ["2023-01-01", "2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_does_not_run_plan_as_restatement(tmp_path: Path, mocker):
    from sqlmesh.core.scheduler import Scheduler

    spy = mocker.spy(Scheduler, "run_merged_intervals")
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start="2020-01-01"))
    project.context.plan(auto_apply=True, no_prompts=True)

    project.update(_chain("2023-01-01", c_start="2020-01-01"))
    plan = project.context.plan(auto_apply=True, no_prompts=True)
    assert plan.restatements
    assert spy.call_args.kwargs["is_restatement"] is False

    project.context.plan(
        restate_models=["s.b"],
        start="2023-01-01",
        end="2023-01-01",
        auto_apply=True,
        no_prompts=True,
    )
    assert spy.call_args.kwargs["is_restatement"] is True


@time_machine.travel(_EXTENSION_NOW, tick=False)
@pytest.mark.parametrize("b_kind", ["VIEW", "EMBEDDED"])
def test_start_extension_flows_through_passthrough_starting_after_range(
    tmp_path: Path, b_kind: str
):
    models = {
        "a": _extension_model("a", "s.src", "2023-01-02"),
        "b": f"MODEL (name s.b, kind {b_kind}, start '2023-01-03');\nSELECT ds FROM s.a",
        "c": _extension_model("c", "s.b", "2020-01-01"),
    }
    project = _ExtensionProject(tmp_path, models)
    project.context.plan(auto_apply=True, no_prompts=True)
    assert project.ds("s.c") == ["2023-01-02", "2023-01-03"]

    project.update({"a": _extension_model("a", "s.src", "2023-01-01")})
    plan = project.context.plan(auto_apply=True, no_prompts=True)

    restated_names = {s_id.name for s_id in plan.restatements}
    assert restated_names == {'"memory"."s"."c"'}
    assert project.ds("s.c") == ["2023-01-01", "2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_rebuilds_full_intermediate_starting_after_range_and_downstream(
    tmp_path: Path,
):
    models = {
        "a": _extension_model("a", "s.src", "2023-01-02"),
        "b": _extension_model(
            "b",
            "s.a",
            "2023-01-03",
            kind="FULL",
            query="SELECT ds, COUNT(*) OVER () AS total FROM s.a",
        ),
        "c": _extension_model("c", "s.b", "2020-01-01", extra_columns=", total"),
    }
    project = _ExtensionProject(tmp_path, models)
    project.context.plan(auto_apply=True, no_prompts=True)
    assert project.ds("s.b") == ["2023-01-02", "2023-01-03"]
    assert project.ds("s.c") == ["2023-01-02", "2023-01-03"]

    project.update({"a": _extension_model("a", "s.src", "2023-01-01")})
    plan = project.context.plan(auto_apply=True, no_prompts=True)

    restated = {s_id.name: interval for s_id, interval in plan.restatements.items()}
    assert set(restated) == {'"memory"."s"."b"', '"memory"."s"."c"'}
    assert restated['"memory"."s"."c"'] == (to_timestamp("2023-01-01"), to_timestamp("2023-01-04"))
    assert project.ds("s.b") == ["2023-01-01", "2023-01-02", "2023-01-03"]
    assert project.ds("s.c") == ["2023-01-01", "2023-01-02", "2023-01-03"]
    assert project.context.engine_adapter.fetchall("SELECT total FROM s.c ORDER BY ds") == [
        (3,),
        (3,),
        (3,),
    ]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_invalidates_dev_only_descendant_of_shared_table(tmp_path: Path):
    project = _ExtensionProject(tmp_path, {"a": _extension_model("a", "s.src", "2023-01-02")})
    context = project.context
    context.plan("prod", auto_apply=True, no_prompts=True)

    dev_model = _extension_model("d", "s.a", "2023-01-01")
    project.update({"d": dev_model})
    context.plan("dev", auto_apply=True, no_prompts=True)
    dev_d = context.get_snapshot("s.d")
    assert dev_d is not None
    assert project.ds("s__dev.d") == ["2023-01-02", "2023-01-03"]

    (project.models_dir / "d.sql").unlink()
    project.update({"a": _extension_model("a", "s.src", "2023-01-01")})
    plan = context.plan("prod", auto_apply=True, no_prompts=True)
    assert not plan.restatements

    state_d = context.state_sync.get_snapshots([dev_d.snapshot_id])[dev_d.snapshot_id]
    assert state_d.intervals == [(to_timestamp("2023-01-02"), to_timestamp("2023-01-04"))]

    project.update({"d": dev_model})
    context.plan("dev", auto_apply=True, no_prompts=True)
    assert project.ds("s__dev.d") == ["2023-01-01", "2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_waits_for_upstream_cron(tmp_path: Path):
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start="2020-01-01"))
    context = project.context
    context.plan("prod", auto_apply=True, no_prompts=True)
    previous_prod = context.state_sync.get_environment("prod")

    model_a = _extension_model("a", "s.src", "2023-01-01", cron="0 0 * * 0")
    project.update({"a": model_a.replace("cron '", "interval_unit day, cron '")})
    with pytest.raises(
        PlanError, match="cannot backfill all intervals needed for an earlier start"
    ):
        context.plan("prod", auto_apply=True, no_prompts=True)

    assert context.state_sync.get_environment("prod") == previous_prod
    assert project.ds("s.c") == ["2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_waits_for_upstream_signal(tmp_path: Path, mocker):
    from sqlmesh.core.scheduler import Scheduler

    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start="2020-01-01"))
    context = project.context
    context.plan("prod", auto_apply=True, no_prompts=True)
    previous_prod = context.state_sync.get_environment("prod")
    project.update({"a": _extension_model("a", "s.src", "2023-01-01")})

    check_ready = Scheduler._check_ready_intervals

    def reject_a(scheduler, snapshot, intervals, execution_context, environment):
        if snapshot.name.endswith('."a"'):
            return []
        return check_ready(scheduler, snapshot, intervals, execution_context, environment)

    check = mocker.patch.object(
        Scheduler, "_check_ready_intervals", autospec=True, side_effect=reject_a
    )
    with pytest.raises(PlanError, match="waiting for intervals needed for an earlier start"):
        context.plan("prod", auto_apply=True, no_prompts=True)

    assert context.state_sync.get_environment("prod") == previous_prod
    assert project.ds("s.c") == ["2023-01-02", "2023-01-03"]
    check.side_effect = check_ready
    context.plan("prod", auto_apply=True, no_prompts=True)
    assert project.ds("s.c") == ["2023-01-01", "2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_full_intermediate_clears_early_interval_on_derived_dev_model(
    tmp_path: Path,
):
    models = {
        "a": _extension_model("a", "s.src", "2023-01-02"),
        "b": _extension_model("b", "s.a", "2023-01-03", kind="FULL"),
        "c": _extension_model("c", "s.b", "2020-01-01"),
    }
    project = _ExtensionProject(tmp_path, models)
    context = project.context
    context.plan("prod", auto_apply=True, no_prompts=True)

    # Create a dev environment with a modified version of c downstream of FULL b.
    project.update({"c": _extension_model("c", "s.b", "2020-01-01", extra_columns=", 1 AS one")})
    context.plan("dev", auto_apply=True, no_prompts=True)
    dev_c = context.get_snapshot("s.c")
    assert dev_c is not None and dev_c.intervals
    assert project.ds("s__dev.c") == ["2023-01-02", "2023-01-03"]

    # Extend a's start in prod; both b ([Jan 3, Jan 5)) and c ([Jan 1, Jan 2)) are restated in prod,
    # and dev_c must have its [Jan 1, Jan 2) interval cleared too.
    project.update(
        {
            "a": _extension_model("a", "s.src", "2023-01-01"),
            "c": _extension_model("c", "s.b", "2020-01-01"),
        }
    )
    context.plan("prod", auto_apply=True, no_prompts=True)

    day = (to_timestamp("2023-01-01"), to_timestamp("2023-01-02"))
    state_dev_c = context.state_sync.get_snapshots([dev_c.snapshot_id])[dev_c.snapshot_id]
    assert not any(start <= day[0] and day[1] <= end for start, end in state_dev_c.intervals)

    # Re-applying dev_c in dev backfills the cleared 2023-01-01 interval from rebuilt prod b.
    project.update({"c": _extension_model("c", "s.b", "2020-01-01", extra_columns=", 1 AS one")})
    context.plan("dev", auto_apply=True, no_prompts=True)
    assert project.ds("s__dev.c") == ["2023-01-01", "2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
@pytest.mark.parametrize("use_finalized_state", [False, True])
def test_start_extension_recovers_unfinalized_prod_without_conflict(
    tmp_path: Path, use_finalized_state: bool
):
    from unittest.mock import patch

    models = _chain("2023-01-02", c_start="2020-01-01")
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    for name, definition in models.items():
        (models_dir / f"{name}.sql").write_text(definition)

    config = Config(
        model_defaults=ModelDefaultsConfig(dialect="duckdb"),
        default_connection=DuckDBConnectionConfig(),
        plan=PlanConfig(use_finalized_state=use_finalized_state),
    )
    context = Context(paths=[tmp_path], config=config)
    context.engine_adapter.create_schema("s")
    context.engine_adapter.execute(
        "CREATE TABLE s.src AS SELECT range::DATE AS ds FROM "
        "range(DATE '2022-12-25', DATE '2023-01-06', INTERVAL 1 DAY)"
    )

    # 1. Finalized initial prod deployment (v1).
    context.plan("prod", auto_apply=True, no_prompts=True)

    # 2. Separate dev version of b so RestatementStage has cross-environment intervals to clear.
    for name, definition in _chain(
        "2023-01-02", c_start="2020-01-01", extra_columns=", 99 AS dev_col"
    ).items():
        (models_dir / f"{name}.sql").write_text(definition)
    context.load()
    context.plan("dev", auto_apply=True, no_prompts=True)
    dev_b = context.get_snapshot("s.b")
    assert dev_b is not None and dev_b.intervals

    # 3. Promote v2 to prod, failing right before FinalizeEnvironmentStage so prod stays unfinalized
    # with snapshots=[v2] and previous_finalized_snapshots=[v1].
    for name, definition in _chain(
        "2023-01-02", c_start="2020-01-01", extra_columns=", 2 AS v2_col"
    ).items():
        (models_dir / f"{name}.sql").write_text(definition)
    context.load()

    with patch.object(context.state_sync, "finalize", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            context.plan("prod", auto_apply=True, no_prompts=True)

    unfinalized_prod = context.state_sync.get_environment("prod")
    assert unfinalized_prod is not None
    assert unfinalized_prod.finalized_ts is None
    assert unfinalized_prod.previous_finalized_snapshots is not None

    # 4. Extend a's start to 2023-01-01 on top of the active baseline and apply to prod.
    baseline_extra = "" if use_finalized_state else ", 2 AS v2_col"
    for name, definition in _chain(
        "2023-01-01", c_start="2020-01-01", extra_columns=baseline_extra
    ).items():
        (models_dir / f"{name}.sql").write_text(definition)
    context.load()

    plan = context.plan("prod", auto_apply=True, no_prompts=True)
    assert plan.restatements

    finalized_prod = context.state_sync.get_environment("prod")
    assert finalized_prod is not None
    assert finalized_prod.finalized_ts is not None

    for table in ("a", "b", "c"):
        rows = context.engine_adapter.fetchall(f"SELECT ds FROM s.{table} ORDER BY ds")
        assert [str(r[0]) for r in rows] == ["2023-01-01", "2023-01-02", "2023-01-03"], table

    day = (to_timestamp("2023-01-01"), to_timestamp("2023-01-02"))
    state_dev_b = context.state_sync.get_snapshots([dev_b.snapshot_id])[dev_b.snapshot_id]
    assert not any(start <= day[0] and day[1] <= end for start, end in state_dev_b.intervals)


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_from_future_start_applies_cleanly(tmp_path: Path):
    project = _ExtensionProject(tmp_path, _chain("2023-01-03", c_start="2020-01-01"))
    context = project.context
    context.plan("prod", auto_apply=True, no_prompts=True)
    assert project.ds("s.a") == ["2023-01-03"]

    # Move a's start into the future (after _EXTENSION_NOW), then move it back earlier.
    project.update({"a": _extension_model("a", "s.src", "2023-01-10")})
    context.plan("prod", auto_apply=True, no_prompts=True)

    project.update({"a": _extension_model("a", "s.src", "2023-01-01")})
    plan = context.plan("prod", auto_apply=True, no_prompts=True)
    assert plan.start_extensions['"memory"."s"."a"'] == (
        to_timestamp("2023-01-01"),
        to_timestamp("2023-01-04"),
    )
    assert project.ds("s.a") == ["2023-01-01", "2023-01-02", "2023-01-03"]
    assert project.ds("s.b") == ["2023-01-01", "2023-01-02", "2023-01-03"]
    assert project.ds("s.c") == ["2023-01-01", "2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_partial_retained_pre_start_applies_cleanly(tmp_path: Path):
    project = _ExtensionProject(
        tmp_path, _chain("2023-01-03", b_start="2023-01-01", c_start="2020-01-01")
    )
    context = project.context
    context.plan("prod", auto_apply=True, no_prompts=True)
    assert project.ds("s.b") == ["2023-01-03"]

    # Move b's start later so b retains pre-start interval [2023-01-01, 2023-01-02).
    project.update({"b": _extension_model("b", "s.a", "2023-01-02")})
    context.plan("prod", auto_apply=True, no_prompts=True)

    # Extend a's start from 2023-01-03 to 2023-01-01: b must restate [2023-01-02, 2023-01-03)
    # without failing on its retained pre-start interval [2023-01-01, 2023-01-02).
    project.update({"a": _extension_model("a", "s.src", "2023-01-01")})
    context.plan("prod", auto_apply=True, no_prompts=True)
    assert project.ds("s.a") == ["2023-01-01", "2023-01-02", "2023-01-03"]
    assert project.ds("s.b") == ["2023-01-02", "2023-01-03"]


@time_machine.travel(_EXTENSION_NOW, tick=False)
def test_start_extension_forward_only_prod_plan_applies_cleanly(tmp_path: Path):
    project = _ExtensionProject(tmp_path, _chain("2023-01-02", c_start="2020-01-01"))
    context = project.context
    context.plan("prod", auto_apply=True, no_prompts=True)
    assert project.ds("s.c") == ["2023-01-02", "2023-01-03"]

    project.update({"a": _extension_model("a", "s.src", "2023-01-01", extra_columns=", 1 AS flag")})
    plan = context.plan("prod", forward_only=True, auto_apply=True, no_prompts=True)
    assert plan.restatements
    assert project.ds("s.a") == ["2023-01-01", "2023-01-02", "2023-01-03"]
    assert project.ds("s.b") == ["2023-01-01", "2023-01-02", "2023-01-03"]
    assert project.ds("s.c") == ["2023-01-01", "2023-01-02", "2023-01-03"]
