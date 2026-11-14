"""R4b: the ingest half of the trust boundary has one door, structurally.

The classifier's half is already pinned: exactly one production site constructs
``FilesystemEvidence("host_attested", …)``, and an AST guard in the worker suite
asserts it and names its enclosing function.

Ingest is the other half, and it was unpinned. ``_evidence_projection`` accepts
an attested ``_TrialEvidence`` **by design** — that is how classifier output
reaches the database — so nothing there can tell a genuine attestation from a
fabricated one. What keeps the door single is two facts about the call graph:

1. the only ``_TrialEvidence(…)`` built with arguments is the one in
   ``_read_trial_results`` that copies a ``FilesystemEvidence`` field by field,
   and
2. the private ``_evidence`` parameter has exactly one caller, which passes a
   candidate produced by that same function.

Both hold today. Neither was enforced, so a later edit anywhere in the API
package could open a second door — an inline ``_TrialEvidence(authority=…)``, or
a second caller handing ``ingest_trial_result`` an authority of its own — and no
test would notice, because every such edit produces valid code that ingests
successfully.

This guard is structural for the same reason the classifier's is: the property
is "no second site exists", which no behavioural test can express. It reads the
production sources rather than importing them, so a new module under any
production root is covered the moment it is added.

Bare ``_TrialEvidence()`` is deliberately allowed anywhere. It cannot carry
authority — the field defaults to the compatibility projection — and the two
existing bare calls are the fallbacks that keep an un-classified ingest on it.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

#: Every production source root: a second ingest door is one wherever it is opened,
#: so all are scanned, not only `ge_api.services.results`, which owns the type.
PRODUCTION_ROOTS = (
    "packages/ge-core/src",
    "packages/ge-criteria/src",
    "packages/ge-adapter-apex/src",
    "services/api/src",
    "services/worker/src",
    "cli/src",
)

#: The one site allowed to build evidence carrying an authority, and the one
#: site allowed to hand it to the private ingest parameter.
EVIDENCE_SOURCE = ("ge_api/services/results.py", "_read_trial_results")
EVIDENCE_SINK = ("ge_api/services/results.py", "ingest_job_result")


def _production_modules() -> list[tuple[str, ast.Module]]:
    modules = []
    for root in PRODUCTION_ROOTS:
        base = REPO / root
        assert base.is_dir(), f"production root missing: {root}"
        for path in sorted(base.rglob("*.py")):
            modules.append(
                (
                    path.relative_to(base).as_posix(),
                    ast.parse(path.read_text(), filename=str(path)),
                )
            )
    return modules


def _enclosing_function(tree: ast.Module, node: ast.AST) -> str | None:
    """The innermost function containing `node`, by line span."""
    best: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for candidate in ast.walk(tree):
        if not isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        end = candidate.end_lineno or candidate.lineno
        if candidate.lineno <= node.lineno <= end and (
            best is None or candidate.lineno > best.lineno
        ):
            best = candidate
    return best.name if best else None


def _calls(tree: ast.Module, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
    ]


def _builds_its_own_evidence(relative: str, tree: ast.Module) -> bool:
    """A non-owner module defining its own `_TrialEvidence` and importing none from
    `results`: its bare calls build that local class, not the ingest type."""
    defines = any(
        isinstance(node, ast.ClassDef) and node.name == "_TrialEvidence"
        for node in tree.body
    )
    imports = any(
        isinstance(node, ast.ImportFrom)
        and (node.module or "").split(".")[-1] == "results"
        and any(alias.name == "_TrialEvidence" for alias in node.names)
        for node in ast.walk(tree)
    )
    return relative != EVIDENCE_SOURCE[0] and defines and not imports


def test_r4b_only_the_classifier_reader_builds_evidence_with_an_authority() -> None:
    """No production site outside `_read_trial_results` may set an authority."""
    sites = [
        (relative, _enclosing_function(tree, call))
        for relative, tree in _production_modules()
        if not _builds_its_own_evidence(relative, tree)
        for call in _calls(tree, "_TrialEvidence")
        if call.args or call.keywords
    ]

    assert sites == [EVIDENCE_SOURCE]


def test_r4b_the_classifier_reader_copies_evidence_rather_than_asserting_it() -> None:
    """The one construction reads every field off a classifier result.

    Field-by-field copying is what makes the single site harmless: it cannot
    name an authority of its own, only forward the one the classifier decided.
    A future edit that replaced any of these with a literal would still be the
    only site, and the guard above would still pass -- so the values are pinned
    here as well as the location.
    """
    [(_relative, tree)] = [
        (relative, tree)
        for relative, tree in _production_modules()
        if relative == EVIDENCE_SOURCE[0]
    ]
    [call] = [
        node for node in _calls(tree, "_TrialEvidence") if node.args or node.keywords
    ]

    assert call.args == []
    authority = {keyword.arg: keyword.value for keyword in call.keywords}["authority"]
    reason = {keyword.arg: keyword.value for keyword in call.keywords}["reason"]
    for field, attribute in ((authority, "authority"), (reason, "reason")):
        assert isinstance(field, ast.Attribute), ast.dump(field)
        assert field.attr == attribute
        assert isinstance(field.value, ast.Name)
        assert field.value.id == "evidence"


def test_r4b_the_private_evidence_parameter_has_exactly_one_caller() -> None:
    """Only the batch ingest may hand `ingest_trial_result` an authority.

    The parameter is private and underscore-prefixed precisely because passing
    it is passing trust. One caller, in the function that just read the
    classifier's output, is the whole contract.
    """
    sites = [
        (relative, _enclosing_function(tree, call), keyword.value)
        for relative, tree in _production_modules()
        for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call))
        for keyword in call.keywords
        if keyword.arg == "_evidence"
    ]

    assert [(relative, function) for relative, function, _ in sites] == [EVIDENCE_SINK]
    # And it forwards a candidate's evidence rather than one built at the call.
    [(_relative, _function, passed)] = sites
    assert isinstance(passed, ast.Attribute), ast.dump(passed)
    assert passed.attr == "evidence"
    assert isinstance(passed.value, ast.Name)
    assert passed.value.id == "candidate"


def test_r4b_guard_would_notice_a_second_door() -> None:
    """The guard fails on an added site, rather than only on a moved one.

    A structural guard that passes against a mutated source proves nothing, so
    the mutation is applied here: two synthetic modules, one opening each door,
    are parsed through the same collectors the tests above use.
    """
    second_source = ast.parse(
        "def backfill():\n"
        "    return _TrialEvidence(authority='host_attested', reason=None)\n"
    )
    second_sink = ast.parse(
        "def backfill():\n    return ingest_trial_result(_evidence=forged)\n"
    )

    assert [
        _enclosing_function(second_source, call)
        for call in _calls(second_source, "_TrialEvidence")
        if call.args or call.keywords
    ] == ["backfill"]
    assert [
        _enclosing_function(second_sink, call)
        for call in (
            node for node in ast.walk(second_sink) if isinstance(node, ast.Call)
        )
        for keyword in call.keywords
        if keyword.arg == "_evidence"
    ] == ["backfill"]


def test_r4b_a_same_named_local_class_is_not_a_door() -> None:
    """A module's own `_TrialEvidence` is skipped; the owner, an aliased subclass of the
    ingest type and a bare second site are still read."""
    local = ast.parse(
        "class _TrialEvidence:\n    trials: dict\n"
        "def page():\n    return _TrialEvidence(trials={})\n"
    )
    subclass = ast.parse(
        "from ge_api.services.results import _TrialEvidence as _Base\n"
        "class _TrialEvidence(_Base):\n    pass\n"
        "def backfill():\n    return _TrialEvidence(authority='host_attested')\n"
    )
    second_source = ast.parse(
        "def backfill():\n"
        "    return _TrialEvidence(authority='host_attested', reason=None)\n"
    )

    assert _builds_its_own_evidence("ge_api/services/runs.py", local)
    assert not _builds_its_own_evidence(EVIDENCE_SOURCE[0], local)
    assert not _builds_its_own_evidence("ge_api/services/pages.py", subclass)
    assert not _builds_its_own_evidence("ge_api/services/pages.py", second_source)
