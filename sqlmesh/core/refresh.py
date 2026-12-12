"""Plan and report dynamic table refreshes without issuing warehouse queries."""

from __future__ import annotations

import json
import logging
import typing as t
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from uuid import uuid4

from sqlglot import exp

from sqlmesh.core.table_changes import ChangeKind, ChangeWindow, DynamicTableSupport, TableChanges
from sqlmesh.utils.errors import SQLMeshError

logger = logging.getLogger(__name__)


class RefreshAction(str, Enum):
    SKIPPED = "SKIPPED"
    INCREMENTAL = "INCREMENTAL"
    FULL = "FULL"
    NATIVE = "NATIVE"


@dataclass(frozen=True)
class RefreshPlan:
    action: RefreshAction
    reason: str
    windows: t.Tuple[ChangeWindow, ...] = ()
    partitions: t.FrozenSet[int] = frozenset()


@dataclass(frozen=True)
class RefreshPlanner:
    """Select discovery granularity first, then decide from the resulting evidence."""

    column: str
    full_reason: str
    fixed_plan: t.Optional[RefreshPlan] = None

    @classmethod
    def for_query(
        cls,
        query: exp.Query,
        partitioned_by: t.List[exp.Expr],
        mode: str,
        support: DynamicTableSupport,
        target: str,
        on_unsupported: str,
    ) -> RefreshPlanner:
        if support.unsupported_reason:
            if on_unsupported != "FULL":
                raise SQLMeshError(support.error(target))
            return cls("", "", RefreshPlan(RefreshAction.FULL, support.unsupported_reason))
        if support.native_refresh:
            return cls("", "", RefreshPlan(RefreshAction.NATIVE, "Adapter manages refresh"))
        if mode == "FULL":
            return cls("", "Model requests FULL on change")
        if not support.replace_partitions:
            return cls("", "Adapter cannot replace individual partitions")
        if query.find(exp.Join):
            return cls("", "Join may affect other partitions")
        if query.find(exp.Window):
            return cls("", "Window may span multiple partitions")
        if not partitioned_by:
            return cls("", "No output partition key declared")
        column = _dynamic_partition_key(query, partitioned_by)
        return cls(column, "" if column else "Query does not preserve a single partition key")

    def plan(self, changes: t.Mapping[str, TableChanges]) -> RefreshPlan:
        if self.fixed_plan:
            return self.fixed_plan
        if not changes:
            raise SQLMeshError("Snapshot refresh requires source evidence")
        windows = tuple(change.window for change in changes.values())
        if all(change.kind == ChangeKind.UNCHANGED for change in changes.values()):
            return RefreshPlan(RefreshAction.SKIPPED, "Inputs and target match checkpoint", windows)
        for change in changes.values():
            if change.kind == ChangeKind.FULL:
                return RefreshPlan(RefreshAction.FULL, change.reason, windows)
        if self.full_reason:
            return RefreshPlan(RefreshAction.FULL, self.full_reason, windows)
        if len(changes) == 1:
            change = next(iter(changes.values()))
            if (
                self.column
                and self.column == change.window.partition_column
                and change.kind == ChangeKind.PARTITIONS
                and all(type(key) is int for key in change.partitions)
            ):
                return RefreshPlan(
                    RefreshAction.INCREMENTAL,
                    "Query preserves the changed identity partitions",
                    windows,
                    frozenset(int(key) for key in change.partitions),
                )
        return RefreshPlan(RefreshAction.FULL, "Cannot isolate affected partitions", windows)


@dataclass
class RefreshReport:
    model: str
    target: str
    environment: t.Optional[str]
    mode: str
    notify: t.Optional[t.Callable[[str], None]] = None
    run_id: str = field(default_factory=lambda: uuid4().hex)
    plan: t.Optional[RefreshPlan] = None
    write_completed: bool = False
    checkpoint: str = "NOT_APPLICABLE"

    def emit(self, outcome: str, error: t.Optional[BaseException] = None) -> None:
        plan = self.plan
        event = dict(
            run_id=self.run_id,
            model=self.model,
            target=self.target,
            environment=self.environment,
            mode=self.mode,
            decision=plan.action.value if plan else None,
            reason=plan.reason if plan else "Planning failed",
            sources=[
                dict(table=w.table, previous=w.previous, current=w.current) for w in plan.windows
            ]
            if plan
            else [],
            partition_count=len(plan.partitions) if plan and plan.partitions else None,
            outcome=outcome,
            write_completed=self.write_completed,
            checkpoint=self.checkpoint,
            error_type=type(error).__name__ if error else None,
        )
        logger.log(
            logging.WARNING if error else logging.INFO,
            "DYNAMIC_TABLE %s",
            json.dumps(event, sort_keys=True),
            extra={"dynamic_refresh": event},
        )

        if self.notify and plan and outcome != "PLANNED":
            count = f" ({len(plan.partitions)} partitions)" if plan.partitions else ""
            try:
                self.notify(
                    f"{self.model} · {self.mode} · {plan.action.value}{count} · {plan.reason} "
                    f"· {outcome} · checkpoint {self.checkpoint}"
                )
            except Exception:
                # A display failure must not mask an audit error or retry a committed write.
                logger.exception("Could not display refresh outcome for %s", self.model)

    @contextmanager
    def track(self) -> t.Iterator[None]:
        """Exit after the scheduler's checkpoint context, including on audit failure."""
        try:
            yield
        except BaseException as ex:
            if self.checkpoint == "PENDING":
                self.checkpoint = "NOT_CONFIRMED"
            self.emit("FAILED", ex)
            raise
        else:
            self.emit("SUCCEEDED")


def _dynamic_partition_key(query: exp.Query, partitioned_by: t.List[exp.Expr]) -> str:
    """Only push filters into a single scan preserving a bare partition key."""
    if len(partitioned_by) != 1 or not isinstance(partitioned_by[0], exp.Column):
        return ""
    key = partitioned_by[0].name
    if not isinstance(query, exp.Select) or any(
        value and arg not in {"expressions", "from_", "where", "group", "having", "distinct"}
        for arg, value in query.args.items()
    ):
        return ""
    source = query.args.get("from_")
    if not source or not isinstance(source.this, exp.Table) or source.this.alias_column_names:
        return ""
    if (
        query.find(exp.Window, exp.Subquery, exp.TableSample, exp.Unnest)
        or len(list(query.find_all(exp.Select))) != 1
    ):
        return ""
    if query.args.get("distinct") and query.args["distinct"].args.get("on"):
        return ""
    group = query.args.get("group")
    if group and (
        any(v for k, v in group.args.items() if k != "expressions")
        or not any(isinstance(expr, exp.Column) and expr.name == key for expr in group.expressions)
    ):
        return ""
    if not group and query.find(exp.AggFunc):
        return ""
    names = [expr.output_name for expr in query.selects]
    if not all(names) or "*" in names or len(set(names)) != len(names):
        return ""
    return (
        key
        if any(
            expr.output_name == key
            and isinstance(expr.unalias(), exp.Column)
            and expr.unalias().name == key
            for expr in query.selects
        )
        else ""
    )
