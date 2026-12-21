# SPDX-License-Identifier: Apache-2.0

"""Checkpoint a successful refresh independently of the source table format."""

from __future__ import annotations

import typing as t
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from sqlmesh.core.table_changes import ChangeKind, ChangeWindow, TableChangeReader, TableChanges
from sqlmesh.utils.errors import SQLMeshError

if t.TYPE_CHECKING:
    from sqlmesh.core.refresh import RefreshReport
    from sqlmesh.core.state_sync.base import StateSync


@dataclass(frozen=True)
class RefreshCheckpoint:
    fingerprint: str
    # Canonically sorted (physical source, partition column, opaque version) triples.
    sources: t.Tuple[t.Tuple[str, str, str], ...]
    output_version: t.Optional[str] = None


@dataclass
class RefreshRun:
    state_sync: StateSync
    environment: str
    stack: ExitStack
    notify: t.Optional[t.Callable[[str], None]] = None


@contextmanager
def checkpoint_refresh(
    state_sync: StateSync,
    environment: str,
    target: str,
    fingerprint: str,
    sources: t.Mapping[str, t.Tuple[str, TableChangeReader]],
    *,
    force: bool = False,
    report: t.Optional[RefreshReport] = None,
    full_reason: str = "",
    output_version: t.Optional[t.Callable[[], str]] = None,
) -> t.Iterator[t.Mapping[str, TableChanges]]:
    """Yield pinned source decisions and advance only on successful context exit.

    Include query and layout in the fingerprint. Read each window.current, rebuild if any
    decision requires FULL, and raise on any write or audit failure. Target writes must
    tolerate replay after state write failure. Environments sharing a physical target
    share its checkpoint. Overlapping writers are not excluded: pass output_version so a
    writer whose target changed underneath it fails instead of publishing.
    """
    if not environment or not target or not fingerprint or not sources:
        raise ValueError("Expected environment, physical target, fingerprint and sources")
    previous = state_sync.get_refresh_checkpoint(target)
    current = RefreshCheckpoint(
        fingerprint,
        tuple(
            (name, column, reader.current_version(name))
            for name, (column, reader) in sorted(sources.items())
        ),
    )
    versions = {name: version for name, _, version in previous.sources} if previous else {}
    invalid = ""
    if previous is None:
        invalid = "No previous checkpoint"
    elif force:
        invalid = "Initial load or restatement"
    elif previous.fingerprint != fingerprint:
        invalid = "Rendered query changed"
    elif [(n, c) for n, c, _ in previous.sources] != [(n, c) for n, c, _ in current.sources]:
        invalid = "Source set or partition layout changed"
    elif output_version and previous.output_version != output_version():
        invalid = "Target changed since the last checkpoint"

    changes = {}
    for name, column, version in current.sources:
        window = ChangeWindow(name, column, versions.get(name), version)
        reason = invalid or (full_reason if window.previous != version else "")
        changes[name] = (
            TableChanges.full(window, reason) if reason else sources[name][1].discover(window)
        )
    if report:
        report.checkpoint = "PENDING"
    yield changes
    if output_version:
        version = output_version()
        if (
            previous
            and all(change.kind == ChangeKind.UNCHANGED for change in changes.values())
            and previous.output_version != version
        ):
            raise SQLMeshError(f"Refresh target changed during evaluation of {target}")
        current = RefreshCheckpoint(fingerprint, current.sources, version)
    if previous != current:
        state_sync.update_refresh_checkpoint(environment, target, previous, current)
    if report:
        report.checkpoint = "ADVANCED" if previous != current else "UNCHANGED"
