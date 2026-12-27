"""gcpbatch runs a task Harbor cannot regrade as one phase, graded in place.

The bundle is worldauditbench-threejs's task.toml with the `[[steps]]` tables of the
code-review team tasks (`packages/plugins/code-review/evals/team-tasks/ge-d02`) added.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.db.tables import JobSubmission
from ge_api.schemas import SandboxSelection
from ge_api.services.jobs import (
    JobSubmissionRefused,
    sandbox_columns,
    stored_sandbox_kwargs,
)
from ge_api.services.sandbox import (
    SandboxPreflightPending,
    resolve_run_group_sandboxes,
    resolve_sandbox,
)
from ge_core.config import Settings
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.ports.storage import ObjectStorage

TASK_TOML = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/worldauditbench_threejs/task.toml"
)
STEPS = """
[[steps]]
name = "security"
[steps.agent]
timeout_sec = 3600.0

[[steps]]
name = "validator"
[steps.agent]
timeout_sec = 3600.0
"""
SELECTION = SandboxSelection(provider="gcpbatch", project_id="p", region="r")


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    task_toml: str,
    files: dict[str, str] | None = None,
) -> None:
    """Serve a bundle holding *task_toml* (and *files*) as every stored bundle,
    images all mapped."""
    root = tmp_path / "bundle"
    root.mkdir()
    (root / "task.toml").write_text(task_toml)
    for name, text in (files or {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)

    @asynccontextmanager
    async def materialised(_storage, _digest):
        """The fixture bundle."""
        yield root

    async def mapped(_session, references):
        """Every image has a registry row."""
        return {
            ref: f"registry.example/{ref}@sha256:{'a' * 64}" for ref in references
        }, []

    async def live(mapping, _liveness):
        """Every mapped image is live."""
        return mapping, []

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapped)
    monkeypatch.setattr("ge_api.services.sandbox._demote_stale", live)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )


def _settings() -> Settings:
    """A configured estate."""
    settings = Settings()
    settings.gcpbatch.machine_type = "n2-standard-4"
    return settings


async def _single(
    task_toml: str, monkeypatch, tmp_path, files: dict[str, str] | None = None
) -> dict[str, object]:
    """The kwargs one task's gcpbatch admission records."""
    _serve(monkeypatch, tmp_path, task_toml, files)
    task = SimpleNamespace(task_id=None, archive_digest="sha256:a", org="wab")
    environment, kwargs = await resolve_sandbox(
        SELECTION,
        settings=_settings(),
        storage=AsyncMock(spec=ObjectStorage),
        task=task,
        session=AsyncMock(),
    )
    assert environment == "gcpbatch"
    return kwargs


async def test_a_multi_step_task_is_admitted_to_grade_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Harbor cannot regrade `[[steps]]`, so the run grades in place, not refused."""
    kwargs = await _single(TASK_TOML.read_text() + STEPS, monkeypatch, tmp_path)
    assert kwargs[GRADED_IN_PLACE] is True


async def test_a_shared_verifier_task_is_admitted_to_grade_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A shared verifier grades inside the agent's container, so it grades in place."""
    # Harbor refuses a shared verifier beside its own `[verifier.environment]`.
    text = TASK_TOML.read_text()
    start = text.index("[verifier.environment]")
    toml = (text[:start] + text[text.index("[environment]", start) :]).replace(
        'environment_mode = "separate"', 'environment_mode = "shared"'
    )
    kwargs = await _single(toml, monkeypatch, tmp_path)
    assert kwargs[GRADED_IN_PLACE] is True


#: The root verifier environment asks for a GPU, so every step's separate verifier does.
GPU_VERIFIER = TASK_TOML.read_text().replace(
    "storage_mb = 4096\ngpus = 0", "storage_mb = 4096\ngpus = 1"
)


@pytest.mark.parametrize(
    ("steps", "files"),
    [
        (
            STEPS.replace(
                "[steps.agent]\ntimeout_sec = 3600.0\n\n[[steps]]",
                "[steps.agent]\ntimeout_sec = 3600.0\n[steps.verifier.environment]\n"
                'docker_image = "step-grader:1"\n\n[[steps]]',
                1,
            ),
            None,
        ),
        (STEPS, {"steps/security/tests/Dockerfile": "FROM step-grader:1\n"}),
    ],
    ids=["step-environment", "step-dockerfile"],
)
async def test_a_step_verifier_image_is_staged_for_the_one_phase(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    steps: str,
    files: dict[str, str] | None,
) -> None:
    """Review (Codex, PR 840): a step's own verifier image, named in its environment
    or built from its `tests/Dockerfile`, is mapped like the root roles' images."""
    kwargs = await _single(TASK_TOML.read_text() + steps, monkeypatch, tmp_path, files)
    assert kwargs[GRADED_IN_PLACE] is True
    assert isinstance(kwargs["images"], dict)
    assert kwargs["images"]["step-grader:1"].startswith(
        "registry.example/step-grader:1@"
    )


async def test_a_launch_stages_a_step_verifier_image(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A benchmark launch maps a step's own verifier image like a single run does."""
    _serve(
        monkeypatch,
        tmp_path,
        TASK_TOML.read_text() + STEPS,
        {"steps/security/tests/Dockerfile": "FROM step-grader:1\n"},
    )
    steps = SimpleNamespace(
        task_id=None,
        org="team",
        archive_digest="sha256:steps",
        runtime_verifier_environment_mode="separate",
        runtime_has_explicit_steps=True,
        runtime_image_references=[],
    )
    [resolved] = await resolve_run_group_sandboxes(
        SELECTION,
        settings=_settings(),
        tasks=[steps],
        session=AsyncMock(),
        storage=object(),  # type: ignore[arg-type]
    )
    kwargs = (
        resolved.environment_kwargs
        if isinstance(resolved, SandboxPreflightPending)
        else resolved[1]  # type: ignore[index]
    )
    assert kwargs[GRADED_IN_PLACE] is True
    assert "step-grader:1" in kwargs["images"]


async def test_a_step_verifier_needing_gpus_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One phase places only the agent's GPUs, so a GPU verifier stays refused."""
    assert TASK_TOML.read_text() != GPU_VERIFIER
    with pytest.raises(JobSubmissionRefused, match="needs GPUs"):
        await _single(GPU_VERIFIER + STEPS, monkeypatch, tmp_path)


async def test_a_launch_refuses_a_step_verifier_needing_gpus(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A benchmark launch applies the same refusal to an indexed multi-step task."""
    _serve(monkeypatch, tmp_path, GPU_VERIFIER + STEPS)
    steps = SimpleNamespace(
        task_id=None,
        org="team",
        archive_digest="sha256:steps",
        runtime_verifier_environment_mode="separate",
        runtime_has_explicit_steps=True,
        runtime_image_references=[],
    )
    with pytest.raises(JobSubmissionRefused, match="needs GPUs"):
        await resolve_run_group_sandboxes(
            SELECTION,
            settings=_settings(),
            tasks=[steps],
            session=AsyncMock(),
            storage=object(),  # type: ignore[arg-type]
        )


async def test_a_regradable_task_keeps_the_separate_grader_phase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A single-step task with a separate verifier still grades in its own job."""
    kwargs = await _single(TASK_TOML.read_text(), monkeypatch, tmp_path)
    assert GRADED_IN_PLACE not in kwargs


async def test_a_launch_marks_each_task_by_its_own_task_toml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A benchmark launch reads each task's indexed facts: a multi-step task grades in
    place, while a regradable sibling in the same launch keeps two phases."""
    _serve(monkeypatch, tmp_path, TASK_TOML.read_text())
    steps = SimpleNamespace(
        task_id=None,
        org="team",
        archive_digest="sha256:steps",
        runtime_verifier_environment_mode="shared",
        runtime_has_explicit_steps=True,
        runtime_image_references=[],
    )
    regradable = SimpleNamespace(
        task_id=None,
        org="wab",
        archive_digest="sha256:plain",
        runtime_verifier_environment_mode="separate",
        runtime_has_explicit_steps=False,
        runtime_image_references=[],
    )
    resolved = await resolve_run_group_sandboxes(
        SELECTION,
        settings=_settings(),
        tasks=[steps, regradable],
        session=AsyncMock(),
        storage=object(),  # type: ignore[arg-type]
    )
    kwargs = [
        item.environment_kwargs
        if isinstance(item, SandboxPreflightPending)
        else item[1]  # type: ignore[index]
        for item in resolved
    ]
    assert kwargs[0][GRADED_IN_PLACE] is True
    assert GRADED_IN_PLACE not in kwargs[1]


def test_the_job_row_hands_grading_in_place_back_to_the_runner() -> None:
    """The flag is a job column, so the worker's submit and every rerun carry it."""
    kwargs = {"project_id": "p", "region": "r", GRADED_IN_PLACE: True}
    job = JobSubmission(environment="gcpbatch", **sandbox_columns(kwargs))
    assert job.environment_kwargs[GRADED_IN_PLACE] is True
    assert stored_sandbox_kwargs("gcpbatch", kwargs)[GRADED_IN_PLACE] is True
    plain = JobSubmission(
        environment="gcpbatch", **sandbox_columns({"project_id": "p"})
    )
    assert GRADED_IN_PLACE not in plain.environment_kwargs


def test_a_run_group_replacement_keeps_grading_in_place() -> None:
    """A failed slot's frozen replacement copies the flag with the other columns."""
    from uuid import uuid4

    from ge_api.db.tables import RunGroupAttemptSlot
    from ge_api.services.run_group_retries import (
        HARBOR_RUN_KIND,
        _build_frozen_replacement,
    )

    source = JobSubmission(
        job_id=uuid4(),
        kind=HARBOR_RUN_KIND,
        submitted_by="dev-contributor",
        environment="gcpbatch",
        sandbox_graded_in_place=True,
        harbor_job_config={"agents": [{"name": "nop"}]},
    )
    slot = RunGroupAttemptSlot(task_id=uuid4(), target_ordinal=0)

    replacement = _build_frozen_replacement(source, slot, 0, None)

    assert replacement.sandbox_graded_in_place is True


@pytest.mark.parametrize("in_place", [True, False])
def test_a_grading_failure_in_place_reruns_the_whole_job(in_place: bool) -> None:
    """Review (Codex, PR 840): an in-place job's verifier error records stage
    "grader", but Harbor cannot regrade its task, so its retry reruns the job."""
    from uuid import uuid4

    from ge_api.services.run_group_retries import HARBOR_RUN_KIND, _is_grader_regrade

    source = JobSubmission(
        job_id=uuid4(),
        kind=HARBOR_RUN_KIND,
        submitted_by="dev-contributor",
        environment="gcpbatch",
        sandbox_graded_in_place=in_place,
        failure_stage="grader",
        retained_output_ref="cas:sha256:" + "a" * 64,
        harbor_job_config={"agents": [{"name": "nop"}], "n_attempts": 1},
    )

    assert _is_grader_regrade(source) is not in_place


@pytest.mark.parametrize("package", [True, False])
def test_a_grader_replacement_keeps_the_output_without_the_launcher(
    package: bool,
) -> None:
    """A failed grader retries the retained output without resolving agent logins."""
    from uuid import uuid4

    from ge_api.db.tables import RunGroupAttemptSlot
    from ge_api.services.run_group_retries import (
        HARBOR_RUN_KIND,
        _build_frozen_grading_replacement,
        _is_grader_regrade,
    )
    from ge_core.bundle import task_reference
    from ge_core.models.credential import CredentialRole

    slot = RunGroupAttemptSlot(task_id=uuid4(), target_ordinal=0)
    path = task_reference("sha256:" + "a" * 64)
    job_id = uuid4()
    output = f"cas:sha256:{'b' * 64}:{job_id}"
    source = JobSubmission(
        job_id=job_id,
        task_id=slot.task_id,
        kind=HARBOR_RUN_KIND,
        submitted_by="dev-contributor",
        environment="gcpbatch",
        sandbox_graded_in_place=False,
        failure_stage="grader",
        retained_output_ref=output,
        harbor_job_config={
            "tasks": [{"path": path}],
            "agents": [{"name": "team-harness" if package else "nop"}],
            "n_attempts": 1,
        },
    )
    if package:
        source.harbor_job_config["start_sh"] = {
            "args": [],
            "env": {"AGENT_TOKEN": {"credential": str(uuid4())}},
        }
    judge = uuid4()
    credentials = [(CredentialRole.JUDGE, judge)]
    assert _is_grader_regrade(source)
    grading = _build_frozen_grading_replacement(source, slot, credentials)
    assert _is_grader_regrade(grading)
    again = _build_frozen_grading_replacement(grading, slot, credentials)

    for job in (grading, again):
        assert job.harbor_job_config == {
            "tasks": [{"path": path}],
            "source_jobs": [{"action": "regrade", "type": "cas", "path": output}],
        }
        assert job.task_id == slot.task_id
        assert job.source_agent_job_id == source.job_id
        assert job.credential_for(CredentialRole.JUDGE) == judge
    assert ("start_sh" in source.harbor_job_config) is package


@pytest.mark.parametrize("args", [[], ["--label", "two words"]])
def test_an_agent_retry_keeps_exact_package_arguments(args: list[str]) -> None:
    """An agent retry preserves exact arguments, including an empty list."""
    from uuid import uuid4

    from ge_api.db.tables import RunGroupAttemptSlot
    from ge_api.schemas import StartShLaunchRequest
    from ge_api.services.run_group_retries import (
        HARBOR_RUN_KIND,
        _build_frozen_replacement,
    )
    from ge_core.gcp_batch.start_sh import literal_start_sh_args

    slot = RunGroupAttemptSlot(task_id=uuid4(), target_ordinal=0)
    source = JobSubmission(
        job_id=uuid4(),
        task_id=slot.task_id,
        kind=HARBOR_RUN_KIND,
        submitted_by="dev-contributor",
        environment="gcpbatch",
        sandbox_graded_in_place=True,
        harbor_job_config={
            "agents": [{"name": "team-harness"}],
            "n_attempts": 1,
            "start_sh": StartShLaunchRequest(
                args=args, literal_args=not args
            ).model_dump(),
        },
    )

    retry = _build_frozen_replacement(source, slot, 0, None)

    assert retry.job_id != source.job_id
    assert retry.task_id == slot.task_id
    assert literal_start_sh_args(retry.harbor_job_config["start_sh"]) == args
    assert retry.sandbox_graded_in_place is True
