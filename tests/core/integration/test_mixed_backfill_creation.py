# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest
import time_machine

from sqlmesh.core.config import Config
from sqlmesh.core.context import Context
from sqlmesh.core.snapshot import SnapshotChangeCategory
from tests.utils.test_filesystem import create_temp_file

pytestmark = pytest.mark.slow


@time_machine.travel("2023-01-08 15:00:00 UTC")
def test_mixed_backfill_creates_representative_view_without_intervals(tmp_path: Path):
    models_dir = tmp_path / "models"

    create_temp_file(
        tmp_path,
        models_dir / "raw.sql",
        dedent("""
            MODEL (
                name test.raw,
                kind FULL,
                start '2022-01-01',
                cron '@daily'
            );

            SELECT 1 AS id, 2 AS val
        """),
    )
    create_temp_file(
        tmp_path,
        models_dir / "a.sql",
        dedent("""
            MODEL (
                name test.a,
                kind VIEW,
                start '2022-01-01',
                cron '@daily'
            );

            SELECT id, val FROM test.raw
        """),
    )
    create_temp_file(
        tmp_path,
        models_dir / "c.sql",
        dedent("""
            MODEL (
                name test.c,
                kind FULL,
                start '2022-01-01',
                cron '@daily'
            );

            SELECT 10 AS id
        """),
    )
    create_temp_file(
        tmp_path,
        models_dir / "b.sql",
        dedent("""
            MODEL (
                name test.b,
                kind VIEW,
                cron '@daily'
            );

            SELECT a.id, a.val, c.id AS c_id
            FROM test.a AS a
            CROSS JOIN test.c AS c
        """),
    )

    context = Context(paths=tmp_path, config=Config())
    context.plan("prod", no_prompts=True, auto_apply=True)

    # Modify A into a new breaking snapshot whose inferred start is less than one
    # interval away from the end, so it has no missing intervals of its own.
    create_temp_file(
        tmp_path,
        models_dir / "a.sql",
        dedent("""
            MODEL (
                name test.a,
                kind VIEW,
                start '2023-01-08',
                cron '@daily'
            );

            SELECT id, val * 10 AS val FROM test.raw
        """),
    )
    context.load()

    plan_builder = context.plan_builder("prod", skip_tests=True)
    a_snapshot = context.get_snapshot("test.a", raise_if_missing=True)
    plan_builder.set_choice(a_snapshot, SnapshotChangeCategory.BREAKING)
    plan = plan_builder.build()

    # A has no missing intervals, but B (which depends on A) is backfilled.
    assert not any(i.snapshot_id == a_snapshot.snapshot_id for i in plan.missing_intervals)
    assert plan.requires_backfill

    context.apply(plan)

    # B must be recreated against A's new physical table and remain queryable.
    assert context.fetchdf("SELECT * FROM test.b").to_dict("records") == [
        {"id": 1, "val": 20, "c_id": 10}
    ]


@time_machine.travel("2023-01-08 15:00:00 UTC")
def test_interval_less_seed_is_created_for_downstream_model(tmp_path: Path):
    models_dir = tmp_path / "models"
    seeds_dir = tmp_path / "seeds"

    create_temp_file(
        tmp_path,
        seeds_dir / "raw.csv",
        "id,val\n1,10\n",
    )
    create_temp_file(
        tmp_path,
        models_dir / "seed.sql",
        dedent("""
            MODEL (
                name test.seed,
                kind SEED (
                    path '../seeds/raw.csv'
                ),
                start '2023-01-08',
                cron '@daily'
            );
        """),
    )
    create_temp_file(
        tmp_path,
        models_dir / "downstream.sql",
        dedent("""
            MODEL (
                name test.downstream,
                kind VIEW,
                cron '@daily'
            );

            SELECT id, val FROM test.seed
        """),
    )
    # Force the mixed-backfill path, where physical objects are created by the scheduler
    # instead of the physical layer update stage.
    create_temp_file(
        tmp_path,
        models_dir / "trigger.sql",
        dedent("""
            MODEL (
                name test.trigger,
                kind FULL,
                start '2022-01-01',
                cron '@daily'
            );

            SELECT 1 AS id
        """),
    )

    context = Context(paths=tmp_path, config=Config())

    plan = context.plan_builder("prod", skip_tests=True).build()

    seed_snapshot = context.get_snapshot("test.seed", raise_if_missing=True)
    downstream_snapshot = context.get_snapshot("test.downstream", raise_if_missing=True)
    trigger_snapshot = context.get_snapshot("test.trigger", raise_if_missing=True)

    # The seed and its downstream model have less than one interval to evaluate,
    # so they must be created even though neither has missing intervals.
    assert not any(i.snapshot_id == seed_snapshot.snapshot_id for i in plan.missing_intervals)
    assert not any(i.snapshot_id == downstream_snapshot.snapshot_id for i in plan.missing_intervals)
    assert any(i.snapshot_id == trigger_snapshot.snapshot_id for i in plan.missing_intervals)

    context.apply(plan)

    assert context.fetchdf("SELECT * FROM test.downstream").to_dict("records") == [
        {"id": 1, "val": 10}
    ]
