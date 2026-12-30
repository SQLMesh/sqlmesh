from __future__ import annotations

from sqlmesh.core.config.base import BaseConfig


class AuditResultsConfig(BaseConfig):
    """Configuration for opt-in persistence of audit execution summaries."""

    enabled: bool = False
    gateway: str = ""
    table: str = "sqlmesh.audit_results"
    retention: str = "4 weeks"
    include_query: bool = True
    include_args: bool = True
    include_error_message: bool = True
    fail_on_error: bool = False
