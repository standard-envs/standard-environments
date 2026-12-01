"""Tests for the public diff-aware OKF impact contract."""

from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath

import pytest
from typer.testing import CliRunner

from ge_okf import impact as impact_module
from ge_okf.cli import app
from ge_okf.impact import (
    ImpactConfigurationError,
    _decode_git_paths,
    _matches,
    check_impact,
)

runner = CliRunner()


def _write_concept(root: Path, extra: str = "") -> Path:
    concept = root / "okf" / "architectures" / "service.md"
    concept.parent.mkdir(parents=True, exist_ok=True)
    concept.write_text(
        "---\n"
        "type: architecture\n"
        "title: Service\n"
        "description: Governs the service.\n"
        f"{extra}"
        "---\n"
        "# Service\n",
        encoding="utf-8",
    )
    return concept


def _commit(root: Path, message: str) -> str:
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=OKF Test",
            "-c",
            "user.email=okf@example.invalid",
            "commit",
            "-m",
            message,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    return tmp_path


@pytest.mark.parametrize(
    "metadata,source",
    [
        ("resource: services/api/src/service.py\n", "services/api/src/service.py"),
        (
            "sources:\n  - resource: services/api/src/service.py\n",
            "services/api/src/service.py",
        ),
        ("covers:\n  - services/api/src/**/*.py\n", "services/api/src/nested/job.py"),
    ],
)
def test_governed_source_requires_covering_concept_change(
    repository: Path, metadata: str, source: str
) -> None:
    _write_concept(repository, metadata)
    source_path = repository / source
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    source_path.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current
    assert report.changed_paths == (source,)
    assert report.missing_updates[0].source_path == source
    assert report.missing_updates[0].concept_paths == ("okf/architectures/service.md",)


def test_covering_concept_change_satisfies_impact(repository: Path) -> None:
    concept = _write_concept(repository, "covers:\n  - services/api/src/**/*.py\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    source.write_text("after\n", encoding="utf-8")
    concept.write_text(concept.read_text() + "\nUpdated.\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert report.is_current
    assert report.missing_updates == ()


def test_deleted_governed_source_still_requires_concept_change(
    repository: Path,
) -> None:
    _write_concept(repository, "resource: services/api/src/service.py\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    source.unlink()

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current
    assert report.missing_updates[0].source_path == "services/api/src/service.py"


def test_deleted_source_may_leave_covers_with_its_note_edit(repository: Path) -> None:
    """Deleting a covered file and dropping its `covers:` entry passes together."""
    _write_concept(repository, "covers:\n  - services/api/tests/test_old.py\n")
    source = repository / "services/api/tests/test_old.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    source.unlink()
    _write_concept(repository)

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert report.is_current
    assert report.missing_updates == ()


def test_deleted_required_source_may_leave_covers_with_its_note_edit(
    repository: Path,
) -> None:
    """A required path that is deleted with its notes edited is not left unmapped."""
    policy = _policy(repository, ["services/**/*.py"])
    _write_concept(repository, "covers:\n  - services/api/tests/test_old.py\n")
    source = repository / "services/api/tests/test_old.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    source.unlink()
    _write_concept(repository)

    report = check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    )

    assert report.is_current
    assert report.required_unmapped_paths == ()


def test_deleting_a_required_source_while_retiring_its_note_passes(
    repository: Path,
) -> None:
    """Retiring the note is its edit, so a required source deleted beside it is not
    left unmapped."""
    policy = _policy(repository, ["services/**/*.py"])
    _write_concept(repository, "covers:\n  - services/api/tests/test_old.py\n")
    source = repository / "services/api/tests/test_old.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    source.unlink()
    _write_concept(
        repository, "status: deprecated\ncovers:\n  - services/api/tests/test_old.py\n"
    )

    report = check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    )

    assert report.is_current
    assert report.required_unmapped_paths == ()


def test_deleted_source_still_needs_every_covering_note_changed(
    repository: Path,
) -> None:
    """A second note still covering a deleted file must change with it too."""
    _write_concept(repository, "covers:\n  - services/api/tests/test_old.py\n")
    other = repository / "okf" / "architectures" / "other.md"
    other.write_text(
        "---\ntype: architecture\ntitle: Other\ndescription: Governs tests.\n"
        "covers:\n  - services/api/tests/**/*.py\n---\n# Other\n",
        encoding="utf-8",
    )
    source = repository / "services/api/tests/test_old.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    source.unlink()
    _write_concept(repository)

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current


def test_retargeted_dangling_symlink_keeps_its_coverage(repository: Path) -> None:
    """A symlink with a missing target still exists, so its covers cannot be dropped."""
    _write_concept(repository, "covers:\n  - services/api/link.py\n")
    link = repository / "services/api/link.py"
    link.parent.mkdir(parents=True)
    link.symlink_to("missing-a.py")
    base = _commit(repository, "baseline")

    link.unlink()
    link.symlink_to("missing-b.py")
    _write_concept(repository)

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current


def test_renamed_governed_source_preserves_deleted_path(repository: Path) -> None:
    _write_concept(repository, "resource: services/api/src/service.py\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")
    renamed = source.with_name("renamed.py")
    source.rename(renamed)
    _commit(repository, "rename")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert tuple(item.source_path for item in report.missing_updates) == (
        "services/api/src/service.py",
    )
    assert "services/api/src/renamed.py" in report.unmapped_paths


def test_untracked_governed_source_is_included(repository: Path) -> None:
    _write_concept(repository, "covers:\n  - services/api/src/**/*.py\n")
    base = _commit(repository, "baseline")
    source = repository / "services/api/src/new_service.py"
    source.parent.mkdir(parents=True)
    source.write_text("new\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current
    assert report.missing_updates[0].source_path == "services/api/src/new_service.py"


def test_non_utf8_git_path_is_decoded_without_crashing() -> None:
    paths = _decode_git_paths(b"ordinary.txt\0unmapped-\xff.txt\0")

    assert paths[0] == "ordinary.txt"
    assert paths[1].encode(errors="surrogateescape") == b"unmapped-\xff.txt"


def test_matcher_does_not_require_python_313_full_match(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Python312PurePosixPath:
        def __init__(self, value: str) -> None:
            self.parts = PurePosixPath(value).parts

    _write_concept(repository, "covers:\n  - services/api/src/**/*.py\n")
    base = _commit(repository, "baseline")
    source = repository / "services/api/src/nested/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("new\n", encoding="utf-8")
    monkeypatch.setattr(impact_module, "PurePosixPath", Python312PurePosixPath)

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current


def test_recursive_glob_matching_does_not_use_the_python_call_stack() -> None:
    path = "/".join(["nested"] * 1_500 + ["service.py"])

    assert _matches(path, "**/*.py")


def test_removing_coverage_does_not_disable_enforcement(repository: Path) -> None:
    concept = _write_concept(repository, "resource: services/api/src/service.py\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    _write_concept(repository)
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert concept.relative_to(repository).as_posix() in report.changed_concepts
    assert not report.is_current
    assert report.missing_updates[0].source_path == "services/api/src/service.py"


@pytest.mark.parametrize("status", ["deprecated", "superseded", "archived"])
@pytest.mark.parametrize(
    "metadata,source",
    [
        ("resource: services/api/src/service.py\n", "services/api/src/service.py"),
        (
            "sources:\n  - resource: services/api/src/service.py\n",
            "services/api/src/service.py",
        ),
        ("covers:\n  - services/api/src/**/*.py\n", "services/api/src/nested/job.py"),
    ],
)
def test_a_retired_tombstone_governs_no_source(
    repository: Path, status: str, metadata: str, source: str
) -> None:
    """A removed feature's tombstone lists code it once read; changing that code asks
    nothing of the tombstone."""
    _write_concept(repository, f"status: {status}\n{metadata}")
    source_path = repository / source
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    source_path.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert report.is_current
    assert report.missing_updates == ()


def test_retiring_a_note_with_its_source_edit_passes(repository: Path) -> None:
    """The diff that marks a note deprecated edits it, which meets the obligation its
    merge-base version set on a source changed in the same diff."""
    _write_concept(repository, "resource: services/api/src/service.py\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    _write_concept(
        repository, "status: deprecated\nresource: services/api/src/service.py\n"
    )
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert report.is_current
    assert report.missing_updates == ()


def test_retiring_one_of_two_covering_notes_counts_as_the_update(
    repository: Path,
) -> None:
    """Retiring note A is an edit of A, so it meets a source's update even while an
    unchanged live note B also covers it."""
    _write_concept(repository, "resource: services/api/src/service.py\n")
    other = repository / "okf/architectures/other.md"
    other.write_text(
        "---\ntype: architecture\ntitle: Other\ndescription: Also covers it.\n"
        "resource: services/api/src/service.py\n---\n# Other\n",
        encoding="utf-8",
    )
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    _write_concept(
        repository, "status: deprecated\nresource: services/api/src/service.py\n"
    )
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert report.is_current
    assert report.missing_updates == ()


def test_deleting_a_source_still_needs_its_live_note_when_another_retires(
    repository: Path,
) -> None:
    """A deleted source's live note must change even when the diff retires the other
    note covering it, so it cannot keep describing removed code."""
    _write_concept(repository, "resource: services/api/src/service.py\n")
    other = repository / "okf/architectures/other.md"
    other.write_text(
        "---\ntype: architecture\ntitle: Other\ndescription: Also covers it.\n"
        "resource: services/api/src/service.py\n---\n# Other\n",
        encoding="utf-8",
    )
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    _write_concept(
        repository, "status: deprecated\nresource: services/api/src/service.py\n"
    )
    source.unlink()

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current
    assert report.missing_updates[0].concept_paths == ("okf/architectures/other.md",)


def test_deleting_a_source_while_retiring_a_note_needs_every_live_note(
    repository: Path,
) -> None:
    """With three notes on a deleted source, retiring one and editing another still
    leaves the third owed, as dropping coverage of a deleted file always does."""
    _write_concept(repository, "resource: services/api/src/service.py\n")
    for name in ("edited", "untouched"):
        (repository / f"okf/architectures/{name}.md").write_text(
            f"---\ntype: architecture\ntitle: {name}\ndescription: Covers it.\n"
            f"resource: services/api/src/service.py\n---\n# {name}\n",
            encoding="utf-8",
        )
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    _write_concept(
        repository, "status: deprecated\nresource: services/api/src/service.py\n"
    )
    edited = repository / "okf/architectures/edited.md"
    edited.write_text(edited.read_text() + "\nUpdated.\n", encoding="utf-8")
    source.unlink()

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current
    assert report.missing_updates[0].concept_paths == (
        "okf/architectures/untouched.md",
    )


def test_a_required_source_left_only_to_a_retired_note_is_unmapped(
    repository: Path,
) -> None:
    """Retiring a live required source's only note leaves it unmapped, since a
    tombstone governs nothing."""
    policy = _policy(repository, ["services/**/*.py"])
    _write_concept(repository, "resource: services/api/src/service.py\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    _write_concept(
        repository, "status: deprecated\nresource: services/api/src/service.py\n"
    )
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    )

    assert not report.is_current
    assert report.required_unmapped_paths == ("services/api/src/service.py",)


def test_a_retired_note_still_rejects_an_invalid_pattern(repository: Path) -> None:
    """Retiring a note stops it governing, not the checks on what it declares."""
    _write_concept(repository, "status: deprecated\ncovers:\n  - ../outside/**\n")
    base = _commit(repository, "baseline")

    with pytest.raises(ImpactConfigurationError):
        check_impact(repository / "okf", base=base, workspace_root=repository)


def test_removing_one_of_multiple_covering_concepts_fails_closed(
    repository: Path,
) -> None:
    first = _write_concept(repository, "resource: services/api/src/service.py\n")
    second = repository / "okf" / "architectures" / "second.md"
    second.write_text(
        "---\ntype: architecture\ntitle: Second\n"
        "description: Also governs the service.\n"
        "resource: services/api/src/service.py\n---\n# Second\n",
        encoding="utf-8",
    )
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    _write_concept(repository)
    second.write_text(second.read_text() + "\nUpdated.\n", encoding="utf-8")
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert first.relative_to(repository).as_posix() in report.changed_concepts
    assert not report.is_current
    assert report.missing_updates[0].concept_paths == ("okf/architectures/service.md",)


def test_moving_covering_concept_preserves_acknowledged_coverage(
    repository: Path,
) -> None:
    concept = _write_concept(repository, "resource: services/api/src/service.py\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    moved = repository / "okf" / "schemas" / "service.md"
    moved.parent.mkdir(parents=True)
    concept.rename(moved)
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert report.is_current
    assert report.missing_updates == ()
    assert concept.relative_to(repository).as_posix() in report.changed_concepts
    assert moved.relative_to(repository).as_posix() in report.changed_concepts


def test_governed_concept_change_requires_governing_concept_update(
    repository: Path,
) -> None:
    governing = _write_concept(repository, "resource: okf/schemas/governed.md\n")
    governed = repository / "okf" / "schemas" / "governed.md"
    governed.parent.mkdir(parents=True)
    governed.write_text(
        "---\ntype: schema\ntitle: Governed\ndescription: Nested concept.\n---\n",
        encoding="utf-8",
    )
    base = _commit(repository, "baseline")
    governed.write_text(governed.read_text() + "\nUpdated.\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current
    assert report.missing_updates[0].source_path == "okf/schemas/governed.md"
    assert report.missing_updates[0].concept_paths == (
        governing.relative_to(repository).as_posix(),
    )


def test_workspace_root_can_be_the_okf_root(repository: Path) -> None:
    concept = _write_concept(repository, "resource: services/api/src/service.py\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")
    source.write_text("after\n", encoding="utf-8")
    concept.write_text(concept.read_text() + "\nUpdated.\n", encoding="utf-8")

    report = check_impact(repository, base=base, workspace_root=repository)

    assert report.is_current


def test_workspace_root_okf_still_checks_source_only_changes(repository: Path) -> None:
    _write_concept(repository, "resource: services/api/src/service.py\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository, base=base, workspace_root=repository)

    assert not report.is_current
    assert report.missing_updates[0].source_path == "services/api/src/service.py"


def test_exact_coverage_ignores_reference_fragment(repository: Path) -> None:
    _write_concept(repository, "resource: services/api/src/service.py#handler\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current


def test_exact_coverage_accepts_path_with_whitespace(repository: Path) -> None:
    _write_concept(repository, 'resource: "docs/design notes.md"\n')
    source = repository / "docs/design notes.md"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current
    assert report.missing_updates[0].source_path == "docs/design notes.md"


def test_exact_coverage_normalizes_current_directory_prefix(repository: Path) -> None:
    _write_concept(repository, "resource: ./services/api.py\n")
    source = repository / "services/api.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current
    assert report.missing_updates[0].source_path == "services/api.py"


def test_exact_coverage_accepts_explicit_local_colon_path(repository: Path) -> None:
    _write_concept(repository, "resource: ./docs/plan:final.md\n")
    source = repository / "docs/plan:final.md"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current
    assert report.missing_updates[0].source_path == "docs/plan:final.md"


@pytest.mark.parametrize("filename", ["plan*.md", "plan?.md", "plan[final].md"])
def test_exact_coverage_treats_glob_characters_literally(
    repository: Path, filename: str
) -> None:
    relative_path = f"docs/{filename}"
    _write_concept(repository, f'resource: "{relative_path}"\n')
    source = repository / relative_path
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")
    source.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert not report.is_current
    assert report.missing_updates[0].source_path == relative_path


def test_scalar_covers_extension_fails_closed_in_impact(repository: Path) -> None:
    _write_concept(repository, "covers: services/api/src/service.py\n")
    base = _commit(repository, "baseline")

    with pytest.raises(ImpactConfigurationError, match="covers.*list"):
        check_impact(repository / "okf", base=base, workspace_root=repository)


@pytest.mark.parametrize(
    "metadata",
    [
        'covers:\n  - "http://["\n',
        'resource: "http://["\n',
        'sources:\n  - resource: "http://["\n',
    ],
)
def test_malformed_reference_fails_as_impact_configuration(
    repository: Path, metadata: str
) -> None:
    _write_concept(repository, metadata)
    base = _commit(repository, "baseline")

    with pytest.raises(ImpactConfigurationError, match="invalid.*coverage"):
        check_impact(repository / "okf", base=base, workspace_root=repository)


def test_branch_diff_uses_merge_base_not_current_base_tip(repository: Path) -> None:
    _write_concept(repository, "covers:\n  - services/api/src/**/*.py\n")
    base_only = repository / "services/api/src/base_only.py"
    feature_only = repository / "services/api/src/feature_only.py"
    base_only.parent.mkdir(parents=True)
    base_only.write_text("initial\n", encoding="utf-8")
    feature_only.write_text("initial\n", encoding="utf-8")
    initial = _commit(repository, "initial")
    subprocess.run(["git", "branch", "feature", initial], cwd=repository, check=True)

    base_only.write_text("base branch\n", encoding="utf-8")
    _commit(repository, "base change")
    subprocess.run(["git", "checkout", "-q", "feature"], cwd=repository, check=True)
    feature_only.write_text("feature branch\n", encoding="utf-8")

    report = check_impact(repository / "okf", base="main", workspace_root=repository)

    assert report.changed_paths == ("services/api/src/feature_only.py",)


def test_unmapped_change_is_outside_deterministic_proof(repository: Path) -> None:
    _write_concept(repository, "resource: services/api/src/service.py\n")
    governed = repository / "services/api/src/service.py"
    governed.parent.mkdir(parents=True)
    governed.write_text("stable\n", encoding="utf-8")
    other = repository / "web/src/unmapped.ts"
    other.parent.mkdir(parents=True)
    other.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")

    other.write_text("after\n", encoding="utf-8")

    report = check_impact(repository / "okf", base=base, workspace_root=repository)

    assert report.is_current
    assert report.unmapped_paths == ("web/src/unmapped.ts",)


@pytest.mark.parametrize("pattern", ["/etc/passwd", "../outside.py", ""])
def test_invalid_coverage_pattern_fails_closed(repository: Path, pattern: str) -> None:
    _write_concept(repository, f"covers:\n  - {pattern!r}\n")
    _commit(repository, "baseline")

    with pytest.raises(ImpactConfigurationError):
        check_impact(repository / "okf", base="HEAD", workspace_root=repository)


def test_missing_okf_root_fails_closed(repository: Path) -> None:
    (repository / "README.md").write_text("repository\n", encoding="utf-8")
    _commit(repository, "baseline")

    with pytest.raises(ImpactConfigurationError, match="not a directory"):
        check_impact(repository / "okf", base="HEAD", workspace_root=repository)


def test_impact_cli_exits_nonzero_with_actionable_paths(repository: Path) -> None:
    _write_concept(repository, "resource: services/api/src/service.py\n")
    source = repository / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(repository, "baseline")
    source.write_text("after\n", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "impact",
            str(repository / "okf"),
            "--workspace-root",
            str(repository),
            "--base",
            base,
        ],
    )

    assert result.exit_code == 1
    assert "services/api/src/service.py" in result.stdout
    assert "okf/architectures/service.md" in result.stdout


def _policy(
    root: Path, required: list[str], exclusions: list[dict[str, str]] | None = None
) -> Path:
    import json

    path = root / "okf-policy.json"
    path.write_text(
        json.dumps({"version": 1, "required": required, "exclusions": exclusions or []})
    )
    return path


def test_policy_requires_mapping_only_inside_critical_paths(repository: Path) -> None:
    _write_concept(repository)
    policy = _policy(repository, ["services/**/*.py"])
    base = _commit(repository, "baseline")
    critical = repository / "services/new.py"
    critical.parent.mkdir()
    critical.write_text("new")
    (repository / "other.py").write_text("other")
    report = check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    )
    assert not report.is_current
    assert report.required_unmapped_paths == ("services/new.py",)
    assert "other.py" in report.unmapped_paths
    assert check_impact(
        repository / "okf", base=base, workspace_root=repository
    ).is_current


def test_policy_exclusion_does_not_bypass_existing_coverage(repository: Path) -> None:
    _write_concept(repository, "covers:\n  - services/mapped.py\n")
    policy = _policy(
        repository,
        ["services/**/*.py"],
        [
            {
                "pattern": "services/*.py",
                "reason": "Synthetic exclusion for this contract test",
            }
        ],
    )
    source = repository / "services/mapped.py"
    source.parent.mkdir()
    source.write_text("before")
    base = _commit(repository, "baseline")
    source.write_text("after")
    (source.parent / "excluded.py").write_text("new")
    report = check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    )
    assert report.excluded_paths == ("services/excluded.py",)
    assert report.required_unmapped_paths == ()
    assert report.missing_updates[0].source_path == "services/mapped.py"
    assert not report.is_current


@pytest.mark.parametrize(
    "pattern",
    ["../escape/**", "/absolute/**", "https://example.com/**", "**\\bad", "."],
)
def test_policy_rejects_unsafe_patterns(repository: Path, pattern: str) -> None:
    _write_concept(repository)
    policy = _policy(repository, [pattern])
    base = _commit(repository, "baseline")
    with pytest.raises(ImpactConfigurationError):
        check_impact(
            repository / "okf", base=base, workspace_root=repository, policy=policy
        )


def test_policy_requires_exclusion_reason(repository: Path) -> None:
    _write_concept(repository)
    policy = _policy(
        repository,
        ["services/**"],
        [{"pattern": "services/generated.py", "reason": ""}],
    )
    base = _commit(repository, "baseline")
    with pytest.raises(ImpactConfigurationError, match="reason"):
        check_impact(
            repository / "okf", base=base, workspace_root=repository, policy=policy
        )


def test_removing_policy_scope_does_not_unprotect_base_paths(repository: Path) -> None:
    _write_concept(repository)
    policy = _policy(repository, ["services/**/*.py"])
    base = _commit(repository, "baseline")
    _policy(repository, ["other/**"])
    (repository / "services").mkdir()
    (repository / "services/new.py").write_text("new")
    report = check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    )
    assert report.required_unmapped_paths == ("services/new.py",)


def test_policy_cli_reports_actionable_unmapped_path(repository: Path) -> None:
    _write_concept(repository)
    policy = _policy(repository, ["services/**/*.py"])
    base = _commit(repository, "baseline")
    (repository / "services").mkdir()
    (repository / "services/new.py").write_text("new")
    result = runner.invoke(
        app,
        [
            "impact",
            str(repository / "okf"),
            "--base",
            base,
            "--workspace-root",
            str(repository),
            "--policy",
            str(policy),
        ],
    )
    assert result.exit_code == 1
    assert "services/new.py" in result.stdout


@pytest.mark.parametrize("operation", ["rename", "delete"])
def test_policy_keeps_governed_rename_and_delete_obligations(
    repository: Path, operation: str
) -> None:
    concept = _write_concept(repository, "covers:\n  - services/old.py\n")
    policy = _policy(repository, ["services/**/*.py"])
    source = repository / "services/old.py"
    source.parent.mkdir()
    source.write_text("before")
    base = _commit(repository, "baseline")
    if operation == "rename":
        source.rename(source.with_name("new.py"))
    else:
        source.unlink()
    report = check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    )
    assert report.missing_updates[0].source_path == "services/old.py"
    assert report.required_unmapped_paths == (
        ("services/new.py",) if operation == "rename" else ()
    )
    concept.write_text(concept.read_text() + "\nRetired old implementation.\n")
    if operation == "rename":
        concept.write_text(
            concept.read_text().replace(
                "  - services/old.py", "  - services/old.py\n  - services/new.py"
            )
        )
    assert check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    ).is_current


def test_missing_policy_fails_closed(repository: Path) -> None:
    _write_concept(repository)
    base = _commit(repository, "baseline")
    with pytest.raises(ImpactConfigurationError, match="cannot load"):
        check_impact(
            repository / "okf",
            base=base,
            workspace_root=repository,
            policy="absent.json",
        )


@pytest.mark.parametrize("original_exclusions", [[], ["services/generated.py"]])
def test_new_or_broader_exclusion_cannot_waive_base_requirement(
    repository: Path, original_exclusions: list[str]
) -> None:
    _write_concept(repository)
    policy = _policy(
        repository,
        ["services/**"],
        [
            {"pattern": pattern, "reason": "Generated"}
            for pattern in original_exclusions
        ],
    )
    base = _commit(repository, "baseline")
    _policy(
        repository, ["services/**"], [{"pattern": "services/**", "reason": "Broader"}]
    )
    (repository / "services").mkdir()
    (repository / "services/new.py").write_text("new")
    report = check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    )
    assert report.required_unmapped_paths == ("services/new.py",)
    assert report.excluded_paths == ()
    assert not report.is_current


def test_narrowing_exclusion_enforces_current_requirement(repository: Path) -> None:
    _write_concept(repository)
    policy = _policy(
        repository,
        ["services/**"],
        [{"pattern": "services/**", "reason": "Old exemption"}],
    )
    base = _commit(repository, "baseline")
    _policy(repository, ["services/**"])
    (repository / "services").mkdir()
    (repository / "services/new.py").write_text("new")
    report = check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    )
    assert report.required_unmapped_paths == ("services/new.py",)
    assert report.excluded_paths == ()


def test_new_scope_can_exempt_paths_not_required_by_base(repository: Path) -> None:
    _write_concept(repository)
    policy = _policy(repository, ["other/**"])
    base = _commit(repository, "baseline")
    _policy(
        repository,
        ["other/**", "services/**"],
        [{"pattern": "services/generated.py", "reason": "Generated"}],
    )
    (repository / "services").mkdir()
    (repository / "services/generated.py").write_text("generated")
    report = check_impact(
        repository / "okf", base=base, workspace_root=repository, policy=policy
    )
    assert report.excluded_paths == ("services/generated.py",)
    assert report.is_current
