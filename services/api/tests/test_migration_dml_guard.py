"""Static runbook guard keeping unbounded DML and while-loops out of migrations."""

from __future__ import annotations

from datetime import date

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


def test_dml_guard_rejects_unbounded_dml_and_while_loops() -> None:
    """Unmarked `execute`/`exec_driver_sql`/`DO`, dynamic SQL, and loops are caught."""
    unmarked = (
        'from alembic import op\ndef upgrade():\n    op.execute("UPDATE t SET x = 1")\n'
    )
    const_dml = (
        "from alembic import op\n"
        'SQL = "INSERT INTO t SELECT * FROM s"\n'
        "def upgrade():\n"
        "    op.execute(SQL)\n"
    )
    sa_bindparams_dml = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.get_bind().execute(sa.text("DELETE FROM rows").bindparams(k=1))\n'
    )
    driver_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.get_bind().exec_driver_sql("UPDATE t SET x = 1")\n'
    )
    do_loop = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("DO $$ BEGIN LOOP UPDATE t SET x = 1; END LOOP; END $$;")\n'
    )
    dynamic_helper = (
        "from alembic import op\n"
        "def _run(sql):\n"
        "    op.execute(sql)\n"
        'def upgrade():\n    _run("UPDATE t SET x = 1")\n'
    )
    for_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    for s in ("INSERT INTO a VALUES (1)",):\n'
        "        op.execute(s)\n"
    )
    shared_line = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("UPDATE a SET x=1"); '
        'op.execute("UPDATE b SET x=1")  # bounded: ok\n'
    )
    bulk_dml = (
        'from alembic import op\ndef upgrade():\n    op.bulk_insert(tbl, [{"x": 1}])\n'
    )
    fake_string = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("UPDATE t SET x = 1 -- # bounded: fake")\n'
    )
    empty_marker = (
        'from alembic import op\ndef upgrade():\n    op.execute("DELETE FROM t")'
        "  # bounded:\n"
    )
    while_loop = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    while True:\n"
        '        op.execute("SELECT 1")\n'
    )
    call_stmt = (
        'from alembic import op\ndef upgrade():\n    op.execute("CALL backfill()")\n'
    )
    ctas_stmt = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("CREATE TABLE copy_t AS SELECT * FROM src")\n'
    )
    select_into = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("SELECT * INTO copy_t FROM src")\n'
    )
    alter_using = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("ALTER TABLE t ALTER COLUMN c TYPE int USING c::int")\n'
    )
    refresh_mv = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("REFRESH MATERIALIZED VIEW mv_stats")\n'
    )
    nested_comment = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("/* outer /* inner */ rest */ DELETE FROM t")\n'
    )
    multiline_shared = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    op.execute(\n"
        '        "DELETE FROM t"\n'
        '    ); op.execute("UPDATE b SET x=1")  # bounded: seed row\n'
    )
    slice_bypass = (
        "from alembic import op\n"
        'SQL = "xDELETE FROM t"\n'
        "def upgrade():\n"
        "    op.execute(SQL[1:])\n"
    )
    pct_format = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("%s" % "DELETE FROM t")\n'
    )
    dot_format = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("{} t SET x=1".format("UPDATE"))\n'
    )
    join_fragments = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("".join(["DEL", "ETE FROM t"]))\n'
    )
    reassigned_dyn = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        "    sql = load_sql()\n"
        "    op.execute(sql)\n"
    )
    aug_assign_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        '    sql += "; DELETE FROM t"\n'
        "    op.execute(sql)\n"
    )
    partial_helper = (
        "from alembic import op\n"
        "def _sql():\n"
        '    if flag:\n        return "SELECT 1"\n'
        "    return load_sql()\n"
        "def upgrade():\n    op.execute(_sql())\n"
    )
    shadowed_param = (
        "from alembic import op\n"
        'sql = "SELECT 1"\n'
        "def _run(sql):\n    op.execute(sql)\n"
        'def upgrade():\n    _run("DELETE FROM t")\n'
    )
    dynamic_loop_shadow = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        "    for sql in statements():\n"
        "        op.execute(sql)\n"
    )
    branch_reassigned = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        "    if enabled:\n"
        '        sql = "DELETE FROM t"\n'
        "    op.execute(sql)\n"
    )
    aliased_exec = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    run_sql = op.execute\n"
        '    run_sql("UPDATE t SET x = 1")\n'
    )
    loop_carried_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        '    for item in ("a", "b"):\n'
        "        op.execute(sql)\n"
        '        sql = "DELETE FROM tasks"\n'
    )
    try_finally_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        "    try:\n"
        '        sql = "DELETE FROM tasks"\n'
        "    finally:\n"
        "        op.execute(sql)\n"
    )
    ctas_paren = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("CREATE TABLE snapshot AS (SELECT * FROM tasks)")\n'
    )
    select_fn = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("SELECT refresh_user_permissions()")\n'
    )
    scalar_dml = (
        "from alembic import op\n"
        'def upgrade():\n    op.get_bind().scalar("UPDATE t SET x=1 RETURNING id")\n'
    )
    explain_analyze = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("EXPLAIN ANALYZE DELETE FROM t")\n'
    )
    double_quoted_ident = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    op.execute('''SELECT 1 AS \"a'\"; DELETE FROM t; SELECT 1 AS \"b'\"''')\n"
    )
    lstrip_dml = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("-- DELETE FROM t".lstrip("- "))\n'
    )
    post_def_global = (
        "from alembic import op\n"
        'SQL = "SELECT 1"\n'
        "def upgrade():\n    op.execute(SQL)\n"
        'SQL = "DELETE FROM t"\n'
    )
    walrus_dynamic = (
        "from alembic import op\n"
        'SQL = "SELECT 1"\n'
        "def upgrade():\n"
        "    if (SQL := load_sql()):\n"
        "        op.execute(SQL)\n"
    )
    branch_alias_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        "    if enabled:\n"
        "        run = op.get_bind().execute\n"
        '    run("DELETE FROM t")\n'
    )
    dict_key_iter = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = {"DELETE FROM t": "cleanup"}\n'
        "    for sql in stmts:\n"
        "        op.execute(sql)\n"
    )
    default_param_alias = (
        "from alembic import op\n"
        "def upgrade(run=op.execute):\n"
        '    run("DELETE FROM t")\n'
    )
    merge_stmt = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("MERGE INTO t USING s ON t.id=s.id WHEN MATCHED THEN DELETE")\n'
    )
    truncate_stmt = (
        'from alembic import op\ndef upgrade():\n    op.execute("TRUNCATE TABLE t")\n'
    )
    copy_stmt = (
        'from alembic import op\ndef upgrade():\n    op.execute("COPY t FROM STDIN")\n'
    )
    with_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("WITH dead AS (SELECT id FROM t) "'
        ' "DELETE FROM t WHERE id IN (SELECT id FROM dead)")\n'
    )
    with_select_fn = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("WITH ids AS (SELECT id FROM tasks) "'
        ' "SELECT backfill_task(id) FROM ids")\n'
    )
    chained_exec_alias = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = execute = op.execute\n"
        '    run("DELETE FROM t")\n'
    )
    late_closure_global = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        "    def run_sql():\n"
        "        op.execute(sql)\n"
        '    sql = "DELETE FROM t"\n'
        "    run_sql()\n"
    )
    class_helper_dml = (
        "from alembic import op\n"
        "class Helper:\n"
        "    @staticmethod\n"
        "    def run():\n"
        '        op.execute("DELETE FROM t")\n'
        "def upgrade():\n"
        "    Helper.run()\n"
    )
    mutated_dict = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    statements = {"SELECT 1": "read"}\n'
        '    statements.update({"DELETE FROM t": "bad"})\n'
        "    for sql in statements:\n"
        "        op.execute(sql)\n"
    )
    aliased_dict_mutation = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    statements = {"SELECT 1": "read"}\n'
        "    other = statements\n"
        '    other.update({"DELETE FROM t": "bad"})\n'
        "    for sql in statements:\n"
        "        op.execute(sql)\n"
    )
    comp_shadow = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        '    [op.execute(sql) for sql in ("UPDATE t SET x=1",)]\n'
    )
    lambda_shadow = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        '    (lambda sql: op.execute(sql))("DELETE FROM t")\n'
    )
    dollar_inside_ident = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT 1 AS foo$tag$; DELETE FROM t; SELECT 1 AS bar$tag$")\n'
    )
    set_join = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("".join({"DEL", "ETE FROM t"}))\n'
    )
    redefined_helper_var = (
        "from alembic import op\n"
        'helper = "SELECT 1"\n'
        "def helper():\n"
        "    return load_sql()\n"
        "def upgrade():\n"
        "    op.execute(helper())\n"
    )
    prepare_execute = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("PREPARE p AS DELETE FROM t")\n'
    )
    execute_prepared = (
        'from alembic import op\ndef upgrade():\n    op.execute("EXECUTE p")\n'
    )
    quoted_fn_call = (
        "from alembic import op\n"
        "def upgrade():\n    op.execute('SELECT \"refresh_permissions\"()')\n"
    )
    getattr_alias = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    execute = getattr(op, "execute")\n'
        '    execute("DELETE FROM t")\n'
    )
    unclosed_comment = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT 1 /* unclosed")\n'
    )
    unclosed_quote = (
        'from alembic import op\ndef upgrade():\n    op.execute("SELECT \'unclosed")\n'
    )
    unclosed_dollar = (
        'from alembic import op\ndef upgrade():\n    op.execute("SELECT $$unclosed")\n'
    )
    doubled_single_quote_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    op.execute(\"SELECT 'it''s'; DELETE FROM t\")\n"
    )
    doubled_double_quote_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    op.execute('''SELECT \"a\"\"b\"; DELETE FROM t''')\n"
    )
    tuple_concat_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ("SELECT 1",) + ("DELETE FROM tasks",)\n'
        "    for sql in stmts:\n"
        "        op.execute(sql)\n"
    )
    default_arg_exec = (
        "from alembic import op\n"
        'def upgrade(res=op.execute("DELETE FROM tasks")):\n'
        "    pass\n"
    )
    nested_default_exec = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    def _h(res=op.execute("DELETE FROM t")):\n'
        "        pass\n"
    )
    decorator_exec = (
        "from alembic import op\n"
        '@dec(op.execute("DELETE FROM t"))\n'
        "def upgrade():\n"
        "    pass\n"
    )
    scalars_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.get_bind().scalars("UPDATE t SET x=1 RETURNING id")\n'
    )
    e_string_escape = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    op.execute(r\"SELECT E'foo\\'; --bar'; DELETE FROM t\")\n"
    )
    ifexp_alias = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute if enabled else op.execute\n"
        '    run("DELETE FROM t")\n'
    )
    direct_import_op = (
        'from alembic.op import execute\ndef upgrade():\n    execute("DELETE FROM t")\n'
    )
    match_pattern_shadow = (
        "from alembic import op\n"
        "def upgrade(x):\n"
        '    sql = "SELECT 1"\n'
        "    match x:\n"
        "        case sql:\n"
        "            op.execute(sql)\n"
    )
    for_else_shadow = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    sql = "SELECT 1"\n'
        "    for sql in items():\n"
        "        pass\n"
        "    else:\n"
        "        op.execute(sql)\n"
    )
    star_import_op = (
        'from alembic.op import *\ndef upgrade():\n    execute("DELETE FROM t")\n'
    )
    executemany_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.get_bind().connection.cursor().executemany("UPDATE t SET x=%s", rows)\n'
    )
    partial_sink = (
        "from functools import partial\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    partial(op.execute, "DELETE FROM t")()\n'
    )
    cluster_ddl = (
        'from alembic import op\ndef upgrade():\n    op.execute("CLUSTER items")\n'
    )
    matview_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("CREATE MATERIALIZED VIEW mv AS SELECT * FROM items")\n'
    )
    values_fn = (
        "from alembic import op\n"
        "def upgrade():\n    op.execute(\"VALUES (setval('seq', 1, false))\")\n"
    )
    class_scope_leak = (
        "from alembic import op\n"
        'SQL = "DELETE FROM t"\n'
        "class H:\n"
        '    SQL = "SELECT 1"\n'
        "    def run(self):\n"
        "        op.execute(SQL)\n"
    )
    late_closure_alias = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = print\n"
        '    def inner():\n        run("DELETE FROM t")\n'
        "    run = op.execute\n"
        "    inner()\n"
    )
    for bad in (
        unmarked,
        const_dml,
        sa_bindparams_dml,
        driver_dml,
        do_loop,
        dynamic_helper,
        for_dml,
        bulk_dml,
        fake_string,
        empty_marker,
        while_loop,
        call_stmt,
        ctas_stmt,
        select_into,
        alter_using,
        refresh_mv,
        nested_comment,
        slice_bypass,
        pct_format,
        dot_format,
        join_fragments,
        reassigned_dyn,
        aug_assign_dml,
        partial_helper,
        shadowed_param,
        dynamic_loop_shadow,
        branch_reassigned,
        aliased_exec,
        loop_carried_dml,
        try_finally_dml,
        ctas_paren,
        select_fn,
        scalar_dml,
        explain_analyze,
        double_quoted_ident,
        lstrip_dml,
        post_def_global,
        walrus_dynamic,
        branch_alias_dml,
        dict_key_iter,
        default_param_alias,
        merge_stmt,
        truncate_stmt,
        copy_stmt,
        with_dml,
        with_select_fn,
        chained_exec_alias,
        late_closure_global,
        class_helper_dml,
        mutated_dict,
        aliased_dict_mutation,
        comp_shadow,
        lambda_shadow,
        dollar_inside_ident,
        set_join,
        redefined_helper_var,
        prepare_execute,
        execute_prepared,
        quoted_fn_call,
        getattr_alias,
        unclosed_comment,
        unclosed_quote,
        unclosed_dollar,
        doubled_single_quote_dml,
        doubled_double_quote_dml,
        tuple_concat_dml,
        default_arg_exec,
        nested_default_exec,
        decorator_exec,
        scalars_dml,
        e_string_escape,
        ifexp_alias,
        direct_import_op,
        match_pattern_shadow,
        for_else_shadow,
        star_import_op,
        executemany_dml,
        partial_sink,
        cluster_ddl,
        matview_dml,
        values_fn,
        class_scope_leak,
        late_closure_alias,
    ):
        assert len(migration_dml_violations(bad, "m.py")) == 1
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
        "def upgrade():\n"
        '    op.execute("CREATE TABLE t (c int GENERATED ALWAYS AS (1) STORED)")\n'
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
        "    for sql in statements:\n        op.execute(sql)\n"
        '    read_scalar = op.get_bind().execute(sa.text("SELECT 1")).scalar\n'
        '    read_scalar(); op.execute("UPDATE seed SET ok=1")  # bounded: 1 row\n'
    )
    assert migration_dml_violations(trigger_fn, "m.py") == []
    assert migration_dml_violations(inline_marked, "m.py") == []
    assert migration_dml_violations(above_marked, "m.py") == []
    assert migration_dml_violations(safe_generated, "m.py") == []
    assert strip_sql_non_top_level("SELECT 'it''s'") == "SELECT  "
    assert strip_sql_non_top_level('SELECT "a""b"') == "SELECT  _ident_ "
