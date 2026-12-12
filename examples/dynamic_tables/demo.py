"""Connection to the local Trino demo."""

from datetime import datetime, timezone
from pathlib import Path

import trino

ROOT = Path(__file__).resolve().parent
START = datetime(2025, 1, 2, tzinfo=timezone.utc)


def connect() -> trino.dbapi.Connection:
    return trino.dbapi.connect(host="127.0.0.1", port=18081, user="demo", catalog="iceberg")
