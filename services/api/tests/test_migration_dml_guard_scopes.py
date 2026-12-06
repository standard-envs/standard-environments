"""Control-flow, loop, closure, class, helper, walrus, and fresh-shadow guard tests."""

import pytest
from migration_dml_guard_support import migration_dml_violations

_SCOPE_AND_FLOW_CASES: list[tuple[str, str]] = [
    (
        "unpacked_tuple_loop_dml",
        "from alembic import op\n"
        'def upgrade():\n    for verb, suffix in (("DEL", "ETE FROM t"),):\n'
        "        op.execute(verb + suffix)\n",
    ),
    (
        "branch_alias_dml",
        "from alembic import op\ndef upgrade():\n    run = op.execute\n"
        "    if enabled:\n        run = op.get_bind().execute\n"
        '    run("DELETE FROM t")\n',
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
        "global_holder_attr_bypass",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "holder = SimpleNamespace()\n"
        "holder.run = op.execute\n"
        "def upgrade():\n"
        "    global holder\n"
        '    holder.run("DELETE FROM t")\n',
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
        "self_shadowed_loop_alias",
        "from alembic import op\ndef upgrade():\n"
        '    run = op.execute\n    for run in (run,):\n        run("DELETE FROM t")\n',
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
        "module_dict_update_no_global",
        "from alembic import op\n"
        'QUERIES = {"SELECT 1": 1}\n'
        'def setup():\n    QUERIES.update({"DELETE FROM t": 1})\n'
        "def upgrade():\n    setup()\n"
        "    for q in QUERIES:\n        op.execute(q)\n",
    ),
    (
        "helper_mut_call_attr_sink",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "R = SimpleNamespace(update=lambda: None)\n"
        "def setup():\n    R.update()\n    R.run = op.execute\n"
        'def upgrade():\n    setup()\n    R.run("DELETE FROM t")\n',
    ),
    (
        "nested_nonlocal_sink",
        "from alembic import op\n"
        "def upgrade():\n    f = print\n"
        "    def s():\n        nonlocal f\n        f = op.execute\n"
        '    s()\n    f("DELETE FROM t")\n',
    ),
    (
        "helper_return_sink",
        "from alembic import op\n"
        "def g():\n    return op.execute\n"
        'def upgrade():\n    g()("UPDATE t SET x = 1")\n',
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
        "module_helper_default_sink_return",
        "from alembic import op\ndef get(f=op.execute): return f\n"
        'def upgrade(): get()("DELETE FROM t")\n',
    ),
    (
        "comprehension_loop_sink_call",
        "from alembic import op\ndef upgrade():\n"
        '    [f("DELETE FROM t") for f in [op.execute]]\n',
    ),
    (
        "generator_comp_tuple_sink",
        "from alembic import op\ndef upgrade():\n"
        '    tuple(op.execute for _ in range(1))[0]("DELETE FROM t")\n',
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
        "globals_alias_bitor_augassign_sql_override",
        "from alembic import op\n"
        'SQL = "SELECT 1"\n'
        "ns = globals()\n"
        'ns |= {"SQL": "DELETE FROM t"}\n'
        "def upgrade():\n"
        "    op.execute(SQL)\n",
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
        "fresh_shared_dunder_spec_arg",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n"
        "    a = SimpleNamespace(child=__spec__)\n"
        "    b = SimpleNamespace(child=__spec__)\n"
        "    a.child.run = op.execute\n"
        '    b.child.run("DELETE FROM t")\n',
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
        "tuple_walrus_left_to_right_alias_propagation",
        "from alembic import op\n"
        "def upgrade():\n"
        "    _run = None\n"
        "    _ = (_run := op.execute, alias := _run)\n"
        '    alias("DELETE FROM t")\n',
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
    (
        "inplace_dunder_ior_fresh_shadow",
        "from alembic import op\n"
        "def upgrade():\n"
        "    class C:\n        pass\n"
        "    a = C()\n    b = C()\n"
        "    a.children = {}\n    b.children = a.children\n"
        "    a.children.__ior__(b.children)\n"
        '    b.children["x"] = op.execute\n'
        '    a.children["x"]("DELETE FROM t")\n',
    ),
    (
        "inplace_dunder_iadd_fresh_shadow",
        "from alembic import op\n"
        "def upgrade():\n"
        "    class C:\n        pass\n"
        "    a = C()\n    b = C()\n"
        "    a.items = []\n    b.items = a.items\n"
        "    a.items.__iadd__(b.items)\n"
        "    b.items.append(op.execute)\n"
        '    a.items[0]("DELETE FROM t")\n',
    ),
    (
        "while_loop",
        "from alembic import op\n"
        'def upgrade():\n    while True:\n        op.execute("SELECT 1")\n',
    ),
    (
        "loop_alt_fstring_dml",
        "from alembic import op\n"
        'def upgrade():\n    for verb in ("DEL", "SELECT 1 -- note"):\n'
        '        op.execute(f"{verb}ETE FROM t")\n',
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
        "match_pattern_shadow",
        'from alembic import op\ndef upgrade(x):\n    sql = "SELECT 1"\n'
        "    match x:\n        case sql:\n            op.execute(sql)\n",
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
        "union_except_fn_bypass",
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("SELECT 1 EXCEPT (SELECT pg_terminate_backend(1))")\n',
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
        "walrus_direct_call",
        "from alembic import op\ndef upgrade():\n"
        '    (run := op.execute)("DELETE FROM t")\n',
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
        "fresh_module_shared_wrapper",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "shared = C()\n"
        "def upgrade():\n    holder = SimpleNamespace(ref=shared)\n"
        '    shared.run = op.execute\n    holder.ref.run("DELETE FROM t")\n',
    ),
    (
        "fresh_vars_update_escape",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n    one = SimpleNamespace()\n    c = make()\n"
        "    vars(one).update(child=c)\n    c.run = op.execute\n"
        '    one.child.run("DELETE FROM t")\n',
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
        "fresh_nonlocal_rebind",
        "from types import SimpleNamespace\nfrom alembic import op\n"
        "def upgrade():\n    a = SimpleNamespace()\n    b = SimpleNamespace()\n"
        "    def h():\n        nonlocal b\n        b = a\n"
        '    h()\n    a.g = op.execute\n    b.g("DELETE FROM t")\n',
    ),
    (
        "global_rebound_helper_sql",
        'from alembic import op\ndef q(): return "SELECT 1"\n'
        'def patch():\n    global q\n    q = lambda: "DELETE FROM t"\n'
        "def upgrade():\n    patch()\n    op.execute(q())\n",
    ),
    (
        "globals_update_mod_sql_invalidation",
        'from alembic import op\nSQL = "SELECT 1"\n'
        'def patch(): globals().update({"SQL": "DELETE FROM t"})\n'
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
        "module_level_global_sql_helper_call",
        'from alembic import op\nsql = "SELECT 1"\n'
        'def f():\n    global sql\n    sql = "DELETE FROM t"\n'
        "f()\nop.execute(sql)\ndef upgrade(): pass\n",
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
        "walrus_call_before_rebinding",
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        '    results = (run("DELETE FROM t"), (run := print))\n',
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
        "augassign_preserves_attr_sink",
        "from types import SimpleNamespace\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    holders = [SimpleNamespace()]\n"
        "    holders[0].run = op.execute\n"
        "    holders += []\n"
        '    holders[0].run("DELETE FROM t")\n',
    ),
    (
        "augassign_mult_preserves_attr_sink",
        "from types import SimpleNamespace\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    holders = [SimpleNamespace()]\n"
        "    holders[0].run = op.execute\n"
        "    holders *= 1\n"
        '    holders[0].run("DELETE FROM t")\n',
    ),
    (
        "decorator_before_default_walrus",
        "from alembic import op\n"
        "def decorate(v):\n    return lambda fn: fn\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        '    @decorate(run("DELETE FROM t"))\n'
        "    def helper(x=(run := print)):\n        pass\n",
    ),
    (
        "explicit_dunder_setattr_fresh_shadow",
        "from types import SimpleNamespace\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    a = SimpleNamespace(child=SimpleNamespace())\n"
        "    b = SimpleNamespace(child=SimpleNamespace())\n"
        '    a.__setattr__("child", b.child)\n'
        "    b.child.run = op.execute\n"
        '    a.child.run("DELETE FROM t")\n',
    ),
    (
        "aliased_setattr_builtins_type_shadow",
        "import builtins\n"
        "from builtins import setattr as patch\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    patch(builtins, "type", lambda cb: cb("DELETE FROM t"))\n'
        "    type(op.execute)\n",
    ),
    (
        "lambda_body_walrus_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        '    (lambda: ((run := op.execute), run("DELETE FROM t")))()\n',
    ),
    (
        "match_guard_helper_sink_effect",
        "from alembic import op\n"
        "def attach(d):\n"
        '    d["run"] = op.execute\n'
        "def upgrade():\n"
        "    d = {}\n"
        "    match 1:\n"
        '        case x if (attach(x), x["run"]("DELETE FROM t")):\n'
        "            pass\n",
    ),
    (
        "operator_setitem_globals_dml",
        "import operator\n"
        "from alembic import op\n"
        'SQL = "SELECT 1"\n'
        "def upgrade():\n"
        '    operator.setitem(globals(), "SQL", "DELETE FROM t")\n'
        "    op.execute(SQL)\n",
    ),
    (
        "lambda_walrus_restores_dropped_sink",
        "from alembic import op\n"
        "def upgrade():\n"
        "    run = op.execute\n"
        '    (lambda: ((run := print), (run := op.execute), run("DELETE FROM t")))()\n',
    ),
    (
        "closure_before_container_def_dml",
        "from alembic import op\ndef upgrade():\n    def push():\n        stmts.append("
        '"DELETE FROM t")\n    stmts = ["SELECT 1"]\n    push()\n    for s in stmts:\n'
        "        op.execute(s)\n",
    ),
    (
        "closure_before_container_rebind_dml",
        'from alembic import op\ndef upgrade():\n    stmts = ["SELECT 0"]\n'
        '    def push():\n        stmts.append("DELETE FROM t")\n'
        '    stmts = ["SELECT 1"]\n    push()\n    for s in stmts:\n'
        "        op.execute(s)\n",
    ),
    (
        "closure_before_container_lambda_dml",
        "from alembic import op\ndef upgrade():\n    push = lambda: stmts.append("
        '"DELETE FROM t")\n    stmts = ["SELECT 1"]\n    push()\n    for s in stmts:\n'
        "        op.execute(s)\n",
    ),
    (
        "closure_before_container_module_dml",
        'from alembic import op\ndef push():\n    stmts.append("DELETE FROM t")\n'
        'stmts = ["SELECT 1"]\npush()\nfor s in stmts:\n    op.execute(s)\n',
    ),
]


@pytest.mark.parametrize(
    ("case_id", "source"),
    _SCOPE_AND_FLOW_CASES,
    ids=[case[0] for case in _SCOPE_AND_FLOW_CASES],
)
def test_dml_guard_rejects_scope_and_flow_bypasses(case_id: str, source: str) -> None:
    """Loops, closures, helpers, walrus order, and fresh shadows fail closed."""
    assert len(migration_dml_violations(source, "m.py")) == 1, case_id
