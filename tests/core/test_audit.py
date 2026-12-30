import json
import typing as t

import pytest
from sqlglot import exp, parse_one

from sqlmesh.core import constants as c
from sqlmesh.core.config.model import ModelDefaultsConfig
from sqlmesh.core.context import Context
from sqlmesh.core.node import DbtNodeInfo
from sqlmesh.core.audit import (
    ModelAudit,
    StandaloneAudit,
    builtin,
    load_audit,
    load_multiple_audits,
)
from sqlmesh.core.dialect import parse, jinja_query
from sqlmesh.core.model import (
    FullKind,
    IncrementalByTimeRangeKind,
    Model,
    SeedModel,
    create_sql_model,
    load_sql_based_model,
)
from sqlmesh.core.model.definition import SqlModel
from sqlmesh.utils.errors import AuditConfigError
from sqlmesh.utils.jinja import JinjaMacroRegistry, MacroExtractor
from sqlmesh.utils.metaprogramming import Executable


@pytest.fixture
def model() -> Model:
    return create_sql_model(
        "db.test_model",
        parse_one("SELECT a, b, ds"),
        kind=IncrementalByTimeRangeKind(time_column="ds"),
    )


@pytest.fixture
def model_default_catalog() -> Model:
    return create_sql_model(
        "db.test_model",
        parse_one("SELECT a, b, ds"),
        kind=IncrementalByTimeRangeKind(time_column="ds"),
        default_catalog="test_catalog",
    )


def test_load(assert_exp_eq):
    expressions = parse(
        """
        -- Audit comment
        Audit (
            name my_audit,
            dialect spark,
            blocking false,
        );

        SELECT
            *
        FROM
            db.table
        WHERE
            col IS NULL
    """
    )

    audit = load_audit(expressions, path="/path/to/audit", dialect="duckdb")
    assert isinstance(audit, ModelAudit)
    assert audit.dialect == "spark"
    assert audit.blocking is False
    assert audit.skip is False
    assert_exp_eq(
        audit.query,
        """
    SELECT
        *
    FROM
        db.table
    WHERE
        col IS NULL
    """,
    )
    assert audit.query_._parsed is not None
    assert audit.query_._parsed_dialect == "spark"


def test_load_standalone(assert_exp_eq):
    expressions = parse(
        """
        Audit (
            name my_audit,
            dialect spark,
            blocking false,
            standalone true,
            cron '@hourly',
            owner 'Sally',
        );

        SELECT
            *
        FROM
            db.table
        WHERE
            col IS NULL
    """
    )

    audit = load_audit(expressions, path="/path/to/audit", dialect="duckdb")
    assert isinstance(audit, StandaloneAudit)
    assert audit.dialect == "spark"
    assert audit.blocking is False
    assert audit.skip is False
    assert audit.cron == "@hourly"
    assert audit.owner == "Sally"
    assert_exp_eq(
        audit.query,
        """
    SELECT
        *
    FROM
        db.table
    WHERE
        col IS NULL
    """,
    )
    assert audit.query_._parsed is not None
    assert audit.query_._parsed_dialect == "spark"


def test_load_standalone_jinja_like_text_in_string_literal():
    expressions = parse(
        """
        AUDIT (name my_audit, standalone true);

        SELECT '{{ some_check(''literal_arg'') }}' AS payload, '{{ var(''x'') }}' AS v
        """
    )
    audit = load_audit(expressions, dialect="duckdb", variables={"x": 1, "y": 2})
    assert isinstance(audit, StandaloneAudit)
    assert (
        audit.query.sql()
        == "SELECT '{{ some_check(''literal_arg'') }}' AS payload, '{{ var(''x'') }}' AS v"
    )
    assert audit.python_env[c.SQLMESH_VARS].payload == "{'x': 1}"


def test_load_standalone_default_catalog(assert_exp_eq):
    expressions = parse(
        """
        Audit (
            name my_audit,
            dialect spark,
            blocking false,
            standalone true,
            cron '@hourly',
            owner 'Sally',
        );

        SELECT
            *
        FROM
            db.table
        WHERE
            col IS NULL
    """
    )

    audit = load_audit(
        expressions, path="/path/to/audit", dialect="duckdb", default_catalog="test_catalog"
    )
    assert isinstance(audit, StandaloneAudit)
    assert audit.dialect == "spark"
    assert audit.blocking is False
    assert audit.skip is False
    assert audit.cron == "@hourly"
    assert audit.owner == "Sally"
    assert audit.default_catalog == "test_catalog"
    assert audit.name == "my_audit"
    assert audit.fqn == "my_audit"
    assert_exp_eq(
        audit.query,
        """
    SELECT
        *
    FROM
        db.table
    WHERE
        col IS NULL
    """,
    )
    assert_exp_eq(
        audit.render_audit_query(),
        """
    SELECT
        *
    FROM
        "test_catalog"."db"."table" AS "table"
    WHERE
        "col" IS NULL
    """,
    )


def test_load_standalone_with_macros(assert_exp_eq):
    expressions = parse(
        """
        AUDIT (
            name my_audit,
            owner owner_name,
            dialect spark,
            standalone true,
        );

        @DEF(x, 1);
        CACHE TABLE x AS SELECT 1;
        ADD JAR 's3://my_jar.jar';

        SELECT
            *,
            @test_macro(1),
        FROM
            db.table t1
        WHERE
            col IS NULL
    """
    )

    audit = load_audit(
        expressions,
        macros={
            "test_macro": Executable(payload="def test_macro(evaluator, v):\n    return v"),
            "extra_macro": Executable(payload="def extra_macro(evaluator, v):\n    return v + 1"),
        },
    )

    assert "test_macro" in audit.python_env
    assert "extra_macro" not in audit.python_env


def test_load_multiple_single_standalone_with_macros():
    # Regression test for https://github.com/SQLMesh/sqlmesh/issues/6119
    # A standalone audit that is the *last* (and in this case only) AUDIT in its
    # file must still have access to project python macros passed into
    # `load_multiple_audits`.
    expressions = parse(
        """
        AUDIT (
            name only_allowed,
            standalone true,
        );

        SELECT 1 FROM some_table WHERE name NOT IN @allowed()
    """
    )

    macros = {
        "allowed": Executable(payload="def allowed(evaluator):\n    return ['a']"),
    }

    (audit,) = load_multiple_audits(expressions, path="/path/to/audit", macros=macros)

    assert "allowed" in audit.python_env


def test_load_multiple_last_standalone_with_macros():
    # Same as above, but for the last audit of a *multi*-audit file, to make sure
    # the fix doesn't just special-case single-audit files.
    expressions = parse(
        """
        AUDIT (
            name first_audit,
            standalone true,
        );

        SELECT 1 FROM some_table WHERE col1 IS NULL;

        AUDIT (
            name second_audit,
            standalone true,
        );

        SELECT 1 FROM some_table WHERE name NOT IN @allowed()
    """
    )

    macros = {
        "allowed": Executable(payload="def allowed(evaluator):\n    return ['a']"),
    }

    first_audit, second_audit = load_multiple_audits(
        expressions, path="/path/to/audit", macros=macros
    )

    assert "allowed" not in first_audit.python_env
    assert "allowed" in second_audit.python_env


def test_load_multiple_last_standalone_with_jinja_macros():
    # Regression test for https://github.com/SQLMesh/sqlmesh/issues/6119
    # Same as test_load_multiple_single_standalone_with_macros, but for jinja macros:
    # a standalone audit that is the last (and in this case only) AUDIT in its file
    # must still have access to project jinja macros passed into `load_multiple_audits`.
    expressions = parse(
        """
        AUDIT (
            name only_allowed,
            standalone true,
        );

        JINJA_QUERY_BEGIN;
        SELECT
            *,
            {{ test_macro(1) }},
        FROM
            db.table t1
        WHERE
            col IS NULL
        JINJA_QUERY_END;
    """
    )

    macros = """
    {% macro test_macro(v) %}{{ v }}{% endmacro %}

    {% macro extra_macro(v) %}{{ v + 1 }}{% endmacro %}
    """

    jinja_macros = JinjaMacroRegistry()
    jinja_macros.add_macros(MacroExtractor().extract(macros))

    (audit,) = load_multiple_audits(expressions, path="/path/to/audit", jinja_macros=jinja_macros)

    assert "test_macro" in audit.jinja_macros.root_macros
    assert "extra_macro" not in audit.jinja_macros.root_macros


def test_load_standalone_with_jinja_macros(assert_exp_eq):
    expressions = parse(
        """
        AUDIT (
            name my_audit,
            owner owner_name,
            dialect spark,
            standalone true,
        );

        JINJA_QUERY_BEGIN;
        SELECT
            *,
            {{ test_macro(1) }},
        FROM
            db.table t1
        WHERE
            col IS NULL
        JINJA_QUERY_END;
    """
    )

    macros = """
    {% macro test_macro(v) %}{{ v }}{% endmacro %}

    {% macro extra_macro(v) %}{{ v + 1 }}{% endmacro %}
    """

    jinja_macros = JinjaMacroRegistry()
    jinja_macros.add_macros(MacroExtractor().extract(macros))
    audit = load_audit(
        expressions,
        jinja_macros=jinja_macros,
    )

    assert "test_macro" in audit.jinja_macros.root_macros
    assert "extra_macro" not in audit.jinja_macros.root_macros


def test_load_multiple(assert_exp_eq):
    expressions = parse(
        """
        Audit (
            name first_audit,
            dialect spark,
        );

        SELECT *
        FROM db.table
        WHERE col1 IS NULL;

        Audit (
            name second_audit,
            dialect duckdb,
            blocking false,
        );

        SELECT *
        FROM db.table
        WHERE col2 IS NULL;
    """
    )

    first_audit, second_audit = load_multiple_audits(expressions, path="/path/to/audit")
    assert first_audit.dialect == "spark"
    assert first_audit.blocking is True
    assert first_audit.skip is False
    assert_exp_eq(
        first_audit.query,
        """
    SELECT *
    FROM db.table
    WHERE col1 IS NULL
    """,
    )

    assert second_audit.dialect == "duckdb"
    assert second_audit.blocking is False
    assert second_audit.skip is False
    assert_exp_eq(
        second_audit.query,
        """
    SELECT *
    FROM db.table
    WHERE col2 IS NULL
    """,
    )


def test_load_with_dictionary_defaults():
    expressions = parse(
        """
        AUDIT (
            name my_audit,
            dialect spark,
            defaults (
                field1 = some_column,
                field2 = 3
            ),
        );

        SELECT 1
    """
    )

    audit = load_audit(expressions, dialect="spark")
    assert audit.defaults.keys() == {"field1", "field2"}
    for value in audit.defaults.values():
        assert isinstance(value, exp.Expr)


def test_load_with_single_defaults():
    # testing it also works with a single default with no trailing comma
    expressions = parse(
        """
        AUDIT (
            name my_audit,
            defaults (
                field1 = some_column
            ),
        );

        SELECT 1
    """
    )

    audit = load_audit(expressions, dialect="duckdb")
    assert audit.defaults.keys() == {"field1"}
    for value in audit.defaults.values():
        assert isinstance(value, exp.Expr)


def test_no_audit_statement():
    expressions = parse(
        """
        SELECT 1
    """
    )
    with pytest.raises(AuditConfigError) as ex:
        load_audit(expressions, path="/path/to/audit", dialect="duckdb")
    assert "Incomplete audit definition" in str(ex.value)


def test_unordered_audit_statements():
    expressions = parse(
        """
        SELECT 1;

        AUDIT (
            name my_audit,
        );
    """
    )

    with pytest.raises(AuditConfigError) as ex:
        load_audit(expressions, path="/path/to/audit", dialect="duckdb")
    assert "AUDIT statement is required as the first statement" in str(ex.value)


def test_no_query():
    expressions = parse(
        """
        AUDIT (
            name my_audit,
        );

        @DEF(x, 1)
    """
    )

    with pytest.raises(AuditConfigError) as ex:
        load_audit(expressions, path="/path/to/audit", dialect="duckdb")
    assert "Missing SELECT query" in str(ex.value)


def test_macro(model: Model):
    expected_query = """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE "a" IS NULL"""

    audit = ModelAudit(
        name="test_audit",
        query="SELECT * FROM @this_model WHERE a IS NULL",
    )

    audit_jinja = ModelAudit(
        name="test_audit",
        query="JINJA_QUERY_BEGIN; SELECT * FROM {{ this_model }} WHERE a IS NULL; JINJA_END;",
    )

    assert model.render_audit_query(audit).sql() == expected_query
    assert model.render_audit_query(audit_jinja).sql() == expected_query


def test_resolve_template(model_default_catalog: Model):
    # @this_model is rendered as a subquery for models with a time column, but @resolve_template
    # should still resolve to the underlying physical table
    audit = ModelAudit(
        name="test_audit",
        query="SELECT * FROM @resolve_template('@{catalog_name}.@{schema_name}.@{table_name}$partitions', mode := 'table') WHERE a IS NULL",
    )

    assert (
        model_default_catalog.render_audit_query(audit).sql()
        == """SELECT * FROM "test_catalog"."db"."test_model$partitions" AS "test_model$partitions" WHERE "a" IS NULL"""
    )

    literal_audit = ModelAudit(
        name="test_audit",
        query="SELECT @resolve_template('s3://bucket/@{catalog_name}/@{schema_name}/@{table_name}') AS path FROM @this_model",
    )

    assert (
        model_default_catalog.render_audit_query(literal_audit).sql()
        == """SELECT 's3://bucket/test_catalog/db/test_model' AS "path" FROM (SELECT * FROM "test_catalog"."db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0\""""
    )


def test_load_with_defaults(model, assert_exp_eq):
    expressions = parse(
        """
        Audit (
            name my_audit,
            defaults (
                field1 = some_column,
                field2 = 3,
                field3 = other_column,
                field4 = 'some string'
            )
        );

        SELECT
            *
        FROM
            db.table
        WHERE True
            AND @IF(@field4 = 'overridden', @field4 IN ('some string', 'other string'), 1=1)
            AND @field1 = @field2
            AND @field3 != @field4
    """
    )
    audit = load_audit(expressions, path="/path/to/audit", dialect="duckdb")
    assert audit.defaults == {
        "field1": exp.to_column("some_column"),
        "field2": exp.Literal.number(3),
        "field3": exp.to_column("other_column"),
        "field4": exp.Literal.string("some string"),
    }
    assert_exp_eq(
        model.render_audit_query(audit, field4=exp.Literal.string("overridden")),
        'SELECT * FROM "db"."table" AS "table" WHERE TRUE AND \'overridden\' IN (\'some string\', \'other string\') AND "some_column" = 3 AND "other_column" <> \'overridden\'',
    )


def test_not_null_audit(model: Model):
    rendered_query_a = model.render_audit_query(
        builtin.not_null_audit,
        columns=[exp.to_column("a")],
    )
    assert (
        rendered_query_a.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE "a" IS NULL AND TRUE"""
    )

    rendered_query_a_and_b = model.render_audit_query(
        builtin.not_null_audit,
        columns=[exp.to_column("a"), exp.to_column("b")],
    )
    assert (
        rendered_query_a_and_b.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE ("a" IS NULL OR "b" IS NULL) AND TRUE"""
    )


def test_not_null_audit_default_catalog(model_default_catalog: Model):
    rendered_query_a = model_default_catalog.render_audit_query(
        builtin.not_null_audit,
        columns=[exp.to_column("a")],
    )
    assert (
        rendered_query_a.sql()
        == """SELECT * FROM (SELECT * FROM "test_catalog"."db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE "a" IS NULL AND TRUE"""
    )

    rendered_query_a_and_b = model_default_catalog.render_audit_query(
        builtin.not_null_audit,
        columns=[exp.to_column("a"), exp.to_column("b")],
    )
    assert (
        rendered_query_a_and_b.sql()
        == """SELECT * FROM (SELECT * FROM "test_catalog"."db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE ("a" IS NULL OR "b" IS NULL) AND TRUE"""
    )


def test_unique_values_audit(model: Model):
    rendered_query_a = model.render_audit_query(
        builtin.unique_values_audit, columns=[exp.to_column("a")], condition=parse_one("b IS NULL")
    )
    assert (
        rendered_query_a.sql()
        == 'SELECT * FROM (SELECT ROW_NUMBER() OVER (PARTITION BY "a" ORDER BY "a") AS "rank_a" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN \'1970-01-01\' AND \'1970-01-01\') AS "_0" WHERE "b" IS NULL) AS "_1" WHERE "rank_a" > 1'
    )

    rendered_query_a_and_b = model.render_audit_query(
        builtin.unique_values_audit, columns=[exp.to_column("a"), exp.to_column("b")]
    )
    assert (
        rendered_query_a_and_b.sql()
        == 'SELECT * FROM (SELECT ROW_NUMBER() OVER (PARTITION BY "a" ORDER BY "a") AS "rank_a", ROW_NUMBER() OVER (PARTITION BY "b" ORDER BY "b") AS "rank_b" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN \'1970-01-01\' AND \'1970-01-01\') AS "_0" WHERE TRUE) AS "_1" WHERE "rank_a" > 1 OR "rank_b" > 1'
    )


def test_accepted_values_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.accepted_values_audit,
        column=exp.to_column("a"),
        is_in=["value_a", "value_b"],
    )
    assert (
        rendered_query.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE NOT "a" IN ('value_a', 'value_b') AND TRUE"""
    )


def test_number_of_rows_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.number_of_rows_audit,
        threshold=0,
    )
    assert (
        rendered_query.sql()
        == """SELECT COUNT(*) FROM (SELECT 1 FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE TRUE LIMIT 0 + 1) AS "_1" HAVING COUNT(*) <= 0"""
    )


def test_forall_audit(model: Model):
    rendered_query_a = model.render_audit_query(
        builtin.forall_audit,
        criteria=[parse_one("a >= b")],
    )
    assert (
        rendered_query_a.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE NOT ("a" >= "b") AND TRUE"""
    )

    rendered_query_a = model.render_audit_query(
        builtin.forall_audit,
        criteria=[parse_one("a >= b"), parse_one("c + d - e < 1.0")],
    )
    assert (
        rendered_query_a.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE (NOT ("a" >= "b") OR NOT ("c" + "d" - "e" < 1.0)) AND TRUE"""
    )

    rendered_query_a = model.render_audit_query(
        builtin.forall_audit,
        criteria=[parse_one("a >= b"), parse_one("c + d - e < 1.0")],
        condition=parse_one("f = 42"),
    )
    assert (
        rendered_query_a.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE (NOT ("a" >= "b") OR NOT ("c" + "d" - "e" < 1.0)) AND "f" = 42"""
    )


def test_accepted_range_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.accepted_range_audit, column=exp.to_column("a"), min_v=0
    )
    assert (
        rendered_query.sql()
        == 'SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN \'1970-01-01\' AND \'1970-01-01\') AS "_0" WHERE "a" < 0 AND TRUE'
    )
    rendered_query = model.render_audit_query(
        builtin.accepted_range_audit, column=exp.to_column("a"), max_v=100, inclusive=exp.false()
    )
    assert (
        rendered_query.sql()
        == 'SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN \'1970-01-01\' AND \'1970-01-01\') AS "_0" WHERE "a" >= 100 AND TRUE'
    )
    rendered_query = model.render_audit_query(
        builtin.accepted_range_audit, column=exp.to_column("a"), min_v=100, max_v=100
    )
    assert (
        rendered_query.sql()
        == 'SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN \'1970-01-01\' AND \'1970-01-01\') AS "_0" WHERE ("a" < 100 OR "a" > 100) AND TRUE'
    )


def test_at_least_one_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.at_least_one_audit,
        column=exp.to_column("a"),
    )
    assert (
        rendered_query.sql()
        == 'SELECT COUNT("a") AS "cnt_not_null" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN \'1970-01-01\' AND \'1970-01-01\') AS "_0" WHERE TRUE HAVING COUNT("a") = 0'
    )


def test_at_least_one_audit_fails_when_no_row_has_a_value():
    import duckdb

    model = load_sql_based_model(
        parse("MODEL (name db.t, kind FULL); SELECT 1 AS a, TRUE AS flag", default_dialect="duckdb")
    )
    conn = duckdb.connect()
    conn.execute("CREATE SCHEMA db")
    conn.execute("CREATE TABLE db.t (a INT, flag BOOLEAN)")

    def audit_rows(**kwargs: exp.Expr) -> t.List[t.Tuple[int]]:
        query = model.render_audit_query(
            builtin.at_least_one_audit, column=exp.to_column("a"), **kwargs
        )
        return conn.execute(query.sql("duckdb")).fetchall()

    # An empty table has no row with a non-NULL value, so the audit must fail
    assert audit_rows() == [(0,)]

    conn.execute("INSERT INTO db.t VALUES (NULL, TRUE), (NULL, FALSE)")
    assert audit_rows() == [(0,)]

    conn.execute("INSERT INTO db.t VALUES (1, FALSE)")
    assert audit_rows() == []

    # The only non-NULL value is excluded by the condition, so the audit must fail
    assert audit_rows(condition=exp.column("flag")) == [(0,)]
    assert audit_rows(condition=exp.not_(exp.column("flag"))) == []


def test_mutually_exclusive_ranges_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.mutually_exclusive_ranges_audit,
        lower_bound_column=exp.to_column("a"),
        upper_bound_column=exp.to_column("a"),
    )
    assert (
        rendered_query.sql()
        == '''WITH "window_functions" AS (SELECT "a" AS "lower_bound", "a" AS "upper_bound", LEAD("a") OVER (ORDER BY "a", "a") AS "next_lower_bound", ROW_NUMBER() OVER (ORDER BY "a" DESC, "a" DESC) = 1 AS "is_last_record" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE TRUE), "calc" AS (SELECT *, COALESCE("lower_bound" <= "upper_bound", FALSE) AS "lower_bound_lte_upper_bound", COALESCE("upper_bound" <= "next_lower_bound", "is_last_record", FALSE) AS "upper_bound_lte_next_lower_bound" FROM "window_functions" AS "window_functions"), "validation_errors" AS (SELECT * FROM "calc" AS "calc" WHERE NOT ("lower_bound_lte_upper_bound" AND "upper_bound_lte_next_lower_bound")) SELECT * FROM "validation_errors" AS "validation_errors"'''
    )


def test_sequential_values_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.sequential_values_audit,
        column=exp.to_column("a"),
    )
    assert (
        rendered_query.sql()
        == '''WITH "windowed" AS (SELECT "a", LAG("a") OVER (ORDER BY "a") AS "prv" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE TRUE), "validation_errors" AS (SELECT * FROM "windowed" AS "windowed" WHERE NOT ("a" = "prv" + 1)) SELECT * FROM "validation_errors" AS "validation_errors"'''
    )


def test_chi_square_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.chi_square_audit,
        column_a=exp.to_column("a"),
        column_b=exp.to_column("b"),
        critical_value=exp.convert(9.48773),
    )
    assert (
        rendered_query.sql()
        == """WITH "samples" AS (SELECT "a" AS "x_a", "b" AS "x_b" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE (NOT "a" IS NULL AND NOT "b" IS NULL) AND TRUE), "contingency_table" AS (SELECT "x_a", "x_b", COUNT(*) AS "observed", (SELECT COUNT(*) FROM "samples" AS "t" WHERE "r"."x_a" = "t"."x_a") AS "tot_a", (SELECT COUNT(*) FROM "samples" AS "t" WHERE "r"."x_b" = "t"."x_b") AS "tot_b", (SELECT COUNT(*) FROM "samples" AS "samples") AS "g_t" /* g_t is the grand total */ FROM "samples" AS "r" GROUP BY "x_a", "x_b") SELECT ((SELECT COUNT(DISTINCT "x_a") FROM "contingency_table" AS "contingency_table") - 1) * ((SELECT COUNT(DISTINCT "x_b") FROM "contingency_table" AS "contingency_table") - 1) AS "degrees_of_freedom", SUM(("observed" - ("tot_a" * "tot_b" / "g_t")) * ("observed" - ("tot_a" * "tot_b" / "g_t")) / ("tot_a" * "tot_b" / "g_t")) AS "chi_square" FROM "contingency_table" AS "contingency_table" /* H0: the two variables are independent */ /* H1: the two variables are dependent */ /* if chi_square > critical_value, reject H0 */ /* if chi_square <= critical_value, fail to reject H0 */ HAVING NOT "chi_square" > 9.48773"""
    )


def test_pattern_audits(model: Model):
    rendered_query = model.render_audit_query(
        builtin.match_regex_pattern_list_audit,
        column=exp.to_column("a"),
        patterns=[r"^\d.*", ".*!$"],
    )
    assert (
        rendered_query.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN \'1970-01-01\' AND \'1970-01-01\') AS "_0" WHERE (NOT REGEXP_LIKE("a", \'^\\d.*\') AND NOT REGEXP_LIKE("a", \'.*!$\')) AND TRUE"""
    )

    rendered_query = model.render_audit_query(
        builtin.not_match_regex_pattern_list_audit,
        column=exp.to_column("a"),
        patterns=[r"^\d.*", ".*!$"],
    )
    assert (
        rendered_query.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN \'1970-01-01\' AND \'1970-01-01\') AS "_0" WHERE (REGEXP_LIKE("a", \'^\\d.*\') OR REGEXP_LIKE("a", \'.*!$\')) AND TRUE"""
    )

    rendered_query = model.render_audit_query(
        builtin.match_like_pattern_list,
        column=exp.to_column("a"),
        patterns=["jim%", "pam%"],
    )
    assert (
        rendered_query.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN \'1970-01-01\' AND \'1970-01-01\') AS "_0" WHERE (NOT "a" LIKE \'jim%\' AND NOT "a" LIKE \'pam%\') AND TRUE"""
    )

    rendered_query = model.render_audit_query(
        builtin.not_match_like_pattern_list_audit,
        column=exp.to_column("a"),
        patterns=["jim%", "pam%"],
    )
    assert (
        rendered_query.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN \'1970-01-01\' AND \'1970-01-01\') AS "_0" WHERE ("a" LIKE \'jim%\' OR "a" LIKE \'pam%\') AND TRUE"""
    )


def test_z_score_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.z_score_audit,
        column=exp.to_column("a"),
        threshold=exp.convert(3),
    )
    assert (
        rendered_query.sql()
        == """WITH "stats" AS (SELECT AVG("a") AS "mean_a", STDDEV("a") AS "stddev_a" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE TRUE) SELECT "a" AS "a", ("a" - "mean_a") / NULLIF("stddev_a", 0) AS "z_score" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_1", "stats" AS "stats" WHERE ABS(("a" - "mean_a") / NULLIF("stddev_a", 0)) > 3 AND TRUE"""
    )

    # The condition must filter the rows being checked, not just the rows used to compute the stats
    rendered_query = model.render_audit_query(
        builtin.z_score_audit,
        column=exp.to_column("a"),
        threshold=exp.convert(3),
        condition=parse_one("b > 0"),
    )
    assert (
        rendered_query.sql()
        == """WITH "stats" AS (SELECT AVG("a") AS "mean_a", STDDEV("a") AS "stddev_a" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE "b" > 0) SELECT "a" AS "a", ("a" - "mean_a") / NULLIF("stddev_a", 0) AS "z_score" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_1", "stats" AS "stats" WHERE ABS(("a" - "mean_a") / NULLIF("stddev_a", 0)) > 3 AND "b" > 0"""
    )


def test_valid_http_method_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.valid_http_method_audit,
        column=exp.to_column("a"),
    )
    assert (
        rendered_query.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE NOT "a" IN ('GET', 'POST', 'PUT', 'DELETE', 'PATCH', 'HEAD', 'OPTIONS', 'TRACE', 'CONNECT') AND TRUE"""
    )

    rendered_query = model.render_audit_query(
        builtin.valid_http_method_audit,
        column=exp.to_column("a"),
        condition=parse_one("b > 0"),
    )
    assert (
        rendered_query.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE NOT "a" IN ('GET', 'POST', 'PUT', 'DELETE', 'PATCH', 'HEAD', 'OPTIONS', 'TRACE', 'CONNECT') AND "b" > 0"""
    )


def test_builtin_audits_condition_filters_audited_rows():
    import duckdb

    model = create_sql_model(
        "db.test_model",
        parse_one("SELECT region, v, method FROM db.src"),
        kind=FullKind(),
        dialect="duckdb",
    )
    connection = duckdb.connect()
    connection.execute(
        "CREATE SCHEMA db; CREATE TABLE db.test_model AS "
        "SELECT * FROM (VALUES ('us', 10, 'GET'), ('us', 10, 'POST'), ('us', 11, 'PUT'), "
        "('eu', 1000, 'get'), ('eu', 1000, 'post')) AS t(region, v, method)"
    )
    condition = parse_one("region = 'us'", dialect="duckdb")

    z_score_query = model.render_audit_query(
        builtin.z_score_audit,
        column=exp.to_column("v"),
        threshold=exp.convert(1),
        condition=condition,
    )
    # Only the rows matching the condition are compared against the stats computed for them
    assert connection.execute(z_score_query.sql("duckdb")).fetchall() == [
        (11, pytest.approx(1.1547005))
    ]

    valid_http_method_query = model.render_audit_query(
        builtin.valid_http_method_audit,
        column=exp.to_column("method"),
        condition=condition,
    )
    assert connection.execute(valid_http_method_query.sql("duckdb")).fetchall() == []

    connection.close()


def test_standalone_audit(model: Model, assert_exp_eq):
    audit = StandaloneAudit(
        name="test_audit", query=parse_one(f"SELECT * FROM {model.name} WHERE col IS NULL")
    )

    assert audit.depends_on == {model.fqn}

    rendered_query = audit.render_audit_query()
    assert_exp_eq(
        rendered_query, """SELECT * FROM "db"."test_model" AS "test_model" WHERE "col" IS NULL"""
    )

    with pytest.raises(AuditConfigError) as ex:
        StandaloneAudit(name="test_audit", query=parse_one("SELECT 1"), blocking=True)

    assert "Standalone audits cannot be blocking: 'test_audit'." in str(ex.value)


def test_render_definition():
    expressions = parse(
        """
        AUDIT (
            name my_audit,
            dialect spark,
            owner owner_name,
            standalone true,
        );

        @DEF(x, 1);
        CACHE TABLE x AS SELECT 1;
        ADD JAR 's3://my_jar.jar';

        SELECT
            *,
            @test_macro(1),
        FROM
            db.table t1
        WHERE
            col IS NULL
    """
    )

    audit = load_audit(
        expressions,
        macros={"test_macro": Executable(payload="def test_macro(evaluator, v):\n    return v")},
    )

    from sqlmesh.core.dialect import format_model_expressions

    # Should not include the macro implementation.
    assert format_model_expressions(
        audit.render_definition(include_python=False)
    ) == format_model_expressions(expressions)

    # Should include the macro implementation.
    assert "def test_macro(evaluator, v):" in format_model_expressions(audit.render_definition())


def test_render_definition_dbt_node_info():
    node_info = DbtNodeInfo(
        unique_id="test.project.my_audit", name="my_audit", fqn="project.my_audit"
    )

    audit = StandaloneAudit(name="my_audit", dbt_node_info=node_info, query=jinja_query("select 1"))

    assert (
        audit.render_definition()[0].sql(pretty=True)
        == """AUDIT (
  name my_audit,
  dbt_node_info (
    fqn := 'project.my_audit',
    name := 'my_audit',
    unique_id := 'test.project.my_audit'
  ),
  standalone TRUE
)"""
    )


def test_text_diff():
    expressions = parse(
        """
        AUDIT (
            name my_audit,
            dialect spark,
            owner owner_name,
            standalone true,
        );

        SELECT
            *,
            @test_macro(1),
        FROM
            db.table t1
        WHERE
            col IS NULL
    """
    )

    audit = load_audit(
        expressions,
        macros={"test_macro": Executable(payload="def test_macro(evaluator, v):\n    return v")},
    )

    modified_audit = audit.copy()
    modified_audit.name = "my_audit_2"

    assert (
        "\n".join(l.rstrip() for l in audit.text_diff(modified_audit).split("\n"))
        == """---

+++

@@ -1,5 +1,5 @@

 AUDIT (
-  name my_audit,
+  name my_audit_2,
   dialect spark,
   owner owner_name,
   standalone TRUE"""
    )


def test_non_blocking_builtin():
    from sqlmesh.core.audit.builtin import BUILT_IN_AUDITS

    assert BUILT_IN_AUDITS["not_null_non_blocking"].blocking is False
    assert BUILT_IN_AUDITS["not_null_non_blocking"].name == "not_null_non_blocking"
    assert BUILT_IN_AUDITS["not_null"].query == BUILT_IN_AUDITS["not_null_non_blocking"].query


def test_string_length_between_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.string_length_between_audit,
        column=exp.column("x"),
        min_v=1,
        max_v=5,
    )
    assert (
        rendered_query.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE (LENGTH("x") < 1 OR LENGTH("x") > 5) AND TRUE"""
    )


def test_not_constant_audit(model: Model):
    rendered_query = model.render_audit_query(
        builtin.not_constant_audit, column=exp.column("x"), condition=exp.condition("x > 1")
    )
    assert (
        rendered_query.sql()
        == """SELECT 1 AS "1" FROM (SELECT COUNT(DISTINCT "x") AS "t_cardinality" FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE "x" > 1) AS "r" WHERE "r"."t_cardinality" <= 1"""
    )


@pytest.mark.parametrize(
    "non_null_rows, null_rows, threshold, passes",
    [
        (10, 0, 1, True),
        (9, 1, 1, False),
        (8, 2, 0.8, True),
        (7, 3, 0.8, False),
        (0, 10, 0, True),
        (0, 0, 0.8, True),
    ],
)
def test_not_null_proportion_audit(
    non_null_rows: int, null_rows: int, threshold: float, passes: bool
):
    import duckdb

    model = create_sql_model(
        "db.test_model", parse_one("SELECT x FROM db.src"), kind=FullKind(), dialect="duckdb"
    )
    rendered_query = model.render_audit_query(
        builtin.not_null_proportion_audit,
        column=exp.column("x"),
        threshold=exp.convert(threshold),
    )

    connection = duckdb.connect()
    connection.execute("CREATE SCHEMA db; CREATE TABLE db.test_model (x INT)")
    if non_null_rows or null_rows:
        connection.execute(
            "INSERT INTO db.test_model "
            f"SELECT CASE WHEN i < {non_null_rows} THEN i END FROM range({non_null_rows + null_rows}) AS t(i)"
        )

    # threshold is the minimum proportion of non-NULL values; the audit returns a row when it fails
    assert (connection.execute(rendered_query.sql("duckdb")).fetchall() == []) == passes
    connection.close()


def test_valid_uuid_audit(model: Model):
    import duckdb

    rendered_query = model.render_audit_query(builtin.valid_uuid_audit, column=exp.column("a"))
    assert (
        rendered_query.sql()
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE NOT REGEXP_LIKE(LOWER("a"), '^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$') AND TRUE"""
    )

    valid = [
        "6ba7b810-9dad-11d1-80b4-00c04fd430c8",  # v1
        "000003e8-2363-21ef-b200-325096b39f47",  # v2
        "5df41881-3aed-3515-88a7-2f4a814cf09e",  # v3
        "919108F7-52D1-4320-9BAC-F847DB4148A8",  # v4, upper case
        "2ed6657d-e927-568b-95e1-2665a8aea6a2",  # v5
        "1ec9414c-232a-6b00-b3c8-9f6bdeced846",  # v6
        "017f22e2-79b0-7cc3-98c4-dc0c0c07398f",  # v7
        "2489e9ad-2ee2-8e00-8ec9-32d5f69181c0",  # v8
    ]
    invalid = [
        "017f22e2-79b0-9cc3-98c4-dc0c0c07398f",  # unknown version
        "017f22e2-79b0-7cc3-c8c4-dc0c0c07398f",  # non-RFC variant
        "017f22e279b07cc398c4dc0c0c07398f",  # no hyphens
        "not-a-uuid",
    ]

    connection = duckdb.connect()
    connection.execute("CREATE SCHEMA db")
    connection.execute("CREATE TABLE db.test_model (a TEXT, b INT, ds TEXT)")
    connection.executemany(
        "INSERT INTO db.test_model VALUES (?, 1, '1970-01-01')",
        [[value] for value in valid + invalid + [None]],
    )

    failing_rows = connection.execute(rendered_query.sql(dialect="duckdb")).fetchall()
    assert sorted(row[0] for row in failing_rows) == sorted(invalid)


def test_condition_with_macro_var(model: Model):
    rendered_query = model.render_audit_query(
        builtin.not_null_audit,
        columns=[exp.column("x")],
        condition=exp.condition("dt BETWEEN @start_dt AND @end_dt"),
    )
    assert (
        rendered_query.sql(dialect="duckdb")
        == """SELECT * FROM (SELECT * FROM "db"."test_model" AS "test_model" WHERE "ds" BETWEEN '1970-01-01' AND '1970-01-01') AS "_0" WHERE "x" IS NULL AND "dt" BETWEEN CAST('1970-01-01 00:00:00+00:00' AS TIMESTAMPTZ) AND CAST('1970-01-01 23:59:59.999999+00:00' AS TIMESTAMPTZ)"""
    )


def test_variables(assert_exp_eq):
    expressions = parse(
        """
        Audit (
            name my_audit,
            dialect bigquery,
            standalone true,
        );

        SELECT
            *
        FROM
            db.table
        WHERE
            col = @VAR('test_var')
    """
    )

    audit = load_audit(
        expressions,
        path="/path/to/audit",
        dialect="bigquery",
        variables={"test_var": "test_val", "test_var_unused": "unused_val"},
    )
    assert audit.python_env[c.SQLMESH_VARS] == Executable.value({"test_var": "test_val"})
    assert (
        audit.render_audit_query().sql(dialect="bigquery")
        == "SELECT * FROM `db`.`table` AS `table` WHERE `col` = 'test_val'"
    )


def test_load_inline_audits(assert_exp_eq):
    expressions = parse(
        """
        MODEL (
            name db.table,
            dialect spark,
            audits(does_not_exceed_threshold, assert_positive_id)
        );

        SELECT id FROM tbl;

        AUDIT (
        name does_not_exceed_threshold,
        );
        SELECT * FROM @this_model
        WHERE @column >= @threshold;

        AUDIT (
        name assert_positive_id,
        );
        SELECT *
        FROM @this_model
        WHERE
        id < 0;
    """
    )

    model = load_sql_based_model(expressions)
    assert len(model.audits) == 2
    assert len(model.audits_with_args) == 2
    assert isinstance(model.audit_definitions["assert_positive_id"], ModelAudit)
    assert isinstance(model.audit_definitions["does_not_exceed_threshold"], ModelAudit)


def test_model_inline_audits(sushi_context: Context):
    model_name = "sushi.waiter_names"
    expected_query = 'SELECT * FROM (SELECT * FROM "memory"."sushi"."waiter_names" AS "waiter_names") AS "_0" WHERE "id" < 0'
    model = sushi_context.get_snapshot(model_name, raise_if_missing=True).node

    assert isinstance(model, SeedModel)
    assert len(model.audit_definitions) == 3
    assert isinstance(model.audit_definitions["assert_valid_name"], ModelAudit)
    model.render_audit_query(model.audit_definitions["assert_positive_id"]).sql() == expected_query


def test_audit_query_normalization():
    model = create_sql_model(
        "db.test_model",
        parse_one("SELECT a, b, ds"),
        kind=FullKind(),
        dialect="snowflake",
    )
    rendered_audit_query = model.render_audit_query(
        builtin.not_null_audit,
        columns=[exp.to_column("a")],
    )
    assert (
        rendered_audit_query.sql("snowflake")
        == """SELECT * FROM "DB"."TEST_MODEL" AS "TEST_MODEL" WHERE "A" IS NULL AND TRUE"""
    )


def test_rendered_diff():
    audit1 = StandaloneAudit(
        name="test_audit", query=parse_one("SELECT * FROM 'test' WHERE @AND(TRUE, NULL) > 2")
    )

    audit2 = StandaloneAudit(
        name="test_audit", query=parse_one("SELECT * FROM 'test' WHERE @OR(FALSE, NULL) > 2")
    )

    assert """@@ -6,4 +6,4 @@

   *
 FROM "test" AS "test"
 WHERE
-  TRUE > 2
+  FALSE > 2""" in audit1.text_diff(audit2, rendered=True)


def test_multiple_audits_with_same_name():
    expressions = parse(
        """
        MODEL (
            name db.table,
            dialect spark,
            audits(
                does_not_exceed_threshold(column := id, threshold := 1000),
                does_not_exceed_threshold(column := price, threshold := 100),
                does_not_exceed_threshold(column := price, threshold := 100)
            )
        );

        SELECT id, price FROM tbl;

        AUDIT (
            name does_not_exceed_threshold,
        );
        SELECT * FROM @this_model
        WHERE @column >= @threshold;
        """
    )
    model = load_sql_based_model(expressions)
    assert len(model.audits) == 3
    assert len(model.audits_with_args) == 3
    assert len(model.audit_definitions) == 1

    # Testing that audit names are identical
    assert model.audits[0][0] == model.audits[1][0] == model.audits[2][0]

    # Testing that audit arguments are different for first and second audit
    assert model.audits[0][1] != model.audits[1][1]

    # Testing that audit arguments are identical for second and third audit
    # This establishes that identical audits are preserved
    assert model.audits[1][1] == model.audits[2][1]


def test_default_audits_included_when_no_model_audits():
    expressions = parse("""
    MODEL (
        name test.basic_model
    );
    SELECT 1 as id, 'test' as name;
    """)

    model_defaults = ModelDefaultsConfig(
        dialect="duckdb", audits=["not_null(columns := ['id'])", "unique_values(columns := ['id'])"]
    )
    model = load_sql_based_model(expressions, defaults=model_defaults.dict())

    assert len(model.audits) == 2
    audit_names = [audit[0] for audit in model.audits]
    assert "not_null" in audit_names
    assert "unique_values" in audit_names

    # Verify arguments are preserved
    for audit_name, audit_args in model.audits:
        if audit_name == "not_null":
            assert "columns" in audit_args
            assert audit_args["columns"].expressions[0].this == "id"
        elif audit_name == "unique_values":
            assert "columns" in audit_args
            assert audit_args["columns"].expressions[0].this == "id"

    for audit_name, audit_args in model.audits_with_args:
        if audit_name == "not_null":
            assert "columns" in audit_args
            assert audit_args["columns"].expressions[0].this == "id"
        elif audit_name == "unique_values":
            assert "columns" in audit_args
            assert audit_args["columns"].expressions[0].this == "id"


def test_model_defaults_audits_with_same_name():
    expressions = parse(
        """
        MODEL (
            name db.table,
            dialect spark,
            audits(
                does_not_exceed_threshold(column := id, threshold := 1000),
                does_not_exceed_threshold(column := price, threshold := 100),
                unique_values(columns := ['id'])
            )
        );

        SELECT id, price FROM tbl;

        AUDIT (
            name does_not_exceed_threshold,
        );
        SELECT * FROM @this_model
        WHERE @column >= @threshold;
        """
    )

    model_defaults = ModelDefaultsConfig(
        dialect="duckdb",
        audits=[
            "does_not_exceed_threshold(column := price, threshold := 33)",
            "does_not_exceed_threshold(column := id, threshold := 65)",
            "not_null(columns := ['id'])",
        ],
    )
    model = load_sql_based_model(expressions, defaults=model_defaults.dict())
    assert len(model.audits) == 6
    assert len(model.audits_with_args) == 6
    assert len(model.audit_definitions) == 1

    expected_audits = [
        (
            "does_not_exceed_threshold",
            {"column": exp.column("price"), "threshold": exp.Literal.number(33)},
        ),
        (
            "does_not_exceed_threshold",
            {"column": exp.column("id"), "threshold": exp.Literal.number(65)},
        ),
        ("not_null", {"columns": exp.convert(["id"])}),
        (
            "does_not_exceed_threshold",
            {"column": exp.column("id"), "threshold": exp.Literal.number(1000)},
        ),
        (
            "does_not_exceed_threshold",
            {"column": exp.column("price"), "threshold": exp.Literal.number(100)},
        ),
        ("unique_values", {"columns": exp.convert(["id"])}),
    ]

    for (actual_name, actual_args), (expected_name, expected_args) in zip(
        model.audits, expected_audits
    ):
        # Validate the audit names are preserved
        assert actual_name == expected_name
        for key in expected_args:
            # comparing sql representaion is easier
            assert actual_args[key].sql() == expected_args[key].sql()

    # Validate audits with args as well along with their arguments
    for (actual_audit, actual_args), (expected_name, expected_args) in zip(
        model.audits_with_args, expected_audits
    ):
        assert actual_audit.name == expected_name
        for key in expected_args:
            assert actual_args[key].sql() == expected_args[key].sql()


def test_audit_formatting_flag_serde():
    expressions = parse(
        """
        AUDIT (
            name my_audit,
            dialect bigquery,
            formatting false,
        );

        SELECT * FROM db.table WHERE col = @VAR('test_var')
    """
    )

    audit = load_audit(
        expressions,
        path="/path/to/audit",
        dialect="bigquery",
        variables={"test_var": "test_val", "test_var_unused": "unused_val"},
    )

    audit_json = audit.json()

    assert "formatting" not in json.loads(audit_json)

    deserialized_audit = ModelAudit.parse_raw(audit_json)
    assert deserialized_audit.dict() == audit.dict()


def _load_standalone_audit_with_macros(
    macros: str,
    query_body: str,
    package_macros: t.Optional[t.Dict[str, str]] = None,
    global_objs: t.Optional[t.Dict[str, t.Any]] = None,
) -> StandaloneAudit:
    expressions = parse(
        f"""
        AUDIT (
            name my_audit,
            standalone true,
        );

        JINJA_QUERY_BEGIN;
        {query_body}
        JINJA_END;
    """
    )
    jinja_macros = JinjaMacroRegistry(global_objs=global_objs or {})
    jinja_macros.add_macros(MacroExtractor().extract(macros))
    for package, package_source in (package_macros or {}).items():
        jinja_macros.add_macros(MacroExtractor().extract(package_source), package=package)
    audit = load_audit(expressions, jinja_macros=jinja_macros)
    assert isinstance(audit, StandaloneAudit)
    return audit


def test_standalone_audit_metadata_hash_includes_referenced_jinja_macros():
    query = "SELECT * FROM db.tbl WHERE id <> {{ jone() }}"
    unused = "{% macro unused() %}x{% endmacro %}"

    audit_1 = _load_standalone_audit_with_macros(
        "{% macro jone() %}1{% endmacro %}" + unused, query
    )
    audit_1_again = _load_standalone_audit_with_macros(
        "{% macro jone() %}1{% endmacro %}" + unused, query
    )
    audit_2 = _load_standalone_audit_with_macros(
        "{% macro jone() %}2{% endmacro %}" + unused, query
    )

    assert audit_1.metadata_hash == audit_1_again.metadata_hash
    assert audit_1.metadata_hash != audit_2.metadata_hash


def test_standalone_audit_metadata_hash_ignores_unreferenced_jinja_macros():
    query = "SELECT * FROM db.tbl WHERE id <> {{ jone() }}"
    jone = "{% macro jone() %}1{% endmacro %}"

    audit_1 = _load_standalone_audit_with_macros(
        jone + "{% macro unused() %}x{% endmacro %}", query
    )
    audit_2 = _load_standalone_audit_with_macros(
        jone + "{% macro unused() %}y{% endmacro %}", query
    )

    assert "unused" not in audit_1.jinja_macros.root_macros
    assert audit_1.metadata_hash == audit_2.metadata_hash


def test_standalone_audit_metadata_hash_unchanged_without_jinja_macros():
    audit = load_audit(
        parse(
            """
            AUDIT (
                name my_audit,
                owner owner_name,
                standalone true,
            );

            SELECT * FROM db.tbl WHERE id IS NULL
            """
        )
    )
    assert isinstance(audit, StandaloneAudit)
    assert not audit.jinja_macros.root_macros and not audit.jinja_macros.packages

    # This literal must match the value computed on main before Jinja macros were hashed, so that
    # audits without Jinja macros are not rehashed (and thus not re-versioned) on upgrade.
    assert audit.metadata_hash == "3234547564"


def test_standalone_audit_metadata_hash_ignores_global_objs_without_macros():
    query = "SELECT * FROM db.tbl WHERE id IS NULL"
    no_macros = ""

    empty = _load_standalone_audit_with_macros(no_macros, query)
    with_globals = _load_standalone_audit_with_macros(
        no_macros, query, global_objs={"refs": {"a": {"name": "a"}}, "vars": {"v": 1}}
    )

    assert with_globals.jinja_macros.global_objs
    assert not with_globals.jinja_macros.root_macros and not with_globals.jinja_macros.packages
    assert with_globals.metadata_hash == empty.metadata_hash
    # Must match the value computed on main, see the test above.
    assert empty.metadata_hash == "435209792"


def test_standalone_audit_metadata_hash_with_date_var():
    from datetime import date

    # dbt loads an unquoted YAML date as a `date` object, which `json.dumps` can't serialize.
    audit = _load_standalone_audit_with_macros(
        "{% macro jone() %}1{% endmacro %}",
        "SELECT * FROM db.tbl WHERE id <> {{ jone() }}",
        global_objs={"vars": {"cutoff": date(2024, 1, 2)}},
    )

    assert audit.metadata_hash


def test_standalone_audit_metadata_hash_includes_referenced_package_macros():
    query = "SELECT * FROM db.tbl WHERE id <> {{ pkg.jone() }}"

    def load(body: str) -> StandaloneAudit:
        return _load_standalone_audit_with_macros(
            "", query, package_macros={"pkg": "{% macro jone() %}" + body + "{% endmacro %}"}
        )

    audit_1, audit_1_again, audit_2 = load("1"), load("1"), load("2")

    assert "pkg" in audit_1.jinja_macros.packages
    assert not audit_1.jinja_macros.root_macros
    assert audit_1.metadata_hash == audit_1_again.metadata_hash
    assert audit_1.metadata_hash != audit_2.metadata_hash


def test_standalone_audit_metadata_hash_ignores_attribute_only_jinja():
    # `{{ target.name }}` reads an attribute and calls no macro, but trimming still leaves an empty
    # `target` package in the registry. The hash must match the value computed on main before
    # Jinja macros were hashed, so that such audits are not rehashed on upgrade.
    audit = _load_standalone_audit_with_macros(
        "", "SELECT * FROM db.tbl WHERE name = '{{ target.name }}'"
    )
    assert audit.jinja_macros.packages == {"target": {}}
    assert not audit.jinja_macros.root_macros

    assert audit.metadata_hash == "3822507146"


def test_load_standalone_audit_with_quoted_jinja_macro_arg():
    expressions = parse(
        """
        Audit (
            name my_quoted_jinja_audit,
            standalone true,
        );
        JINJA_QUERY_BEGIN;
        SELECT * FROM db.table WHERE {{ some_check('literal_arg') }}
        JINJA_END;
        """
    )

    audit = load_audit(expressions, path="/path/to/audit", dialect="duckdb")
    assert isinstance(audit, StandaloneAudit)
    assert audit.name == "my_quoted_jinja_audit"


@pytest.mark.parametrize("uses_env_variables", [False, True])
@pytest.mark.parametrize("standalone", [False, True])
def test_audit_default_named_environment_start_is_preserved(standalone, uses_env_variables):
    extra = " AND @this_env <> 'x' AND @env_start_ds <> 'y'" if uses_env_variables else ""
    audit = load_audit(
        parse(
            f"""
            AUDIT (
                name my_audit,
                {"standalone true," if standalone else ""}
                defaults (environment_start = '2024-01-01')
            );

            SELECT * FROM {"db.tbl" if standalone else "@this_model"}
            WHERE ds >= @environment_start{extra}
            """
        ),
        path="/path/to/audit",
        dialect="duckdb",
    )
    model = SqlModel(
        name="db.tbl",
        query=parse_one("SELECT 1 AS id, '2024-01-01' AS ds"),
        audit_definitions={} if standalone else {audit.name: audit},
    )

    queries = [audit.render_audit_query()] if standalone else [model.render_audit_query(audit)]
    # An argument supplied at the use site (a render kwarg) overrides the default, as before
    queries.append(
        audit.render_audit_query(environment_start=exp.Literal.string("2025-02-02"))
        if standalone
        else model.render_audit_query(audit, environment_start=exp.Literal.string("2025-02-02"))
    )
    assert "\"ds\" >= '2024-01-01'" in queries[0].sql("duckdb")
    assert "\"ds\" >= '2025-02-02'" in queries[1].sql("duckdb")
    if uses_env_variables:
        assert "'prod' <> 'x'" in queries[0].sql("duckdb")
        assert "'1970-01-01' <> 'y'" in queries[0].sql("duckdb")


@pytest.mark.parametrize("standalone", [False, True])
def test_audit_default_named_this_env_is_not_overwritten_by_fallback(standalone):
    audit = load_audit(
        parse(
            f"""
            AUDIT (
                name my_audit,
                {"standalone true," if standalone else ""}
                defaults (this_env = 'mine')
            );

            SELECT * FROM {"db.tbl" if standalone else "@this_model"} WHERE @this_env = 'never'
            """
        ),
        path="/path/to/audit",
        dialect="duckdb",
    )
    model = SqlModel(
        name="db.tbl",
        query=parse_one("SELECT 1 AS id"),
        audit_definitions={} if standalone else {audit.name: audit},
    )

    query = audit.render_audit_query() if standalone else model.render_audit_query(audit)
    assert "'mine' = 'never'" in query.sql("duckdb")

    def render(**kwargs):
        return (
            audit.render_audit_query(**kwargs)
            if standalone
            else model.render_audit_query(audit, **kwargs)
        ).sql("duckdb")

    # The environment name provided by the scheduler doesn't override the audit's own default
    environment = {c.ENVIRONMENT_NAME_KWARG: "dev_x"}
    assert "'mine' = 'never'" in render(**environment)

    # An argument supplied at the use site overrides the default, as before
    assert "'theirs' = 'never'" in render(this_env=exp.Literal.string("theirs"), **environment)

    # Without a default or argument of its own, the audit sees the environment name
    audit.defaults.pop("this_env")
    assert "'dev_x' = 'never'" in render(**environment)


def test_standalone_audit_description_is_not_checked():
    # The check that rejects silently blanked descriptions (#6289) applies to models only, so a
    # standalone audit keeps the previous conversion.
    audit = load_audit(
        parse(
            "AUDIT (name a, standalone TRUE, dialect bigquery, "
            "description 'first half' 'second half'); SELECT 1",
            default_dialect="bigquery",
        ),
        dialect="bigquery",
    )
    assert isinstance(audit, StandaloneAudit)
    assert audit.description == ""
