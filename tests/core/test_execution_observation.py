# SPDX-License-Identifier: Apache-2.0
import logging
import re
from dataclasses import dataclass, field
from contextvars import ContextVar
from itertools import count
from threading import Barrier, BrokenBarrierError

import pytest

from sqlmesh.core.execution_observation import (
    action,
    observer_scope,
    update_execution,
    execution_context_factory,
)


@dataclass
class Observer:
    events: list = field(default_factory=list)

    def __call__(self, phase, facts, error):
        self.events.append((phase, dict(facts), error))


def test_native_facts_have_no_telemetry_policy():
    observer = Observer()
    error = ValueError("view failed")
    with observer_scope(observer), pytest.raises(ValueError) as raised:
        with action("virtual", "promote", target="view"):
            update_execution(source_table="table")
            raise error
    assert raised.value is error
    assert observer.events == [
        ("start", {"kind": "virtual", "action": "promote", "target": "view"}, None),
        (
            "finish",
            {"kind": "virtual", "action": "promote", "target": "view", "source_table": "table"},
            error,
        ),
    ]


@pytest.mark.parametrize("phase", ["start", "finish"])
@pytest.mark.parametrize("failure", [None, ValueError("native failure"), KeyboardInterrupt()])
def test_observer_errors_cannot_change_workload_outcome(phase, failure):
    calls = []

    def observer(event, facts, error):
        calls.append(event)
        if event == phase:
            raise RuntimeError("observer failure")

    def workload():
        with observer_scope(observer), action("query", "execute"):
            if failure is not None:
                raise failure
            return 42

    if failure is None:
        assert workload() == 42
    else:
        with pytest.raises(type(failure)) as raised:
            workload()
        assert raised.value is failure
    assert calls == ["start", "finish"]


def test_disabled_observer_does_not_create_metadata():
    from sqlmesh.core.console import TerminalConsole

    assert TerminalConsole().get_execution_observer() is None
    with action("query", "execute") as metadata:
        assert metadata is None


def test_real_adapter_preserves_sql_and_errors(duck_conn, caplog):
    from sqlmesh.core.engine_adapter import DuckDBEngineAdapter

    adapter = DuckDBEngineAdapter(lambda: duck_conn)
    observer = Observer()
    sql = "SELECT\n  1 AS observed_value"
    with caplog.at_level(logging.DEBUG), observer_scope(observer):
        adapter.execute(sql)
        with pytest.raises(Exception):
            adapter.execute("SELECT * FROM missing_observed_table")
    queries = [event for event in observer.events if event[0] == "finish"]
    assert len(queries) == 2
    assert queries[0][2] is None
    assert queries[1][2] is not None
    assert all(
        event[1] == {"kind": "query", "action": "execute", "engine": "duckdb"} for event in queries
    )
    assert f"Executing SQL: {sql}" in [record.getMessage() for record in caplog.records]
    assert "Executing SQL: SELECT * FROM missing_observed_table" in [
        record.getMessage() for record in caplog.records
    ]


def test_native_dag_copies_consumer_context_not_predecessor_context():
    from sqlmesh.utils.concurrency import ConcurrentDAGExecutor
    from sqlmesh.utils.dag import DAG

    consumer_context = ContextVar("consumer_context", default=None)
    observer = Observer()
    dag = DAG()
    dag.add("second", {"first"})

    def execute(name):
        assert consumer_context.get() == "stage"
        consumer_context.set(name)
        with action("physical", "create", target=name):
            pass

    with observer_scope(observer):
        token = consumer_context.set("stage")
        try:
            errors, skipped = ConcurrentDAGExecutor(
                dag, execute, 2, False, execution_context_factory()
            ).run()
        finally:
            consumer_context.reset(token)
    assert not errors and not skipped
    assert len(observer.events) == 4


def test_concurrent_model_hooks_keep_batch_context_and_original_failures():
    """Real DAG workers retain independent batch scopes even when one fails."""
    from threading import Barrier, Lock, get_ident

    from sqlmesh.utils.concurrency import ConcurrentDAGExecutor
    from sqlmesh.utils.dag import DAG

    consumer_context = ContextVar("batch_context", default="plan")
    barrier = Barrier(2)
    lock = Lock()
    events = []
    failure = RuntimeError("model evaluation failed")
    dag = DAG()
    dag.add(0)
    dag.add(1)

    def observer(phase, facts, error):
        with lock:
            events.append((phase, dict(facts), error, get_ident(), consumer_context.get()))

    def execute(batch):
        assert consumer_context.get() == "plan"
        token = consumer_context.set(batch)
        try:
            with action("model", "evaluate", batch_index=batch, interval=(batch, batch + 1)):
                barrier.wait(timeout=5)
                if batch == 1:
                    raise failure
        finally:
            consumer_context.reset(token)

    with observer_scope(observer):
        errors, skipped = ConcurrentDAGExecutor(
            dag, execute, 2, False, execution_context_factory()
        ).run()
    assert len(errors) == 1 and errors[0].__cause__ is failure
    assert not skipped
    assert len({event[3] for event in events}) == 2
    for batch in (0, 1):
        batch_events = [event for event in events if event[1]["batch_index"] == batch]
        assert [event[0] for event in batch_events] == ["start", "finish"]
        assert all(event[4] == batch for event in batch_events)
        assert batch_events[-1][2] is (failure if batch == 1 else None)
    assert consumer_context.get() == "plan"


def test_read_only_identity_and_callback_reentry():
    events = []
    native = object()

    def observer(phase, facts, error):
        events.append((phase, facts, error))
        with pytest.raises(TypeError):
            facts["kind"] = "corrupt"
        update_execution(corrupt=True)
        with action("query", "observer-query"):
            update_execution(corrupt=True)

    with observer_scope(observer), action("model", "evaluate", snapshot=native):
        with action("query", "execute"):
            update_execution(late=True)
        update_execution(target="late table")
    assert [event[0] for event in events] == ["start", "start", "finish", "finish"]
    assert events[0][1] is events[-1][1]
    assert events[1][1] is events[2][1]
    assert events[-1][1]["snapshot"] is native
    assert events[-1][1]["target"] == "late table"
    assert "late" not in events[-1][1]
    assert all("corrupt" not in event[1] for event in events)


def test_explicit_disabled_scope_isolates_parent_metadata():
    observer = Observer()
    with observer_scope(observer), action("model", "evaluate"):
        with observer_scope(None), action("query", "execute"):
            update_execution(corrupt=True)
        update_execution(target="parent")
    assert len(observer.events) == 2
    assert observer.events[-1][1] == {"kind": "model", "action": "evaluate", "target": "parent"}


def test_console_scope_getter_failure_and_nested_reuse():
    from sqlmesh.core.execution_observation import console_observer_scope
    from unittest.mock import Mock

    console = Mock()
    console.get_execution_observer.side_effect = ValueError("getter failed")
    with console_observer_scope(console), action("query", "execute") as facts:
        assert facts is None
    observer = Observer()
    console.reset_mock(side_effect=True)
    console.get_execution_observer.return_value = observer
    with console_observer_scope(console):
        with console_observer_scope(console), action("model", "evaluate"):
            pass
    console.get_execution_observer.assert_called_once_with()
    assert len(observer.events) == 2
    console.reset_mock()
    with observer_scope(None), console_observer_scope(console):
        with action("query", "execute") as facts:
            assert facts is None
    console.get_execution_observer.assert_not_called()


def test_unobserved_context_factory_is_disabled():
    assert execution_context_factory() is None
    with observer_scope(None):
        assert execution_context_factory() is None


@pytest.mark.parametrize("phase", ["start", "finish"])
def test_callback_base_exception_propagates_and_scope_is_restored(phase):
    interrupt = KeyboardInterrupt()
    events = []

    def observer(event, facts, error):
        events.append(event)
        if event == phase:
            raise interrupt

    with pytest.raises(KeyboardInterrupt) as raised:
        with observer_scope(observer), action("query", "execute"):
            pass
    assert raised.value is interrupt
    assert events == (["start"] if phase == "start" else ["start", "finish"])
    with action("query", "execute") as facts:
        assert facts is None
    observed = Observer()
    with observer_scope(observed), action("model", "evaluate"):
        update_execution(target="clean")
    assert len(observed.events) == 2
    assert observed.events[-1][1]["target"] == "clean"


def test_disabled_and_observed_adapter_sql_and_side_effects_match(duck_conn, mocker):
    from sqlmesh.core.engine_adapter import DuckDBEngineAdapter

    adapter = DuckDBEngineAdapter(lambda: duck_conn)
    execute = mocker.spy(adapter, "_execute")
    sql_log = mocker.spy(adapter, "_log_sql")
    sql = "CREATE OR REPLACE TABLE observed_effect AS SELECT 42 AS value"
    calls = []
    for observer in (None, Observer()):
        execute.reset_mock()
        sql_log.reset_mock()
        with observer_scope(observer):
            adapter.execute(sql)
        calls.append((execute.call_args_list, sql_log.call_args_list))
        assert duck_conn.execute("SELECT value FROM observed_effect").fetchall() == [(42,)]
    assert calls[0] == calls[1]
    assert len(calls[0][0]) == 1


def test_default_dag_does_not_capture_context(mocker):
    from sqlmesh.utils.concurrency import ConcurrentDAGExecutor, concurrent_apply_to_dag
    from sqlmesh.utils.dag import DAG

    copy = mocker.patch("contextvars.copy_context", side_effect=AssertionError("unexpected copy"))
    dag = DAG()
    dag.add("node")
    for workers in (1, 2):
        concurrent_apply_to_dag(dag, lambda _: None, workers)
        executor = ConcurrentDAGExecutor(dag, lambda _: None, workers, False)
        executor.run()
        assert executor._context is None
    copy.assert_not_called()


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("registration", ["console", "explicit", "disabled", "broken"])
def test_plan_and_scheduler_registration(mocker, make_snapshot, workers, registration):
    from contextlib import nullcontext
    from sqlglot import parse_one
    from sqlmesh.core.console import TerminalConsole
    from sqlmesh.core.environment import EnvironmentNamingInfo
    from sqlmesh.core.model import SqlModel, FullKind
    from sqlmesh.core.plan.evaluator import BuiltInPlanEvaluator
    from sqlmesh.core.plan import stages
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot import DeployabilityIndex, SnapshotChangeCategory
    from sqlmesh.utils.date import to_timestamp

    snapshot = make_snapshot(
        SqlModel(name="test.model", kind=FullKind(), query=parse_one("SELECT 1 AS a"))
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    console = TerminalConsole()
    observer = Observer()
    getter = mocker.patch.object(console, "get_execution_observer", return_value=observer)
    if registration == "broken":
        getter.side_effect = RuntimeError("getter failure")
    native = mocker.MagicMock()
    native.execution_tracker.get_execution_stats.return_value = None
    native.get_snapshots_to_create.return_value = []
    native.set_correlation_id.return_value = native
    scheduler = Scheduler(
        [snapshot], native, mocker.MagicMock(), None, max_workers=workers, console=console
    )
    workload = []
    consumer = ContextVar("plan_consumer", default=None)

    def evaluate(*args, **kwargs):
        if registration in ("console", "explicit"):
            assert consumer.get() == "stage"
        with action("query", "execute"):
            workload.append(True)
        return []

    mocker.patch.object(scheduler, "evaluate", side_effect=evaluate)
    evaluator = BuiltInPlanEvaluator(
        mocker.MagicMock(), native, mocker.Mock(), None, console=console
    )
    stage = stages.BeforeAllStage(statements=[], all_snapshots=[])
    mocker.patch("sqlmesh.core.plan.evaluator.stages.build_plan_stages", return_value=[stage])
    mocker.patch("sqlmesh.core.plan.evaluator.analytics.collector")

    def run_scheduler(*args):
        token = consumer.set("stage")
        try:
            errors, skipped = scheduler.run_merged_intervals(
                merged_intervals={
                    snapshot: [(to_timestamp("2024-01-01"), to_timestamp("2024-01-02"))]
                },
                deployability_index=DeployabilityIndex.all_deployable(),
                environment_naming_info=EnvironmentNamingInfo(),
            )
            assert not errors and not skipped
        finally:
            consumer.reset(token)

    mocker.patch.object(evaluator, "visit_before_all_stage", side_effect=run_scheduler)
    scope = (
        observer_scope(observer if registration == "explicit" else None)
        if registration in ("explicit", "disabled")
        else nullcontext()
    )
    with scope:
        evaluator.evaluate(mocker.Mock(plan_id="observed-plan"))
    assert workload == [True]
    assert getter.call_count == (1 if registration in ("console", "broken") else 0)
    if registration in ("console", "explicit"):
        assert [(phase, facts["kind"]) for phase, facts, _ in observer.events] == [
            ("start", "plan"),
            ("start", "stage"),
            ("start", "schedule"),
            ("start", "schedule"),
            ("finish", "schedule"),
            ("start", "model"),
            ("start", "query"),
            ("finish", "query"),
            ("finish", "model"),
            ("finish", "schedule"),
            ("finish", "stage"),
            ("finish", "plan"),
        ]
    else:
        assert observer.events == []


@pytest.mark.parametrize("registration", ["console", "disabled"])
def test_standalone_scheduler_observes_environment_statement_queries(
    duck_conn, mocker, registration
):
    from contextlib import nullcontext

    from sqlmesh.core.engine_adapter import DuckDBEngineAdapter
    from sqlmesh.core.environment import EnvironmentNamingInfo, EnvironmentStatements
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot import DeployabilityIndex, SnapshotEvaluator

    observer = Observer()
    console = mocker.MagicMock()
    getter = mocker.patch.object(console, "get_execution_observer", return_value=observer)
    state_sync = mocker.MagicMock()
    state_sync.get_environment_statements.return_value = [
        EnvironmentStatements(
            before_all=["CREATE TABLE observed_environment (stage VARCHAR)"],
            after_all=["INSERT INTO observed_environment VALUES ('after')"],
            python_env={},
        )
    ]
    scheduler = Scheduler(
        snapshots=[],
        snapshot_evaluator=SnapshotEvaluator(DuckDBEngineAdapter(lambda: duck_conn)),
        state_sync=state_sync,
        default_catalog=None,
        console=console,
    )

    scope = observer_scope(None) if registration == "disabled" else nullcontext()
    with scope:
        errors, skipped = scheduler.run_merged_intervals(
            merged_intervals={},
            deployability_index=DeployabilityIndex.all_deployable(),
            environment_naming_info=EnvironmentNamingInfo(name="observed"),
            run_environment_statements=True,
        )

    assert not errors and not skipped
    assert duck_conn.execute("SELECT stage FROM observed_environment").fetchall() == [("after",)]
    if registration == "console":
        assert [(phase, facts["kind"], facts["action"]) for phase, facts, _ in observer.events] == [
            ("start", "schedule", "execute"),
            ("start", "schedule", "batch"),
            ("finish", "schedule", "batch"),
            ("start", "query", "execute"),
            ("finish", "query", "execute"),
            ("start", "query", "execute"),
            ("finish", "query", "execute"),
            ("finish", "schedule", "execute"),
        ]
        assert all(error is None for phase, _, error in observer.events if phase == "finish")
        getter.assert_called_once_with()
    else:
        assert observer.events == []
        getter.assert_not_called()


@pytest.mark.parametrize("failing_stage", ["before_all", "after_all"])
def test_standalone_scheduler_restores_observer_scope_after_environment_query_error(
    duck_conn, mocker, failing_stage
):
    from sqlmesh.core.engine_adapter import DuckDBEngineAdapter
    from sqlmesh.core.environment import EnvironmentNamingInfo, EnvironmentStatements
    from sqlmesh.core.scheduler import Scheduler
    from sqlmesh.core.snapshot import DeployabilityIndex, SnapshotEvaluator
    from sqlmesh.utils.errors import SQLMeshError

    observer = Observer()
    console = mocker.MagicMock()
    getter = mocker.patch.object(console, "get_execution_observer", return_value=observer)
    state_sync = mocker.MagicMock()
    state_sync.get_environment_statements.return_value = [
        EnvironmentStatements(
            before_all=(
                ["SELECT * FROM missing_before_all"]
                if failing_stage == "before_all"
                else ["SELECT 1"]
            ),
            after_all=(["SELECT * FROM missing_after_all"] if failing_stage == "after_all" else []),
            python_env={},
        )
    ]
    scheduler = Scheduler(
        snapshots=[],
        snapshot_evaluator=SnapshotEvaluator(DuckDBEngineAdapter(lambda: duck_conn)),
        state_sync=state_sync,
        default_catalog=None,
        console=console,
    )

    with pytest.raises(SQLMeshError):
        scheduler.run_merged_intervals(
            merged_intervals={},
            deployability_index=DeployabilityIndex.all_deployable(),
            environment_naming_info=EnvironmentNamingInfo(name="observed"),
            run_environment_statements=True,
        )

    query_events = [event for event in observer.events if event[1]["kind"] == "query"]
    assert len(query_events) == (2 if failing_stage == "before_all" else 4)
    assert query_events[-1][0] == "finish"
    assert query_events[-1][2] is not None
    getter.assert_called_once_with()
    state_sync.recycle.assert_not_called()

    with action("query", "outside") as facts:
        assert facts is None


DAY_MS = 24 * 60 * 60 * 1000

SIGNAL_DEFINITION = """
from sqlmesh import signal


@signal()
def gate(batch, mode: str):
    if mode == "raise":
        raise ValueError("signal boom")
    return mode == "ready"
"""

PARENT_MODEL = "MODEL (name db.parent, kind FULL); SELECT CAST(val AS INT) AS v FROM raw.source"
CHILD_MODEL = "MODEL (name db.child, kind FULL); SELECT v FROM db.parent"


def _project(tmp_path, mocker, files=None, **connection):
    """A DuckDB project whose Context console hands out a recording observer."""
    from sqlmesh.core.config import Config, DuckDBConnectionConfig, ModelDefaultsConfig
    from sqlmesh.core.context import Context

    files = {
        "models/parent.sql": PARENT_MODEL,
        "models/child.sql": CHILD_MODEL,
        **(files or {}),
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    context = Context(
        paths=tmp_path,
        config=Config(
            default_connection=DuckDBConnectionConfig(
                database=str(tmp_path / "warehouse.duckdb"), **connection
            ),
            model_defaults=ModelDefaultsConfig(dialect="duckdb"),
        ),
    )
    context.engine_adapter.execute("CREATE SCHEMA IF NOT EXISTS raw")
    context.engine_adapter.execute("CREATE TABLE IF NOT EXISTS raw.source (val TEXT)")
    context.engine_adapter.execute("INSERT INTO raw.source VALUES ('1')")

    observer = Observer()
    getter = mocker.patch.object(context.console, "get_execution_observer", return_value=observer)
    return context, observer, getter


def _apply(context, environment="prod", **kwargs):
    context.plan(environment, auto_apply=True, no_prompts=True, **kwargs)


def _tomorrow():
    from sqlmesh.utils.date import now_timestamp

    return now_timestamp() + 2 * DAY_MS


def _events(observer, kind, name, phase="finish"):
    return [
        (facts, error)
        for event_phase, facts, error in observer.events
        if event_phase == phase and facts["kind"] == kind and facts["action"] == name
    ]


def _nesting(observer):
    """(parent, child) labels of every non-query start, for serial execution."""
    stack, nesting = [], []
    for phase, facts, _ in observer.events:
        if facts["kind"] == "query":
            continue
        label = f"{facts['kind']}/{facts['action']}"
        if phase == "start":
            nesting.append((stack[-1] if stack else None, label))
            stack.append(label)
        else:
            assert stack.pop() == label
    assert not stack
    return nesting


def test_plan_events_nest_and_report_previous_environment(tmp_path, mocker):
    context, observer, _ = _project(tmp_path, mocker)

    _apply(context)

    nesting = set(_nesting(observer))
    assert (None, "plan/evaluate") in nesting
    assert ("plan/evaluate", "stage/BackfillStage") in nesting
    assert ("stage/BackfillStage", "schedule/execute") in nesting
    assert ("schedule/execute", "schedule/batch") in nesting
    assert ("schedule/execute", "model/evaluate") in nesting
    assert {parent for parent, child in nesting if child.startswith("stage/")} == {"plan/evaluate"}

    [(facts, error)] = _events(observer, "plan", "evaluate")
    assert error is None
    assert facts["plan"].environment.name == "prod"
    assert facts["previous_environment"] is None
    # State reads made while building stages are inside the plan scope.
    assert observer.events[0][1]["kind"] == "plan"
    assert observer.events[1][1]["kind"] == "query"

    previous = context.state_sync.get_environment("prod")
    (tmp_path / "models/child.sql").write_text(
        "MODEL (name db.child, kind FULL); SELECT v + 1 AS v FROM db.parent", encoding="utf-8"
    )
    context.load()
    observer.events.clear()
    _apply(context)

    [(facts, _)] = _events(observer, "plan", "evaluate")
    assert facts["previous_environment"].plan_id == previous.plan_id


def test_plan_stage_building_failure_is_reported(tmp_path, mocker):
    from sqlmesh.core.plan.stages import PlanStagesBuilder

    context, observer, _ = _project(tmp_path, mocker)
    failure = RuntimeError("cannot build stages")
    mocker.patch.object(PlanStagesBuilder, "_adjust_intervals", side_effect=failure)

    with pytest.raises(RuntimeError):
        _apply(context)

    [(facts, error)] = _events(observer, "plan", "evaluate")
    assert error is failure
    assert facts["previous_environment"] is None
    assert not [event for event in observer.events if event[1]["kind"] == "stage"]


def test_run_events_nest_and_report_facts(tmp_path, mocker):
    from sqlmesh.utils import CompletionStatus

    context, observer, getter = _project(tmp_path, mocker)
    _apply(context)
    observer.events.clear()
    getter.reset_mock()
    execution_time = _tomorrow()

    assert context.run("prod", execution_time=execution_time) == CompletionStatus.SUCCESS

    getter.assert_called_once_with()
    nesting = set(_nesting(observer))
    assert (None, "run/execute") in nesting
    assert ("run/execute", "schedule/execute") in nesting
    assert ("schedule/execute", "schedule/batch") in nesting
    assert ("schedule/execute", "model/evaluate") in nesting

    [(start, _)] = _events(observer, "run", "execute", "start")
    [(finish, error)] = _events(observer, "run", "execute")
    assert error is None
    assert start["environment"] == "prod"
    assert start["native_run_id"]
    assert "completion_status" not in start
    assert finish["completion_status"] == CompletionStatus.SUCCESS

    [(start, _)] = _events(observer, "schedule", "execute", "start")
    [(finish, error)] = _events(observer, "schedule", "execute")
    assert error is None
    assert start["environment_naming_info"].name == "prod"
    assert start["audit_only"] is False
    assert start["is_restatement"] is False
    assert start["execution_time"] == execution_time
    assert finish["errors"] == []
    assert finish["skipped_intervals"] == []


def test_run_with_failing_model_reports_status_and_errors(tmp_path, mocker):
    from sqlmesh.utils import CompletionStatus

    context, observer, _ = _project(tmp_path, mocker)
    _apply(context)
    context.engine_adapter.execute("INSERT INTO raw.source VALUES ('not a number')")
    observer.events.clear()

    assert context.run("prod", execution_time=_tomorrow()) == CompletionStatus.FAILURE

    [(facts, error)] = _events(observer, "run", "execute")
    assert error is None
    assert facts["completion_status"] == CompletionStatus.FAILURE
    [(facts, error)] = _events(observer, "schedule", "execute")
    assert error is None
    assert [e.node.snapshot_name for e in facts["errors"]] == ['"warehouse"."db"."parent"']
    assert [node.snapshot_name for node in facts["skipped_intervals"]] == [
        '"warehouse"."db"."child"'
    ]


def test_run_with_nothing_due_has_no_schedule_events(tmp_path, mocker):
    from sqlmesh.utils import CompletionStatus

    context, observer, _ = _project(tmp_path, mocker)
    _apply(context)
    observer.events.clear()

    assert context.run("prod") == CompletionStatus.NOTHING_TO_DO

    assert _nesting(observer) == [(None, "run/execute")]
    [(facts, error)] = _events(observer, "run", "execute")
    assert error is None
    assert facts["completion_status"] == CompletionStatus.NOTHING_TO_DO


def test_run_restart_is_one_event_per_attempt(tmp_path, mocker):
    from sqlmesh.utils.errors import CircuitBreakerError

    context, observer, _ = _project(tmp_path, mocker)
    _apply(context)
    observer.events.clear()
    native_run = context._run
    attempts = []

    def run_with_one_environment_change(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            kwargs["circuit_breaker"] = lambda: True
        return native_run(*args, **kwargs)

    mocker.patch.object(context, "_run", side_effect=run_with_one_environment_change)

    assert context.run("prod", execution_time=_tomorrow()).is_success

    first, second = _events(observer, "run", "execute")
    assert isinstance(first[1], CircuitBreakerError)
    assert "completion_status" not in first[0]
    assert second[1] is None
    assert second[0]["completion_status"].is_success
    assert first[0]["native_run_id"] == second[0]["native_run_id"]
    interrupted = _events(observer, "schedule", "execute")[0]
    assert isinstance(interrupted[1], CircuitBreakerError)
    assert interrupted[0]["errors"]
    assert "skipped_intervals" in interrupted[0]


@pytest.mark.parametrize(
    "fail_workload, observe",
    [(False, True), (True, True), (True, False)],
    ids=["cleanup-only", "combined-observed", "combined-unobserved"],
)
def test_schedule_keeps_errors_when_after_all_fails(tmp_path, mocker, fail_workload, observe):
    import time_machine

    from sqlmesh.core.macros import RuntimeStage

    context, observer, getter = _project(tmp_path, mocker)
    with time_machine.travel("2025-01-02 00:00:00 UTC", tick=False):
        _apply(context)
    if fail_workload:
        context.engine_adapter.execute("INSERT INTO raw.source VALUES ('not a number')")
    observer.events.clear()
    if not observe:
        getter.return_value = None
    reported = mocker.spy(context.console, "log_failed_models")
    failure = RuntimeError("after_all failed")

    def statements(*args, **kwargs):
        if kwargs["runtime_stage"] == RuntimeStage.AFTER_ALL:
            raise failure

    mocker.patch("sqlmesh.core.scheduler.execute_environment_statements", side_effect=statements)

    with pytest.raises(RuntimeError) as raised:
        context.run(
            "prod",
            start="2025-01-02",
            end="2025-01-02",
            execution_time="2025-01-03",
            ignore_cron=True,
            skip_janitor=True,
        )
    assert raised.value is failure

    reported.assert_called_once()
    (dag_errors,) = reported.call_args.args
    parent = '"warehouse"."db"."parent"'
    child = '"warehouse"."db"."child"'
    assert [error.node.snapshot_name for error in dag_errors] == ([parent] if fail_workload else [])

    if observe:
        [(facts, error)] = _events(observer, "schedule", "execute")
        assert error is failure
        assert facts["errors"] == dag_errors
        assert [node.snapshot_name for node in facts["skipped_intervals"]] == (
            [child] if fail_workload else []
        )
        if fail_workload:
            [(_, model_error)] = _model_events(observer, "model", "evaluate", "parent")
            assert dag_errors[0].__cause__ is model_error
            assert model_error is not None and model_error is not failure
        [(run_facts, run_error)] = _events(observer, "run", "execute")
        assert run_error is failure
        assert "completion_status" not in run_facts
    else:
        assert observer.events == []


def _gated(name, mode, query="SELECT 1 AS v"):
    return f"MODEL (name db.{name}, kind FULL, signals (gate(mode := '{mode}'))); {query}"


@pytest.mark.parametrize("mode", ["ready", "hold"])
def test_signal_check_events(tmp_path, mocker, mode):
    context, observer, _ = _project(
        tmp_path,
        mocker,
        {"signals/gate.py": SIGNAL_DEFINITION, "models/parent.sql": _gated("parent", mode)},
    )
    progress = mocker.spy(context.console, "update_signal_progress")

    _apply(context)

    assert ("schedule/batch", "signal/check") in _nesting(observer)
    [(start, _)] = _events(observer, "signal", "check", "start")
    [(finish, error)] = _events(observer, "signal", "check")
    assert error is None
    assert start["snapshot"].name == '"warehouse"."db"."parent"'
    assert start["signal_name"] == "gate"
    assert start["signal_idx"] == 0
    assert start["check_intervals"]
    assert "ready_intervals" not in start
    assert finish["ready_intervals"] == (start["check_intervals"] if mode == "ready" else [])
    assert progress.call_args.kwargs["ready_intervals"] is finish["ready_intervals"]


def test_signal_check_reports_the_propagating_error(tmp_path, mocker):
    from sqlmesh.utils.errors import SignalEvalError

    context, observer, _ = _project(
        tmp_path,
        mocker,
        {"signals/gate.py": SIGNAL_DEFINITION, "models/parent.sql": _gated("parent", "raise")},
    )

    with pytest.raises(Exception):
        _apply(context)

    [(facts, error)] = _events(observer, "signal", "check")
    assert isinstance(error, SignalEvalError)
    assert "for 'db.parent' at" in str(error)
    assert "ready_intervals" not in facts
    assert _events(observer, "schedule", "batch")[0][1] is error
    assert _events(observer, "plan", "evaluate")[0][1] is not None


def test_due_and_batched_intervals_differ_below_a_held_model(tmp_path, mocker):
    context, observer, _ = _project(
        tmp_path,
        mocker,
        {"signals/gate.py": SIGNAL_DEFINITION, "models/parent.sql": _gated("parent", "hold")},
    )

    _apply(context)

    [(start, _)] = _events(observer, "schedule", "batch", "start")
    [(finish, _)] = _events(observer, "schedule", "batch")
    assert "batched_intervals" not in start
    due = {s.name: i for s, i in finish["merged_intervals"].items()}
    batched = {s.name: i for s, i in finish["batched_intervals"].items()}
    assert due['"warehouse"."db"."parent"'] and due['"warehouse"."db"."child"']
    assert batched == {'"warehouse"."db"."parent"': [], '"warehouse"."db"."child"': []}


AUDITED_FILES = {
    "models/parent.sql": (
        "MODEL (name db.parent, kind FULL, audits (positive(), positive(blocking := false), "
        "positive(blocking := true), ignored())); "
        "SELECT CAST(val AS INT) AS v FROM raw.source"
    ),
    "audits/positive.sql": "AUDIT (name positive); SELECT * FROM @this_model WHERE v < 0",
    "audits/ignored.sql": "AUDIT (name ignored, skip true); SELECT * FROM @this_model",
    "audits/standalone.sql": (
        "AUDIT (name standalone_check, standalone true); SELECT * FROM db.parent WHERE v < 0"
    ),
}


def test_context_audit_reports_complete_audit_facts(tmp_path, mocker):
    context, observer, getter = _project(tmp_path, mocker, AUDITED_FILES)
    _apply(context)
    observer.events.clear()
    getter.reset_mock()

    assert context.audit(start="2024-01-01", end="2024-01-02")

    getter.assert_called_once_with()
    starts = [facts for facts, _ in _events(observer, "audit", "audit", "start")]
    finishes = [facts for facts, _ in _events(observer, "audit", "audit")]
    assert len(starts) == len(finishes) == 5
    assert all(facts["start"] == "2024-01-01" and facts["end"] == "2024-01-02" for facts in starts)
    assert all("blocking" not in facts and "query" not in facts for facts in starts)

    model = [f for f in finishes if f["snapshot"].name == '"warehouse"."db"."parent"']
    assert [(f["audit_name"], f["definition_index"]) for f in model] == [
        ("positive", 0),
        ("positive", 1),
        ("positive", 2),
        ("ignored", 3),
    ]
    assert [f["blocking"] for f in model[:3]] == [True, False, True]
    assert all(f["query"] is f["audit_result"].query for f in model[:3])
    assert model[3]["audit_result"].skipped
    assert "blocking" not in model[3] and "query" not in model[3]

    [standalone] = [f for f in finishes if f["audit_name"] == "standalone_check"]
    assert standalone["snapshot"].is_audit
    assert standalone["definition_index"] == 0
    assert standalone["blocking"] is False
    assert standalone["query"] is standalone["audit_result"].query


def test_failing_audit_query_reports_blocking_and_query(tmp_path, mocker):
    context, observer, _ = _project(
        tmp_path,
        mocker,
        {
            "models/parent.sql": (
                "MODEL (name db.parent, kind FULL, audits (numeric(blocking := false))); "
                "SELECT 1 AS v"
            ),
            "audits/numeric.sql": (
                "AUDIT (name numeric); SELECT CAST(val AS INT) AS x FROM raw.source WHERE val IS NULL "
                "OR CAST(val AS INT) < 0"
            ),
        },
    )
    _apply(context)
    context.engine_adapter.execute("INSERT INTO raw.source VALUES ('not a number')")
    observer.events.clear()

    with pytest.raises(Exception) as raised:
        context.audit(start="2024-01-01", end="2024-01-02")

    [(facts, error)] = _events(observer, "audit", "audit")
    assert error is raised.value
    assert facts["blocking"] is False
    assert "raw" in facts["query"].sql()
    assert "audit_result" not in facts


def _normalize_sql(sql):
    """Removes what differs between two identical projects: IDs and clock values."""
    sql = re.sub(r"/\* SQLMESH_\w+: \w+ \*/", "", sql)
    sql = re.sub(r"\b[0-9a-f]{32}\b", "<id>", sql)
    sql = re.sub(r"\b(__temp_\w+)_[a-z0-9]{8}\b", r"\1_<random>", sql)
    sql = re.sub(r"\b\d{13}\b", "<ms>", sql)
    return re.sub(r"\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}:\d{2}(\.\d+)?)?", "<date>", sql)


@pytest.mark.parametrize("disabled", ["no_observer", "disabled_scope"])
def test_unobserved_commands_have_the_same_results(tmp_path, mocker, disabled):
    from contextlib import nullcontext

    from sqlmesh.core.engine_adapter import DuckDBEngineAdapter

    statements = []
    execute = DuckDBEngineAdapter._execute

    def record(adapter, sql, *args, **kwargs):
        statements.append(sql)
        return execute(adapter, sql, *args, **kwargs)

    mocker.patch.object(DuckDBEngineAdapter, "_execute", record)
    execution_time = _tomorrow()

    def commands(context):
        statements.clear()
        _apply(context)
        status = context.run("prod", execution_time=execution_time)
        passed = context.audit(start="2024-01-01", end="2024-01-02")
        executed = [_normalize_sql(sql) for sql in statements]
        tables = [
            context.engine_adapter.fetchall(f"SELECT v FROM db.{name}")
            for name in ("parent", "child")
        ]
        return (status, passed, tables), executed

    context, observer, _ = _project(tmp_path / "observed", mocker, AUDITED_FILES)
    observed_results, observed_sql = commands(context)
    assert observer.events

    context, observer, getter = _project(tmp_path / "unobserved", mocker, AUDITED_FILES)
    if disabled == "no_observer":
        getter.return_value = None
    with observer_scope(None) if disabled == "disabled_scope" else nullcontext():
        results, sql = commands(context)

    assert results == observed_results
    assert results[0].is_success and results[1]
    assert sql and sql == observed_sql
    assert observer.events == []
    if disabled == "disabled_scope":
        getter.assert_not_called()


def test_explicit_scope_wins_over_the_console_for_run_and_audit(tmp_path, mocker):
    context, console_observer, getter = _project(tmp_path, mocker, AUDITED_FILES)
    _apply(context)
    console_observer.events.clear()
    getter.reset_mock()

    explicit = Observer()
    with observer_scope(explicit):
        assert context.run("prod", execution_time=_tomorrow()).is_success
    assert _events(explicit, "run", "execute")
    explicit.events.clear()
    with observer_scope(explicit):
        assert context.audit(start="2024-01-01", end="2024-01-02")
    assert _events(explicit, "audit", "audit")

    getter.assert_not_called()
    assert console_observer.events == []


def test_run_and_audit_succeed_when_the_observer_getter_raises(tmp_path, mocker):
    context, observer, getter = _project(tmp_path, mocker, AUDITED_FILES)
    _apply(context)
    observer.events.clear()
    getter.reset_mock()
    getter.side_effect = RuntimeError("getter failed")

    assert context.run("prod", execution_time=_tomorrow()).is_success
    assert context.audit(start="2024-01-01", end="2024-01-02")

    assert getter.call_count == 2
    assert observer.events == []


def test_late_facts_stay_on_their_own_snapshot_when_models_overlap(tmp_path, mocker):
    from sqlmesh.core import scheduler

    names = ["first", "second", "third"]
    blocking = {"first": True, "second": False, "third": True}
    files = {
        f"models/{name}.sql": (
            f"MODEL (name db.{name}, kind FULL, "
            f"audits (positive(blocking := {str(blocking[name]).lower()}))); "
            f"SELECT {index} AS v, '{name}' AS marker"
        )
        for index, name in enumerate(names)
    }
    files["audits/positive.sql"] = "AUDIT (name positive); SELECT * FROM @this_model WHERE v < 0"
    # _project always adds these two, so make them independent views of nothing.
    files["models/parent.sql"] = "MODEL (name db.parent, kind VIEW); SELECT 1 AS v"
    files["models/child.sql"] = "MODEL (name db.child, kind VIEW); SELECT 1 AS v"
    context, _, _ = _project(tmp_path, mocker, files, concurrent_tasks=4)
    _apply(context)

    # Distinct values per call, so that a swapped timestamp cannot go unnoticed.
    real_now, ticks = scheduler.now_timestamp, count(1)
    mocker.patch.object(scheduler, "now_timestamp", lambda: real_now() + next(ticks) * DAY_MS)
    add_interval = mocker.spy(context.state_sync, "add_interval")

    # Every model has to reach each boundary before any of them can go past it.
    barriers = {
        boundary: Barrier(len(names), timeout=30)
        for boundary in (("model", "start"), ("physical", "start"), ("audit", "start"))
    }
    finished, broken = [], []

    def observer(phase, facts, error):
        snapshot = facts.get("snapshot")
        if snapshot is None or snapshot.name.split(".")[-1].strip('"') not in names:
            return
        barrier = barriers.get((facts["kind"], phase))
        if barrier:
            try:
                barrier.wait()
            except BrokenBarrierError:
                broken.append(facts["kind"])
        if phase == "finish":
            finished.append((snapshot.name.split(".")[-1].strip('"'), dict(facts), error))

    with observer_scope(observer):
        assert context.run(
            "prod", execution_time=real_now() + 2 * DAY_MS, select_models=["db.*"]
        ).is_success

    assert broken == []
    written = {
        call.args[0].name.split(".")[-1].strip('"'): call.kwargs["last_altered_ts"]
        for call in add_interval.call_args_list
    }
    assert len({written[name] for name in names}) == len(names)
    for index, name in enumerate(names):
        facts = {f["kind"]: f for model, f, error in finished if model == name and not error}
        assert facts["model"]["last_altered_ts"] == written[name]
        assert facts["audit"]["blocking"] is blocking[name]
        assert f"db__{name}__" in facts["audit"]["query"].sql()
        assert f"'{name}' AS" in facts["physical"]["query"].sql()


def test_materialize_query_renders_the_same_sql_at_finish(tmp_path, mocker):
    from sqlmesh.core.snapshot.evaluator import FullRefreshStrategy

    context, _, _ = _project(tmp_path, mocker)
    handed_over, at_finish = [], []
    insert = FullRefreshStrategy.insert

    def record(strategy, table_name, query_or_df, *args, **kwargs):
        handed_over.append(query_or_df.sql("duckdb"))
        insert(strategy, table_name, query_or_df, *args, **kwargs)

    mocker.patch.object(FullRefreshStrategy, "insert", record)

    def observer(phase, facts, error):
        if phase == "finish" and facts["action"] == "materialize" and "query" in facts:
            at_finish.append(facts["query"].sql("duckdb"))

    with observer_scope(observer):
        _apply(context)

    assert len(handed_over) == 2
    assert at_finish == handed_over


def test_materialize_query_is_reported_for_a_view_that_is_not_recreated(tmp_path, mocker):
    from sqlmesh.core.engine_adapter import DuckDBEngineAdapter

    mocker.patch.object(DuckDBEngineAdapter, "HAS_VIEW_BINDING", True)
    context, observer, _ = _project(
        tmp_path, mocker, {"models/child.sql": "MODEL (name db.child, kind VIEW); SELECT 1 AS v"}
    )
    _apply(context)
    create_view = mocker.spy(DuckDBEngineAdapter, "create_view")
    observer.events.clear()

    assert context.run("prod", execution_time=_tomorrow()).is_success

    create_view.assert_not_called()
    [(facts, error)] = _model_events(observer, "physical", "materialize", "child")
    assert error is None
    assert facts["query"].sql() == 'SELECT 1 AS "v"'


def _model_events(observer, kind, name, model):
    return [
        (facts, error)
        for facts, error in _events(observer, kind, name)
        if facts["snapshot"].name == f'"warehouse"."db"."{model}"'
    ]


def test_snapshot_evaluate_and_last_altered_ts(tmp_path, mocker):
    context, observer, _ = _project(tmp_path, mocker)
    add_interval = mocker.spy(context.state_sync, "add_interval")

    _apply(context)

    assert ("model/evaluate", "snapshot/evaluate") in _nesting(observer)
    assert ("snapshot/evaluate", "physical/materialize") in _nesting(observer)
    [(facts, error)] = _model_events(observer, "model", "evaluate", "parent")
    assert error is None
    [written] = [
        call.kwargs["last_altered_ts"]
        for call in add_interval.call_args_list
        if call.args[0].name == '"warehouse"."db"."parent"'
    ]
    assert facts["last_altered_ts"] == written


def test_blocking_audit_failure_is_outside_snapshot_evaluate(tmp_path, mocker):
    context, observer, _ = _project(
        tmp_path,
        mocker,
        {
            "models/parent.sql": (
                "MODEL (name db.parent, kind FULL, audits (positive())); "
                "SELECT CAST(val AS INT) AS v FROM raw.source"
            ),
            "audits/positive.sql": "AUDIT (name positive); SELECT * FROM @this_model WHERE v < 0",
        },
    )
    _apply(context)
    context.engine_adapter.execute("INSERT INTO raw.source VALUES ('-1')")
    add_interval = mocker.spy(context.state_sync, "add_interval")
    observer.events.clear()

    assert context.run("prod", execution_time=_tomorrow()).is_failure

    [(_, evaluation_error)] = _model_events(observer, "snapshot", "evaluate", "parent")
    assert evaluation_error is None
    [(facts, error)] = _model_events(observer, "model", "evaluate", "parent")
    assert "positive" in str(error)
    assert "last_altered_ts" not in facts
    add_interval.assert_not_called()


def test_query_failure_reaches_snapshot_model_and_materialize(tmp_path, mocker):
    context, observer, _ = _project(tmp_path, mocker)
    _apply(context)
    context.engine_adapter.execute("INSERT INTO raw.source VALUES ('not a number')")
    observer.events.clear()

    assert context.run("prod", execution_time=_tomorrow()).is_failure

    [(_, evaluation_error)] = _model_events(observer, "snapshot", "evaluate", "parent")
    [(facts, model_error)] = _model_events(observer, "model", "evaluate", "parent")
    [(materialize, materialize_error)] = _model_events(
        observer, "physical", "materialize", "parent"
    )
    assert evaluation_error is model_error is materialize_error is not None
    assert "last_altered_ts" not in facts
    assert "raw" in materialize["query"].sql()


def test_audit_only_has_no_last_altered_ts(tmp_path, mocker):
    from sqlmesh.core.environment import EnvironmentNamingInfo
    from sqlmesh.core.snapshot import DeployabilityIndex
    from sqlmesh.utils.date import to_timestamp

    context, observer, _ = _project(tmp_path, mocker)
    _apply(context)
    observer.events.clear()
    snapshot = context.get_snapshot("db.parent", raise_if_missing=True)

    context.scheduler(environment="prod").run_merged_intervals(
        merged_intervals={snapshot: [(to_timestamp("2024-01-01"), to_timestamp("2024-01-02"))]},
        deployability_index=DeployabilityIndex.all_deployable(),
        environment_naming_info=EnvironmentNamingInfo(),
        audit_only=True,
    )

    events = _events(observer, "model", "audit_only")
    assert events
    assert all(error is None and "last_altered_ts" not in facts for facts, error in events)


def test_materialize_query_is_only_reported_for_sql_expressions(tmp_path, mocker):
    context, observer, _ = _project(
        tmp_path,
        mocker,
        {
            "models/frame.py": (
                "import pandas as pd\n"
                "from sqlmesh import model\n\n\n"
                "@model('db.frame', kind='FULL', columns={'v': 'int'})\n"
                "def execute(context, **kwargs):\n"
                "    return pd.DataFrame({'v': [1]})\n"
            ),
            "models/seeded.sql": (
                "MODEL (name db.seeded, kind SEED (path '../seeds/seeded.csv'), columns (v INT))"
            ),
            "seeds/seeded.csv": "v\n1\n",
        },
    )

    _apply(context)

    [(parent, _)] = _model_events(observer, "physical", "materialize", "parent")
    assert "raw" in parent["query"].sql()
    for name in ("frame", "seeded"):
        [(facts, error)] = _model_events(observer, "physical", "materialize", name)
        assert error is None
        assert "query" not in facts


def test_materialize_query_is_the_rendered_object_and_sql_is_unchanged(
    duck_conn, mocker, make_snapshot
):
    from sqlglot import parse_one

    from sqlmesh.core.engine_adapter import DuckDBEngineAdapter
    from sqlmesh.core.model import FullKind, SqlModel
    from sqlmesh.core.snapshot import SnapshotChangeCategory, SnapshotEvaluator

    snapshot = make_snapshot(
        SqlModel(name="test.model", kind=FullKind(), query=parse_one("SELECT 1 AS a"))
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    evaluator = SnapshotEvaluator(DuckDBEngineAdapter(lambda: duck_conn))
    # The evaluator works on its own copy of the adapter.
    adapter = evaluator.adapter
    adapter.create_schema("sqlmesh__test")
    evaluator.create([snapshot], {})
    execute = mocker.spy(adapter, "_execute")
    replace_query = mocker.spy(adapter, "replace_query")

    observer = Observer()
    statements = []
    for scope_observer in (None, observer):
        execute.reset_mock()
        replace_query.reset_mock()
        with observer_scope(scope_observer):
            evaluator.evaluate(
                snapshot,
                start="2024-01-01",
                end="2024-01-01",
                execution_time="2024-01-02",
                snapshots={},
                target_table_exists=True,
            )
        statements.append(execute.call_args_list)

    assert statements[0] and statements[0] == statements[1]
    [(facts, _)] = _events(observer, "physical", "materialize")
    assert facts["query"] is replace_query.call_args.args[1]
