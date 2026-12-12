# SPDX-License-Identifier: Apache-2.0

"""Share one checkpoint across all environments writing a physical target."""


def migrate_schemas(engine_adapter, schema, **kwargs):  # type: ignore
    pass


def migrate_rows(engine_adapter, schema, **kwargs):  # type: ignore
    import hashlib
    from collections import Counter

    from sqlglot import exp

    table = exp.table_("_refresh_checkpoints", db=schema)
    # Empty environment names identify writer claims, which keep their unique IDs.
    checkpoints = exp.column("environment_name").neq("")
    rows = engine_adapter.fetchall(
        exp.select("checkpoint_id", "target").from_(table).where(checkpoints),
        quote_identifiers=True,
    )
    counts = Counter(target for _, target in rows)
    for key, target in rows:
        where = exp.column("checkpoint_id").eq(key)
        if counts[target] > 1:
            # Snapshot IDs are opaque. Never guess which environment wrote last.
            engine_adapter.delete_from(table, where)
        else:
            engine_adapter.update_table(
                table, {"checkpoint_id": hashlib.sha256(target.encode()).hexdigest()}, where=where
            )
