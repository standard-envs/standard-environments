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
import re
from pathlib import Path

from scripts.repo_scans import scan_matches, scanned_files

REPO = Path(__file__).resolve().parents[3]

#: Every production source root. `_TrialEvidence` is private to
#: `ge_api.services.results` today and nothing outside it references the name,
#: but a second door is a second door wherever it is opened, so all four roots
#: are scanned rather than only the package that currently owns the type.
SCANS = (
    "packages/ge-core/src/**/*.py",
    "packages/ge-cli-core/src/**/*.py",
    "packages/ge-criteria/src/**/*.py",
    "packages/ge-adapter-apex/src/**/*.py",
    "services/api/src/**/*.py",
    "services/worker/src/**/*.py",
    "cli/src/**/*.py",
)

#: The one site allowed to build evidence carrying an authority, and the one
#: site allowed to hand it to the private ingest parameter.
EVIDENCE_SOURCE = ("ge_api/services/results.py", "_read_trial_results")
EVIDENCE_SINK = ("ge_api/services/results.py", "ingest_job_result")


_EVIDENCE_CALL = re.compile(r"_TrialEvidence\s*\(")
_EVIDENCE_KEYWORD = re.compile(r"_evidence\s*=")


def _production_modules() -> list[tuple[str, ast.Module]]:
    """Parse production files that spell `_TrialEvidence(` or `_evidence=`.

    A hit spelled without those two patterns would be missed.
    """
    modules = []
    paths = scanned_files(REPO, SCANS, untracked=True)
    names = [path.relative_to(REPO).as_posix() for path in paths]
    for root in SCANS:
        found = any(scan_matches((root,), name) for name in names)
        assert found, f"production root missing: {root}"
    for path, name in zip(paths, names, strict=True):
        text = path.read_text()
        if (
            _EVIDENCE_CALL.search(text) is None
            and _EVIDENCE_KEYWORD.search(text) is None
        ):
            continue
        # Named from its source root, as `EVIDENCE_SOURCE` is.
        module = name.split("/src/", 1)[1]
        modules.append((module, ast.parse(text, filename=str(path))))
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


def test_r4b_only_the_classifier_reader_builds_evidence_with_an_authority() -> None:
    """No production site outside `_read_trial_results` may set an authority."""
    sites = [
        (relative, _enclosing_function(tree, call))
        for relative, tree in _production_modules()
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
