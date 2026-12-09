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

from scripts.repo_scans import walked_files

#: The revisions this guard reads (grammar: `scripts/repo_scans.py`), walked rather
#: than listed by Git since each is a case built at import.
SCANS = ("services/api/migrations/versions/*.py",)
#: Each migration by its file name, the key the allowlist uses.
_MIGRATIONS = {path.name: path for path in walked_files(API_ROOT.parents[1], SCANS)}


@pytest.mark.parametrize("filename", sorted(_DATED_MIGRATION_DML_ALLOWLIST))
def test_migration_dml_allowlist_is_dated(filename: str) -> None:
    """Each dated allowlist entry must exist, stay on/before cutoff, and match count."""
    recorded_at, expected_count = _DATED_MIGRATION_DML_ALLOWLIST[filename]
    assert filename in _MIGRATIONS, f"stale allowlist entry: {filename}"
    prefix_date = date.fromisoformat(f"{filename[:4]}-{filename[4:6]}-{filename[6:8]}")
    assert prefix_date <= ALLOWLIST_CUTOFF, (
        f"{filename}: filename date may not exceed {ALLOWLIST_CUTOFF}"
    )
    assert date.fromisoformat(recorded_at) <= ALLOWLIST_CUTOFF, (
        f"{filename}: allowlist entries may not be dated after {ALLOWLIST_CUTOFF}"
    )
    actual = len(migration_dml_violations(_MIGRATIONS[filename].read_text(), filename))
    assert actual == expected_count > 0, (
        f"{filename}: expected {expected_count} violations, got {actual}"
    )


@pytest.mark.parametrize(
    "filename", sorted(_MIGRATIONS.keys() - _DATED_MIGRATION_DML_ALLOWLIST.keys())
)
def test_migrations_require_bounded_dml(filename: str) -> None:
    """New migrations forbid `while` loops and require `# bounded: <why>` on DML."""
    violations = migration_dml_violations(_MIGRATIONS[filename].read_text(), filename)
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
    a_vals = ", ".join(f'"{i}"' for i in range(17))
    b_vals = ", ".join(f'"{i}"' for i in range(16))
    many_loop_selects = (
        "from alembic import op\n"
        "def upgrade():\n"
        f"    for a in ({a_vals}):\n"
        f"        for b in ({b_vals}):\n"
        '            op.execute("SELECT " + a + b)\n'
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
    assert migration_dml_violations(many_loop_selects, "m.py") == []
    assert strip_sql_non_top_level("SELECT 'it''s'") == "SELECT  "
    assert strip_sql_non_top_level('SELECT "a""b"') == "SELECT  _ident_ "


_SAFE_ALIAS_AND_SCOPE_CASES: list[tuple[str, str]] = [
    (
        "attr_receiver_rebound",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    runner = SimpleNamespace()\n"
        "    runner.run = op.execute\n"
        "    runner = SimpleNamespace(run=print)\n"
        '    runner.run("DELETE FROM t")\n',
    ),
    (
        "distinct_nested_attr_receivers",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    one = SimpleNamespace(child=SimpleNamespace())\n"
        "    two = SimpleNamespace(child=SimpleNamespace(run=print))\n"
        "    one.child.run = op.execute\n"
        '    two.child.run("DELETE FROM t")\n',
    ),
    (
        "later_tuple_unpack_non_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        "    def helper():\n"
        '        other("DELETE FROM t")\n'
        "    run, other = op.execute, print\n"
        "    helper()\n",
    ),
    (
        "scoped_same_name_helpers_safe",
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
        "    op.execute(q)\n",
    ),
    (
        "augassign_target_before_rhs_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    d = {"a": 0}\n'
        '    sql = "SELECT 1"\n'
        '    d["a" if op.execute(sql) is None else "b"] += (\n'
        '        0 if (sql := "DELETE FROM t") else 1\n'
        "    )\n",
    ),
    (
        "lambda_walrus_valid_migration_safe",
        "def upgrade():\n    helper = lambda: (value := 1)\n    return helper()\n",
    ),
    (
        "list_loop_select",
        "from alembic import op\ndef upgrade():\n"
        '    for sql in ["SELECT 1", "SELECT 2"]:\n'
        "        op.execute(sql)\n",
    ),
    (
        "non_fresh_holder_overwrite_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        "    class Holder:\n        pass\n"
        "    x = Holder()\n"
        "    y = Holder()\n"
        "    x.run = op.execute\n"
        "    y.run = print\n"
        '    y.run("DELETE FROM t")\n',
    ),
    (
        "list_subscript_scalar_read_loop_select_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        "    print(stmts[0])\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "module_container_shadowed_by_helper_param_safe",
        "from alembic import op\n"
        'STMTS = ["SELECT 1"]\n'
        "def identity(STMTS):\n"
        "    return STMTS\n"
        "def upgrade():\n"
        "    for s in STMTS:\n"
        "        op.execute(s)\n",
    ),
    (
        "dict_key_walrus_snapshot_not_value_alias_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        "    runners = {op.execute: print, (x := 0): print}\n"
        "    for run in runners.values():\n"
        '        run("DELETE FROM t")\n',
    ),
    (
        "non_fresh_unrelated_receiver_clear_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        "    x = get_holder()\n"
        "    y = get_other_holder()\n"
        "    y.run = print\n"
        "    x.run = op.execute\n"
        '    y.run("DELETE FROM t")\n',
    ),
    (
        "comp_local_shadow_container_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        "    print([stmts for stmts in range(3)])\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "dict_loop_tuple_read_only_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": 1}\n'
        "    for sql in stmts:\n"
        "        tuple(stmts)\n"
        "        op.execute(sql)\n",
    ),
    (
        "comp_iter_read_only_container_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        "    print([s for s in stmts])\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "comp_values_read_only_dict_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": 1}\n'
        "    print([v for v in stmts.values()])\n"
        "    for sql in stmts:\n"
        "        op.execute(sql)\n",
    ),
    (
        "comp_items_read_only_dict_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": 1}\n'
        "    print([k for k, v in stmts.items()])\n"
        "    for sql in stmts:\n"
        "        op.execute(sql)\n",
    ),
    (
        "dictcomp_items_read_only_dict_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": 1}\n'
        "    print({k: v for k, v in stmts.items()})\n"
        "    for sql in stmts:\n"
        "        op.execute(sql)\n",
    ),
    (
        "comp_values_listed_dict_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": 1}\n'
        "    vals = [v for v in stmts.values()]\n"
        "    print(vals)\n"
        "    for sql in stmts:\n"
        "        op.execute(sql)\n",
    ),
    (
        "lambda_comp_shadow_container_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        "    noop = lambda: [0 for stmts in range(1)]\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "lambda_nested_lambda_shadow_container_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        "    noop = lambda: (lambda stmts: stmts)\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
]


@pytest.mark.parametrize(
    ("case_id", "source"),
    _SAFE_ALIAS_AND_SCOPE_CASES,
    ids=[case[0] for case in _SAFE_ALIAS_AND_SCOPE_CASES],
)
def test_dml_guard_allows_safe_alias_and_scope_cases(case_id: str, source: str) -> None:
    """Rebound fresh receivers, unrelated unpacks, and isolated helper scopes pass."""
    assert migration_dml_violations(source, "m.py") == [], case_id


_SAFE_SA_PROVENANCE_CASES: list[tuple[str, str]] = [
    (
        "imported_sa_text_select",
        "from alembic import op\nfrom sqlalchemy import text\n"
        "def upgrade():\n"
        '    op.execute(text("SELECT 1"))\n',
    ),
    (
        "helper_sa_text_select",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def q():\n"
        '    return sa.text("SELECT 1")\n'
        "def upgrade():\n"
        "    op.execute(q())\n",
    ),
    (
        "helper_local_sa_alias_safe",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def helper():\n"
        "    local = sa\n"
        '    return local.text("SELECT 1")\n'
        "def upgrade():\n"
        "    op.execute(helper())\n",
    ),
    (
        "try_import_raise_safe",
        "from alembic import op\n"
        "try:\n"
        "    import sqlalchemy as sa\n"
        "except ImportError:\n"
        "    raise\n"
        "def upgrade():\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "loop_sa_insert_preserves_sa_text",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    for r in [1]:\n"
        '        op.execute("SELECT 1")\n'
        "        _ = sa.insert(t).values(a=r)\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "global_sa_readonly_safe",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    global sa\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "sa_sql_expression_text_safe",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    op.execute(sa.sql.expression.text("SELECT 1"))\n',
    ),
    (
        "sql_submodule_expression_text_safe",
        "from sqlalchemy import sql\nfrom alembic import op\n"
        "def upgrade():\n"
        '    op.execute(sql.expression.text("CREATE INDEX i ON t(a)"))\n',
    ),
    (
        "block_sa_import_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        "    if True:\n"
        "        import sqlalchemy as sa\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "closure_late_sa_import_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        "    def inner():\n"
        '        op.execute(text("SELECT 1"))\n'
        "    from sqlalchemy import text\n"
        "    inner()\n",
    ),
    (
        "readonly_globals_vars_sa_safe",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        'X = globals().get("Y")\n'
        "NAMES = [k for k in vars().keys()]\n"
        'def upgrade():\n    op.execute(sa.text("CREATE INDEX i ON t (x)"))\n',
    ),
    (
        "module_if_else_sa_safe",
        "import sys\nfrom alembic import op\n"
        "if sys.version_info >= (3,):\n"
        "    import sqlalchemy as sa\n"
        "else:\n"
        "    import sqlalchemy as sa\n"
        'def upgrade():\n    op.execute(sa.text("CREATE INDEX i ON t (x)"))\n',
    ),
    (
        "local_sql_with_subscript_sa_safe",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    cfg = {}\n"
        '    cfg["a"] = 1\n'
        '    sql = "CREATE INDEX i ON t (x)"\n'
        "    op.execute(sql)\n"
        '    op.execute(sa.text("CREATE INDEX j ON t (y)"))\n',
    ),
    (
        "local_expr_with_setattr_sa_safe",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    expression = "CREATE INDEX i ON t (x)"\n'
        "    print(expression)\n"
        '    setattr(object(), "x", 1)\n'
        '    op.execute(sa.text("CREATE INDEX j ON t (y)"))\n',
    ),
    (
        "regular_dict_with_escaped_text_sa_safe",
        "from sqlalchemy import text\nfrom alembic import op\n"
        "def upgrade():\n"
        '    d = {}\n    d["k"] = 1\n    f(text)\n'
        '    op.execute(text("CREATE INDEX i ON t (x)"))\n',
    ),
    (
        "regular_dict_with_sa_list_safe",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    d = {}\n    d["k"] = 1\n    cols = [sa]\n'
        '    op.execute(sa.text("CREATE INDEX i ON t (x)"))\n',
    ),
    (
        "rebound_sa_alias_ddl_safe",
        "import sqlalchemy\nfrom alembic import op\n"
        "def upgrade():\n"
        "    sa = sqlalchemy\n"
        '    op.execute(sa.text("CREATE INDEX i ON t (x)"))\n',
    ),
    (
        "rebound_sa_text_alias_ddl_safe",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    T = sa.text\n"
        '    op.execute(T("CREATE INDEX i ON t (x)"))\n',
    ),
    (
        "sa_text_keyword_arg_ddl_safe",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    op.execute(sa.text(text="CREATE INDEX i ON t (x)"))\n',
    ),
    (
        "print_sa_dict_keys_sa_text_safe",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    print(sa.__dict__.keys())\n"
        '    op.execute(sa.text("CREATE INDEX i ON t (x)"))\n',
    ),
]


@pytest.mark.parametrize(
    ("case_id", "source"),
    _SAFE_SA_PROVENANCE_CASES,
    ids=[case[0] for case in _SAFE_SA_PROVENANCE_CASES],
)
def test_dml_guard_allows_safe_sa_text_cases(case_id: str, source: str) -> None:
    """Verified SQLAlchemy `text` builders pass across safe imports and aliases."""
    assert migration_dml_violations(source, "m.py") == [], case_id


_SAFE_SQL_SUBQUERY_CASES: list[tuple[str, str]] = [
    (
        "select_from_subquery",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT * FROM (SELECT 1) s")\n',
    ),
    (
        "join_lateral_subquery_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT x FROM t JOIN LATERAL (SELECT 1) s ON true")\n'
        '    op.execute("SELECT ROW(1, 2), ARRAY(SELECT 1)")\n',
    ),
    (
        "union_intersect_between_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT 1 UNION (SELECT 2)")\n'
        '    op.execute("SELECT 1 INTERSECT (SELECT 2)")\n'
        '    op.execute("SELECT x FROM t WHERE x BETWEEN (1) AND (2)")\n',
    ),
    (
        "pg_dollar_col_select_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT archive_col$1 FROM t")\n',
    ),
    (
        "with_keyword_prefix_cte_safe",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("WITH updated AS (SELECT 1) SELECT 1")\n',
    ),
]


@pytest.mark.parametrize(
    ("case_id", "source"),
    _SAFE_SQL_SUBQUERY_CASES,
    ids=[case[0] for case in _SAFE_SQL_SUBQUERY_CASES],
)
def test_dml_guard_allows_safe_sql_forms(case_id: str, source: str) -> None:
    """Read-only SQL subqueries, set ops, and non-quoting dollar identifiers pass."""
    assert migration_dml_violations(source, "m.py") == [], case_id


def test_dml_guard_walrus_nested_ifs_linear(monkeypatch: pytest.MonkeyPatch) -> None:
    """Helpers combining `:=` with nested `if` blocks must not expand exponentially."""
    import migration_dml_guard_ast as _ast

    orig_plan = _ast.scoped_call_plan
    calls = 0

    def counted_plan(*args, **kwargs):
        """Count `scoped_call_plan` invocations across nested blocks."""
        nonlocal calls
        calls += 1
        return orig_plan(*args, **kwargs)

    monkeypatch.setattr(_ast, "scoped_call_plan", counted_plan)
    shallow_depth, deep_depth = 5, 15
    counts: list[int] = []
    for depth in (shallow_depth, deep_depth):
        calls = 0
        lines = ["from alembic import op", "def helper(flag):"]
        for d in range(depth):
            lines.append(f"{'    ' * (d + 1)}if (cond := flag):")
        lines.append(f"{'    ' * (depth + 1)}op.execute('UPDATE t SET x = 1')")
        violations = migration_dml_violations("\n".join(lines) + "\n", "m.py")
        assert len(violations) == 1
        counts.append(calls)
    shallow_calls, deep_calls = counts
    assert shallow_calls > 0
    assert deep_calls <= (deep_depth // shallow_depth) * shallow_calls, (
        f"non-linear expansion with := and nested ifs: "
        f"{shallow_calls} calls at depth {shallow_depth} vs "
        f"{deep_calls} calls at depth {deep_depth}"
    )


_CONTAINER_ESCAPE_CASES: list[tuple[str, str]] = [
    (
        "list_helper_append_escape_dml",
        "from alembic import op\n"
        'def add(xs):\n    xs.append("DELETE FROM t")\n'
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        "    add(stmts)\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "list_bound_method_append_escape_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        "    add = stmts.append\n"
        '    add("DELETE FROM t")\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "list_closure_append_escape_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        '    def push():\n        stmts.append("DELETE FROM t")\n'
        "    push()\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "nested_list_in_tuple_mutated_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    inner = ["SELECT 1"]\n'
        "    outer = (inner,)\n"
        '    inner[0] = "DELETE FROM t"\n'
        "    for row in outer:\n"
        "        for s in row:\n"
        "            op.execute(s)\n",
    ),
    (
        "module_list_subscript_no_global_dml",
        "from alembic import op\n"
        'STMTS = ["SELECT 1"]\n'
        "def run():\n"
        "    for s in STMTS:\n"
        "        op.execute(s)\n"
        "def upgrade():\n"
        '    STMTS[0] = "DELETE FROM t"\n'
        "    run()\n",
    ),
    (
        "for_loop_self_subscript_mutation_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1", "SELECT 2"]\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n"
        '        stmts[1] = "DELETE FROM t"\n',
    ),
    (
        "for_loop_self_augassign_mutation_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n"
        '        stmts += ["DELETE FROM t"]\n',
    ),
    (
        "list_copy_passed_to_helper_escape_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        "    check(stmts)\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "dict_keys_mutated_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    rows = {"SELECT 1": 1}\n'
        "    for k in rows:\n"
        "        op.execute(k)\n"
        '        rows["DELETE FROM t"] = 1\n',
    ),
    (
        "nested_tuple_list_literal_mutated_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    rows = (["SELECT 1"],)\n'
        "    for row in rows:\n"
        '        row[0] = "DELETE FROM t"\n'
        "    for row in rows:\n"
        "        for sql in row:\n"
        "            op.execute(sql)\n",
    ),
    (
        "try_body_alias_escape_finally_dml",
        "from alembic import op\n"
        "def mutate(xs):\n"
        '    xs.append("DELETE FROM t")\n'
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        "    try:\n"
        "        alias = stmts\n"
        "        mutate(alias)\n"
        "    finally:\n"
        "        for s in stmts:\n"
        "            op.execute(s)\n",
    ),
    (
        "module_container_global_escape_still_dml",
        "from alembic import op\n"
        'STMTS = ["SELECT 1"]\n'
        "def helper():\n"
        "    return STMTS\n"
        "def upgrade():\n"
        '    helper().append("DELETE FROM t")\n'
        "    for s in STMTS:\n"
        "        op.execute(s)\n",
    ),
    (
        "dict_key_walrus_key_iter_still_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        "    runners = {op.execute: print, (x := 0): print}\n"
        "    for run in runners.keys():\n"
        '        run("DELETE FROM t")\n',
    ),
    (
        "shadowed_tuple_dict_keys_dml",
        "from alembic import op\n"
        "def tuple(d):\n"
        '    d["DELETE FROM t"] = 1\n'
        "    return list(d)\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": 1}\n'
        "    for s in tuple(stmts):\n"
        "        op.execute(s)\n",
    ),
    (
        "nested_compound_if_escape_propagates_dml",
        "from alembic import op\n"
        "def mutate(xs):\n"
        '    xs.append("DELETE FROM t")\n'
        "def upgrade(a, b):\n"
        '    stmts = ["SELECT 1"]\n'
        "    if a:\n"
        "        if b:\n"
        "            mutate(stmts)\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "comp_values_element_executed_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": "DELETE FROM t"}\n'
        "    [op.execute(v) for v in stmts.values()]\n",
    ),
    (
        "comp_items_value_executed_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": "DELETE FROM t"}\n'
        "    [op.execute(v) for k, v in stmts.items()]\n",
    ),
    (
        "comp_items_swapped_executed_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": "DELETE FROM t"}\n'
        "    [op.execute(k) for v, k in stmts.items()]\n",
    ),
    (
        "dictcomp_items_swapped_keys_executed_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": "DELETE FROM t"}\n'
        "    swapped = {v: k for k, v in stmts.items()}\n"
        "    for sql in swapped:\n"
        "        op.execute(sql)\n",
    ),
    (
        "genexp_items_swapped_dict_executed_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": "DELETE FROM t"}\n'
        "    swapped = dict((v, k) for k, v in stmts.items())\n"
        "    for sql in swapped:\n"
        "        op.execute(sql)\n",
    ),
    (
        "comp_values_listed_then_executed_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": "DELETE FROM t"}\n'
        "    vals = [v for v in stmts.values()]\n"
        "    op.execute(vals[0])\n",
    ),
    (
        "comp_iter_popitem_mutation_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": 1}\n'
        "    print([k for k in stmts.popitem()])\n"
        "    for sql in stmts:\n"
        "        op.execute(sql)\n",
    ),
    (
        "comp_element_clear_mutation_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": 1}\n'
        "    [stmts.clear() for v in stmts.values()]\n"
        "    for sql in stmts:\n"
        "        op.execute(sql)\n",
    ),
    (
        "comp_element_passes_dict_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"SELECT 1": 1}\n'
        "    [print(stmts) for v in stmts.values()]\n"
        "    for sql in stmts:\n"
        "        op.execute(sql)\n",
    ),
]


@pytest.mark.parametrize(
    ("case_id", "source"),
    _CONTAINER_ESCAPE_CASES,
    ids=[case[0] for case in _CONTAINER_ESCAPE_CASES],
)
def test_dml_guard_rejects_escaped_and_mutated_containers(
    case_id: str, source: str
) -> None:
    """Escaped, aliased, module-mutated, and self-mutated lists fail closed."""
    assert len(migration_dml_violations(source, "m.py")) == 1, case_id
