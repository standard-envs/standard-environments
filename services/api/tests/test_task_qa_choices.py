"""Comparison presets retain failures and enforce exact execution boundaries."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from custom_benchmark_rounds_api_support import OWNER, _slot_revision, _trial
from fastapi import HTTPException
from leaderboard_groups_kept_support import _save, _settings
from leaderboard_groups_support import (
    comparison_document,
    seed_comparison_evidence,
    stored_groups,
)
from leaderboard_model_lifetime_support import _setup
from test_task_qa_tools import retained_tools as retained_tools  # noqa: F401

from ge_api import leaderboard_budget
from ge_api.db.tables import CustomBenchmark
from ge_api.services.leaderboard_model_groups import (
    ModelGroupOwner,
    model_group_context,
    model_group_page,
)
from ge_api.services.task_qa_choices import _model_group_choice, evidence_choices
from ge_core.ports.identity import Principal, Role










def test_model_identity_preserves_effort_provider_and_unknown_names():
    """Equal display names cannot merge different routes or reasoning levels."""
    from ge_api.services.task_qa_choices import _model_fields

    identities = [
        _model_fields(
            "codex", "gpt-6-luna", provider="openai", effort="high", canonical=True
        ),
        _model_fields(
            "codex", "gpt-6-luna", provider="openai", effort="low", canonical=True
        ),
        _model_fields(
            "codex", "gpt-6-luna", provider="other", effort="high", canonical=True
        ),
        _model_fields("unknown", "unsloth/NVIDIA-Nemotron-3-Nano"),
        _model_fields("unknown", "NVIDIA-Nemotron-3-Nano"),
    ]
    assert len({identity["model_key"] for identity in identities}) == len(identities)
    assert _model_fields(
        "antigravity-cli", "google/gemini-4-argon", effort="high"
    ) == _model_fields(
        "antigravity-cli",
        "gemini-4-argon",
        provider="antigravity",
        effort="high",
        canonical=True,
    )


@pytest.mark.parametrize("selection", [None, [], ["sha256:" + "a" * 64]])
def test_evidence_filter_arrays_preserve_unrestricted_and_empty_selection(selection):
    """Frozen display filters retain explicit none without widening old contexts."""
    from ge_api.task_qa_schemas import QaContext, QaEvidenceFilter

    task_ids = None if selection is None else [uuid4() for _ in selection]
    original = QaContext(
        evidence_filter=QaEvidenceFilter(
            comparison_id="all",
            model="legacy-model",
            model_keys=selection,
            task_ids=task_ids,
        )
    )
    frozen = QaContext.model_validate(original.model_dump(mode="json"))
    assert frozen.evidence_filter is not None
    assert frozen.evidence_filter.model == "legacy-model"
    assert frozen.evidence_filter.model_keys == selection
    assert frozen.evidence_filter.task_ids == task_ids












async def test_recorder_only_reads_selected_trials(monkeypatch):
    """Refinement staging excludes sibling model trajectories in a shared job."""
    from ge_api.plugin_inputs import _Recorder

    first, other, job_id = str(uuid4()), str(uuid4()), str(uuid4())

    async def get_job(*args):
        """Return the job route's production response shape."""
        return {
            "job_id": job_id,
            "status": "failed",
            "trial_ids": [first, other],
            "task_id": None,
            "estimated_usd": 55,
            "model_sampling": {"temperature": 1},
            "future_aggregate": other,
        }

    async def load_trial_detail(*args, **_options):
        """Record which retained trial body was requested."""
        return {"trial_id": str(args[-1])}

    preference_reads = []

    async def trial_preferences(_session, _principal, trials):
        """Record which trials the batched preference read was asked about."""
        preference_reads.append([str(trial_id) for trial_id, _ in trials])
        return {}

    monkeypatch.setattr("ge_api.plugin_inputs.get_job", get_job)
    monkeypatch.setattr("ge_api.plugin_inputs.load_trial_detail", load_trial_detail)
    monkeypatch.setattr("ge_api.plugin_inputs.trial_preferences", trial_preferences)
    recorder = _Recorder(None, SimpleNamespace(live_relays=None, services=None), None)
    body = await recorder.job(job_id, {first})
    assert body == {
        "job_id": job_id,
        "status": "failed",
        "trial_ids": [first],
        "task_id": None,
    }
    assert recorder.responses[f"/jobs/{job_id}"] == body
    assert set(recorder.responses) == {f"/jobs/{job_id}", f"/trials/{first}"}
    assert preference_reads == [[first]]




async def _regraded_run(session):
    """A run whose graded trial has a regrade as `jobs.retry_grading_job` writes it, its
    outcome projected by the real writer, and a regrade of another run's trial."""
    import sqlalchemy as sa

    from ge_api.db.tables import TrialOutcome
    from ge_api.services.score_projection import project_changes

    benchmark, versions, runs = await seed_comparison_evidence(session)
    task, other_task = versions[1][0], versions[2][0]
    job, graded = await _trial(session, runs[0], task)
    other_job, other_graded = await _trial(session, runs[1], other_task)
    regrade, regraded = await _trial(session, runs[0], task, member=False, reward=0.5)
    regrade.retry_of_trial_id, regrade.source_agent_job_id = graded.trial_id, job.job_id
    foreign, _ = await _trial(session, runs[1], other_task, member=False, reward=0.5)
    foreign.retry_of_trial_id = other_graded.trial_id
    foreign.source_agent_job_id = other_job.job_id
    await session.flush()
    await project_changes(session, [(task.org, task.name, None)])
    root = sa.select(TrialOutcome.root_agent_job_id).where(
        TrialOutcome.job_id == regrade.job_id
    )
    assert set(await session.scalars(root)) == {job.job_id}
    return SimpleNamespace(
        benchmark=benchmark,
        run=runs[0],
        task=task,
        job=job,
        regrade=regrade,
        regraded=regraded,
        foreign=foreign,
    )


def _owner():
    """The benchmark owner the comparison seed launches every run as."""
    return Principal(user_id=OWNER, role=Role.CONTRIBUTOR)












async def test_evidence_choices_response_has_a_closed_schema():
    """Generated clients can inspect the endpoint's execution and group fields."""
    from ge_api.main import create_app

    document = create_app().openapi()
    schema = document["paths"]["/task-qa/benchmarks/{benchmark_id}/evidence-choices"][
        "get"
    ]["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/QaEvidenceChoices"}
    execution = document["components"]["schemas"]["QaEvidenceExecution"]
    assert execution["additionalProperties"] is False
    assert {"trial_id", "run_id", "model", "harness", "version"} <= set(
        execution["required"]
    )


















def test_context_rejects_excessive_run_selection_before_reads():
    """Oversized new selections cannot begin per-run authorization or snapshots."""
    from ge_api.services.task_qa import validate_selection_capacity

    with pytest.raises(HTTPException, match="100 runs") as error:
        validate_selection_capacity({"group_ids": [str(uuid4()) for _ in range(101)]})
    assert error.value.status_code == 413


def test_context_admits_a_model_group_of_any_size():
    """A run's frozen jobs and trials are never refused for how many there are."""
    from ge_api.services.task_qa import validate_selection_capacity

    run = str(uuid4())
    # The shape analyze_context freezes for one model group of 257 graded attempts.
    validate_selection_capacity(
        {
            "group_ids": [run],
            "selected_jobs": {run: [str(uuid4()) for _ in range(257)]},
            "trial_ids": [str(uuid4()) for _ in range(257)],
        }
    )




@pytest.mark.parametrize("key_error", ["missing", "extra"])
async def test_selected_job_map_requires_exact_run_keys_before_reads(key_error):
    """A missing map entry cannot silently expand a run to all of its jobs."""
    from ge_api.services.task_qa import authorize_context

    run_id, job_id = str(uuid4()), str(uuid4())
    selected = (
        {}
        if key_error == "missing"
        else {run_id: [job_id], str(uuid4()): [str(uuid4())]}
    )
    with pytest.raises(HTTPException, match="name each selected run") as error:
        await authorize_context(
            None,
            None,
            None,
            {
                "group_ids": [run_id],
                "selected_jobs": selected,
            },
        )
    assert error.value.status_code == 422














