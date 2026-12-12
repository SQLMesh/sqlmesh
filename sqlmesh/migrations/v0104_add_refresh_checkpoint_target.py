# SPDX-License-Identifier: Apache-2.0

"""Track physical targets across environments for writer claims and cleanup."""


def migrate_schemas(engine_adapter, schema, **kwargs):  # type: ignore
    from sqlglot import exp

    table = exp.table_("_refresh_checkpoints", db=schema)
    # Some development builds already created this column in v103.
    if "target" not in engine_adapter.columns(table):
        engine_adapter.execute(
            exp.Alter(
                this=table,
                kind="TABLE",
                actions=[
                    exp.ColumnDef(this=exp.to_identifier("target"), kind=exp.DataType.build("text"))
                ],
            )
        )


def migrate_rows(engine_adapter, schema, **kwargs):  # type: ignore
    from sqlglot import exp

    # The original key hashes (environment, target). The target cannot be recovered.
    # Retain all identifiable checkpoints and claims, rebuilding only legacy targets.
    engine_adapter.delete_from(
        exp.table_("_refresh_checkpoints", db=schema), exp.column("target").is_(exp.Null())
    )
