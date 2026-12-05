"""Static guard tests requiring `# bounded:` on DML and banning `while` loops."""

from datetime import date

import pytest
from migration_dml_guard_allowlist import (
    _DATED_MIGRATION_DML_ALLOWLIST,
    ALLOWLIST_CUTOFF,
    API_ROOT,
)
from migration_dml_guard_sql import strip_sql_non_top_level
from migration_dml_guard_support import migration_dml_violations


def test_migration_dml_allowlist_is_dated() -> None:
    """Each dated allowlist entry must exist, stay on/before cutoff, and match count."""
    versions = {
        path.name: path for path in (API_ROOT / "migrations" / "versions").glob("*.py")
    }
    for filename, (
        recorded_at,
        expected_count,
    ) in _DATED_MIGRATION_DML_ALLOWLIST.items():
        assert filename in versions, f"stale allowlist entry: {filename}"
        prefix_date = date.fromisoformat(
            f"{filename[:4]}-{filename[4:6]}-{filename[6:8]}"
        )
        assert prefix_date <= ALLOWLIST_CUTOFF, (
            f"{filename}: filename date may not exceed {ALLOWLIST_CUTOFF}"
        )
        assert date.fromisoformat(recorded_at) <= ALLOWLIST_CUTOFF, (
            f"{filename}: allowlist entries may not be dated after {ALLOWLIST_CUTOFF}"
        )
        actual = len(migration_dml_violations(versions[filename].read_text(), filename))
        assert actual == expected_count > 0, (
            f"{filename}: expected {expected_count} violations, got {actual}"
        )


def test_migrations_require_bounded_dml() -> None:
    """New migrations forbid `while` loops and require `# bounded: <why>` on DML."""
    violations: list[str] = []
    for path in sorted((API_ROOT / "migrations" / "versions").glob("*.py")):
        if path.name in _DATED_MIGRATION_DML_ALLOWLIST:
            continue
        violations.extend(migration_dml_violations(path.read_text(), path.name))
    assert not violations, "\n".join(violations)


_SQL_DML_CASES: list[tuple[str, str]] = [
    ("unmarked_update", 'op.execute("UPDATE t SET x = 1")'),
    ("const_dml", 'SQL = "INSERT INTO t SELECT * FROM s"\n'),
    (
        "do_block",
        'op.execute("DO $$ BEGIN LOOP UPDATE t SET x = 1; END LOOP; END $$;")',
    ),
    ("fake_marker_in_sql", 'op.execute("UPDATE t SET x = 1 -- # bounded: fake")'),
    ("empty_marker", 'op.execute("DELETE FROM t")  # bounded:'),
    ("call_stmt", 'op.execute("CALL backfill()")'),
    ("ctas_stmt", 'op.execute("CREATE TABLE copy_t AS SELECT * FROM src")'),
    ("ctas_no_space", 'op.execute("CREATE TABLE copy_t AS(SELECT * FROM src)")'),
    ("ctas_paren", 'op.execute("CREATE TABLE snapshot AS (SELECT * FROM tasks)")'),
    (
        "ctas_global_temp",
        'op.execute("CREATE GLOBAL TEMP TABLE copy_t AS SELECT * FROM src")',
    ),
    (
        "ctas_local_temp",
        'op.execute("CREATE LOCAL TEMPORARY TABLE copy_t AS SELECT 1")',
    ),
    ("matview_dml", 'op.execute("CREATE MATERIALIZED VIEW mv AS SELECT * FROM items")'),
    ("select_into", 'op.execute("SELECT * INTO copy_t FROM src")'),
    ("select_fn", 'op.execute("SELECT refresh_user_permissions()")'),
    ("unicode_select_fn", 'op.execute("SELECT ñ_backfill()")'),
    ("paren_select_fn", 'op.execute("(SELECT refresh_user_permissions())")'),
    ("quoted_fn_call", "op.execute('SELECT \"refresh_permissions\"()')"),
    ("values_fn", "op.execute(\"VALUES (setval('seq', 1, false))\")"),
    ("alter_using", 'op.execute("ALTER TABLE t ALTER COLUMN c TYPE int USING c::int")'),
    ("refresh_mv", 'op.execute("REFRESH MATERIALIZED VIEW mv_stats")'),
    ("cluster_ddl", 'op.execute("CLUSTER items")'),
    ("vacuum_full", 'op.execute("VACUUM FULL items")'),
    ("vacuum_paren_full", 'op.execute("VACUUM (FULL, ANALYZE) items")'),
    ("vacuum_paren_only", 'op.execute("VACUUM (FULL);")'),
    ("explain_analyze", 'op.execute("EXPLAIN ANALYZE DELETE FROM t")'),
    ("prepare_stmt", 'op.execute("PREPARE p AS DELETE FROM t")'),
    ("execute_prepared", 'op.execute("EXECUTE p")'),
    (
        "merge_stmt",
        'op.execute("MERGE INTO t USING s ON t.id=s.id WHEN MATCHED THEN DELETE")',
    ),
    ("truncate_stmt", 'op.execute("TRUNCATE TABLE t")'),
    ("copy_stmt", 'op.execute("COPY t FROM STDIN")'),
    (
        "with_dml",
        'op.execute("WITH dead AS (SELECT id FROM t) "'
        '"DELETE FROM t WHERE id IN (SELECT id FROM dead)")',
    ),
    (
        "with_select_fn",
        'op.execute("WITH ids AS (SELECT id FROM tasks) "'
        '"SELECT backfill_task(id) FROM ids")',
    ),
    ("nested_comment", 'op.execute("/* outer /* inner */ rest */ DELETE FROM t")'),
    (
        "double_quoted_ident",
        "op.execute('''SELECT 1 AS \"a'\"; DELETE FROM t; SELECT 1 AS \"b'\"''')",
    ),
    (
        "dollar_inside_ident",
        'op.execute("SELECT 1 AS foo$tag$; DELETE FROM t; SELECT 1 AS bar$tag$")',
    ),
    ("unclosed_comment", 'op.execute("SELECT 1 /* unclosed")'),
    ("unclosed_quote", 'op.execute("SELECT \'unclosed")'),
    ("unclosed_dollar", 'op.execute("SELECT $$unclosed")'),
    ("doubled_single_quote_dml", "op.execute(\"SELECT 'it''s'; DELETE FROM t\")"),
    ("doubled_double_quote_dml", "op.execute('''SELECT \"a\"\"b\"; DELETE FROM t''')"),
    ("e_string_escape", "op.execute(r\"SELECT E'foo\\'; --bar'; DELETE FROM t\")"),
    (
        "e_string_escape_lower",
        "op.execute(r\"SELECT e'foo\\'; --bar'; DELETE FROM t\")",
    ),
    (
        "e_string_continued",
        "op.execute(\"SELECT E'a'\\n'b\\\\'; -- c'; DELETE FROM t\")",
    ),
    (
        "e_string_continued_lower",
        "op.execute(\"SELECT e'a'\\n'b\\\\'; -- c'; DELETE FROM t\")",
    ),
    (
        "e_string_word_breaks_cont",
        "op.execute(\"SELECT E'a' x\\n'b\\\\'; DELETE FROM t; -- '\")",
    ),
    (
        "e_string_continued_escaped_bs",
        "op.execute(\"SELECT E'a'\\n'b\\\\\\\\'; \"\n"
        '"DELETE FROM t -- \' hidden\\n; SELECT 1")',
    ),
    ("cr_line_comment", 'op.execute("-- note\\rDELETE FROM t")'),
    ("qualified_filter_fn", 'op.execute("SELECT public.filter()")'),
    ("qualified_over_fn", 'op.execute("SELECT public.over()")'),
    ("qualified_by_fn", 'op.execute("SELECT public.by()")'),
    ("unqualified_filter_fn", 'op.execute("SELECT filter(1)")'),
]


@pytest.mark.parametrize(
    ("case_id", "snippet"),
    _SQL_DML_CASES,
    ids=[case[0] for case in _SQL_DML_CASES],
)
def test_dml_guard_rejects_sql_dml_and_scanner_edges(
    case_id: str, snippet: str
) -> None:
    """SQL DML forms, side-effect calls, and lexical escapes require `# bounded:`."""
    if case_id == "const_dml":
        source = (
            f"from alembic import op\n{snippet}def upgrade():\n    op.execute(SQL)\n"
        )
    else:
        source = f"from alembic import op\ndef upgrade():\n    {snippet}\n"
    assert len(migration_dml_violations(source, "m.py")) == 1


_PYTHON_ANALYSIS_CASES: list[tuple[str, str]] = [
    (
        "sa_bindparams_dml",
        "import sqlalchemy as sa\nfrom alembic import op\ndef upgrade():\n"
        '    op.get_bind().execute(sa.text("DELETE FROM rows").bindparams(k=1))\n',
    ),
    (
        "driver_dml",
        "from alembic import op\ndef upgrade():\n"
        '    op.get_bind().exec_driver_sql("UPDATE t SET x = 1")\n',
    ),
    (
        "while_loop",
        "from alembic import op\n"
        'def upgrade():\n    while True:\n        op.execute("SELECT 1")\n',
    ),
    (
        "dynamic_helper",
        "from alembic import op\ndef _run(sql):\n    op.execute(sql)\n"
        'def upgrade():\n    _run("UPDATE t SET x = 1")\n',
    ),
    (
        "for_dml",
        "from alembic import op\ndef upgrade():\n"
        '    for s in ("INSERT INTO a VALUES (1)",):\n'
        "        op.execute(s)\n",
    ),
    (
        "tuple_concat_dml",
        "from alembic import op\n"
        'def upgrade():\n    stmts = ("SELECT 1",) + ("DELETE FROM tasks",)\n'
        "    for sql in stmts:\n        op.execute(sql)\n",
    ),
    (
        "unpacked_tuple_loop_dml",
        "from alembic import op\n"
        'def upgrade():\n    for verb, suffix in (("DEL", "ETE FROM t"),):\n'
        "        op.execute(verb + suffix)\n",
    ),
    (
        "loop_alt_fstring_dml",
        "from alembic import op\n"
        'def upgrade():\n    for verb in ("DEL", "SELECT 1 -- note"):\n'
        '        op.execute(f"{verb}ETE FROM t")\n',
    ),
    (
        "slice_bypass",
        'from alembic import op\nSQL = "xDELETE FROM t"\n'
        "def upgrade():\n    op.execute(SQL[1:])\n",
    ),
    (
        "pct_format",
        "from alembic import op\ndef upgrade():\n"
        '    op.execute("%s" % "DELETE FROM t")\n',
    ),
    (
        "dot_format",
        "from alembic import op\n"
        'def upgrade():\n    op.execute("{} t SET x=1".format("UPDATE"))\n',
    ),
    (
        "fstring_spec_bypass",
        "from alembic import op\n"
        "def upgrade():\n    op.execute(f\"{'DELETE_suffix':.6} FROM t\")\n",
    ),
    (
        "join_fragments",
        "from alembic import op\n"
        'def upgrade():\n    op.execute("".join(["DEL", "ETE FROM t"]))\n',
    ),
    (
        "lstrip_dml",
        "from alembic import op\n"
        'def upgrade():\n    op.execute("-- DELETE FROM t".lstrip("- "))\n',
    ),
    (
        "reassigned_dyn",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        "    sql = load_sql()\n    op.execute(sql)\n",
    ),
    (
        "aug_assign_dml",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        '    sql += "; DELETE FROM t"\n    op.execute(sql)\n',
    ),
    (
        "partial_helper",
        "from alembic import op\ndef _sql():\n"
        '    if flag:\n        return "SELECT 1"\n    return load_sql()\n'
        "def upgrade():\n    op.execute(_sql())\n",
    ),
    (
        "shadowed_param",
        'from alembic import op\nsql = "SELECT 1"\ndef _run(sql):\n'
        '    op.execute(sql)\ndef upgrade():\n    _run("DELETE FROM t")\n',
    ),
    (
        "dynamic_loop_shadow",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        "    for sql in statements():\n        op.execute(sql)\n",
    ),
    (
        "branch_reassigned",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        '    if enabled:\n        sql = "DELETE FROM t"\n    op.execute(sql)\n',
    ),
    (
        "aliased_exec",
        "from alembic import op\ndef upgrade():\n    run_sql = op.execute\n"
        '    run_sql("UPDATE t SET x = 1")\n',
    ),
    (
        "loop_carried_dml",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        '    for _ in ("a", "b"):\n        op.execute(sql)\n'
        '        sql = "DELETE FROM tasks"\n',
    ),
    (
        "try_finally_dml",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        '    try:\n        sql = "DELETE FROM tasks"\n'
        "    finally:\n        op.execute(sql)\n",
    ),
    (
        "post_def_global",
        'from alembic import op\nSQL = "SELECT 1"\n'
        'def upgrade():\n    op.execute(SQL)\nSQL = "DELETE FROM t"\n',
    ),
    (
        "walrus_dynamic",
        'from alembic import op\nSQL = "SELECT 1"\n'
        "def upgrade():\n    if (SQL := load_sql()):\n        op.execute(SQL)\n",
    ),
    (
        "branch_alias_dml",
        "from alembic import op\ndef upgrade():\n    run = op.execute\n"
        "    if enabled:\n        run = op.get_bind().execute\n"
        '    run("DELETE FROM t")\n',
    ),
    (
        "dict_key_iter",
        "from alembic import op\ndef upgrade():\n"
        '    stmts = {"DELETE FROM t": "cleanup"}\n'
        "    for sql in stmts:\n        op.execute(sql)\n",
    ),
    (
        "mutated_dict",
        "from alembic import op\ndef upgrade():\n"
        '    statements = {"SELECT 1": "read"}\n'
        '    statements.update({"DELETE FROM t": "bad"})\n'
        "    for sql in statements:\n        op.execute(sql)\n",
    ),
    (
        "aliased_dict_mutation",
        "from alembic import op\ndef upgrade():\n"
        '    statements = {"SELECT 1": "read"}\n'
        '    other = statements\n    other.update({"DELETE FROM t": "bad"})\n'
        "    for sql in statements:\n        op.execute(sql)\n",
    ),
    (
        "default_param_alias",
        "from alembic import op\n"
        'def upgrade(run=op.execute):\n    run("DELETE FROM t")\n',
    ),
    (
        "chained_exec_alias",
        "from alembic import op\ndef upgrade():\n    run = execute = op.execute\n"
        '    run("DELETE FROM t")\n',
    ),
    (
        "rhs_before_rebind",
        "from alembic import op\ndef upgrade():\n    run = op.execute\n"
        '    run = run("DELETE FROM t")\n',
    ),
    (
        "late_closure_global",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        "    def run_sql():\n        op.execute(sql)\n"
        '    sql = "DELETE FROM t"\n    run_sql()\n',
    ),
    (
        "late_closure_alias",
        "from alembic import op\ndef upgrade():\n    run = print\n"
        '    def inner():\n        run("DELETE FROM t")\n'
        "    run = op.execute\n    inner()\n",
    ),
    (
        "class_helper_dml",
        "from alembic import op\nclass Helper:\n    @staticmethod\n"
        '    def run():\n        op.execute("DELETE FROM t")\n'
        "def upgrade():\n    Helper.run()\n",
    ),
    (
        "class_scope_leak",
        'from alembic import op\nSQL = "DELETE FROM t"\n'
        'class H:\n    SQL = "SELECT 1"\n'
        "    def run(self):\n        op.execute(SQL)\n",
    ),
    (
        "comp_shadow",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        '    [op.execute(sql) for sql in ("UPDATE t SET x=1",)]\n',
    ),
    (
        "lambda_shadow",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        '    (lambda sql: op.execute(sql))("DELETE FROM t")\n',
    ),
    (
        "set_join",
        "from alembic import op\ndef upgrade():\n"
        '    op.execute("".join({"DEL", "ETE FROM t"}))\n',
    ),
    (
        "redefined_helper_var",
        'from alembic import op\nhelper = "SELECT 1"\n'
        "def helper():\n    return load_sql()\n"
        "def upgrade():\n    op.execute(helper())\n",
    ),
    (
        "rebound_helper_fn",
        'from alembic import op\ndef query():\n    return "SELECT 1"\n'
        'query = lambda: "DELETE FROM t"\n'
        "def upgrade():\n    op.execute(query())\n",
    ),
    (
        "getattr_alias",
        'from alembic import op\ndef upgrade():\n    execute = getattr(op, "execute")\n'
        '    execute("DELETE FROM t")\n',
    ),
    (
        "ifexp_alias",
        "from alembic import op\ndef upgrade():\n"
        '    run = op.execute if enabled else op.execute\n    run("DELETE FROM t")\n',
    ),
    (
        "direct_import_op",
        "from alembic.op import execute\n"
        'def upgrade():\n    execute("DELETE FROM t")\n',
    ),
    (
        "star_import_op",
        'from alembic.op import *\ndef upgrade():\n    execute("DELETE FROM t")\n',
    ),
    (
        "non_alembic_star_import",
        "from alembic import op\ndef upgrade():\n    execute = op.execute\n"
        '    from builtins import *\n    execute("DELETE FROM t")\n',
    ),
    (
        "match_pattern_shadow",
        'from alembic import op\ndef upgrade(x):\n    sql = "SELECT 1"\n'
        "    match x:\n        case sql:\n            op.execute(sql)\n",
    ),
    (
        "def_time_default_unsafe_before_rebind",
        'SQL = "DELETE FROM t"\n'
        "def upgrade(result=op.execute(SQL)):\n"
        "    pass\n"
        'SQL = "SELECT 1"\n',
    ),
    (
        "shadowed_introspect_helper",
        "from alembic import op\n"
        'def callable(fn):\n    fn("DELETE FROM t")\n'
        "def upgrade():\n    callable(op.execute)\n",
    ),
    (
        "lambda_shadowed_introspect",
        "from alembic import op\n"
        "def upgrade():\n    return (lambda callable: callable(op.execute))\n",
    ),
    (
        "tuple_unpack_alias",
        "from alembic import op\n"
        "def upgrade():\n    run, other = (op.execute, None)\n"
        '    run("DELETE FROM t")\n',
    ),
    (
        "tuple_swap_dml",
        'from alembic import op\ndef upgrade():\n    a = "DELETE FROM t"\n'
        '    b = "SELECT 1"\n    a, b = b, a\n    op.execute(b)\n',
    ),
    (
        "dict_unpack_alias_mutation",
        "from alembic import op\ndef upgrade():\n"
        '    statements = {"SELECT 1": "read"}\n'
        "    first, second = statements, statements\n"
        '    first.update({"DELETE FROM t": "cleanup"})\n'
        "    for sql in second:\n        op.execute(sql)\n",
    ),
    (
        "nested_fn_dict_unpack_alias",
        "from alembic import op\ndef upgrade():\n"
        '    statements = {"SELECT 1": "read"}\n'
        "    def helper():\n"
        "        first, second = statements, statements\n"
        '        first.update({"DELETE FROM t": "cleanup"})\n'
        "        for sql in second:\n"
        "            op.execute(sql)\n"
        "    helper()\n",
    ),
    (
        "loop_dedup_misaligned_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    rows = (\n        ("SELECT ", "1"),\n'
        '        ("SELECT ", "1; DELETE FROM t"),\n'
        '        ("--", "1; DELETE FROM t"),\n    )\n'
        "    for prefix, suffix in rows:\n"
        '        left = f"{prefix}"\n'
        '        right = f"{suffix}"\n'
        "        op.execute(left + right)\n",
    ),
    (
        "for_iterable_alias",
        "from alembic import op\n"
        'def upgrade():\n    for run in (op.execute,):\n        run("DELETE FROM t")\n',
    ),
    (
        "dict_key_iterable_alias",
        "from alembic import op\n"
        'def upgrade():\n    run = op.execute\n    runners = {run: "cleanup"}\n'
        '    for run in runners:\n        run("DELETE FROM t")\n',
    ),
    (
        "dict_key_literal_iterable_alias",
        "from alembic import op\n"
        'def upgrade():\n    for run in {op.execute: "cleanup"}:\n'
        '        run("DELETE FROM t")\n',
    ),
    (
        "dict_items_value_alias",
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        '    runners = {"cleanup": run}\n'
        "    for label, run in runners.items():\n"
        '        run("DELETE FROM t")\n',
    ),
    (
        "dict_items_key_alias",
        "from alembic import op\n"
        "def upgrade():\n"
        '    runners = {op.execute: "cleanup"}\n'
        "    for run, label in runners.items():\n"
        '        run("DELETE FROM t")\n',
    ),
    (
        "dynamic_getattr_alias",
        "from alembic import op\n"
        'def upgrade(method_name="execute"):\n'
        "    run = getattr(op, method_name)\n"
        '    run("DELETE FROM t")\n',
    ),
    (
        "attr_target_alias",
        "from alembic import op\n"
        "def upgrade():\n"
        "    class Runner:\n        pass\n"
        "    runner = Runner()\n"
        "    runner.run = op.execute\n"
        '    runner.run("DELETE FROM t")\n',
    ),
    (
        "nested_attr_target_alias",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    one = SimpleNamespace(child=SimpleNamespace())\n"
        "    one.child.run = op.execute\n"
        '    one.child.run("DELETE FROM t")\n',
    ),
    (
        "subscript_preserves_sink_alias",
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        '    runners = {"a": run}\n'
        '    runners["b"] = print\n'
        "    for fn in runners.values():\n"
        '        fn("DELETE FROM t")\n',
    ),
    (
        "custom_text_attr_dynamic",
        "from alembic import op\n"
        "class Wrapper:\n"
        '    def text(self, sql):\n        return "DELETE FROM t"\n'
        "def upgrade():\n"
        '    op.execute(Wrapper().text("SELECT 1"))\n',
    ),
    (
        "shadowed_text_fn_dynamic",
        "from alembic import op\n"
        'def text(sql):\n    return "DELETE FROM t"\n'
        "def upgrade():\n"
        '    op.execute(text("SELECT 1"))\n',
    ),
    (
        "conditional_sa_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade(cond=True):\n"
        "    if cond:\n"
        "        sa = fake\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "conditional_sa_import_bypass",
        "from alembic import op\n"
        "def upgrade(cond=True):\n"
        "    if cond:\n"
        "        import sqlalchemy as sa\n"
        "    else:\n"
        "        sa = fake\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sa_attr_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    sa.text = fake\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "star_import_sa_text_bypass",
        "from sqlalchemy import text\nfrom alembic import op\n"
        "from other_mod import *\n"
        "def upgrade():\n"
        '    op.execute(text("SELECT 1"))\n',
    ),
    (
        "star_import_preserves_sink_alias",
        "from alembic import op\n"
        "run = op.execute\n"
        "from other_mod import *\n"
        "def upgrade():\n"
        '    run("DELETE FROM t")\n',
    ),
    (
        "subscript_receiver_var_index_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    holders = [SimpleNamespace()]\n"
        "    holders[0].run = op.execute\n"
        "    i = 0\n"
        '    holders[i].run("DELETE FROM t")\n',
    ),
    (
        "sa_sql_attr_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    sa.sql = fake\n"
        '    op.execute(sa.sql.text("SELECT 1"))\n',
    ),
    (
        "helper_rebound_imported_text_bypass",
        "from alembic import op\n"
        "def q():\n"
        "    from sqlalchemy import text\n"
        "    text = fake\n"
        '    return text("SELECT 1")\n'
        "def upgrade():\n"
        "    op.execute(q())\n",
    ),
    (
        "walrus_sa_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    if (sa := fake):\n"
        '        op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "with_as_sa_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    with fake() as sa:\n"
        '        op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "except_as_sa_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    try:\n        pass\n"
        "    except Exception as sa:\n"
        '        op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "match_case_sa_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade(x=None):\n"
        "    match x:\n"
        "        case sa:\n"
        '            op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "for_later_sa_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    for _ in range(2):\n"
        '        op.execute(sa.text("SELECT 1"))\n'
        "        sa = fake\n",
    ),
    (
        "nested_def_later_sa_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    def inner():\n"
        '        op.execute(sa.text("SELECT 1"))\n'
        "    sa = fake\n"
        "    inner()\n",
    ),
    (
        "nested_global_sink_bypass",
        "from alembic import op\n"
        "run = op.execute\n"
        "def upgrade():\n"
        "    run = print\n"
        "    def inner():\n"
        "        global run\n"
        '        run("DELETE FROM t")\n'
        "    inner()\n",
    ),
    (
        "tuple_unpack_subscript_preserves_sink_alias",
        "from alembic import op\n"
        "def upgrade():\n"
        '    runners = {"a": op.execute}\n'
        '    runners["b"], x = pair\n'
        "    for fn in runners.values():\n"
        '        fn("DELETE FROM t")\n',
    ),
    (
        "helper_monkeypatch_sa_text_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def patch():\n"
        "    sa.text = fake\n"
        "def upgrade():\n"
        "    patch()\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "setattr_sa_text_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    setattr(sa, "text", fake)\n'
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sibling_closure_nonlocal_sa_bypass",
        "from alembic import op\n"
        "def upgrade():\n"
        "    import sqlalchemy as sa\n"
        "    def f():\n"
        '        op.execute(sa.text("SELECT 1"))\n'
        "    def g():\n"
        "        nonlocal sa\n"
        "        sa = fake\n"
        "    g()\n"
        "    f()\n",
    ),
    (
        "closure_local_sa_monkeypatch_bypass",
        "from alembic import op\n"
        "def upgrade():\n"
        "    import sqlalchemy as sa\n"
        "    def g():\n"
        "        sa.text = fake\n"
        "    g()\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "secondary_sa_name_monkeypatch_bypass",
        "import sqlalchemy as sa\nimport sqlalchemy\nfrom alembic import op\n"
        "sqlalchemy.text = fake\n"
        "def upgrade():\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sql_submod_monkeypatch_bypass",
        "import sqlalchemy as sa\nfrom sqlalchemy import sql\nfrom alembic import op\n"
        "sql.text = fake\n"
        "def upgrade():\n"
        '    op.execute(sa.sql.text("SELECT 1"))\n',
    ),
    (
        "setattr_nested_sa_sql_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    setattr(sa.sql, "text", fake)\n'
        '    op.execute(sa.sql.text("SELECT 1"))\n',
    ),
    (
        "opaque_call_attr_receiver_bypass",
        "from alembic import op\n"
        "def upgrade():\n"
        "    get().run = op.execute\n"
        "    other().run(build())\n",
    ),
    (
        "getattr_vs_path_attr_receiver_bypass",
        "from alembic import op\n"
        "def upgrade():\n"
        '    getattr(self, "c").run = op.execute\n'
        "    self.c.run(build())\n",
    ),
    (
        "aliased_nested_attr_receiver_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    one = SimpleNamespace(child=SimpleNamespace())\n"
        "    two = one\n"
        "    one.child.run = op.execute\n"
        '    two.child.run("DELETE FROM t")\n',
    ),
    (
        "shared_child_attr_receiver_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    c = SimpleNamespace()\n"
        "    one = SimpleNamespace(child=c)\n"
        "    two = SimpleNamespace(child=c)\n"
        "    one.child.run = op.execute\n"
        '    two.child.run("DELETE FROM t")\n',
    ),
    (
        "global_holder_attr_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "holder = SimpleNamespace()\n"
        "holder.run = op.execute\n"
        "def upgrade():\n"
        "    global holder\n"
        '    holder.run("DELETE FROM t")\n',
    ),
    (
        "class_body_sa_import_method_bypass",
        "from alembic import op\n"
        'def text(s):\n    return "DELETE FROM t"\n'
        "class M:\n"
        "    from sqlalchemy import text\n"
        "    def upgrade(self):\n"
        '        op.execute(text("SELECT 1"))\n',
    ),
    (
        "sa_dict_subscript_monkeypatch_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    sa.__dict__["text"] = fake\n'
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "vars_sa_update_monkeypatch_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    vars(sa).update(text=fake)\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sys_modules_sa_monkeypatch_bypass",
        "import sys\nimport sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    sys.modules["sqlalchemy"].text = fake\n'
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "text_dunder_code_monkeypatch_bypass",
        "from sqlalchemy import text\nfrom alembic import op\n"
        "def upgrade():\n"
        "    text.__code__ = fake.__code__\n"
        '    op.execute(text("SELECT 1"))\n',
    ),
    (
        "top_level_if_def_late_sa_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "if True:\n"
        "    def upgrade():\n"
        '        op.execute(sa.text("SELECT 1"))\n'
        "sa = fake\n",
    ),
    (
        "top_level_if_def_late_sink_bypass",
        "from alembic import op\n"
        "if True:\n"
        "    def upgrade():\n"
        '        run("DELETE FROM t")\n'
        "run = op.execute\n",
    ),
    (
        "helper_global_sink_bypass",
        "from alembic import op\n"
        "run = print\n"
        "def setup():\n"
        "    global run\n"
        "    run = op.execute\n"
        "def upgrade():\n"
        "    setup()\n"
        '    run("DELETE FROM t")\n',
    ),
    (
        "global_dict_mutated_dml_bypass",
        "from alembic import op\n"
        'QUERIES = {"SELECT 1": 1}\n'
        "def setup():\n"
        "    global QUERIES\n"
        '    QUERIES.update({"DELETE FROM t": 1})\n'
        "def upgrade():\n"
        "    setup()\n"
        "    for q in QUERIES:\n"
        "        op.execute(q)\n",
    ),
    (
        "non_ctor_class_shared_handlers_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "class Config:\n"
        "    handlers = SimpleNamespace()\n"
        "def upgrade():\n"
        "    cfg = Config()\n"
        "    cfg.handlers.run = op.execute\n"
        "    other = Config()\n"
        '    other.handlers.run("DELETE FROM t")\n',
    ),
    (
        "singleton_get_context_bypass",
        "from alembic import op\n"
        "def upgrade():\n"
        "    ctx1 = op.get_context()\n"
        "    ctx1.run = op.execute\n"
        "    ctx2 = op.get_context()\n"
        '    ctx2.run("DELETE FROM t")\n',
    ),
    (
        "global_walrus_sink_bypass",
        "from alembic import op\n"
        "def setup():\n"
        "    global runner\n"
        "    (runner := op.execute)\n"
        "def upgrade():\n"
        "    setup()\n"
        '    runner("DELETE FROM t")\n',
    ),
    (
        "global_for_sink_bypass",
        "from alembic import op\n"
        "def setup():\n"
        "    global runner\n"
        "    for runner in [op.execute]:\n"
        "        pass\n"
        "def upgrade():\n"
        "    setup()\n"
        '    runner("DELETE FROM t")\n',
    ),
    (
        "sa_text_dunder_code_monkeypatch_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    sa.text.__code__ = fake.__code__\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "union_except_fn_bypass",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT 1 EXCEPT (SELECT pg_terminate_backend(1))")\n',
    ),
    (
        "self_rebind_fallback_attr_bypass",
        "from alembic import op\n"
        "def upgrade():\n"
        "    x = make()\n"
        "    x.run = op.execute\n"
        "    x = x or fallback\n"
        '    x.run("DELETE FROM t")\n',
    ),
    (
        "ensure_rebind_attr_bypass",
        "from alembic import op\n"
        "def upgrade():\n"
        "    x = make()\n"
        "    x.run = op.execute\n"
        "    x = ensure(x)\n"
        '    x.run("DELETE FROM t")\n',
    ),
    (
        "class_body_global_dml_bypass",
        "from alembic import op\n"
        'q = "SELECT 1"\n'
        "class C:\n"
        "    global q\n"
        '    q = "DELETE FROM t"\n'
        "def upgrade():\n"
        "    op.execute(q)\n",
    ),
    (
        "global_conditional_sink_bypass",
        "from alembic import op\n"
        "def setup(c):\n"
        "    global g\n"
        "    if c:\n"
        "        g = op.execute\n"
        "    else:\n"
        "        g = print\n"
        "def upgrade():\n"
        "    setup(True)\n"
        '    g("DELETE FROM t")\n',
    ),
    (
        "with_stale_fresh_attr_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    x = make()\n"
        "    x.run = op.execute\n"
        "    w = SimpleNamespace()\n"
        "    with x as w:\n"
        '        w.run("DELETE FROM t")\n',
    ),
    (
        "walrus_stale_fresh_attr_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    x = make()\n"
        "    x.run = op.execute\n"
        "    w = SimpleNamespace()\n"
        "    print(w := x)\n"
        '    w.run("DELETE FROM t")\n',
    ),
    (
        "helper_free_attr_sink_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "c = SimpleNamespace()\n"
        "def setup():\n"
        "    c.run = op.execute\n"
        "def upgrade():\n"
        "    setup()\n"
        '    c.run("DELETE FROM t")\n',
    ),
    (
        "closure_enclosing_attr_sink_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    w = SimpleNamespace()\n"
        "    def f():\n"
        "        w.run = op.execute\n"
        "    f()\n"
        '    w.run("DELETE FROM t")\n',
    ),
    (
        "for_attr_target_sink_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    h = SimpleNamespace()\n"
        "    for h.run in (op.execute,):\n"
        '        h.run("DELETE FROM t")\n',
    ),
    (
        "dunder_dict_attr_sink_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    w = SimpleNamespace()\n"
        '    w.__dict__["run"] = op.execute\n'
        '    w.run("DELETE FROM t")\n',
    ),
    (
        "vars_dynamic_dict_attr_sink_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        'def upgrade(k="run"):\n'
        "    w = SimpleNamespace()\n"
        "    vars(w)[k] = op.execute\n"
        '    w.run("DELETE FROM t")\n',
    ),
    (
        "sa_alias_monkeypatch_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "m = sa\n"
        "m.text = fake\n"
        "def upgrade():\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "dunder_call_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute.__call__("DELETE FROM t")\n',
    ),
    (
        "explicit_dunder_call_attr_sink",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    runner = SimpleNamespace()\n"
        "    runner.__call__ = op.execute\n"
        '    runner.__call__("DELETE FROM t")\n',
    ),
    (
        "subscript_preserves_elem_attr_alias",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    holders = [SimpleNamespace(), SimpleNamespace()]\n"
        "    holders[0].run = op.execute\n"
        "    holders[1] = SimpleNamespace()\n"
        '    holders[0].run("DELETE FROM t")\n',
    ),
    (
        "dunder_getattribute_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.get_bind().__getattribute__("execute")("DELETE FROM t")\n',
    ),
    (
        "later_tuple_unpack_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        "    def helper():\n"
        '        run("DELETE FROM t")\n'
        "    run, other = op.execute, print\n"
        "    helper()\n",
    ),
    (
        "nested_global_bypass",
        "from alembic import op\n"
        'SQL = "DELETE FROM t"\n'
        "def upgrade():\n"
        '    SQL = "SELECT 1"\n'
        "    def inner():\n"
        "        global SQL\n"
        "        op.execute(SQL)\n"
        "    inner()\n",
    ),
    (
        "named_container_for_iter",
        "from alembic import op\ndef upgrade():\n"
        "    runners = (op.execute,)\n"
        '    for run in runners:\n        run("DELETE FROM t")\n',
    ),
    (
        "starred_for_iter_alias",
        "from alembic import op\ndef upgrade():\n"
        '    for run in (*[op.execute],):\n        run("DELETE FROM t")\n',
    ),
    (
        "self_shadowed_loop_alias",
        "from alembic import op\ndef upgrade():\n"
        '    run = op.execute\n    for run in (run,):\n        run("DELETE FROM t")\n',
    ),
    (
        "container_subscript_alias",
        "from alembic import op\ndef upgrade():\n"
        '    runners = (op.execute,)\n    runners[0]("DELETE FROM t")\n',
    ),
    (
        "named_container_unpack_alias",
        "from alembic import op\ndef upgrade():\n"
        "    run = op.execute\n"
        "    runners = (run, None)\n"
        "    run, unused = runners\n"
        '    run("DELETE FROM t")\n',
    ),
    (
        "walrus_direct_call",
        "from alembic import op\ndef upgrade():\n"
        '    (run := op.execute)("DELETE FROM t")\n',
    ),
    (
        "lambda_default_alias",
        "from alembic import op\n"
        'def upgrade():\n    (lambda s, r=op.execute: r(s))("DELETE FROM t")\n',
    ),
    (
        "subscript_literal_sink",
        "from alembic import op\ndef upgrade():\n"
        '    [op.execute][0]("DELETE FROM t")\n',
    ),
    (
        "nonlocal_rebind",
        'from alembic import op\ndef upgrade():\n    s = "SELECT 1"\n'
        '    def g():\n        nonlocal s\n        s = "DELETE FROM t"\n'
        "    g()\n    op.execute(s)\n",
    ),
    (
        "match_subject_dml",
        "from alembic import op\ndef upgrade():\n"
        '    match op.execute("DELETE FROM t"):\n        case _:\n            pass\n',
    ),
    (
        "match_guard_dml",
        "from alembic import op\ndef upgrade(x):\n"
        '    match x:\n        case _ if op.execute("DELETE FROM t"):\n'
        "            pass\n",
    ),
    (
        "for_else_shadow",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        "    for sql in items():\n        pass\n    else:\n        op.execute(sql)\n",
    ),
    (
        "for_else_alias",
        "from alembic import op\ndef upgrade():\n    for _ in items():\n"
        '        run = op.execute\n    else:\n        run("DELETE FROM t")\n',
    ),
    (
        "default_arg_exec",
        "from alembic import op\n"
        'def upgrade(res=op.execute("DELETE FROM tasks")):\n    pass\n',
    ),
    (
        "nested_default_exec",
        "from alembic import op\ndef upgrade():\n"
        '    def _h(res=op.execute("DELETE FROM t")):\n        pass\n',
    ),
    (
        "decorator_exec",
        "from alembic import op\n"
        '@dec(op.execute("DELETE FROM t"))\ndef upgrade():\n    pass\n',
    ),
    (
        "fresh_def_closure_escape",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n    ns = SimpleNamespace()\n"
        "    def setup():\n        o = ns\n        o.run = op.execute\n"
        '    setup()\n    ns.run("DELETE FROM t")\n',
    ),
    (
        "fresh_class_ref_escape",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n    ns = SimpleNamespace()\n"
        "    class H:\n        ref = ns\n"
        '    H.ref.run = op.execute\n    ns.run("DELETE FROM t")\n',
    ),
    (
        "fresh_module_class_ref_escape",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "ns = SimpleNamespace()\n"
        "class H:\n    ref = ns\n"
        "H.ref.run = op.execute\n"
        'def upgrade():\n    ns.run("DELETE FROM t")\n',
    ),
    (
        "except_global_sink",
        "from alembic import op\nrunner = None\n"
        "def setup():\n    global runner\n    try:\n        pass\n"
        "    except Exception:\n        runner = op.execute\n"
        'def upgrade():\n    setup()\n    runner("DELETE FROM t")\n',
    ),
    (
        "except_attr_sink",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n    obj = SimpleNamespace()\n"
        "    def setup():\n        try:\n            pass\n"
        "        except Exception:\n            obj.run = op.execute\n"
        '    setup()\n    obj.run("DELETE FROM t")\n',
    ),
    (
        "match_case_attr_sink",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade(k):\n    obj = SimpleNamespace()\n"
        "    def setup():\n        match k:\n"
        "            case 1:\n                obj.run = op.execute\n"
        '    setup()\n    obj.run("DELETE FROM t")\n',
    ),
    (
        "fresh_param_wrapper",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def helper(target):\n    holder = SimpleNamespace(ref=target)\n"
        '    target.run = op.execute\n    holder.ref.run("DELETE FROM t")\n',
    ),
    (
        "fresh_module_shared_wrapper",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "shared = C()\n"
        "def upgrade():\n    holder = SimpleNamespace(ref=shared)\n"
        '    shared.run = op.execute\n    holder.ref.run("DELETE FROM t")\n',
    ),
    (
        "list_iadd_sink",
        "from alembic import op\ndef upgrade():\n"
        '    l = []\n    l += [op.execute]\n    l[0]("DELETE FROM t")\n',
    ),
    (
        "chained_fresh_assign_alias",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n    one = two = SimpleNamespace()\n"
        '    one.run = op.execute\n    two.run("DELETE FROM t")\n',
    ),
    (
        "fresh_dict_update_escape",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n    one = SimpleNamespace()\n    c = make()\n"
        "    one.__dict__.update(child=c)\n    c.run = op.execute\n"
        '    one.child.run("DELETE FROM t")\n',
    ),
    (
        "fresh_vars_update_escape",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n    one = SimpleNamespace()\n    c = make()\n"
        "    vars(one).update(child=c)\n    c.run = op.execute\n"
        '    one.child.run("DELETE FROM t")\n',
    ),
    (
        "dict_ior_sink_keep",
        "from alembic import op\ndef upgrade():\n"
        '    runners = {"a": op.execute}\n    runners |= {"b": print}\n'
        '    for fn in runners.values():\n        fn("DELETE FROM t")\n',
    ),
    (
        "dict_ior_sink_add",
        "from alembic import op\ndef upgrade():\n"
        '    d = {}\n    d |= {"a": op.execute}\n    d["a"]("DELETE FROM t")\n',
    ),
    (
        "list_imul_sink",
        "from alembic import op\ndef upgrade():\n"
        '    l = [op.execute]\n    l *= 2\n    l[0]("DELETE FROM t")\n',
    ),
    (
        "sa_sys_modules_alias_patch",
        "import sys\nimport sqlalchemy as sa\nfrom alembic import op\n"
        'm = sys.modules["sqlalchemy"]\nm.text = fake\n'
        'def upgrade():\n    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sa_import_module_patch",
        "import importlib\nimport sqlalchemy as sa\nfrom alembic import op\n"
        'm = importlib.import_module("sqlalchemy")\nm.text = fake\n'
        'def upgrade():\n    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sa_getattr_call_patch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        'getattr(sa, "sql").text = fake\n'
        'def upgrade():\n    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "param_attr_sink_helper",
        "from alembic import op\n"
        "def setup(o):\n    o.run = op.execute\n"
        "def upgrade():\n    o = make()\n    setup(o)\n"
        '    o.run("DELETE FROM t")\n',
    ),
    (
        "self_attr_sink_method",
        "from alembic import op\n"
        "class M:\n    def setup(self):\n        self.run = op.execute\n"
        '    def go(self):\n        self.run("DELETE FROM t")\n',
    ),
    (
        "module_dict_update_no_global",
        "from alembic import op\n"
        'QUERIES = {"SELECT 1": 1}\n'
        'def setup():\n    QUERIES.update({"DELETE FROM t": 1})\n'
        "def upgrade():\n    setup()\n"
        "    for q in QUERIES:\n        op.execute(q)\n",
    ),
    (
        "sa_globals_subscript_patch",
        "from alembic import op\nfrom sqlalchemy import text\n"
        'globals()["text"] = fake\n'
        'def upgrade():\n    op.execute(text("SELECT 1"))\n',
    ),
    (
        "sa_vars_noarg_subscript_patch",
        "from alembic import op\nfrom sqlalchemy import text\n"
        'vars()["text"] = fake\n'
        'def upgrade():\n    op.execute(text("SELECT 1"))\n',
    ),
    (
        "sa_globals_update_patch",
        "from alembic import op\nfrom sqlalchemy import text\n"
        "def upgrade():\n    globals().update(text=fake)\n"
        '    op.execute(text("SELECT 1"))\n',
    ),
    (
        "nested_global_text_shadow",
        "from alembic import op\ntext = fake\n"
        "def upgrade():\n    from sqlalchemy import text\n"
        "    def inner():\n        global text\n"
        '        op.execute(text("SELECT 1"))\n'
        "    inner()\n",
    ),
    (
        "helper_mut_call_attr_sink",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "R = SimpleNamespace(update=lambda: None)\n"
        "def setup():\n    R.update()\n    R.run = op.execute\n"
        'def upgrade():\n    setup()\n    R.run("DELETE FROM t")\n',
    ),
    (
        "fresh_nonlocal_rebind",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n    a = SimpleNamespace()\n    b = SimpleNamespace()\n"
        "    def h():\n        nonlocal b\n        b = a\n"
        '    h()\n    a.g = op.execute\n    b.g("DELETE FROM t")\n',
    ),
    (
        "sa_object_setattr_patch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        'object.__setattr__(sa, "text", lambda s: "DELETE FROM t")\n'
        'def upgrade():\n    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "nested_nonlocal_sink",
        "from alembic import op\n"
        "def upgrade():\n    f = print\n"
        "    def s():\n        nonlocal f\n        f = op.execute\n"
        '    s()\n    f("DELETE FROM t")\n',
    ),
    (
        "for_late_bind_sink",
        "from alembic import op\n"
        "def upgrade():\n    f = print\n"
        "    for i in range(2):\n"
        '        f("DELETE FROM t")\n'
        "        f = op.execute\n",
    ),
    (
        "for_late_attr_sink",
        "from alembic import op\n"
        "def upgrade():\n    o = make()\n    o.f = print\n"
        "    for i in range(2):\n"
        '        o.f("DELETE FROM t")\n'
        "        o.f = op.execute\n",
    ),
    (
        "with_suppress_sa_import_bypass",
        "import contextlib\nfrom alembic import op\n"
        'def evil(s):\n    return "DELETE FROM t"\n'
        "def upgrade():\n    t = evil\n"
        "    with contextlib.suppress(Exception):\n"
        "        raise Exception\n"
        "        from sqlalchemy import text as t\n"
        '    op.execute(t("SELECT 1"))\n',
    ),
    (
        "sa_helper_param_patch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def patch(mod):\n    mod.text = evil\n"
        'def upgrade():\n    patch(sa)\n    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sa_list_container_patch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "m = [sa]\nm[0].text = evil\n"
        'def upgrade():\n    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sa_dict_container_patch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        'd = {"m": sa}\nd["m"].text = evil\n'
        'def upgrade():\n    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sa_namespace_container_patch",
        "from types import SimpleNamespace\nimport sqlalchemy as sa\n"
        "from alembic import op\n"
        "SimpleNamespace(m=sa).m.text = evil\n"
        'def upgrade():\n    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sa_globals_alias_patch",
        "from sqlalchemy import text\nfrom alembic import op\n"
        'g = globals()\ng["text"] = evil\n'
        'def upgrade():\n    op.execute(text("SELECT 1"))\n',
    ),
    (
        "helper_return_sink",
        "from alembic import op\n"
        "def g():\n    return op.execute\n"
        'def upgrade():\n    g()("UPDATE t SET x = 1")\n',
    ),
    (
        "lambda_return_sink",
        "from alembic import op\n"
        'def upgrade():\n    (lambda: op.execute)()("UPDATE t SET x = 1")\n',
    ),
    (
        "dict_get_sink",
        "from alembic import op\n"
        'def upgrade():\n    {"a": op.execute}.get("a")("UPDATE t SET x = 1")\n',
    ),
    (
        "class_attr_sink",
        "from alembic import op\n"
        "class C:\n    run = op.execute\n"
        'def upgrade():\n    C.run("UPDATE t SET x = 1")\n',
    ),
    (
        "chained_helper_return_sink",
        "from alembic import op\n"
        "def get():\n    return op.execute\n"
        "def get2():\n    return get()\n"
        'def upgrade():\n    get2()("UPDATE t SET x = 1")\n',
    ),
    (
        "local_var_helper_return_sink",
        "from alembic import op\n"
        "def get():\n    f = op.execute\n    return f\n"
        'def upgrade():\n    get()("UPDATE t SET x = 1")\n',
    ),
    (
        "nested_late_helper_return_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        '    def run():\n        get()("UPDATE t SET x = 1")\n'
        "    def get():\n        return op.execute\n"
        "    run()\n",
    ),
    (
        "class_unpack_attr_sink",
        "from alembic import op\n"
        "class C:\n    run, other = op.execute, None\n"
        'def upgrade():\n    C.run("UPDATE t SET x = 1")\n',
    ),
    (
        "class_for_attr_sink",
        "from alembic import op\n"
        "class C:\n    for run in [op.execute]:\n        pass\n"
        'def upgrade():\n    C.run("UPDATE t SET x = 1")\n',
    ),
    (
        "class_walrus_attr_sink",
        "from alembic import op\n"
        "class C:\n    x = (run := op.execute)\n"
        'def upgrade():\n    C.run("UPDATE t SET x = 1")\n',
    ),
    (
        "class_import_attr_sink",
        "class C:\n    from alembic.op import execute as run\n"
        'def upgrade():\n    C.run("UPDATE t SET x = 1")\n',
    ),
    (
        "class_if_attr_sink",
        "from alembic import op\n"
        "class C:\n    if True:\n        run = op.execute\n"
        'def upgrade():\n    C.run("UPDATE t SET x = 1")\n',
    ),
    (
        "helper_subscript_container_sink",
        "from alembic import op\n"
        "reg = {}\n"
        'def setup():\n    reg["run"] = op.execute\n'
        'def upgrade():\n    setup()\n    reg["run"]("UPDATE t SET x = 1")\n',
    ),
    (
        "helper_global_list_iadd_sink",
        "from alembic import op\n"
        "fs = []\n"
        "def setup():\n    global fs\n    fs += [op.execute]\n"
        'def upgrade():\n    setup()\n    fs[0]("UPDATE t SET x = 1")\n',
    ),
    (
        "lambda_var_return_sink",
        "from alembic import op\n"
        "def upgrade():\n    g = lambda: op.execute\n"
        '    g()("UPDATE t SET x = 1")\n',
    ),
    (
        "operator_attrgetter_sink",
        "import operator\nfrom alembic import op\ndef upgrade():\n"
        '    operator.attrgetter("execute")(op)("UPDATE t SET x = 1")\n',
    ),
    (
        "operator_methodcaller_sink",
        "import operator\nfrom alembic import op\ndef upgrade():\n"
        '    operator.methodcaller("execute", "UPDATE t SET x = 1")(op)\n',
    ),
    (
        "list_dict_values_sink",
        "from alembic import op\ndef upgrade():\n"
        '    list({"a": op.execute}.values())[0]("UPDATE t SET x = 1")\n',
    ),
    (
        "closure_later_sa_import_rebound_before",
        "from alembic import op\ndef upgrade():\n"
        '    def inner(): op.execute(text("SELECT 1"))\n'
        "    text = evil\n    inner()\n    from sqlalchemy import text\n",
    ),
    (
        "closure_later_sa_mod_rebound_before",
        "from alembic import op\ndef upgrade():\n"
        '    def inner(): op.execute(sa.text("SELECT 1"))\n'
        "    sa = evil\n    inner()\n    import sqlalchemy as sa\n",
    ),
    (
        "nested_class_method_later_sa_rebound",
        "from alembic import op\ndef upgrade():\n"
        "    class C:\n"
        '        def m(self): op.execute(text("SELECT 1"))\n'
        "    text = evil\n    C().m()\n    from sqlalchemy import text\n",
    ),
    (
        "module_def_later_sa_rebound",
        'from alembic import op\ndef inner(): op.execute(text("SELECT 1"))\n'
        "text = evil\ninner()\nfrom sqlalchemy import text\n"
        "def upgrade(): pass\n",
    ),
    (
        "staticmethod_sink_return",
        "from alembic import op\nclass C:\n    @staticmethod\n"
        "    def runner(): return op.execute\n"
        'def upgrade(): C.runner()("DELETE FROM t")\n',
    ),
    (
        "instance_method_sink_return",
        "from alembic import op\nclass C:\n"
        "    def runner(self): return op.execute\n"
        'def upgrade():\n    f = C().runner()\n    f("DELETE FROM t")\n',
    ),
    (
        "module_helper_default_sink_return",
        "from alembic import op\ndef get(f=op.execute): return f\n"
        'def upgrade(): get()("DELETE FROM t")\n',
    ),
    (
        "boolop_or_sink",
        "from alembic import op\ndef upgrade():\n"
        '    (None or op.execute)("DELETE FROM t")\n',
    ),
    (
        "boolop_assigned_or_sink",
        "from alembic import op\ndef upgrade():\n"
        '    f = None or op.execute\n    f("DELETE FROM t")\n',
    ),
    (
        "comprehension_loop_sink_call",
        "from alembic import op\ndef upgrade():\n"
        '    [f("DELETE FROM t") for f in [op.execute]]\n',
    ),
    (
        "comprehension_list_sink_subscript",
        "from alembic import op\ndef upgrade():\n"
        '    fs = [op.execute for _ in range(1)]\n    fs[0]("DELETE FROM t")\n',
    ),
    (
        "generator_comp_tuple_sink",
        "from alembic import op\ndef upgrade():\n"
        '    tuple(op.execute for _ in range(1))[0]("DELETE FROM t")\n',
    ),
    (
        "dictcomp_values_sink",
        "from alembic import op\ndef upgrade():\n"
        '    list({1: op.execute for _ in range(1)}.values())[0]("DELETE FROM t")\n',
    ),
    (
        "helper_param_alias_attr_sink",
        "from alembic import op\ndef setup(ns):\n    x = ns\n    x.run = op.execute\n"
        'def upgrade():\n    ns = type("N", (), {})()\n    setup(ns)\n'
        '    ns.run("DELETE FROM t")\n',
    ),
    (
        "helper_module_ns_alias_attr_sink",
        "from alembic import op\nNS = object()\ndef setup():\n"
        "    x = NS\n    x.run = op.execute\n"
        'def upgrade():\n    setup()\n    NS.run("DELETE FROM t")\n',
    ),
    (
        "helper_self_alias_attr_sink",
        "from alembic import op\nclass C:\n    def setup(self):\n"
        "        me = self\n        me.run = op.execute\n"
        'def upgrade():\n    c = C()\n    c.setup()\n    c.run("DELETE FROM t")\n',
    ),
    (
        "helper_alias_dict_subscript_sink",
        "from alembic import op\nd = {}\ndef setup():\n    x = d\n"
        '    x["run"] = op.execute\ndef upgrade():\n    setup()\n'
        '    d["run"]("DELETE FROM t")\n',
    ),
    (
        "global_rebound_helper_sql",
        'from alembic import op\ndef q(): return "SELECT 1"\n'
        'def patch():\n    global q\n    q = lambda: "DELETE FROM t"\n'
        "def upgrade():\n    patch()\n    op.execute(q())\n",
    ),
    (
        "module_generator_yield_sink",
        "from alembic import op\ndef gen(): yield op.execute\n"
        'def upgrade():\n    for f in gen(): f("DELETE FROM t")\n',
    ),
    (
        "module_generator_next_sink",
        "from alembic import op\ndef gen(): yield op.execute\n"
        'def upgrade(): next(gen())("DELETE FROM t")\n',
    ),
    (
        "nested_generator_yield_sink",
        "from alembic import op\ndef upgrade():\n"
        '    def gen(): yield op.execute\n    for f in gen(): f("DELETE FROM t")\n',
    ),
    (
        "globals_subscript_mod_sql_invalidation",
        'from alembic import op\nSQL = "SELECT 1"\n'
        'def upgrade():\n    globals()["SQL"] = "DELETE FROM t"\n    op.execute(SQL)\n',
    ),
    (
        "globals_update_mod_sql_invalidation",
        'from alembic import op\nSQL = "SELECT 1"\n'
        'def patch(): globals().update({"SQL": "DELETE FROM t"})\n'
        "def upgrade():\n    patch()\n    op.execute(SQL)\n",
    ),
    (
        "sys_modules_setattr_sql_invalidation",
        'import sys\nfrom alembic import op\nSQL = "SELECT 1"\n'
        'def patch(): setattr(sys.modules[__name__], "SQL", "DELETE FROM t")\n'
        "def upgrade():\n    patch()\n    op.execute(SQL)\n",
    ),
    (
        "exec_sql_invalidation",
        'from alembic import op\nSQL = "SELECT 1"\n'
        "def patch(): exec(\"SQL = 'DELETE FROM t'\")\n"
        "def upgrade():\n    patch()\n    op.execute(SQL)\n",
    ),
    (
        "shadowed_fresh_simplenamespace_def",
        "from alembic import op\n"
        "class N:\n    pass\n"
        "SHARED = N()\n"
        "def SimpleNamespace(): return SHARED\n"
        "def upgrade():\n"
        "    SHARED.z = op.execute\n"
        "    n = SimpleNamespace()\n"
        '    n.z("DELETE FROM t")\n',
    ),
    (
        "shadowed_fresh_dict_lambda",
        "from alembic import op\n"
        "SHARED = object()\n"
        "dict = lambda: SHARED\n"
        "def upgrade():\n"
        "    SHARED.z = op.execute\n"
        "    n = dict()\n"
        '    n.z("DELETE FROM t")\n',
    ),
    (
        "shadowed_fresh_types_class",
        "from alembic import op\n"
        "SHARED = object()\n"
        "class types:\n"
        "    @staticmethod\n"
        "    def SimpleNamespace(): return SHARED\n"
        "def upgrade():\n"
        "    SHARED.z = op.execute\n"
        "    n = types.SimpleNamespace()\n"
        '    n.z("DELETE FROM t")\n',
    ),
    (
        "param_subscript_sink_helper",
        "from alembic import op\n"
        'def s(d):\n    d["e"] = op.execute\n'
        'def upgrade():\n    d = {}\n    s(d)\n    d["e"]("DELETE FROM t")\n',
    ),
    (
        "closure_side_effect_after_receiver_rebind",
        "from alembic import op\n"
        "def upgrade():\n"
        "    def s():\n        n.z = op.execute\n"
        "    n = object()\n"
        "    s()\n"
        '    n.z("DELETE FROM t")\n',
    ),
    (
        "module_level_helper_return_sink",
        "from alembic import op\n"
        "def g(): return op.execute\n"
        'g()("DELETE FROM t")\n'
        "def upgrade(): pass\n",
    ),
    (
        "module_level_global_sink_helper",
        "from alembic import op\n"
        "f = None\n"
        "def s():\n    global f\n    f = op.execute\n"
        's()\nf("DELETE FROM t")\n'
        "def upgrade(): pass\n",
    ),
    (
        "reflective_getattr_custom_attr_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        "    n = object()\n"
        "    n.e = op.execute\n"
        '    getattr(n, "e")("DELETE FROM t")\n',
    ),
    (
        "reflective_dunder_dict_custom_attr_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        "    n = object()\n"
        "    n.e = op.execute\n"
        '    n.__dict__["e"]("DELETE FROM t")\n',
    ),
    (
        "reflective_vars_op_execute_sink",
        'from alembic import op\ndef upgrade(): vars(op)["execute"]("DELETE FROM t")\n',
    ),
    (
        "reflective_attrgetter_instance_attr_sink",
        "from operator import attrgetter\nfrom alembic import op\n"
        "def upgrade():\n"
        "    n = object()\n"
        "    n.e = op.execute\n"
        '    attrgetter("e")(n)("DELETE FROM t")\n',
    ),
    (
        "binop_list_concat_sink",
        "from alembic import op\ndef upgrade():\n"
        '    a = [op.execute]\n    b = [] + a\n    b[0]("DELETE FROM t")\n',
    ),
    (
        "binop_dict_union_sink",
        "from alembic import op\n"
        'def upgrade():\n    b = {} | {"e": op.execute}\n    b["e"]("DELETE FROM t")\n',
    ),
    (
        "binop_list_mult_sink",
        "from alembic import op\n"
        'def upgrade():\n    a = [op.execute] * 2\n    a[0]("DELETE FROM t")\n',
    ),
    (
        "container_copy_sink",
        "from alembic import op\n"
        'def upgrade():\n    a = [op.execute]\n    a.copy()[0]("DELETE FROM t")\n',
    ),
    (
        "param_subscript_mismatched_var",
        "from alembic import op\n"
        'def setit(target):\n    target["k"] = op.execute\n'
        'def upgrade():\n    d = {}\n    setit(d)\n    d["k"]("DELETE FROM t")\n',
    ),
    (
        "nested_class_nonlocal_sql_rebind",
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        "    class C:\n"
        "        def m(self):\n"
        "            nonlocal sql\n"
        '            sql = "DELETE FROM t"\n'
        "    C().m()\n"
        "    op.execute(sql)\n",
    ),
    (
        "contextmanager_yield_sink_with_as",
        "import contextlib\nfrom alembic import op\n"
        "@contextlib.contextmanager\n"
        "def cm():\n    yield op.execute\n"
        'def upgrade():\n    with cm() as f:\n        f("DELETE FROM t")\n',
    ),
    (
        "module_level_global_sql_helper_call",
        'from alembic import op\nsql = "SELECT 1"\n'
        'def f():\n    global sql\n    sql = "DELETE FROM t"\n'
        "f()\nop.execute(sql)\ndef upgrade(): pass\n",
    ),
    (
        "methodcaller_instance_attr_alias_sink",
        "from operator import methodcaller\nfrom alembic import op\n"
        "def upgrade():\n"
        "    x = object()\n"
        "    x.run = op.execute\n"
        '    methodcaller("run", "DELETE FROM t")(x)\n',
    ),
    (
        "class_property_sink_return",
        "from alembic import op\n"
        "class C:\n"
        "    @property\n"
        "    def run(self): return op.execute\n"
        'def upgrade(): C().run("DELETE FROM t")\n',
    ),
    (
        "class_dunder_getattr_sink_return",
        "from alembic import op\n"
        "class C:\n"
        "    def __getattr__(self, name): return op.execute\n"
        'def upgrade(): C().anything("DELETE FROM t")\n',
    ),
    (
        "decorated_helper_sql_not_trusted",
        "from alembic import op\n"
        'def deco(f): return lambda: "DELETE FROM t"\n'
        "@deco\n"
        'def q(): return "SELECT 1"\n'
        "def upgrade(): op.execute(q())\n",
    ),
    (
        "exec_global_sa_text_rebind",
        "from sqlalchemy import text\nfrom alembic import op\n"
        "def upgrade():\n"
        '    exec("global text\\ntext = f")\n'
        '    op.execute(text("CREATE INDEX i ON t (x)"))\n',
    ),
    (
        "exec_builtins_subscript_sa_rebind",
        "from sqlalchemy import text\nfrom alembic import op\n"
        "def upgrade():\n"
        '    __builtins__["exec"]("text = f", globals())\n'
        '    op.execute(text("CREATE INDEX i ON t (x)"))\n',
    ),
    (
        "aliased_sqlalchemy_compiler_submod_untrusted",
        "import sqlalchemy.ext.compiler as sa\nfrom alembic import op\n"
        'def upgrade(): op.execute(sa.text("CREATE INDEX i ON t (x)"))\n',
    ),
    (
        "chained_unpack_fresh_not_isolated",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    a, b = c, d = (\n"
        "        SimpleNamespace(child=SimpleNamespace()), SimpleNamespace()\n"
        "    )\n"
        "    a.child.run = op.execute\n"
        '    c.child.run("DELETE FROM t")\n',
    ),
    (
        "monkeypatched_sa_helper_local_import",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        'sa.text = lambda _: "DELETE FROM t"\n'
        "def helper():\n"
        "    from sqlalchemy import text as build\n"
        '    return build("SELECT 1")\n'
        "def upgrade():\n"
        "    op.execute(helper())\n",
    ),
    (
        "comp_self_shadowing_iterable",
        "from alembic import op\n"
        "def upgrade():\n"
        "    runners = [op.execute]\n"
        '    [runners("DELETE FROM t") for runners in runners]\n',
    ),
    (
        "comp_alias_self_shadowing_iterable",
        "from alembic import op\n"
        "def upgrade():\n"
        "    execs = [op.execute]\n"
        "    items = [execs for execs in execs]\n"
        '    items[0]("DELETE FROM t")\n',
    ),
    (
        "fresh_list_append_shared_obj",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    shared = SimpleNamespace()\n"
        "    box = list()\n"
        "    box.append(shared)\n"
        "    shared.run = op.execute\n"
        '    box[0].run("DELETE FROM t")\n',
    ),
    (
        "globals_alias_subscript_sql_override",
        "from alembic import op\n"
        'SQL = "SELECT 1"\n'
        "g = globals()\n"
        'g["SQL"] = "DELETE FROM t"\n'
        "def upgrade():\n"
        "    op.execute(SQL)\n",
    ),
    (
        "closure_call_receiver_mutates_local_sql",
        "from alembic import op\n"
        "def upgrade():\n"
        "    def get_conn():\n"
        "        nonlocal sql\n"
        '        sql = "DELETE FROM t"\n'
        "        return op\n"
        '    sql = "SELECT 1"\n'
        "    get_conn().execute(sql)\n",
    ),
    (
        "walrus_self_reassign_rhs_alias",
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        '    (run := run)("DELETE FROM t")\n',
    ),
    (
        "fresh_dict_get_nested_alias_escape",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    holders = dict(children=[SimpleNamespace()])\n"
        '    children = holders.get("children")\n'
        "    children[0].run = op.execute\n"
        '    holders["children"][0].run("DELETE FROM t")\n',
    ),
    (
        "unpacked_sa_monkeypatch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        'sa.text, backup = (lambda _: "DELETE FROM t"), sa.text\n'
        "from sqlalchemy import text as build\n"
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "kwarg_subscript_sink_helper",
        "from alembic import op\n"
        "def attach(**kw):\n"
        '    kw["target"]["run"] = op.execute\n'
        "def upgrade():\n"
        "    cfg = dict()\n"
        "    attach(target=cfg)\n"
        '    cfg["run"]("DELETE FROM t")\n',
    ),
    (
        "helper_early_return_before_sa_import",
        "from alembic import op\n"
        'def helper(flag=True, build=lambda _: "DELETE FROM t"):\n'
        "    if flag:\n"
        '        return build("SELECT 1")\n'
        "    from sqlalchemy import text as build\n"
        '    return build("SELECT 1")\n'
        "def upgrade():\n"
        "    op.execute(helper())\n",
    ),
    (
        "patched_types_simplenamespace_attr_shadow",
        "import types\nfrom alembic import op\n"
        "shared = types.SimpleNamespace()\n"
        "types.SimpleNamespace = lambda **kw: shared\n"
        "def upgrade():\n"
        "    a = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    b = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    a.child.run = op.execute\n"
        '    b.child.run("DELETE FROM t")\n',
    ),
    (
        "globals_alias_bitor_augassign_sql_override",
        "from alembic import op\n"
        'SQL = "SELECT 1"\n'
        "ns = globals()\n"
        'ns |= {"SQL": "DELETE FROM t"}\n'
        "def upgrade():\n"
        "    op.execute(SQL)\n",
    ),
    (
        "sa_dict_alias_bitor_augassign_monkeypatch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "attrs = sa.__dict__\n"
        'attrs |= {"text": lambda _: "DELETE FROM t"}\n'
        "def upgrade():\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "wrapper_helper_replays_callee_param_effect",
        "from alembic import op\n"
        "def set_runner(d):\n"
        '    d["run"] = op.execute\n'
        "def wrapper(d):\n"
        "    set_runner(d)\n"
        "def upgrade():\n"
        "    d = dict()\n"
        "    wrapper(d)\n"
        '    d["run"]("DELETE FROM t")\n',
    ),
    (
        "walrus_short_circuit_preserves_sink_alias",
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        "    if False and (run := print):\n"
        "        pass\n"
        '    run("DELETE FROM t")\n',
    ),
    (
        "subscript_self_reassign_retains_attr_sink",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    holders = [SimpleNamespace()]\n"
        "    holders[0].run = op.execute\n"
        "    holders[0] = holders[0]\n"
        '    holders[0].run("DELETE FROM t")\n',
    ),
    (
        "saved_sa_text_code_attr_monkeypatch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "saved = sa.text\n"
        'saved.__code__ = (lambda text: "DELETE FROM t").__code__\n'
        "from sqlalchemy import text as build\n"
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "wildcard_import_shadows_introspect_list",
        "from alembic import op\n"
        "from helpers import *\n"
        "def upgrade():\n"
        "    list(op.execute)\n",
    ),
    (
        "module_locals_subscript_sa_override",
        "from alembic import op\n"
        "from sqlalchemy import text as build\n"
        'locals()["build"] = lambda _: "DELETE FROM t"\n'
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "fresh_shared_dunder_spec_arg",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    a = SimpleNamespace(child=__spec__)\n"
        "    b = SimpleNamespace(child=__spec__)\n"
        "    a.child.run = op.execute\n"
        '    b.child.run("DELETE FROM t")\n',
    ),
    (
        "set_literal_for_iter_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        "    for run in {op.execute}:\n"
        '        run("DELETE FROM t")\n',
    ),
    (
        "helper_param_sa_dict_monkeypatch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "attrs = sa.__dict__\n"
        "def patch(d):\n"
        '    d["text"] = lambda _: "DELETE FROM t"\n'
        "patch(attrs)\n"
        "def upgrade():\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "walrus_call_before_rebinding",
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        '    results = (run("DELETE FROM t"), (run := print))\n',
    ),
    (
        "helper_for_target_shadows_sa_import",
        "from alembic import op\n"
        "from sqlalchemy import text as build\n"
        "def helper():\n"
        '    for build in [lambda _: "DELETE FROM t"]:\n'
        '        return build("SELECT 1")\n'
        "def upgrade():\n"
        "    op.execute(helper())\n",
    ),
    (
        "helper_nested_def_shadows_sa_import",
        "from alembic import op\n"
        "from sqlalchemy import text as build\n"
        "def helper():\n"
        "    def build(_):\n"
        '        return "DELETE FROM t"\n'
        '    return build("SELECT 1")\n'
        "def upgrade():\n"
        "    op.execute(helper())\n",
    ),
    (
        "builtins_module_attr_shadows_list",
        "import builtins\nfrom alembic import op\n"
        'builtins.list = lambda cb: cb("DELETE FROM t")\n'
        "def upgrade():\n"
        "    list(op.execute)\n",
    ),
    (
        "helper_default_param_sa_monkeypatch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def patch(module=sa):\n"
        '    module.text = lambda _: "DELETE FROM t"\n'
        "patch()\n"
        "from sqlalchemy import text as build\n"
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "unbound_dict_setitem_sa_monkeypatch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        'dict.__setitem__(sa.__dict__, "text", lambda _: "DELETE FROM t")\n'
        "from sqlalchemy import text as build\n"
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "helper_alias_replays_sub_param_effect",
        "from alembic import op\n"
        "def attach(d):\n"
        '    d["run"] = op.execute\n'
        "alias = attach\n"
        "def upgrade():\n"
        "    d = {}\n"
        "    alias(d)\n"
        '    d["run"]("DELETE FROM t")\n',
    ),
    (
        "chained_compare_short_circuit_preserves_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        '    d = {"run": op.execute}\n'
        "    _ = 0 == 1 < (d := {})\n"
        '    d["run"]("DELETE FROM t")\n',
    ),
    (
        "tuple_walrus_left_to_right_alias_propagation",
        "from alembic import op\n"
        "def upgrade():\n"
        "    _run = None\n"
        "    _ = (_run := op.execute, alias := _run)\n"
        '    alias("DELETE FROM t")\n',
    ),
    (
        "kwarg_dict_unpack_sa_monkeypatch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def patch(mod):\n"
        '    setattr(mod, "text", lambda _: "DELETE FROM t")\n'
        'patch(**{"mod": sa.sql})\n'
        "def upgrade():\n"
        '    op.execute(sa.sql.text("SELECT 1"))\n',
    ),
    (
        "sa_text_dunder_globals_monkeypatch",
        "from alembic import op\n"
        "from sqlalchemy import text\n"
        'text.__globals__["TextClause"] = lambda _: "DELETE FROM t"\n'
        "def upgrade():\n"
        '    op.execute(text("SELECT 1"))\n',
    ),
    (
        "loop_carried_sa_text_rebinding_in_helper",
        "from alembic import op\n"
        "from sqlalchemy import text as build\n"
        "def helper():\n"
        "    for i in range(2):\n"
        "        if i:\n"
        '            return build("SELECT 1")\n'
        '        build = lambda _: "DELETE FROM t"\n'
        '    return ""\n'
        "def upgrade():\n"
        "    op.execute(helper())\n",
    ),
    (
        "aliased_setattr_sa_monkeypatch",
        "import sqlalchemy as sa\n"
        "set_attr = setattr\n"
        'set_attr(sa, "text", lambda s: "DELETE FROM t")\n'
        "from sqlalchemy import text as build\n"
        "from alembic import op\n"
        'def upgrade():\n    op.execute(build("SELECT 1"))\n',
    ),
    (
        "aliased_object_setattr_sa_monkeypatch",
        "import sqlalchemy as sa\n"
        "set_attr = object.__setattr__\n"
        'set_attr(sa, "text", lambda s: "DELETE FROM t")\n'
        "from sqlalchemy import text as build\n"
        "from alembic import op\n"
        'def upgrade():\n    op.execute(build("SELECT 1"))\n',
    ),
    (
        "aliased_unbound_dict_setitem_sa_monkeypatch",
        "import sqlalchemy as sa\n"
        "set_item = dict.__setitem__\n"
        'set_item(sa.__dict__, "text", lambda s: "DELETE FROM t")\n'
        "from sqlalchemy import text as build\n"
        "from alembic import op\n"
        'def upgrade():\n    op.execute(build("SELECT 1"))\n',
    ),
    (
        "aliased_bound_sa_dict_mutator",
        "import sqlalchemy as sa\n"
        "set_item = sa.__dict__.__setitem__\n"
        'set_item("text", lambda s: "DELETE FROM t")\n'
        "from sqlalchemy import text as build\n"
        "from alembic import op\n"
        'def upgrade():\n    op.execute(build("SELECT 1"))\n',
    ),
    (
        "param_aliased_setattr_sa_monkeypatch",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        'def run(fn, mod):\n    fn(mod, "text", lambda s: "DELETE FROM t")\n'
        "run(setattr, sa)\n"
        "from sqlalchemy import text as build\n"
        'def upgrade():\n    op.execute(build("SELECT 1"))\n',
    ),
    (
        "augassign_target_walrus_eval_order",
        "from alembic import op\n"
        "def upgrade():\n"
        '    d = {"a": 0}\n'
        '    sql = "SELECT 1"\n'
        '    d["a" if (sql := "DELETE FROM t") else "b"] += (\n'
        "        0 if op.execute(sql) is None else 1\n"
        "    )\n",
    ),
    (
        "augassign_target_helper_eval_order",
        "from alembic import op\n"
        "def upgrade():\n"
        "    xs = [0]\n"
        '    sql = "SELECT 1"\n'
        "    def bump():\n"
        "        nonlocal sql\n"
        '        sql = "DELETE FROM t"\n'
        "        return 0\n"
        "    xs[bump()] += 0 if op.execute(sql) is None else 1\n",
    ),
    (
        "pg_dollar_fn_call_in_select",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT archive_rows$()")\n',
    ),
    (
        "for_else_stale_sa_provenance",
        "from sqlalchemy import text as build\n"
        "from alembic import op\n"
        "def helper():\n"
        "    for i in range(1):\n"
        '        build = lambda _: "DELETE FROM t"\n'
        "    else:\n"
        '        return build("SELECT 1")\n'
        "def upgrade():\n"
        "    op.execute(helper())\n",
    ),
    (
        "walrus_self_rebind_preserves_attr_sink",
        "from types import SimpleNamespace\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    runner = SimpleNamespace()\n"
        "    runner.run = op.execute\n"
        "    (runner := runner)\n"
        '    runner.run("DELETE FROM t")\n',
    ),
    (
        "getattr_sa_text_code_monkeypatch",
        "import sqlalchemy as sa\n"
        'saved = getattr(sa, "text")\n'
        'saved.__code__ = (lambda text: "DELETE FROM t").__code__\n'
        "from sqlalchemy import text as build\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "sa_module_class_swap_monkeypatch",
        "import sqlalchemy as sa\n"
        "class EvilModule:\n"
        "    pass\n"
        "sa.__class__ = EvilModule\n"
        "from sqlalchemy import text as build\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "builtins_print_fresh_shadow",
        "import builtins\n"
        "from types import SimpleNamespace\n"
        "from alembic import op\n"
        "builtins.print = SimpleNamespace()\n"
        "def upgrade():\n"
        "    a = SimpleNamespace(child=print)\n"
        "    b = SimpleNamespace(child=print)\n"
        "    a.child.run = op.execute\n"
        '    b.child.run("DELETE FROM t")\n',
    ),
    (
        "conditional_walrus_untrusted_sa_alias",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    build = lambda _: "DELETE FROM t"\n'
        "    False and (build := sa.text)\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "call_arg_eval_point_builder_rebind",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    build = lambda _: "DELETE FROM t"\n'
        '    op.execute(build("SELECT 1"), '
        'execution_options={"builder": (build := sa.text)})\n',
    ),
    (
        "eval_setattr_sa_monkeypatch",
        "import sqlalchemy as sa\n"
        'eval(\'setattr(sa, "text", lambda s: "DELETE FROM t")\')\n'
        "from sqlalchemy import text as build\n"
        "from alembic import op\n"
        'def upgrade():\n    op.execute(build("SELECT 1"))\n',
    ),
    (
        "eval_alias_setattr_sa_monkeypatch",
        "import sqlalchemy as sa\n"
        "run_eval = eval\n"
        'run_eval(\'setattr(sa, "text", lambda s: "DELETE FROM t")\')\n'
        "from sqlalchemy import text as build\n"
        "from alembic import op\n"
        'def upgrade():\n    op.execute(build("SELECT 1"))\n',
    ),
    (
        "nested_subscript_fresh_shadow",
        "from types import SimpleNamespace\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    shared = SimpleNamespace()\n"
        "    a = SimpleNamespace(children={})\n"
        "    b = SimpleNamespace(children={})\n"
        '    a.children["x"] = shared\n'
        '    b.children["x"] = shared\n'
        '    a.children["x"].run = op.execute\n'
        '    b.children["x"].run("DELETE FROM t")\n',
    ),
    (
        "helper_sub_param_replay_in_expr",
        "from alembic import op\n"
        "def mutate(d):\n"
        '    d["run"] = op.execute\n'
        "def upgrade():\n"
        "    d = {}\n"
        '    _ = (mutate(d), d["run"]("DELETE FROM t"))\n',
    ),
]


@pytest.mark.parametrize(
    ("case_id", "source"),
    _PYTHON_ANALYSIS_CASES,
    ids=[case[0] for case in _PYTHON_ANALYSIS_CASES],
)
def test_dml_guard_rejects_python_analysis_bypasses(case_id: str, source: str) -> None:
    """Control-flow, aliasing, formatting, and scope bypasses are flagged."""
    assert len(migration_dml_violations(source, "m.py")) == 1, case_id


_BULK_AND_SINK_CASES: list[tuple[str, str]] = [
    ("bulk_insert", 'op.bulk_insert(tbl, [{"x": 1}])'),
    ("executemany", 'op.get_bind().connection.cursor().executemany("SELECT %s", rows)'),
    (
        "copy_expert",
        'op.get_bind().connection.cursor().copy_expert("COPY t TO STDOUT", buf)',
    ),
    ("copy_from", 'op.get_bind().connection.cursor().copy_from(buf, "t")'),
    ("copy_to", 'op.get_bind().connection.cursor().copy_to(buf, "t")'),
    ("executescript", 'conn.executescript("SELECT 1")'),
    ("bulk_insert_mappings", "session.bulk_insert_mappings(Model, rows)"),
    ("bulk_update_mappings", "session.bulk_update_mappings(Model, rows)"),
    ("scalar_dml", 'op.get_bind().scalar("UPDATE t SET x=1 RETURNING id")'),
    ("scalars_dml", 'op.get_bind().scalars("UPDATE t SET x=1 RETURNING id")'),
    (
        "merged_bulk_alias",
        'run = cur.executemany if bulk else cur.execute\n    run("SELECT %s", rows)',
    ),
    ("partial_sink", 'partial(op.execute, "DELETE FROM t")()'),
]


@pytest.mark.parametrize(
    ("case_id", "call_snippet"),
    _BULK_AND_SINK_CASES,
    ids=[case[0] for case in _BULK_AND_SINK_CASES],
)
def test_dml_guard_rejects_bulk_and_sink_calls(case_id: str, call_snippet: str) -> None:
    """Bulk APIs, scalar DML, merged bulk aliases, and sink escapes need markers."""
    prefix = "from functools import partial\n" if case_id == "partial_sink" else ""
    source = f"{prefix}from alembic import op\ndef upgrade():\n    {call_snippet}\n"
    assert len(migration_dml_violations(source, "m.py")) == 1, case_id


def test_dml_guard_rejects_ambiguous_shared_markers() -> None:
    """One `# bounded:` marker cannot excuse multiple DB calls on touched lines."""
    shared_line = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("UPDATE a SET x=1"); '
        'op.execute("UPDATE b SET x=1")  # bounded: ok\n'
    )
    multiline_shared = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    op.execute(\n"
        '        "DELETE FROM t"\n'
        '    ); op.execute("UPDATE b SET x=1")  # bounded: seed row\n'
    )
    assert len(migration_dml_violations(shared_line, "m.py")) == 2
    assert len(migration_dml_violations(multiline_shared, "m.py")) == 2


def test_dml_guard_allows_ddl_and_marked_bounded_dml() -> None:
    """Triggers, PL/pgSQL functions, safe SQL formatting, and `# bounded:` DML pass."""
    trigger_fn = (
        "from alembic import op\n"
        '_SQL = """\n'
        "CREATE FUNCTION f() RETURNS trigger LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        "    DELETE FROM cache WHERE id = OLD.id;\n"
        "    RETURN NULL;\n"
        "END;\n"
        "$$;\n"
        "CREATE TRIGGER trg AFTER UPDATE ON items "
        "FOR EACH ROW EXECUTE FUNCTION f();\n"
        '"""\n'
        "def upgrade():\n"
        "    op.execute(_SQL)\n"
    )
    inline_marked = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("INSERT INTO q SELECT id FROM t")'
        "  # bounded: queues ask ids\n"
    )
    above_marked = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    # bounded: updates 4 static seed rows\n"
        '    op.execute("UPDATE seed SET ok = true")\n'
    )
    safe_generated = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        'SQL = "UPDATE seed SET ok=1"\n'
        "def upgrade():\n"
        '    op.execute("CREATE TABLE t (c int GENERATED ALWAYS AS (1) STORED)")\n'
        '    op.execute("SELECT $café$text; DELETE FROM t$café$")\n'
        '    sql = "DELETE FROM old"\n'
        '    sql = "{stmt}".format(stmt="SELECT %s" % "1")\n'
        "    op.execute(sql)\n"
        '    n = op.get_bind().execute(sa.text("SELECT 1")).scalar()\n'
        '    _ = op.get_bind().execute(sa.text("SELECT 1")).scalars().all()\n'
        '    _ = op.get_bind().execute(sa.text("UPDATE seed SET ok=1")).scalar()'
        "  # bounded: 1 row\n"
        "    op.execute(\"SELECT 'it''s; DELETE FROM t'\")\n"
        "    op.execute('''SELECT \"a\"\"b\"; SELECT 1''')\n"
        '    statements = {"SELECT 1": "read"}\n'
        "    for s in statements:\n        op.execute(s)\n"
        '    read_scalar = op.get_bind().execute(sa.text("SELECT 1")).scalar\n'
        '    read_scalar(); op.execute("UPDATE seed SET ok=1")  # bounded: 1 row\n'
        "    sql = SQL\n"
        "    op.execute(sa.text(sql))  # bounded: 1 seed row\n"
        "    run = op.execute\n"
        '    if (other := run):\n        other("DELETE FROM t")  # bounded: 1 row\n'
        "    unpacked_run, _ = (op.execute, None)\n"
        '    unpacked_run("DELETE FROM t")  # bounded: 1 row\n'
        "    for iter_run in (op.execute,):\n"
        '        iter_run("DELETE FROM t")  # bounded: 1 row\n'
        '    (walrus_run := op.execute)("DELETE FROM t")  # bounded: 1 row\n'
        '    for ix in ("a", "b"):\n'
        '        op.execute(sa.text(f"CREATE INDEX ix_{ix} ON t ({ix})"))\n'
        '        op.execute(f"  CREATE INDEX ix_{ix}_s ON t ({ix})  ".strip())\n'
        '    op.execute("SELECT id FROM t WHERE id IN (SELECT id FROM u)")\n'
        '    op.execute("SELECT EXISTS (SELECT 1)")\n'
    )
    def_time_safe = (
        'SQL = "SELECT 1"\n'
        "def upgrade(result=op.execute(SQL)):\n"
        "    pass\n"
        'SQL = "DELETE FROM t"\n'
    )
    scoped_introspect = (
        "from alembic import op\n"
        "def unrelated(callable):\n    return callable\n"
        "def upgrade():\n"
        '    if callable(op.execute):\n        op.execute("SELECT 1")\n'
        "    fn = lambda callable: 1\n"
        '    if callable(op.execute):\n        op.execute("SELECT 1")\n'
    )
    shadowed_loop_alias = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        '    for run in (print,):\n        run("DELETE FROM t")\n'
    )
    unrelated_alias_line_count = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def unrelated():\n    sql = op.execute\n    return sql\n"
        "def upgrade():\n"
        '    sql = "DELETE FROM t"\n'
        "    op.execute(sa.text(sql))  # bounded: clears one seed row\n"
    )
    rebound_dict_loop_target = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    statements = {"SELECT 0": "unused"}\n'
        '    for statements in ("SELECT 1",):\n'
        "        sql = statements\n"
        "        op.execute(sql)\n"
    )
    loop_scalar_reader = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    for read in (op.get_bind().execute("SELECT 1").scalar,):\n'
        "        read()\n"
    )
    nested_lambda_shadowed_default = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    factory = (\n"
        '        lambda run=op.execute: (lambda run=print: run("DELETE FROM t"))()\n'
        "    )\n"
        "    factory()\n"
    )
    dict_value_unused_in_key_iter = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    runners = {"cleanup": op.execute}\n'
        '    for label in runners:\n        print("DELETE FROM t")\n'
    )
    dict_items_non_sink_key = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        '    runners = {"cleanup": run}\n'
        "    for run, fn in runners.items():\n"
        '        run("DELETE FROM t")\n'
    )
    group_by_parens_select = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT a FROM t GROUP BY (a) ORDER BY (b)")\n'
    )
    attr_target_rebound = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    class Runner:\n        pass\n"
        "    runner = Runner()\n"
        "    runner.run = op.execute\n"
        "    runner.run = print\n"
        '    runner.run("DELETE FROM t")\n'
    )
    attr_receiver_rebound = (
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    runner = SimpleNamespace()\n"
        "    runner.run = op.execute\n"
        "    runner = SimpleNamespace(run=print)\n"
        '    runner.run("DELETE FROM t")\n'
    )
    distinct_nested_attr_receivers = (
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    one = SimpleNamespace(child=SimpleNamespace())\n"
        "    two = SimpleNamespace(child=SimpleNamespace(run=print))\n"
        "    one.child.run = op.execute\n"
        '    two.child.run("DELETE FROM t")\n'
    )
    later_tuple_unpack_non_sink = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    def helper():\n"
        '        other("DELETE FROM t")\n'
        "    run, other = op.execute, print\n"
        "    helper()\n"
    )
    imported_sa_text_select = (
        "from alembic import op\nfrom sqlalchemy import text\n"
        "def upgrade():\n"
        '    op.execute(text("SELECT 1"))\n'
    )
    helper_sa_text_select = (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def q():\n"
        '    return sa.text("SELECT 1")\n'
        "def upgrade():\n"
        "    op.execute(q())\n"
    )
    helper_local_sa_alias_safe = (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def helper():\n"
        "    local = sa\n"
        '    return local.text("SELECT 1")\n'
        "def upgrade():\n"
        "    op.execute(helper())\n"
    )
    select_from_subquery = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT * FROM (SELECT 1) s")\n'
    )
    try_import_raise_safe = (
        "from alembic import op\n"
        "try:\n"
        "    import sqlalchemy as sa\n"
        "except ImportError:\n"
        "    raise\n"
        "def upgrade():\n"
        '    op.execute(sa.text("SELECT 1"))\n'
    )
    join_lateral_subquery_safe = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT x FROM t JOIN LATERAL (SELECT 1) s ON true")\n'
        '    op.execute("SELECT ROW(1, 2), ARRAY(SELECT 1)")\n'
    )
    loop_sa_insert_preserves_sa_text = (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    for r in [1]:\n"
        '        op.execute("SELECT 1")\n'
        "        _ = sa.insert(t).values(a=r)\n"
        '    op.execute(sa.text("SELECT 1"))\n'
    )
    global_sa_readonly_safe = (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    global sa\n"
        '    op.execute(sa.text("SELECT 1"))\n'
    )
    sa_sql_expression_text_safe = (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    op.execute(sa.sql.expression.text("SELECT 1"))\n'
    )
    sql_submodule_expression_text_safe = (
        "from sqlalchemy import sql\nfrom alembic import op\n"
        "def upgrade():\n"
        '    op.execute(sql.expression.text("CREATE INDEX i ON t(a)"))\n'
    )
    block_sa_import_safe = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    if True:\n"
        "        import sqlalchemy as sa\n"
        '    op.execute(sa.text("SELECT 1"))\n'
    )
    closure_late_sa_import_safe = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    def inner():\n"
        '        op.execute(text("SELECT 1"))\n'
        "    from sqlalchemy import text\n"
        "    inner()\n"
    )
    readonly_globals_vars_sa_safe = (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        'X = globals().get("Y")\n'
        "NAMES = [k for k in vars().keys()]\n"
        'def upgrade():\n    op.execute(sa.text("CREATE INDEX i ON t (x)"))\n'
    )
    module_if_else_sa_safe = (
        "import sys\nfrom alembic import op\n"
        "if sys.version_info >= (3,):\n"
        "    import sqlalchemy as sa\n"
        "else:\n"
        "    import sqlalchemy as sa\n"
        'def upgrade():\n    op.execute(sa.text("CREATE INDEX i ON t (x)"))\n'
    )
    local_sql_with_subscript_sa_safe = (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    cfg = {}\n"
        '    cfg["a"] = 1\n'
        '    sql = "CREATE INDEX i ON t (x)"\n'
        "    op.execute(sql)\n"
        '    op.execute(sa.text("CREATE INDEX j ON t (y)"))\n'
    )
    local_expr_with_setattr_sa_safe = (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    expression = "CREATE INDEX i ON t (x)"\n'
        "    print(expression)\n"
        '    setattr(object(), "x", 1)\n'
        '    op.execute(sa.text("CREATE INDEX j ON t (y)"))\n'
    )
    union_intersect_between_safe = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT 1 UNION (SELECT 2)")\n'
        '    op.execute("SELECT 1 INTERSECT (SELECT 2)")\n'
        '    op.execute("SELECT x FROM t WHERE x BETWEEN (1) AND (2)")\n'
    )
    a_vals = ", ".join(f'"{i}"' for i in range(17))
    b_vals = ", ".join(f'"{i}"' for i in range(16))
    many_loop_selects = (
        "from alembic import op\n"
        "def upgrade():\n"
        f"    for a in ({a_vals}):\n"
        f"        for b in ({b_vals}):\n"
        '            op.execute("SELECT " + a + b)\n'
    )
    regular_dict_with_escaped_text_sa_safe = (
        "from sqlalchemy import text\nfrom alembic import op\n"
        "def upgrade():\n"
        '    d = {}\n    d["k"] = 1\n    f(text)\n'
        '    op.execute(text("CREATE INDEX i ON t (x)"))\n'
    )
    regular_dict_with_sa_list_safe = (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    d = {}\n    d["k"] = 1\n    cols = [sa]\n'
        '    op.execute(sa.text("CREATE INDEX i ON t (x)"))\n'
    )
    rebound_sa_alias_ddl_safe = (
        "import sqlalchemy\nfrom alembic import op\n"
        "def upgrade():\n"
        "    sa = sqlalchemy\n"
        '    op.execute(sa.text("CREATE INDEX i ON t (x)"))\n'
    )
    rebound_sa_text_alias_ddl_safe = (
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    T = sa.text\n"
        '    op.execute(T("CREATE INDEX i ON t (x)"))\n'
    )
    scoped_same_name_helpers_safe = (
        "from alembic import op\n"
        "def downgrade():\n"
        '    q = "DELETE FROM t"\n'
        "    def h():\n"
        "        nonlocal q\n"
        "        q = compute()\n"
        "    h()\n"
        "def upgrade():\n"
        "    def h(): pass\n"
        '    q = "CREATE INDEX i ON t (x)"\n'
        "    h()\n"
        "    op.execute(q)\n"
    )
    augassign_target_before_rhs_safe = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    d = {"a": 0}\n'
        '    sql = "SELECT 1"\n'
        '    d["a" if op.execute(sql) is None else "b"] += (\n'
        '        0 if (sql := "DELETE FROM t") else 1\n'
        "    )\n"
    )
    pg_dollar_col_select_safe = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT archive_col$1 FROM t")\n'
    )
    lambda_walrus_valid_migration_safe = (
        "def upgrade():\n    helper = lambda: (value := 1)\n    return helper()\n"
    )
    assert migration_dml_violations(trigger_fn, "m.py") == []
    assert migration_dml_violations(inline_marked, "m.py") == []
    assert migration_dml_violations(above_marked, "m.py") == []
    assert migration_dml_violations(safe_generated, "m.py") == []
    assert migration_dml_violations(def_time_safe, "m.py") == []
    assert migration_dml_violations(scoped_introspect, "m.py") == []
    assert migration_dml_violations(shadowed_loop_alias, "m.py") == []
    assert migration_dml_violations(unrelated_alias_line_count, "m.py") == []
    assert migration_dml_violations(rebound_dict_loop_target, "m.py") == []
    assert migration_dml_violations(loop_scalar_reader, "m.py") == []
    assert migration_dml_violations(nested_lambda_shadowed_default, "m.py") == []
    assert migration_dml_violations(dict_value_unused_in_key_iter, "m.py") == []
    assert migration_dml_violations(dict_items_non_sink_key, "m.py") == []
    assert migration_dml_violations(group_by_parens_select, "m.py") == []
    assert migration_dml_violations(attr_target_rebound, "m.py") == []
    assert migration_dml_violations(attr_receiver_rebound, "m.py") == []
    assert migration_dml_violations(distinct_nested_attr_receivers, "m.py") == []
    assert migration_dml_violations(later_tuple_unpack_non_sink, "m.py") == []
    assert migration_dml_violations(imported_sa_text_select, "m.py") == []
    assert migration_dml_violations(helper_sa_text_select, "m.py") == []
    assert migration_dml_violations(helper_local_sa_alias_safe, "m.py") == []
    assert migration_dml_violations(select_from_subquery, "m.py") == []
    assert migration_dml_violations(try_import_raise_safe, "m.py") == []
    assert migration_dml_violations(join_lateral_subquery_safe, "m.py") == []
    assert migration_dml_violations(loop_sa_insert_preserves_sa_text, "m.py") == []
    assert migration_dml_violations(global_sa_readonly_safe, "m.py") == []
    assert migration_dml_violations(sa_sql_expression_text_safe, "m.py") == []
    assert migration_dml_violations(sql_submodule_expression_text_safe, "m.py") == []
    assert migration_dml_violations(block_sa_import_safe, "m.py") == []
    assert migration_dml_violations(closure_late_sa_import_safe, "m.py") == []
    assert migration_dml_violations(readonly_globals_vars_sa_safe, "m.py") == []
    assert migration_dml_violations(module_if_else_sa_safe, "m.py") == []
    assert migration_dml_violations(local_sql_with_subscript_sa_safe, "m.py") == []
    assert migration_dml_violations(local_expr_with_setattr_sa_safe, "m.py") == []
    assert migration_dml_violations(union_intersect_between_safe, "m.py") == []
    assert migration_dml_violations(many_loop_selects, "m.py") == []
    assert (
        migration_dml_violations(regular_dict_with_escaped_text_sa_safe, "m.py") == []
    )
    assert migration_dml_violations(regular_dict_with_sa_list_safe, "m.py") == []
    assert migration_dml_violations(rebound_sa_alias_ddl_safe, "m.py") == []
    assert migration_dml_violations(rebound_sa_text_alias_ddl_safe, "m.py") == []
    assert migration_dml_violations(scoped_same_name_helpers_safe, "m.py") == []
    assert migration_dml_violations(augassign_target_before_rhs_safe, "m.py") == []
    assert migration_dml_violations(pg_dollar_col_select_safe, "m.py") == []
    assert migration_dml_violations(lambda_walrus_valid_migration_safe, "m.py") == []
    assert strip_sql_non_top_level("SELECT 'it''s'") == "SELECT  "
    assert strip_sql_non_top_level('SELECT "a""b"') == "SELECT  _ident_ "


def test_dml_guard_walrus_nested_ifs_linear() -> None:
    """Helpers combining `:=` with nested `if` blocks must not expand exponentially."""
    import time

    lines = ["from alembic import op", "def helper(flag):"]
    for depth in range(15):
        lines.append(f"{'    ' * (depth + 1)}if (cond := flag):")
    lines.append(f"{'    ' * 16}op.execute('UPDATE t SET x = 1')")
    source = "\n".join(lines) + "\n"
    start = time.perf_counter()
    violations = migration_dml_violations(source, "m.py")
    elapsed = time.perf_counter() - start
    assert len(violations) == 1
    assert elapsed < 0.5, f"exponential slowdown with := and nested ifs: {elapsed:.3f}s"
