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
from test_leaderboard_model_lifetime import _setup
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


@pytest.mark.parametrize(
    ("harness", "provider", "name", "aliases"),
    [
        ("codex", "openai", "gpt-6-luna", ["gpt-6-luna", "openai/gpt-6-luna"]),
        (
            "antigravity-cli",
            "antigravity",
            "gemini-4-argon",
            ["gemini-4-argon", "antigravity/gemini-4-argon"],
        ),
        (
            "terminus-2",
            "self-hosted",
            "NVIDIA-Nemotron-3-Nano",
            ["unsloth/NVIDIA-Nemotron-3-Nano", "NVIDIA-Nemotron-3-Nano"],
        ),
    ],
)
async def test_model_choices_use_canonical_leaderboard_identity(
    session, client, users, harness, provider, name, aliases
):
    """Different retained aliases share the proven leaderboard model and effort."""
    from ge_api.services.run_groups import canonical_run_group_digest

    benchmark, versions, runs = await seed_comparison_evidence(session)
    jobs = []
    for alias in aliases:
        job, trial = await _trial(session, runs[0], versions[1][0], model=alias)
        trial.agent_name = harness
        trial.evaluation_config = {
            **trial.evaluation_config,
            "harness": harness,
            "model_provider": provider,
            "model_name": name,
        }
        jobs.append(str(job.job_id))
    await session.flush()
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    rows = [row for row in result["executions"] if row["job_id"] in jobs]
    assert len(rows) == 2
    assert {row["model_key"] for row in rows} == {
        canonical_run_group_digest(
            {"model_provider": provider, "model_name": name, "reasoning_effort": "high"}
        )
    }
    assert {row["model_name"] for row in rows} == {name}
    assert {row["model_provider"] for row in rows} == {provider}
    assert {row["reasoning_effort"] for row in rows} == {"high"}
    assert {row["harness"] for row in rows} == {harness}


@pytest.mark.parametrize(
    ("harness", "provider", "model"),
    [
        ("codex", "openai", "gpt-6-luna"),
        ("antigravity-cli", "antigravity", "gemini-4-argon"),
    ],
)
async def test_failed_configured_alias_does_not_add_duplicate_choice(
    session, client, users, harness, provider, model
):
    """Canonical trial identity consumes its configured provider-prefixed alias."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    job, trial = await _trial(
        session, runs[0], versions[1][0], model=model, failed=True
    )
    trial.agent_name = harness
    trial.evaluation_config = {
        **trial.evaluation_config,
        "harness": harness,
        "model_provider": provider,
    }
    job.harbor_job_config = {
        "agents": [
            {
                "name": harness,
                "model_name": f"{provider}/{model}",
                "kwargs": {"version": "1.0.0", "reasoning_effort": "high"},
            }
        ]
    }
    await session.flush()
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    rows = [row for row in result["executions"] if row["job_id"] == str(job.job_id)]
    assert len(rows) == 1
    assert rows[0]["trial_id"] == str(trial.trial_id)


async def test_unstarted_reasoning_identity_stays_separate(session, client, users):
    """An indexed high-effort trial cannot consume an unstarted low-effort target."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    job, trial = await _trial(
        session, runs[0], versions[1][0], model="gpt-6-luna", failed=True
    )
    job.harbor_job_config = {
        "agents": [
            {
                "name": "codex",
                "model_name": "openai/gpt-6-luna",
                "kwargs": {"version": "1.0.0", "reasoning_effort": effort},
            }
            for effort in ("high", "low")
        ]
    }
    await session.flush()
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    rows = [row for row in result["executions"] if row["job_id"] == str(job.job_id)]
    assert len(rows) == 2
    assert len({row["model_key"] for row in rows}) == 2
    by_effort = {row["reasoning_effort"]: row for row in rows}
    assert by_effort["high"]["trial_id"] == str(trial.trial_id)
    assert by_effort["low"]["trial_id"] is None


@pytest.mark.parametrize(
    ("configured", "observed_version", "observed_effort", "unstarted"),
    [
        ([("high", "1.0.0"), ("low", "1.0.0")], "1.0.0", None, {"high", "low"}),
        ([("high", "1.0.0"), ("low", "2.0.0")], "1.0.0", "high", {"low"}),
        ([("high", "1.0.0"), ("high", "1.0.0")], "1.0.0", "high", set()),
        ([("high", "1.0.0"), ("low", "2.0.0")], None, None, {"high", "low"}),
    ],
    ids=[
        "ambiguous-efforts",
        "version-distinguishes",
        "duplicate-identity",
        "unknown-version",
    ],
)
async def test_missing_reasoning_effort_only_consumes_unambiguous_configuration(
    session, client, users, configured, observed_version, observed_effort, unstarted
):
    """Unknown effort consumes a planned identity only when retained facts prove it."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    job, trial = await _trial(
        session, runs[0], versions[1][0], model="gpt-6-luna", failed=True
    )
    trial.evaluation_config = {
        key: value
        for key, value in trial.evaluation_config.items()
        if key not in {"reasoning_effort", "harness_version"}
    }
    trial.agent_version = observed_version
    job.harbor_job_config = {
        "agents": [
            {
                "name": "codex",
                "model_name": "openai/gpt-6-luna" if index else "gpt-6-luna",
                "kwargs": {"version": version, "reasoning_effort": effort},
            }
            for index, (effort, version) in enumerate(configured)
        ]
    }
    await session.flush()
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    rows = [row for row in result["executions"] if row["job_id"] == str(job.job_id)]
    indexed = next(row for row in rows if row["trial_id"] == str(trial.trial_id))
    assert indexed["reasoning_effort"] == observed_effort
    assert {
        row["reasoning_effort"] for row in rows if row["trial_id"] is None
    } == unstarted
    assert len(rows) == 1 + len(unstarted)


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


async def test_group_choices_keep_failures_and_fixed_versions(client, session, users):
    """Unscored failures remain selectable; newer versions and foreign tasks do not."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings, task_ids=[str(versions[1][0].task_id)])
    saved = await _save(client, benchmark, settings, group)
    assert saved.status_code == 200
    job, failed = await _trial(
        session, runs[1], versions[2][0], failed=True, reward=None
    )
    failed.evaluation_config = {**failed.evaluation_config, "harness_version": "2.0.0"}
    await session.flush()
    before = await stored_groups(session, benchmark)
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    from ge_api.task_qa_schemas import QaEvidenceChoices

    QaEvidenceChoices.model_validate(result)
    chosen = next(g for g in result["groups"] if g["id"] == group["group_id"])
    rows = [result["executions"][i] for i in chosen["choices"]]
    assert str(failed.trial_id) in {r["trial_id"] for r in rows}
    assert {r["task_version"] for r in rows} == {1, 2, 3}
    assert {r["task_name"] for r in rows} == {versions[1][0].name}
    assert not any(r["run_id"] == str(runs[4].group_id) for r in rows)
    assert await stored_groups(session, benchmark) == before


async def test_group_choices_apply_the_groups_model_list(client, session, users):
    """A group listing models drops another model's runs from its Task QA choices,
    and a self-hosted alias resolves to the pair the leaderboard counts."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    task = versions[1][0]
    added = {}
    for provider, name, alias in (
        ("openrouter", "anthropic/claude-haiku-5.5", "anthropic/claude-haiku-5.5"),
        ("self-hosted", "NVIDIA-Nemotron-3-Nano", "unsloth/NVIDIA-Nemotron-3-Nano"),
    ):
        _, trial = await _trial(session, runs[0], task, model=alias)
        trial.evaluation_config = {
            **trial.evaluation_config,
            "model_provider": provider,
            "model_name": name,
        }
        added[provider] = str(trial.trial_id)
    await session.flush()
    settings = await _settings(client, benchmark)
    listed = [["openai", "model-a"], ["self-hosted", "NVIDIA-Nemotron-3-Nano"]]
    group = comparison_document(
        settings,
        task_ids=[str(task.task_id)],
        harness_models={"codex": {"1.0.0": listed}},
    )
    saved = await _save(client, benchmark, settings, group)
    assert saved.status_code == 200, saved.text
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    chosen = next(g for g in result["groups"] if g["id"] == group["group_id"])
    trials = {result["executions"][i]["trial_id"] for i in chosen["choices"]}
    assert added["self-hosted"] in trials
    assert added["openrouter"] not in trials


async def test_legacy_membership_past_the_bind_limit_still_lists_choices(
    session, client, users, monkeypatch
):
    """A legacy selection with more members than asyncpg's 32,767 parameters is looked
    up through one array bind, so Task QA lists choices instead of failing to bind."""
    from uuid import uuid4

    from ge_api.services import task_qa_choices as choices

    benchmark, _, _ = await seed_comparison_evidence(session)
    read_settings = choices.read_settings

    async def wide(*args):
        """The real legacy settings, with a membership past the bind limit."""
        legacy = await read_settings(*args)
        template = legacy.tasks[0]
        tasks = [
            template.model_copy(update={"task_id": uuid4()}) for _ in range(32_768)
        ]
        return legacy.model_copy(
            update={"tasks": tasks, "source_group_id": None, "task_ids": None}
        )

    monkeypatch.setattr(choices, "read_settings", wide)
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    assert any(group["id"] == "all" for group in result["groups"])


async def test_group_choices_cannot_read_foreign_benchmark(session, client, users):
    """Another contributor cannot read a private comparison preset."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    with pytest.raises(HTTPException, match="Private benchmark not found"):
        await evidence_choices(
            session,
            Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR),
            benchmark.benchmark_id,
        )


async def test_trial_narrowing_rejects_other_model_in_same_job(retained_tools):
    """Keeping a shared job selected cannot reopen a trial excluded by the picker."""
    tools, trial = retained_tools
    tools.turn.context["trial_ids"] = []
    result = await tools.trials({})
    assert result["items"] == []
    with pytest.raises(HTTPException, match="outside this turn"):
        await tools._trial({"trial_id": str(trial.trial_id)})
    tools.turn.context["trial_ids"] = [str(trial.trial_id)]
    assert len((await tools.trials({}))["items"]) == 1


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


async def test_context_freezes_job_subset_and_rejects_foreign_trial(
    session, client, users
):
    """Applying narrowed evidence does not widen to sibling jobs on later turns."""
    from ge_api.services.task_qa import authorize_context
    from ge_api.task_qa_schemas import QaContext

    benchmark, versions, runs = await seed_comparison_evidence(session)
    job, trial = await _trial(session, runs[0], versions[1][0], failed=True)
    sibling_job, sibling_trial = await _trial(session, runs[0], versions[1][1])
    gid = str(runs[0].group_id)
    context = QaContext(
        group_ids=[runs[0].group_id],
        selected_jobs={runs[0].group_id: [job.job_id]},
        trial_ids=[trial.trial_id],
    ).model_dump(mode="json")
    context["group_snapshots"] = {gid: {"group_id": gid}}
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    frozen = await authorize_context(
        session, principal, benchmark.benchmark_id, context
    )
    assert frozen["jobs_by_group"] == {gid: [str(job.job_id)]}
    assert (
        await authorize_context(session, principal, benchmark.benchmark_id, frozen)
    )["trial_ids"] == [str(trial.trial_id)]
    with pytest.raises(HTTPException, match="outside these executions"):
        await authorize_context(
            session,
            principal,
            benchmark.benchmark_id,
            {**context, "trial_ids": [str(sibling_trial.trial_id)]},
        )
    with pytest.raises(HTTPException, match="outside this run"):
        await authorize_context(
            session,
            principal,
            benchmark.benchmark_id,
            {**context, "selected_jobs": {gid: [str(uuid4())]}},
        )
    assert str(sibling_job.job_id) not in frozen["jobs_by_group"][gid]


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


async def test_a_regrade_is_selectable_in_the_run_it_regraded(session, client, users):
    """A regrade counts in the run its root agent job launched in, as the leaderboard
    credits it; a regrade of another run's trial stays outside this one."""
    from ge_api.services.task_qa import authorize_context
    from ge_api.task_qa_schemas import QaContext

    seeded = await _regraded_run(session)
    gid = str(seeded.run.group_id)
    context = QaContext(
        group_ids=[seeded.run.group_id],
        selected_jobs={seeded.run.group_id: [seeded.regrade.job_id]},
        trial_ids=[seeded.regraded.trial_id],
    ).model_dump(mode="json")
    context["group_snapshots"] = {gid: {"group_id": gid}}
    bench = seeded.benchmark.benchmark_id
    frozen = await authorize_context(session, _owner(), bench, context)
    assert frozen["jobs_by_group"] == {gid: [str(seeded.regrade.job_id)]}
    assert (await authorize_context(session, _owner(), bench, frozen))["trial_ids"] == [
        str(seeded.regraded.trial_id)
    ]
    with pytest.raises(HTTPException, match="outside this run"):
        await authorize_context(
            session,
            _owner(),
            bench,
            {
                **context,
                "selected_jobs": {gid: [str(seeded.foreign.job_id)]},
                "trial_ids": None,
            },
        )


async def test_a_whole_run_selection_takes_its_members_not_their_regrades(
    session, client, users
):
    """A run selected without naming jobs keeps its own executions; a regrade counts
    only when the selection names it, so none joins or blocks the run unasked."""
    from ge_api.services.task_qa import authorize_context
    from ge_api.task_qa_schemas import QaContext

    seeded = await _regraded_run(session)
    gid = str(seeded.run.group_id)
    context = QaContext(group_ids=[seeded.run.group_id]).model_dump(mode="json")
    context["group_snapshots"] = {gid: {"group_id": gid}}
    frozen = await authorize_context(
        session, _owner(), seeded.benchmark.benchmark_id, context
    )
    assert str(seeded.job.job_id) in frozen["jobs_by_group"][gid]
    assert str(seeded.regrade.job_id) not in frozen["jobs_by_group"][gid]


async def test_a_selected_regrade_reads_the_task_version_it_ran(session, client, users):
    """A regrade runs its task's published archive (`jobs.retry_grading_job`), so its
    source is that, while its root reads the draft the run pinned for the slot."""
    from ge_api.db.tables import DraftRevision, RunGroupTaskRevision, TaskDraft
    from ge_api.services.task_qa import task_sources

    seeded = await _regraded_run(session)
    task, run = seeded.task, seeded.run
    draft_id, revision_id = uuid4(), uuid4()
    session.add(
        TaskDraft(
            draft_id=draft_id,
            base_task_id=task.task_id,
            contributor_id=OWNER,
            org=task.org,
            name=task.name,
            current_revision_id=revision_id,
        )
    )
    await session.flush()
    session.add(
        DraftRevision(
            revision_id=revision_id,
            draft_id=draft_id,
            sequence=1,
            manifest_digest="sha256:" + "d" * 64,
            harbor_digest="sha256:" + "e" * 64,
            created_by=OWNER,
        )
    )
    await session.flush()
    session.add(
        RunGroupTaskRevision(
            group_id=run.group_id,
            task_id=task.task_id,
            draft_id=draft_id,
            revision_id=revision_id,
            revision_digest="sha256:" + "e" * 64,
            manifest_digest="sha256:" + "d" * 64,
        )
    )
    await session.flush()
    gid = str(run.group_id)
    jobs = [str(seeded.job.job_id), str(seeded.regrade.job_id)]
    context = {"task_ids": [str(task.task_id)], "jobs_by_group": {gid: jobs}}
    by_job = {s["job_id"]: s for s in await task_sources(session, _owner(), context)}
    assert by_job[str(seeded.job.job_id)]["revision_id"] == str(revision_id)
    regraded = by_job[str(seeded.regrade.job_id)]
    assert (regraded["revision_id"], regraded["group_id"]) == (None, None)
    assert (regraded["manifest_digest"], regraded["task_digest"]) == (
        task.archive_digest,
        task.digest,
    )


@pytest.mark.parametrize("draft_override", [False, True])
async def test_unindexed_cancelled_job_is_selectable(
    client, session, users, draft_override
):
    """A failed launch without a trial row still appears under its recorded harness."""
    from ge_api.db.tables import JobSubmission, RunGroupJob
    from ge_api.testing import as_user
    from ge_core.ports.runner import RunStatus

    benchmark, versions, runs = await seed_comparison_evidence(session)
    digest = (
        await _slot_revision(session, runs[0], versions[1][0])
        if draft_override
        else versions[1][0].digest
    )
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=versions[1][0].task_id,
        status=RunStatus.CANCELLED,
        harbor_job_config={
            "agents": [{"name": "codex", "model_name": "cancelled-model", "kwargs": {}}]
        },
    )
    session.add(job)
    await session.flush()
    session.add(
        RunGroupJob(group_id=runs[0].group_id, task_id=job.task_id, job_id=job.job_id)
    )
    await session.flush()
    response = await client.get(
        f"/task-qa/benchmarks/{benchmark.benchmark_id}/evidence-choices",
        headers=as_user("dev-admin"),
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert "max_selected_execution_identities" not in result
    row = next(r for r in result["executions"] if r["job_id"] == str(job.job_id))
    assert row["model"] == "cancelled-model"
    assert row["status"] == "cancelled"
    assert row["trial_id"] is None

    assert row["task_digest"] == digest


async def test_indexed_failure_keeps_its_recorded_harness_pin(client, session, users):
    """Indexing an early failed trial cannot remove it from its pinned group."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    job, trial = await _trial(
        session, runs[0], versions[1][0], failed=True, configured=False
    )
    trial.evaluation_config = None
    trial.agent_version = None
    job.harbor_job_config = {
        "agents": [
            {
                "name": trial.agent_name,
                "model_name": trial.model_name,
                "kwargs": {"version": "1.0.0"},
            },
            {
                "name": trial.agent_name,
                "model_name": "other-model",
                "kwargs": {"version": "9.0.0"},
            },
        ]
    }
    await session.flush()
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    chosen = next(g for g in result["groups"] if g["id"] == group["group_id"])
    assert str(trial.trial_id) in {
        result["executions"][i]["trial_id"] for i in chosen["choices"]
    }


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


@pytest.mark.parametrize("stage", ["settings", "executions", "legacy_tasks"])
async def test_evidence_choices_reports_capacity_without_partial_results(
    session, client, users, monkeypatch, stage
):
    """Every bounded read stage refuses excessive history with an explicit 413."""
    from ge_api.leaderboard_budget import capacity_error
    from ge_api.services import task_qa_choices as choices

    benchmark, _, _ = await seed_comparison_evidence(session)
    original = choices.ReadBudget.read
    calls = 0

    async def bounded_read(self, *args):
        """Exhaust the selected inventory stage after real settings reads."""
        nonlocal calls
        calls += 1
        if calls == (1 if stage == "executions" else 2):
            raise capacity_error()
        return await original(self, *args)

    async def settings(*args, **kwargs):
        """Read saved groups before injecting the inventory budget failure."""
        result = await read_groups(*args, **kwargs)
        if stage == "settings":
            raise capacity_error()
        return result

    async def legacy(*args):
        """Read legacy settings before constraining the inventory's own reads."""
        result = await read_settings(*args)
        monkeypatch.setattr(choices.ReadBudget, "read", bounded_read)
        return result

    read_groups, read_settings = choices.read_groups, choices.read_settings
    monkeypatch.setattr(choices, "read_groups", settings)
    monkeypatch.setattr(choices, "read_settings", legacy)
    with pytest.raises(HTTPException) as error:
        await evidence_choices(
            session,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            benchmark.benchmark_id,
        )
    assert error.value.status_code == 413
    assert "capacity" in error.value.detail


async def test_choices_route_serializes_for_admin_and_denies_contributors(
    client, session, users
):
    """HTTP authorization and response serialization protect the picker route."""
    from ge_api.testing import as_user

    benchmark, _, _ = await seed_comparison_evidence(session)
    url = f"/task-qa/benchmarks/{benchmark.benchmark_id}/evidence-choices"
    response = await client.get(url, headers=as_user("dev-admin"))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["groups"][0]["id"] == "all"
    assert payload["executions"]
    assert all(isinstance(row["trial_id"], str) for row in payload["executions"])
    assert (await client.get(url, headers=as_user(OWNER))).status_code == 403
    missing = f"/task-qa/benchmarks/{uuid4()}/evidence-choices"
    assert (await client.get(missing, headers=as_user("dev-admin"))).status_code == 404


@pytest.mark.parametrize("status", ["pending", "running"])
async def test_choices_exclude_active_jobs_but_retain_failures(
    client, session, users, status
):
    """Live execution metadata cannot appear as selectable retained evidence."""
    from ge_core.ports.runner import RunStatus

    benchmark, versions, runs = await seed_comparison_evidence(session)
    active, _ = await _trial(session, runs[0], versions[1][0])
    active.status = RunStatus(status)
    failed, _ = await _trial(session, runs[0], versions[1][1], failed=True)
    await session.flush()
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    jobs = {row["job_id"] for row in result["executions"]}
    assert str(active.job_id) not in jobs
    assert str(failed.job_id) in jobs


@pytest.mark.parametrize("status", ["failed", "cancelled"])
async def test_partial_index_keeps_unstarted_configured_agents(
    client, session, users, status
):
    """An indexed agent cannot hide a sibling that failed before producing a trial."""
    from ge_core.ports.runner import RunStatus

    benchmark, versions, runs = await seed_comparison_evidence(session)
    job, trial = await _trial(session, runs[0], versions[1][0])
    job.status = RunStatus(status)
    job.harbor_job_config = {
        "agents": [
            {"name": trial.agent_name, "model_name": trial.model_name},
            {
                "name": "claude-code",
                "model_name": "unstarted",
                "kwargs": {"version": "2.1.0"},
            },
        ]
    }
    await session.flush()
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    rows = [r for r in result["executions"] if r["job_id"] == str(job.job_id)]
    assert len(rows) == 2
    missing = next(r for r in rows if r["model"] == "unstarted")
    assert missing["trial_id"] is None
    assert missing["harness"] == "claude-code"
    assert next(r for r in rows if r["trial_id"])["trial_id"] == str(trial.trial_id)


@pytest.mark.parametrize(
    "agents", [None, "old", [None, "old", {}, {"model_name": "old"}]]
)
async def test_historical_agent_shapes_do_not_break_choices(
    client, session, users, agents
):
    """Malformed historical agent metadata cannot hide healthy benchmark executions."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    job, trial = await _trial(session, runs[0], versions[1][0], failed=True)
    job.harbor_job_config = {"agents": agents}
    await session.flush()
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    assert str(trial.trial_id) in {r["trial_id"] for r in result["executions"]}


@pytest.mark.parametrize("limit", ["MAX_AGGREGATION_CELLS", "MAX_RESPONSE_BYTES"])
async def test_choices_enforce_materialized_capacity(
    client, session, users, monkeypatch, limit
):
    """Small reads still refuse excessive group expansion or serialized output."""
    from ge_api import leaderboard_budget

    benchmark, _, _ = await seed_comparison_evidence(session)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    before = await evidence_choices(session, principal, benchmark.benchmark_id)
    maximum = len(before["executions"]) if limit == "MAX_AGGREGATION_CELLS" else 1
    monkeypatch.setattr(leaderboard_budget, limit, maximum)
    with pytest.raises(HTTPException) as error:
        await evidence_choices(
            session,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            benchmark.benchmark_id,
        )
    assert error.value.status_code == 413


@pytest.mark.parametrize("privacy", ["sticky_trial", "private_job"])
async def test_choices_hide_private_trials_without_inferred_agent_fallbacks(
    client, session, users, privacy
):
    """Visible groups cannot expose private trials or inferred identities."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    job, hidden = await _trial(session, runs[0], versions[1][0], failed=True)
    _, visible = await _trial(session, runs[0], versions[1][0])
    visible.job_id = job.job_id
    hidden.model_name = "private-model"
    hidden.evaluation_config = {
        **hidden.evaluation_config,
        "model_name": "private-model",
    }
    hidden.owner_only = privacy == "sticky_trial"
    visible.model_name = "visible-model"
    visible.evaluation_config = {
        **visible.evaluation_config,
        "model_name": "visible-model",
    }
    job.harbor_job_config = {
        "owner_only": privacy == "private_job",
        "agents": [
            {"name": hidden.agent_name, "model_name": "private-model"},
            {"name": visible.agent_name, "model_name": "visible-model"},
        ],
    }
    await session.flush()
    admin = await evidence_choices(
        session, Principal(user_id="dev-admin", role=Role.ADMIN), benchmark.benchmark_id
    )
    choices = [r for r in admin["executions"] if r["job_id"] == str(job.job_id)]
    assert not any(r["model"] == "private-model" for r in choices)
    assert not any(r["trial_id"] == str(hidden.trial_id) for r in choices)
    assert {r["trial_id"] for r in choices} == (
        {str(visible.trial_id)} if privacy == "sticky_trial" else set()
    )
    owner = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    assert str(hidden.trial_id) in {r["trial_id"] for r in owner["executions"]}


@pytest.mark.parametrize("agents", [None, "invalid", [None, {}]])
async def test_configless_unindexed_failures_remain_selectable(
    client, session, users, agents
):
    """Historical failed jobs without any agent metadata retain unknown identities."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    job, trial = await _trial(session, runs[0], versions[1][0], failed=True)
    await session.delete(trial)
    job.harbor_job_config = {"agents": agents}
    await session.flush()
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    rows = [row for row in result["executions"] if row["job_id"] == str(job.job_id)]
    assert len(rows) == 1
    assert rows[0]["trial_id"] is None
    assert rows[0]["harness"] == "Unknown"
    assert rows[0]["model"] == "Unspecified model"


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


@pytest.mark.parametrize("mode", ["exact", "family", "unavailable"])
async def test_legacy_choices_endpoint_preserves_source_matching(
    client, session, users, mode
):
    """Legacy projection preserves exact digests, family modes and source privacy."""
    from custom_benchmark_rounds_api_support import ADMIN, _digest
    from leaderboard_task_selection_support import _save_source

    from ge_api.testing import as_user

    benchmark, versions, runs = await seed_comparison_evidence(session)
    selected = versions[2][0]
    _, changed = await _trial(
        session, runs[1], selected, digest=_digest("different-executed-revision")
    )
    saved = await _save_source(
        client,
        benchmark,
        runs[1],
        task_ids=[str(selected.task_id)],
        ignore_versions=mode != "exact",
    )
    assert saved.status_code == 200, saved.text
    if mode == "unavailable":
        runs[1].owner_only = True
        await session.flush()
    response = await client.get(
        f"/task-qa/benchmarks/{benchmark.benchmark_id}/evidence-choices",
        headers=as_user(ADMIN),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    legacy = next(group for group in payload["groups"] if group["id"] != "all")
    rows = [payload["executions"][index] for index in legacy["choices"]]
    assert payload["groups"][0]["choices"]  # Other retained runs remain browsable.
    if mode == "unavailable":
        assert legacy["unavailable"]
        assert rows == []
    elif mode == "exact":
        assert len(rows) == 2
        assert {row["run_id"] for row in rows} == {
            str(runs[1].group_id),
            str(runs[2].group_id),
        }
        assert {row["task_id"] for row in rows} == {str(selected.task_id)}
        assert {row["task_digest"] for row in rows} == {selected.digest}
        assert str(changed.trial_id) not in {row["trial_id"] for row in rows}
    else:
        assert len(rows) == 6
        assert {row["task_id"] for row in rows} == {
            str(tasks[0].task_id) for tasks in versions.values()
        }
        assert {row["task_version"] for row in rows} == {1, 2, 3, 4}
        assert str(changed.trial_id) in {row["trial_id"] for row in rows}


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


async def test_attempt_only_retry_appears_in_endpoint_group_choices(
    client, session, users
):
    """A retained replacement linked only by attempt lineage remains selectable."""
    import sqlalchemy as sa
    from custom_benchmark_delete_api_support import _launched

    from ge_api.db.tables import (
        RunGroupAttemptCurrentExecution,
        RunGroupAttemptExecution,
        RunGroupAttemptInitialJob,
        RunGroupJob,
    )
    from ge_api.testing import as_user
    from ge_core.ports.runner import RunStatus

    benchmark, versions, runs = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings, run_group_ids=[str(runs[0].group_id)])
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    initial = await _launched(session, runs[0], versions[1][0])
    initial.status = RunStatus.FAILED
    retry, trial = await _trial(session, runs[0], versions[1][0])
    await session.execute(
        sa.delete(RunGroupJob).where(RunGroupJob.job_id == retry.job_id)
    )
    slot_id = await session.scalar(
        sa.select(RunGroupAttemptInitialJob.slot_id).where(
            RunGroupAttemptInitialJob.job_id == initial.job_id
        )
    )
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot_id,
            group_id=runs[0].group_id,
            task_id=retry.task_id,
            job_id=retry.job_id,
            attempt_number=1,
            predecessor_attempt_number=0,
            predecessor_job_id=initial.job_id,
        )
    )
    await session.flush()
    current = await session.get(RunGroupAttemptCurrentExecution, slot_id)
    current.attempt_number, current.job_id = 1, retry.job_id
    await session.flush()
    assert (
        await session.scalar(
            sa.select(RunGroupJob.job_id).where(RunGroupJob.job_id == retry.job_id)
        )
        is None
    )
    response = await client.get(
        f"/task-qa/benchmarks/{benchmark.benchmark_id}/evidence-choices",
        headers=as_user("dev-admin"),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    chosen = next(row for row in payload["groups"] if row["id"] == group["group_id"])
    rows = [payload["executions"][i] for i in chosen["choices"]]
    assert [
        (row["job_id"], row["trial_id"], row["run_id"])
        for row in rows
        if row["job_id"] == str(retry.job_id)
    ] == [(str(retry.job_id), str(trial.trial_id), str(runs[0].group_id))]


async def test_inventory_agent_matching_budget_is_shared_across_jobs(
    client,
    session,
    users,
    monkeypatch,
):
    """Small individual jobs cannot evade the inventory-wide matching budget."""
    import sqlalchemy as sa

    from ge_api import leaderboard_budget
    from ge_api.db.tables import JobSubmission, RunGroupJob
    from ge_api.testing import as_user

    benchmark, _, runs = await seed_comparison_evidence(session)
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .join(
                RunGroupJob,
                RunGroupJob.job_id == JobSubmission.job_id,
            )
            .where(RunGroupJob.group_id.in_([run.group_id for run in runs]))
        )
    )
    for job in jobs:
        job.harbor_job_config = {
            "agents": [
                {"name": "codex", "model_name": f"model-{index}", "kwargs": {}}
                for index in range(8)
            ]
        }
    await session.commit()
    path = f"/task-qa/benchmarks/{benchmark.benchmark_id}/evidence-choices"
    baseline = await client.get(path, headers=as_user("dev-admin"))
    assert baseline.status_code == 200, baseline.text
    result = baseline.json()
    maximum = len(result["groups"]) * len(result["executions"])
    assert 8 < maximum < 8 * len(jobs)
    monkeypatch.setattr(leaderboard_budget, "MAX_AGGREGATION_CELLS", maximum)
    response = await client.get(path, headers=as_user("dev-admin"))
    assert response.status_code == 413, response.text
    assert "executions" not in response.json()


@pytest.mark.parametrize(
    "metric,limit", [("rows", "MAX_READ_ROWS"), ("bytes", "MAX_READ_BYTES")]
)
async def test_execution_and_selection_reads_share_capacity(
    client,
    session,
    users,
    monkeypatch,
    metric,
    limit,
):
    """Separate individually admissible stages must share one request allowance."""
    from ge_api import leaderboard_budget
    from ge_api.services import task_qa_choices as choices
    from ge_api.testing import as_user

    benchmark, _, _ = await seed_comparison_evidence(session)
    original_read = choices.ReadBudget.read
    original_load = choices._load_executions
    in_executions = False
    execution_usage = 0

    async def read(self, *args, **kwargs):
        """Measure the SQL-admitted execution inventory for a smaller request budget."""
        nonlocal execution_usage
        before = getattr(self, metric)
        result = await original_read(self, *args, **kwargs)
        if in_executions:
            execution_usage += getattr(self, metric) - before
        return result

    async def load(*args, **kwargs):
        """Identify execution inventory work without replacing any database reads."""
        nonlocal in_executions
        in_executions = True
        try:
            return await original_load(*args, **kwargs)
        finally:
            in_executions = False

    monkeypatch.setattr(choices.ReadBudget, "read", read)
    monkeypatch.setattr(choices, "_load_executions", load)
    path = f"/task-qa/benchmarks/{benchmark.benchmark_id}/evidence-choices"
    baseline = await client.get(path, headers=as_user("dev-admin"))
    assert baseline.status_code == 200, baseline.text
    assert execution_usage > 0
    monkeypatch.setattr(leaderboard_budget, limit, execution_usage)
    response = await client.get(path, headers=as_user("dev-admin"))
    assert response.status_code == 413, response.text
    assert "executions" not in response.json()


async def test_model_groups_are_one_evidence_group_whose_parts_match_the_model_page(
    session, users
):
    """Each saved model group lists the executions its leaderboard row counts."""
    _, saved = await _setup(session, "benchmark", evidence=True)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    benchmark = await session.get(CustomBenchmark, saved.owner.owner_id)
    context = await model_group_context(
        session, ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
    )
    result = await evidence_choices(session, principal, benchmark.benchmark_id)
    models = next(group for group in result["groups"] if group["id"] == "models")
    assert models["name"] == "Model groups"
    page = await model_group_page(session, context, limit=50, include_usage=False)
    rows = {str(row.model_group_id): row for row in [*page.items, *page.incomplete]}
    assert [part["name"] for part in models["parts"]] == ["First model", "Second model"]
    for part in models["parts"]:
        trials = {
            result["executions"][index]["trial_id"]
            for index in part["choices"]
            if result["executions"][index]["trial_id"]
        }
        assert trials == {str(item.trial_id) for item in rows[part["id"]].evidence}
    assert set(models["choices"]) == {
        index for part in models["parts"] for index in part["choices"]
    }


async def test_model_groups_are_listed_without_a_cell_cap_of_their_own(
    session, users, monkeypatch
):
    """The Model groups choice adds no cell cap: none was measured for it (PR 1446)."""
    _, saved = await _setup(session, "benchmark", evidence=True)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    benchmark = await session.get(CustomBenchmark, saved.owner.owner_id)
    result = await evidence_choices(session, principal, benchmark.benchmark_id)
    monkeypatch.setattr(leaderboard_budget, "MAX_AGGREGATION_CELLS", 1)
    [models] = await _model_group_choice(
        session, principal, benchmark, result["executions"]
    )
    assert [part["name"] for part in models["parts"]] == ["First model", "Second model"]


async def test_a_benchmark_with_no_saved_model_group_lists_none(session, client, users):
    """Standard groups and All are the whole list until a model group is saved."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    assert all(group["id"] != "models" for group in result["groups"])


async def test_choices_skip_the_model_group_read_without_saved_groups(
    session, client, users, monkeypatch
):
    """A benchmark with no saved model group pays no model-group context read."""
    from ge_api.services import task_qa_choices

    benchmark, _, _ = await seed_comparison_evidence(session)

    async def unexpected(*_args, **_kwargs):
        """Fail when the picker builds a model-group context it will discard."""
        raise AssertionError("model_group_context read without saved groups")

    monkeypatch.setattr(task_qa_choices, "model_group_context", unexpected)
    result = await evidence_choices(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark.benchmark_id
    )
    assert all(group["id"] != "models" for group in result["groups"])
