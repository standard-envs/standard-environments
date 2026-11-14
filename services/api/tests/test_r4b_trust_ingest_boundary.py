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

import pytest

REPO = Path(__file__).resolve().parents[3]

# Finding shown invalid (headless review, 2026-11-14): the old comment said nothing
# outside `results` references the name, but `cli_run_artifacts.py` and
# `cli_run_import.py` import it, and six roots are listed, not four.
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
    """A non-owner module whose only `_TrialEvidence` is its own top-level class, with
    no import, attribute, rebinding or base of that name: its calls build that class."""
    name = "_TrialEvidence"
    own = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name]
    bases = [part for node in own for base in node.bases for part in ast.walk(base)]
    definitions = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    other = [
        node
        for node in ast.walk(tree)
        if node not in own
        and (
            (isinstance(node, definitions) and node.name == name)
            or (isinstance(node, ast.Attribute) and node.attr == name)
            or (isinstance(node, ast.alias) and name in (node.name, node.asname))
            or (
                isinstance(node, ast.Name)
                and node.id == name
                and (not isinstance(node.ctx, ast.Load) or node in bases)
            )
        )
    ]
    return relative != EVIDENCE_SOURCE[0] and len(own) == 1 and not other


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


#: The unrelated class #1848 added to `ge_api/services/runs.py`, in its own shape.
LOCAL_CLASS = (
    "from dataclasses import dataclass, field as dataclass_field\n"
    "@dataclass(frozen=True, slots=True)\n"
    "class _TrialEvidence:\n"
    "    trials: dict = dataclass_field(default_factory=dict)\n"
    "def _trial_evidence_by_job():\n"
    "    return _TrialEvidence(trials={})\n"
)
FORGED = "    return _TrialEvidence(authority='host_attested')\n"


@pytest.mark.parametrize(
    ("relative", "source", "skipped"),
    [
        ("ge_api/services/runs.py", LOCAL_CLASS, True),
        (EVIDENCE_SOURCE[0], LOCAL_CLASS, False),
        (
            "ge_api/services/pages.py",
            "from ge_api.services.results import _TrialEvidence as _Base\n"
            "class _TrialEvidence(_Base):\n    pass\n"
            "def backfill():\n" + FORGED,
            False,
        ),
        (
            "ge_api/services/pages.py",
            "import ge_api.services.results as r\n"
            "class _TrialEvidence(r._TrialEvidence):\n    pass\n"
            "def backfill():\n" + FORGED,
            False,
        ),
        (
            "ge_api/services/pages.py",
            LOCAL_CLASS + "def backfill():\n"
            "    from ge_api.services import results as _r\n"
            "    _TrialEvidence = _r._TrialEvidence\n" + FORGED,
            False,
        ),
        ("ge_api/services/pages.py", "def backfill():\n" + FORGED, False),
    ],
    ids=[
        "own-class",
        "owner-module",
        "aliased-subclass",
        "attribute-subclass",
        "rebound-in-a-function",
        "bare-second-site",
    ],
)
def test_r4b_a_same_named_local_class_is_not_a_door(
    relative: str, source: str, skipped: bool
) -> None:
    """Only a module whose sole `_TrialEvidence` is its own class is skipped; every
    way of reaching the ingest type under that name is still read."""
    assert _builds_its_own_evidence(relative, ast.parse(source)) is skipped
