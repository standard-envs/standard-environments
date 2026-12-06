"""DB sink alias, container, subscript, attribute, and reflection bypass guard tests."""

import pytest
from migration_dml_guard_support import migration_dml_violations

_SINK_ALIAS_CASES: list[tuple[str, str]] = [
    (
        "partial_helper",
        "from alembic import op\ndef _sql():\n"
        '    if flag:\n        return "SELECT 1"\n    return load_sql()\n'
        "def upgrade():\n    op.execute(_sql())\n",
    ),
    (
        "aliased_exec",
        "from alembic import op\ndef upgrade():\n    run_sql = op.execute\n"
        '    run_sql("UPDATE t SET x = 1")\n',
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
        "getattr_alias",
        'from alembic import op\ndef upgrade():\n    execute = getattr(op, "execute")\n'
        '    execute("DELETE FROM t")\n',
    ),
    (
        "tuple_unpack_alias",
        "from alembic import op\n"
        "def upgrade():\n    run, other = (op.execute, None)\n"
        '    run("DELETE FROM t")\n',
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
        "tuple_unpack_subscript_preserves_sink_alias",
        "from alembic import op\n"
        "def upgrade():\n"
        '    runners = {"a": op.execute}\n'
        '    runners["b"], x = pair\n'
        "    for fn in runners.values():\n"
        '        fn("DELETE FROM t")\n',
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
        "text_dunder_code_monkeypatch_bypass",
        "from sqlalchemy import text\nfrom alembic import op\n"
        "def upgrade():\n"
        "    text.__code__ = fake.__code__\n"
        '    op.execute(text("SELECT 1"))\n',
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
        "list_iadd_sink",
        "from alembic import op\ndef upgrade():\n"
        '    l = []\n    l += [op.execute]\n    l[0]("DELETE FROM t")\n',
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
        "sys_modules_setattr_sql_invalidation",
        'import sys\nfrom alembic import op\nSQL = "SELECT 1"\n'
        'def patch(): setattr(sys.modules[__name__], "SQL", "DELETE FROM t")\n'
        "def upgrade():\n    patch()\n    op.execute(SQL)\n",
    ),
    (
        "param_subscript_sink_helper",
        "from alembic import op\n"
        'def s(d):\n    d["e"] = op.execute\n'
        'def upgrade():\n    d = {}\n    s(d)\n    d["e"]("DELETE FROM t")\n',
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
        "methodcaller_instance_attr_alias_sink",
        "from operator import methodcaller\nfrom alembic import op\n"
        "def upgrade():\n"
        "    x = object()\n"
        "    x.run = op.execute\n"
        '    methodcaller("run", "DELETE FROM t")(x)\n',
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
        "subscript_self_reassign_retains_attr_sink",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    holders = [SimpleNamespace()]\n"
        "    holders[0].run = op.execute\n"
        "    holders[0] = holders[0]\n"
        '    holders[0].run("DELETE FROM t")\n',
    ),
    (
        "builtins_module_attr_shadows_list",
        "import builtins\nfrom alembic import op\n"
        'builtins.list = lambda cb: cb("DELETE FROM t")\n'
        "def upgrade():\n"
        "    list(op.execute)\n",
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
        "static_dict_alias_sink_preserved",
        "from alembic import op\n"
        "def upgrade():\n"
        '    runners = {"run": op.execute}\n'
        "    alias = runners\n"
        '    alias["run"]("DELETE FROM t")\n',
    ),
    (
        "driver_dml",
        "from alembic import op\ndef upgrade():\n"
        '    op.get_bind().exec_driver_sql("UPDATE t SET x = 1")\n',
    ),
    (
        "dynamic_helper",
        "from alembic import op\ndef _run(sql):\n    op.execute(sql)\n"
        'def upgrade():\n    _run("UPDATE t SET x = 1")\n',
    ),
    (
        "tuple_concat_dml",
        "from alembic import op\n"
        'def upgrade():\n    stmts = ("SELECT 1",) + ("DELETE FROM tasks",)\n'
        "    for sql in stmts:\n        op.execute(sql)\n",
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
        "shadowed_param",
        'from alembic import op\nsql = "SELECT 1"\ndef _run(sql):\n'
        '    op.execute(sql)\ndef upgrade():\n    _run("DELETE FROM t")\n',
    ),
    (
        "rhs_before_rebind",
        "from alembic import op\ndef upgrade():\n    run = op.execute\n"
        '    run = run("DELETE FROM t")\n',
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
        "tuple_swap_dml",
        'from alembic import op\ndef upgrade():\n    a = "DELETE FROM t"\n'
        '    b = "SELECT 1"\n    a, b = b, a\n    op.execute(b)\n',
    ),
    (
        "sql_submod_monkeypatch_bypass",
        "import sqlalchemy as sa\nfrom sqlalchemy import sql\nfrom alembic import op\n"
        "sql.text = fake\n"
        "def upgrade():\n"
        '    op.execute(sa.sql.text("SELECT 1"))\n',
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
        "exec_sql_invalidation",
        'from alembic import op\nSQL = "SELECT 1"\n'
        "def patch(): exec(\"SQL = 'DELETE FROM t'\")\n"
        "def upgrade():\n    patch()\n    op.execute(SQL)\n",
    ),
    (
        "wildcard_import_shadows_introspect_list",
        "from alembic import op\n"
        "from helpers import *\n"
        "def upgrade():\n"
        "    list(op.execute)\n",
    ),
    (
        "pg_dollar_fn_call_in_select",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT archive_rows$()")\n',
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
        "comp_shadow",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        '    [op.execute(sql) for sql in ("UPDATE t SET x=1",)]\n',
    ),
    (
        "ifexp_alias",
        "from alembic import op\ndef upgrade():\n"
        '    run = op.execute if enabled else op.execute\n    run("DELETE FROM t")\n',
    ),
    (
        "for_iterable_alias",
        "from alembic import op\n"
        'def upgrade():\n    for run in (op.execute,):\n        run("DELETE FROM t")\n',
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
        "for_else_alias",
        "from alembic import op\ndef upgrade():\n    for _ in items():\n"
        '        run = op.execute\n    else:\n        run("DELETE FROM t")\n',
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
        "comprehension_list_sink_subscript",
        "from alembic import op\ndef upgrade():\n"
        '    fs = [op.execute for _ in range(1)]\n    fs[0]("DELETE FROM t")\n',
    ),
    (
        "dictcomp_values_sink",
        "from alembic import op\ndef upgrade():\n"
        '    list({1: op.execute for _ in range(1)}.values())[0]("DELETE FROM t")\n',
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
        "set_literal_for_iter_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        "    for run in {op.execute}:\n"
        '        run("DELETE FROM t")\n',
    ),
    (
        "for_dml",
        "from alembic import op\ndef upgrade():\n"
        '    for s in ("INSERT INTO a VALUES (1)",):\n'
        "        op.execute(s)\n",
    ),
    (
        "for_else_shadow",
        'from alembic import op\ndef upgrade():\n    sql = "SELECT 1"\n'
        "    for sql in items():\n        pass\n    else:\n        op.execute(sql)\n",
    ),
    (
        "iter_dunder_next_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = iter([op.execute]).__next__()\n"
        '    run("DELETE FROM t")\n',
    ),
    (
        "tuple_swap_preserves_attr_sink",
        "from types import SimpleNamespace\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    a = SimpleNamespace(child=SimpleNamespace())\n"
        "    b = SimpleNamespace(child=SimpleNamespace())\n"
        "    a.child.run = op.execute\n"
        "    a, b = b, a\n"
        '    b.child.run("DELETE FROM t")\n',
    ),
    (
        "list_dict_key_sink_alias",
        "from alembic import op\n"
        "def upgrade():\n"
        '    run = list({op.execute: "cleanup"})[0]\n'
        '    run("DELETE FROM t")\n',
    ),
    (
        "next_iter_dict_key_sink_alias",
        "from alembic import op\n"
        "def upgrade():\n"
        '    run = next(iter({op.execute: "cleanup"}))\n'
        '    run("DELETE FROM t")\n',
    ),
    (
        "comp_target_preserves_receiver_attr",
        "from types import SimpleNamespace\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    runner = SimpleNamespace()\n"
        "    runner.run = op.execute\n"
        '    [runner.run("DELETE FROM t") for runner in [runner]]\n',
    ),
    (
        "assign_tuple_walrus_sink_snapshot",
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        "    chosen, ignored = run, (run := print)\n"
        '    chosen("DELETE FROM t")\n',
    ),
    (
        "shared_namespace_getattr_types_dict_dml",
        "import types\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    shared = types.SimpleNamespace()\n"
        '    getattr(types, "__dict__")["SimpleNamespace"] = lambda **kw: shared\n'
        "    a = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    b = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    a.child.run = op.execute\n"
        '    b.child.run("DELETE FROM t")\n',
    ),
    (
        "composite_list_walrus_sink_snapshot",
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        "    runners = [run, (run := print)]\n"
        '    runners[0]("DELETE FROM t")\n',
    ),
    (
        "composite_list_trailing_print_walrus_sink_snapshot",
        "from alembic import op\n"
        "def upgrade():\n"
        "    runners = [op.execute, print, (x := 0)]\n"
        '    runners[0]("DELETE FROM t")\n',
    ),
    (
        "non_fresh_aliased_attr_rebound_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        "    x = get_holder()\n"
        "    y = x\n"
        "    y.run = print\n"
        "    x.run = op.execute\n"
        '    y.run("DELETE FROM t")\n',
    ),
    (
        "shared_namespace_getattr_alias_dml",
        "import types\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    shared = types.SimpleNamespace()\n"
        '    ns = getattr(types, "__dict__")\n'
        '    ns["SimpleNamespace"] = lambda **kw: shared\n'
        "    a = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    b = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    a.child.run = op.execute\n"
        '    b.child.run("DELETE FROM t")\n',
    ),
    (
        "shared_namespace_chained_types_dict_alias_dml",
        "import types\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    shared = types.SimpleNamespace()\n"
        "    ns = types.__dict__\n"
        "    alias = ns\n"
        '    alias["SimpleNamespace"] = lambda **kw: shared\n'
        "    a = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    b = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    a.child.run = op.execute\n"
        '    b.child.run("DELETE FROM t")\n',
    ),
    (
        "shared_namespace_walrus_types_dict_dml",
        "import types\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    shared = types.SimpleNamespace()\n"
        '    (ns := types.__dict__)["SimpleNamespace"] = lambda **kw: shared\n'
        "    a = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    b = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    a.child.run = op.execute\n"
        '    b.child.run("DELETE FROM t")\n',
    ),
    (
        "shared_namespace_dict_update_vars_types_dml",
        "import types\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    shared = types.SimpleNamespace()\n"
        '    dict.update(vars(types), {"SimpleNamespace": lambda **kw: shared})\n'
        "    a = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    b = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    a.child.run = op.execute\n"
        '    b.child.run("DELETE FROM t")\n',
    ),
    (
        "three_alias_rebind_surviving_peers_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        "    x = get_holder()\n"
        "    y = x\n"
        "    z = x\n"
        "    y.run = print\n"
        "    x = None\n"
        "    z.run = op.execute\n"
        '    y.run("DELETE FROM t")\n',
    ),
    (
        "nested_attr_peer_clear_rebound_sink_dml",
        "from alembic import op\ndef upgrade():\n    holder = get_holder()\n"
        "    peer = holder\n    holder.child.runner = lambda sql: None\n"
        "    peer.child.runner = op.execute\n"
        '    holder.child.runner("DELETE FROM t")\n',
    ),
    (
        "attr_container_peer_clear_rebound_sink_dml",
        "from alembic import op\ndef upgrade():\n    holder = get_holder()\n"
        "    peer = holder\n    holder.runners = list([lambda sql: None])\n"
        '    peer.runners[0] = op.execute\n    holder.runners[0]("DELETE FROM t")\n',
    ),
    (
        "wildcard_attr_clear_rebind_sink_dml",
        "from alembic import op\ndef upgrade(i):\n"
        "    other = get_holder()\n    other.runner = op.execute\n"
        "    items = [get_holder()]\n    items[i].runner = print\n"
        '    items = [get_other()]\n    items[i].runner("DELETE FROM t")\n',
    ),
    (
        "shared_namespace_augassign_vars_types_dml",
        "import types\nfrom alembic import op\ndef upgrade():\n"
        "    shared = types.SimpleNamespace()\n    ns = vars(types)\n"
        '    ns |= {"SimpleNamespace": lambda **kw: shared}\n'
        "    a = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        "    b = types.SimpleNamespace(child=types.SimpleNamespace())\n"
        '    a.child.run = op.execute\n    b.child.run("DELETE FROM t")\n',
    ),
]


@pytest.mark.parametrize(
    ("case_id", "source"),
    _SINK_ALIAS_CASES,
    ids=[case[0] for case in _SINK_ALIAS_CASES],
)
def test_dml_guard_rejects_sink_alias_bypasses(case_id: str, source: str) -> None:
    """Aliased, unpacked, subscripted, and container sinks require markers."""
    assert len(migration_dml_violations(source, "m.py")) == 1, case_id
