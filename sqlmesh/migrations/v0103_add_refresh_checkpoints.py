# SPDX-License-Identifier: Apache-2.0

"""Persist one complete source version vector per environment and physical target."""

from sqlglot import exp

from sqlmesh.utils.migration import blob_text_type, index_text_type


def migrate_schemas(engine_adapter, schema, **kwargs):  # type: ignore
    engine_adapter.create_state_table(
        exp.table_("_refresh_checkpoints", db=schema),
        {
            "checkpoint_id": exp.DataType.build(index_text_type(engine_adapter.dialect)),
            "environment_name": exp.DataType.build("text"),
            "payload": exp.DataType.build(blob_text_type(engine_adapter.dialect)),
        },
        primary_key=("checkpoint_id",),
    )


def migrate_rows(engine_adapter, schema, **kwargs):  # type: ignore
    pass
