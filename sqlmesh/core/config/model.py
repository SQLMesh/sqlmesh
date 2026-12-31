from __future__ import annotations

import typing as t

from sqlglot import exp
from sqlmesh.core.dialect import parse_one, extract_func_call
from sqlmesh.core.config.base import BaseConfig
from sqlmesh.core.model.kind import (
    ModelKind,
    OnDestructiveChange,
    model_kind_validator,
    on_destructive_change_validator,
    on_additive_change_validator,
    OnAdditiveChange,
)
from sqlmesh.core.model.meta import FunctionCall, GrantsTargetLayer
from sqlmesh.core.node import IntervalUnit, cron_tz_validator
from sqlmesh.utils.date import TimeLike
from sqlmesh.utils.errors import ConfigError
from sqlmesh.utils.pydantic import field_validator


class ModelDefaultsConfig(BaseConfig):
    """A config object for default values applied to model definitions.

    Args:
        kind: The model kind.
        dialect: The SQL dialect that the model's query is written in.
        cron: A cron string specifying how often the model should be refreshed, leveraging the
            [croniter](https://github.com/kiorky/croniter) library.
        cron_tz: The timezone for the cron expression, defaults to UTC. [IANA time zones](https://docs.python.org/3/library/zoneinfo.html).
        owner: The owner of the model.
        start: The earliest date that the model will be backfilled for. If this is None,
            then the date is inferred by taking the most recent start date of its ancestors.
            The start date can be a static datetime or a relative datetime like "1 year ago"
        table_format: The table format used to manage the physical table files defined by `storage_format`, only applicable in certain engines.
            (eg, 'iceberg', 'delta', 'hudi')
        storage_format: The storage format used to store the physical table, only applicable in certain engines.
            (eg. 'parquet', 'orc')
        on_destructive_change: What should happen when a forward-only model requires a destructive schema change.
        on_additive_change: What should happen when a forward-only model requires an additive schema change.
        physical_properties: A key-value mapping of arbitrary properties that are applied to the model table / view in the physical layer.
        virtual_properties: A key-value mapping of arbitrary properties that are applied to the model view in the virtual layer.
        session_properties: A key-value mapping of properties specific to the target engine that are applied to the engine session.
        audits: The audits to be applied globally to all models in the project.
        optimize_query: Whether the SQL models should be optimized.
        allow_partials: Whether the models can process partial (incomplete) data intervals.
        enabled: Whether the models are enabled.
        interval_unit: The temporal granularity of the models data intervals. By default computed from cron.
        batch_concurrency: The maximum number of batches that can run concurrently for an incremental model.
        pre_statements: The list of SQL statements that get executed before a model runs.
        post_statements: The list of SQL statements that get executed before a model runs.
        on_virtual_update: The list of SQL statements to be executed after the virtual update.
        gateway: The gateway used by models that do not specify one explicitly.
        grants: A mapping of privilege name to a list of grantees, applied to models that
            support grants and don't opt out with `grants NULL`. A model's own `grants` is
            merged with this default one privilege at a time: the model's list for a privilege
            replaces this default's list for that privilege (lists are never concatenated), and
            privileges the model doesn't mention are inherited from this default. SQL, Python and
            seed models only; dbt models are out of scope and should use dbt's `+grants` instead.
        grants_target_layer: The default target layer ("all", "physical" or "virtual") for grant
            synchronization. Only applied to a model when its merged grants are non-empty.

    """

    kind: t.Optional[ModelKind] = None
    dialect: t.Optional[str] = None
    cron: t.Optional[str] = None
    cron_tz: t.Any = None
    owner: t.Optional[str] = None
    start: t.Optional[TimeLike] = None
    table_format: t.Optional[str] = None
    storage_format: t.Optional[str] = None
    on_destructive_change: t.Optional[OnDestructiveChange] = None
    on_additive_change: t.Optional[OnAdditiveChange] = None
    physical_properties: t.Optional[t.Dict[str, t.Any]] = None
    virtual_properties: t.Optional[t.Dict[str, t.Any]] = None
    session_properties: t.Optional[t.Dict[str, t.Any]] = None
    audits: t.Optional[t.List[FunctionCall]] = None
    optimize_query: t.Optional[t.Union[str, bool]] = None
    allow_partials: t.Optional[t.Union[str, bool]] = None
    interval_unit: t.Optional[t.Union[str, IntervalUnit]] = None
    enabled: t.Optional[t.Union[str, bool]] = None
    formatting: t.Optional[t.Union[str, bool]] = None
    batch_concurrency: t.Optional[int] = None
    pre_statements: t.Optional[t.List[t.Union[str, exp.Expr]]] = None
    post_statements: t.Optional[t.List[t.Union[str, exp.Expr]]] = None
    on_virtual_update: t.Optional[t.List[t.Union[str, exp.Expr]]] = None
    gateway: t.Optional[str] = None
    grants: t.Optional[t.Dict[str, t.List[str]]] = None
    grants_target_layer: t.Optional[GrantsTargetLayer] = None

    _model_kind_validator = model_kind_validator
    _on_destructive_change_validator = on_destructive_change_validator
    _on_additive_change_validator = on_additive_change_validator
    _cron_tz_validator = cron_tz_validator

    @field_validator("audits", mode="before")
    def _audits_validator(cls, v: t.Any) -> t.Any:
        if isinstance(v, list):
            return [extract_func_call(parse_one(audit)) for audit in v]

        return v

    @field_validator("grants", mode="before")
    def _grants_validator(cls, v: t.Any) -> t.Any:
        if v is None:
            return v
        if not isinstance(v, dict):
            raise ConfigError("model_defaults.grants must map privileges to lists of grantees.")

        seen: t.Set[str] = set()
        out: t.Dict[str, t.List[str]] = {}
        for privilege, grantees in v.items():
            key = str(privilege).strip()
            if not key:
                raise ConfigError("model_defaults.grants has an empty privilege name.")
            if key.casefold() in seen:
                raise ConfigError(
                    f"model_defaults.grants defines '{key}' more than once (case-insensitive)."
                )
            seen.add(key.casefold())

            if isinstance(grantees, str):
                grantees = [grantees]
            if not isinstance(grantees, (list, tuple)) or not all(
                isinstance(g, str) and g.strip() for g in grantees
            ):
                raise ConfigError(
                    f"model_defaults.grants['{key}'] must be a list of non-empty strings."
                )
            out[key] = [g.strip() for g in grantees]
        return out

    @field_validator("grants_target_layer", mode="before")
    def _grants_target_layer_validator(cls, v: t.Any) -> t.Any:
        if v is None or isinstance(v, GrantsTargetLayer):
            return v
        return GrantsTargetLayer(str(v).strip().lower())
