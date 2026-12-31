# SPDX-License-Identifier: Apache-2.0

"""Plan and report dynamic table refreshes without issuing warehouse queries."""

from __future__ import annotations

import json
import logging
import typing as t
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from uuid import uuid4


from sqlmesh.core.table_changes import ChangeKind, ChangeWindow, TableChanges
from sqlmesh.utils.errors import SQLMeshError

logger = logging.getLogger(__name__)


class RefreshAction(str, Enum):
    SKIPPED = "SKIPPED"
    FULL = "FULL"


@dataclass(frozen=True)
class RefreshPlan:
    action: RefreshAction
    reason: str
    windows: t.Tuple[ChangeWindow, ...] = ()

    @classmethod
    def from_changes(cls, changes: t.Mapping[str, TableChanges]) -> RefreshPlan:
        if not changes:
            raise SQLMeshError("Snapshot refresh requires source evidence")
        windows = tuple(change.window for change in changes.values())
        for change in changes.values():
            if change.kind == ChangeKind.FULL:
                return cls(RefreshAction.FULL, change.reason, windows)
        return cls(RefreshAction.SKIPPED, "Inputs and target match checkpoint", windows)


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
            sources=(
                [dict(table=w.table, previous=w.previous, current=w.current) for w in plan.windows]
                if plan
                else []
            ),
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
            try:
                self.notify(
                    f"{self.model} · {self.mode} · {plan.action.value} · {plan.reason} "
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
