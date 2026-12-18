"""The member lock order's writer audit (STA-413): each service write to a member
trigger's source table, and the lock every path to it takes first."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Collection
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from ge_api.db.tables import Base
from scripts.repo_scans import scanned_files, walked_files

REPO = Path(__file__).resolve().parents[3]
SERVICES = REPO / "services/api/src/ge_api/services"
#: The files this guard reads (grammar: `scripts/repo_scans.py`); `services` builds
#: the per-module cases at import, so it is walked rather than listed by Git.
SCANS = {
    "services": ("services/api/src/ge_api/services/**/*.py",),
    "routers": ("services/api/src/ge_api/routers/**/*.py",),
}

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
_MAPPED = {mapper.class_.__name__ for mapper in Base.registry.mappers}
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
# Review (2026-12-06, #3585): a padded or split `sa.delete( TaskShare )` cannot miss
# this, since `ruff format` (Code rule 7) writes both as `sa.delete(TaskShare)`.
_MARKED = re.compile(
    rf"\b(?:insert|pg_insert|update|delete)\((?:{_MODELS}|Task|CustomBenchmark)\)"
    rf"|\b(?:{_MODELS})\("
    rf"|\.get\((?:{_MODELS}),"
    rf"|\b(?:{_NAMES})\.(?:{'|'.join(set().union(*WATCHED.values()))})\s*(?:,|=(?!=))"
    r"|\bdelete\("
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
    "bundles.lock_and_tag_teams": "lock_task_writes",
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
        re.search(rf"\b{column}\b", match.group(2), re.I)
        for match in _RAW_SET.finditer(text)
        for column in WATCHED[_TABLES[match.group(1).lower()]]
    )


def _write_line(node: ast.AST, fetched: dict[str, set[str]] | None = None) -> bool:
    """Whether *node* writes a trigger source table, using resolved row types first."""
    fetched = fetched or {}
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
            receiver_name = getattr(node.args[0], "id", None)
            if isinstance(receiver_name, str) and receiver_name in fetched:
                models = fetched[receiver_name]
                return bool(models & (ANY_WRITE | WATCHED.keys())) or (
                    "" in models and _receiver(node.args[0]) is not None
                )
            return _receiver(node.args[0]) is not None
    if isinstance(node, ast.Assign):
        for target in node.targets:
            for item in target.elts if isinstance(target, ast.Tuple) else [target]:
                model = _receiver(getattr(item, "value", None))
                if model and getattr(item, "attr", None) in WATCHED[model]:
                    return True
    # Review (2026-12-06, #3585): a statement built before its lock and run after is
    # flagged at the build line. That errs on the safe side and lets no write through.
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _raw_write(node.value)
    return False


def _receiver(node: ast.AST | None) -> str | None:
    """The model a conventionally named task or benchmark expression holds."""
    name = node.id if isinstance(node, ast.Name) else getattr(node, "attr", None)
    return RECEIVERS.get(name) if isinstance(name, str) else None


def _annotation(node: ast.AST | None) -> set[str]:
    """The names in a type annotation."""
    return (
        {item.id for item in ast.walk(node) if isinstance(item, ast.Name)}
        if node
        else set()
    )


def _fetched(function: ast.AST, tree: ast.AST | None = None) -> dict[str, set[str]]:
    """Resolve row and model names from local annotations, queries and model loops."""
    if tree is None:
        return getattr(function, "_member_bindings", {})
    names: dict[str, set[str]] = {}
    tuples = {
        target.id: {item.id for item in node.value.elts if isinstance(item, ast.Name)}
        for node in ast.iter_child_nodes(tree)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Tuple)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    returns = {
        node.name: node.returns
        for node in ast.iter_child_nodes(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.returns
    }

    def result(value: ast.AST) -> set[str]:
        """Model names explicitly carried by a get, select or annotated call."""
        value = value.value if isinstance(value, ast.Await) else value
        if not isinstance(value, ast.Call):
            return set()
        if (
            _called(value) == "get"
            and value.args
            and isinstance(value.args[0], ast.Name)
        ):
            return {value.args[0].id}
        if (annotation := returns.get(str(_called(value)))) is not None:
            return _annotation(annotation)
        if _called(value) not in {"scalar", "scalars"} or not value.args:
            return set()
        query = value.args[0]
        while isinstance(query, ast.Call):
            if _called(query) == "select" and query.args:
                model = query.args[0]
                return {model.id} if isinstance(model, ast.Name) else set()
            if not isinstance(query.func, ast.Attribute):
                break
            query = query.func.value
        return set()

    def bind(target: ast.AST, models: set[str]) -> None:
        """Record a resolved type for a name or the elements of a tuple target."""
        if isinstance(target, ast.Name):
            resolved = models & _MAPPED
            if not models or models - _MAPPED:
                resolved.add("")
            names.setdefault(target.id, set()).update(resolved)
        elif isinstance(target, ast.Tuple):
            for item in target.elts:
                bind(item, models)

    if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
        for arg in [
            *function.args.posonlyargs,
            *function.args.args,
            *function.args.kwonlyargs,
        ]:
            if arg.annotation:
                bind(ast.Name(id=arg.arg), _annotation(arg.annotation))
    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                value = (
                    node.value.value
                    if isinstance(node.value, ast.Await)
                    else node.value
                )
                annotation = (
                    returns.get(str(_called(value)))
                    if isinstance(value, ast.Call)
                    else None
                )
                if (
                    isinstance(target, ast.Tuple)
                    and isinstance(annotation, ast.Subscript)
                    and isinstance(annotation.value, ast.Name)
                    and annotation.value.id == "tuple"
                    and isinstance(annotation.slice, ast.Tuple)
                    and len(target.elts) == len(annotation.slice.elts)
                ):
                    for item, element in zip(
                        target.elts, annotation.slice.elts, strict=True
                    ):
                        bind(item, _annotation(element))
                else:
                    bind(target, result(node.value))
        elif isinstance(node, ast.AnnAssign):
            bind(
                node.target,
                _annotation(node.annotation)
                | (result(node.value) if node.value else set()),
            )
        elif isinstance(node, ast.For | ast.AsyncFor):
            models = (
                tuples.get(node.iter.id, set())
                if isinstance(node.iter, ast.Name)
                else result(node.iter)
            )
            bind(node.target, models)
    return names


def _scan(
    tree: ast.AST, module: str
) -> tuple[dict[str, list[int]], dict[str, ast.AsyncFunctionDef | ast.FunctionDef]]:
    """Each function in *tree* that writes a trigger source table, with the lines of
    those writes, and every function by qualified name."""
    writes: dict[str, list[int]] = {}
    functions: dict[str, ast.AsyncFunctionDef | ast.FunctionDef] = {}

    def walk(node: ast.AST, scope: str, fetched: dict[str, set[str]]) -> None:
        """Record *node*'s writes under *scope*, then visit its children."""
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return  # A docstring may quote SQL it does not run.
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            scope = f"{scope}.{node.name}"
            functions[scope] = node
            fetched = _fetched(node, tree)
            node._member_bindings = fetched  # type: ignore[union-attr]
        elif isinstance(node, ast.stmt | ast.expr) and _write_line(node, fetched):
            writes.setdefault(scope, []).append(node.lineno)
        for child in ast.iter_child_nodes(node):
            walk(child, scope, fetched)

    walk(tree, module, {})
    return writes, functions


def _module(path: Path) -> str:
    """The dotted name `_scan` gives the services module at *path*."""
    return ".".join(path.relative_to(SERVICES).with_suffix("").parts)


def _scanned() -> list[str]:
    """Each services module `_MARKED` finds a write shape in, and each holding a
    `COVERED` writer; collection runs that regex alone and parses nothing."""
    paths = walked_files(REPO, SCANS["services"])
    marked = {_module(path) for path in paths if _MARKED.search(path.read_text())}
    modules = [_module(path) for path in paths]
    return sorted(
        marked
        | {
            next(
                (m for m in modules if name.startswith(f"{m}.")),
                name.rpartition(".")[0],
            )
            for name in COVERED
        }
    )


def _callers(
    names: Collection[str],
    roots: Collection[tuple[Path, str, list[Path]]] | None = None,
) -> tuple[dict[str, dict[str, list[int]]], dict[str, Any], dict[str, set[str]]]:
    """Each function in *roots* (folder, module prefix, files; services and routers by
    default) calling one of *names*, its call lines and each name's spellings."""
    if roots is None:
        roots = [
            (SERVICES, "", scanned_files(REPO, SCANS["services"], untracked=True)),
            (
                SERVICES.parent / "routers",
                "routers.",
                scanned_files(REPO, SCANS["routers"], untracked=True),
            ),
        ]
    calls: dict[str, dict[str, list[int]]] = {name: {} for name in names}
    bare = {name.rsplit(".", 1)[1]: name for name in names}
    spellings = {name: {spelled} for spelled, name in bare.items()}
    found = re.compile(rf"\b(?:{'|'.join(map(re.escape, bare))})\b")
    functions: dict[str, Any] = {}
    for root, prefix, paths in roots:
        for path in paths:
            if not found.search(text := path.read_text()):
                continue
            module = prefix + ".".join(path.relative_to(root).with_suffix("").parts)
            tree = ast.parse(text)
            # `from m import writer as w` calls the writer as `w` in this module.
            local = bare | {
                alias.asname: bare[alias.name]
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
                for alias in node.names
                if alias.asname and alias.name in bare
            }
            for spelled, target in local.items():
                spellings[target].add(spelled)
            stack: list[tuple[ast.AST, str]] = [(tree, module)]
            while stack:
                node, scope = stack.pop()
                if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
                    scope = f"{scope}.{node.name}"
                    functions[scope] = node
                if (
                    isinstance(node, ast.Call)
                    and (name := local.get(str(_called(node))))
                    and (name.startswith(f"{module}.") or "._" not in name)
                ):
                    calls[name].setdefault(scope, []).append(node.lineno)
                stack.extend((child, scope) for child in ast.iter_child_nodes(node))
    return calls, functions, spellings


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


def _passes(owner: ast.AST, call: ast.AST) -> bool:
    """Whether a lock *call* in *owner*'s always-run body holds after it: a `begin()`
    block commits on exit, and a `try` handler that falls through may skip the lock."""
    if isinstance(owner, ast.With | ast.AsyncWith):
        return not any(
            isinstance(item.context_expr, ast.Call)
            and _called(item.context_expr) == "begin"
            for item in owner.items
        )
    if isinstance(owner, ast.Try):
        cover = {str(_called(call))} if isinstance(call, ast.Call) else set()
        return all(
            isinstance(handler.body[-1], ast.Return | ast.Raise)
            or any(
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Await)
                and _calls(cover, statement.value.value)
                for statement in handler.body
            )
            for handler in owner.handlers
        )
    return True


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
            elif (type(parent), field) not in _ALWAYS or not _passes(parent, call):
                return places, flags
        node = parent
    return places, flags


_LOOPS = (ast.For, ast.AsyncFor, ast.While)


def _leaves(
    call: ast.AST, loop: ast.AST, parents: dict[ast.AST, ast.AST], top: ast.AST
) -> bool:
    """Whether the body holding *call* then leaves *loop*: a `break` leaves only the
    innermost loop around it, a `return` or `raise` every loop."""
    owner, field, _ = _places(call, parents, top)[0]
    last = getattr(owner, field)[-1]
    if isinstance(last, ast.Return | ast.Raise):
        return True
    innermost = parents[call]
    while not isinstance(innermost, _LOOPS):
        innermost = parents[innermost]
    return isinstance(last, ast.Break) and innermost is loop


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
    # An awaited rollback releases the locks too.
    ends = [
        call
        for call in calls
        if _called(call) == "commit"
        or (_called(call) == "rollback" and isinstance(parents.get(call), ast.Await))
    ]
    commits = [
        (call.lineno, _exits(_places(call, parents, function)[0])) for call in ends
    ]
    # A commit in a loop also precedes, in its next pass, each write in that loop.
    looped: list[tuple[int, set[int]]] = []
    for loop in ast.walk(function):
        if isinstance(loop, _LOOPS):
            inside = {id(node) for node in ast.walk(loop)}
            if any(
                id(call) in inside and not _leaves(call, loop, parents, function)
                for call in ends
            ):
                looped.append((loop.lineno, inside))
    # An async lock call that is not awaited makes a coroutine and takes no lock.
    covers = [
        (call.lineno, *_reached(call, parents, function, fixed))
        for call in calls
        if _called(call) == cover and isinstance(parents.get(call), ast.Await)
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
                *(line for line, inside in looped if id(node) in inside),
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


@pytest.mark.parametrize("module", _scanned())
def test_every_trigger_source_writer_names_its_lock(module: str) -> None:
    """Each service write to a member-trigger source table is registered, and a call the
    registry names comes before it in its transaction."""
    path = SERVICES.joinpath(*module.split(".")).with_suffix(".py")
    text = path.read_text() if path.exists() else ""
    marked = _MARKED.search(text)
    writes, functions = _scan(ast.parse(text), module) if marked else ({}, {})
    assert set(writes) == {name for name in COVERED if name.startswith(f"{module}.")}
    late = {
        name: lines
        for name in writes
        if (cover := COVERED[name]).isidentifier()
        and (lines := _unlocked(functions[name], cover, writes[name]))
    }
    assert late == {}


def test_a_registered_writer_whose_file_is_gone_fails_its_modules_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `COVERED` writer whose module file is gone still gets that module's case, which
    fails naming the writer, as the registry-wide compare did."""
    monkeypatch.setitem(globals(), "REPO", tmp_path)
    monkeypatch.setitem(globals(), "SERVICES", tmp_path / "services/api/src/ge_api")
    monkeypatch.setitem(globals(), "COVERED", {"gone.writer": "lock_task_writes"})
    assert _scanned() == ["gone"]
    with pytest.raises(AssertionError, match="gone.writer"):
        test_every_trigger_source_writer_names_its_lock("gone")


def _calls(spellings: Collection[str], node: ast.AST) -> bool:
    """Whether *node* calls a function by one of its *spellings*."""
    return isinstance(node, ast.Call) and _called(node) in spellings


def test_each_writer_its_callers_lock_for_is_locked_by_every_caller() -> None:
    """Every call to a function `DELEGATED` lists comes from a caller it names, which
    takes the named call on every path before it, or is listed there itself."""
    assert {name for name, c in COVERED.items() if c == CALLERS} <= set(DELEGATED)
    calls, functions, spellings = _callers(DELEGATED)
    late: dict[str, list[int]] = {}
    for name, callers in DELEGATED.items():
        assert set(calls[name]) == set(callers), name
        for caller, cover in callers.items():
            if cover is None:
                assert caller in DELEGATED, caller
            elif cover.isidentifier():
                hit = partial(_calls, spellings[name])
                lines = _unlocked(functions[caller], cover, calls[name][caller], hit)
                if lines:
                    late[caller] = lines
    assert late == {}


def test_a_delegated_writer_called_by_an_alias_is_found(tmp_path: Path) -> None:
    """A caller that imports a delegated writer under another name is found as a caller,
    and its unlocked call is late."""
    (tmp_path / "caller.py").write_text(
        "from m import writer as w\n\nasync def go(s):\n    await w(s)\n"
    )
    roots = ((tmp_path, "", [tmp_path / "caller.py"]),)
    calls, functions, spellings = _callers({"m.writer"}, roots)
    assert calls == {"m.writer": {"caller.go": [4]}}
    hit = partial(_calls, spellings["m.writer"])
    assert _unlocked(functions["caller.go"], "lock_task_writes", [4], hit) == [4]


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
        ("lock_task_writes(s)\n    task.visibility = v", [3]),
        (
            "x = await lock_task_writes(s) if apply else None\n    task.visibility = v",
            [3],
        ),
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
        (
            "try:\n        await lock_task_writes(s)\n    except E:\n        pass\n"
            "    task.visibility = v",
            [6],
        ),
        (
            "try:\n        await lock_task_writes(s)\n    except E:\n        raise\n"
            "    task.visibility = v",
            [],
        ),
        (
            "try:\n        await lock_task_writes(s)\n    except E:\n"
            "        await lock_task_writes(s)\n    task.visibility = v",
            [],
        ),
        (
            "async with s.begin():\n        await lock_task_writes(s)\n"
            "    task.visibility = v",
            [4],
        ),
        (
            "async with s.begin():\n        await lock_task_writes(s)\n"
            "        task.visibility = v",
            [],
        ),
        (
            "await lock_task_writes(s)\n    await s.rollback()\n"
            "    task.visibility = v",
            [4],
        ),
        (
            "await lock_task_writes(s)\n    if other:\n        await s.rollback()\n"
            "        return\n    task.visibility = v",
            [],
        ),
        (
            "await lock_task_writes(s)\n    for x in v:\n        task.visibility = x\n"
            "        await s.commit()",
            [4],
        ),
        (
            "await lock_task_writes(s)\n    for x in v:\n        task.visibility = x",
            [],
        ),
        (
            "await lock_task_writes(s)\n    for x in v:\n        task.visibility = x\n"
            "        await s.commit()\n        break",
            [],
        ),
        (
            "await lock_task_writes(s)\n    for x in v:\n        for y in other:\n"
            "            task.visibility = y\n            await s.commit()\n"
            "            break",
            [5],
        ),
        (
            "for x in v:\n        await lock_task_writes(s)\n"
            "        task.visibility = x\n        await s.commit()",
            [],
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
        ("sa.text('UPDATE tasks SET VISIBILITY = :v WHERE x')", True),
        ("sa.text('UPDATE custom_benchmarks b SET approved_task_count = 1')", False),
    ],
)
def test_the_writer_scan_finds_each_write_shape(source: str, writes: bool) -> None:
    """A write the triggers read, in any shape services use, is found; a write of an
    unread column or another table is not."""
    found, _ = _scan(ast.parse(f"async def f():\n    {source}\n"), "m")
    assert ("m.f" in found) is writes
    assert not writes or _MARKED.search(source)


def test_task_deletion_scans_the_cleared_model_loop() -> None:
    """The removal's loop deletes a member-trigger source table."""
    tree = ast.parse((SERVICES / "task_deletion.py").read_text())
    writes, functions = _scan(tree, "task_deletion")
    function = functions["task_deletion.remove_version"]
    loop = next(
        node
        for node in ast.walk(function)
        if isinstance(node, ast.For)
        and isinstance(node.iter, ast.Name)
        and node.iter.id == "CLEARED"
    )
    assert isinstance(loop.target, ast.Name)
    line = next(
        node.lineno
        for node in ast.walk(loop)
        if isinstance(node, ast.Call)
        and _called(node) == "delete"
        and node.args
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == loop.target.id
    )
    assert line in writes["task_deletion.remove_version"]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("async def f(old: Submission):\n    await s.delete(old)", False),
        ("async def f(row: Task):\n    await s.delete(row)", True),
        (
            "async def f():\n    row = await s.get(Task, x)\n    await s.delete(row)",
            True,
        ),
        (
            "async def f():\n    old = await s.get(Submission, x)\n"
            "    await s.delete(old)",
            False,
        ),
        (
            "async def f():\n    row = await s.scalar(sa.select(CustomBenchmark))\n"
            "    await s.delete(row)",
            True,
        ),
        (
            "async def f():\n    for row in await s.scalars(sa.select(TaskShare)):\n"
            "        await s.delete(row)",
            True,
        ),
        (
            "MODELS = (Submission, CustomBenchmarkTask)\nasync def f():\n"
            "    for model in MODELS:\n        await s.execute(sa.delete(model))",
            True,
        ),
        (
            "async def load() -> tuple[CustomBenchmark, datetime]: ...\n"
            "async def f():\n    row, _ = await load()\n    await s.delete(row)",
            True,
        ),
        (
            "async def load() -> tuple[Submission, Task]: ...\n"
            "async def f():\n    old, other = await load()\n    await s.delete(old)",
            False,
        ),
        (
            "async def f():\n    old = await s.scalar("
            "sa.select(Submission).where(sa.select(Task)))\n    await s.delete(old)",
            False,
        ),
        (
            "async def f():\n    old = await s.get(Submission, x)\n"
            "    old = unknown()\n    await s.delete(old)",
            True,
        ),
        (
            "async def f():\n    task = pending.get(task_id)\n    await s.delete(task)",
            True,
        ),
        ("async def f(task: Any):\n    await s.delete(task)", True),
        ("async def f(task: Any | Submission):\n    await s.delete(task)", True),
        ("async def f():\n    await s.delete(old)", True),
        ("async def f():\n    await s.delete(row)", False),
    ],
)
def test_delete_resolves_models_before_name_fallback(
    source: str, expected: bool
) -> None:
    """Known models decide deletes; unknown receivers use the existing name fallback."""
    writes, functions = _scan(ast.parse(source), "m")
    assert ("m.f" in writes) is expected
    if expected:
        assert _unlocked(functions["m.f"], "lock_task_writes", writes["m.f"])
    assert _MARKED.search(source)
