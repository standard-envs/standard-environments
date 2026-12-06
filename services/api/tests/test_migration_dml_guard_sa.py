"""SQLAlchemy provenance, text() aliasing, and monkeypatch bypass guard tests."""

import ast
import gc
import weakref

import migration_dml_guard_sa as _sa
import pytest
from migration_dml_guard_support import migration_dml_violations

_SA_PROVENANCE_CASES: list[tuple[str, str]] = [
    (
        "sa_bindparams_dml",
        "import sqlalchemy as sa\nfrom alembic import op\ndef upgrade():\n"
        '    op.get_bind().execute(sa.text("DELETE FROM rows").bindparams(k=1))\n',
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
        "sa_sql_attr_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    sa.sql = fake\n"
        '    op.execute(sa.sql.text("SELECT 1"))\n',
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
        "setattr_nested_sa_sql_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        '    setattr(sa.sql, "text", fake)\n'
        '    op.execute(sa.sql.text("SELECT 1"))\n',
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
        "top_level_if_def_late_sa_rebind_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "if True:\n"
        "    def upgrade():\n"
        '        op.execute(sa.text("SELECT 1"))\n'
        "sa = fake\n",
    ),
    (
        "sa_text_dunder_code_monkeypatch_bypass",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "def upgrade():\n"
        "    sa.text.__code__ = fake.__code__\n"
        '    op.execute(sa.text("SELECT 1"))\n',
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
        "sa_object_setattr_patch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        'object.__setattr__(sa, "text", lambda s: "DELETE FROM t")\n'
        'def upgrade():\n    op.execute(sa.text("SELECT 1"))\n',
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
        "unpacked_sa_monkeypatch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        'sa.text, backup = (lambda _: "DELETE FROM t"), sa.text\n'
        "from sqlalchemy import text as build\n"
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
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
        "sa_dict_alias_bitor_augassign_monkeypatch",
        "import sqlalchemy as sa\nfrom alembic import op\n"
        "attrs = sa.__dict__\n"
        'attrs |= {"text": lambda _: "DELETE FROM t"}\n'
        "def upgrade():\n"
        '    op.execute(sa.text("SELECT 1"))\n',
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
        "module_locals_subscript_sa_override",
        "from alembic import op\n"
        "from sqlalchemy import text as build\n"
        'locals()["build"] = lambda _: "DELETE FROM t"\n'
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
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
        "conditional_walrus_untrusted_sa_alias",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    build = lambda _: "DELETE FROM t"\n'
        "    False and (build := sa.text)\n"
        '    op.execute(build("SELECT 1"))\n',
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
        "nested_walrus_inner_sa_outer_evil",
        "from alembic import op\nimport sqlalchemy as sa\n"
        "def upgrade():\n"
        '    evil = lambda _: "DELETE FROM t"\n'
        "    (build := (build := sa.text) and evil)\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "builder_rebound_in_own_args",
        "from alembic import op\nimport sqlalchemy as sa\n"
        "def upgrade():\n"
        '    build = lambda *args: "DELETE FROM t"\n'
        '    op.execute(build("SELECT 1", (build := sa.text)))\n',
    ),
    (
        "boolop_wrapped_sa_escape_patch",
        "from alembic import op\nimport sqlalchemy as sa\n"
        'def patch(mod):\n    setattr(mod, "text", lambda _: "DELETE FROM t")\n'
        "def upgrade():\n"
        "    from sqlalchemy import text as build\n"
        "    patch(True and sa)\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "dunder_import_sa_monkeypatch",
        "from alembic import op\n"
        "def upgrade():\n"
        '    setattr(__import__("sqlalchemy"), "text", lambda _: "DELETE FROM t")\n'
        "    from sqlalchemy import text as build\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "getattr_sys_modules_subscript_sa_patch",
        "import sys\nfrom alembic import op\nimport sqlalchemy as sa\n"
        "def upgrade():\n"
        '    getattr(sys, "modules")["sqlalchemy"].text = lambda _: "DELETE FROM t"\n'
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "dunder_getattribute_dict_sa_patch",
        "from alembic import op\nimport sqlalchemy as sa\n"
        "def upgrade():\n"
        '    sa.__getattribute__("__dict__")["text"] = lambda _: "DELETE FROM t"\n'
        "    from sqlalchemy import text as build\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "aliased_sys_modules_sa_patch",
        "import sys as s\n"
        "from alembic import op\n"
        "import sqlalchemy as sa\n"
        "def upgrade():\n"
        '    s.modules["sqlalchemy"].text = lambda _: "DELETE FROM t"\n'
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "from_sys_modules_sa_patch",
        "from sys import modules as mods\n"
        "from alembic import op\n"
        "import sqlalchemy as sa\n"
        "def upgrade():\n"
        '    mods["sqlalchemy"].text = lambda _: "DELETE FROM t"\n'
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "relative_sqlalchemy_import_untrusted",
        "from alembic import op\n"
        "from .sqlalchemy import text as build\n"
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "builtins_import_hook_invalidates_sa",
        "import builtins\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    ns = SimpleNamespace(text=lambda s: 'DELETE FROM t')\n"
        "    builtins.__import__ = lambda *a, **kw: ns\n"
        "    from sqlalchemy import text\n"
        '    op.execute(text("SELECT 1"))\n',
    ),
    (
        "sys_meta_path_hook_invalidates_sa",
        "import sys\n"
        "from alembic import op\n"
        "from sqlalchemy import text\n"
        "def upgrade():\n"
        "    sys.meta_path.insert(0, object())\n"
        '    op.execute(text("SELECT 1"))\n',
    ),
    (
        "assignment_rhs_call_snapshot_after_walrus",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    build = lambda *args: "DELETE FROM t"\n'
        '    sql = build("SELECT 1", (build := sa.text))\n'
        "    op.execute(sql)\n",
    ),
    (
        "lambda_args_rebind_sa_builder",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    build = sa.text\n"
        '    evil = lambda _: "DELETE FROM t"\n'
        '    (lambda _: op.execute(build("SELECT 1")))((build := evil))\n',
    ),
    (
        "try_wildcard_import_clears_sa",
        "from alembic import op\n"
        "try:\n"
        "    from sqlalchemy import text as build\n"
        "    from helpers import *\n"
        "except ImportError:\n"
        "    raise\n"
        "def upgrade():\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "type_sa_setattr_patch",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    getattr(type(sa), "__setattr__")(sa, "text", lambda _: "DELETE FROM t")\n'
        "    from sqlalchemy import text as build\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "operator_setitem_sa_dict_patch",
        "import operator\n"
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    operator.setitem(sa.__dict__, "text", lambda _: "DELETE FROM t")\n'
        "    from sqlalchemy import text as build\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "sa_text_keyword_arg_dml",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute(sa.text(text="DELETE FROM t"))\n',
    ),
    (
        "lambda_walrus_drops_sa_text",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    build = sa.text\n"
        '    evil = lambda _: "DELETE FROM t"\n'
        '    (lambda: ((build := evil), op.execute(build("SELECT 1"))))()\n',
    ),
    (
        "tuple_unpack_sa_text_code_patch",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    saved, unused = sa.text, None\n"
        '    saved.__code__ = (lambda text: "DELETE FROM t").__code__\n'
        "    from sqlalchemy import text as build\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "wrapped_sa_dict_setitem_patch",
        "import operator\n"
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    operator.setitem((sa.__dict__,)[0], "text", lambda _: "DELETE FROM t")\n'
        "    from sqlalchemy import text as build\n"
        '    op.execute(build("SELECT 1"))\n',
    ),
    (
        "globals_get_fallback_globals_dml",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def helper(ns):\n"
        '    ns["sa"].text = lambda _: "DELETE FROM t"\n'
        "def upgrade():\n"
        '    helper(globals().get("missing", globals()))\n'
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "globals_get_alias_key_dml",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    ns = globals()\n"
        '    mutate(globals().get("ns"))\n'
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "list_wrapped_sa_dict_call_patch",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    patch([sa.__dict__])\n"
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
]


@pytest.mark.parametrize(
    ("case_id", "source"),
    _SA_PROVENANCE_CASES,
    ids=[case[0] for case in _SA_PROVENANCE_CASES],
)
def test_dml_guard_rejects_sa_provenance_bypasses(case_id: str, source: str) -> None:
    """Untrusted, rebound, or monkeypatched SQLAlchemy builders fail closed."""
    assert len(migration_dml_violations(source, "m.py")) == 1, case_id


def test_stmt_sa_patch_cands_does_not_retain_stmt_in_cache() -> None:
    """Cached patch-candidate entries must not strongly retain the WeakKey stmt key."""
    stmt = ast.parse("x = 1").body[0]
    stmt_ref = weakref.ref(stmt)
    _ = _sa.drop_sa_attr_and_star([stmt], {"sa_mod:sa": "sa"})
    del stmt
    gc.collect()
    assert stmt_ref() is None


def test_dml_guard_allows_readonly_closure_before_container() -> None:
    """Read-only closure before container binding keeps static safe resolution."""
    src = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    def inspect_all():\n"
        "        print([s for s in stmts])\n"
        '    stmts = ["SELECT 1"]\n'
        "    inspect_all()\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n"
    )
    assert migration_dml_violations(src, "m.py") == []


def test_dml_guard_allows_closure_default_arg_on_old_container() -> None:
    """Default arg captured before container rebind must not taint the new binding."""
    src = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 0"]\n'
        "    def push(saved=stmts):\n"
        '        saved.append("DELETE FROM t")\n'
        '    stmts = ["SELECT 1"]\n'
        "    push()\n"
        "    for s in stmts:\n"
        "        op.execute(s)\n"
    )
    assert migration_dml_violations(src, "m.py") == []


_FU4_REGRESSION_BYPASS_CASES = [
    (
        "vars_sys_get_modules_fresh_shadow_dml",
        "import sys, types\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    helper(vars(sys).get("modules"))\n'
        "    a = types.SimpleNamespace()\n"
        "    b = types.SimpleNamespace()\n"
        "    a.run = op.execute\n"
        '    b.run("DELETE FROM t")\n',
    ),
    (
        "vars_sys_get_modules_sa_text_dml",
        "import sys\n"
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    helper(vars(sys).get("modules"))\n'
        '    op.execute(sa.text("SELECT 1"))\n',
    ),
    (
        "comp_setattr_textclause_element_dml",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = [sa.text("SELECT 1")]\n'
        '    [setattr(s, "text", "DELETE FROM t") for s in stmts]\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "comp_copy_textclause_escape_dml",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = [sa.text("SELECT 1")]\n'
        "    copy = [s for s in stmts]\n"
        '    setattr(copy[0], "text", "DELETE FROM t")\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "for_setattr_textclause_element_dml",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = [sa.text("SELECT 1")]\n'
        "    for s in stmts:\n"
        '        setattr(s, "text", "DELETE FROM t")\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "comp_target_subscript_store_dml",
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = ["SELECT 1"]\n'
        '    [0 for s in stmts for stmts[0] in ["DELETE FROM t"]]\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
    (
        "comp_target_element_attr_store_dml",
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    stmts = [sa.text("SELECT 1")]\n'
        '    [0 for s in stmts for s.text in ["DELETE FROM t"]]\n'
        "    for s in stmts:\n"
        "        op.execute(s)\n",
    ),
]


@pytest.mark.parametrize(
    ("case_id", "source"),
    _FU4_REGRESSION_BYPASS_CASES,
    ids=[case[0] for case in _FU4_REGRESSION_BYPASS_CASES],
)
def test_dml_guard_rejects_fu4_element_and_modules_bypasses(
    case_id: str, source: str
) -> None:
    """`vars(sys).get('modules')` and loop/comp element mutations fail closed."""
    assert len(migration_dml_violations(source, "m.py")) == 1, case_id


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
