"""One member lock order for every writer (STA-413): the writer registry, the taxonomy
trigger split, and the seal on member locks."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from functools import partial
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from score_drain_support import SyncSession
from sqlalchemy.dialects import postgresql

import ge_api
from ge_api.db.session import SETTLED_KEY
from ge_api.services import canonical_task_counts, lock_order

SERVICES = Path(ge_api.__file__).parent / "services"
_VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"

#: Models whose tables' statement triggers write member rows or task keys on any write.
ANY_WRITE = {
    "TaskShare",
    "CustomBenchmarkTask",
    "TaskRunReturn",
    "TaskTaxonomyAssignment",
    "CanonicalDatasetTask",
}
#: Columns the `tasks` and `custom_benchmarks` triggers compare; others lock nothing.
WATCHED = {
    "Task": {
        *("org", "name", "title", "domain", "category", "difficulty", "tags"),
        *("app_slugs", "visibility", "provenance", "state", "version", "digest"),
        *("forked_from_digest", "contributor_id", "generated_origin"),
    },
    "CustomBenchmark": {"visibility", "archived_at", "deletion_started_at"},
}
_TABLES = {"tasks": "Task", "custom_benchmarks": "CustomBenchmark"}
#: The names services give a task or benchmark row they write through the ORM.
RECEIVERS = {
    **dict.fromkeys(("task", "fork", "new", "old", "parent"), "Task"),
    "benchmark": "CustomBenchmark",
}
_RAW_ANY = re.compile(
    r"\b(?:INSERT INTO|DELETE FROM|UPDATE)\s+(?:task_shares|custom_benchmark_tasks"
    r"|task_run_returns|task_taxonomy_assignments|canonical_dataset_tasks)\b",
    re.I,
)
_RAW_DELETE = re.compile(r"\bDELETE FROM\s+(?:tasks|custom_benchmarks)\b", re.I)
_RAW_SET = re.compile(
    r"\bUPDATE\s+(tasks|custom_benchmarks)(?:\s+(?:AS\s+)?\w+)?\s+SET\b(.*?)"
    r"(?:\bWHERE\b|\bFROM\b|\bRETURNING\b|$)",
    re.I | re.S,
)
_VERBS = {"insert", "pg_insert", "update", "delete"}
_MODELS = "|".join(sorted(ANY_WRITE))
_NAMES = "|".join(RECEIVERS)
#: Text every write shape below contains; a file without it is not parsed (Tests rule
#: 9), short of SQL splitting its verb and table across two literals.
_MARKED = re.compile(
    rf"\b(?:insert|pg_insert|update|delete)\((?:{_MODELS}|Task|CustomBenchmark)\)"
    rf"|\b(?:{_MODELS})\("
    rf"|\.get\((?:{_MODELS}),"
    rf"|\b(?:{_NAMES})\.(?:{'|'.join(set().union(*WATCHED.values()))})\s*(?:,|=(?!=))"
    rf"|\.delete\([\w.]*\b(?:{_NAMES})\)"
    rf"|\bsetattr\([\w.]*\b(?:{_NAMES}),"
    r"|(?i:\b(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE)\s+(?:task_shares|tasks"
    r"|custom_benchmark_tasks|task_run_returns|task_taxonomy_assignments"
    r"|canonical_dataset_tasks|custom_benchmarks)\b)"
)

#: A writer whose callers lock for it, as `DELEGATED` lists them.
CALLERS = "its callers lock (DELEGATED)"
#: Each service function writing one, and the call that takes `lock_task_writes` in
#: each of its transactions before the first write, or why its writes need none.
COVERED = {
    "benchmark_deletion.delete_benchmark": "lock_benchmark_writes",
    "benchmark_publishing.set_published": "lock_benchmark_writes",
    "controlled_taxonomy._write_labels": CALLERS,
    "controlled_taxonomy.persist_controlled_taxonomy": CALLERS,
    "custom_benchmarks._append_members": "lock_benchmark_writes",
    "custom_benchmarks._rewrite_members": "lock_benchmark_writes",
    "custom_benchmarks.archive_custom_benchmark": "lock_benchmark_writes",
    "custom_benchmarks.repoint_members": "lock_task_writes",
    "fork_run_returns.return_runs": "lock_task_writes",
    "fork_run_returns.revalidate_returns": "lock_task_writes",
    "fork_run_returns.undo_return": "lock_task_writes",
    "fork_updates.apply_prepared_update": "writes the version it inserted, unseen",
    "forks.fork_for_user": "writes the fork it inserted, which no one else sees",
    "harbor_dataset_publish._publish_locked": "index_prepared_bundles",
    "ingest._ingest_one_task": CALLERS,
    "review.open_submission": "lock_task_writes",
    "review.transition": "lock_task_writes",
    "sandbox._retain_runtime": "sets the runtime_* columns, which no trigger reads",
    "task_deletion.remove_version": CALLERS,
    "task_runtime.retain": "sets the declared_* limit columns, which no trigger reads",
    "task_taxonomy_backfill._backfill_task_taxonomy": "lock_task_writes",
    "visibility.grant_share": "lock_task_writes",
    "visibility.revoke_share": "lock_task_writes",
    "visibility.set_visibility": "lock_task_writes",
}

#: Each function its callers lock for, by caller: the call that caller takes on every
#: path before its call, None for a caller listed here too, or why it needs none.
DELEGATED: dict[str, dict[str, str | None]] = {
    "controlled_taxonomy._write_labels": {
        "controlled_taxonomy.inherit_task_taxonomy": None,
        "controlled_taxonomy.persist_controlled_taxonomy": None,
    },
    "controlled_taxonomy.inherit_task_taxonomy": {
        "fork_taxonomy_backfill.backfill_fork_taxonomy": "lock_task_writes",
        "fork_updates.apply_prepared_update": "labels the version it inserted, unseen",
        "forks.fork_task": "labels the fork it inserted, which no one else sees",
        "private_versions.follow_pushed_version": None,
        "review.mint_task_from_revision": "labels the version it inserted, unseen",
    },
    "controlled_taxonomy.persist_controlled_taxonomy": {
        "controlled_taxonomy_backfill.backfill_controlled_taxonomy": "lock_task_writes",
        "harbor_dataset_publish._publish_locked": "index_prepared_bundles",
    },
    "draft_deletion._remove": {"draft_deletion.delete_draft": "lock_versions"},
    "ingest._ingest_one_task": {
        "ingest.ingest_dataset": (
            "`lock_batch` locks each batch before its first entry, under conditions "
            "this check cannot follow; a dry run writes nothing"
        ),
    },
    "private_versions.follow_pushed_version": {
        "repo_imports.index_folder": "index_prepared_bundle",
        "routers.bundles.ingest": "index_prepared_bundle",
        "upload_sessions._finalize": "index_prepared_bundle",
    },
    "task_deletion.remove_version": {
        "draft_deletion._remove": None,
        "task_deletion.delete_task": "lock_versions",
    },
}


def _called(node: ast.Call) -> str | None:
    """The bare name a call invokes, `f` for both `f(...)` and `x.f(...)`."""
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)


def _verb(node: ast.expr) -> tuple[str, str] | None:
    """`(verb, model)` for an `insert/update/delete(Model)` call, else None."""
    if (
        isinstance(node, ast.Call)
        and _called(node) in _VERBS
        and node.args
        and isinstance(node.args[0], ast.Name)
    ):
        return str(_called(node)), node.args[0].id
    return None


def _chain_verb(node: ast.Call) -> tuple[str, str] | None:
    """The `insert/update/delete(Model)` call a `.values(...)` chain starts from."""
    current: ast.expr = node.func
    while isinstance(current, ast.Attribute | ast.Call):
        if found := _verb(current):
            return found
        current = current.value if isinstance(current, ast.Attribute) else current.func
    return None


def _raw_write(text: str) -> bool:
    """Whether SQL *text* writes a trigger source table on a column a trigger reads."""
    if _RAW_ANY.search(text) or _RAW_DELETE.search(text):
        return True
    return any(
        re.search(rf"\b{column}\b", match.group(2))
        for match in _RAW_SET.finditer(text)
        for column in WATCHED[_TABLES[match.group(1).lower()]]
    )


def _write_line(node: ast.AST, fetched: Collection[str] = ()) -> bool:
    """Whether *node* itself writes a trigger source table; a name in *fetched* holds a
    row of one."""
    if isinstance(node, ast.Call):
        verb = _verb(node)
        if verb and (verb[1] in ANY_WRITE or verb == ("delete", "Task")):
            return True
        if verb == ("delete", "CustomBenchmark"):
            return True
        if _called(node) in ANY_WRITE and isinstance(node.func, ast.Name):
            return True
        chained = _chain_verb(node) if _called(node) == "values" else None
        if chained and chained[0] == "update" and chained[1] in WATCHED:
            keys = {keyword.arg for keyword in node.keywords}
            return None in keys or not keys or bool(keys & WATCHED[chained[1]])
        if _called(node) == "setattr" and len(node.args) == 3:
            model, name = _receiver(node.args[0]), node.args[1]
            # A computed name may be a watched column.
            if model and not isinstance(name, ast.Constant):
                return True
            if model and isinstance(name, ast.Constant):
                return name.value in WATCHED[model]
        if _called(node) == "delete" and node.args:
            held = getattr(node.args[0], "id", None) in fetched
            return held or _receiver(node.args[0]) is not None
    if isinstance(node, ast.Assign):
        for target in node.targets:
            for item in target.elts if isinstance(target, ast.Tuple) else [target]:
                model = _receiver(getattr(item, "value", None))
                if model and getattr(item, "attr", None) in WATCHED[model]:
                    return True
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _raw_write(node.value)
    return False


def _receiver(node: ast.AST | None) -> str | None:
    """The model a conventionally named task or benchmark expression holds."""
    name = node.id if isinstance(node, ast.Name) else getattr(node, "attr", None)
    return RECEIVERS.get(name) if isinstance(name, str) else None


def _fetched(function: ast.AST) -> set[str]:
    """The names *function* binds to a row of a model whose every write fires a member
    trigger, as `found = await session.get(TaskRunReturn, fork_id)`."""
    names: set[str] = set()
    for node in ast.walk(function):
        call = getattr(node, "value", None)
        call = call.value if isinstance(call, ast.Await) else call
        if (
            isinstance(node, ast.Assign)
            and isinstance(call, ast.Call)
            and _called(call) == "get"
            and getattr(call.args[0] if call.args else None, "id", None) in ANY_WRITE
        ):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return names


def _scan(
    tree: ast.AST, module: str
) -> tuple[dict[str, list[int]], dict[str, ast.AsyncFunctionDef | ast.FunctionDef]]:
    """Each function in *tree* that writes a trigger source table, with the lines of
    those writes, and every function by qualified name."""
    writes: dict[str, list[int]] = {}
    functions: dict[str, ast.AsyncFunctionDef | ast.FunctionDef] = {}

    def walk(node: ast.AST, scope: str, fetched: set[str]) -> None:
        """Record *node*'s writes under *scope*, then visit its children."""
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return  # A docstring may quote SQL it does not run.
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            scope = f"{scope}.{node.name}"
            functions[scope] = node
            fetched = _fetched(node)
        elif isinstance(node, ast.stmt | ast.expr) and _write_line(node, fetched):
            writes.setdefault(scope, []).append(node.lineno)
        for child in ast.iter_child_nodes(node):
            walk(child, scope, fetched)

    walk(tree, module, set())
    return writes, functions


def _services() -> tuple[dict[str, list[int]], dict[str, Any]]:
    """`_scan` over every module in `ge_api/services`."""
    writes: dict[str, list[int]] = {}
    functions: dict[str, Any] = {}
    for path in sorted(SERVICES.rglob("*.py")):
        if not _MARKED.search(text := path.read_text()):
            continue
        module = ".".join(path.relative_to(SERVICES).with_suffix("").parts)
        found, defined = _scan(ast.parse(text), module)
        writes.update(found)
        functions.update(defined)
    return writes, functions


def _callers(
    names: Collection[str],
) -> tuple[dict[str, dict[str, list[int]]], dict[str, Any]]:
    """Each service or router function calling one of *names* (`module.function`), with
    the lines of those calls; a private name is called only from its own module."""
    calls: dict[str, dict[str, list[int]]] = {name: {} for name in names}
    bare = {name.rsplit(".", 1)[1]: name for name in names}
    found = re.compile(rf"\b(?:{'|'.join(map(re.escape, bare))})\(")
    functions: dict[str, Any] = {}
    for root, prefix in ((SERVICES, ""), (SERVICES.parent / "routers", "routers.")):
        for path in sorted(root.rglob("*.py")):
            if not found.search(text := path.read_text()):
                continue
            module = prefix + ".".join(path.relative_to(root).with_suffix("").parts)
            stack: list[tuple[ast.AST, str]] = [(ast.parse(text), module)]
            while stack:
                node, scope = stack.pop()
                if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
                    scope = f"{scope}.{node.name}"
                    functions[scope] = node
                if (
                    isinstance(node, ast.Call)
                    and (name := bare.get(str(_called(node))))
                    and (name.startswith(f"{module}.") or "._" not in name)
                ):
                    calls[name].setdefault(scope, []).append(node.lineno)
                stack.extend((child, scope) for child in ast.iter_child_nodes(node))
    return calls, functions


#: Bodies that run whenever their statement does; every other body is a branch.
_ALWAYS = {(ast.With, "body"), (ast.AsyncWith, "body"), (ast.Try, "body")}
#: Expressions that may skip a call inside them.
_SKIPS = (
    ast.IfExp,
    ast.BoolOp,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)
Place = tuple[ast.AST, str, int]


def _body(node: ast.AST, parent: ast.AST) -> tuple[str, int]:
    """The body field of *parent* that holds statement *node*, and its index there."""
    return next(
        (name, index)
        for name, value in ast.iter_fields(parent)
        if isinstance(value, list)
        for index, item in enumerate(value)
        if item is node
    )


def _places(
    node: ast.AST, parents: dict[ast.AST, ast.AST], top: ast.AST
) -> list[Place]:
    """Each (owner, body, index) of a statement holding *node*, innermost first."""
    places: list[Place] = []
    while node is not top:
        parent = parents[node]
        if isinstance(node, ast.stmt):
            places.append((parent, *_body(node, parent)))
        node = parent
    return places


def _flag(owner: ast.AST, field: str) -> str | None:
    """The name an `if name:` body runs only while true, for that body."""
    if (
        isinstance(owner, ast.If)
        and field == "body"
        and isinstance(owner.test, ast.Name)
    ):
        return owner.test.id
    return None


def _guards(node: ast.AST, parents: dict[ast.AST, ast.AST], top: ast.AST) -> set[str]:
    """The names each `x if name else y` around *node* holds true wherever it runs."""
    names: set[str] = set()
    while node is not top:
        parent = parents[node]
        if isinstance(parent, ast.IfExp) and parent.body is node:
            names.update([parent.test.id] if isinstance(parent.test, ast.Name) else [])
        node = parent
    return names


def _exits(place: Place) -> tuple[int, str] | None:
    """The body holding *place*, when it ends in `return` or `raise`: what runs in it
    never reaches a statement after it."""
    owner, field, _ = place
    last = getattr(owner, field)[-1]
    return (id(owner), field) if isinstance(last, ast.Return | ast.Raise) else None


def _reached(
    call: ast.AST, parents: dict[ast.AST, ast.AST], top: ast.AST, fixed: set[str]
) -> tuple[list[Place], set[str]]:
    """The places after which *call* has run on every path where each returned name is
    true; an `if name:` body counts as its statement when *name* is in *fixed*."""
    places: list[Place] = []
    flags: set[str] = set()
    node = call
    while node is not top:
        parent = parents[node]
        if not places and isinstance(parent, _SKIPS):
            return [], set()
        if isinstance(node, ast.stmt):
            field, index = _body(node, parent)
            places.append((parent, field, index))
            if (flag := _flag(parent, field)) in fixed:
                flags.add(str(flag))
            elif (type(parent), field) not in _ALWAYS:
                return places, flags
        node = parent
    return places, flags


def _unlocked(
    function: ast.AST,
    cover: str,
    writes: list[int],
    hit: Callable[[ast.AST], bool] | None = None,
) -> list[int]:
    """The *writes* lines (nodes *hit* finds, writes by default) no *cover* call reaches
    on every path since the last commit before them; a branch covers only its own."""
    parents = {
        child: node
        for node in ast.walk(function)
        for child in ast.iter_child_nodes(node)
    }
    assert isinstance(function, ast.AsyncFunctionDef | ast.FunctionDef)
    arguments = function.args
    # A parameter never rebound is one flag: `if apply:` twice is one branch.
    fixed = {
        argument.arg
        for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
    } - {
        node.id
        for node in ast.walk(function)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }
    fetched = _fetched(function)
    calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
    commits = [
        (call.lineno, _exits(_places(call, parents, function)[0]))
        for call in calls
        if _called(call) == "commit"
    ]
    covers = [
        (call.lineno, *_reached(call, parents, function, fixed))
        for call in calls
        if _called(call) == cover
    ]
    late: set[int] = set()
    for node in ast.walk(function):
        if not (
            isinstance(node, ast.stmt | ast.expr)
            and node.lineno in writes
            and (hit(node) if hit else _write_line(node, fetched))
        ):
            continue
        places = _places(node, parents, function)
        held = {(id(o), f): i for o, f, i in places}
        flags = {_flag(o, f) for o, f, _ in places} | _guards(node, parents, function)
        # A commit in a body that returns or raises never reaches a write after it.
        start = max(
            [
                0,
                *(
                    c
                    for c, ends in commits
                    if c < node.lineno and ends in [None, *held]
                ),
            ]
        )
        if not any(
            start < line
            and needed <= flags
            and any(held.get((id(o), f), -1) > i for o, f, i in reached)
            for line, reached, needed in covers
        ):
            late.add(node.lineno)
    return sorted(late)


def test_every_trigger_source_writer_names_its_lock() -> None:
    """Each service write to a member-trigger source table is registered, and a call the
    registry names comes before it in its transaction."""
    writes, functions = _services()
    assert set(writes) == set(COVERED)
    late = {
        name: lines
        for name, cover in COVERED.items()
        if cover.isidentifier()
        and (lines := _unlocked(functions[name], cover, writes[name]))
    }
    assert late == {}


def _calls(bare: str, node: ast.AST) -> bool:
    """Whether *node* is a call to the function named *bare*."""
    return isinstance(node, ast.Call) and _called(node) == bare


def test_each_writer_its_callers_lock_for_is_locked_by_every_caller() -> None:
    """Every call to a function `DELEGATED` lists comes from a caller it names, which
    takes the named call on every path before it, or is listed there itself."""
    assert {name for name, c in COVERED.items() if c == CALLERS} <= set(DELEGATED)
    calls, functions = _callers(DELEGATED)
    late: dict[str, list[int]] = {}
    for name, callers in DELEGATED.items():
        assert set(calls[name]) == set(callers), name
        bare = name.rsplit(".", 1)[1]
        for caller, cover in callers.items():
            if cover is None:
                assert caller in DELEGATED, caller
            elif cover.isidentifier():
                lines = _unlocked(
                    functions[caller], cover, calls[name][caller], partial(_calls, bare)
                )
                if lines:
                    late[caller] = lines
    assert late == {}


@pytest.mark.parametrize(
    ("body", "late"),
    [
        ("await lock_task_writes(s)\n    task.visibility = v", []),
        (
            "if changed:\n        await lock_task_writes(s)\n    task.visibility = v",
            [4],
        ),
        (
            "async with s:\n        await lock_task_writes(s)\n    task.visibility = v",
            [],
        ),
        (
            "if apply:\n        await lock_task_writes(s)\n"
            "    if apply:\n        task.visibility = v",
            [],
        ),
        (
            "if apply:\n        await lock_task_writes(s)\n"
            "    if other:\n        task.visibility = v",
            [5],
        ),
        ("x = lock_task_writes(s) if apply else None\n    task.visibility = v", [3]),
        (
            "await lock_task_writes(s)\n    if other:\n        await s.commit()\n"
            "        return\n    task.visibility = v",
            [],
        ),
        (
            "await lock_task_writes(s)\n    if other:\n        await s.commit()\n"
            "    task.visibility = v",
            [5],
        ),
        (
            "if apply:\n        await lock_task_writes(s)\n"
            "    x = s.add(TaskShare(task_id=v)) if apply else None",
            [],
        ),
        (
            "if apply:\n        await lock_task_writes(s)\n"
            "    x = s.add(TaskShare(task_id=v)) if other else None",
            [4],
        ),
    ],
)
def test_a_lock_covers_only_the_writes_every_path_reaches(
    body: str, late: list[int]
) -> None:
    """A lock inside a branch covers no write after that branch, unless both sit under
    `if` on the same parameter the function never rebinds."""
    tree = ast.parse(f"async def f(s, v, apply, other):\n    {body}\n")
    writes, functions = _scan(tree, "m")
    assert _unlocked(functions["m.f"], "lock_task_writes", writes["m.f"]) == late


@pytest.mark.parametrize(
    ("source", "writes"),
    [
        ("task.visibility = 'public'", True),
        ("setattr(task, kind, proposed)", True),
        ("setattr(task, 'domain', proposed)", True),
        ("setattr(task, 'follow_origin', f)", False),
        ("setattr(row, kind, proposed)", False),
        ("task.domain, task.category = shown", True),
        ("result.task.provenance = provenance", True),
        ("benchmark.archived_at = now", True),
        ("submission.state = target", False),
        ("benchmark.name = name", False),
        ("sa.update(Task).where(w).values(state=s)", True),
        ("sa.update(Task).where(w).values(follow_origin=f)", False),
        ("sa.update(CustomBenchmark).values(updated_at=n)", False),
        ("insert(TaskRunReturn).values(fork_task_id=f)", True),
        ("session.add(TaskShare(task_id=t))", True),
        ("sa.delete(TaskTaxonomyAssignment).where(w)", True),
        ("session.delete(benchmark)", True),
        (
            "found = await session.get(TaskRunReturn, f)\n"
            "    await session.delete(found)",
            True,
        ),
        (
            "found = await session.get(Submission, f)\n    await session.delete(found)",
            False,
        ),
        ("sa.text('DELETE FROM custom_benchmark_tasks WHERE x')", True),
        ("sa.text('UPDATE tasks SET visibility = :v WHERE x')", True),
        ("sa.text('UPDATE custom_benchmarks b SET approved_task_count = 1')", False),
    ],
)
def test_the_writer_scan_finds_each_write_shape(source: str, writes: bool) -> None:
    """A write the triggers read, in any shape services use, is found; a write of an
    unread column or another table is not."""
    found, _ = _scan(ast.parse(f"async def f():\n    {source}\n"), "m")
    assert ("m.f" in found) is writes
    assert not writes or _MARKED.search(source)


def _upgrade() -> tuple[dict[str, Any], list[str]]:
    """Run the STA-413 migration's upgrade against a mocked `op`."""
    migration = run_path(str(_VERSIONS / "20261205_member_lock_order.py"))
    operations = Mock()
    migration["upgrade"].__globals__["op"] = operations
    migration["upgrade"]()
    return migration, [call.args[0] for call in operations.execute.call_args_list]


def _created(statements: list[str]) -> dict[str, str]:
    """Each taxonomy trigger *statements* create, with the function it runs."""
    found = re.findall(
        r"CREATE TRIGGER (\w+) .*?ON task_taxonomy_assignments .*?FUNCTION (\w+)\(",
        "\n".join(statements),
        re.S,
    )
    return dict(found)


def test_taxonomy_triggers_lock_tasks_first_and_refresh_custom_rows_last() -> None:
    """Each taxonomy event's `a_` trigger locks task rows only, and the custom refresh
    moves to a `z_` trigger, which fires after the canonical one, without its lock."""
    # Review (2026-12-05, #3585): no two-transaction Postgres test here, since no test
    # uses a database (Tests rule 5, STA-107). The race was checked by hand, two psql
    # sessions on a local ge_test_* database, before and after (STA-413 logbook, 8).
    migration, statements = _upgrade()
    canonical = run_path(
        str(_VERSIONS / "20261204_canonical_member_statement_triggers.py")
    )
    source = run_path(str(_VERSIONS / "20261204_custom_benchmark_task_members.py"))
    assert (
        migration["PREVIOUS_TAXONOMY_REFRESH"].strip()
        in (source["_STATEMENT_FUNCTIONS"])
    )
    assert statements[0] == migration["TAXONOMY_REFRESH"]
    assert "lock_tasks => true" not in statements[0]
    created = _created(statements)
    for event, suffix in (("insert", "new"), ("update", "changed"), ("delete", "old")):
        lock = f"a_custom_benchmark_member_statement_taxonomy_{event}"
        refresh = f"z_custom_benchmark_member_statement_taxonomy_{event}"
        assert created[lock] == f"lock_custom_benchmark_member_taxonomy_tasks_{suffix}"
        assert created[refresh] == f"refresh_custom_benchmark_members_taxonomy_{suffix}"
        # Postgres fires one event's statement triggers in name order.
        middle = f"canonical_member_statement_taxonomy_{event}"
        assert f"CREATE TRIGGER {middle} " in canonical["_UP_TRIGGERS"]
        assert sorted([refresh, middle, lock]) == [lock, middle, refresh]
    assert "ORDER BY task_id FOR NO KEY UPDATE" in "\n".join(statements)


def test_taxonomy_trigger_split_downgrades_to_the_frozen_functions() -> None:
    """The downgrade restores the frozen refresh functions on the `a_` triggers and
    drops the `z_` triggers and the lock functions."""
    migration = run_path(str(_VERSIONS / "20261205_member_lock_order.py"))
    operations = Mock()
    migration["downgrade"].__globals__["op"] = operations
    migration["downgrade"]()
    statements = [call.args[0] for call in operations.execute.call_args_list]
    assert statements[0] == migration["PREVIOUS_TAXONOMY_REFRESH"].replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"
    )
    created = _created(statements)
    assert created == {
        f"a_custom_benchmark_member_statement_taxonomy_{event}": (
            f"refresh_custom_benchmark_members_taxonomy_{suffix}"
        )
        for event, suffix in (
            ("insert", "new"),
            ("update", "changed"),
            ("delete", "old"),
        )
    }
    assert all("DROP FUNCTION lock_custom" in s for s in statements[1:])


def _result(items: list[object]) -> MagicMock:
    """A mock Result whose `.all()` and iteration yield *items*."""
    result = MagicMock()
    result.all.return_value = items
    result.__iter__.return_value = iter(items)
    return result


def _session(
    seen: list[str] | None = None, answers: Mapping[str, Sequence[object]] = {}
) -> SimpleNamespace:
    """A session in one open transaction that records each statement it runs, answering
    one that reads from an *answers* table with its rows."""

    async def run(statement: Any) -> MagicMock:
        """Record *statement* compiled for Postgres and return its answer or no rows."""
        sql = str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        if seen is not None:
            seen.append(sql)
        found = [rows for table, rows in answers.items() if f"FROM {table}" in sql]
        return _result(list(found[0]) if found else [])

    sync = SyncSession()
    return SimpleNamespace(sync_session=sync, info=sync.info, execute=run)


def _families(monkeypatch: pytest.MonkeyPatch, *families: tuple[str, str]) -> None:
    """Make every family read return *families*, as if each held member rows."""
    monkeypatch.setattr(
        canonical_task_counts, "_expand_families", AsyncMock(return_value=set(families))
    )
    monkeypatch.setattr(
        canonical_task_counts, "_member_families", AsyncMock(return_value=[*families])
    )


@pytest.mark.asyncio
async def test_task_writes_lock_task_rows_then_member_rows_and_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Written task rows lock first in id order, then canonical rows, the keys of custom
    members and of the written tasks, then custom rows."""
    _families(monkeypatch, ("o", "t"))
    seen: list[str] = []
    low, high = UUID(int=1), UUID(int=2)
    await canonical_task_counts.lock_task_writes(_session(seen), tasks=[high, low])
    tasks, forks, queued, canonical, keys, custom = seen
    assert tasks.startswith("SELECT tasks.task_id \nFROM tasks")
    assert tasks.index(str(low)) < tasks.index(str(high))
    assert tasks.endswith("ORDER BY tasks.task_id FOR NO KEY UPDATE")
    assert "FROM task_run_returns" in forks and "FOR " not in forks
    assert "FROM score_refresh_queue" in queued and "FOR " not in queued
    assert "FROM canonical_dataset_task_members" in canonical
    assert canonical.endswith("FOR UPDATE")
    assert keys.startswith("SELECT task_keys.task_id")
    assert "FROM custom_benchmark_task_members" in keys
    assert str(low) in keys and str(high) in keys
    assert custom.startswith("SELECT custom_benchmark_task_members.benchmark_id")


@pytest.mark.asyncio
async def test_a_task_row_lock_after_member_rows_began_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task row asked for once member rows are held raises, as any earlier stage does,
    before a statement runs."""
    _families(monkeypatch, ("o", "t"))
    seen: list[str] = []
    session = _session(seen)
    await canonical_task_counts.lock_canonical_members(session, families=[("o", "t")])
    ran = len(seen)
    with pytest.raises(lock_order.LockOrderError, match="'tasks'"):
        await canonical_task_counts.lock_task_writes(session, tasks=[uuid4()])
    assert len(seen) == ran


@pytest.mark.asyncio
async def test_a_member_lock_outside_the_held_set_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once a transaction holds its member rows, asking for those again passes and a
    family outside them raises, before it locks a row."""
    session = _session()
    _families(monkeypatch, ("o", "a"))
    await canonical_task_counts.lock_task_writes(session, families=[("o", "a")])
    await canonical_task_counts.lock_canonical_members(session, families=[("o", "a")])
    _families(monkeypatch, ("o", "b"))
    lock = AsyncMock()
    monkeypatch.setattr(canonical_task_counts, "_lock_member_rows", lock)
    with pytest.raises(lock_order.LockOrderError, match="canonical_members:o/b"):
        await canonical_task_counts.lock_canonical_members(
            session, families=[("o", "b")]
        )
    lock.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_written_task_locks_the_keys_of_forks_returned_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task row's statement trigger rewrites the keys of forks returned to it, so the
    entry point locks those keys with the task's own."""
    _families(monkeypatch, ("o", "t"))
    seen: list[str] = []
    task, fork = UUID(int=1), UUID(int=2)
    session = _session(seen, {"task_run_returns": [(fork,)]})
    await canonical_task_counts.lock_task_writes(session, tasks=[task])
    (keys,) = [sql for sql in seen if sql.startswith("SELECT task_keys.task_id")]
    assert str(task) in keys and str(fork) in keys


@pytest.mark.parametrize("source", ["queued row", "settled ask"])
@pytest.mark.asyncio
async def test_the_entry_point_holds_the_families_its_commit_drain_adds(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """The commit's drain also locks the families of runs queued on the written ones or
    settled in this transaction, so the entry point locks them and the drain passes."""
    job, written, other = uuid4(), ("o", "a"), ("o", "b")

    async def expand(session: Any, **named: Any) -> set[tuple[str, str]]:
        """The named families and the written one, and the run's other family once its
        job is named."""
        ran = job in set(named.get("run_job_ids", ()))
        return {*named.get("families", ()), written, *([other] if ran else [])}

    monkeypatch.setattr(canonical_task_counts, "_expand_families", expand)
    monkeypatch.setattr(
        canonical_task_counts,
        "_member_families",
        AsyncMock(side_effect=lambda session, expanded: sorted(expanded)),
    )
    queue = {"score_refresh_queue": [(job,)]} if source == "queued row" else {}
    session = _session(answers=queue)
    if source == "settled ask":
        session.info[SETTLED_KEY] = {job}
    await canonical_task_counts.lock_task_writes(session, families=[written])
    # As `_drain` asks at commit for the queued families and their rows' runs.
    held = await canonical_task_counts.lock_canonical_members(
        session, families=[written], run_job_ids=[job]
    )
    assert held == [written, other]


def test_member_records_take_one_pass_over_the_held_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recording n families reads the held records a few times per stage, not once per
    family, as a call per key would."""
    reads = 0
    outermost = lock_order._outermost

    def counted(transaction: Any) -> Any:
        """Count one read of a held record's transaction."""
        nonlocal reads
        reads += 1
        return outermost(transaction)

    monkeypatch.setattr(lock_order, "_outermost", counted)
    session = _session()
    families = [("o", f"t{i}") for i in range(200)]
    canonical_task_counts._reach_members(session, families, [])
    canonical_task_counts._reach_members(session, families, [])
    assert reads <= 2 * 3 * 3 * len(families)


@pytest.mark.asyncio
async def test_benchmark_writes_lock_its_families_and_the_added_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A membership write locks the families its benchmark's members and runs touch,
    with the tasks it adds, through the one entry point."""
    benchmark_id, added = uuid4(), uuid4()
    session = SimpleNamespace(execute=AsyncMock(return_value=_result([("o", "t")])))
    writes = AsyncMock(return_value=[("o", "t")])
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", writes)
    await canonical_task_counts.lock_benchmark_writes(session, benchmark_id, [added])
    (statement,) = session.execute.await_args.args
    assert str(statement) == str(
        canonical_task_counts._benchmark_families_select(benchmark_id)
    )
    writes.assert_awaited_once_with(
        session,
        referenced=[added],
        keys=[added],
        families=[("o", "t")],
        task_ids=[added],
    )


@pytest.mark.asyncio
async def test_a_publication_locks_its_orgs_before_member_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ingest batch locks an org, then its member rows; a publication of the same org
    must too, or each holds the lock the other waits for."""
    from ge_api.services import bundles
    from ge_core.ports.identity import Principal, Role

    taken: list[str] = []

    async def refusals(*_: object) -> list[None]:
        """Record the org locks `org_refusals` takes; refuse nothing."""
        taken.append("orgs")
        return [None]

    async def members(*_: object, **__: object) -> None:
        """Record the member locks, then stop before the bundle's writes."""
        taken.append("members")
        raise LookupError("stop")

    found = MagicMock(**{"tuples.return_value": []})
    session = AsyncMock(execute=AsyncMock(return_value=found))
    session.scalars = AsyncMock(return_value=[])
    monkeypatch.setattr(bundles, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(bundles, "org_refusals", refusals)
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", members)
    item = SimpleNamespace(
        digest="sha256:" + "b" * 64,
        metadata=SimpleNamespace(org="o", name="new", qualified_name="o/new"),
    )
    with pytest.raises(LookupError):
        await bundles.index_prepared_bundles(
            session,
            Principal(user_id="u1", role=Role.CONTRIBUTOR),
            [item],
            member_families=[("o", "old")],
        )
    assert taken == ["orgs", "members"]


@pytest.mark.asyncio
async def test_a_publication_locks_the_versions_it_supersedes_as_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new version supersedes its identity's newest row, which a visibility change
    holds before member rows, so a publication locks that row as written first."""
    from ge_api.services import bundles
    from ge_core.ports.identity import Principal, Role

    newest, held = uuid4(), {}

    async def members(_session: object, **named: object) -> None:
        """Record the entry point's selectors, then stop before the bundle's writes."""
        held.update(named)
        raise LookupError("stop")

    async def scalars(statement: Any) -> list[UUID]:
        """The identity's versions answer with its newest row, and other reads none."""
        return [newest] if str(statement) == versions else []

    versions = str(bundles.identity_versions([("o", "t")]))
    found = MagicMock(**{"tuples.return_value": []})
    session = AsyncMock(execute=AsyncMock(return_value=found), scalars=scalars)
    monkeypatch.setattr(bundles, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(bundles, "org_refusals", AsyncMock(return_value=[None]))
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", members)
    item = SimpleNamespace(
        digest="sha256:" + "c" * 64,
        metadata=SimpleNamespace(org="o", name="t", qualified_name="o/t"),
    )
    with pytest.raises(LookupError):
        await bundles.index_prepared_bundles(
            session,
            Principal(user_id="u1", role=Role.CONTRIBUTOR),
            [item],
            member_families=[("o", "t")],
        )
    assert held["tasks"] == [newest]


@pytest.mark.asyncio
async def test_revalidating_a_fork_holds_its_parents_other_returned_forks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forks a and b both return to p: removing a's return queues p, whose commit drain
    asks for b's members too, so revalidating a must hold b with them."""
    from ge_api.services import fork_run_returns

    a, b, p = ("o", "a"), ("o", "b"), ("o", "p")
    returns, fork_a = {a: p, b: p}, UUID(int=1)

    async def expand(
        session: Any, *, families: Any = (), task_ids: Any = (), **_: Any
    ) -> list[tuple[str, str]]:
        """One hop over the returns from the named families, as `_expand_families`."""
        seed = {*families, *([a] if fork_a in set(task_ids) else [])}
        parents = {returns[family] for family in seed if family in returns}
        return sorted(seed | parents | {f for f, to in returns.items() if to in seed})

    monkeypatch.setattr(canonical_task_counts, "_expand_families", expand)
    monkeypatch.setattr(
        canonical_task_counts,
        "_member_families",
        AsyncMock(side_effect=lambda session, expanded: sorted(expanded)),
    )
    row = SimpleNamespace(fork_task_id=fork_a, parent_org="o", parent_name="p")
    session = _session(answers={"task_run_returns": [row], "tasks": [a]})
    session.add, session.scalars = Mock(), AsyncMock(return_value=[fork_a])
    await fork_run_returns.revalidate_returns(session, [fork_a])
    # As the commit's `_drain` asks for the families the removal queued.
    await canonical_task_counts.lock_canonical_members(session, families=[a, p])


@pytest.mark.asyncio
async def test_rows_a_foreign_key_references_lock_with_the_written_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A foreign key's check takes its task row `FOR KEY SHARE`, so a referenced row
    locks in that mode, in id order with written ones, and adds no key of its own."""
    _families(monkeypatch, ("o", "t"))
    seen: list[str] = []
    low, high = UUID(int=1), UUID(int=2)
    await canonical_task_counts.lock_task_writes(
        _session(seen), tasks=[high], referenced=[low]
    )
    shared, written, forks, *_, keys, _custom = seen
    assert str(low) in shared and shared.endswith("FOR KEY SHARE")
    assert str(high) in written and written.endswith("FOR NO KEY UPDATE")
    assert str(low) not in forks and str(low) not in keys and str(high) in keys


@pytest.mark.asyncio
async def test_a_referenced_row_locked_later_as_written_is_locked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row first only referenced is held `FOR KEY SHARE`, too weak for a write, so a
    later write of it locks it again; a row held as written is not re-locked shared."""
    _families(monkeypatch)
    seen: list[str] = []
    session, row = _session(seen), uuid4()
    await canonical_task_counts.lock_task_writes(session, referenced=[row])
    await canonical_task_counts.lock_task_writes(session, tasks=[row])
    await canonical_task_counts.lock_task_writes(session, referenced=[row])
    shared, written = [sql for sql in seen if "FROM tasks" in sql and "FOR " in sql]
    assert shared.endswith("FOR KEY SHARE") and written.endswith("FOR NO KEY UPDATE")


@pytest.mark.asyncio
async def test_a_fork_return_locks_the_fork_and_parent_rows_its_insert_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The return's foreign keys check the fork and parent rows, which a deletion or a
    visibility change holds before member rows, so the return locks them first too."""
    from ge_api.services import fork_run_returns
    from ge_core.ports.identity import Principal, Role

    fork = SimpleNamespace(task_id=uuid4(), org="u", name="f", digest="d")
    parent = SimpleNamespace(task_id=uuid4(), org="o", name="p", version=1)
    writes = AsyncMock(side_effect=LookupError("stop"))
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", writes)
    monkeypatch.setattr(
        fork_run_returns, "_library_parent", AsyncMock(return_value=parent)
    )
    session = SimpleNamespace(get=AsyncMock(return_value=fork))
    with pytest.raises(LookupError):
        await fork_run_returns.return_runs(
            session, Principal(user_id="u1", role=Role.ADMIN), Mock(), fork.task_id
        )
    (call,) = writes.await_args_list
    assert call.kwargs["referenced"] == [fork.task_id, parent.task_id]


@pytest.mark.asyncio
async def test_version_locks_take_member_rows_after_the_task_and_group_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removal's version locks end in the one entry point, after the benchmark, task
    and run group rows its deletes meet, with those rows, predecessors and families."""
    from ge_api.services import task_deletion

    seen: list[str] = []
    task_id = uuid4()

    async def writes(_session: object, **named: object) -> list[object]:
        """Record the entry point's place among the statements and its selectors."""
        seen.append(f"lock_task_writes {named}")
        return []

    monkeypatch.setattr(task_deletion, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", writes)
    previous = uuid4()
    session = _session(seen, {"tasks": [(previous,)]})
    await task_deletion.lock_versions(session, [("o", "t", task_id)])
    *rows, predecessors, last = seen
    assert [sql.split("FROM ")[1].split()[0] for sql in rows] == [
        "custom_benchmarks",
        "tasks",
        "run_groups",
    ]
    # The removal rewires the predecessor (`remove_version`), so it locks as written.
    assert f"tasks.superseded_by_task_id IN ('{task_id}')" in predecessors
    held = dict(tasks=[task_id, previous], families=[("o", "t")])
    assert last == f"lock_task_writes {held}"
