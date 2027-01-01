# Execution observations

Execution observations expose native SQLMesh work to Python integrations through
an optional callback. They do not replace SQL generation, execution, retries,
transactions, or `Console` progress reporting.

## Console observer registration

`Console.get_execution_observer()` returns `None` by default. A `Console`
subclass can return an `Observer` callback from `sqlmesh.core.execution_observation`.
The callback receives a
phase, a read-only mapping of facts, and the original exception or `None`.
For general Python integration details, see the [Python API reference](./python.md).

The following console prints the kind, action, and finish error for each observed
operation. The example uses `examples/sushi` relative to the SQLMesh repository root:

```python
from typing import Any, Literal, Mapping, Optional

from sqlmesh.core.console import TerminalConsole, set_console
from sqlmesh.core.context import Context
from sqlmesh.core.execution_observation import Observer


def observe(
    phase: Literal["start", "finish"],
    facts: Mapping[str, Any],
    error: Optional[BaseException],
) -> None:
    if phase == "finish":
        print(f"{facts['kind']}/{facts['action']}: error={error!r}")


class ObservedConsole(TerminalConsole):
    def get_execution_observer(self) -> Optional[Observer]:
        return observe


set_console(ObservedConsole())
context = Context(paths=["examples/sushi"])
```

A `Context` uses the `Console` that was current when the context was created.
Unless an explicit `observer_scope()` is active, SQLMesh resolves
`get_execution_observer()` once at each of these outer boundaries:

- A plan evaluation.
- Each attempt of `Context.run` (`sqlmesh run`).
- A `Scheduler` run that no plan or run contains, once it starts executing
  intervals. Earlier state reads are not observed, and a run with nothing due
  never resolves it.
- `Context.audit` (`sqlmesh audit`).

Nested calls reuse that observer. If the getter raises an ordinary `Exception`,
SQLMesh disables observation inside that boundary and continues native work.

## Observer scopes

`observer_scope(observer)` from `sqlmesh.core.execution_observation` sets the
observer for the duration of the scope. A nested scope restores the previously
active observer when it exits. `observer_scope(None)` disables observation inside
that scope, including automatic Console registration.

## Callback lifecycle

SQLMesh calls `start` before observed work with `error=None`. When `start`
returns or raises an ordinary `Exception`, SQLMesh continues the work and calls
`finish` from a `finally` block afterward. The `finish` callback receives the
original workload exception object or `None`. Both callbacks run synchronously
on the thread that performs the observed work. Callbacks for work dispatched to
a worker run on that worker's thread.

Every invocation that reaches `finish` passes the same read-only mapping object
to `start` and `finish`. Distinct invocations use distinct mapping objects.
Consumers can pair the phases by mapping identity. SQLMesh may add facts while
the work runs, so values in the mapping at `finish` can differ from its values
at `start`. The mapping's supported lifetime ends when the matching `finish`
callback returns.

Ordinary observer `Exception` failures are suppressed and do not replace the
workload result or error. SQLMesh does not suppress observer-raised
`BaseException` subclasses that are not `Exception` subclasses, such as
`KeyboardInterrupt` and `SystemExit`. If `start` raises a `BaseException` that
is not an `Exception`, the work and `finish` callback do not run. If `finish`
raises a `BaseException` that is not an `Exception`, that failure can replace
the workload error.

If a worker raises a `BaseException`, the error can reach the caller after its
worker pool exits. If a DAG run records a terminal error, SQLMesh stops
scheduling nodes and waits for running workers to exit before it raises that
error. Parallel value operations also wait for their workers to finish before
raising a worker's `BaseException`. Blocking callbacks and process termination
are outside the observer failure guarantee. SQLMesh does not log observer
failures.

Nested workload calls produce nested observations. Callbacks for concurrent
workers can interleave, and SQLMesh provides no global callback order. Observers
must support concurrent calls and return promptly. SQLMesh allocates no
execution IDs, timestamps, durations, or parent IDs. Consumers supply those
values when needed.

While SQLMesh delivers a callback, it suppresses observations triggered by that
callback and ignores calls to `update_execution()`. The guard covers callback
delivery only. Normal model work can still contain observations for physical
operations, audits, and queries.

## Native facts and limits

Every facts mapping contains `kind` and `action`. Other fields depend on the
observed operation and can be absent when work exits early or fails.

| Kind | Action | Native facts |
| --- | --- | --- |
| `plan` | `evaluate` | `plan`; `previous_environment` once read, `None` for a new environment |
| `run` | `execute` | `environment`, `native_run_id`; `completion_status` at finish if the attempt returns one |
| `stage` | Plan-stage class name | `native_plan_id` |
| `schedule` | `execute` | `environment_naming_info`, `audit_only`, `is_restatement`, `execution_time`; `errors`, `skipped_intervals` once the DAG returns |
| `schedule` | `batch` | `merged_intervals` (what is due); `batched_intervals` (what will run) at finish |
| `signal` | `check` | `snapshot`, `signal_name`, `signal_idx`, `check_intervals`; `ready_intervals` at finish if the check returns |
| `model` | `evaluate`, `audit_only` | `snapshot`, `interval`, `batch_index`, `execution_time`, `audit_only`; `last_altered_ts` once the interval is recorded |
| `snapshot` | `evaluate` | `snapshot` |
| `physical` | `create`, `materialize`, `schema_migration` | `snapshot`; `target` when known; `creating` for materialization; `existed` for schema migration when known; `query` for materialization, described below |
| `virtual` | `promote`, `demote` | `snapshot`; `target` when known; `source_table` for promotion when known |
| `audit` | `audit` | `audit_name`, `snapshot`, `definition_index`, `start`, `end`; `blocking` and `query` once known; `audit_result` at finish if produced |
| `query` | `execute` | `engine` dialect string |

`native_run_id` is the run ID that SQLMesh puts in its SQL correlation comments.
`is_restatement` is true for the backfill of a plan that restates models, and is
the value that signals receive. It stays false for auto restatements and for
restatements passed directly to `Scheduler.run`.
`check_intervals` and `ready_intervals` are merged ranges. The signal function
receives individual intervals, so one range can cover several of them.
`last_altered_ts` is the value that SQLMesh records with the interval. It is
absent for `audit_only` and when evaluation or a blocking audit fails.
`definition_index` is the zero-based position of the audit on the snapshot, which
tells apart repeated uses of one audit. `start` and `end` are the values passed to
the audit call and can be `None`. A skipped audit has no `blocking` or `query`.

[`Snapshot`](../concepts/architecture/snapshots.md), `AuditResult`, plan,
environment, interval, error, and SQL expression values are borrowed native
objects. Consumers must
treat these objects and other nested values as read-only and must not retain them
beyond the matching `finish` callback. The mapping's read-only wrapper does not
freeze nested objects. Facts are not a JSON event schema. SQLMesh does not
interpret audit results as consumer statuses or inherit model facts into child
mappings. Consumers that need facts after `finish` copy and normalize those
values during the callback.

SQLMesh calls `finish` for an audit before it runs later audits or completes
write-audit-publish (WAP). A later audit or WAP publication can still fail. An audit
query failure can produce a `finish` callback without an `AuditResult`. The
[audits guide](../concepts/audits.md) describes audit behavior in plans and
runs.

For `physical/materialize`, `target` is the logical destination table from the
snapshot. During WAP, SQLMesh writes to a staging destination, but the `target`
fact remains the logical destination. The `finish` callback runs after the
materialization's transaction and session exit. It does not report the result
of later audits or WAP publication.

An observed operation can do no work, issue multiple statements, or trigger
internal driver retries. The observation does not predict how many statements
the operation will issue or report each retry.

The query observation surrounds the base adapter's existing SQL logging and
`_execute` call. It ends before a surrounding transaction commits and before
later fetch or result consumption. Some adapter operations do not call this
query hook. BigQuery session queries, BigQuery dataframe loads, and ClickHouse
dataframe inserts may not produce query observations. These hooks do not provide
a complete warehouse activity history or guarantee transaction success.

State database reads and writes made inside a plan or run also produce `query`
events when they go through an engine adapter.

SQL logging retains its existing behavior, including VALUES redaction for
non-query expressions. The facts of `query` events contain no SQL text, adapter
objects, or warehouse query IDs. The `error` argument is the original exception,
and some drivers include the failed statement and its literal values in the
message, so treat errors as potentially sensitive before logging or storing them.
The `start` callback runs before SQL logging. Consumers can use that ordering to
associate existing log entries with the invocation.

### Plans, runs, and errors

A plan evaluation reports `plan/evaluate`, which contains building the plan
stages and every `stage` event. `Context.run` reports one `run/execute` for each
attempt. SQLMesh checks for changes to the target environment before each
scheduled node. When a check finds one, that attempt finishes with
`CircuitBreakerError` and any next attempt is a new event with the same
`native_run_id`. A run with nothing due has no `schedule` events.

The `error` argument of a `finish` callback is the exception that left the
observed work. Failed models do not raise out of the scheduler, so a run with
failed models finishes with `error=None` and a failure `completion_status`,
unless later work such as an `after_all` statement raises. The `errors` and
`skipped_intervals` facts of `schedule/execute` report them in both cases.

The usual nesting, outermost first, is:

- `plan/evaluate` or `run/execute`
- `stage`, for a plan
- `schedule/execute`, which contains `schedule/batch` (and its `signal/check`
  events) followed by the `model` events
- `snapshot/evaluate` and `audit`, inside `model/evaluate`
- `physical/materialize`, inside `snapshot/evaluate`

`snapshot/evaluate` covers only the evaluation. It excludes audits, WAP
publication, and recording the interval, so it can succeed while its
`model/evaluate` fails.

### SQL expressions

The facts of `query` events contain no SQL text. `materialize` and `audit` events
carry the model's or audit's SQL expression as a SQLGlot object. It can contain
literal values, so consumers decide whether to store it.

The `materialize` `query` is the SQL expression that SQLMesh hands to the
materialization strategy, not the final statement that the engine receives. The
strategy can skip the write, for example for a view that already exists, so its
presence does not prove that it ran. If a Python model yields several
expressions, only the first one handed to the strategy is reported. It is absent
for DataFrames and seeds. SQLMesh can adjust identifier quoting on the expression
in place, so copy or render what you need inside the callback. The audit `query`
is the rendered audit query without the surrounding `COUNT(*)`.

## Worker context

When an observer is active outside callback delivery, SQLMesh copies the current
Python context for each task in scheduler and snapshot DAG work, snapshot schema creation, and
data-object listing. That context carries Python's [context variables](https://docs.python.org/3/library/contextvars.html).
Each task gets its own context copy, including during serial execution. DAG
successors use the context captured for the run. They do not inherit changes
made by earlier workers. Reusing a DAG executor captures a fresh context for
each run.

Context copies are shallow. Mutable objects stored in `ContextVar` values remain
shared across copies. A parent identity stored in a consumer-owned `ContextVar`
is available to each worker. SQLMesh uses these copies in the scheduler and
snapshot DAG, schema creation, and data-object listing. Arbitrary consumer
threads and other concurrency helpers do not receive these copies.

With no observer registered, these operations do not copy contexts. The concurrency
helpers retain their existing `ContextVar` behavior for serial and worker
execution.
