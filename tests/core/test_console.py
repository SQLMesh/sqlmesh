import io
from concurrent.futures import ThreadPoolExecutor

import pytest
from rich.console import Console as RichConsole
from sqlglot import parse_one

from sqlmesh.core.console import (
    DebuggerTerminalConsole,
    MarkdownConsole,
    TerminalConsole,
    _create_evaluation_model_annotation,
)
from sqlmesh.core.context_diff import ContextDiff
from sqlmesh.core.dialect import parse
from sqlmesh.core.environment import EnvironmentNamingInfo, EnvironmentStatements
from sqlmesh.core.model import SqlModel, load_sql_based_model
from sqlmesh.core.model.kind import IncrementalByTimeRangeKind, TimeColumn
from sqlmesh.core.snapshot import Snapshot, SnapshotChangeCategory
from sqlmesh.core.snapshot.execution_tracker import QueryExecutionStats
from sqlmesh.utils.date import to_timestamp
from sqlmesh.utils.metaprogramming import Executable
from sqlmesh.utils.rich import strip_ansi_codes


@pytest.fixture
def markdown_context_diff(make_snapshot):
    def make_diff(old_query, new_query, dialect="tsql"):
        old, new = [
            make_snapshot(
                load_sql_based_model(parse(f"MODEL (name test.model, dialect {dialect}); {query}"))
            )
            for query in (old_query, new_query)
        ]
        new.categorize_as(SnapshotChangeCategory.NON_BREAKING)
        return ContextDiff(
            environment="prod",
            is_new_environment=False,
            is_unfinalized_environment=False,
            normalize_environment_name=True,
            create_from="prod",
            create_from_env_exists=True,
            added=set(),
            removed_snapshots={},
            modified_snapshots={new.name: (new, old)},
            snapshots={new.snapshot_id: new},
            new_snapshots={new.snapshot_id: new},
            previous_plan_id=None,
            previously_promoted_snapshot_ids=set(),
            previous_finalized_snapshots=None,
            previous_gateway_managed_virtual_layer=False,
            gateway_managed_virtual_layer=False,
            environment_statements=[],
        )

    return make_diff


@pytest.mark.parametrize(
    "dialect,old_column,new_column,table",
    [
        ("tsql", "[old_col]", "[new_col]", "[schema].[table]"),
        ("tsql", "[old column]", "[new]]column]", "[my schema].[my]]table]"),
        ("duckdb", "old_col", "new_col", "schema_name.table_name"),
    ],
)
def test_markdown_console_model_diff_identifiers(
    markdown_context_diff, dialect, old_column, new_column, table
):
    context_diff = markdown_context_diff(
        f"SELECT {old_column} FROM {table}",
        f"SELECT {new_column} FROM {table}",
        dialect,
    )
    snapshot = next(iter(context_diff.snapshots.values()))
    diff = context_diff.text_diff(snapshot.name)
    assert old_column in diff and new_column in diff and table in diff

    console = MarkdownConsole()
    console.show_model_difference_summary(
        context_diff, EnvironmentNamingInfo(), None, no_diff=False
    )

    output = console.consume_captured_output()
    assert (
        "  ```diff\n" + "\n".join(f"  {line}" for line in diff.split("\n")) + "\n  ```\n" in output
    )
    assert "**Directly Modified:**" in output
    assert "(Non-breaking)" in output
    assert console.consume_captured_output() == ""


@pytest.mark.parametrize("categorized", [False, True])
@pytest.mark.parametrize("backticks", ["", "```", "`````"])
def test_markdown_console_literal_model_diffs(
    markdown_context_diff, mocker, capsys, categorized, backticks
):
    literal = f"[bold] [/invalid] :smile: \\path\t{'long text ' * 20}\n{backticks}\nend"
    context_diff = markdown_context_diff("SELECT 1 AS [old]", f"SELECT '{literal}' AS [new]")
    snapshot = next(iter(context_diff.snapshots.values()))
    diff = context_diff.text_diff(snapshot.name)
    assert all(line in diff for line in literal.split("\n"))
    console = MarkdownConsole(width=30)
    console.log_success("before diff")
    if categorized:
        plan = mocker.Mock(
            context_diff=context_diff,
            categorized=[snapshot],
            indirectly_modified={},
            environment_naming_info=EnvironmentNamingInfo(),
        )
        console._show_categorized_snapshots(plan, None)
    else:
        console.show_model_difference_summary(
            context_diff, EnvironmentNamingInfo(), None, no_diff=False
        )
    console.log_success("after diff")

    output = console.consume_captured_output()
    fence = "`" * max(3, len(backticks) + 1)
    indent = "" if categorized else "  "
    block = (
        f"{indent}{fence}diff\n"
        + "\n".join(f"{indent}{line}" for line in diff.split("\n"))
        + f"\n{indent}{fence}\n"
    )
    assert block in output
    assert output.count(block) == 1
    assert output.index("before diff") < output.index(block) < output.index("after diff")
    assert console.consume_captured_output() == ""
    visible = capsys.readouterr().out
    assert visible.count(f"{fence}diff") == 1
    assert "[bold] [/invalid] :smile:" in visible
    if categorized:
        assert "Directly Modified:" in output
        assert "[bold]" not in output.split(block, 1)[1]


@pytest.mark.parametrize("no_diff,empty_diff", [(True, False), (False, True)])
def test_markdown_console_omitted_model_diffs(markdown_context_diff, mocker, no_diff, empty_diff):
    context_diff = markdown_context_diff("SELECT 1 AS [old]", "SELECT 2 AS [new]")
    text_diff = mocker.patch.object(ContextDiff, "text_diff", return_value="")
    console = MarkdownConsole()
    console.show_model_difference_summary(
        context_diff, EnvironmentNamingInfo(), None, no_diff=no_diff
    )
    output = console.consume_captured_output()
    assert "```" not in output
    assert "**Directly Modified:**" in output
    if empty_diff:
        text_diff.assert_called_once()
    else:
        text_diff.assert_not_called()


@pytest.mark.parametrize("no_diff", [False, True])
def test_markdown_console_environment_sql_diffs(markdown_context_diff, no_diff):
    context_diff = markdown_context_diff("SELECT 1", "SELECT 2")
    context_diff.previous_environment_statements = [
        EnvironmentStatements(
            before_all=["SELECT [old] FROM [schema].[table]"],
            after_all=["SELECT [old]"],
            python_env={"version": Executable.value(1)},
        )
    ]
    context_diff.environment_statements = [
        EnvironmentStatements(
            before_all=["SELECT [new], ':smile: [/invalid]\\path\t' FROM [schema].[table]"],
            after_all=[f"SELECT '```\n{'long text ' * 20}\n```' AS [new]"],
            python_env={"version": Executable.value(2)},
        )
    ]
    console = MarkdownConsole(width=35)
    console.show_environment_difference_summary(context_diff, no_diff=no_diff)
    output = console.consume_captured_output()
    assert "**Summary of differences from" in output and "`prod`:**" in output
    if no_diff:
        assert "Environment statements:" not in output
        assert "```" not in output
        return

    assert "Environment statements:" in output
    for language, diff in context_diff.environment_statements_diff(include_python_env=True):
        if language == "sql":
            fence = "````" if "```" in diff else "```"
            assert f"{fence}diff\n{diff}\n{fence}\n" in output
        else:
            assert diff in output
    assert output.index("before_all:") < output.index("after_all:") < output.index("dependencies:")


@pytest.mark.parametrize("indirect_only", [False, True])
def test_markdown_console_model_change_categories(
    markdown_context_diff, make_snapshot, indirect_only
):
    context_diff = markdown_context_diff("SELECT 1 AS [old]", "SELECT 2 AS [new]")
    current, previous = next(iter(context_diff.modified_snapshots.values()))
    child_model = load_sql_based_model(
        parse("MODEL (name test.child, dialect tsql); SELECT * FROM test.model")
    )
    old_child, new_child = [
        make_snapshot(child_model, nodes={parent.name: parent.model})
        for parent in (previous, current)
    ]
    new_child.categorize_as(SnapshotChangeCategory.INDIRECT_NON_BREAKING)
    old_metadata, new_metadata = [
        make_snapshot(
            load_sql_based_model(
                parse(f"MODEL (name test.metadata, owner {owner}); SELECT 1 AS value")
            )
        )
        for owner in ("old_owner", "new_owner")
    ]
    context_diff.modified_snapshots.update(
        {
            new_child.name: (new_child, old_child),
            new_metadata.name: (new_metadata, old_metadata),
        }
    )
    context_diff.snapshots.update(
        {new_child.snapshot_id: new_child, new_metadata.snapshot_id: new_metadata}
    )
    assert context_diff.indirectly_modified(new_child.name)
    assert context_diff.metadata_updated(new_metadata.name)
    if indirect_only:
        del context_diff.modified_snapshots[current.name]

    console = MarkdownConsole()
    console.show_model_difference_summary(
        context_diff, EnvironmentNamingInfo(), None, no_diff=False
    )
    output = console.consume_captured_output()
    assert "**Indirectly Modified:**\n- `test.child` (Indirect Non-breaking)" in output
    assert "**Metadata Updated:**\n- `test.metadata`" in output
    if indirect_only:
        assert "**Directly Modified:**" not in output
        assert "```" not in output
    else:
        assert "  Indirectly Modified Children:\n    - `test.child`" in output
        assert output.index("  ```diff") < output.index("  Indirectly Modified Children:")


def test_markdown_console_warning_block():
    console = MarkdownConsole(
        alert_block_max_content_length=100, alert_block_collapsible_threshold=45
    )
    assert console.consume_captured_warnings() == ""

    # single warning, within threshold
    console.log_warning("First warning")
    assert console.consume_captured_warnings() == "> [!WARNING]\n>\n> First warning\n\n"

    # multiple warnings, within threshold (list syntax)
    console.log_warning("First warning")
    console.log_warning("Second warning")
    assert (
        console.consume_captured_warnings()
        == "> [!WARNING]\n>\n> - First warning\n>\n> - Second warning\n\n"
    )

    # single warning, within max threshold but over collapsible section threshold
    warning = "The snowflake engine is not recommended for storing SQLMesh state in production deployments"
    assert len(warning) > console.alert_block_collapsible_threshold
    assert len(warning) < console.alert_block_max_content_length
    console.log_warning(warning)
    assert (
        console.consume_captured_warnings()
        == "> [!WARNING]\n> <details>\n>\n> The snowflake engine is not recommended for storing SQLMesh state in production deployments\n> </details>\n"
    )

    # single warning, over max threshold
    warning = "The snowflake engine is not recommended for storing SQLMesh state in production deployments. Please see <web link> for a list of recommended engines and more information."
    assert len(warning) > console.alert_block_collapsible_threshold
    assert len(warning) > console.alert_block_max_content_length
    console.log_warning(warning)
    assert (
        console.consume_captured_warnings()
        == "> [!WARNING]\n> <details>\n>\n> The snowflake engine is not re...\n>\n> Truncated. Please check the console for full information.\n> </details>\n"
    )

    # multiple warnings, within max threshold but over collapsible section threshold
    warning_1 = "This is the first warning"
    warning_2 = "This is the second warning"
    assert (len(warning_1) + len(warning_2)) > console.alert_block_collapsible_threshold
    assert (len(warning_1) + len(warning_2)) < console.alert_block_max_content_length
    console.log_warning(warning_1)
    console.log_warning(warning_2)
    assert (
        console.consume_captured_warnings()
        == "> [!WARNING]\n> <details>\n>\n> - This is the first warning\n>\n> - This is the second warning\n> </details>\n"
    )

    # multiple warnings, over max threshold
    warning_1 = "This is the first warning and its really really long"
    warning_2 = "This is the second warning and its also really really long"
    assert (len(warning_1) + len(warning_2)) > console.alert_block_collapsible_threshold
    assert (len(warning_1) + len(warning_2)) > console.alert_block_max_content_length
    console.log_warning(warning_1)
    console.log_warning(warning_2)
    assert (
        console.consume_captured_warnings()
        == "> [!WARNING]\n> <details>\n>\n> - This is the first warning an...\n>\n> Truncated. Please check the console for full information.\n> </details>\n"
    )

    assert console.consume_captured_warnings() == ""


def test_markdown_console_error_block():
    console = MarkdownConsole(
        alert_block_max_content_length=100, alert_block_collapsible_threshold=40
    )
    assert console.consume_captured_errors() == ""

    # single error, within threshold
    console.log_error("First error")
    assert console.consume_captured_errors() == "> [!CAUTION]\n>\n> First error\n\n"

    # multiple errors, within threshold (list syntax)
    console.log_error("First error")
    console.log_error("Second error")
    assert (
        console.consume_captured_errors()
        == "> [!CAUTION]\n>\n> - First error\n>\n> - Second error\n\n"
    )

    # single error, within max threshold but over collapsible section threshold
    error = "The snowflake engine is not recommended for storing SQLMesh state in production deployments"
    assert len(error) > console.alert_block_collapsible_threshold
    assert len(error) < console.alert_block_max_content_length
    console.log_error(error)
    assert (
        console.consume_captured_errors()
        == "> [!CAUTION]\n> <details>\n>\n> The snowflake engine is not recommended for storing SQLMesh state in production deployments\n> </details>\n"
    )

    # single error, over max threshold
    error = "The snowflake engine is not recommended for storing SQLMesh state in production deployments. Please see <web link> for a list of recommended engines and more information."
    assert len(error) > console.alert_block_collapsible_threshold
    assert len(error) > console.alert_block_max_content_length
    console.log_error(error)
    assert (
        console.consume_captured_errors()
        == "> [!CAUTION]\n> <details>\n>\n> The snowflake engine is not re...\n>\n> Truncated. Please check the console for full information.\n> </details>\n"
    )

    # multiple errors, within max threshold but over collapsible section threshold
    error_1 = "This is the first error"
    error_2 = "This is the second error"
    assert (len(error_1) + len(error_2)) > console.alert_block_collapsible_threshold
    assert (len(error_1) + len(error_2)) < console.alert_block_max_content_length
    console.log_error(error_1)
    console.log_error(error_2)
    assert (
        console.consume_captured_errors()
        == "> [!CAUTION]\n> <details>\n>\n> - This is the first error\n>\n> - This is the second error\n> </details>\n"
    )

    # multiple errors, over max threshold
    error_1 = "This is the first error and its really really long"
    error_2 = "This is the second error and its also really really long"
    assert (len(error_1) + len(error_2)) > console.alert_block_collapsible_threshold
    assert (len(error_1) + len(error_2)) > console.alert_block_max_content_length
    console.log_error(error_1)
    console.log_error(error_2)
    assert (
        console.consume_captured_errors()
        == "> [!CAUTION]\n> <details>\n>\n> - This is the first error and ...\n>\n> Truncated. Please check the console for full information.\n> </details>\n"
    )

    assert console.consume_captured_errors() == ""


def _make_evaluation_console(
    width: int = 200, force_terminal: bool = True, force_jupyter: bool = False
) -> tuple:
    """Return (buf, TerminalConsole) backed by a no-color in-memory console.

    Rich does not write to buf in Jupyter mode, so a Jupyter console records its output instead.
    """
    buf = io.StringIO()
    # Rich otherwise ignores width for TERM=dumb when height is unspecified.
    rich = RichConsole(
        file=buf,
        force_terminal=force_terminal,
        force_jupyter=force_jupyter,
        record=force_jupyter,
        no_color=True,
        width=width,
        height=25,
    )
    return buf, TerminalConsole(console=rich)


def _readable_lines(buf: io.StringIO) -> list:
    """Strip ANSI codes and return non-blank lines from buf."""
    return [line for line in strip_ansi_codes(buf.getvalue()).splitlines() if line.strip()]


@pytest.mark.parametrize(
    "force_terminal, force_jupyter",
    [
        pytest.param(True, False, id="terminal"),
        pytest.param(False, True, id="jupyter"),
        pytest.param(False, False, id="captured"),
    ],
)
def test_snapshot_evaluation_running_row(
    make_snapshot, monkeypatch, force_terminal: bool, force_jupyter: bool
):
    """Terminals and Jupyter show live progress, while captured logs get a running row."""
    monkeypatch.setenv("TERM", "xterm")
    if force_jupyter:
        # Outside a kernel, IPython's display() falls back to print(), which recurses into
        # Live's stdout proxy. The recorded output is still captured before display() runs.
        monkeypatch.setattr("rich.jupyter.display", lambda segments, text: None)
    model = SqlModel(
        name="silver.model4",
        kind=IncrementalByTimeRangeKind(time_column=TimeColumn(column="ts")),
        cron="@hourly",
        query=parse_one("SELECT ts FROM tbl"),
    )
    snapshot = make_snapshot(model)
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    # Hourly interval: exclusive end 15:00:00 => inclusive end 14:59:59
    interval = (to_timestamp("2026-07-17 13:45:00"), to_timestamp("2026-07-17 15:00:00"))
    env_info = EnvironmentNamingInfo()
    batched_intervals = {snapshot: [interval]}

    buf, tc = _make_evaluation_console(force_terminal=force_terminal, force_jupyter=force_jupyter)
    has_live_progress = force_terminal or force_jupyter

    def output_lines() -> list:
        text = tc.console.export_text(clear=False) if force_jupyter else buf.getvalue()
        return [line for line in strip_ansi_codes(text).splitlines() if line.strip()]

    tc.start_evaluation_progress(batched_intervals, env_info, default_catalog=None)

    tc.start_snapshot_evaluation_progress(snapshot)
    tc.start_snapshot_evaluation_batch(snapshot, interval, 0)

    assert tc.evaluation_progress_live is not None
    tc.evaluation_progress_live.refresh()
    active_lines = output_lines()

    # Completion row with fixed 1234 ms => "1.23s"
    tc.update_snapshot_evaluation_progress(snapshot, interval, 0, 1234, 0, 0)
    tc.stop_evaluation_progress(success=False)

    lines = output_lines()

    running_lines = [ln for ln in lines if ln.rstrip().endswith("Running")]
    assert len(running_lines) == (0 if has_live_progress else 1)
    if force_terminal:
        assert any("silver.model4" in line for line in active_lines)

    duration_lines = [ln for ln in lines if "1.23s" in ln]
    assert len(duration_lines) == 1, f"Expected exactly one duration line, got: {duration_lines!r}"

    # Each batch row carries the batch indicator, model name, and inclusive interval end.
    for row in running_lines + duration_lines:
        assert "[1/1]" in row, f"Batch indicator missing: {row!r}"
        assert "silver.model4" in row, f"Model name missing: {row!r}"
        assert "13:45:00-14:59:59" in row, f"Inclusive end missing: {row!r}"

    if running_lines:
        running_line = running_lines[0]
        duration_line = duration_lines[0]
        assert lines.index(running_line) < lines.index(duration_line)
        assert running_line.index("Running") == duration_line.index("1.23s")


def test_snapshot_evaluation_long_name_wrapping(make_snapshot):
    model_name = f"silver.{'a' * 80}"
    snapshot = make_snapshot(
        SqlModel(
            name=model_name,
            kind=IncrementalByTimeRangeKind(time_column=TimeColumn(column="ts")),
            cron="@hourly",
            query=parse_one("SELECT ts FROM tbl"),
        )
    )
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    interval = (to_timestamp("2026-07-17 13:00:00"), to_timestamp("2026-07-17 14:00:00"))
    buf, console = _make_evaluation_console(width=80, force_terminal=False)
    console.start_evaluation_progress(
        {snapshot: [interval]}, EnvironmentNamingInfo(), default_catalog=None
    )
    console.start_snapshot_evaluation_progress(snapshot)
    console.start_snapshot_evaluation_batch(snapshot, interval, 0)

    running_lines = _readable_lines(buf)
    assert len(running_lines) == 1
    assert model_name in running_lines[0]
    assert "13:00:00-13:59:59" in running_lines[0]
    assert running_lines[0].rstrip().endswith("Running")

    completion_offset = buf.tell()
    console.update_snapshot_evaluation_progress(snapshot, interval, 0, 1234, 0, 0)
    completion_lines = buf.getvalue()[completion_offset:].splitlines()
    console.stop_evaluation_progress(success=False)

    assert len(completion_lines) > 1
    assert all(len(line) <= 80 for line in completion_lines)
    assert model_name in "".join(line.rstrip() for line in completion_lines)
    assert "1.23s" in "".join(completion_lines)


def test_snapshot_evaluation_zero_duration(make_snapshot):
    """A zero-millisecond batch must print '0.00s', not be silently skipped."""
    model = SqlModel(
        name="gold.zeromodel",
        kind=IncrementalByTimeRangeKind(time_column=TimeColumn(column="ts")),
        cron="@hourly",
        query=parse_one("SELECT ts FROM tbl"),
    )
    snapshot = make_snapshot(model)
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    interval = (to_timestamp("2026-07-17 00:00:00"), to_timestamp("2026-07-17 01:00:00"))
    env_info = EnvironmentNamingInfo()
    batched_intervals = {snapshot: [interval]}

    buf, tc = _make_evaluation_console()
    tc.start_evaluation_progress(batched_intervals, env_info, default_catalog=None)
    tc.start_snapshot_evaluation_progress(snapshot)
    tc.start_snapshot_evaluation_batch(snapshot, interval, 0)
    tc.update_snapshot_evaluation_progress(snapshot, interval, 0, 0, 0, 0)
    tc.stop_evaluation_progress(success=False)

    lines = _readable_lines(buf)
    zero_dur_lines = [ln for ln in lines if "0.00s" in ln]
    assert len(zero_dur_lines) == 1, f"Expected one '0.00s' line, got: {zero_dur_lines!r}"


@pytest.mark.parametrize("force_terminal", [True, False])
def test_snapshot_evaluation_failed_row(make_snapshot, force_terminal: bool):
    """A failed batch prints a durable failure row in both modes."""
    model = SqlModel(
        name="silver.failed_model",
        kind=IncrementalByTimeRangeKind(time_column=TimeColumn(column="ts")),
        cron="@hourly",
        query=parse_one("SELECT ts FROM tbl"),
    )
    snapshot = make_snapshot(model)
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)

    interval = (to_timestamp("2026-07-17 13:00:00"), to_timestamp("2026-07-17 14:00:00"))
    buf, tc = _make_evaluation_console(width=80, force_terminal=force_terminal)
    tc.start_evaluation_progress(
        {snapshot: [interval]}, EnvironmentNamingInfo(), default_catalog=None
    )
    tc.start_snapshot_evaluation_progress(snapshot)
    tc.start_snapshot_evaluation_batch(snapshot, interval, 0)

    # A missing duration indicates that evaluation raised before it completed.
    tc.update_snapshot_evaluation_progress(snapshot, interval, 0, None, 0, 0)
    tc.stop_evaluation_progress(success=False)

    failed_lines = [line for line in _readable_lines(buf) if line.rstrip().endswith("Failed")]
    assert len(failed_lines) == 1
    assert "[1/1]" in failed_lines[0]
    assert "silver.failed_model" in failed_lines[0]
    assert "13:00:00-13:59:59" in failed_lines[0]


def test_snapshot_evaluation_audit_only_multiple_batches(make_snapshot):
    """Audit-only progress retains its model task until every interval completes."""
    model = SqlModel(
        name="silver.audited_model",
        kind=IncrementalByTimeRangeKind(time_column=TimeColumn(column="ts")),
        cron="@hourly",
        query=parse_one("SELECT ts FROM tbl"),
    )
    snapshot = make_snapshot(model)
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    intervals = [
        (to_timestamp("2026-07-17 13:00:00"), to_timestamp("2026-07-17 14:00:00")),
        (to_timestamp("2026-07-17 14:00:00"), to_timestamp("2026-07-17 15:00:00")),
    ]
    _, console = _make_evaluation_console(force_terminal=False)
    console.start_evaluation_progress(
        {snapshot: intervals},
        EnvironmentNamingInfo(),
        default_catalog=None,
        audit_only=True,
    )

    for batch_idx, interval in enumerate(intervals):
        console.start_snapshot_evaluation_progress(snapshot, audit_only=True)
        console.update_snapshot_evaluation_progress(
            snapshot,
            interval,
            batch_idx,
            duration_ms=100,
            num_audits_passed=1,
            num_audits_failed=0,
            audit_only=True,
        )

    assert console.evaluation_model_progress is not None
    model_task_id = console.evaluation_model_tasks[snapshot.name]
    assert model_task_id not in console.evaluation_model_progress._tasks
    console.stop_evaluation_progress(success=False)


def test_snapshot_evaluation_concurrent_running_rows(make_snapshot):
    """Concurrent models each emit one complete running row."""
    snapshots = []
    for model_name in ("silver.concurrent_a", "silver.concurrent_b"):
        model = SqlModel(
            name=model_name,
            kind=IncrementalByTimeRangeKind(time_column=TimeColumn(column="ts")),
            cron="@hourly",
            query=parse_one("SELECT ts FROM tbl"),
        )
        snapshot = make_snapshot(model)
        snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
        snapshots.append(snapshot)

    interval = (to_timestamp("2026-07-17 13:00:00"), to_timestamp("2026-07-17 14:00:00"))
    buf, tc = _make_evaluation_console(force_terminal=False)
    tc.start_evaluation_progress(
        {snapshot: [interval] for snapshot in snapshots},
        EnvironmentNamingInfo(),
        default_catalog=None,
    )

    def start_batch(snapshot: Snapshot) -> None:
        tc.start_snapshot_evaluation_progress(snapshot)
        tc.start_snapshot_evaluation_batch(snapshot, interval, 0)

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(start_batch, snapshots))

    tc.stop_evaluation_progress(success=False)
    running_lines = [line for line in _readable_lines(buf) if line.rstrip().endswith("Running")]

    assert len(running_lines) == 2
    for model_name in ("silver.concurrent_a", "silver.concurrent_b"):
        assert sum(model_name in line for line in running_lines) == 1


def test_debugger_console_evaluation_batch_start_is_safe(make_snapshot):
    """The debugger console does not depend on TerminalConsole progress-bar state."""
    model = SqlModel(
        name="silver.debugger_model",
        kind=IncrementalByTimeRangeKind(time_column=TimeColumn(column="ts")),
        cron="@hourly",
        query=parse_one("SELECT ts FROM tbl"),
    )
    snapshot = make_snapshot(model)
    snapshot.categorize_as(SnapshotChangeCategory.BREAKING)
    interval = (to_timestamp("2026-07-17 13:00:00"), to_timestamp("2026-07-17 14:00:00"))
    buf = io.StringIO()
    console = DebuggerTerminalConsole(
        RichConsole(file=buf, force_terminal=False, no_color=True, width=200)
    )

    console.start_snapshot_evaluation_progress(snapshot)
    console.start_snapshot_evaluation_batch(snapshot, interval, 0)

    assert "Evaluating" in buf.getvalue()
    assert "debugger_model" in buf.getvalue()


@pytest.mark.parametrize(
    ("rows_processed", "expected"),
    [
        (1, "full refresh (1 row)"),
        (100, "full refresh (100 rows)"),
        (1000, "full refresh (1 k rows)"),
        (1050, "full refresh (1.05 k rows)"),
        (10000, "full refresh (10 k rows)"),
        (1010000, "full refresh (1.01 M rows)"),
    ],
)
def test_create_evaluation_model_annotation_rows_processed(make_snapshot, rows_processed, expected):
    model = load_sql_based_model(parse("MODEL (name test.model, kind FULL); SELECT 1"))
    snapshot = make_snapshot(model)
    stats = QueryExecutionStats(
        snapshot_id_batch=(snapshot.snapshot_id, 0),
        total_rows_processed=rows_processed,
    )
    assert _create_evaluation_model_annotation(snapshot, None, stats) == expected
