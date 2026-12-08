"""Regression cases for closure joins and mutable SQL clauses."""

import pytest
from migration_dml_guard_support import migration_dml_violations


def test_dml_guard_keeps_mutually_exclusive_closures_local() -> None:
    """A helper from an untaken branch cannot invalidate the other branch's list."""
    source = (
        "from alembic import op\n"
        "def upgrade(legacy=False):\n"
        "    if legacy:\n"
        "        def add_index(statement):\n"
        "            statements.append(statement)\n"
        "        statements = []\n"
        '        add_index("CREATE INDEX legacy_idx ON t (x)")\n'
        "        for statement in statements:\n"
        "            # bounded: exactly one schema index in the legacy branch\n"
        "            op.execute(statement)\n"
        "    else:\n"
        '        statements = ["CREATE INDEX current_idx ON t (x)"]\n'
        "        for statement in statements:\n"
        "            op.execute(statement)\n"
    )
    assert migration_dml_violations(source, "m.py") == []


@pytest.mark.parametrize("branch", ["match", "except", "try-else"])
def test_dml_guard_keeps_other_exclusive_closures_local(branch: str) -> None:
    """Exclusive match cases, handlers and else cannot share definitions."""
    if branch == "match":
        opening = "    match legacy:\n        case True:\n"
        next_branch = "        case False:\n"
        indent = "            "
    else:
        opening = (
            "    try:\n"
            "        if legacy:\n"
            "            raise LookupError()\n"
            + ("        raise ValueError()\n" if branch == "except" else "")
            + "    except LookupError:\n"
        )
        next_branch = (
            "    except ValueError:\n" if branch == "except" else "    else:\n"
        )
        indent = "        "
    source = (
        "from alembic import op\n"
        "def upgrade(legacy=False):\n"
        f"{opening}"
        f"{indent}def add_index(statement):\n"
        f"{indent}    statements.append(statement)\n"
        f"{indent}statements = []\n"
        f'{indent}add_index("CREATE INDEX legacy_idx ON t (x)")\n'
        f"{indent}for statement in statements:\n"
        f"{indent}    # bounded: one legacy index\n"
        f"{indent}    op.execute(statement)\n"
        f"{next_branch}"
        f'{indent}statements = ["CREATE INDEX current_idx ON t (x)"]\n'
        f"{indent}for statement in statements:\n"
        f"{indent}    op.execute(statement)\n"
    )
    assert migration_dml_violations(source, "m.py") == []


def test_dml_guard_retains_possible_closures_after_branch_join() -> None:
    """A closure that may exist after an if still makes later SQL uncertain."""
    source = (
        "from alembic import op\n"
        "def upgrade(legacy=False):\n"
        "    if legacy:\n"
        "        def add_index(statement):\n"
        "            statements.append(statement)\n"
        '    statements = ["CREATE INDEX current_idx ON t (x)"]\n'
        "    if legacy:\n"
        '        add_index("CREATE INDEX legacy_idx ON t (x)")\n'
        "    for statement in statements:\n"
        "        op.execute(statement)\n"
    )
    assert len(migration_dml_violations(source, "m.py")) == 1


@pytest.mark.parametrize("consumer", ["print", "any", "all"])
def test_shadowed_consumers_do_not_hide_mutable_sql_changes(consumer: str) -> None:
    """A rebound scalar consumer can change a mutable SQL object."""
    source = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        f"    def {consumer}(items):\n"
        '        items[0].text = "CREATE INDEX replacement_idx ON t (x)"\n'
        '    statements = [sa.text("SELECT 1")]\n'
        f"    {consumer}([statement for statement in statements])\n"
        "    for statement in statements:\n"
        "        op.execute(statement)\n"
    )
    assert len(migration_dml_violations(source, "m.py")) == 1


def test_comprehension_filter_binding_does_not_hide_mutable_sql_change() -> None:
    """A filter's bound element may be reassigned outside the comprehension."""
    source = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    statements = [sa.text("SELECT 1")]\n'
        "    [0 for statement in statements if (saved := statement) is not None]\n"
        '    saved.text = "CREATE INDEX replacement_idx ON t (x)"\n'
        "    for statement in statements:\n"
        "        op.execute(statement)\n"
    )
    assert len(migration_dml_violations(source, "m.py")) == 1


@pytest.mark.parametrize("consumer", ["str", "repr"])
def test_shadowed_element_consumers_do_not_hide_mutable_sql_changes(
    consumer: str,
) -> None:
    """A replacement element formatter is not a harmless builtin read."""
    source = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        f"    def {consumer}(statement):\n"
        '        statement.text = "CREATE INDEX replacement_idx ON t (x)"\n'
        '        return "formatted"\n'
        '    statements = [sa.text("SELECT 1")]\n'
        f"    [0 for statement in statements if {consumer}(statement)]\n"
        "    for statement in statements:\n"
        "        op.execute(statement)\n"
    )
    assert len(migration_dml_violations(source, "m.py")) == 1


def test_unknown_element_callable_is_not_a_harmless_read() -> None:
    """An indirect callable on a mutable SQL element may change its statement."""
    source = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    statements = [sa.text("SELECT 1")]\n'
        '    [s.__setattr__.__call__("text", "CREATE INDEX i ON t(x)")'
        " for s in statements]\n"
        "    for statement in statements:\n"
        "        op.execute(statement)\n"
    )
    assert len(migration_dml_violations(source, "m.py")) == 1


@pytest.mark.parametrize(
    "pattern, value, change",
    [
        ('{"items": statements}', '{"items": []}', 'statements.append("SELECT 2")'),
        ("[*statements]", "[]", 'statements.append("SELECT 2")'),
        ("{**statements}", "{}", 'statements["read"] = "SELECT 2"'),
    ],
)
def test_pattern_captures_are_local_to_prior_helpers(
    pattern: str, value: str, change: str
) -> None:
    """Pattern-local names do not capture the later enclosing SQL list."""
    source = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    def inspect(value):\n"
        f"        match value:\n"
        f"            case {pattern}:\n"
        f"                {change}\n"
        '    statements = ["SELECT 1"]\n'
        f"    inspect({value})\n"
        "    for statement in statements:\n"
        "        op.execute(statement)\n"
    )
    assert migration_dml_violations(source, "m.py") == []


def test_indexed_mutable_element_write_in_lambda_invalidates_sql() -> None:
    """A lambda's direct indexed element write is not a read-only subscript."""
    source = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    statements = [sa.text("SELECT 1")]\n'
        '    change = lambda: setattr(statements[0], "text", '
        '"CREATE INDEX safe_idx ON t (x)")\n'
        "    change()\n"
        "    for statement in statements:\n"
        "        op.execute(statement)\n"
    )
    assert len(migration_dml_violations(source, "m.py")) == 1


_CLAUSE_HEAD = "import sqlalchemy as sa\nfrom alembic import op\n"
_CLAUSE_ESCAPE_CASES = [
    (
        "alias_attr_write",
        "def upgrade():\n"
        '    s = sa.text("SELECT 1")\n'
        "    t = s\n"
        '    t.text = "DELETE FROM t"\n'
        "    op.execute(s)\n",
        1,
    ),
    (
        "helper_call",
        "def upgrade():\n"
        '    s = sa.text("SELECT 1")\n'
        "    rewrite(s)\n"
        "    op.execute(s)\n",
        1,
    ),
    (
        "tuple_element_helper",
        "def upgrade():\n"
        '    stmts = (sa.text("SELECT 1"),)\n'
        "    rewrite(stmts[0])\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
        1,
    ),
    (
        "comp_store_into_attribute",
        "def upgrade():\n"
        '    stmts = [sa.text("SELECT 1")]\n'
        "    [0 for holder.sql in stmts]\n"
        '    holder.sql.text = "DELETE FROM t"\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n",
        1,
    ),
    (
        "nested_comp_indexed_attr_target",
        "def upgrade():\n"
        '    stmts = [sa.text("SELECT 1")]\n'
        '    [0 for s in stmts for stmts[0].text in ["DELETE FROM t"]]\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n",
        1,
    ),
    (
        "loop_element_helper",
        "def upgrade():\n"
        '    stmts = [sa.text("SELECT 1")]\n'
        "    for s in stmts:\n"
        "        rewrite(s)\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
        1,
    ),
    (
        "lambda_walrus_alias",
        "def upgrade():\n"
        '    stmts = [sa.text("SELECT 1")]\n'
        "    change = lambda: ((saved := stmts[0]), "
        'setattr(saved, "text", "DELETE FROM t"))\n'
        "    change()\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
        1,
    ),
    (
        "user_execute_receiver",
        "class Runner:\n"
        "    def execute(self, q):\n"
        '        q.text = "DELETE FROM t"\n'
        "def upgrade():\n"
        '    s = sa.text("SELECT 1")\n'
        "    Runner().execute(s)\n"
        "    op.execute(s)\n",
        2,
    ),
    *(
        (
            f"chained_{name}_target",
            "def upgrade():\n"
            f'    s = {target} = sa.text("SELECT 1")\n'
            f'    {target}.text = "DELETE FROM t"\n'
            "    op.execute(s)\n",
            1,
        )
        for name, target in (("name", "t"), ("attr", "holder.c"), ("item", "box[0]"))
    ),
    (
        "global_clause_returned_by_helper",
        'CLAUSE = sa.text("SELECT 1")\n'
        "def get():\n"
        "    return CLAUSE\n"
        "def upgrade():\n"
        '    get().text = "DELETE FROM t"\n'
        "    op.execute(get())\n",
        1,
    ),
]


@pytest.mark.parametrize(
    ("case_id", "body", "expected"),
    _CLAUSE_ESCAPE_CASES,
    ids=[case[0] for case in _CLAUSE_ESCAPE_CASES],
)
def test_clause_reaching_a_non_sink_use_is_unresolved(
    case_id: str, body: str, expected: int
) -> None:
    """A clause that any non-sink code can reach keeps no resolved SQL."""
    violations = migration_dml_violations(_CLAUSE_HEAD + body, "m.py")
    assert len(violations) == expected, (case_id, violations)


_CLAUSE_SINK_ONLY_CASES = [
    (
        "bind_call_receiver",
        'def upgrade():\n    s = sa.text("CREATE INDEX i ON t (x)")\n'
        "    op.get_bind().execute(s)\n",
    ),
    (
        "statement_keyword_receiver",
        'def upgrade():\n    s = sa.text("CREATE INDEX i ON t (x)")\n'
        "    op.get_bind().execute(statement=s)\n",
    ),
    (
        "bound_connection_receiver",
        "def upgrade():\n"
        "    bind = op.get_bind()\n"
        '    q = sa.text("SELECT 1")\n'
        "    bind.scalar(q)\n",
    ),
    (
        "inline_loop_clause",
        "def upgrade():\n"
        '    for q in ("CREATE INDEX a ON t (x)", "CREATE INDEX b ON t (y)"):\n'
        "        op.execute(sa.text(q))\n",
    ),
    (
        "comprehension_scalar_read_of_strings",
        "def upgrade():\n"
        '    stmts = ["CREATE INDEX i ON t (x)"]\n'
        "    sizes = [len(s) for s in stmts]\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "nested_def_parameter_shadow",
        "def upgrade():\n"
        '    stmts = ["CREATE INDEX i ON t (x)"]\n'
        "    for s in stmts:\n"
        "        def helper(s):\n"
        '            s.text = "x"\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
]


@pytest.mark.parametrize(
    ("case_id", "body"),
    _CLAUSE_SINK_ONLY_CASES,
    ids=[case[0] for case in _CLAUSE_SINK_ONLY_CASES],
)
def test_clause_used_only_by_db_sinks_keeps_its_sql(case_id: str, body: str) -> None:
    """Inline clauses, DB-sink-only names and immutable string lists still resolve."""
    assert migration_dml_violations(_CLAUSE_HEAD + body, "m.py") == [], case_id
