"""SN-U9: rows name tasks by content; only an execution host turns that into a path."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core.bundle import (
    bundle_path,
    is_skill_folder,
    materialised_skill_parts,
    resolve_task_path,
    resolve_task_references,
    skill_reference,
    skill_reference_digests,
    skill_reference_parts,
    task_reference,
    task_reference_digest,
    wrapper_reference,
)

DIGEST = "sha256:" + "b" * 64
JOB = "0b8c6a52-4d0e-4f0b-9a37-5d3f6a1e2c44"


def test_both_encodings_decode_to_the_same_digest() -> None:
    """New rows hold `cas:<digest>`; older rows hold the `bundle_path` directory."""
    assert task_reference(DIGEST) == "cas:" + DIGEST
    assert task_reference_digest(task_reference(DIGEST)) == DIGEST
    assert task_reference_digest(bundle_path(Path("/data/bundles"), DIGEST)) == DIGEST
    assert task_reference_digest(str(bundle_path(Path("/b"), DIGEST))) == DIGEST


@pytest.mark.parametrize(
    "value",
    [
        "/corpus/apex-agents/cw134",
        "/bundles/sha256-notahexdigest",
        f"cas:{DIGEST}:{JOB}",  # a job's output, not a task
        "cas:sha256:short",
        f"local:quality-{JOB}",
    ],
)
def test_anything_else_names_no_task_digest(value: str) -> None:
    """Anything else names no task digest."""
    assert task_reference_digest(value) is None


def test_a_reference_resolves_under_the_hosts_own_root(tmp_path: Path) -> None:
    """The same row resolves wherever the local lane keeps its bundles."""
    wrapper = f"quality-{JOB}"
    assert resolve_task_path(task_reference(DIGEST), tmp_path) == bundle_path(
        tmp_path, DIGEST
    )
    assert resolve_task_path(wrapper_reference(wrapper), tmp_path) == tmp_path / wrapper
    legacy = bundle_path(Path("/data/bundles"), DIGEST)
    assert resolve_task_path(str(legacy), tmp_path) == legacy


@pytest.mark.parametrize(
    "value", ["cas:sha256:short", "local:../escape", "local:quality-not-a-uuid"]
)
def test_a_malformed_reference_is_refused_not_resolved(
    value: str, tmp_path: Path
) -> None:
    """A malformed reference is refused not resolved."""
    with pytest.raises(ValueError):
        resolve_task_path(value, tmp_path)


def test_encoders_refuse_what_they_cannot_name() -> None:
    """Encoders refuse what they cannot name."""
    with pytest.raises(ValueError):
        task_reference("/data/bundles/" + DIGEST)
    with pytest.raises(ValueError):
        wrapper_reference("../../etc")


def test_resolving_a_config_rewrites_only_task_paths(tmp_path: Path) -> None:
    """Resolving a config rewrites only task paths."""
    config = {
        "n_attempts": 1,
        "agents": [{"name": "nop"}],
        "tasks": [{"path": task_reference(DIGEST)}, {"path": "/corpus/task"}],
    }

    resolved = resolve_task_references(config, tmp_path)

    assert resolved["tasks"] == [
        {"path": str(bundle_path(tmp_path, DIGEST))},
        {"path": "/corpus/task"},
    ]
    assert resolved["agents"] == config["agents"]
    assert config["tasks"][0] == {"path": task_reference(DIGEST)}


OTHER = "sha256:" + "c" * 64


def test_a_skill_reference_names_one_folder_of_an_overlay() -> None:
    """A skill overlay is one stored tree; each agent skill entry names one folder."""
    reference = skill_reference(DIGEST, "review-security")

    assert reference == f"cas:{DIGEST}/review-security"
    assert skill_reference_parts(reference) == (DIGEST, "review-security")


@pytest.mark.parametrize(
    "value",
    [
        "org/skill@v1",  # a Harbor source string, not ours
        "/skills/review-security",
        f"cas:{DIGEST}",  # a task, not a folder of an overlay
        f"cas:{DIGEST}/a/b",
        f"cas:{DIGEST}/..",
        "cas:sha256:short/review-security",
    ],
)
def test_anything_else_names_no_overlay_folder(value: str) -> None:
    """Only `cas:<digest>/<folder>` with one plain folder name is an overlay entry."""
    assert skill_reference_parts(value) is None


@pytest.mark.parametrize("folder", ["", "..", ".hidden", "a/b", "x" * 129])
def test_a_folder_name_that_could_leave_the_overlay_is_refused(folder: str) -> None:
    """The folder becomes a path under the stored tree, so it stays one plain name."""
    with pytest.raises(ValueError):
        skill_reference(DIGEST, folder)


def test_resolving_a_config_rewrites_overlay_skills_under_the_hosts_root(
    tmp_path: Path,
) -> None:
    """Each overlay entry becomes its folder under the materialised overlay; anything
    else in `skills` is Harbor's to resolve and stays as written."""
    config = {
        "agents": [
            {
                "name": "codex",
                "skills": [skill_reference(DIGEST, "review-security"), "org/skill@v1"],
            },
            {"name": "nop"},
        ],
        "tasks": [{"path": task_reference(OTHER)}],
    }

    resolved = resolve_task_references(config, tmp_path)

    assert resolved["agents"][0]["skills"] == [
        str(bundle_path(tmp_path, DIGEST) / "review-security"),
        "org/skill@v1",
    ]
    assert resolved["agents"][1] == {"name": "nop"}
    assert config["agents"][0]["skills"][0] == skill_reference(
        DIGEST, "review-security"
    )


def test_a_config_lists_each_overlay_digest_once() -> None:
    """The overlays a job needs on disk, in first-seen order."""
    config = {
        "agents": [
            {"skills": [skill_reference(DIGEST, "a"), skill_reference(DIGEST, "b")]},
            {"skills": [skill_reference(OTHER, "a"), "org/skill@v1"]},
            {"name": "nop"},
        ]
    }

    assert skill_reference_digests(config) == [DIGEST, OTHER]
    assert skill_reference_digests({"agents": [{"name": "nop"}]}) == []


def test_a_materialised_skill_path_names_its_overlay(tmp_path: Path) -> None:
    """Harbor records the host path, so the overlay is read back from the folder."""
    path = bundle_path(tmp_path, DIGEST) / "review-security"

    assert materialised_skill_parts(str(path)) == (DIGEST, "review-security")
    assert materialised_skill_parts("/skills/review-security") is None
    assert materialised_skill_parts(str(bundle_path(tmp_path, DIGEST))) is None


def test_every_lane_resolves_skill_overlays() -> None:
    """Skill overlays (2026-10-08): host lanes resolve them in resolve_task_references,
    the VM runner in `resolve_job_config`; a new runner must resolve them too."""
    from ge_core.lanes import LANES, WORKER_LOCAL_ENVIRONMENTS

    resolving_runners = {"ge_core.gcp_batch.runner"}
    for spec in LANES.values():
        assert (
            spec.environment.value in WORKER_LOCAL_ENVIRONMENTS
            or spec.runner_module in resolving_runners
        ), spec


def test_a_regrade_config_names_its_overlay_through_the_frozen_record() -> None:
    """A regrade drops `agents` but Harbor re-resolves the source trial's skill paths,
    so the overlay the job config records must still reach the grading host."""
    record = {
        "overlay_id": "x",
        "manifest_digest": OTHER,
        "folders": ["a"],
        "label": None,
    }

    assert skill_reference_digests({"skill_overlay": record}) == [OTHER]
    assert skill_reference_digests(
        {"agents": [{"skills": [skill_reference(OTHER, "a")]}], "skill_overlay": record}
    ) == [OTHER]
    assert skill_reference_digests({"skill_overlay": {"manifest_digest": "nope"}}) == []


def test_a_skill_folder_name_is_one_plain_name_with_nothing_after_it() -> None:
    """A trailing newline would become part of a Harbor skill path."""
    assert is_skill_folder("review-security")
    assert not is_skill_folder("review-security\n")
    assert not is_skill_folder("a..b")
    assert not is_skill_folder(".hidden")
