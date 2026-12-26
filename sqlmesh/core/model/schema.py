from __future__ import annotations

import typing as t
from concurrent.futures import as_completed
from pathlib import Path

from sqlglot import exp
from sqlglot.errors import SchemaError
from sqlglot.schema import MappingSchema, flatten_schema

from sqlmesh.core.model.cache import (
    load_optimized_query_and_mapping,
    optimized_query_cache_pool,
    OptimizedQueryCache,
)

if t.TYPE_CHECKING:
    from sqlmesh.core.model.definition import Model
    from sqlmesh.utils import UniqueKeyDict
    from sqlmesh.utils.dag import DAG


def update_model_schemas(
    dag: DAG[str],
    models: UniqueKeyDict[str, Model],
    cache_dir: Path,
) -> None:
    schema = MappingSchema(normalize=False)
    optimized_query_cache: OptimizedQueryCache = OptimizedQueryCache(cache_dir)

    _update_model_schemas(dag, models, schema, optimized_query_cache)


_MAX_CONFLICTING_NESTING_ENTRIES = 20


def _model_nesting_level(model: Model) -> int:
    return len(exp.to_table(model.fqn).parts)


def _format_model_for_nesting_error(model: Model) -> str:
    source_type = getattr(model, "source_type", None)
    if source_type == "external":
        model_type = "external model"
    elif source_type == "sql":
        model_type = "SQL model"
    elif source_type == "python":
        model_type = "Python model"
    elif source_type == "seed":
        model_type = "seed model"
    else:
        model_type = "model"
    details = []
    if model.fqn != model.name:
        details.append(f"fqn: {model.fqn}")
    details.append(f"nesting level: {_model_nesting_level(model)}")
    path = getattr(model, "_path", None)
    if path is not None:
        details.append(f"file: {path}")
    else:
        details.append("file: <not available>")
    return f"{model_type} '{model.name}' ({', '.join(details)})"


def _nesting_error_message(
    schema: MappingSchema,
    model: Model,
    error: SchemaError,
    conflicting_models: t.List[Model],
) -> str:
    lines = [
        "SQLMesh requires all model names and references to have the same level of nesting.",
        str(error),
        "Conflicting entries:",
        f"  - {_format_model_for_nesting_error(model)}",
    ]
    for conflicting_model in conflicting_models[:_MAX_CONFLICTING_NESTING_ENTRIES]:
        lines.append(f"  - {_format_model_for_nesting_error(conflicting_model)}")
    if len(conflicting_models) > _MAX_CONFLICTING_NESTING_ENTRIES:
        lines.append(
            f"  - ... and {len(conflicting_models) - _MAX_CONFLICTING_NESTING_ENTRIES} more"
        )
    if not conflicting_models:
        existing_tables = sorted(flatten_schema(schema.mapping, depth=schema.depth()))
        for parts in existing_tables[:_MAX_CONFLICTING_NESTING_ENTRIES]:
            lines.append(f"  - existing table in schema: {'.'.join(parts)}")
        if len(existing_tables) > _MAX_CONFLICTING_NESTING_ENTRIES:
            lines.append(
                f"  - ... and {len(existing_tables) - _MAX_CONFLICTING_NESTING_ENTRIES} more"
            )
    lines.append(
        "All model names and references must have the same number of name parts "
        "(for example, all 'schema.table' or all 'catalog.schema.table'). "
        "If an external model entry has an outdated nesting level, remove it from "
        "external_models.yaml or the external_models/ directory and rerun "
        "`sqlmesh create_external_models`."
    )
    return "\n".join(lines)


def _update_schema_with_model(
    schema: MappingSchema,
    model: Model,
    added_models: t.Optional[t.Dict[str, Model]] = None,
) -> None:
    columns_to_types = model.columns_to_types
    if columns_to_types:
        try:
            schema.add_table(model.fqn, columns_to_types, dialect=model.dialect)
            if added_models is not None:
                added_models[model.fqn] = model
        except SchemaError as e:
            if "nesting level:" in str(e):
                from sqlmesh.core.console import get_console

                conflicting_models = sorted(
                    (
                        added_model
                        for added_model in (added_models or {}).values()
                        if added_model.fqn != model.fqn
                        and _model_nesting_level(added_model) == schema.depth()
                    ),
                    key=lambda added_model: (
                        0 if getattr(added_model, "source_type", None) == "external" else 1,
                        added_model.fqn,
                    ),
                )
                message = _nesting_error_message(schema, model, e, conflicting_models)
                get_console().log_error(
                    "SQLMesh requires all model names and references to have the same level of nesting."
                )
                raise SchemaError(message) from e
            raise


def _update_model_schemas(
    dag: DAG[str],
    models: UniqueKeyDict[str, Model],
    schema: MappingSchema,
    optimized_query_cache: OptimizedQueryCache,
) -> None:
    futures = set()
    added_models: t.Dict[str, Model] = {}
    graph = {
        model: {dep for dep in deps if dep in models}
        for model, deps in dag._dag.items()
        if model in models
    }

    def process_models(completed_model: t.Optional[Model] = None) -> None:
        for name in list(graph):
            deps = graph[name]

            if completed_model:
                deps.discard(completed_model.fqn)

            if not deps:
                del graph[name]
                model = models[name]
                futures.add(
                    executor.submit(
                        load_optimized_query_and_mapping,
                        model,
                        mapping={
                            parent: models[parent].columns_to_types
                            for parent in model.depends_on
                            if parent in models
                        },
                    )
                )

    with optimized_query_cache_pool(optimized_query_cache) as executor:
        process_models()

        while futures:
            for future in as_completed(futures):
                try:
                    futures.remove(future)
                    fqn, cache_entry, data_hash, metadata_hash, mapping_schema = future.result()
                    model = models[fqn]
                    model._data_hash = data_hash
                    model._metadata_hash = metadata_hash
                    if model.mapping_schema != mapping_schema:
                        model.set_mapping_schema(mapping_schema)
                    if cache_entry is not None:
                        # The worker has already decompressed and decoded this entry. Passing
                        # it back avoids a second gzip/pickle read in the parent process.
                        optimized_query_cache.with_optimized_query_entry(model, cache_entry)
                    _update_schema_with_model(schema, model, added_models)
                    process_models(completed_model=model)
                except Exception as ex:
                    raise SchemaError(f"Failed to update model schemas\n\n{ex}")
