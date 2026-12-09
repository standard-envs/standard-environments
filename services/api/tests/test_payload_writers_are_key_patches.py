"""No code path assigns a whole `harbor_payload` or mutates one in place: a writer
sets or clears its own keys through `payload_patch`, or is named in `ALLOWED`."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest
from source_scan_support import marked_lines, spans

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/*/src/**/*.py", "packages/*/src/**/*.py")
MUTATORS = {"update", "pop", "setdefault", "clear", "popitem"}
PAYLOAD = "harbor_payload"

#: One write: its file, the function that holds it and how it writes.
Write = tuple[str, str, str]

#: One row per write, with why it stays whole; a function's second write needs its own.
ALLOWED: list[tuple[str, str, str, str]] = [
    (
        "services/api/src/ge_api/services/results.py",
        "ingest_job_result",
        "dict",
        "ingest's upsert stores the job document it was given",
    ),
    (
        "services/api/src/ge_api/services/results.py",
        "ingest_trial_result",
        "dict",
        "ingest's upsert stores the trial document it was given",
    ),
    (
        "services/api/src/ge_api/services/results.py",
        "record_job_spend_without_result",
        "keyword",
        "marks a new spend-only row; conflict updates leave the payload alone",
    ),
    (
        "services/api/src/ge_api/services/ingest.py",
        "_upsert_dataset",
        "keyword",
        "a dataset row's own manifest, not a trial or job payload",
    ),
    (
        "services/api/src/ge_api/services/harbor_dataset_publish.py",
        "PostgresDatasetPublisher._publish_locked",
        "keyword",
        "a dataset row's own manifest, not a trial or job payload",
    ),
    (
        "services/api/src/ge_api/services/observability.py",
        "_project_trial",
        "assign",
        "sets the response object's payload to a copy of the chosen keys",
    ),
    (
        "services/api/src/ge_api/services/observability.py",
        "_project_trial",
        "item",
        "sets one key on that response copy, never on the stored row",
    ),
    (
        "services/api/src/ge_api/services/observability.py",
        "_project_trial",
        "method",
        "drops one key from that response copy, never from the stored row",
    ),
    (
        "services/api/src/ge_api/services/trial_projection.py",
        "load_trial_detail",
        "assign",
        "copies the stored payload onto the response object",
    ),
    (
        "services/api/src/ge_api/services/score_projection.py",
        "_metric_values.record",
        "keyword",
        "copies the stored payload into a read-only record",
    ),
]


def _is_payload(node: ast.AST | None) -> bool:
    """Whether *node* reads or names a `harbor_payload` attribute."""
    return isinstance(node, ast.Attribute) and node.attr == PAYLOAD


def _names_payload(node: ast.AST | None) -> bool:
    """Whether *node* is the column, as an attribute or the string `harbor_payload`."""
    return _is_payload(node) or (
        isinstance(node, ast.Constant) and node.value == PAYLOAD
    )


def _is_key_patch(node: ast.AST) -> bool:
    """Whether *node* is a `patched(...)` call, the shared key-patch expression."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "patched"
    )


def _whole_payload_writes(source: str) -> list[tuple[str, str]]:
    """Each (enclosing function, kind) in *source* writing a payload whole or in place,
    not by `patched`, on lines naming it, so a split or escaped name is missed."""
    if not (marked := marked_lines(source, PAYLOAD)):
        return []
    found: list[tuple[str, str]] = []
    scope: list[str] = []
    # Review finding shown invalid: the column is plain JSONB (no `MutableDict`, no
    # `flag_modified` in the code), so a payload bound to a name and edited in place
    # never reaches the row; it persists only by assignment, `.values` or `setattr`.

    def target_kind(target: ast.AST) -> str | None:
        """How an assignment or delete target writes a payload, or None."""
        if _is_payload(target):
            return "assign"
        if isinstance(target, ast.Subscript) and _is_payload(target.value):
            return "item"
        if isinstance(target, ast.Subscript) and _names_payload(target.slice):
            return "keyed"
        return None

    class Walk(ast.NodeVisitor):
        """Collects the writes while tracking the function it is inside."""

        def visit(self, node: ast.AST) -> None:
            """Visit *node* when its lines name the payload, as a write's lines do."""
            if spans(node, marked):
                super().visit(node)

        def add(self, kind: str | None) -> None:
            """Record one write under the current function."""
            if kind is not None:
                found.append((".".join(scope) or "<module>", kind))

        def scoped(
            self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
        ) -> None:
            """Visit a function or class body under its name."""
            scope.append(node.name)
            self.generic_visit(node)
            scope.pop()

        visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = scoped

        def visit_Assign(self, node: ast.Assign) -> None:
            """A plain assignment to a payload or one of its items."""
            for target in node.targets:
                kind = target_kind(target)
                if kind == "keyed" and _is_key_patch(node.value):
                    continue
                self.add(kind)
            self.generic_visit(node)

        def visit_AugAssign(self, node: ast.AugAssign) -> None:
            """An augmented assignment such as `row.harbor_payload |= {...}`."""
            self.add(target_kind(node.target))
            self.generic_visit(node)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            """An annotated assignment to an attribute, not a class field."""
            if isinstance(node.target, ast.Attribute):
                self.add(target_kind(node.target))
            self.generic_visit(node)

        def visit_Delete(self, node: ast.Delete) -> None:
            """A `del row.harbor_payload[key]`."""
            for target in node.targets:
                self.add(target_kind(target))
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            """A keyword write, an in-place method call or a `setattr`."""
            for keyword in node.keywords:
                if keyword.arg == "harbor_payload" and not _is_key_patch(keyword.value):
                    self.add("keyword")
            if (
                isinstance(node.func, ast.Attribute)
                and _is_payload(node.func.value)
                and node.func.attr in MUTATORS
            ):
                self.add("method")
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "setattr"
                and len(node.args) > 1
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "harbor_payload"
            ):
                self.add("setattr")
            self.generic_visit(node)

        def visit_Dict(self, node: ast.Dict) -> None:
            """A mapping keyed by the column or by `"harbor_payload"`, as `.values()`
            takes."""
            for key, value in zip(node.keys, node.values, strict=True):
                if _names_payload(key) and not _is_key_patch(value):
                    self.add("dict")
            self.generic_visit(node)

    Walk().visit(ast.parse(source))
    return found


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("def f(row):\n    row.harbor_payload = {**row.harbor_payload}\n", "assign"),
        ("def f(row):\n    row.harbor_payload['k'] = 1\n", "item"),
        ("def f(row):\n    row.harbor_payload |= {'k': 1}\n", "assign"),
        ("def f(row):\n    del row.harbor_payload['k']\n", "item"),
        ("def f(row):\n    row.harbor_payload.update(k=1)\n", "method"),
        ("def f(row):\n    row.harbor_payload.pop('k')\n", "method"),
        ("def f(sa):\n    sa.update(T).values(harbor_payload=x)\n", "keyword"),
        ("def f(sa):\n    sa.update(T).values({'harbor_payload': x})\n", "dict"),
        ("def f(sa):\n    sa.update(T).values({T.harbor_payload: x})\n", "dict"),
        ("def f(values):\n    values['harbor_payload'] = x\n", "keyed"),
        ("def f(row):\n    setattr(row, 'harbor_payload', x)\n", "setattr"),
    ],
)
def test_the_detector_flags_each_way_a_payload_is_written_whole(source, kind) -> None:
    """Each assignment, in-place edit, keyword, mapping and setattr shape is found
    under the function that holds it."""
    assert _whole_payload_writes(source) == [("f", kind)]


@pytest.mark.parametrize(
    "source",
    [
        "def f(sa):\n"
        "    sa.update(T).values(harbor_payload=patched(T.harbor_payload))\n",
        "def f(sa):\n    return {'harbor_payload': patched(T.harbor_payload, {})}\n",
        "def f(sa):\n    return {T.harbor_payload: patched(T.harbor_payload, {})}\n",
        "def f(values):\n    values['harbor_payload'] = patched(T.harbor_payload)\n",
        "async def f(s, row):\n    await patch_payload(s, row, {'k': 1})\n",
        "def f(row):\n    return row.harbor_payload.get('k')\n",
    ],
)
def test_the_detector_accepts_a_key_patch_and_a_read(source) -> None:
    """A `patched` expression, a `patch_payload` call and a read are not writes."""
    assert _whole_payload_writes(source) == []


def _differences(
    found: list[Write], allowed: list[Write]
) -> tuple[list[Write], list[Write]]:
    """The writes found beyond those allowed and the allowed ones not found, each write
    counted on its own."""
    seen, listed = Counter(found), Counter(allowed)
    return sorted((seen - listed).elements()), sorted((listed - seen).elements())


def test_a_second_write_in_an_allowed_function_is_not_hidden() -> None:
    """One more write in a function that already holds an allowed one is reported, and
    an allowed write that is gone is stale."""
    write = ("a.py", "f", "dict")
    assert _differences([write, write], [write]) == ([write], [])
    assert _differences([write], [write, write]) == ([], [write])


def test_every_whole_payload_write_is_a_named_exception() -> None:
    """Source writes a payload whole or in place only where `ALLOWED` names that write,
    and each name still matches a write."""
    found: list[Write] = []
    for module in scanned_files(ROOT, SCANS, untracked=True):
        relative = str(module.relative_to(ROOT))
        for function, kind in _whole_payload_writes(module.read_text()):
            found.append((relative, function, kind))

    unlisted, stale = _differences(found, [write[:3] for write in ALLOWED])
    assert unlisted == [], (
        f"assign these keys with payload_patch.patch_payload or patched(): {unlisted}"
    )
    assert stale == [], f"remove these stale ALLOWED entries: {stale}"
