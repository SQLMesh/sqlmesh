# SPDX-License-Identifier: Apache-2.0
"""Add nullable protocol/cohort metadata without activating protection."""

from sqlglot import exp


def migrate_schemas(engine_adapter, schema, **kwargs):  # type: ignore
    engine_adapter.execute(
        exp.Alter(
            this=exp.table_("_versions", db=schema),
            kind="TABLE",
            actions=[
                exp.ColumnDef(this=exp.to_column("protected_run"), kind=exp.DataType.build("TEXT"))
            ],
        )
    )


def migrate_rows(engine_adapter, schema, **kwargs):  # type: ignore
    pass
