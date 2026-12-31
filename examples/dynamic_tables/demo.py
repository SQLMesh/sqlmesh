# SPDX-License-Identifier: Apache-2.0

"""Connection to the local Trino demo."""

import logging
import typing as t
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import trino

ROOT = Path(__file__).resolve().parent
START = datetime(2025, 1, 2, tzinfo=timezone.utc)


def connect() -> trino.dbapi.Connection:
    return trino.dbapi.connect(host="127.0.0.1", port=18081, user="demo", catalog="iceberg")


@contextmanager
def capture_refreshes() -> t.Iterator[t.List[t.Dict[str, t.Any]]]:
    """Collect the same structured records an operator receives during a demo."""
    events: t.List[t.Dict[str, t.Any]] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            event = getattr(record, "dynamic_refresh", None)
            if event:
                events.append(event)

    logger = logging.getLogger("sqlmesh.core.refresh")
    handler = Capture()
    previous = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        yield events
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)
