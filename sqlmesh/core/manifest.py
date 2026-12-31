"""Export the local SQLMesh graph using dbt's WritableManifest v12 schema."""

from __future__ import annotations

import typing as t
from datetime import datetime, timezone

from sqlglot import exp

from sqlmesh.core.model.definition import SqlModel
from sqlmesh.utils.errors import SQLMeshError

if t.TYPE_CHECKING:
    from sqlmesh.core.context import Context


# SQLMesh connection types whose dbt adapter has a different name.
_DBT_ADAPTERS = {
    "motherduck": "duckdb",
    "gcp_postgres": "postgres",
    "mssql": "sqlserver",
    "azuresql": "sqlserver",
}


def _resource_name(*parts: str) -> str:
    """Keep ordinary names readable and reserve double underscores for qualification."""

    def encode(part: str) -> str:
        part = part.replace("%", "%25").replace(".", "%2E")
        if "__" in part or part.startswith("_") or part.endswith("_"):
            return part.replace("_", "%5F")
        return part

    return "__".join(encode(part) for part in parts)


def build_manifest(context: Context) -> t.Dict[str, t.Any]:
    project = context.config.project or context.path.resolve().name
    models = context.models
    dependencies = {key: sorted(model.depends_on - {key}) for key, model in models.items()}
    keys = sorted(set(models).union(*dependencies.values()))
    tables = {
        key: models[key].fully_qualified_table if key in models else exp.to_table(key)
        for key in keys
    }
    connection = context.connection_config
    nodes: t.Dict[str, t.Dict[str, t.Any]] = {}
    sources: t.Dict[str, t.Dict[str, t.Any]] = {}
    ids: t.Dict[str, str] = {}
    for key, table in tables.items():
        model = models.get(key)
        source = model is None or model.kind.is_external
        resource = "source" if source else "seed" if model and model.is_seed else "model"
        path = model._path if model else None
        config, root = context.config_for_path(path) if path else (context.config, context.path)
        package = config.project or root.resolve().name
        original = (
            path.relative_to(root).as_posix()
            if path and path.is_relative_to(root)
            else path.name
            if path
            else ""
        )
        schema = table.db or "default"
        # Adding another relation must never rename an existing dbt resource.
        namespace = []
        if not source:
            if table.catalog and model and table.catalog != model.default_catalog:
                namespace = [table.catalog, schema]
            elif schema != package:
                namespace = [schema]
        name = _resource_name(*namespace, table.name)
        source_name = (
            _resource_name(table.catalog, schema) if table.catalog else _resource_name(schema)
        )
        fqn = [package, source_name, name] if source else [package, name]
        uid = ".".join([resource, *fqn])
        if uid in nodes or uid in sources:
            raise SQLMeshError(f"Duplicate dbt resource ID {uid} for {key}")
        ids[key] = uid
        types = (model.columns_to_types or {}) if model else {}
        descriptions = model.column_descriptions if model else {}
        meta = {"owner": model.owner} if model and model.owner else {}
        entry: t.Dict[str, t.Any] = dict(
            unique_id=uid,
            meta=meta,
            resource_type=resource,
            package_name=package,
            fqn=fqn,
            name=name,
            database=table.catalog or None,
            schema=schema,
            relation_name=key,
            path=original.removeprefix("models/"),
            original_file_path=original,
            description=model.description or "" if model else "",
            tags=list(model.tags) if model else [],
            columns={
                col: dict(
                    name=col,
                    description=descriptions.get(col, ""),
                    data_type=types[col].sql(dialect=model.dialect)
                    if model and col in types
                    else None,
                    meta={},
                    tags=[],
                )
                for col in sorted(types.keys() | descriptions.keys())
            },
        )
        if source:
            sources[uid] = dict(
                entry,
                source_name=source_name,
                source_description="",
                loader="",
                identifier=table.name,
                config=dict(enabled=True, meta=meta),
            )
            continue
        assert model
        kind = model.kind
        materialized = "table"
        if model.is_seed:
            materialized = "seed"
        elif kind.is_view:
            materialized = "view"
        elif kind.is_embedded:
            materialized = "ephemeral"
        elif kind.is_incremental:
            materialized = "incremental"
        nodes[uid] = dict(
            entry,
            alias=table.name,
            checksum=dict(name="sqlmesh", checksum=model.data_hash),
            config=dict(enabled=True, materialized=materialized, meta=meta),
            raw_code=model.query.sql(dialect=model.dialect) if isinstance(model, SqlModel) else "",
            depends_on=dict(macros=[]),
        )
        if isinstance(model, SqlModel):
            # Loading-stage rendering uses logical relations and requires no warehouse adapter.
            query = model.render_query()
            nodes[uid]["compiled"] = query is not None
            if query is not None:
                nodes[uid]["compiled_code"] = query.sql(dialect=connection.DIALECT)
        if not model.is_seed:
            nodes[uid].update(language="python" if model.is_python else "sql", refs=[], sources=[])

    parents: t.Dict[str, t.List[str]] = {uid: [] for uid in ids.values()}
    children: t.Dict[str, t.List[str]] = {uid: [] for uid in ids.values()}
    for key in sorted(dependencies):
        uid = ids[key]
        if uid in nodes and not models[key].is_seed:
            for upstream in dependencies[key]:
                parent = ids[upstream]
                parents[uid].append(parent)
                children[parent].append(uid)
                if parent in sources:
                    nodes[uid]["sources"].append(sources[parent]["fqn"][1:])
                else:
                    nodes[uid]["refs"].append(
                        dict(
                            name=nodes[parent]["name"],
                            package=nodes[parent]["package_name"],
                            version=None,
                        )
                    )
            nodes[uid]["depends_on"] = dict(nodes=parents[uid], macros=[])
    return dict(
        metadata=dict(
            dbt_schema_version="https://schemas.getdbt.com/dbt/manifest/v12.json",
            project_name=project,
            adapter_type=_DBT_ADAPTERS.get(connection.type_, connection.type_),
            generated_at=datetime.now(timezone.utc).isoformat(),
        ),
        nodes=nodes,
        sources=sources,
        parent_map=parents,
        child_map=children,
        macros={},
        docs={},
        exposures={},
        metrics={},
        groups={},
        selectors={},
        disabled={},
        group_map={},
        saved_queries={},
        semantic_models={},
        unit_tests={},
    )
