"""Physical table change discovery, independent of SQLMesh model snapshots."""

from __future__ import annotations

import abc
import typing as t
from dataclasses import dataclass
from enum import Enum


if t.TYPE_CHECKING:
    from sqlglot import exp


@dataclass(frozen=True)
class DynamicTableSupport:
    """Operations available for the complete set of inputs and the target."""

    reader: t.Optional[TableChangeReader] = None
    pin: t.Optional[t.Callable[[exp.Table, str], exp.Table]] = None
    replace_partitions: t.Optional[t.Callable[[str, exp.Query, str, t.Set[int]], None]] = None
    native_refresh: t.Optional[t.Callable[[str, exp.Query], None]] = None
    unsupported_reason: str = ""

    def error(self, target: str) -> str:
        return (
            f"DYNAMIC_TABLE {target}: {self.unsupported_reason}. "
            "Use Trino with Iceberg tables or set on_unsupported FULL "
            "to rebuild the entire query on every scheduled run."
        )


class ChangeKind(Enum):
    UNCHANGED = "unchanged"
    PARTITIONS = "partitions"
    FULL = "full"


@dataclass(frozen=True)
class ChangeWindow:
    """Opaque versions of one physical table and a single identity partition key.

    The caller must scope the checkpoint to the same table, layout and query.
    A missing previous version means that no checkpoint is available.
    """

    table: str
    partition_column: str
    previous: t.Optional[str]
    current: str


@dataclass(frozen=True)
class TableChanges:
    """A conservative refresh decision bound to the version the evaluator must read."""

    window: ChangeWindow
    kind: ChangeKind
    partitions: t.FrozenSet[t.Union[int, str]] = frozenset()
    reason: str = ""

    def __post_init__(self) -> None:
        if self.kind == ChangeKind.UNCHANGED and self.window.previous != self.window.current:
            raise ValueError("Only identical versions can be unchanged")
        if bool(self.partitions) != (self.kind == ChangeKind.PARTITIONS):
            raise ValueError("A partition refresh requires a nonempty set of partitions")
        if self.kind == ChangeKind.FULL and not self.reason:
            raise ValueError("A full refresh requires a reason")

    @classmethod
    def full(cls, window: ChangeWindow, reason: str) -> TableChanges:
        return cls(window, ChangeKind.FULL, reason=reason)


class TableChangeReader(abc.ABC):
    """Discover changes between immutable versions. I/O errors propagate to the caller."""

    @abc.abstractmethod
    def current_version(self, table: str) -> str:
        """Resolve the version to pin before evaluating the model."""

    def discover(self, window: ChangeWindow) -> TableChanges:
        if window.previous is None:
            return TableChanges.full(window, "No previous version")
        if window.previous == window.current:
            return TableChanges(window, ChangeKind.UNCHANGED)
        return self._discover(window)

    @abc.abstractmethod
    def _discover(self, window: ChangeWindow) -> TableChanges:
        """Return all potentially affected partitions or explicitly require a full refresh."""
