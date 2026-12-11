"""Pure review schema, inheritance, result-role and immutable snapshot contracts."""

import json
from copy import deepcopy

import pytest
import tomlkit
from pydantic import ValidationError

from ge_cli_core.human_review import (
    EffectiveHumanReview,
    ReviewDescriptor,
    ReviewSettings,
    resolve_human_review,
    resolve_machine_result_role,
    validate_human_review_metadata,
)
from ge_cli_core.repo_manifest import ManifestInvalid, parse_manifest

DESCRIPTOR = {
    "version": 1,
    "method": "n_way_preference",
    "group_by": "task_version",
    "candidates": "selected_trials",
    "min_candidates": 2,
    "reveal": "after_selection",
    "artifact_root": "/logs/artifacts/generic/output",
    "original": "original.html",
    "revised": "revised.html",
    "changes": "changes.json",
    "provenance": "provenance.json",
    "completion": "workflow.json",
    "completion_field": "completion_reason",
    "completion_values": ["source_gate_met", "round_cap"],
}


def settings(**changes: object) -> ReviewSettings:
    """Create repository settings without sharing mutable input state."""
    return ReviewSettings.model_validate(
        {
            "version": 1,
            "renderer": "html_revision",
            "defaults": deepcopy(DESCRIPTOR),
            **changes,
        }
    )


def task(**changes: object) -> dict[str, object]:
    """Place supplied recognized declarations alongside unrelated task metadata."""
    return {"metadata": {"framework": "generic", **changes}}


def test_absent_review_keeps_machine_task_score_semantics() -> None:
    """An unrelated task does not acquire review or inferred integrity semantics."""
    config = task(ge={"image_policy": "on_demand"}, reward_meaning="integrity")
    assert resolve_human_review(config) is None
    assert resolve_machine_result_role(config) == "task_score"
    assert (
        resolve_human_review(task(ge={"machine_result_role": "execution_integrity"}))
        is None
    )
    assert (
        resolve_machine_result_role(
            task(ge={"machine_result_role": "execution_integrity"})
        )
        == "execution_integrity"
    )


def test_inheritance_and_complete_task_override_preserve_independent_roles() -> None:
    """Task descriptors replace every default while machine roles resolve separately."""
    repo = settings(machine_result_role="execution_integrity")
    inherited = resolve_human_review(task(), repo)
    assert inherited is not None
    assert inherited.origin == "repository"
    assert inherited.descriptor == repo.defaults
    assert inherited.machine_result_role == "execution_integrity"
    assert inherited.machine_result_role_origin == "repository"
    explicit = {
        **DESCRIPTOR,
        "artifact_root": "/other/final",
        "revised": "nested/result.html",
    }
    config = task(human_review=explicit, ge={"machine_result_role": "task_score"})
    before = deepcopy(config)
    effective = resolve_human_review(config, repo)
    assert effective is not None
    assert effective.origin == "task"
    assert effective.descriptor.artifact_root == "/other/final"
    assert effective.descriptor.revised == "nested/result.html"
    assert effective.machine_result_role == "task_score"
    assert effective.machine_result_role_origin == "task"
    assert config == before
    with pytest.raises(ValueError, match="original"):
        resolve_human_review(task(human_review={"version": 1}), repo)


def test_task_only_descriptor_uses_supported_renderer_and_existing_role() -> None:
    """Direct-upload descriptors enable the built-in renderer without a repository."""
    effective = resolve_human_review(task(human_review=DESCRIPTOR))
    assert effective is not None
    assert effective.renderer == "html_revision"
    assert effective.origin == "task"
    assert effective.machine_result_role == "task_score"
    assert effective.machine_result_role_origin == "default"


def test_explicit_enablement_uses_repository_defaults_without_mutating_task() -> None:
    """An explicit enablement inherits the captured repository descriptor and role."""
    config = task(ge={"human_review_enabled": True})
    before = deepcopy(config)
    repo = settings(machine_result_role="execution_integrity")
    effective = resolve_human_review(config, repo)
    assert effective is not None and effective.origin == "repository"
    assert effective.descriptor == repo.defaults
    assert effective.machine_result_role == "execution_integrity"
    assert config == before


def test_opt_out_is_explicit_and_conflicting_task_descriptor_is_invalid() -> None:
    """Opt-out disables inheritance while retaining explicit machine result meaning."""
    repo = settings(machine_result_role="execution_integrity")
    config = task(ge={"human_review_enabled": False})
    assert resolve_human_review(config, repo) is None
    assert resolve_machine_result_role(config, repo) == "execution_integrity"
    with pytest.raises(ValueError, match="conflicts"):
        resolve_human_review(
            task(human_review=DESCRIPTOR, ge={"human_review_enabled": False}), repo
        )
    with pytest.raises(ValueError, match="requires"):
        resolve_human_review(task(ge={"human_review_enabled": True}))


@pytest.mark.parametrize(
    "config",
    [
        {"metadata": None},
        task(ge=None),
        task(ge={"human_review_enabled": 0}),
        task(ge={"human_review_enabled": "false"}),
        task(ge={"human_review_enabled": None}),
        task(ge={"human_review_enabled": True}),
        task(ge={"machine_result_role": "quality"}),
        task(ge={"machine_result_role": None}),
        task(human_review=None),
        task(human_review={**DESCRIPTOR, "unknown": "ignored?"}),
    ],
)
def test_recognized_metadata_is_validated_without_repository_settings(
    config: dict,
) -> None:
    """Recognized metadata is validated even without repository defaults."""
    with pytest.raises(ValueError):
        resolve_human_review(config)
    with pytest.raises(ValueError):
        resolve_machine_result_role(config)


def test_static_authoring_defers_only_missing_repository_defaults() -> None:
    """Static validation preserves inherited semantics without inventing defaults."""
    config = task(ge={"human_review_enabled": True})
    before = deepcopy(config)
    with pytest.raises(ValueError, match="requires a human review descriptor"):
        validate_human_review_metadata(config)
    validate_human_review_metadata(config, allow_unresolved_review_defaults=True)
    assert config == before
    repo = settings(machine_result_role="execution_integrity")
    effective = resolve_human_review(config, repo)
    assert effective is not None
    assert effective.descriptor == repo.defaults
    assert effective.origin == "repository"
    assert effective.machine_result_role == "execution_integrity"


@pytest.mark.parametrize(
    "config",
    [
        task(ge={"human_review_enabled": "true"}),
        task(ge={"machine_result_role": "unknown"}),
        task(human_review={"version": 1}),
        task(human_review=DESCRIPTOR, ge={"human_review_enabled": False}),
    ],
)
def test_static_authoring_still_rejects_self_contained_invalid_metadata(
    config: dict,
) -> None:
    """Missing repository context cannot excuse malformed declarations or conflicts."""
    with pytest.raises(ValueError):
        validate_human_review_metadata(config, allow_unresolved_review_defaults=True)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("version", 2),
        ("version", True),
        ("version", 1.0),
        ("method", "pairwise"),
        ("group_by", "task_name"),
        ("candidates", "best_reward"),
        ("min_candidates", 3),
        ("min_candidates", 2.0),
        ("reveal", "always"),
        ("artifact_root", "/"),
        ("artifact_root", "logs/output"),
        ("artifact_root", "/logs//output"),
        ("artifact_root", "/logs/../output"),
        ("artifact_root", "/logs/output/"),
        ("original", "../original.html"),
        ("original", "/original.html"),
        ("original", "a/./original.html"),
        ("original", "a//original.html"),
        ("original", "a\\original.html"),
        ("original", "https://host/file"),
        ("original", "${HOME}/file"),
        ("original", "~/file"),
        ("original", "a%2fb"),
        ("original", "a\x00b"),
        ("original", "a\nb"),
        ("original", "x" * 1025),
        ("original", 3),
        ("completion_field", "$.reason"),
        ("completion_field", "status.reason"),
        ("completion_field", ""),
        ("completion_field", "x" * 129),
        ("completion_values", []),
        ("completion_values", ["done", "done"]),
        ("completion_values", [" "]),
        ("completion_values", ["a\nb"]),
        ("completion_values", ["x" * 129]),
        ("completion_values", [1]),
        ("completion_values", [["done"]]),
        ("completion_values", [str(i) for i in range(17)]),
    ],
)
def test_descriptor_rejects_unsupported_unsafe_or_unbounded_fields(
    field: str, value: object
) -> None:
    """Unsafe paths and unsupported v1 semantics fail before any artifact read."""
    with pytest.raises(ValidationError):
        ReviewDescriptor.model_validate({**DESCRIPTOR, field: value})


@pytest.mark.parametrize("revised", ["original.html", "original.html/nested"])
def test_descriptor_rejects_artifact_aliases_and_file_directory_collisions(
    revised: str,
) -> None:
    """Artifact roles cannot alias or conflict as a file and directory."""
    with pytest.raises(ValidationError, match="distinct"):
        ReviewDescriptor.model_validate({**DESCRIPTOR, "revised": revised})


def test_immutable_json_snapshots_preserve_order_independent_identity() -> None:
    """Normalized JSON binds contract semantics and origins in an immutable digest."""
    original = deepcopy(DESCRIPTOR)
    effective = resolve_human_review(task(human_review=original))
    reordered = resolve_human_review(
        task(human_review=dict(reversed(list(DESCRIPTOR.items()))))
    )
    assert effective is not None and reordered is not None
    assert effective.digest() == reordered.digest()
    assert effective.digest().startswith("sha256:") and len(effective.digest()) == 71
    snapshot = json.loads(effective.canonical_json())
    assert snapshot == effective.normalized_json()
    assert EffectiveHumanReview.model_validate(snapshot) == effective
    original["completion_values"].append("later")
    snapshot["descriptor"]["completion_values"].append("later")
    assert effective.descriptor.completion_values == ("source_gate_met", "round_cap")
    with pytest.raises(ValidationError, match="frozen"):
        effective.descriptor.original = "other.html"
    changed = resolve_human_review(
        task(human_review={**DESCRIPTOR, "completion_values": ["done"]})
    )
    assert changed is not None and changed.digest() != effective.digest()


def test_group_by_defaults_to_task_and_never_separates_two_launches() -> None:
    """Both spellings compare under one digest; any rendering field still splits."""
    legacy = resolve_human_review(task(human_review=deepcopy(DESCRIPTOR)))
    omitted = {key: value for key, value in DESCRIPTOR.items() if key != "group_by"}
    current = resolve_human_review(task(human_review=omitted))
    changed = resolve_human_review(
        task(human_review={**omitted, "completion_values": ["done"]})
    )
    assert legacy is not None and current is not None and changed is not None
    assert current.descriptor.group_by == "task"
    assert legacy.descriptor.group_by == "task_version"
    # The stored digest still binds the spelling a launch captured.
    assert legacy.digest() != current.digest()
    assert legacy.comparison_digest() == current.comparison_digest()
    assert changed.comparison_digest() != current.comparison_digest()


def test_where_a_version_declared_its_review_never_separates_two_launches() -> None:
    """The same review declared in the task or taken from the repository, with the
    role set either way, compares under one digest; the role itself still splits."""
    repository = resolve_human_review(task(), settings())
    declared = resolve_human_review(
        task(
            human_review=deepcopy(DESCRIPTOR), ge={"machine_result_role": "task_score"}
        ),
        settings(),
    )
    integrity = resolve_human_review(
        task(ge={"machine_result_role": "execution_integrity"}), settings()
    )
    assert repository is not None and declared is not None and integrity is not None
    assert (repository.origin, repository.machine_result_role_origin) != (
        declared.origin,
        declared.machine_result_role_origin,
    )
    assert repository.comparison_digest() == declared.comparison_digest()
    assert integrity.comparison_digest() != repository.comparison_digest()


@pytest.mark.parametrize(
    "changes",
    [
        {"version": 2},
        {"version": True},
        {"renderer": "javascript"},
        {"command": ["exec"]},
        {"machine_result_role": "quality"},
    ],
)
def test_recognized_manifest_review_is_closed(changes: dict) -> None:
    """Unknown wrapper fields and unsupported capabilities are named manifest errors."""
    document = {
        "schema": 1,
        "generate": {"command": ["never-run"], "output": "tasks"},
        "pipeline": {"digest_command": ["never-run"]},
        "later": {"ignored": True},
        "review": {
            "version": 1,
            "renderer": "html_revision",
            "defaults": deepcopy(DESCRIPTOR),
            **changes,
        },
    }
    with pytest.raises(ManifestInvalid, match="review"):
        parse_manifest(tomlkit.dumps(document).encode())


def test_manifest_parses_generic_review_defaults_without_execution() -> None:
    """Retain the recognized wrapper and preserve unrelated root compatibility."""
    document = {
        "schema": 1,
        "generate": {"command": ["never-run"], "output": "tasks"},
        "pipeline": {"digest_command": ["never-run"]},
        "later": {"ignored": True},
        "review": settings().normalized_json(),
    }
    manifest = parse_manifest(tomlkit.dumps(document).encode())
    assert manifest.review == settings()
    assert manifest.review.machine_result_role == "task_score"
