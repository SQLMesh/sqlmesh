"""Checkpoint a successful refresh independently of the source table format."""

from __future__ import annotations

import typing as t
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from sqlmesh.core.table_changes import ChangeKind, ChangeWindow, TableChangeReader, TableChanges
from sqlmesh.utils.errors import SQLMeshError

if t.TYPE_CHECKING:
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


@contextmanager
def checkpoint_refresh(
    state_sync: StateSync,
    environment: str,
    target: str,
    fingerprint: str,
    sources: t.Mapping[str, t.Tuple[str, TableChangeReader]],
    *,
    force: bool = False,
    output_version: t.Optional[t.Callable[[], str]] = None,
) -> t.Iterator[t.Mapping[str, TableChanges]]:
    """Yield pinned source decisions and advance only on successful context exit.

    Serialize writes to the physical target. Include query and layout in the fingerprint.
    Read each window.current, rebuild if any decision requires FULL, and raise on any
    write or audit failure. Target writes must tolerate replay after state write failure.
    Invalidate the checkpoint when dropping or externally replacing a target.
    """
    if not environment or not target or not fingerprint or not sources:
        raise ValueError("Expected environment, physical target, fingerprint and sources")
    previous = state_sync.get_refresh_checkpoint(environment, target)
    current = RefreshCheckpoint(
        fingerprint,
        tuple(
            (name, column, reader.current_version(name))
            for name, (column, reader) in sorted(sources.items())
        ),
    )
    versions = {}
    if (
        previous
        and not force
        and (not output_version or previous.output_version == output_version())
        and previous.fingerprint == fingerprint
        and [(name, column) for name, column, _ in previous.sources]
        == [(name, column) for name, column, _ in current.sources]
    ):
        versions = {name: version for name, _, version in previous.sources}
    changes = {
        name: sources[name][1].discover(ChangeWindow(name, column, versions.get(name), version))
        for name, column, version in current.sources
    }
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
