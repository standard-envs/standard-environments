"""#1227: `FOR UPDATE` on a row a stored-score row points at blocks the projection's
foreign-key check, so a lock there takes `key_share=True` unless its site is listed."""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from source_scan_support import marked_lines, spans

from ge_api.db.base import Base
from ge_api.db.tables import score_projection
from scripts.repo_scans import scanned_files

REPO = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/*/src/**/*.py", "packages/*/src/**/*.py")
#: (module, function) -> why that site still holds the parent row `FOR UPDATE`.
KEEPS_FOR_UPDATE: dict[tuple[str, str], str] = {}
#: Calls whose arguments filter or shape rows; only their receiver names locked rows.
_FILTERS = frozenset(
    {
        "where",
        "filter",
        "filter_by",
        "order_by",
        "group_by",
        "having",
        "limit",
        "offset",
        "options",
        "execution_options",
        "with_for_update",
        "params",
        "distinct",
        "correlate",
    }
)


def projection_parents() -> frozenset[str]:
    """Model names of every table a stored-score row holds a foreign key to."""
    tables = {
        key.column.table.name
        for mapper in Base.registry.mappers
        if mapper.class_.__module__ == score_projection.__name__
        for key in mapper.local_table.foreign_keys
    }
    return frozenset(
        mapper.class_.__name__
        for mapper in Base.registry.mappers
        if getattr(mapper.local_table, "name", None) in tables
    )


@dataclass(frozen=True, slots=True)
class Site:
    """One exclusive row lock on a parent model: its module, def, models and line."""

    module: str
    function: str
    models: frozenset[str]
    line: int


def _true(value: ast.expr | None) -> bool:
    """Whether *value* is the literal `True`."""
    return isinstance(value, ast.Constant) and value.value is True


def _weaker(flags: dict[str | None, ast.expr]) -> bool:
    """Whether literal `read=True` or `key_share=True` keeps a lock off `FOR UPDATE`."""
    # Reviewed (PR 1236): `read=True, key_share=True` (FOR KEY SHARE) passes on purpose.
    # This guard keeps parent rows open to FK checks, which no weaker lock blocks;
    # identity uses FOR KEY SHARE to hold a row against deletion only. Whether a
    # site's lock is strong enough for its writes is that site's test.
    return _true(flags.get("read")) or _true(flags.get("key_share"))


def _exclusive(lock: ast.expr) -> bool:
    """Whether a `with_for_update=` value can mean plain `FOR UPDATE`."""
    if isinstance(lock, ast.IfExp):
        return _exclusive(lock.body) or _exclusive(lock.orelse)
    if isinstance(lock, ast.Constant):
        return lock.value is True
    if isinstance(lock, ast.Dict):
        return not _weaker(
            {
                key.value: value
                for key, value in zip(lock.keys, lock.values, strict=True)
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            }
        )
    return True


class _Scope:
    """Resolves names inside one def to the parent models they can stand for."""

    def __init__(
        self, function: ast.AST | None, aliases: dict[str, str], parents: frozenset[str]
    ) -> None:
        self.aliases, self.parents = aliases, parents
        self.annotations: dict[str, ast.expr] = {}
        self.assignments: list[tuple[int, str, ast.expr]] = []
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            return
        arguments = function.args
        for argument in (
            *arguments.posonlyargs,
            *arguments.args,
            *arguments.kwonlyargs,
        ):
            if argument.annotation is not None:
                self.annotations[argument.arg] = argument.annotation
        for node in ast.walk(function):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.assignments.append((node.lineno, target.id, node.value))
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value is not None
            ):
                self.assignments.append((node.lineno, node.target.id, node.value))

    def models(self, node: ast.AST, before: int) -> frozenset[str]:
        """Parent models whose rows *node*, read as a statement or row, would lock."""
        if isinstance(node, ast.Name):
            name = self.aliases.get(node.id, node.id)
            if name in self.parents:
                return frozenset({name})
            if node.id in self.annotations:
                return self.models(self.annotations[node.id], before)
            earlier = [a for a in self.assignments if a[1] == node.id and a[0] < before]
            if earlier:
                line, _name, value = max(earlier, key=lambda a: a[0])
                return self.models(value, line)
            return frozenset()
        if isinstance(node, ast.Attribute):
            if node.attr in self.parents:
                return frozenset({node.attr})
            return self.models(node.value, before)
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in _FILTERS:
                return self.models(func.value, before)
            if isinstance(func, ast.Attribute) and func.attr == "get" and node.args:
                return self.models(node.args[0], before)
        found: frozenset[str] = frozenset()
        for child in ast.iter_child_nodes(node):
            found |= self.models(child, before)
        return found


def sites(source: str, module: str, parents: frozenset[str]) -> Iterator[Site]:
    """Every lock in *source* that can be plain `FOR UPDATE` on a *parents* row; only a
    file naming a parent and lines naming `with_for_update` hold one (Tests rule 9)."""
    if not any(model in source for model in parents):
        return
    if not (marked := marked_lines(source, "with_for_update")):
        return
    tree = ast.parse(source)

    @cache
    def aliases() -> dict[str, str]:
        """Each name the module imports, as the name it was imported by, from the nodes
        whose lines spell `import`, as each `from` import's do."""
        imports = marked_lines(source, "import")
        found: dict[str, str] = {}
        todo: deque[ast.AST] = deque(
            [tree]
        )  # Breadth first, as `ast.walk`, so a later import wins.
        while todo:
            node = todo.popleft()
            if isinstance(node, ast.ImportFrom):
                found.update({a.asname or a.name: a.name for a in node.names})
            todo.extend(c for c in ast.iter_child_nodes(node) if spans(c, imports))
        return found

    def scoped(function: ast.AST | None) -> Callable[[], _Scope]:
        """*function*'s scope, built when a lock in it is first read."""
        return cache(lambda: _Scope(function, aliases(), parents))

    def walk(node: ast.AST, scope: str, owner: Callable[[], _Scope]) -> Iterator[Site]:
        """Visit *node*, tracking the dotted name and scope of its enclosing def."""
        if not spans(node, marked):
            return
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            scope = f"{scope}.{node.name}" if scope else node.name
            if not isinstance(node, ast.ClassDef):
                owner = scoped(node)
        if isinstance(node, ast.Call):
            yield from _locks(node, module, scope, owner)
        for child in ast.iter_child_nodes(node):
            yield from walk(child, scope, owner)

    yield from walk(tree, "", scoped(None))


def _locks(
    call: ast.Call, module: str, scope: str, owner: Callable[[], _Scope]
) -> Iterator[Site]:
    """The exclusive parent lock *call* takes, if any."""
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr == "with_for_update":
        flags = {k.arg: k.value for k in call.keywords}
        if _weaker(flags):
            return
        line = func.end_lineno or call.lineno
        models = owner().models(flags.get("of", func.value), line)
    else:
        keyword = next((k for k in call.keywords if k.arg == "with_for_update"), None)
        if keyword is None or not _exclusive(keyword.value):
            return
        line = keyword.lineno
        models = owner().models(call.args[0], line) if call.args else frozenset()
    if models:
        yield Site(module, scope, models, line)


def exclusive_parent_locks() -> list[Site]:
    """Every exclusive parent-row lock in the services' and packages' sources."""
    parents = projection_parents()
    found: list[Site] = []
    for path in scanned_files(REPO, SCANS, untracked=True):
        module = path.relative_to(REPO).as_posix()
        found.extend(sites(path.read_text(), module, parents))
    return found


def test_parents_come_from_the_projection_tables_foreign_keys():
    """A stored score points at its trial and its job, so both rows are guarded."""
    assert {"JobSubmission", "Trial"} <= projection_parents()


def test_guard_sees_every_way_a_lock_is_spelled():
    """Each spelling the sources use is read for its strength and its locked model."""
    source = """
from ge_api.db.tables import JobSubmission, Trial, TaskQaSession
from ge_api.db.tables import JobSubmission as Job

async def chained(session):
    await session.scalar(sa.select(JobSubmission).where(x).with_for_update())

async def column(sync):
    sync.execute(sa.select(JobSubmission.workflow_run_id).with_for_update())

async def by_key(session, job_id):
    await session.get(JobSubmission, job_id, with_for_update=True)

async def refreshed(session, job: JobSubmission, lock: bool):
    await session.refresh(job, with_for_update=lock or None)

async def built(session, shared: bool):
    query = sa.select(Trial, Job).join(Job, Trial.job_id == Job.job_id)
    query = query.where(Trial.trial_id == 1)
    return query.with_for_update(read=shared, of=Job)

async def claimed(session):
    await session.scalar(sa.select(Trial).with_for_update(skip_locked=True))

async def fine(session, job_id, lock: bool):
    await session.scalar(sa.select(JobSubmission).with_for_update(key_share=True))
    await session.scalar(sa.select(Trial).with_for_update(read=True))
    await session.get(JobSubmission, job_id, with_for_update={"key_share": True})
    await session.refresh(job, with_for_update={"key_share": True} if lock else None)
    await session.get(TaskQaSession, job_id, with_for_update=True)
    await session.scalar(
        sa.select(TaskQaSession).where(
            TaskQaSession.job_id.in_(sa.select(JobSubmission.job_id))
        ).with_for_update()
    )
"""
    found = {
        site.function: site.models
        for site in sites(source, "m.py", frozenset({"JobSubmission", "Trial"}))
    }
    assert found == {
        "chained": {"JobSubmission"},
        "column": {"JobSubmission"},
        "by_key": {"JobSubmission"},
        "refreshed": {"JobSubmission"},
        "built": {"JobSubmission"},
        "claimed": {"Trial"},
    }


def test_parent_row_locks_let_foreign_key_checks_through():
    """Only a site listed with its reason holds a parent row `FOR UPDATE`."""
    found = exclusive_parent_locks()
    unlisted = [
        f"{site.module}:{site.line} {site.function} locks {sorted(site.models)}"
        for site in found
        if (site.module, site.function) not in KEEPS_FOR_UPDATE
    ]
    assert not unlisted, (
        "use .with_for_update(key_share=True) (FOR NO KEY UPDATE), or list the site "
        "in KEEPS_FOR_UPDATE with why it must block foreign keys:\n"
        + "\n".join(unlisted)
    )
    present = {(site.module, site.function) for site in found}
    assert present >= KEEPS_FOR_UPDATE.keys(), "remove listed sites that are gone"
