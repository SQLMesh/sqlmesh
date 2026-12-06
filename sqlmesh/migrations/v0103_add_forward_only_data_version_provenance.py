# SPDX-License-Identifier: Apache-2.0
"""Gate state reads for persisted forward-only data-version provenance.

Snapshot data versions now serialize whether a version was applied forward-only. This no-op
migration advances the schema version so older SQLMesh clients cannot read records containing the
new field with a model that does not recognize it.
"""


def migrate_schemas(engine_adapter, schema, **kwargs):  # type: ignore
    pass


def migrate_rows(engine_adapter, schema, **kwargs):  # type: ignore
    pass
