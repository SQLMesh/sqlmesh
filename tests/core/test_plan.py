import logging
import typing as t
from datetime import timedelta
from unittest.mock import patch

import pytest

from sqlmesh.core.console import CaptureTerminalConsole, TerminalConsole
from sqlmesh.utils.metaprogramming import Executable
from tests.core.test_table_diff import create_test_console
import time_machine
from pytest_mock.plugin import MockerFixture
from sqlglot import parse_one, exp

from sqlmesh.core import dialect as d
from sqlmesh.core.context import Context
from sqlmesh.core.context_diff import ContextDiff
from sqlmesh.core.environment import EnvironmentNamingInfo, EnvironmentStatements
from sqlmesh.core.model import (
    ExternalModel,
    FullKind,
    IncrementalByTimeRangeKind,
    IncrementalUnmanagedKind,
    SeedKind,
    SeedModel,
    SqlModel,
    ModelKindName,
)
from sqlmesh.core.model.kind import OnDestructiveChange, OnAdditiveChange, ViewKind
from sqlmesh.core.model.seed import Seed
from sqlmesh.core.plan import Plan, PlanBuilder, SnapshotIntervals
from sqlmesh.core.snapshot import (
    DeployabilityIndex,
    Snapshot,
    SnapshotChangeCategory,
    SnapshotDataVersion,
    SnapshotFingerprint,
)
from sqlmesh.utils.dag import DAG
from sqlmesh.utils.date import (
    now,
    to_date,
    to_datetime,
    to_timestamp,
    yesterday_ds,
)
from sqlmesh.utils.errors import PlanError, NoChangesPlanError
from sqlmesh.utils.rich import strip_ansi_codes


def test_forward_only_plan_sets_version(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(
        SqlModel(name="a", query=parse_one("select 1, ds"), dialect="duckdb")
    )
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_b = make_snapshot(
        SqlModel(name="b", query=parse_one("select 2, ds"), dialect="duckdb")
    )
    snapshot_b.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="test_data_hash",
                metadata_hash="test_metadata_hash",
            ),
            version="test_version",
            change_category=SnapshotChangeCategory.NON_BREAKING,
            dev_table_suffix="dev",
        ),
    )
    assert not snapshot_b.version

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={snapshot_b.name: (snapshot_b, snapshot_b)},
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        new_snapshots={snapshot_b.snapshot_id: snapshot_b},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan_builder = PlanBuilder(context_diff, forward_only=True)

    plan_builder.build()
    assert snapshot_b.version == "test_version"


def test_forward_only_dev(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(
        SqlModel(
            name="a",
            dialect="duckdb",
            query=parse_one("select 1, ds"),
            kind=dict(name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds"),
        )
    )

    # Simulate a direct change.
    updated_snapshot = make_snapshot(
        SqlModel(
            **{
                **snapshot.model.dict(),
                "query": parse_one("select 2, ds"),
            }
        )
    )

    expected_start = to_date("2022-01-02")
    expected_end = to_date("2022-01-03")
    expected_interval_end = to_timestamp(to_date("2022-01-04"))

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={snapshot.name: (updated_snapshot, snapshot)},
        snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    yesterday_ds_mock = mocker.patch("sqlmesh.core.plan.builder.yesterday_ds")
    yesterday_ds_mock.return_value = expected_start

    now_mock = mocker.patch("sqlmesh.core.snapshot.definition.now")
    now_mock.return_value = expected_end

    mocker.patch("sqlmesh.core.plan.builder.now").return_value = expected_end
    mocker.patch("sqlmesh.core.plan.definition.now").return_value = expected_end

    plan = PlanBuilder(context_diff, forward_only=True, is_dev=True).build()

    assert plan.restatements == {
        updated_snapshot.snapshot_id: (to_timestamp(expected_start), expected_interval_end)
    }
    assert plan.start == to_date(expected_start)
    assert plan.end == expected_end


def test_forward_only_metadata_change_dev(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(
        SqlModel(
            name="a",
            dialect="duckdb",
            query=parse_one("select 1, ds"),
            kind=dict(name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds"),
        )
    )

    # Simulate a metadata change.
    updated_snapshot = make_snapshot(
        SqlModel(
            **{
                **snapshot.model.dict(),
                "owner": "new_owner",
            }
        )
    )

    expected_start = to_date("2022-01-02")
    expected_end = to_date("2022-01-03")

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={updated_snapshot.name: (updated_snapshot, snapshot)},
        snapshots={updated_snapshot.snapshot_id: snapshot},
        new_snapshots={updated_snapshot.snapshot_id: snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    yesterday_ds_mock = mocker.patch("sqlmesh.core.plan.builder.yesterday_ds")
    yesterday_ds_mock.return_value = expected_start

    now_mock = mocker.patch("sqlmesh.core.snapshot.definition.now")
    now_mock.return_value = expected_end

    mocker.patch("sqlmesh.core.plan.builder.now").return_value = expected_end
    mocker.patch("sqlmesh.core.plan.definition.now").return_value = expected_end

    plan = PlanBuilder(context_diff, forward_only=True, is_dev=True).build()

    assert not plan.restatements


def test_forward_only_plan_added_models(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(
        SqlModel(name="a", query=parse_one("select 1 as a, ds"), dialect="duckdb")
    )

    snapshot_b = make_snapshot(
        SqlModel(name="b", query=parse_one("select a, ds from a"), dialect="duckdb"),
        nodes={"a": snapshot_a.node},
    )

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot_b.snapshot_id},
        removed_snapshots={},
        modified_snapshots={snapshot_a.name: (snapshot_a, snapshot_a)},
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        new_snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, forward_only=True).build()
    assert snapshot_a.change_category == SnapshotChangeCategory.METADATA
    assert snapshot_b.change_category == SnapshotChangeCategory.BREAKING
    assert snapshot_a.is_forward_only
    assert snapshot_b.is_forward_only


def test_forward_only_plan_categorizes_change_model_kind_as_breaking(
    make_snapshot, mocker: MockerFixture
):
    snapshot_old = make_snapshot(
        SqlModel(
            name="a",
            dialect="duckdb",
            query=parse_one("select 1, ds"),
            kind=dict(name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds"),
        )
    )

    # Simulate a change in the model kind.
    updated_snapshot = make_snapshot(
        SqlModel(
            **{
                **snapshot_old.model.dict(),
                "kind": dict(name=ModelKindName.VIEW),
            }
        )
    )

    context_diff = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={updated_snapshot.name: (updated_snapshot, snapshot_old)},
        snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, forward_only=True).build()

    assert updated_snapshot.change_category == SnapshotChangeCategory.BREAKING
    assert not updated_snapshot.is_forward_only


def test_paused_forward_only_parent(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(SqlModel(name="a", query=parse_one("select 1, ds")))
    snapshot_a.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="test_data_hash",
                metadata_hash="test_metadata_hash",
            ),
            version="test_version",
            change_category=SnapshotChangeCategory.BREAKING,
            dev_table_suffix="dev",
        ),
    )
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING, forward_only=True)

    snapshot_b_old = make_snapshot(SqlModel(name="b", query=parse_one("select 2, ds from a")))
    snapshot_b_old.categorize_as(SnapshotChangeCategory.BREAKING, forward_only=False)

    snapshot_b = make_snapshot(SqlModel(name="b", query=parse_one("select 3, ds from a")))
    assert not snapshot_b.version

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={snapshot_b.name: (snapshot_b, snapshot_b_old)},
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        new_snapshots={snapshot_b.snapshot_id: snapshot_b},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, forward_only=False).build()
    assert snapshot_b.change_category == SnapshotChangeCategory.BREAKING


def test_forward_only_plan_allow_destructive_models(
    make_snapshot, make_snapshot_on_destructive_change
):
    # forward-only model, not forward-only plan
    snapshot_a_old, snapshot_a = make_snapshot_on_destructive_change()

    context_diff_a = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={snapshot_a.name: (snapshot_a, snapshot_a_old)},
        snapshots={snapshot_a.snapshot_id: snapshot_a, snapshot_a_old.snapshot_id: snapshot_a_old},
        new_snapshots={snapshot_a.snapshot_id: snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    with pytest.raises(
        PlanError, match="Plan requires a destructive change to a forward-only model"
    ):
        PlanBuilder(context_diff_a, forward_only=False).build()

    logger = logging.getLogger("sqlmesh.core.plan.builder")
    with patch.object(logger, "warning") as mock_logger:
        assert PlanBuilder(
            context_diff_a, forward_only=False, allow_destructive_models=['"a"']
        ).build()
        assert mock_logger.call_count == 0

    # forward-only plan, no forward-only model
    snapshot_b_old = make_snapshot(
        SqlModel(
            name="b",
            dialect="duckdb",
            query=parse_one("select '1' as one, '2022-01-01' ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds"),
        )
    )

    snapshot_b = make_snapshot(
        SqlModel(
            name="b",
            dialect="duckdb",
            query=parse_one("select 1 as one, '2022-01-01' ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds"),
        )
    )

    snapshot_c_old = make_snapshot(
        SqlModel(
            name="c",
            dialect="duckdb",
            query=parse_one("select '1' as one"),
            kind=IncrementalByTimeRangeKind(time_column="ds"),
        )
    )

    snapshot_c = make_snapshot(
        SqlModel(
            name="c",
            dialect="duckdb",
            query=parse_one("select 1 as one"),
            kind=IncrementalByTimeRangeKind(time_column="ds"),
        )
    )

    context_diff_b = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            snapshot_b.name: (snapshot_b, snapshot_b_old),
            snapshot_c.name: (snapshot_c, snapshot_c_old),
        },
        snapshots={
            snapshot_b.snapshot_id: snapshot_b,
            snapshot_b_old.snapshot_id: snapshot_b_old,
            snapshot_c.snapshot_id: snapshot_c,
            snapshot_c_old.snapshot_id: snapshot_c_old,
        },
        new_snapshots={snapshot_b.snapshot_id: snapshot_b, snapshot_c.snapshot_id: snapshot_c},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    with pytest.raises(
        PlanError,
        match="""Plan requires a destructive change to a forward-only model.""",
    ):
        PlanBuilder(context_diff_b, forward_only=True).build()

    with pytest.raises(
        PlanError,
        match="""Plan requires a destructive change to a forward-only model.""",
    ):
        PlanBuilder(context_diff_b, forward_only=True, allow_destructive_models=['"b"']).build()

    logger = logging.getLogger("sqlmesh.core.plan.builder")
    with patch.object(logger, "warning") as mock_logger:
        PlanBuilder(
            context_diff_b,
            forward_only=True,
            allow_destructive_models=['"b"', '"c"'],
        ).build()
        assert mock_logger.call_count == 0


def test_forward_only_plan_allow_additive_models(
    mocker, make_snapshot, make_snapshot_on_additive_change
):
    # forward-only model, not forward-only plan
    snapshot_a_old, snapshot_a = make_snapshot_on_additive_change()

    context_diff_a = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={snapshot_a.name: (snapshot_a, snapshot_a_old)},
        snapshots={snapshot_a.snapshot_id: snapshot_a, snapshot_a_old.snapshot_id: snapshot_a_old},
        new_snapshots={snapshot_a.snapshot_id: snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    with pytest.raises(PlanError, match="Plan requires an additive change to a forward-only model"):
        PlanBuilder(context_diff_a, forward_only=False).build()

    console = TerminalConsole()
    log_warning_spy = mocker.spy(console, "log_warning")
    assert PlanBuilder(
        context_diff_a, forward_only=False, allow_additive_models=['"a"'], console=console
    ).build()
    assert log_warning_spy.call_count == 0

    snapshot_a_old, snapshot_a = make_snapshot_on_additive_change(
        on_additive_change=OnAdditiveChange.WARN
    )

    context_diff_a = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={snapshot_a.name: (snapshot_a, snapshot_a_old)},
        snapshots={snapshot_a.snapshot_id: snapshot_a, snapshot_a_old.snapshot_id: snapshot_a_old},
        new_snapshots={snapshot_a.snapshot_id: snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    log_warning_spy.reset_mock()
    assert PlanBuilder(context_diff_a, forward_only=False, console=console).build()
    log_warning_spy.assert_called_once_with("""
Plan requires additive change to forward-only model '"a"'s schema that adds column 'three'.

Schema changes:
  ALTER TABLE "a" ADD COLUMN three TEXT""")


def test_forward_only_model_on_destructive_change(
    make_snapshot, make_snapshot_on_destructive_change
):
    # direct change to A
    snapshot_a_old, snapshot_a = make_snapshot_on_destructive_change()

    context_diff_1 = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            snapshot_a.name: (snapshot_a, snapshot_a_old),
        },
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
        },
        new_snapshots={
            snapshot_a.snapshot_id: snapshot_a,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    with pytest.raises(
        PlanError,
        match="""Plan requires a destructive change to a forward-only model.""",
    ):
        PlanBuilder(context_diff_1).build()

    # allow A, indirect change to B
    snapshot_a_old2, snapshot_a2 = make_snapshot_on_destructive_change(
        on_destructive_change=OnDestructiveChange.ALLOW
    )

    snapshot_b_old2 = make_snapshot(
        SqlModel(
            name="b",
            dialect="duckdb",
            query=parse_one("select one, '2022-01-01' ds from a"),
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        ),
        nodes={'"a"': snapshot_a_old2.model},
    )
    snapshot_b2 = make_snapshot(snapshot_b_old2.model, nodes={'"a"': snapshot_a2.model})
    snapshot_b2.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="test_data_hash",
                metadata_hash="test_metadata_hash",
            ),
            version="test_version",
            dev_table_suffix="dev",
        ),
    )

    context_diff_2 = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            snapshot_a2.name: (snapshot_a2, snapshot_a_old2),
            snapshot_b2.name: (snapshot_b2, snapshot_b_old2),
        },
        snapshots={
            snapshot_a2.snapshot_id: snapshot_a2,
            snapshot_b2.snapshot_id: snapshot_b2,
        },
        new_snapshots={
            snapshot_a2.snapshot_id: snapshot_a2,
            snapshot_b2.snapshot_id: snapshot_b2,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff_2).build()

    # allow A and B, indirect change to C
    snapshot_a_old3, snapshot_a3 = make_snapshot_on_destructive_change(
        on_destructive_change=OnDestructiveChange.ALLOW
    )

    snapshot_b_old3 = make_snapshot(
        SqlModel(
            name="b",
            dialect="duckdb",
            query=parse_one("select one, '2022-01-01' ds from a"),
            kind=IncrementalByTimeRangeKind(
                time_column="ds",
                forward_only=True,
                on_destructive_change=OnDestructiveChange.ALLOW,
            ),
        ),
        nodes={'"a"': snapshot_a_old3.model},
    )
    snapshot_b3 = make_snapshot(snapshot_b_old3.model, nodes={'"a"': snapshot_a3.model})
    snapshot_b3.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="test_data_hash",
                metadata_hash="test_metadata_hash",
            ),
            version="test_version",
            dev_table_suffix="dev",
        ),
    )

    snapshot_c_old3 = make_snapshot(
        SqlModel(
            name="c",
            dialect="duckdb",
            query=parse_one("select one, '2022-01-01' ds from b"),
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        ),
        nodes={'"a"': snapshot_a_old3.model, '"b"': snapshot_b_old3.model},
    )
    snapshot_c3 = make_snapshot(
        snapshot_c_old3.model, nodes={'"a"': snapshot_a3.model, '"b"': snapshot_b3.model}
    )
    snapshot_c3.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="test_data_hash",
                metadata_hash="test_metadata_hash",
            ),
            version="test_version",
            dev_table_suffix="dev",
        ),
    )

    context_diff_3 = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            snapshot_a3.name: (snapshot_a3, snapshot_a_old3),
            snapshot_b3.name: (snapshot_b3, snapshot_b_old3),
            snapshot_c3.name: (snapshot_c3, snapshot_c_old3),
        },
        snapshots={
            snapshot_a3.snapshot_id: snapshot_a3,
            snapshot_b3.snapshot_id: snapshot_b3,
            snapshot_c3.snapshot_id: snapshot_c3,
        },
        new_snapshots={
            snapshot_a3.snapshot_id: snapshot_a3,
            snapshot_b3.snapshot_id: snapshot_b3,
            snapshot_c3.snapshot_id: snapshot_c3,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff_3).build()


def test_forward_only_model_on_destructive_change_no_column_types(
    make_snapshot_on_destructive_change,
):
    snapshot_a_old, snapshot_a = make_snapshot_on_destructive_change(
        old_query="select 1 as one, '2022-01-01' ds", new_query="select one, '2022-01-01' ds"
    )

    context_diff_1 = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            snapshot_a.name: (snapshot_a, snapshot_a_old),
        },
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_a_old.snapshot_id: snapshot_a_old,
        },
        new_snapshots={
            snapshot_a.snapshot_id: snapshot_a,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    logger = logging.getLogger("sqlmesh.core.plan.builder")
    with patch.object(logger, "warning") as mock_logger:
        PlanBuilder(context_diff_1).build()
        assert mock_logger.call_count == 0


def test_missing_intervals_lookback(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1, '2022-01-01' ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds", lookback=2),
        )
    )
    snapshot_a.intervals = [(to_timestamp("2022-01-01"), to_timestamp("2022-01-05"))]
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        modified_snapshots={},
        removed_snapshots={},
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
        },
        new_snapshots={snapshot_a.snapshot_id: snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = Plan(
        context_diff=context_diff,
        plan_id="",
        provided_start="2022-01-01",
        provided_end="2022-01-04",
        execution_time="2022-01-05 12:00",
        is_dev=True,
        skip_backfill=False,
        empty_backfill=False,
        no_gaps=False,
        forward_only=False,
        allow_destructive_models=set(),
        allow_additive_models=set(),
        include_unmodified=True,
        environment_naming_info=EnvironmentNamingInfo(),
        directly_modified={snapshot_a.snapshot_id},
        indirectly_modified={},
        deployability_index=DeployabilityIndex.all_deployable(),
        restatements={},
        restate_all_snapshots=False,
        end_bounded=False,
        ensure_finalized_snapshots=False,
        start_override_per_model=None,
        end_override_per_model=None,
        explain=False,
    )

    assert not plan.missing_intervals


@pytest.mark.slow
@time_machine.travel(now(), tick=False)
def test_restate_models(sushi_context_pre_scheduling: Context):
    plan = sushi_context_pre_scheduling.plan(
        restate_models=["sushi.waiter_revenue_by_day", "tag:expensive"], no_prompts=True
    )

    start = to_timestamp(plan.start)
    tomorrow = to_timestamp(to_date("tomorrow"))

    assert plan.restatements == {
        sushi_context_pre_scheduling.get_snapshot(
            "sushi.waiter_revenue_by_day", raise_if_missing=True
        ).snapshot_id: (
            start,
            tomorrow,
        ),
        sushi_context_pre_scheduling.get_snapshot(
            "sushi.top_waiters", raise_if_missing=True
        ).snapshot_id: (
            start,
            tomorrow,
        ),
        sushi_context_pre_scheduling.get_snapshot(
            "sushi.customer_revenue_by_day", raise_if_missing=True
        ).snapshot_id: (
            start,
            tomorrow,
        ),
        sushi_context_pre_scheduling.get_snapshot(
            "sushi.customer_revenue_lifetime", raise_if_missing=True
        ).snapshot_id: (
            start,
            tomorrow,
        ),
    }
    assert plan.requires_backfill
    assert plan.models_to_backfill == {
        '"memory"."sushi"."customer_revenue_by_day"',
        '"memory"."sushi"."customer_revenue_lifetime"',
        '"memory"."sushi"."items"',
        '"memory"."sushi"."order_items"',
        '"memory"."sushi"."orders"',
        '"memory"."sushi"."top_waiters"',
        '"memory"."sushi"."waiter_revenue_by_day"',
    }

    with pytest.raises(
        PlanError,
        match="Selector did not return any models. Please check your model selection and try again.",
    ):
        sushi_context_pre_scheduling.plan(restate_models=["unknown_model"], no_prompts=True)

    with pytest.raises(
        PlanError,
        match="Selector did not return any models. Please check your model selection and try again.",
    ):
        sushi_context_pre_scheduling.plan(restate_models=["tag:unknown_tag"], no_prompts=True)

    plan = sushi_context_pre_scheduling.plan(restate_models=["raw.demographics"], no_prompts=True)
    assert not plan.has_changes
    assert plan.restatements
    assert plan.models_to_backfill == {
        '"memory"."raw"."demographics"',
        '"memory"."sushi"."active_customers"',
        '"memory"."sushi"."customers"',
        '"memory"."sushi"."marketing"',
        '"memory"."sushi"."orders"',
        '"memory"."sushi"."raw_marketing"',
        '"memory"."sushi"."waiter_as_customer_by_day"',
        '"memory"."sushi"."waiter_names"',
        '"memory"."sushi"."waiters"',
        '"memory"."sushi"."count_customers_active"',
        '"memory"."sushi"."count_customers_inactive"',
    }


@pytest.mark.slow
@time_machine.travel(now(minute_floor=False), tick=False)
def test_restate_models_with_existing_missing_intervals(init_and_plan_context: t.Callable):
    sushi_context, plan = init_and_plan_context("examples/sushi")
    sushi_context.apply(plan)

    yesterday_ts = to_timestamp(yesterday_ds())

    assert not sushi_context.plan(no_prompts=True).requires_backfill
    waiter_revenue_by_day = sushi_context.snapshots['"memory"."sushi"."waiter_revenue_by_day"']
    sushi_context.state_sync.remove_intervals(
        [(waiter_revenue_by_day, (yesterday_ts, waiter_revenue_by_day.intervals[0][1]))]
    )
    assert sushi_context.plan(no_prompts=True).requires_backfill

    plan = sushi_context.plan(restate_models=["sushi.waiter_revenue_by_day"], no_prompts=True)

    one_day_ms = 24 * 60 * 60 * 1000

    today_ts = to_timestamp(to_date("today"))
    plan_start_ts = to_timestamp(plan.start)
    assert plan_start_ts == today_ts - 7 * one_day_ms

    expected_missing_intervals = [
        (i, i + one_day_ms) for i in range(plan_start_ts, today_ts, one_day_ms)
    ]
    assert len(expected_missing_intervals) == 7

    waiter_revenue_by_day_snapshot_id = sushi_context.get_snapshot(
        "sushi.waiter_revenue_by_day", raise_if_missing=True
    ).snapshot_id
    top_waiters_snapshot_id = sushi_context.get_snapshot(
        "sushi.top_waiters", raise_if_missing=True
    ).snapshot_id

    assert plan.restatements == {
        waiter_revenue_by_day_snapshot_id: (
            plan_start_ts,
            today_ts,
        ),
        top_waiters_snapshot_id: (
            plan_start_ts,
            to_timestamp(to_date("tomorrow")),
        ),
    }
    assert plan.missing_intervals == [
        SnapshotIntervals(
            snapshot_id=top_waiters_snapshot_id,
            intervals=expected_missing_intervals,
        ),
        SnapshotIntervals(
            snapshot_id=waiter_revenue_by_day_snapshot_id,
            intervals=expected_missing_intervals,
        ),
    ]
    assert plan.requires_backfill
    assert plan.models_to_backfill == {
        top_waiters_snapshot_id.name,
        waiter_revenue_by_day_snapshot_id.name,
        '"memory"."sushi"."items"',
        '"memory"."sushi"."order_items"',
        '"memory"."sushi"."orders"',
    }


def test_restate_symbolic_model(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1, key"),
            kind="EMBEDDED",
        )
    )

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot_a.snapshot_id: snapshot_a},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = PlanBuilder(context_diff, restate_models=[snapshot_a.name]).build()
    assert plan.restatements


def test_restate_seed_model(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(
        SeedModel(
            name="a",
            kind=SeedKind(path="./path/to/seed"),
            seed=Seed(content="new_content"),
            column_hashes={"col": "hash2"},
            depends_on=set(),
        )
    )

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot_a.snapshot_id: snapshot_a},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = PlanBuilder(context_diff, restate_models=[snapshot_a.name]).build()
    assert not plan.restatements


def test_restate_missing_model(make_snapshot, mocker: MockerFixture):
    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    with pytest.raises(
        PlanError,
        match=r"Cannot restate model 'missing'. Model does not exist.",
    ):
        PlanBuilder(context_diff, restate_models=["missing"]).build()


def test_end_validation(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1, ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds"),
        )
    )

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot_a.snapshot_id},
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot_a.snapshot_id: snapshot_a},
        new_snapshots={snapshot_a.snapshot_id: snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    dev_plan_builder = PlanBuilder(context_diff, end="2022-01-03", is_dev=True)
    assert dev_plan_builder.build().end == "2022-01-03"
    dev_plan_builder.set_end("2022-01-04")
    assert dev_plan_builder.build().end == "2022-01-04"

    start_end_not_allowed_message = (
        "The start and end dates can't be set for a production plan without restatements."
    )

    with pytest.raises(PlanError, match=start_end_not_allowed_message):
        PlanBuilder(context_diff, end="2022-01-03").build()

    with pytest.raises(PlanError, match=start_end_not_allowed_message):
        PlanBuilder(context_diff, start="2022-01-03").build()

    prod_plan_builder = PlanBuilder(context_diff)

    with pytest.raises(PlanError, match=start_end_not_allowed_message):
        prod_plan_builder.set_end("2022-01-03").build()

    with pytest.raises(PlanError, match=start_end_not_allowed_message):
        prod_plan_builder.set_start("2022-01-03").build()

    context_diff.new_snapshots = {}
    restatement_prod_plan_builder = PlanBuilder(
        context_diff,
        start="2022-01-01",
        end="2022-01-03",
        restate_models=['"a"'],
    )
    assert restatement_prod_plan_builder.build().end == "2022-01-03"
    restatement_prod_plan_builder.set_end("2022-01-04")
    assert restatement_prod_plan_builder.build().end == "2022-01-04"


def test_forward_only_plan_seed_models(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(
        SeedModel(
            name="a",
            kind=SeedKind(path="./path/to/seed"),
            seed=Seed(content="content"),
            column_hashes={"col": "hash1"},
            depends_on=set(),
        )
    )
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_a_updated = make_snapshot(
        SeedModel(
            name="a",
            kind=SeedKind(path="./path/to/seed"),
            seed=Seed(content="new_content"),
            column_hashes={"col": "hash2"},
            depends_on=set(),
        )
    )
    assert snapshot_a_updated.version is None
    assert snapshot_a_updated.change_category is None

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={snapshot_a_updated.name: (snapshot_a_updated, snapshot_a)},
        snapshots={snapshot_a_updated.snapshot_id: snapshot_a_updated},
        new_snapshots={snapshot_a_updated.snapshot_id: snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, forward_only=True).build()
    assert snapshot_a_updated.version == snapshot_a_updated.fingerprint.to_version()
    assert snapshot_a_updated.change_category == SnapshotChangeCategory.BREAKING
    assert not snapshot_a_updated.is_forward_only


def test_seed_model_metadata_change_no_missing_intervals(
    make_snapshot: t.Callable[..., Snapshot],
):
    snapshot_a = make_snapshot(
        SeedModel(
            name="a",
            kind=SeedKind(path="./path/to/seed"),
            seed=Seed(content="content"),
            column_hashes={"col": "hash1"},
            depends_on=set(),
        )
    )
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)
    snapshot_a.add_interval("2022-01-01", now())

    snapshot_a_metadata_updated = make_snapshot(
        SeedModel(
            name="a",
            kind=SeedKind(path="./path/to/seed"),
            seed=Seed(content="content"),
            column_hashes={"col": "hash1"},
            depends_on=set(),
            description="foo",
        )
    )
    snapshot_a_metadata_updated.previous_versions = snapshot_a.all_versions
    assert snapshot_a_metadata_updated.version is None
    assert snapshot_a_metadata_updated.change_category is None

    context_diff = ContextDiff(
        environment="prod",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            snapshot_a_metadata_updated.name: (snapshot_a_metadata_updated, snapshot_a)
        },
        snapshots={snapshot_a_metadata_updated.snapshot_id: snapshot_a_metadata_updated},
        new_snapshots={snapshot_a_metadata_updated.snapshot_id: snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = PlanBuilder(context_diff).build()
    assert snapshot_a_metadata_updated.change_category == SnapshotChangeCategory.METADATA
    assert not snapshot_a_metadata_updated.is_forward_only
    assert not plan.missing_intervals  # plan should have no missing intervals
    assert (
        snapshot_a_metadata_updated.intervals == snapshot_a.intervals
    )  # intervals should have been copied


def test_start_inference(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(
        SqlModel(name="a", query=parse_one("select 1, ds"), start="2022-01-01")
    )
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_b = make_snapshot(SqlModel(name="b", query=parse_one("select 2, ds")))
    snapshot_b.categorize_as(SnapshotChangeCategory.BREAKING)

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot_b.snapshot_id},
        removed_snapshots={},
        modified_snapshots={},
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    snapshot_b.add_interval("2022-01-01", now())

    plan = PlanBuilder(context_diff).build()
    assert len(plan.missing_intervals) == 1
    assert plan.missing_intervals[0].snapshot_id == snapshot_a.snapshot_id
    assert plan.start == to_timestamp("2022-01-01")

    # Test inference from existing intervals
    context_diff.snapshots = {snapshot_b.snapshot_id: snapshot_b}
    plan = PlanBuilder(context_diff).build()
    assert not plan.missing_intervals
    assert plan.start == to_datetime("2022-01-01")


def test_auto_categorization(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(SqlModel(name="a", query=parse_one("select 1, ds")))
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    updated_snapshot = make_snapshot(SqlModel(name="a", query=parse_one("select 2, ds")))

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={updated_snapshot.name: (updated_snapshot, snapshot)},
        snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff).build()

    assert updated_snapshot.version == updated_snapshot.fingerprint.to_version()
    assert updated_snapshot.change_category == SnapshotChangeCategory.BREAKING


def test_auto_categorization_missing_schema_downstream(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(SqlModel(name="a", query=parse_one("select 1, ds")))
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    updated_snapshot = make_snapshot(SqlModel(name="a", query=parse_one("select 1, 2, ds")))

    # selects * from `tbl` which is not defined and has an unknown schema
    # therefore we can't be sure what is included in the star select
    downstream_snapshot = make_snapshot(
        SqlModel(name="b", query=parse_one("select * from tbl"), depends_on={'"a"'}),
        nodes={'"a"': snapshot.model},
    )
    downstream_snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    updated_downstream_snapshot = make_snapshot(
        downstream_snapshot.model,
        nodes={'"a"': updated_snapshot.model},
    )

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            updated_snapshot.name: (updated_snapshot, snapshot),
            updated_downstream_snapshot.name: (updated_downstream_snapshot, downstream_snapshot),
        },
        snapshots={
            updated_snapshot.snapshot_id: updated_snapshot,
            updated_downstream_snapshot.snapshot_id: updated_downstream_snapshot,
        },
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff).build()

    assert updated_snapshot.version
    assert updated_snapshot.change_category == SnapshotChangeCategory.BREAKING


def test_broken_references(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(SqlModel(name="a", query=parse_one("select 1, ds")))
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_b = make_snapshot(SqlModel(name="b", query=parse_one("select 2, ds FROM a")))
    snapshot_b.categorize_as(SnapshotChangeCategory.BREAKING)

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={snapshot_a.snapshot_id: snapshot_a.table_info},
        modified_snapshots={snapshot_b.name: (snapshot_b, snapshot_b)},
        snapshots={snapshot_b.snapshot_id: snapshot_b},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    # Make sure the downstream snapshot doesn't have any parents,
    # since its only parent has been removed from the project.
    assert not snapshot_b.parents

    with pytest.raises(
        PlanError,
        match=r"""Removed '"a"' are referenced in '"b"'.*""",
    ):
        PlanBuilder(context_diff).build()


def test_broken_references_external_model(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(ExternalModel(name="a", kind=dict(name=ModelKindName.EXTERNAL)))
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_b = make_snapshot(SqlModel(name="b", query=parse_one("select 2, ds FROM a")))
    snapshot_b.categorize_as(SnapshotChangeCategory.BREAKING)

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={snapshot_a.snapshot_id: snapshot_a.table_info},
        modified_snapshots={snapshot_b.name: (snapshot_b, snapshot_b)},
        snapshots={snapshot_b.snapshot_id: snapshot_b},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    # Make sure the downstream snapshot doesn't have any parents,
    # since its only parent has been removed from the project.
    assert not snapshot_b.parents

    # Shouldn't raise
    PlanBuilder(context_diff).build()


def test_effective_from(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(
        SqlModel(
            name="a", query=parse_one("select 1, ds FROM b"), start="2023-01-01", dialect="duckdb"
        )
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    snapshot.add_interval("2023-01-01", "2023-03-01")

    updated_snapshot = make_snapshot(
        SqlModel(
            name="a", query=parse_one("select 2, ds FROM b"), start="2023-01-01", dialect="duckdb"
        )
    )
    updated_snapshot.previous_versions = snapshot.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={updated_snapshot.name: (updated_snapshot, snapshot)},
        snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    with pytest.raises(
        PlanError,
        match="Effective date can only be set for a forward-only plan.",
    ):
        PlanBuilder(context_diff).set_effective_from("2023-02-01").build()

    # The snapshot gets categorized as breaking in previous step so we want to reset that back to None
    updated_snapshot.change_category = None
    plan_builder = PlanBuilder(
        context_diff,
        forward_only=True,
        start="2023-01-01",
        end="2023-03-01",
        execution_time="2023-03-02 00:01:00",
        is_dev=True,
        end_bounded=True,
    )
    updated_snapshot.add_interval("2023-01-01", "2023-03-01")

    with pytest.raises(
        PlanError,
        match="Effective date cannot be in the future.",
    ):
        plan_builder.set_effective_from(now() + timedelta(days=1)).build()

    assert plan_builder.set_effective_from(None).build().effective_from is None
    assert updated_snapshot.effective_from is None

    plan_builder.set_effective_from("2023-02-01")
    plan_builder.set_start("2023-02-01")
    assert plan_builder.build().effective_from == "2023-02-01"
    assert updated_snapshot.effective_from == "2023-02-01"

    assert len(plan_builder.build().missing_intervals) == 1
    missing_intervals = plan_builder.build().missing_intervals[0]
    assert missing_intervals.intervals[0][0] == to_timestamp("2023-02-01")
    assert missing_intervals.intervals[-1][-1] == to_timestamp("2023-03-02")

    plan_builder.set_effective_from(None)
    assert plan_builder.build().effective_from is None
    assert updated_snapshot.effective_from is None


def test_effective_from_non_evaluatble_model(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(
        SqlModel(
            name="a",
            kind="EMBEDDED",
            query=parse_one("select 1, ds FROM b"),
            start="2023-01-01",
            dialect="duckdb",
        )
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    updated_snapshot = make_snapshot(
        SqlModel(
            name="a",
            kind="EMBEDDED",
            query=parse_one("select 2, ds FROM b"),
            start="2023-01-01",
            dialect="duckdb",
        )
    )
    updated_snapshot.previous_versions = snapshot.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={updated_snapshot.name: (updated_snapshot, snapshot)},
        snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan_builder = PlanBuilder(
        context_diff,
        forward_only=True,
        start="2023-01-01",
        end="2023-03-01",
        is_dev=True,
    )

    plan_builder.set_effective_from("2023-02-01")
    assert plan_builder.build().effective_from == "2023-02-01"
    assert not updated_snapshot.effective_from


def test_new_environment_no_changes(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(SqlModel(name="a", query=parse_one("select 1, ds")))
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot.snapshot_id: snapshot},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    with pytest.raises(
        PlanError, match="Creating a new environment requires a change, but project files match.*"
    ):
        PlanBuilder(context_diff, is_dev=True).build()

    assert PlanBuilder(context_diff).build().environment.promoted_snapshot_ids is None
    assert (
        PlanBuilder(context_diff, is_dev=True, include_unmodified=True)
        .build()
        .environment.promoted_snapshot_ids
        is None
    )


def test_new_environment_with_changes(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(SqlModel(name="a", query=parse_one("select 1, ds")))
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)
    updated_snapshot_a = make_snapshot(SqlModel(name="a", query=parse_one("select 3, ds")))

    snapshot_b = make_snapshot(SqlModel(name="b", query=parse_one("select 2, ds")))
    snapshot_b.categorize_as(SnapshotChangeCategory.BREAKING)

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={updated_snapshot_a.name: (updated_snapshot_a, snapshot_a)},
        snapshots={
            updated_snapshot_a.snapshot_id: updated_snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        new_snapshots={updated_snapshot_a.snapshot_id: updated_snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    # Modified the existing model.

    assert PlanBuilder(context_diff, is_dev=True).build().environment.promoted_snapshot_ids == [
        updated_snapshot_a.snapshot_id
    ]

    # Updating the existing environment with a previously promoted snapshot.
    context_diff.previously_promoted_snapshot_ids = {
        updated_snapshot_a.snapshot_id,
        snapshot_b.snapshot_id,
    }
    context_diff.is_new_environment = False
    assert set(
        PlanBuilder(context_diff, is_dev=True).build().environment.promoted_snapshot_ids or []
    ) == {
        updated_snapshot_a.snapshot_id,
        snapshot_b.snapshot_id,
    }

    # Adding a new model
    snapshot_c = make_snapshot(SqlModel(name="c", query=parse_one("select 4, ds")))
    snapshot_c.categorize_as(SnapshotChangeCategory.BREAKING)
    context_diff.snapshots = {
        updated_snapshot_a.snapshot_id: updated_snapshot_a,
        snapshot_b.snapshot_id: snapshot_b,
        snapshot_c.snapshot_id: snapshot_c,
    }
    context_diff.added = {snapshot_c.snapshot_id}
    context_diff.modified_snapshots = {}
    context_diff.new_snapshots = {snapshot_c.snapshot_id: snapshot_c}

    assert set(
        PlanBuilder(context_diff, is_dev=True).build().environment.promoted_snapshot_ids or []
    ) == {
        updated_snapshot_a.snapshot_id,
        snapshot_b.snapshot_id,
        snapshot_c.snapshot_id,
    }


def test_forward_only_models(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1, ds"),
            dialect="duckdb",
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        )
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    updated_snapshot = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 3, ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
            dialect="duckdb",
        )
    )
    updated_snapshot.previous_versions = snapshot.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={updated_snapshot.name: (updated_snapshot, snapshot)},
        snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, is_dev=True).build()
    assert updated_snapshot.change_category == SnapshotChangeCategory.BREAKING
    assert updated_snapshot.is_forward_only

    updated_snapshot.change_category = None
    updated_snapshot.version = None
    PlanBuilder(context_diff, is_dev=True, forward_only=True).build()
    assert updated_snapshot.change_category == SnapshotChangeCategory.BREAKING
    assert updated_snapshot.is_forward_only

    updated_snapshot.change_category = None
    updated_snapshot.version = None
    PlanBuilder(context_diff, forward_only=True).build()
    assert updated_snapshot.change_category == SnapshotChangeCategory.BREAKING
    assert updated_snapshot.is_forward_only


def test_forward_only_models_model_kind_changed(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(SqlModel(name="a", query=parse_one("select 1, ds"), kind=FullKind()))
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    updated_snapshot = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 3, ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        )
    )
    updated_snapshot.previous_versions = snapshot.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={updated_snapshot.name: (updated_snapshot, snapshot)},
        snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, is_dev=True).build()
    assert updated_snapshot.change_category == SnapshotChangeCategory.BREAKING


@pytest.mark.parametrize(
    "partitioned_by, expected_forward_only",
    [
        ([], False),
        ([d.parse_one("ds")], True),
    ],
)
def test_forward_only_models_model_kind_changed_to_incremental_by_time_range(
    make_snapshot,
    partitioned_by: t.List[exp.Expr],
    expected_forward_only: bool,
):
    snapshot = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1, ds"),
            kind=IncrementalUnmanagedKind(),
            partitioned_by=partitioned_by,
        )
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    updated_snapshot = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 3, ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        )
    )
    updated_snapshot.previous_versions = snapshot.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={updated_snapshot.name: (updated_snapshot, snapshot)},
        snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, is_dev=True).build()
    assert updated_snapshot.change_category == SnapshotChangeCategory.BREAKING
    assert updated_snapshot.is_forward_only == expected_forward_only


def test_indirectly_modified_forward_only_model(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(SqlModel(name="a", query=parse_one("select 1 as a, ds")))
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)
    updated_snapshot_a = make_snapshot(SqlModel(name="a", query=parse_one("select 2 as a, ds")))
    updated_snapshot_a.previous_versions = snapshot_a.all_versions

    snapshot_b = make_snapshot(
        SqlModel(
            dialect="duckdb",
            name="b",
            query=parse_one("select a, ds from a"),
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        ),
        nodes={'"a"': snapshot_a.model},
    )
    snapshot_b.categorize_as(SnapshotChangeCategory.BREAKING, forward_only=True)
    updated_snapshot_b = make_snapshot(snapshot_b.model, nodes={'"a"': updated_snapshot_a.model})
    updated_snapshot_b.previous_versions = snapshot_b.all_versions

    snapshot_c = make_snapshot(
        SqlModel(name="c", query=parse_one("select a, ds from b")), nodes={'"b"': snapshot_b.model}
    )
    snapshot_c.categorize_as(SnapshotChangeCategory.BREAKING)
    updated_snapshot_c = make_snapshot(
        snapshot_c.model, nodes={'"b"': updated_snapshot_b.model, '"a"': updated_snapshot_a.model}
    )
    updated_snapshot_c.previous_versions = snapshot_c.all_versions

    snapshot_d = make_snapshot(
        SqlModel(name="d", query=parse_one("select a.a from a, b")),
        nodes={
            '"a"': snapshot_a.model,
            '"b"': snapshot_b.model,
        },
    )
    snapshot_d.categorize_as(SnapshotChangeCategory.BREAKING)
    updated_snapshot_d = make_snapshot(
        snapshot_d.model, nodes={'"b"': updated_snapshot_b.model, '"a"': updated_snapshot_a.model}
    )
    updated_snapshot_d.previous_versions = snapshot_d.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            updated_snapshot_a.name: (updated_snapshot_a, snapshot_a),
            updated_snapshot_b.name: (updated_snapshot_b, snapshot_b),
            updated_snapshot_c.name: (updated_snapshot_c, snapshot_c),
            updated_snapshot_d.name: (updated_snapshot_d, snapshot_d),
        },
        snapshots={
            updated_snapshot_a.snapshot_id: updated_snapshot_a,
            updated_snapshot_b.snapshot_id: updated_snapshot_b,
            updated_snapshot_c.snapshot_id: updated_snapshot_c,
            updated_snapshot_d.snapshot_id: updated_snapshot_d,
        },
        new_snapshots={
            updated_snapshot_a.snapshot_id: updated_snapshot_a,
            updated_snapshot_b.snapshot_id: updated_snapshot_b,
            updated_snapshot_c.snapshot_id: updated_snapshot_c,
            updated_snapshot_d.snapshot_id: updated_snapshot_d,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = PlanBuilder(context_diff, is_dev=True).build()
    assert plan.indirectly_modified == {
        updated_snapshot_a.snapshot_id: {
            updated_snapshot_b.snapshot_id,
            updated_snapshot_c.snapshot_id,
            updated_snapshot_d.snapshot_id,
        }
    }

    assert plan.directly_modified == {updated_snapshot_a.snapshot_id}

    assert updated_snapshot_a.change_category == SnapshotChangeCategory.BREAKING
    assert updated_snapshot_b.change_category == SnapshotChangeCategory.INDIRECT_BREAKING
    assert updated_snapshot_c.change_category == SnapshotChangeCategory.INDIRECT_BREAKING
    assert updated_snapshot_d.change_category == SnapshotChangeCategory.INDIRECT_BREAKING

    assert not updated_snapshot_a.is_forward_only
    assert updated_snapshot_b.is_forward_only
    assert not updated_snapshot_c.is_forward_only
    assert not updated_snapshot_d.is_forward_only

    deployability_index = DeployabilityIndex.create(
        {
            updated_snapshot_a.snapshot_id: updated_snapshot_a,
            updated_snapshot_b.snapshot_id: updated_snapshot_b,
            updated_snapshot_c.snapshot_id: updated_snapshot_c,
        }
    )
    assert deployability_index.is_representative(updated_snapshot_a)
    assert not deployability_index.is_representative(updated_snapshot_b)
    assert not deployability_index.is_representative(updated_snapshot_c)


def test_added_model_with_forward_only_parent(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(SqlModel(name="a", query=parse_one("select 1 as a, ds")))
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING, forward_only=True)

    snapshot_b = make_snapshot(SqlModel(name="b", query=parse_one("select a, ds from a")))

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot_b.snapshot_id},
        removed_snapshots={},
        modified_snapshots={},
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        new_snapshots={snapshot_b.snapshot_id: snapshot_b},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, is_dev=True).build()
    assert snapshot_b.change_category == SnapshotChangeCategory.BREAKING
    assert not snapshot_b.is_forward_only


def test_added_forward_only_model(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1 as a, ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        )
    )

    snapshot_b = make_snapshot(SqlModel(name="b", query=parse_one("select a, ds from a")))

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot_a.snapshot_id, snapshot_b.snapshot_id},
        removed_snapshots={},
        modified_snapshots={},
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        new_snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff).build()
    assert snapshot_a.change_category == SnapshotChangeCategory.BREAKING
    assert snapshot_b.change_category == SnapshotChangeCategory.BREAKING


@time_machine.travel("2026-08-22 15:00:00 UTC")
def test_disable_restatement(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1, ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds", disable_restatement=True),
        )
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot.snapshot_id: snapshot},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = PlanBuilder(context_diff, restate_models=['"a"']).build()
    assert not plan.restatements

    # Effective from doesn't apply to snapshots for which restatements are disabled.
    plan = PlanBuilder(context_diff, forward_only=True, effective_from="2023-01-01").build()
    assert plan.effective_from == "2023-01-01"
    assert snapshot.effective_from is None

    # Restatements should still be supported when in dev.
    plan = PlanBuilder(context_diff, is_dev=True, restate_models=['"a"']).build()
    assert plan.restatements == {
        snapshot.snapshot_id: (to_timestamp(plan.start), to_timestamp(to_date("tomorrow")))
    }

    # We don't want to restate a disable_restatement model if it is unpaused since that would be mean we are violating
    # the model kind property
    snapshot.unpaused_ts = 9999999999
    plan = PlanBuilder(context_diff, is_dev=True, restate_models=['"a"']).build()
    assert plan.restatements == {}


def test_revert_to_previous_value(make_snapshot, mocker: MockerFixture):
    """
    Make sure we can revert to previous snapshots with intervals if it already exists and not modify
    it's existing change category
    """
    old_snapshot_a = make_snapshot(
        SqlModel(name="a", query=parse_one("select 1, ds"), depends_on=set())
    )
    old_snapshot_b = make_snapshot(
        SqlModel(name="b", query=parse_one("select 1, ds FROM a"), depends_on={"a"})
    )
    snapshot_a = make_snapshot(
        SqlModel(name="a", query=parse_one("select 2, ds"), depends_on=set())
    )
    snapshot_b = make_snapshot(
        SqlModel(name="b", query=parse_one("select 1, ds FROM a"), depends_on={"a"})
    )
    snapshot_b.categorize_as(SnapshotChangeCategory.BREAKING, forward_only=True)
    snapshot_b.add_interval("2022-01-01", now())

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            snapshot_a.name: (snapshot_a, old_snapshot_a),
            snapshot_b.name: (snapshot_b, old_snapshot_b),
        },
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        new_snapshots={snapshot_a.snapshot_id: snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan_builder = PlanBuilder(context_diff)
    plan_builder.set_choice(snapshot_a, SnapshotChangeCategory.BREAKING)
    plan_builder.build()
    # Make sure it does not get assigned INDIRECT_BREAKING
    assert snapshot_b.change_category == SnapshotChangeCategory.BREAKING
    assert snapshot_b.is_forward_only


test_add_restatement_fixtures = [
    (
        "No dependencies single depends on self",
        {
            '"a"': {},
            '"b"': {},
        },
        {'"b"'},
        {'"a"', '"b"'},
        "1 week ago",
        "1 week ago",
        "1 day ago",
        {
            '"a"': ("1 week ago", "6 days ago"),
            '"b"': ("1 week ago", "today"),
        },
    ),
    (
        "Simple dependency with leaf depends on self",
        {
            '"a"': {},
            '"b"': {'"a"'},
        },
        {'"b"'},
        {'"a"', '"b"'},
        "1 week ago",
        "1 week ago",
        "1 day ago",
        {
            '"a"': ("1 week ago", "6 days ago"),
            '"b"': ("1 week ago", "today"),
        },
    ),
    (
        "Simple dependency with root depends on self",
        {
            '"a"': {},
            '"b"': {'"a"'},
        },
        {'"a"'},
        {'"a"', '"b"'},
        "1 week ago",
        "1 week ago",
        "1 day ago",
        {
            '"a"': ("1 week ago", "today"),
            '"b"': ("1 week ago", "today"),
        },
    ),
    (
        "Two unrelated subgraphs with root depends on self",
        {
            '"a"': {},
            '"b"': {},
            '"c"': {'"a"'},
            '"d"': {'"b"'},
        },
        {'"a"'},
        {'"a"', '"b"'},
        "1 week ago",
        "1 week ago",
        "1 day ago",
        {
            '"a"': ("1 week ago", "today"),
            '"b"': ("1 week ago", "6 days ago"),
            '"c"': ("1 week ago", "today"),
            '"d"': ("1 week ago", "6 days ago"),
        },
    ),
    (
        "Simple root depends on self with adjusted execution time",
        {
            '"a"': {},
            '"b"': {'"a"'},
        },
        {'"a"'},
        {'"a"', '"b"'},
        "1 week ago",
        "1 week ago",
        "3 day ago",
        {
            '"a"': ("1 week ago", "2 days ago"),
            '"b"': ("1 week ago", "2 days ago"),
        },
    ),
    (
        """
        a -> c -> d
        b -> c -> e -> g
        b -> f -> g
        c depends on self
        restate a and b
        """,
        {
            '"a"': {},
            '"b"': {},
            '"c"': {'"a"', '"b"'},
            '"d"': {'"c"'},
            '"e"': {'"c"'},
            '"f"': {'"b"'},
            '"g"': {'"f"', '"e"'},
        },
        {'"c"'},
        {'"a"', '"b"'},
        "1 week ago",
        "1 week ago",
        "1 day ago",
        {
            '"a"': ("1 week ago", "6 days ago"),
            '"b"': ("1 week ago", "6 days ago"),
            '"c"': ("1 week ago", "today"),
            '"d"': ("1 week ago", "today"),
            '"e"': ("1 week ago", "today"),
            '"f"': ("1 week ago", "6 days ago"),
            '"g"': ("1 week ago", "today"),
        },
    ),
    (
        """
        a -> c -> d
        b -> c -> e -> g
        b -> f -> g
        c depends on self
        restate e
        """,
        {
            '"a"': {},
            '"b"': {},
            '"c"': {'"a"', '"b"'},
            '"d"': {'"c"'},
            '"e"': {'"c"'},
            '"f"': {'"b"'},
            '"g"': {'"f"', '"e"'},
        },
        {'"c"'},
        {'"e"'},
        "1 week ago",
        "1 week ago",
        "1 day ago",
        {
            '"e"': ("1 week ago", "6 days ago"),
            '"g"': ("1 week ago", "6 days ago"),
        },
    ),
]


@pytest.mark.parametrize(
    "graph,depends_on_self_names,restatement_names,start,end,execution_time,expected",
    [test[1:] for test in test_add_restatement_fixtures],
    ids=[test[0] for test in test_add_restatement_fixtures],
)
def test_add_restatements(
    graph: t.Dict[str, t.Set[str]],
    depends_on_self_names: t.Set[str],
    restatement_names: t.Set[str],
    start: str,
    end: str,
    execution_time: str,
    expected: t.Dict[str, t.Tuple[str, str]],
    make_snapshot,
    mocker,
):
    dag = DAG(graph)
    snapshots: t.Dict[str, Snapshot] = {}
    for snapshot_name in dag:
        depends_on = dag.upstream(snapshot_name)
        snapshot = make_snapshot(
            SqlModel(
                name=snapshot_name,
                kind=IncrementalByTimeRangeKind(time_column="ds"),
                cron="@daily",
                start="1 week ago",
                query=parse_one(
                    f"SELECT 1 FROM {snapshot_name}"
                    if snapshot_name in depends_on_self_names
                    else "SELECT 1"
                ),
                depends_on=depends_on,
            ),
            nodes={
                upstream_snapshot_name: snapshots[upstream_snapshot_name].model
                for upstream_snapshot_name in depends_on
            },
        )
        snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
        snapshots[snapshot_name] = snapshot

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot.snapshot_id: snapshot for snapshot in snapshots.values()},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = PlanBuilder(
        context_diff,
        start=to_date(start),
        end=to_date(end),
        execution_time=to_date(execution_time),
        restate_models=restatement_names,
    ).build()

    assert {s_id.name: interval for s_id, interval in plan.restatements.items()} == {
        name: (to_timestamp(to_date(start)), to_timestamp(to_date(end)))
        for name, (start, end) in expected.items()
    }


def test_dev_plan_depends_past(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(
        SqlModel(
            name="a",
            # self reference query so it depends_on_self
            query=parse_one("select 1, ds FROM a"),
            start="2023-01-01",
            kind=IncrementalByTimeRangeKind(time_column="ds"),
        ),
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    snapshot_child = make_snapshot(
        SqlModel(
            name="a_child",
            query=parse_one("select 1, ds FROM a"),
            start="2023-01-01",
            kind=IncrementalByTimeRangeKind(time_column="ds"),
        ),
        nodes={'"a"': snapshot.model},
    )
    snapshot_child.categorize_as(SnapshotChangeCategory.BREAKING)
    unrelated_snapshot = make_snapshot(
        SqlModel(
            name="b",
            query=parse_one("select 1, ds"),
            start="2023-01-01",
            kind=IncrementalByTimeRangeKind(time_column="ds"),
        ),
    )
    unrelated_snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    assert snapshot.depends_on_self
    assert not snapshot_child.depends_on_self
    assert not unrelated_snapshot.depends_on_self
    assert snapshot_child.model.depends_on == {'"a"'}
    assert snapshot_child.parents == (snapshot.snapshot_id,)
    assert unrelated_snapshot.model.depends_on == set()

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot.snapshot_id, snapshot_child.snapshot_id, unrelated_snapshot.snapshot_id},
        removed_snapshots={},
        modified_snapshots={},
        snapshots={
            snapshot.snapshot_id: snapshot,
            snapshot_child.snapshot_id: snapshot_child,
            unrelated_snapshot.snapshot_id: unrelated_snapshot,
        },
        new_snapshots={
            snapshot.snapshot_id: snapshot,
            snapshot_child.snapshot_id: snapshot_child,
            unrelated_snapshot.snapshot_id: unrelated_snapshot,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    dev_plan_start_aligned = PlanBuilder(
        context_diff, start="2023-01-01", end="2023-01-10", is_dev=True
    ).build()
    assert len(dev_plan_start_aligned.new_snapshots) == 3
    assert sorted([x.name for x in dev_plan_start_aligned.new_snapshots]) == [
        '"a"',
        '"a_child"',
        '"b"',
    ]
    assert dev_plan_start_aligned.directly_modified == {
        snapshot.snapshot_id,
        snapshot_child.snapshot_id,
        unrelated_snapshot.snapshot_id,
    }
    assert dev_plan_start_aligned.indirectly_modified == {}

    dev_plan_start_ahead_of_model = PlanBuilder(
        context_diff, start="2023-01-02", end="2023-01-10", is_dev=True
    ).build()
    assert len(dev_plan_start_ahead_of_model.new_snapshots) == 3
    assert not dev_plan_start_ahead_of_model.deployability_index.is_deployable(snapshot)
    assert not dev_plan_start_ahead_of_model.deployability_index.is_deployable(snapshot_child)
    assert dev_plan_start_ahead_of_model.deployability_index.is_deployable(unrelated_snapshot)
    assert dev_plan_start_ahead_of_model.directly_modified == {
        snapshot.snapshot_id,
        snapshot_child.snapshot_id,
        unrelated_snapshot.snapshot_id,
    }
    assert dev_plan_start_ahead_of_model.indirectly_modified == {}


def test_dev_plan_depends_past_non_deployable(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(
        SqlModel(
            name="a",
            # self reference query so it depends_on_self
            query=parse_one("select 1, ds FROM a"),
            start="2023-01-01",
            kind=IncrementalByTimeRangeKind(time_column="ds"),
        ),
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    updated_snapshot = make_snapshot(
        SqlModel(
            **{
                **snapshot.model.dict(),
                "query": parse_one("select 1, ds, 2 FROM a"),
            }
        ),
    )

    snapshot_child = make_snapshot(
        SqlModel(
            name="a_child",
            query=parse_one("select 1, ds FROM a"),
            start="2023-01-01",
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        ),
        nodes={'"a"': updated_snapshot.model},
    )
    unrelated_snapshot = make_snapshot(
        SqlModel(
            name="b",
            query=parse_one("select 1, ds"),
            start="2023-01-01",
            kind=IncrementalByTimeRangeKind(time_column="ds"),
        ),
    )

    assert updated_snapshot.depends_on_self
    assert not snapshot_child.depends_on_self
    assert not unrelated_snapshot.depends_on_self
    assert snapshot_child.model.depends_on == {'"a"'}
    assert snapshot_child.parents == (updated_snapshot.snapshot_id,)
    assert unrelated_snapshot.model.depends_on == set()

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot_child.snapshot_id, unrelated_snapshot.snapshot_id},
        removed_snapshots={},
        modified_snapshots={snapshot.name: (updated_snapshot, snapshot)},
        snapshots={
            updated_snapshot.snapshot_id: updated_snapshot,
            snapshot_child.snapshot_id: snapshot_child,
            unrelated_snapshot.snapshot_id: unrelated_snapshot,
        },
        new_snapshots={
            updated_snapshot.snapshot_id: snapshot,
            snapshot_child.snapshot_id: snapshot_child,
            unrelated_snapshot.snapshot_id: unrelated_snapshot,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    def new_builder(start, end):
        builder = PlanBuilder(context_diff, start=start, end=end, is_dev=True)
        builder.set_choice(updated_snapshot, SnapshotChangeCategory.BREAKING)
        builder.set_choice(snapshot_child, SnapshotChangeCategory.BREAKING)
        builder.set_choice(unrelated_snapshot, SnapshotChangeCategory.BREAKING)
        return builder

    dev_plan_start_aligned = new_builder("2023-01-01", "2023-01-10").build()
    assert sorted([x.name for x in dev_plan_start_aligned.new_snapshots]) == [
        '"a"',
        '"a_child"',
        '"b"',
    ]


def test_restatement_intervals_after_updating_start(sushi_context: Context):
    plan = sushi_context.plan(no_prompts=True, restate_models=["sushi.waiter_revenue_by_day"])
    snapshot_id = [
        snapshot.snapshot_id
        for snapshot in plan.snapshots
        if snapshot.name == '"memory"."sushi"."waiter_revenue_by_day"'
    ][0]
    restatement_interval = plan.restatements[snapshot_id]
    assert restatement_interval[0] == to_timestamp(plan.start)

    new_start = yesterday_ds()
    plan = sushi_context.plan(
        no_prompts=True, restate_models=["sushi.waiter_revenue_by_day"], start=new_start
    )
    new_restatement_interval = plan.restatements[snapshot_id]
    assert new_restatement_interval[0] == to_timestamp(new_start)
    assert new_restatement_interval != restatement_interval


def test_models_selected_for_backfill(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(SqlModel(name="a", query=parse_one("select 1 as one, ds")))
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_b = make_snapshot(
        SqlModel(name="b", query=parse_one("select one, ds from a")),
        nodes={'"a"': snapshot_a.model},
    )
    snapshot_b.categorize_as(SnapshotChangeCategory.BREAKING)

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot_b.snapshot_id},
        removed_snapshots={},
        modified_snapshots={},
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        new_snapshots={snapshot_b.snapshot_id: snapshot_b},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = PlanBuilder(context_diff).build()
    assert plan.is_selected_for_backfill('"a"')
    assert plan.is_selected_for_backfill('"b"')
    assert plan.models_to_backfill is None
    assert {i.snapshot_id for i in plan.missing_intervals} == {
        snapshot_a.snapshot_id,
        snapshot_b.snapshot_id,
    }

    plan = PlanBuilder(context_diff, is_dev=True, backfill_models={'"a"'}).build()
    assert plan.is_selected_for_backfill('"a"')
    assert not plan.is_selected_for_backfill('"b"')
    assert plan.models_to_backfill == {'"a"'}
    assert {i.snapshot_id for i in plan.missing_intervals} == {snapshot_a.snapshot_id}
    assert plan.environment.promoted_snapshot_ids == [snapshot_a.snapshot_id]

    plan = PlanBuilder(context_diff, is_dev=True, backfill_models={'"b"'}).build()
    assert plan.is_selected_for_backfill('"a"')
    assert plan.is_selected_for_backfill('"b"')
    assert plan.models_to_backfill == {'"a"', '"b"'}
    assert {i.snapshot_id for i in plan.missing_intervals} == {
        snapshot_a.snapshot_id,
        snapshot_b.snapshot_id,
    }
    assert plan.environment.promoted_snapshot_ids == [snapshot_b.snapshot_id]


def test_categorized_uncategorized(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(SqlModel(name="a", query=parse_one("select 1, ds")))
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    new_snapshot = make_snapshot(SqlModel(name="a", query=parse_one("select 2, ds")))

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={new_snapshot.name: (new_snapshot, snapshot)},
        snapshots={new_snapshot.snapshot_id: new_snapshot},
        new_snapshots={new_snapshot.snapshot_id: new_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan_builder = PlanBuilder(context_diff, auto_categorization_enabled=False)

    plan = plan_builder.build()
    assert plan.uncategorized == [new_snapshot]
    assert not plan.categorized

    plan_builder.set_choice(new_snapshot, SnapshotChangeCategory.NON_BREAKING)

    plan = plan_builder.build()
    assert not plan.uncategorized
    assert plan.categorized == [new_snapshot]


def test_environment_previous_finalized_snapshots(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(SqlModel(name="a", query=parse_one("select 1 as one, ds")))
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)

    updated_snapshot_a = make_snapshot(SqlModel(name="a", query=parse_one("select 4 as four, ds")))
    updated_snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_b = make_snapshot(SqlModel(name="b", query=parse_one("select 2 as two, ds")))
    snapshot_b.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_c = make_snapshot(SqlModel(name="c", query=parse_one("select 3 as three, ds")))
    snapshot_c.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_d = make_snapshot(SqlModel(name="d", query=parse_one("select 5 as five, ds")))
    snapshot_d.categorize_as(SnapshotChangeCategory.BREAKING)

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=False,
        is_unfinalized_environment=True,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot_b.snapshot_id},
        removed_snapshots={snapshot_c.snapshot_id: snapshot_c.table_info},
        modified_snapshots={snapshot_a.name: (updated_snapshot_a, snapshot_a)},
        snapshots={
            updated_snapshot_a.snapshot_id: updated_snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
            snapshot_d.snapshot_id: snapshot_d,
        },
        new_snapshots={
            snapshot_b.snapshot_id: snapshot_b,
            updated_snapshot_a.snapshot_id: updated_snapshot_a,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=[snapshot_c.table_info, snapshot_d.table_info],
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = PlanBuilder(context_diff).build()
    assert set(plan.environment.previous_finalized_snapshots or []) == {
        snapshot_c.table_info,
        snapshot_d.table_info,
    }

    context_diff.is_unfinalized_environment = False

    plan = PlanBuilder(context_diff).build()
    assert set(plan.environment.previous_finalized_snapshots or []) == {
        snapshot_a.table_info,
        snapshot_c.table_info,
        snapshot_d.table_info,
    }


def test_metadata_change(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(
        SqlModel(
            name="a",
            dialect="duckdb",
            query=parse_one("select 1, ds"),
            kind=dict(name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds"),
        )
    )

    # Simulate a direct change.
    updated_snapshot = make_snapshot(
        SqlModel(
            **{
                **snapshot.model.dict(),
                "owner": "new_owner",
            }
        )
    )

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={snapshot.name: (updated_snapshot, snapshot)},
        snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = PlanBuilder(context_diff, is_dev=True).build()

    assert (
        plan.snapshots[updated_snapshot.snapshot_id].change_category
        == SnapshotChangeCategory.METADATA
    )


def test_plan_start_when_preview_enabled(make_snapshot, mocker: MockerFixture):
    model_start = "2024-01-01"
    model = SqlModel(
        name="a",
        query=parse_one("select 1, ds"),
        dialect="duckdb",
        kind=dict(
            name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds", forward_only=True
        ),
        start=model_start,
    )

    snapshot = make_snapshot(model)
    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot.snapshot_id},
        removed_snapshots={},
        modified_snapshots={},
        snapshots={
            snapshot.snapshot_id: snapshot,
        },
        new_snapshots={snapshot.snapshot_id: snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    default_start_for_preview = "2024-06-09"

    plan_builder = PlanBuilder(
        context_diff,
        default_start=default_start_for_preview,
        is_dev=True,
        enable_preview=True,
    )
    assert plan_builder.build().start == default_start_for_preview

    # When a model is modified then the backfill should be a preview.
    snapshot = make_snapshot(model)
    context_diff.added = set()
    context_diff.modified_snapshots = {snapshot.name: (snapshot, snapshot)}

    plan_builder = PlanBuilder(
        context_diff,
        default_start=default_start_for_preview,
        is_dev=True,
        enable_preview=True,
    )
    assert plan_builder.build().start == default_start_for_preview


def test_end_override_per_model(make_snapshot):
    snapshot = make_snapshot(SqlModel(name="a", query=parse_one("select 1, ds")))
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    new_snapshot = make_snapshot(SqlModel(name="a", query=parse_one("select 2, ds")))

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={new_snapshot.name: (new_snapshot, snapshot)},
        snapshots={new_snapshot.snapshot_id: new_snapshot},
        new_snapshots={new_snapshot.snapshot_id: new_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan_builder = PlanBuilder(
        context_diff,
        end_override_per_model={snapshot.name: to_datetime("2023-01-09")},
    )
    assert plan_builder.build().end_override_per_model == {snapshot.name: to_datetime("2023-01-09")}

    # User-provided end should take precedence.
    plan_builder = PlanBuilder(
        context_diff,
        end_override_per_model={snapshot.name: to_datetime("2023-01-09")},
        end="2023-01-10",
        is_dev=True,
    )
    assert plan_builder.build().end_override_per_model is None


def test_unaligned_start_model_with_forward_only_preview(make_snapshot):
    snapshot_a = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1, ds"),
            kind=dict(
                name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, forward_only=True, time_column="ds"
            ),
        )
    )
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING)

    new_snapshot_a = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 2, ds"),
            kind=dict(
                name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, forward_only=True, time_column="ds"
            ),
        )
    )
    new_snapshot_a.previous_versions = snapshot_a.all_versions
    new_snapshot_a.unpaused_ts = 1

    snapshot_b = make_snapshot(
        SqlModel(
            name="b",
            query=parse_one("select 1 AS key"),
            kind=dict(name=ModelKindName.INCREMENTAL_BY_UNIQUE_KEY, unique_key="key"),
            start="2024-01-01",
            depends_on={"a"},
        ),
        nodes={new_snapshot_a.name: new_snapshot_a.model},
    )

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot_b.snapshot_id},
        removed_snapshots={},
        snapshots={new_snapshot_a.snapshot_id: new_snapshot_a, snapshot_b.snapshot_id: snapshot_b},
        new_snapshots={
            new_snapshot_a.snapshot_id: new_snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
        },
        modified_snapshots={snapshot_a.name: (new_snapshot_a, snapshot_a)},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan_builder = PlanBuilder(
        context_diff,
        enable_preview=True,
        is_dev=True,
    )
    plan = plan_builder.build()

    assert set(plan.restatements) == {new_snapshot_a.snapshot_id, snapshot_b.snapshot_id}
    assert not plan.deployability_index.is_deployable(new_snapshot_a)
    assert not plan.deployability_index.is_deployable(snapshot_b)


def _make_forward_only_preview_context_diff(make_snapshot):
    old_snapshot = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1, ds"),
            kind=dict(
                name=ModelKindName.INCREMENTAL_BY_TIME_RANGE,
                forward_only=True,
                time_column="ds",
            ),
            start="2025-01-01",
        )
    )
    old_snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    new_snapshot = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 2, ds"),
            kind=dict(
                name=ModelKindName.INCREMENTAL_BY_TIME_RANGE,
                forward_only=True,
                time_column="ds",
            ),
            start="2025-01-01",
        )
    )
    new_snapshot.previous_versions = old_snapshot.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        snapshots={new_snapshot.snapshot_id: new_snapshot},
        new_snapshots={new_snapshot.snapshot_id: new_snapshot},
        modified_snapshots={old_snapshot.name: (new_snapshot, old_snapshot)},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    return context_diff, new_snapshot


def test_forward_only_preview_start_does_not_override_implicit_backfill_start(make_snapshot):
    context_diff, new_snapshot = _make_forward_only_preview_context_diff(make_snapshot)

    normal_old_snapshot = make_snapshot(
        SqlModel(
            name="normal",
            query=parse_one("select 1, ds"),
            dialect="duckdb",
            kind=dict(name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds"),
            start="2025-01-01",
        )
    )
    normal_old_snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    normal_new_snapshot = make_snapshot(
        SqlModel(
            name="normal",
            query=parse_one("select 2, ds"),
            dialect="duckdb",
            kind=dict(name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds"),
            start="2025-01-01",
        )
    )
    normal_new_snapshot.previous_versions = normal_old_snapshot.all_versions

    context_diff.modified_snapshots[normal_new_snapshot.name] = (
        normal_new_snapshot,
        normal_old_snapshot,
    )
    context_diff.snapshots[normal_new_snapshot.snapshot_id] = normal_new_snapshot
    context_diff.new_snapshots[normal_new_snapshot.snapshot_id] = normal_new_snapshot

    plan = PlanBuilder(
        context_diff,
        default_start="2025-01-01",
        end="2025-01-04",
        preview_start="2025-01-03",
        skip_backfill=False,
        is_dev=True,
        enable_preview=True,
    ).build()

    assert plan.start == "2025-01-01"
    assert plan.restatements == {
        new_snapshot.snapshot_id: (
            to_timestamp("2025-01-03"),
            to_timestamp("2025-01-05"),
        )
    }
    missing_intervals = {i.snapshot_id: i.intervals for i in plan.missing_intervals}
    assert missing_intervals[normal_new_snapshot.snapshot_id] == [
        (to_timestamp("2025-01-01"), to_timestamp("2025-01-02")),
        (to_timestamp("2025-01-02"), to_timestamp("2025-01-03")),
        (to_timestamp("2025-01-03"), to_timestamp("2025-01-04")),
        (to_timestamp("2025-01-04"), to_timestamp("2025-01-05")),
    ]


def test_forward_only_preview_start_follows_implicit_plan_start_updates(make_snapshot):
    context_diff, new_snapshot = _make_forward_only_preview_context_diff(make_snapshot)

    plan_builder = PlanBuilder(
        context_diff,
        default_start="2025-01-03",
        end="2025-01-04",
        is_dev=True,
        forward_only=True,
        enable_preview=True,
    )

    assert plan_builder.build().restatements == {
        new_snapshot.snapshot_id: (
            to_timestamp("2025-01-03"),
            to_timestamp("2025-01-05"),
        )
    }

    assert plan_builder.set_effective_from("2025-01-01").build().restatements == {
        new_snapshot.snapshot_id: (
            to_timestamp("2025-01-01"),
            to_timestamp("2025-01-05"),
        )
    }

    assert plan_builder.set_start("2025-01-02").build().restatements == {
        new_snapshot.snapshot_id: (
            to_timestamp("2025-01-02"),
            to_timestamp("2025-01-05"),
        )
    }


@time_machine.travel("2026-06-02 00:00:00 UTC")
def test_forward_only_preview_uses_preview_start(make_snapshot):
    context_diff, new_snapshot = _make_forward_only_preview_context_diff(make_snapshot)

    plan = PlanBuilder(
        context_diff,
        start="2025-01-01",
        preview_start="yesterday",
        preview_min_intervals=1,
        enable_preview=True,
        is_dev=True,
    ).build()

    assert plan.start == "2025-01-01"
    assert plan.restatements == {
        new_snapshot.snapshot_id: (
            to_timestamp("2026-06-01"),
            to_timestamp("2026-06-02"),
        )
    }


@time_machine.travel("2026-06-02 00:00:00 UTC")
def test_forward_only_preview_min_intervals_expands_preview_start(make_snapshot):
    context_diff, new_snapshot = _make_forward_only_preview_context_diff(make_snapshot)

    plan = PlanBuilder(
        context_diff,
        start="2025-01-01",
        preview_start="now",
        preview_min_intervals=1,
        enable_preview=True,
        is_dev=True,
    ).build()

    assert plan.restatements == {
        new_snapshot.snapshot_id: (
            to_timestamp("2026-06-01"),
            to_timestamp("2026-06-02"),
        )
    }


@time_machine.travel("2026-06-02 00:00:00 UTC")
def test_forward_only_preview_start_can_exceed_preview_min_intervals(make_snapshot):
    context_diff, new_snapshot = _make_forward_only_preview_context_diff(make_snapshot)

    plan = PlanBuilder(
        context_diff,
        start="2025-01-01",
        preview_start="2025-01-01",
        preview_min_intervals=1,
        enable_preview=True,
        is_dev=True,
    ).build()

    assert plan.restatements == {
        new_snapshot.snapshot_id: (
            to_timestamp("2025-01-01"),
            to_timestamp("2026-06-02"),
        )
    }


def test_restate_production_model_in_dev(make_snapshot, mocker: MockerFixture):
    snapshot = make_snapshot(
        SqlModel(
            name="test_model_a",
            dialect="duckdb",
            query=parse_one("select 1, ds"),
            kind=dict(name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds"),
        )
    )

    prod_snapshot = make_snapshot(
        SqlModel(
            name="test_model_b",
            dialect="duckdb",
            query=parse_one("select 2, ds"),
            kind=dict(name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds"),
        )
    )
    prod_snapshot.unpaused_ts = 1

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=False,
        is_unfinalized_environment=True,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot.snapshot_id: snapshot, prod_snapshot.snapshot_id: prod_snapshot},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    mock_console = mocker.Mock()

    plan = PlanBuilder(
        context_diff,
        is_dev=True,
        restate_models={snapshot.name, prod_snapshot.name},
        console=mock_console,
    ).build()

    assert len(plan.restatements) == 1
    assert prod_snapshot.snapshot_id not in plan.restatements

    mock_console.log_warning.assert_called_once_with(
        "Cannot restate model '\"test_model_b\"' because the current version is used in production. "
        "Run the restatement against the production environment instead to restate this model."
    )


@time_machine.travel("2025-02-23 15:00:00 UTC")
def test_restate_daily_to_monthly(make_snapshot, mocker: MockerFixture):
    snapshot_a = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1 as one"),
            cron="@daily",
            start="2025-01-01",
        ),
    )

    snapshot_b = make_snapshot(
        SqlModel(
            name="b",
            query=parse_one("select one from a"),
            cron="@monthly",
            start="2025-01-01",
        ),
        nodes={'"a"': snapshot_a.model},
    )

    snapshot_c = make_snapshot(
        SqlModel(
            name="c",
            query=parse_one("select one from b"),
            cron="@daily",
            start="2025-01-01",
        ),
        nodes={
            '"a"': snapshot_a.model,
            '"b"': snapshot_b.model,
        },
    )

    snapshot_d = make_snapshot(
        SqlModel(
            name="d",
            query=parse_one("select one from b union all select one from a"),
            cron="@daily",
            start="2025-01-01",
        ),
        nodes={
            '"a"': snapshot_a.model,
            '"b"': snapshot_b.model,
        },
    )
    snapshot_e = make_snapshot(
        SqlModel(
            name="e",
            query=parse_one("select one from b"),
            cron="@daily",
            start="2025-01-01",
        ),
        nodes={
            '"a"': snapshot_a.model,
            '"b"': snapshot_b.model,
        },
    )

    context_diff = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=True,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={
            snapshot_a.snapshot_id: snapshot_a,
            snapshot_b.snapshot_id: snapshot_b,
            snapshot_c.snapshot_id: snapshot_c,
            snapshot_d.snapshot_id: snapshot_d,
            snapshot_e.snapshot_id: snapshot_e,
        },
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan = PlanBuilder(
        context_diff,
        restate_models=[snapshot_a.name, snapshot_e.name],
        start="2025-02-15",
        end="2025-02-20",
    ).build()

    assert plan.restatements == {
        snapshot_a.snapshot_id: (1739577600000, 1740355200000),
        snapshot_b.snapshot_id: (1738368000000, 1740787200000),
        snapshot_c.snapshot_id: (1739577600000, 1740355200000),
        snapshot_d.snapshot_id: (1739577600000, 1740355200000),
        snapshot_e.snapshot_id: (1739577600000, 1740355200000),
    }


def test_plan_environment_statements_diff(make_snapshot):
    snapshot = make_snapshot(
        SqlModel(
            name="test_model_a",
            dialect="duckdb",
            query=parse_one("select 1, ds"),
            kind=dict(name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds"),
        )
    )

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=False,
        is_unfinalized_environment=True,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot.snapshot_id: snapshot},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        environment_statements=[
            EnvironmentStatements(
                before_all=["CREATE OR REPLACE TABLE table_1 AS SELECT 1", "@test_macro()"],
                after_all=["CREATE OR REPLACE TABLE table_2 AS SELECT 2"],
                python_env={
                    "test_macro": Executable(
                        payload="def test_macro(evaluator):\n    return 'one'"
                    ),
                },
            )
        ],
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
    )

    assert context_diff.has_changes
    assert context_diff.has_environment_statements_changes

    console_output, terminal_console = create_test_console()
    for _, diff in context_diff.environment_statements_diff():
        terminal_console._print(diff)
    output = console_output.getvalue()
    stripped = strip_ansi_codes(output)

    expected_output = (
        "before_all:\n"
        "  + CREATE OR REPLACE TABLE table_1 AS SELECT 1\n"
        "  + @test_macro()\n\n"
        "after_all:\n"
        "  + CREATE OR REPLACE TABLE table_2 AS SELECT 2"
    )
    assert stripped == expected_output
    console_output.close()

    # Validate with python env included
    console_output, terminal_console = create_test_console()
    for _, diff in context_diff.environment_statements_diff(include_python_env=True):
        terminal_console._print(diff)
    output = console_output.getvalue()
    stripped = strip_ansi_codes(output)
    expected_output = (
        "before_all:\n"
        "  + CREATE OR REPLACE TABLE table_1 AS SELECT 1\n"
        "  + @test_macro()\n\n"
        "after_all:\n"
        "  + CREATE OR REPLACE TABLE table_2 AS SELECT 2\n\n"
        "dependencies:\n"
        "@@ -0,0 +1,2 @@\n\n"
        "+def test_macro(evaluator):\n"
        "+    return 'one'"
    )
    assert stripped == expected_output
    console_output.close()


def test_set_choice_for_forward_only_model(make_snapshot):
    snapshot = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1, ds"),
            dialect="duckdb",
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        )
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    updated_snapshot = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 3, ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
            dialect="duckdb",
        )
    )
    updated_snapshot.previous_versions = snapshot.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={updated_snapshot.name: (updated_snapshot, snapshot)},
        snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        new_snapshots={updated_snapshot.snapshot_id: updated_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan_builder = PlanBuilder(context_diff, is_dev=True)
    plan_builder.set_choice(updated_snapshot, SnapshotChangeCategory.BREAKING)

    plan = plan_builder.build()
    assert (
        plan.snapshots[updated_snapshot.snapshot_id].change_category
        == SnapshotChangeCategory.BREAKING
    )
    assert plan.snapshots[updated_snapshot.snapshot_id].is_forward_only


def test_user_provided_flags(sushi_context: Context):
    expected_flags = {
        "run": True,
        "execution_time": "2025-01-01",
    }
    plan_a = sushi_context.plan(no_prompts=True, run=True, execution_time="2025-01-01")
    assert plan_a.user_provided_flags == expected_flags
    evaluatable_plan = plan_a.to_evaluatable()
    assert evaluatable_plan.user_provided_flags == expected_flags

    plan_b = sushi_context.plan()
    assert plan_b.user_provided_flags == {}
    evaluatable_plan_b = plan_b.to_evaluatable()
    assert evaluatable_plan_b.user_provided_flags == {}

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )
    plan_builder = PlanBuilder(
        context_diff,
        forward_only=True,
        user_provided_flags={"forward_only": True},
    ).build()
    assert plan_builder.user_provided_flags == {"forward_only": True}
    plan_builder = PlanBuilder(
        context_diff,
    ).build()
    assert plan_builder.user_provided_flags == None


@time_machine.travel(now())
@pytest.mark.parametrize(
    "input,output",
    [
        # execution_time, start, end
        (
            # no execution time, start or end
            (None, None, None),
            # execution time defaults to now()
            # start defaults to 1 day before execution time
            # end defaults to execution_time
            (now(), yesterday_ds(), now()),
        ),
        (
            # fixed execution time, no start, no end
            ("2020-01-05", None, None),
            # execution time set to 2020-01-05
            # start defaults to 1 day before execution time
            # end defaults to execution time
            ("2020-01-05", "2020-01-04", "2020-01-05"),
        ),
        (
            # fixed execution time, relative start, no end
            ("2020-01-05", "2 days ago", None),
            # execution time set to 2020-01-05
            # start relative to execution time
            # end defaults to execution time
            ("2020-01-05", "2020-01-03", "2020-01-05"),
        ),
        (
            # fixed execution time, relative start, relative end
            ("2020-01-05", "2 days ago", "1 day ago"),
            # execution time set to 2020-01-05
            # start relative to execution time
            # end relative to execution time
            ("2020-01-05", "2020-01-03", "2020-01-04"),
        ),
        (
            # fixed execution time, fixed start, fixed end
            ("2020-01-05", "2020-01-01", "2020-01-05"),
            # fixed dates are all in the valid range
            ("2020-01-05", "2020-01-01", "2020-01-05"),
        ),
        (
            # fixed execution time, fixed start, fixed end
            ("2020-01-05", "2020-01-05", "2020-01-01"),
            # Error because start is after end
            r"Plan end date.*must be after the plan start date",
        ),
        (
            # fixed execution time, relative start, fixed end beyond fixed execution time
            ("2020-01-05", "2 days ago", "2021-01-01"),
            # Error because end is set to 2021-01-01 which is after the execution time
            r"Plan end date.*cannot be in the future",
        ),
    ],
)
def test_plan_dates_relative_to_execution_time(
    input: t.Tuple[t.Optional[str], ...],
    output: t.Union[str, t.Tuple[t.Optional[str], ...]],
    make_snapshot: t.Callable,
):
    snapshot_a = make_snapshot(
        SqlModel(name="a", query=parse_one("select 1, ds"), dialect="duckdb")
    )

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added={snapshot_a.snapshot_id},
        removed_snapshots={},
        modified_snapshots={},
        snapshots={},
        new_snapshots={snapshot_a.snapshot_id: snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    input_execution_time, input_start, input_end = input

    def _build_plan() -> Plan:
        return PlanBuilder(
            context_diff,
            start=input_start,
            end=input_end,
            execution_time=input_execution_time,
            is_dev=True,
        ).build()

    if isinstance(output, str):
        with pytest.raises(PlanError, match=output):
            _build_plan()
    else:
        output_execution_time, output_start, output_end = output

        plan = _build_plan()
        assert to_datetime(plan.start) == to_datetime(output_start)
        assert to_datetime(plan.end) == to_datetime(output_end)
        assert to_datetime(plan.execution_time) == to_datetime(output_execution_time)


def test_plan_builder_additive_change_error_blocks_plan(make_snapshot):
    """Test that additive changes block plan when on_additive_change=ERROR."""
    # Create models with actual schema differences
    # Use explicit column schemas in CTE so columns_to_types can be determined
    old_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, '2022-01-01'::DATE as ds
            )
            select id, name, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.ERROR,
        ),
    )

    # New model with additional column (additive change)
    new_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, 'email@test.com'::VARCHAR as email, '2022-01-01'::DATE as ds
            )
            select id, name, email, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.ERROR,
        ),
    )

    old_snapshot = make_snapshot(old_model)
    new_snapshot = make_snapshot(new_model)

    # Set previous versions to simulate a modification
    new_snapshot.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="old_data_hash",
                metadata_hash="old_metadata_hash",
            ),
            version="old_version",
            change_category=SnapshotChangeCategory.FORWARD_ONLY,
            dev_table_suffix="dev",
        ),
    )

    context_diff = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={old_snapshot.name: (new_snapshot, old_snapshot)},
        snapshots={
            old_snapshot.snapshot_id: old_snapshot,
            new_snapshot.snapshot_id: new_snapshot,
        },
        new_snapshots={new_snapshot.snapshot_id: new_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    builder = PlanBuilder(context_diff, forward_only=True)

    # Should raise PlanError for additive changes when on_additive_change=ERROR
    with pytest.raises(PlanError, match="additive change"):
        builder.build()


def test_plan_builder_additive_change_warn_allows_plan(make_snapshot):
    """Test that additive changes allow plan with warning when on_additive_change=WARN."""
    old_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, '2022-01-01'::DATE as ds
            )
            select id, name, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.WARN,
        ),
    )

    new_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, 'email@test.com'::VARCHAR as email, '2022-01-01'::DATE as ds
            )
            select id, name, email, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.WARN,
        ),
    )

    old_snapshot = make_snapshot(old_model)
    new_snapshot = make_snapshot(new_model)

    # Set previous versions to simulate a modification
    new_snapshot.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="old_data_hash",
                metadata_hash="old_metadata_hash",
            ),
            version="old_version",
            change_category=SnapshotChangeCategory.FORWARD_ONLY,
            dev_table_suffix="dev",
        ),
    )

    context_diff = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={old_snapshot.name: (new_snapshot, old_snapshot)},
        snapshots={
            old_snapshot.snapshot_id: old_snapshot,
            new_snapshot.snapshot_id: new_snapshot,
        },
        new_snapshots={new_snapshot.snapshot_id: new_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    builder = PlanBuilder(context_diff, forward_only=True)

    # Should log warning but not fail
    with patch.object(builder._console, "log_additive_change") as mock_log_additive:
        plan = builder.build()
        assert plan is not None
        mock_log_additive.assert_called()  # Should have logged an additive change


def test_plan_builder_additive_change_allow_permits_plan(make_snapshot):
    """Test that additive changes are permitted when on_additive_change=ALLOW."""
    old_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, '2022-01-01'::DATE as ds
            )
            select id, name, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.ALLOW,
        ),
    )

    new_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, 'email@test.com'::VARCHAR as email, '2022-01-01'::DATE as ds
            )
            select id, name, email, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.ALLOW,
        ),
    )

    old_snapshot = make_snapshot(old_model)
    new_snapshot = make_snapshot(new_model)

    # Set previous versions to simulate a modification
    new_snapshot.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="old_data_hash",
                metadata_hash="old_metadata_hash",
            ),
            version="old_version",
            change_category=SnapshotChangeCategory.FORWARD_ONLY,
            dev_table_suffix="dev",
        ),
    )

    context_diff = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={old_snapshot.name: (new_snapshot, old_snapshot)},
        snapshots={
            old_snapshot.snapshot_id: old_snapshot,
            new_snapshot.snapshot_id: new_snapshot,
        },
        new_snapshots={new_snapshot.snapshot_id: new_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    builder = PlanBuilder(context_diff, forward_only=True)

    # Should build plan without issues
    plan = builder.build()
    assert plan is not None


def test_plan_builder_additive_change_ignore_skips_validation(make_snapshot):
    """Test that additive changes are ignored when on_additive_change=IGNORE."""
    old_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, '2022-01-01'::DATE as ds
            )
            select id, name, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.IGNORE,
        ),
    )

    new_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, 'email@test.com'::VARCHAR as email, '2022-01-01'::DATE as ds
            )
            select id, name, email, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.IGNORE,
        ),
    )

    old_snapshot = make_snapshot(old_model)
    new_snapshot = make_snapshot(new_model)

    # Set previous versions to simulate a modification
    new_snapshot.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="old_data_hash",
                metadata_hash="old_metadata_hash",
            ),
            version="old_version",
            change_category=SnapshotChangeCategory.FORWARD_ONLY,
            dev_table_suffix="dev",
        ),
    )

    context_diff = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={old_snapshot.name: (new_snapshot, old_snapshot)},
        snapshots={
            old_snapshot.snapshot_id: old_snapshot,
            new_snapshot.snapshot_id: new_snapshot,
        },
        new_snapshots={new_snapshot.snapshot_id: new_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    builder = PlanBuilder(context_diff, forward_only=True)

    # Should build plan without any validation
    with patch("sqlmesh.core.plan.builder.logger.warning") as mock_warning:
        plan = builder.build()
        assert plan is not None
        mock_warning.assert_not_called()  # Should not log any warnings


def test_plan_builder_mixed_destructive_and_additive_changes(make_snapshot):
    """Test scenarios with both destructive and additive changes."""
    # Test case: on_destructive_change=IGNORE, on_additive_change=ERROR
    # Should ignore destructive changes but error on additive changes
    old_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, 'old_value'::VARCHAR as old_col, '2022-01-01'::DATE as ds
            )
            select id, name, old_col, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_destructive_change=OnDestructiveChange.IGNORE,
            on_additive_change=OnAdditiveChange.ERROR,
        ),
    )

    new_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, 'new_value'::VARCHAR as new_col, '2022-01-01'::DATE as ds
            )
            select id, name, new_col, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_destructive_change=OnDestructiveChange.IGNORE,
            on_additive_change=OnAdditiveChange.ERROR,
        ),
    )

    old_snapshot = make_snapshot(old_model)
    new_snapshot = make_snapshot(new_model)

    # Set previous versions to simulate a modification
    new_snapshot.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="old_data_hash",
                metadata_hash="old_metadata_hash",
            ),
            version="old_version",
            change_category=SnapshotChangeCategory.FORWARD_ONLY,
            dev_table_suffix="dev",
        ),
    )

    context_diff = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={old_snapshot.name: (new_snapshot, old_snapshot)},
        snapshots={
            old_snapshot.snapshot_id: old_snapshot,
            new_snapshot.snapshot_id: new_snapshot,
        },
        new_snapshots={new_snapshot.snapshot_id: new_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    builder = PlanBuilder(context_diff, forward_only=True)

    # Should error on additive change (new_col), but ignore destructive change (old_col removal)
    with pytest.raises(PlanError, match="additive change"):
        builder.build()


def test_plan_builder_allow_additive_models_flag(make_snapshot):
    """Test that --allow-additive-model flag overrides on_additive_change=ERROR."""
    old_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, '2022-01-01'::DATE as ds
            )
            select id, name, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.ERROR,
        ),
    )

    # New model with additional column (additive change)
    new_model = SqlModel(
        name="test_model",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, 'email@test.com'::VARCHAR as email, '2022-01-01'::DATE as ds
            )
            select id, name, email, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.ERROR,
        ),
    )

    old_snapshot = make_snapshot(old_model)
    new_snapshot = make_snapshot(new_model)

    # Set previous versions to simulate a modification
    new_snapshot.previous_versions = (
        SnapshotDataVersion(
            fingerprint=SnapshotFingerprint(
                data_hash="old_data_hash",
                metadata_hash="old_metadata_hash",
            ),
            version="old_version",
            change_category=SnapshotChangeCategory.FORWARD_ONLY,
            dev_table_suffix="dev",
        ),
    )

    context_diff = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={new_snapshot.name: (new_snapshot, old_snapshot)},
        snapshots={new_snapshot.snapshot_id: new_snapshot},
        new_snapshots={new_snapshot.snapshot_id: new_snapshot},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    # First, verify that without the flag, the plan fails with additive change error
    builder = PlanBuilder(context_diff, forward_only=True)
    with pytest.raises(PlanError, match="additive change"):
        builder.build()

    # Now test that the --allow-additive-model flag allows the plan to succeed
    builder_with_flag = PlanBuilder(
        context_diff,
        forward_only=True,
        allow_additive_models={'"test_model"'},
    )

    # Should succeed without raising an exception
    plan = builder_with_flag.build()
    assert plan is not None


def test_plan_builder_allow_additive_models_pattern_matching(make_snapshot):
    """Test that --allow-additive-model flag supports pattern matching like destructive models."""
    # Create two models with additive changes
    old_model_1 = SqlModel(
        name="test.model_1",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, '2022-01-01'::DATE as ds
            )
            select id, name, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.ERROR,
        ),
    )

    new_model_1 = SqlModel(
        name="test.model_1",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, 'email@test.com'::VARCHAR as email, '2022-01-01'::DATE as ds
            )
            select id, name, email, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.ERROR,
        ),
    )

    old_model_2 = SqlModel(
        name="other.model_2",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, '2022-01-01'::DATE as ds
            )
            select id, name, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.ERROR,
        ),
    )

    new_model_2 = SqlModel(
        name="other.model_2",
        dialect="duckdb",
        query=parse_one("""
            with source as (
                select 1::INT as id, 'test'::VARCHAR as name, 'phone'::VARCHAR as phone, '2022-01-01'::DATE as ds
            )
            select id, name, phone, ds from source
        """),
        kind=IncrementalByTimeRangeKind(
            time_column="ds",
            forward_only=True,
            on_additive_change=OnAdditiveChange.ERROR,
        ),
    )

    old_snapshot_1 = make_snapshot(old_model_1)
    new_snapshot_1 = make_snapshot(new_model_1)
    old_snapshot_2 = make_snapshot(old_model_2)
    new_snapshot_2 = make_snapshot(new_model_2)

    # Set previous versions to simulate modifications
    for new_snapshot in [new_snapshot_1, new_snapshot_2]:
        new_snapshot.previous_versions = (
            SnapshotDataVersion(
                fingerprint=SnapshotFingerprint(
                    data_hash="old_data_hash",
                    metadata_hash="old_metadata_hash",
                ),
                version="old_version",
                change_category=SnapshotChangeCategory.FORWARD_ONLY,
                dev_table_suffix="dev",
            ),
        )

    context_diff = ContextDiff(
        environment="prod",
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            new_snapshot_1.name: (new_snapshot_1, old_snapshot_1),
            new_snapshot_2.name: (new_snapshot_2, old_snapshot_2),
        },
        snapshots={
            new_snapshot_1.snapshot_id: new_snapshot_1,
            new_snapshot_2.snapshot_id: new_snapshot_2,
        },
        new_snapshots={
            new_snapshot_1.snapshot_id: new_snapshot_1,
            new_snapshot_2.snapshot_id: new_snapshot_2,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    # Test pattern matching: allow only models in "test" schema
    # In real usage, patterns would be expanded by Context.expand_model_selections
    # Here we simulate what the expansion would produce
    builder_with_pattern = PlanBuilder(
        context_diff,
        forward_only=True,
        allow_additive_models={'"test"."model_1"'},  # Only allow test.model_1, not other.model_2
    )

    # Should still fail because other.model_2 is not allowed
    with pytest.raises(PlanError, match="additive change"):
        builder_with_pattern.build()

    # Test allowing both patterns
    builder_with_both = PlanBuilder(
        context_diff,
        forward_only=True,
        allow_additive_models={'"test"."model_1"', '"other"."model_2"'},  # Allow both models
    )

    # Should succeed
    plan = builder_with_both.build()
    assert plan is not None


def test_environment_statements_change_allows_dev_environment_creation(make_snapshot):
    snapshot = make_snapshot(
        SqlModel(
            name="test_model",
            dialect="duckdb",
            query=parse_one("select 1, ds"),
            kind=dict(name=ModelKindName.INCREMENTAL_BY_TIME_RANGE, time_column="ds"),
        )
    )

    # First context diff of a new 'dev' environment without environment statements
    context_diff_no_statements = ContextDiff(
        environment="dev",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot.snapshot_id: snapshot},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids={snapshot.snapshot_id},
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
        previous_environment_statements=[],
    )

    # Should fail because no changes
    plan_builder = PlanBuilder(
        context_diff_no_statements,
        is_dev=True,
    )

    with pytest.raises(NoChangesPlanError, match="Creating a new environment requires a change"):
        plan_builder.build()

    # Now create context diff with environment statements
    environment_statements = [
        EnvironmentStatements(
            before_all=["CREATE TABLE IF NOT EXISTS test_table (id INT)"],
            after_all=[],
            python_env={},
            jinja_macros=None,
        )
    ]

    context_diff_with_statements = ContextDiff(
        environment="dev",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot.snapshot_id: snapshot},
        new_snapshots={},
        previous_plan_id=None,
        previously_promoted_snapshot_ids={snapshot.snapshot_id},
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=environment_statements,
        previous_environment_statements=[],
    )

    # Should succeed because there are environment statements changes
    plan_builder_with_statements = PlanBuilder(
        context_diff_with_statements,
        is_dev=True,
    )

    # Test that allows creating a dev environment without other changes
    plan = plan_builder_with_statements.build()
    assert plan is not None
    assert plan.context_diff.has_environment_statements_changes
    assert plan.context_diff.environment_statements == environment_statements


def test_plan_ignore_cron_flag(make_snapshot):
    snapshot_a = make_snapshot(
        SqlModel(
            name="test_model",
            kind=IncrementalByTimeRangeKind(time_column="ds"),
            cron="@daily",  # Daily cron schedule
            start="2023-01-01",
            query=parse_one("SELECT 1 as id, ds FROM VALUES ('2023-01-01') t(ds)"),
            allow_partials=True,
        )
    )
    snapshot_a.categorize_as(SnapshotChangeCategory.BREAKING, forward_only=False)

    context_diff = ContextDiff(
        environment="dev",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={},
        snapshots={snapshot_a.snapshot_id: snapshot_a},
        new_snapshots={snapshot_a.snapshot_id: snapshot_a},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan_builder_ignore_cron = PlanBuilder(
        context_diff,
        start="2023-01-01",
        execution_time="2023-01-05 12:00:00",
        is_dev=True,
        include_unmodified=True,
        ignore_cron=True,
        end_bounded=False,
    )

    plan = plan_builder_ignore_cron.build()
    assert plan.ignore_cron is True
    assert plan.to_evaluatable().ignore_cron is True

    assert plan.missing_intervals == [
        SnapshotIntervals(
            snapshot_id=snapshot_a.snapshot_id,
            intervals=[
                (to_timestamp("2023-01-01"), to_timestamp("2023-01-02")),
                (to_timestamp("2023-01-02"), to_timestamp("2023-01-03")),
                (to_timestamp("2023-01-03"), to_timestamp("2023-01-04")),
                (to_timestamp("2023-01-04"), to_timestamp("2023-01-05")),
                (to_timestamp("2023-01-05"), to_timestamp("2023-01-05 12:00:00")),
            ],
        )
    ]


def test_indirect_change_to_materialized_view_is_breaking(make_snapshot):
    snapshot_a_old = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1 as col_a"),
            kind=ViewKind(materialized=True),
        )
    )
    snapshot_a_old.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_b_old = make_snapshot(
        SqlModel(
            name="b",
            query=parse_one("select col_a from a"),
            kind=ViewKind(materialized=True),
        ),
        nodes={'"a"': snapshot_a_old.model},
    )
    snapshot_b_old.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_a_new = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1 as col_a, 2 as col_b"),
            kind=ViewKind(materialized=True),
        )
    )

    snapshot_a_new.previous_versions = snapshot_a_old.all_versions

    snapshot_b_new = make_snapshot(
        snapshot_b_old.model,
        nodes={'"a"': snapshot_a_new.model},
    )
    snapshot_b_new.previous_versions = snapshot_b_old.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            snapshot_a_new.name: (snapshot_a_new, snapshot_a_old),
            snapshot_b_new.name: (snapshot_b_new, snapshot_b_old),
        },
        snapshots={
            snapshot_a_new.snapshot_id: snapshot_a_new,
            snapshot_b_new.snapshot_id: snapshot_b_new,
        },
        new_snapshots={
            snapshot_a_new.snapshot_id: snapshot_a_new,
            snapshot_b_new.snapshot_id: snapshot_b_new,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, forward_only=False).build()

    assert snapshot_b_new.change_category == SnapshotChangeCategory.INDIRECT_BREAKING


def test_forward_only_indirect_change_to_materialized_view(make_snapshot):
    snapshot_a_old = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1 as col_a"),
        )
    )
    snapshot_a_old.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_b_old = make_snapshot(
        SqlModel(
            name="b",
            query=parse_one("select col_a from a"),
            kind=ViewKind(materialized=True),
        ),
        nodes={'"a"': snapshot_a_old.model},
    )
    snapshot_b_old.categorize_as(SnapshotChangeCategory.BREAKING)

    snapshot_a_new = make_snapshot(
        SqlModel(
            name="a",
            query=parse_one("select 1 as col_a, 2 as col_b"),
        )
    )

    snapshot_a_new.previous_versions = snapshot_a_old.all_versions

    snapshot_b_new = make_snapshot(
        snapshot_b_old.model,
        nodes={'"a"': snapshot_a_new.model},
    )
    snapshot_b_new.previous_versions = snapshot_b_old.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            snapshot_a_new.name: (snapshot_a_new, snapshot_a_old),
            snapshot_b_new.name: (snapshot_b_new, snapshot_b_old),
        },
        snapshots={
            snapshot_a_new.snapshot_id: snapshot_a_new,
            snapshot_b_new.snapshot_id: snapshot_b_new,
        },
        new_snapshots={
            snapshot_a_new.snapshot_id: snapshot_a_new,
            snapshot_b_new.snapshot_id: snapshot_b_new,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, forward_only=True).build()

    # Forward-only indirect changes to MVs should not always be classified as indirect breaking.
    # Instead, we want to preserve the standard categorization.
    assert snapshot_b_new.change_category == SnapshotChangeCategory.INDIRECT_NON_BREAKING


@pytest.mark.parametrize(
    "stored_parent_categories, parent_baseline_in_history, expected_child_category",
    [
        # The stored parent became breaking after the baseline, and its latest version is metadata.
        (
            [
                SnapshotChangeCategory.NON_BREAKING,
                SnapshotChangeCategory.BREAKING,
                SnapshotChangeCategory.METADATA,
            ],
            True,
            SnapshotChangeCategory.INDIRECT_BREAKING,
        ),
        # The baseline itself was breaking, but the previous child already includes that change.
        (
            [SnapshotChangeCategory.BREAKING, SnapshotChangeCategory.METADATA],
            True,
            SnapshotChangeCategory.METADATA,
        ),
        # Breaking changes at or before the baseline are already part of the previous child.
        (
            [SnapshotChangeCategory.BREAKING, SnapshotChangeCategory.NON_BREAKING],
            True,
            SnapshotChangeCategory.INDIRECT_NON_BREAKING,
        ),
        # A breaking change followed by a non-breaking one is still breaking after the baseline.
        (
            [
                SnapshotChangeCategory.NON_BREAKING,
                SnapshotChangeCategory.BREAKING,
                SnapshotChangeCategory.NON_BREAKING,
            ],
            True,
            SnapshotChangeCategory.INDIRECT_BREAKING,
        ),
        # The baseline can't be found in the parent's history, so the change can't be ruled out.
        (
            [SnapshotChangeCategory.NON_BREAKING, SnapshotChangeCategory.METADATA],
            False,
            SnapshotChangeCategory.INDIRECT_BREAKING,
        ),
    ],
)
def test_indirect_change_with_stored_parent_history_and_new_parent(
    make_snapshot,
    stored_parent_categories: t.List[SnapshotChangeCategory],
    parent_baseline_in_history: bool,
    expected_child_category: SnapshotChangeCategory,
):
    # The first category is assigned to the stored parent version that the previous child is built from
    # (the baseline). The rest are assigned to versions stored after it.
    def parent_snapshot(value: int, category: SnapshotChangeCategory):
        snapshot = make_snapshot(SqlModel(name="a", query=parse_one(f"select {value} as col_a")))
        snapshot.categorize_as(category)
        return snapshot

    parent_versions = [
        parent_snapshot(i, category) for i, category in enumerate(stored_parent_categories)
    ]
    for i, current in enumerate(parent_versions[1:], start=1):
        if i == 1 and not parent_baseline_in_history:
            continue
        current.previous_versions = parent_versions[i - 1].all_versions
    baseline_parent, stored_parent = parent_versions[0], parent_versions[-1]

    parent_b_old = make_snapshot(SqlModel(name="b", query=parse_one("select 1 as col_b")))
    parent_b_old.categorize_as(SnapshotChangeCategory.BREAKING)
    parent_b_new = make_snapshot(
        SqlModel(name="b", query=parse_one("select 1 as col_b"), owner="new_owner")
    )
    parent_b_new.previous_versions = parent_b_old.all_versions

    child_model = SqlModel(name="c", query=parse_one("select col_a, col_b from a, b"))
    child_old = make_snapshot(
        child_model,
        nodes={'"a"': baseline_parent.model, '"b"': parent_b_old.model},
    )
    child_old.categorize_as(SnapshotChangeCategory.BREAKING)
    child_new = make_snapshot(
        child_model,
        nodes={'"a"': stored_parent.model, '"b"': parent_b_new.model},
    )
    child_new.previous_versions = child_old.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            stored_parent.name: (stored_parent, baseline_parent),
            parent_b_new.name: (parent_b_new, parent_b_old),
            child_new.name: (child_new, child_old),
        },
        snapshots={
            stored_parent.snapshot_id: stored_parent,
            parent_b_new.snapshot_id: parent_b_new,
            child_new.snapshot_id: child_new,
        },
        # The stored parent was categorized in an earlier plan, so it's not new in this one.
        new_snapshots={
            parent_b_new.snapshot_id: parent_b_new,
            child_new.snapshot_id: child_new,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    PlanBuilder(context_diff, forward_only=False).build()

    assert parent_b_new.change_category == SnapshotChangeCategory.METADATA
    assert child_new.change_category == expected_child_category


@pytest.mark.parametrize(
    "earlier_version_flag, earlier_version_category, latest_version_forward_only, expected_forward_only",
    [
        # Both breaking versions of the stored parent were forward-only.
        (True, SnapshotChangeCategory.BREAKING, True, True),
        # The latest version was not forward-only.
        (True, SnapshotChangeCategory.BREAKING, False, False),
        # An earlier version was not forward-only.
        (False, SnapshotChangeCategory.BREAKING, True, False),
        # An earlier version can't be found in state, so we can't tell how it was applied.
        (None, SnapshotChangeCategory.BREAKING, True, False),
        # The deprecated FORWARD_ONLY category is a data change that is read like any other.
        (True, SnapshotChangeCategory.FORWARD_ONLY, True, True),
        (None, SnapshotChangeCategory.FORWARD_ONLY, True, False),
    ],
)
def test_indirect_change_forward_only_with_stored_parent_history(
    make_snapshot,
    earlier_version_flag: t.Optional[bool],
    earlier_version_category: SnapshotChangeCategory,
    latest_version_forward_only: bool,
    expected_forward_only: bool,
):
    def parent_snapshot(value: int):
        return make_snapshot(SqlModel(name="a", query=parse_one(f"select {value} as col_a")))

    parent_baseline = parent_snapshot(0)
    parent_baseline.categorize_as(SnapshotChangeCategory.BREAKING)

    # An earlier version of the stored parent, between the baseline and the latest version.
    parent_earlier = parent_snapshot(1)
    parent_earlier.previous_versions = parent_baseline.all_versions
    parent_earlier.categorize_as(SnapshotChangeCategory.BREAKING, forward_only=True)
    parent_earlier.change_category = earlier_version_category

    stored_parent = parent_snapshot(2)
    stored_parent.previous_versions = parent_earlier.all_versions
    stored_parent.categorize_as(
        SnapshotChangeCategory.BREAKING, forward_only=latest_version_forward_only
    )

    parent_b_old = make_snapshot(SqlModel(name="b", query=parse_one("select 1 as col_b")))
    parent_b_old.categorize_as(SnapshotChangeCategory.BREAKING)
    parent_b_new = make_snapshot(
        SqlModel(name="b", query=parse_one("select 1 as col_b"), owner="new_owner")
    )
    parent_b_new.previous_versions = parent_b_old.all_versions

    child_model = SqlModel(name="c", query=parse_one("select col_a, col_b from a, b"))
    child_old = make_snapshot(
        child_model,
        nodes={'"a"': parent_baseline.model, '"b"': parent_b_old.model},
    )
    child_old.categorize_as(SnapshotChangeCategory.BREAKING)
    child_new = make_snapshot(
        child_model,
        nodes={'"a"': stored_parent.model, '"b"': parent_b_new.model},
    )
    child_new.previous_versions = child_old.all_versions

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={
            stored_parent.name: (stored_parent, parent_baseline),
            parent_b_new.name: (parent_b_new, parent_b_old),
            child_new.name: (child_new, child_old),
        },
        snapshots={
            stored_parent.snapshot_id: stored_parent,
            parent_b_new.snapshot_id: parent_b_new,
            child_new.snapshot_id: child_new,
        },
        # The stored parent was categorized in an earlier plan, so it's not new in this one.
        new_snapshots={
            parent_b_new.snapshot_id: parent_b_new,
            child_new.snapshot_id: child_new,
        },
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
        stored_parent_forward_only=(
            {}
            if earlier_version_flag is None
            else {parent_earlier.snapshot_id: earlier_version_flag}
        ),
    )

    PlanBuilder(context_diff, forward_only=False).build()

    assert child_new.change_category == SnapshotChangeCategory.INDIRECT_BREAKING
    assert child_new.is_forward_only == expected_forward_only


@pytest.mark.parametrize(
    "stored_parent_change",
    [
        # The stored parent is unchanged since the previous child, so only the new parents are compared.
        None,
        # Changes to the stored parent that have no breaking version since the previous child.
        SnapshotChangeCategory.METADATA,
        SnapshotChangeCategory.NON_BREAKING,
    ],
    ids=["unchanged", "metadata", "non_breaking"],
)
@pytest.mark.parametrize(
    "new_parent_b_category, new_parent_d_changed, expected_child_category, expected_forward_only",
    [
        # A forward-only breaking change with a non-breaking change to another new parent is rebuilt.
        (SnapshotChangeCategory.BREAKING, True, SnapshotChangeCategory.INDIRECT_BREAKING, False),
        # A forward-only non-breaking change on its own stays forward-only.
        (
            SnapshotChangeCategory.NON_BREAKING,
            False,
            SnapshotChangeCategory.INDIRECT_NON_BREAKING,
            True,
        ),
    ],
    ids=["fo_breaking_and_non_breaking", "fo_non_breaking"],
)
def test_indirect_change_forward_only_with_stored_parent_without_breaking_history(
    make_snapshot,
    stored_parent_change: t.Optional[SnapshotChangeCategory],
    new_parent_b_category: SnapshotChangeCategory,
    new_parent_d_changed: bool,
    expected_child_category: SnapshotChangeCategory,
    expected_forward_only: bool,
):
    """A stored parent without a breaking version since the previous child must not change the
    forward-only decision made over the new parents: the result is the same as when the stored parent
    is unchanged."""
    parent_a_old = make_snapshot(SqlModel(name="a", query=parse_one("select 1 as col_a")))
    parent_a_old.categorize_as(SnapshotChangeCategory.BREAKING)
    if stored_parent_change is None:
        stored_parent_a = parent_a_old
    else:
        stored_parent_a = make_snapshot(
            SqlModel(
                name="a",
                query=parse_one(
                    "select 1 as col_a"
                    if stored_parent_change == SnapshotChangeCategory.METADATA
                    else "select 1 as col_a, 2 as col_a2"
                ),
                owner="new_owner",
            )
        )
        stored_parent_a.previous_versions = parent_a_old.all_versions
        stored_parent_a.categorize_as(stored_parent_change)

    # A new forward-only change.
    parent_b_old = make_snapshot(
        SqlModel(
            name="b",
            query=parse_one("select 1 as col_b, ds"),
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        )
    )
    parent_b_old.categorize_as(SnapshotChangeCategory.BREAKING)
    parent_b_new = make_snapshot(
        SqlModel(
            name="b",
            query=parse_one(
                "select 2 as col_b, ds"
                if new_parent_b_category == SnapshotChangeCategory.BREAKING
                else "select 1 as col_b, ds, 2 as col_b2"
            ),
            kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True),
        )
    )
    parent_b_new.previous_versions = parent_b_old.all_versions

    # An optional new non-breaking change that is not forward-only.
    parent_d_old = make_snapshot(SqlModel(name="d", query=parse_one("select 1 as col_d")))
    parent_d_old.categorize_as(SnapshotChangeCategory.BREAKING)
    if new_parent_d_changed:
        parent_d_new = make_snapshot(
            SqlModel(name="d", query=parse_one("select 1 as col_d, 2 as col_d2"))
        )
        parent_d_new.previous_versions = parent_d_old.all_versions
    else:
        parent_d_new = parent_d_old

    child_model = SqlModel(name="c", query=parse_one("select col_a, col_b, col_d from a, b, d"))
    child_old = make_snapshot(
        child_model,
        nodes={'"a"': parent_a_old.model, '"b"': parent_b_old.model, '"d"': parent_d_old.model},
    )
    child_old.categorize_as(SnapshotChangeCategory.BREAKING)
    child_new = make_snapshot(
        child_model,
        nodes={
            '"a"': stored_parent_a.model,
            '"b"': parent_b_new.model,
            '"d"': parent_d_new.model,
        },
    )
    child_new.previous_versions = child_old.all_versions

    modified_snapshots = {
        parent_b_new.name: (parent_b_new, parent_b_old),
        child_new.name: (child_new, child_old),
    }
    # The stored parent was categorized in an earlier plan (or not changed), so it's not new in this one.
    new_snapshots = {
        parent_b_new.snapshot_id: parent_b_new,
        child_new.snapshot_id: child_new,
    }
    if stored_parent_change is not None:
        modified_snapshots[stored_parent_a.name] = (stored_parent_a, parent_a_old)
    if new_parent_d_changed:
        modified_snapshots[parent_d_new.name] = (parent_d_new, parent_d_old)
        new_snapshots[parent_d_new.snapshot_id] = parent_d_new

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots=modified_snapshots,
        snapshots={
            stored_parent_a.snapshot_id: stored_parent_a,
            parent_b_new.snapshot_id: parent_b_new,
            parent_d_new.snapshot_id: parent_d_new,
            child_new.snapshot_id: child_new,
        },
        new_snapshots=new_snapshots,
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan_builder = PlanBuilder(context_diff, forward_only=False)
    plan_builder.set_choice(parent_b_new, new_parent_b_category)
    if new_parent_d_changed:
        plan_builder.set_choice(parent_d_new, SnapshotChangeCategory.NON_BREAKING)
    plan_builder.build()

    assert parent_b_new.is_forward_only
    assert not parent_d_new.is_forward_only
    assert child_new.change_category == expected_child_category
    assert child_new.is_forward_only == expected_forward_only
    # A child that is not forward-only gets a new version only for a breaking change.
    assert (child_new.version == child_old.version) == (
        expected_child_category != SnapshotChangeCategory.INDIRECT_BREAKING or expected_forward_only
    )


@pytest.mark.parametrize(
    "new_parent_b_category, new_parent_d_category, expected_child_category, expected_forward_only",
    [
        # A forward-only breaking change to a new parent agrees with the stored parent.
        (SnapshotChangeCategory.BREAKING, None, SnapshotChangeCategory.INDIRECT_BREAKING, True),
        # With another new parent that is not forward-only, the new parents follow the same rule as
        # when only new parents changed, so the child is rebuilt (the same as without the stored parent).
        (
            SnapshotChangeCategory.BREAKING,
            SnapshotChangeCategory.NON_BREAKING,
            SnapshotChangeCategory.INDIRECT_BREAKING,
            False,
        ),
        (
            SnapshotChangeCategory.BREAKING,
            SnapshotChangeCategory.METADATA,
            SnapshotChangeCategory.INDIRECT_BREAKING,
            False,
        ),
        # Changes that don't require downstream history to be recomputed don't undo the forward-only
        # change to the stored parent.
        (None, SnapshotChangeCategory.NON_BREAKING, SnapshotChangeCategory.INDIRECT_BREAKING, True),
        (None, SnapshotChangeCategory.METADATA, SnapshotChangeCategory.INDIRECT_BREAKING, True),
    ],
    ids=[
        "fo_breaking",
        "fo_breaking_and_non_breaking",
        "fo_breaking_and_metadata",
        "non_breaking",
        "metadata",
    ],
)
def test_indirect_change_forward_only_with_stored_forward_only_parent_and_new_parents(
    make_snapshot,
    new_parent_b_category: t.Optional[SnapshotChangeCategory],
    new_parent_d_category: t.Optional[SnapshotChangeCategory],
    expected_child_category: SnapshotChangeCategory,
    expected_forward_only: bool,
):
    """A stored parent with a forward-only breaking change, combined with changes to new parents."""
    fo_kind = IncrementalByTimeRangeKind(time_column="ds", forward_only=True)

    parent_a_old = make_snapshot(
        SqlModel(name="a", query=parse_one("select 1 as col_a, ds"), kind=fo_kind)
    )
    parent_a_old.categorize_as(SnapshotChangeCategory.BREAKING)
    stored_parent_a = make_snapshot(
        SqlModel(name="a", query=parse_one("select 2 as col_a, ds"), kind=fo_kind)
    )
    stored_parent_a.previous_versions = parent_a_old.all_versions
    stored_parent_a.categorize_as(SnapshotChangeCategory.BREAKING, forward_only=True)

    # An optional forward-only breaking change to a new parent.
    parent_b_old = make_snapshot(
        SqlModel(name="b", query=parse_one("select 1 as col_b, ds"), kind=fo_kind)
    )
    parent_b_old.categorize_as(SnapshotChangeCategory.BREAKING)
    parent_b_new = parent_b_old
    if new_parent_b_category is not None:
        parent_b_new = make_snapshot(
            SqlModel(name="b", query=parse_one("select 2 as col_b, ds"), kind=fo_kind)
        )
        parent_b_new.previous_versions = parent_b_old.all_versions

    # An optional change to another new parent that is not forward-only.
    parent_d_old = make_snapshot(SqlModel(name="d", query=parse_one("select 1 as col_d")))
    parent_d_old.categorize_as(SnapshotChangeCategory.BREAKING)
    parent_d_new = parent_d_old
    if new_parent_d_category is not None:
        parent_d_new = make_snapshot(
            SqlModel(
                name="d",
                query=parse_one(
                    "select 1 as col_d"
                    if new_parent_d_category == SnapshotChangeCategory.METADATA
                    else "select 1 as col_d, 2 as col_d2"
                ),
                owner="new_owner",
            )
        )
        parent_d_new.previous_versions = parent_d_old.all_versions

    child_model = SqlModel(name="c", query=parse_one("select col_a, col_b, col_d from a, b, d"))
    child_old = make_snapshot(
        child_model,
        nodes={'"a"': parent_a_old.model, '"b"': parent_b_old.model, '"d"': parent_d_old.model},
    )
    child_old.categorize_as(SnapshotChangeCategory.BREAKING)
    child_new = make_snapshot(
        child_model,
        nodes={
            '"a"': stored_parent_a.model,
            '"b"': parent_b_new.model,
            '"d"': parent_d_new.model,
        },
    )
    child_new.previous_versions = child_old.all_versions

    # The stored parent was categorized in an earlier plan, so it's not new in this one.
    modified_snapshots = {
        stored_parent_a.name: (stored_parent_a, parent_a_old),
        child_new.name: (child_new, child_old),
    }
    new_snapshots = {child_new.snapshot_id: child_new}
    for new, old in ((parent_b_new, parent_b_old), (parent_d_new, parent_d_old)):
        if new is not old:
            modified_snapshots[new.name] = (new, old)
            new_snapshots[new.snapshot_id] = new

    context_diff = ContextDiff(
        environment="test_environment",
        is_new_environment=True,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots=modified_snapshots,
        snapshots={
            stored_parent_a.snapshot_id: stored_parent_a,
            parent_b_new.snapshot_id: parent_b_new,
            parent_d_new.snapshot_id: parent_d_new,
            child_new.snapshot_id: child_new,
        },
        new_snapshots=new_snapshots,
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )

    plan_builder = PlanBuilder(context_diff, forward_only=False)
    if new_parent_b_category is not None:
        plan_builder.set_choice(parent_b_new, new_parent_b_category)
    if new_parent_d_category == SnapshotChangeCategory.NON_BREAKING:
        # A metadata-only change is categorized automatically.
        plan_builder.set_choice(parent_d_new, new_parent_d_category)
    plan_builder.build()

    if new_parent_b_category is not None:
        assert parent_b_new.is_forward_only
    if new_parent_d_category is not None:
        assert parent_d_new.change_category == new_parent_d_category
        assert not parent_d_new.is_forward_only
    assert child_new.change_category == expected_child_category
    assert child_new.is_forward_only == expected_forward_only
    # A forward-only child keeps its previous version, otherwise it's rebuilt.
    assert (child_new.version == child_old.version) == expected_forward_only


# --- Start extension (#4837): extending a model's `start` earlier must refresh downstream intervals ---

_EXECUTION_TIME = "2023-01-04 12:00:00 UTC"


def _ts(value: str) -> int:
    return to_timestamp(value)


def _start_extension_context_diff(
    make_snapshot: t.Callable,
    specs: t.List[t.Dict[str, t.Any]],
    environment: str = "prod",
) -> t.Tuple[ContextDiff, t.Dict[str, Snapshot], t.Dict[str, Snapshot]]:
    """Builds a context diff in which every listed model has an old and a new version.

    Each spec is a dict with `name`, an optional `parent`, `old` / `new` model kwargs overrides and
    optional `intervals` (a list of (start, end) dates added to the old snapshot).
    """
    old_nodes: t.Dict[str, t.Any] = {}
    new_nodes: t.Dict[str, t.Any] = {}
    olds: t.Dict[str, Snapshot] = {}
    news: t.Dict[str, Snapshot] = {}

    for spec in specs:
        name = spec["name"]
        parent = spec.get("parent")
        if spec.get("parents"):
            query = parse_one(" union all ".join(f"select ds from {p}" for p in spec["parents"]))
        elif parent and spec.get("self_referencing"):
            query = parse_one(f"select ds from {parent} union all select ds from {name}")
        else:
            query = parse_one(f"select ds from {parent}" if parent else "select 1 as ds")
        common: t.Dict[str, t.Any] = {
            "name": name,
            "query": query,
            "kind": spec.get("kind", IncrementalByTimeRangeKind(time_column="ds")),
            "start": spec.get("start", "2020-01-01"),
            "cron": spec.get("cron", "@daily"),
        }
        old = make_snapshot(SqlModel(**{**common, **spec.get("old", {})}), nodes=dict(old_nodes))
        new = make_snapshot(SqlModel(**{**common, **spec.get("new", {})}), nodes=dict(new_nodes))
        old.categorize_as(SnapshotChangeCategory.BREAKING)
        new.previous_versions = old.all_versions
        for start, end in spec.get("intervals", []):
            old.add_interval(start, end)
        if spec.get("unpaused"):
            new.unpaused_ts = 1

        old_nodes[old.name] = old.model
        new_nodes[new.name] = new.model
        olds[name] = old
        news[name] = new

    context_diff = ContextDiff(
        environment=environment,
        is_new_environment=False,
        is_unfinalized_environment=False,
        normalize_environment_name=True,
        create_from="prod",
        create_from_env_exists=True,
        added=set(),
        removed_snapshots={},
        modified_snapshots={new.name: (new, olds[n]) for n, new in news.items()},
        snapshots={s.snapshot_id: s for s in news.values()},
        new_snapshots={s.snapshot_id: s for s in news.values()},
        previous_plan_id=None,
        previously_promoted_snapshot_ids=set(),
        previous_finalized_snapshots=None,
        previous_gateway_managed_virtual_layer=False,
        gateway_managed_virtual_layer=False,
        environment_statements=[],
    )
    return context_diff, news, olds


def _chain_specs(
    a_old: str = "2023-01-02",
    a_new: str = "2023-01-01",
    **child_overrides: t.Any,
) -> t.List[t.Dict[str, t.Any]]:
    """a (start moves) -> b -> c where b and c have long-standing intervals."""
    intervals = [("2020-01-01", "2023-01-03")]
    return [
        {
            "name": "a",
            "old": {"start": a_old},
            "new": {"start": a_new},
            "intervals": [(a_old, "2023-01-03")],
        },
        {"name": "b", "parent": "a", "intervals": intervals, **child_overrides},
        {"name": "c", "parent": "b", "intervals": intervals},
    ]


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_restates_downstream(make_snapshot):
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, _chain_specs())
    plan = PlanBuilder(context_diff).build()

    expected = (_ts("2023-01-01"), _ts("2023-01-02"))
    assert plan.restatements == {
        snaps["b"].snapshot_id: expected,
        snaps["c"].snapshot_id: expected,
    }
    # The model whose start moved is backfilled as usual and is not restated itself.
    assert snaps["a"].snapshot_id not in plan.restatements
    # This is not a user requested restatement.
    assert not plan.selected_models_to_restate
    assert plan.models_to_backfill is None
    assert plan.requires_backfill
    assert plan.start_extension_restatements == {snaps["b"].snapshot_id, snaps["c"].snapshot_id}


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_moved_later_does_not_restate(make_snapshot):
    context_diff, _, _ = _start_extension_context_diff(
        make_snapshot, _chain_specs(a_old="2023-01-01", a_new="2023-01-02")
    )
    plan = PlanBuilder(context_diff).build()
    assert not plan.restatements
    assert not plan.start_extension_restatements


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_without_downstream_is_a_noop(make_snapshot):
    context_diff, _, _ = _start_extension_context_diff(make_snapshot, _chain_specs()[:1])
    plan = PlanBuilder(context_diff).build()
    assert not plan.restatements


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_downstream_starting_after_range_is_not_restated(make_snapshot):
    specs = _chain_specs()
    specs[1].update(start="2023-01-03", intervals=[("2023-01-03", "2023-01-03")])
    specs[2].update(start="2023-01-03", intervals=[("2023-01-03", "2023-01-03")])
    context_diff, _, _ = _start_extension_context_diff(make_snapshot, specs)
    assert not PlanBuilder(context_diff).build().restatements


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_unchanged_relative_start_is_not_an_extension(make_snapshot):
    specs = _chain_specs()
    specs[0].update(
        old={"start": "2 days ago", "description": "old"},
        new={"start": "2 days ago", "description": "new"},
    )
    context_diff, _, _ = _start_extension_context_diff(make_snapshot, specs)
    assert not PlanBuilder(context_diff).build().restatements

    # The same relative expression resolves against the plan's execution time, not the clock
    # at the time the snapshots were created.
    assert not PlanBuilder(context_diff, execution_time="2023-02-01").build().restatements


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_relative_start_moved_earlier(make_snapshot):
    specs = _chain_specs()
    specs[0].update(old={"start": "2 days ago"}, new={"start": "3 days ago"})
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()

    expected = (_ts("3 days ago"), _ts("2 days ago"))
    assert plan.restatements[snaps["b"].snapshot_id] == expected
    assert plan.restatements[snaps["c"].snapshot_id] == expected


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_widens_range_for_coarser_downstream(make_snapshot):
    specs = _chain_specs(a_old="2023-01-01 06:00:00", a_new="2023-01-01 00:00:00")
    specs[0]["cron"] = "@hourly"
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()

    # The six hours that were added belong to a daily interval, which gets restated as a whole.
    whole_day = (_ts("2023-01-01"), _ts("2023-01-02"))
    assert plan.restatements[snaps["b"].snapshot_id] == whole_day
    assert plan.restatements[snaps["c"].snapshot_id] == whole_day


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_full_downstream_is_restated(make_snapshot):
    context_diff, snaps, _ = _start_extension_context_diff(
        make_snapshot, _chain_specs(kind=FullKind())
    )
    plan = PlanBuilder(context_diff).build()
    assert snaps["b"].snapshot_id in plan.restatements
    assert plan.restatements[snaps["c"].snapshot_id] == (_ts("2020-01-01"), _ts("2023-01-04"))


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_respects_disable_restatement(make_snapshot, mocker: MockerFixture):
    context_diff, snaps, _ = _start_extension_context_diff(
        make_snapshot,
        _chain_specs(kind=IncrementalByTimeRangeKind(time_column="ds", disable_restatement=True)),
    )
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, console=console).build()

    # b keeps its data in this plan, so c (derived from it) is consistent with it.
    assert not plan.restatements
    console.log_warning.assert_called_once()
    message = console.log_warning.call_args[0][0]
    assert "Restatement is disabled for this model" in message
    assert "Models downstream of it are not restated through it" in message


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_no_spurious_warning_without_existing_intervals(
    make_snapshot, mocker: MockerFixture
):
    # SCD Type 2 has `disable_restatement` enabled by default, but there is nothing stale to
    # restate if the model has no intervals in the affected range, so there must be no warning.
    specs = _chain_specs(
        kind=dict(name=ModelKindName.SCD_TYPE_2_BY_TIME, unique_key=["ds"]),
        start="2023-01-02",
        intervals=[("2023-01-02", "2023-01-03")],
    )
    context_diff, _, _ = _start_extension_context_diff(make_snapshot, specs)
    console = mocker.Mock()
    assert not PlanBuilder(context_diff, console=console).build().restatements
    console.log_warning.assert_not_called()


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_scd_type_2_downstream_warns(make_snapshot, mocker: MockerFixture):
    specs = _chain_specs(kind=dict(name=ModelKindName.SCD_TYPE_2_BY_TIME, unique_key=["ds"]))
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    console = mocker.Mock()
    assert (
        snaps["b"].snapshot_id
        not in PlanBuilder(context_diff, console=console).build().restatements
    )
    assert "Restatement is disabled" in console.log_warning.call_args[0][0]


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_full_history_only_downstream_warns_once(
    make_snapshot, mocker: MockerFixture
):
    specs = _chain_specs(kind=dict(name=ModelKindName.INCREMENTAL_BY_UNIQUE_KEY, unique_key=["ds"]))
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, console=console).build()

    # A one day start move must not rebuild the full history of b automatically.
    assert snaps["b"].snapshot_id not in plan.restatements
    console.log_warning.assert_called_once()
    message = console.log_warning.call_args[0][0]
    assert snaps["b"].name in message and "full history" in message
    assert f"--restate-model '{snaps['b'].name}'" in message
    assert "--start 2023-01-01 --end 2023-01-01" in message


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_dev_does_not_restate_versions_shared_with_prod(
    make_snapshot, mocker: MockerFixture
):
    # The new (paused) versions of b and c are metadata only changes: they share their physical
    # tables with prod, so a dev plan must not rewrite those.
    context_diff, snaps, _ = _start_extension_context_diff(
        make_snapshot, _chain_specs(), environment="dev"
    )
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, is_dev=True, console=console).build()

    assert not plan.restatements
    assert not plan.start_extension_restatements
    console.log_warning.assert_called_once()
    message = console.log_warning.call_args[0][0]
    assert snaps["b"].name in message
    assert "tables that production uses or will use" in message
    assert "along with their downstream models" in message
    assert "Cannot restate model" not in message


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_dev_restates_versions_with_their_own_table(
    make_snapshot, mocker: MockerFixture
):
    # Forward-only changes are previewed in dev tables (initialized from the production intervals),
    # so restating them can't affect prod.
    specs = _chain_specs()
    specs[0]["new"]["query"] = parse_one("select 1 as ds, 2 as extra")
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs, environment="dev")
    console = mocker.Mock()
    plan = PlanBuilder(
        context_diff, is_dev=True, forward_only=True, start="2023-01-01", console=console
    ).build()

    assert not plan.deployability_index.is_deployable(snaps["b"])
    assert {s_id.name for s_id in plan.start_extension_restatements} == {
        snaps["b"].name,
        snaps["c"].name,
    }
    assert snaps["b"].dev_intervals
    console.log_warning.assert_not_called()


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_summary_uses_plan_after_backfill_prompt(
    make_snapshot, mocker: MockerFixture
):
    specs = _chain_specs()
    specs[0]["new"]["query"] = parse_one("select 1 as ds, 2 as extra")
    context_diff, _, _ = _start_extension_context_diff(make_snapshot, specs, environment="dev")
    console = CaptureTerminalConsole()
    builder = PlanBuilder(
        context_diff, is_dev=True, forward_only=True, default_start="2023-01-01", console=console
    )
    assert builder.build().start_extension_restatements

    mocker.patch.object(console, "_prompt_effective_from")
    mocker.patch.object(console, "_confirm", return_value=False)
    mocker.patch.object(
        console,
        "_prompt_backfill",
        side_effect=lambda *args: builder.set_start("2023-01-02"),
    )
    console.plan(builder, auto_apply=False, default_catalog=None, no_diff=True)

    assert not builder.build().start_extension_restatements
    assert (
        "restated because the start of an upstream model" not in console.consume_captured_output()
    )


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_flows_through_view_without_intervals(make_snapshot):
    specs = _chain_specs(kind=ViewKind(), intervals=[])
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()
    # c is derived from the view, which reflects the new data of a right away.
    assert plan.restatements[snaps["c"].snapshot_id] == (_ts("2023-01-01"), _ts("2023-01-02"))


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_flows_through_embedded_model(make_snapshot):
    specs = _chain_specs(kind=dict(name=ModelKindName.EMBEDDED), intervals=[])
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()
    assert plan.restatements[snaps["c"].snapshot_id] == (_ts("2023-01-01"), _ts("2023-01-02"))


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_flow_stops_at_models_that_do_not_cover_the_range(make_snapshot):
    # Incremental b starts after the added range, so its interval-sliced query does not cover
    # the extended range and neither does anything derived from it.
    specs = _chain_specs(
        kind=IncrementalByTimeRangeKind(time_column="ds"),
        start="2023-01-03",
        intervals=[("2023-01-03", "2023-01-04")],
    )
    context_diff, _, _ = _start_extension_context_diff(make_snapshot, specs)
    assert not PlanBuilder(context_diff).build().restatements


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_flows_through_view_starting_after_range(make_snapshot):
    specs = _chain_specs(
        kind=ViewKind(),
        start="2023-01-03",
        intervals=[("2023-01-03", "2023-01-04")],
    )
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()

    assert snaps["b"].snapshot_id not in plan.restatements
    assert plan.restatements == {snaps["c"].snapshot_id: (_ts("2023-01-01"), _ts("2023-01-02"))}


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_flows_through_embedded_starting_after_range(make_snapshot):
    specs = _chain_specs(
        kind=dict(name=ModelKindName.EMBEDDED),
        start="2023-01-03",
        intervals=[],
    )
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()

    assert snaps["b"].snapshot_id not in plan.restatements
    assert plan.restatements == {snaps["c"].snapshot_id: (_ts("2023-01-01"), _ts("2023-01-02"))}


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_refreshes_full_model_starting_after_range_and_flows_downstream(
    make_snapshot,
):
    specs = _chain_specs(
        kind=FullKind(),
        start="2023-01-03",
        intervals=[("2023-01-03", "2023-01-04")],
    )
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()

    assert snaps["b"].snapshot_id in plan.restatements
    assert snaps["c"].snapshot_id in plan.restatements
    assert plan.restatements[snaps["c"].snapshot_id] == (_ts("2023-01-01"), _ts("2023-01-05"))
    missing_by_id = {si.snapshot_id: si.intervals for si in plan.missing_intervals}
    assert snaps["b"].snapshot_id in missing_by_id
    assert snaps["c"].snapshot_id in missing_by_id


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_refreshes_materialized_view_starting_after_range_and_flows_downstream(
    make_snapshot,
):
    specs = _chain_specs(
        kind=ViewKind(materialized=True),
        start="2023-01-03",
        intervals=[("2023-01-03", "2023-01-04")],
    )
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()

    assert snaps["b"].snapshot_id in plan.restatements
    assert snaps["c"].snapshot_id in plan.restatements
    assert plan.restatements[snaps["c"].snapshot_id] == (_ts("2023-01-01"), _ts("2023-01-05"))
    missing_by_id = {si.snapshot_id: si.intervals for si in plan.missing_intervals}
    assert snaps["b"].snapshot_id in missing_by_id
    assert snaps["c"].snapshot_id in missing_by_id


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_stops_at_future_unpopulated_full_model(
    make_snapshot, mocker: MockerFixture
):
    specs = _chain_specs(
        kind=FullKind(),
        start="2023-01-10",
        intervals=[],
    )
    context_diff, _, _ = _start_extension_context_diff(make_snapshot, specs)
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, console=console).build()

    assert not plan.restatements
    console.log_warning.assert_not_called()


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_stops_at_full_model_blocked_by_its_end_override(make_snapshot):
    specs = _chain_specs(
        kind=FullKind(),
        start="2023-01-03",
        intervals=[("2023-01-03", "2023-01-04")],
    )
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(
        context_diff, end_override_per_model={snaps["b"].name: to_datetime("2023-01-03")}
    ).build()

    assert not plan.restatements


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_flow_stops_at_child_skipped_by_a_guard(
    make_snapshot, mocker: MockerFixture
):
    specs = _chain_specs(kind=dict(name=ModelKindName.INCREMENTAL_BY_UNIQUE_KEY, unique_key=["ds"]))
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, console=console).build()

    # b is warn-only and unchanged by this plan, so c is consistent with it: no second warning either.
    assert not plan.restatements
    console.log_warning.assert_called_once()
    assert (
        "models downstream of them are not restated through them"
        in console.log_warning.call_args[0][0]
    )


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_flows_through_child_that_is_backfilled_in_this_plan(make_snapshot):
    # b has no intervals at all so it is backfilled for the added range, and c was computed from the old b.
    specs = _chain_specs(intervals=[])
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()
    assert set(plan.restatements) == {snaps["c"].snapshot_id}


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_ignores_unresolvable_inferred_start(make_snapshot):
    # b has no start and one of its old parents is gone, so its old start can't be known.
    specs = _chain_specs()
    specs[1].update(start=None)
    specs[2].update(start=None)
    context_diff, snaps, olds = _start_extension_context_diff(make_snapshot, specs)
    # a is no longer reported as modified, so the old version of a that b was derived from can't be found.
    context_diff.modified_snapshots = {
        name: pair
        for name, pair in context_diff.modified_snapshots.items()
        if name != snaps["a"].name
    }
    assert olds["a"].snapshot_id not in context_diff.snapshots

    plan = PlanBuilder(context_diff).build()
    assert not plan.restatements


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_before_plan_start_is_ignored(make_snapshot):
    context_diff, _, _ = _start_extension_context_diff(make_snapshot, _chain_specs())
    assert not PlanBuilder(context_diff, is_dev=True, start="2023-01-02").build().restatements


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_within_the_same_interval_unit_is_ignored(make_snapshot):
    context_diff, _, _ = _start_extension_context_diff(
        make_snapshot, _chain_specs(a_old="2023-01-01 12:00:00", a_new="2023-01-01 00:00:00")
    )
    assert not PlanBuilder(context_diff).build().restatements


def test_evaluatable_plan_is_restatement_ignores_start_extensions(make_snapshot):
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, _chain_specs())
    with time_machine.travel(_EXECUTION_TIME):
        plan = PlanBuilder(context_diff).build()
        evaluatable = plan.to_evaluatable()
        assert evaluatable.restatements
        assert evaluatable.start_extension_restatements == {snaps["b"].name, snaps["c"].name}
        assert not evaluatable.is_restatement

        explicit = PlanBuilder(context_diff, restate_models={snaps["a"].name}).build()
        assert explicit.to_evaluatable().is_restatement


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_with_breaking_change_does_not_restate(make_snapshot):
    specs = _chain_specs()
    specs[0]["new"]["query"] = parse_one("select 1 as ds, 2 as extra")
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    builder = PlanBuilder(context_diff, auto_categorization_enabled=False)
    builder.set_choice(snaps["a"], SnapshotChangeCategory.BREAKING)
    plan = builder.build()

    # Downstream models get new versions and are rebuilt from scratch: no extra work is needed.
    assert snaps["b"].change_category == SnapshotChangeCategory.INDIRECT_BREAKING
    assert not plan.restatements


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_with_non_breaking_change_restates_extension_only(make_snapshot):
    specs = _chain_specs()
    specs[0]["new"]["query"] = parse_one("select 1 as ds, 2 as extra")
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    builder = PlanBuilder(context_diff, auto_categorization_enabled=False)
    builder.set_choice(snaps["a"], SnapshotChangeCategory.NON_BREAKING)
    plan = builder.build()

    assert snaps["b"].change_category == SnapshotChangeCategory.INDIRECT_NON_BREAKING
    expected = (_ts("2023-01-01"), _ts("2023-01-02"))
    assert plan.restatements == {
        snaps["b"].snapshot_id: expected,
        snaps["c"].snapshot_id: expected,
    }


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_inferred_start_is_resolved_through_parents(make_snapshot):
    # b has no explicit start so its start moves together with a's. It has no intervals in the
    # affected range itself, but c (explicit start) does and is derived from b.
    specs = _chain_specs()
    specs[1].update(start=None, intervals=[("2023-01-02", "2023-01-03")])
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()

    assert set(plan.restatements) == {snaps["c"].snapshot_id}
    assert plan.restatements[snaps["c"].snapshot_id] == (_ts("2023-01-01"), _ts("2023-01-02"))


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_depends_on_past_downstream_restates_through_execution_time(
    make_snapshot,
):
    specs = _chain_specs()
    specs[1]["self_referencing"] = True
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()

    assert snaps["b"].depends_on_past
    start, end = plan.restatements[snaps["b"].snapshot_id]
    assert start == _ts("2023-01-01")
    assert end >= _ts(_EXECUTION_TIME)


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_forward_only_downstream_follows_regular_rules(make_snapshot):
    specs = _chain_specs(kind=IncrementalByTimeRangeKind(time_column="ds", forward_only=True))
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()
    assert snaps["b"].snapshot_id in plan.restatements
    assert snaps["c"].snapshot_id in plan.restatements


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_merges_with_explicit_restatement(make_snapshot):
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, _chain_specs())
    plan = PlanBuilder(
        context_diff, restate_models={snaps["a"].name}, start="2023-01-01", end="2023-01-03"
    ).build()

    # The extension range is covered by the explicit range: there is a single, merged range per model.
    assert plan.restatements[snaps["a"].snapshot_id] == (_ts("2023-01-01"), _ts("2023-01-04"))
    for name in ("b", "c"):
        assert plan.restatements[snaps[name].snapshot_id] == (_ts("2023-01-01"), _ts("2023-01-04"))
    # Only explicitly requested models are listed as such.
    assert plan.selected_models_to_restate == {snaps["a"].name}
    assert plan.start_extension_restatements == set()


@time_machine.travel(_EXECUTION_TIME)
@pytest.mark.parametrize("flag", ["select_model", "skip_backfill", "empty_backfill"])
def test_start_extension_warns_instead_of_restating_when_backfill_is_limited(
    make_snapshot, mocker: MockerFixture, flag: str
):
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, _chain_specs())
    kwargs: t.Dict[str, t.Any] = (
        {"backfill_models": {snaps["a"].name}} if flag == "select_model" else {flag: True}
    )
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, console=console, **kwargs).build()

    assert not plan.restatements
    message = console.log_warning.call_args[0][0]
    assert snaps["b"].name in message and snaps["c"].name in message
    assert "--restate-model" in message
    assert (f"--restate-model '{snaps['a'].name}'" in message) == (flag == "empty_backfill")
    assert "--start 2023-01-01 --end 2023-01-01" in message


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_with_select_model_restates_selected_downstream(
    make_snapshot, mocker: MockerFixture
):
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, _chain_specs())
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, console=console, backfill_models={snaps["b"].name}).build()

    # b is selected (c isn't), so only b is restated and the plan warns about c.
    assert set(plan.restatements) == {snaps["b"].snapshot_id}
    message = console.log_warning.call_args[0][0]
    assert snaps["c"].name in message and snaps["b"].name not in message


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_in_diamond_flows_through_unguarded_branch(
    make_snapshot, mocker: MockerFixture
):
    # a -> b (restatement disabled) -> d and a -> c -> d: d is restated through c only.
    intervals = [("2020-01-01", "2023-01-03")]
    specs: t.List[t.Dict[str, t.Any]] = [
        {
            "name": "a",
            "old": {"start": "2023-01-02"},
            "new": {"start": "2023-01-01"},
            "intervals": [("2023-01-02", "2023-01-03")],
        },
        {
            "name": "b",
            "parent": "a",
            "kind": IncrementalByTimeRangeKind(time_column="ds", disable_restatement=True),
            "intervals": intervals,
        },
        {"name": "c", "parent": "a", "intervals": intervals},
        {"name": "d", "parents": ["b", "c"], "intervals": intervals},
    ]
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, console=console).build()

    day = (_ts("2023-01-01"), _ts("2023-01-02"))
    assert plan.restatements == {snaps["c"].snapshot_id: day, snaps["d"].snapshot_id: day}
    console.log_warning.assert_called_once()
    assert snaps["b"].name in console.log_warning.call_args[0][0]


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_cut_by_plan_start_warns_in_prod_only(make_snapshot, mocker: MockerFixture):
    # The range [01-01, 01-03) is cut to [01-02, 01-03) by the plan start. The remainder won't be
    # detected again once this plan is applied.
    def build(is_dev: bool, console) -> Plan:
        context_diff, snaps, _ = _start_extension_context_diff(
            make_snapshot,
            _chain_specs(a_old="2023-01-03", a_new="2023-01-01"),
            environment="dev" if is_dev else "prod",
        )
        return PlanBuilder(
            context_diff,
            is_dev=is_dev,
            start="2023-01-02",
            restate_models=None if is_dev else {snaps["a"].name},
            console=console,
        ).build()

    console = mocker.Mock()
    build(False, console)
    console.log_warning.assert_called_once()
    message = console.log_warning.call_args[0][0]
    assert "--restate-model '\"b\"' --restate-model '\"c\"'" in message
    assert "--start 2023-01-01 --end 2023-01-01" in message

    console = mocker.Mock()
    build(True, console)
    assert not any("cut off" in call[0][0] for call in console.log_warning.call_args_list)


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_depends_on_past_propagates_expanded_range_to_descendants(
    make_snapshot,
):
    specs = [
        {
            "name": "a",
            "old": {"start": "2023-01-02"},
            "new": {"start": "2023-01-01"},
            "intervals": [("2023-01-02", "2023-01-03")],
        },
        {
            "name": "b",
            "parent": "a",
            "self_referencing": True,
            "intervals": [("2020-01-01", "2023-01-03")],
        },
        {
            "name": "c",
            "parent": "b",
            "start": "2023-01-03",
            "intervals": [("2023-01-03", "2023-01-05")],
        },
        {
            "name": "v",
            "parent": "b",
            "kind": ViewKind(),
        },
        {
            "name": "d",
            "parent": "v",
            "start": "2023-01-03",
            "intervals": [("2023-01-03", "2023-01-05")],
        },
    ]
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()

    assert snaps["b"].snapshot_id in plan.restatements
    assert snaps["c"].snapshot_id in plan.restatements
    assert snaps["d"].snapshot_id in plan.restatements

    c_start, c_end = plan.restatements[snaps["c"].snapshot_id]
    assert c_start == _ts("2023-01-01")
    assert c_end >= _ts(_EXECUTION_TIME)

    d_start, d_end = plan.restatements[snaps["d"].snapshot_id]
    assert d_start == _ts("2023-01-01")
    assert d_end >= _ts(_EXECUTION_TIME)


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_full_model_refreshes_previously_materialized_downstream_range(
    make_snapshot, mocker: MockerFixture
):
    specs: t.List[t.Dict[str, t.Any]] = [
        {
            "name": "a",
            "old": {"start": "2023-01-02"},
            "new": {"start": "2023-01-01"},
            "intervals": [("2023-01-02", "2023-01-03")],
        },
        {
            "name": "b",
            "parent": "a",
            "kind": FullKind(),
            "intervals": [("2020-01-01", "2023-01-03")],
        },
        {
            "name": "c",
            "parent": "b",
            "start": "2020-01-01",
            "intervals": [("2020-01-01", "2023-01-03")],
        },
    ]
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, console=console).build()

    assert snaps["b"].snapshot_id in plan.restatements
    assert snaps["c"].snapshot_id in plan.restatements
    c_start, c_end = plan.restatements[snaps["c"].snapshot_id]
    assert c_start == _ts("2020-01-01")
    assert c_end == _ts("2023-01-04")


def test_align_to_interval_unit_independent_start_and_end(make_snapshot):
    from sqlmesh.core.plan.builder import _align_to_interval_unit

    model = SqlModel(name="daily_model", query=parse_one("SELECT 1 as id, ds"), cron="@daily")
    snap = make_snapshot(model)

    start = _ts("2023-01-01 12:00:00")
    end = _ts("2023-01-02 00:00:00")
    aligned_start, aligned_end = _align_to_interval_unit(snap, start, end)
    assert aligned_start == _ts("2023-01-01 00:00:00")
    assert aligned_end == _ts("2023-01-02 00:00:00")

    end_midday = _ts("2023-01-02 12:00:00")
    aligned_start, aligned_end = _align_to_interval_unit(snap, start, end_midday)
    assert aligned_start == _ts("2023-01-01 00:00:00")
    assert aligned_end == _ts("2023-01-03 00:00:00")


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_retained_pre_start_intervals_no_key_error(
    make_snapshot, mocker: MockerFixture
):
    specs: t.List[t.Dict[str, t.Any]] = [
        {
            "name": "a",
            "old": {"start": "2023-01-02"},
            "new": {"start": "2023-01-01"},
            "intervals": [("2023-01-02", "2023-01-03")],
        },
        {
            "name": "b",
            "parent": "a",
            "start": "2023-01-05",
            "intervals": [("2023-01-01", "2023-01-03"), ("2023-01-05", "2023-01-10")],
        },
    ]
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, console=console).build()

    assert snaps["b"].snapshot_id not in plan.restatements
    console.log_warning.assert_called_once()
    message = console.log_warning.call_args[0][0]
    assert snaps["b"].name in message
    assert "Move those starts earlier" in message
    assert "sqlmesh plan" not in message


def test_is_start_resolvable_memoization_diamond_dag(make_snapshot):
    from sqlmesh.core.plan.builder import _is_start_resolvable

    class CountingCache(dict):
        def __setitem__(self, snapshot_id, resolved):
            assert snapshot_id not in self
            super().__setitem__(snapshot_id, resolved)

    snapshots = {}
    all_nodes = {}
    root = make_snapshot(
        SqlModel(name="root", query=parse_one("SELECT 1 as ds"), start="2023-01-01")
    )
    snapshots[root.snapshot_id] = root
    all_nodes[root.name] = root.model
    prev_layer = [root]

    for level in range(3):
        next_layer = []
        for i in range(2):
            node = make_snapshot(
                SqlModel(
                    name=f"level_{level}_node_{i}",
                    query=parse_one(
                        " UNION ALL ".join(f"SELECT ds FROM {p.name}" for p in prev_layer)
                    ),
                ),
                nodes=all_nodes,
            )
            snapshots[node.snapshot_id] = node
            next_layer.append(node)
        for n in next_layer:
            all_nodes[n.name] = n.model
        prev_layer = next_layer

    leaf = prev_layer[0]
    cache = CountingCache()
    assert _is_start_resolvable(leaf, snapshots, cache=cache)
    assert root.snapshot_id in cache
    assert leaf.snapshot_id in cache


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_caps_future_old_start_to_execution_time(make_snapshot):
    specs = _chain_specs(a_old="2023-01-10", a_new="2023-01-01")
    specs[0]["intervals"] = []
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    plan = PlanBuilder(context_diff).build()

    assert plan.start_extensions[snaps["a"].name] == (_ts("2023-01-01"), _ts("2023-01-04"))


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_full_model_skip_backfill_warns_with_full_materialized_range(
    make_snapshot, mocker: MockerFixture
):
    specs: t.List[t.Dict[str, t.Any]] = [
        {
            "name": "a",
            "old": {"start": "2023-01-02"},
            "new": {"start": "2023-01-01"},
            "intervals": [("2023-01-02", "2023-01-04")],
        },
        {
            "name": "b",
            "parent": "a",
            "kind": FullKind(),
            "start": "2023-01-02",
            "intervals": [("2023-01-02", "2023-01-04")],
        },
        {
            "name": "c",
            "parent": "b",
            "start": "2023-01-01",
            "intervals": [("2023-01-01", "2023-01-04")],
        },
    ]
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, skip_backfill=True, console=console).build()

    assert not plan.restatements
    console.log_warning.assert_called_once()
    message = console.log_warning.call_args[0][0]
    assert snaps["b"].name in message and snaps["c"].name in message
    assert "--start 2023-01-01 --end 2023-01-04" in message


@time_machine.travel(_EXECUTION_TIME)
def test_start_extension_partial_retained_pre_start_warns_and_restates_active_portion(
    make_snapshot, mocker: MockerFixture
):
    specs: t.List[t.Dict[str, t.Any]] = [
        {
            "name": "a",
            "old": {"start": "2023-01-03"},
            "new": {"start": "2023-01-01"},
            "intervals": [("2023-01-03", "2023-01-05")],
        },
        {
            "name": "b",
            "parent": "a",
            "start": "2023-01-02",
            "intervals": [("2023-01-01", "2023-01-05")],
        },
    ]
    context_diff, snaps, _ = _start_extension_context_diff(make_snapshot, specs)
    console = mocker.Mock()
    plan = PlanBuilder(context_diff, console=console).build()

    assert snaps["b"].snapshot_id in plan.restatements
    console.log_warning.assert_called_once()
    message = console.log_warning.call_args[0][0]
    assert snaps["b"].name in message
    assert "Move those starts earlier" in message
