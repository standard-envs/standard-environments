"""The sellable diagnostics store is normalized and version-bound."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    CalibrationPoint,
    CalibrationSummary,
    DiagnosticModelSet,
    DiagnosticModelSetMember,
    DiscriminationEvidence,
    DiscriminationResult,
    DiscriminationRun,
    DraftRevision,
    FailureAttribution,
    FailureAttributionRun,
    GateHistory,
    GateHistoryRung,
    GateHistoryTrial,
    GtGrade,
    HintCurvePoint,
    HintCurvePointEvidence,
    HintCurveRun,
    HintCurveSummary,
    Job,
    JobSubmission,
    Model,
    Task,
    TaskDraft,
    Trial,
    ValidityGateRun,
)
from ge_api.services.diagnostics import (
    export_diagnostics_json,
    get_or_create_model,
    read_diagnostics,
)
from ge_api.testing import as_user
from ge_core.models.diagnostics import (
    FailureAttributionBucket,
    HintCurveShape,
    HintRung,
    MeasurementStatus,
)
from ge_core.models.market import CredentialSource
from ge_core.models.task import GateError, GateOutcome, GateRung, TaskVisibility

DIAGNOSTIC_TABLES = {
    "diagnostic_model_sets",
    "diagnostic_model_set_members",
    "hint_curve_runs",
    "hint_curve_points",
    "hint_curve_point_evidence",
    "hint_curve_summaries",
    "failure_attribution_runs",
    "failure_attributions",
    "discrimination_runs",
    "discrimination_results",
    "discrimination_evidence",
    "gate_history",
    "gate_history_rungs",
    "gate_history_trials",
}


async def _task(session, *, name: str, digest: str) -> Task:
    task = Task(
        org="acme",
        name=name,
        version=1,
        digest=digest,
        contributor_id="dev-contributor",
        title=name,
        domain="office",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()
    await session.refresh(task)
    return task


async def _hint_curve(session, task: Task, *, score: float = 0.0) -> None:
    model = Model(name="diagnostic-model", provider="test")
    model_set = DiagnosticModelSet(name=f"set-{task.name}", version=1, n_members=1)
    session.add_all([model, model_set])
    await session.flush()

    member = DiagnosticModelSetMember(
        model_set_id=model_set.model_set_id, model_id=model.model_id, ordinal=0
    )
    run = HintCurveRun(
        digest=task.digest,
        task_id=task.task_id,
        model_set_id=model_set.model_set_id,
        n_points=1,
        n_summaries=1,
    )
    session.add_all([member, run])
    await session.flush()
    trials = [
        Trial(
            trial_id=uuid4(),
            trial_name=f"{task.name}-trial-{index}",
            task_id=task.task_id,
            task_name=f"{task.org}/{task.name}",
            task_digest=task.digest,
            agent_name="nop",
            model_id=model.model_id,
            model_name=model.name,
            model_provider=model.provider,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
        for index in range(3)
    ]
    point = HintCurvePoint(
        run_id=run.run_id,
        member_id=member.member_id,
        agent_name="nop",
        rung=HintRung.L0,
        n_runs=3,
        aggregate_score=score,
        aggregation_method="mean",
    )
    summary = HintCurveSummary(
        run_id=run.run_id,
        member_id=member.member_id,
        curve_shape=HintCurveShape.FLAT_FLOOR,
        rung_at_first_pass=None,
        cross_agent_variance_l2=0.0,
    )
    session.add_all([*trials, point, summary])
    await session.flush()
    session.add_all(
        [
            HintCurvePointEvidence(
                run_id=run.run_id,
                point_id=point.point_id,
                trial_id=trial.trial_id,
                score=score,
            )
            for trial in trials
        ]
    )
    await session.flush()


async def _gate_job(session, task: Task, rung: GateRung) -> JobSubmission:
    submission = JobSubmission(harbor_job_config={})
    session.add(submission)
    await session.flush()
    session.add_all(
        [
            ValidityGateRun(
                job_id=submission.job_id,
                task_id=task.task_id,
                digest=task.digest,
                rung=rung,
            ),
            Job(job_id=submission.job_id, harbor_payload={}),
        ]
    )
    await session.flush()
    return submission


async def test_diagnostics_schema_is_fully_normalized(session) -> None:
    tables = set(
        await session.scalars(
            sa.text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
    )
    assert tables >= DIAGNOSTIC_TABLES

    denormalized = list(
        await session.execute(
            sa.text(
                "SELECT table_name, column_name, data_type "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' "
                "AND table_name = ANY(:tables) "
                "AND (data_type IN ('json', 'jsonb', 'ARRAY') "
                "OR udt_name LIKE '\\_%')"
            ),
            {"tables": sorted(DIAGNOSTIC_TABLES)},
        )
    )
    assert denormalized == []

    indexes = set(
        await session.scalars(
            sa.text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
        )
    )
    assert {
        "ix_diagnostic_model_set_members_model_id",
        "ix_hint_curve_points_member_id",
        "ix_hint_curve_point_evidence_trial_id",
        "ix_hint_curve_summaries_member_id",
        "ix_discrimination_evidence_trial_id",
        "ix_discrimination_evidence_member_id",
        "ix_gate_history_trials_trial_id",
    } <= indexes


async def test_not_measured_is_distinguishable_from_zero(
    session, users, client
) -> None:
    task = await _task(session, name="zero", digest="sha256:" + "a" * 64)

    empty = await client.get(
        f"/tasks/{task.task_id}/diagnostics", headers=as_user("dev-contributor")
    )
    assert empty.status_code == 200
    assert empty.json()["hint_curve"] == {"status": "not_measured"}
    for section in (
        "failure_attribution",
        "calibration",
        "discrimination",
        "gate_history",
    ):
        assert empty.json()[section] == {"status": "not_measured"}

    await _hint_curve(session, task, score=0.0)
    measured = await client.get(
        f"/tasks/{task.task_id}/diagnostics", headers=as_user("dev-contributor")
    )
    assert measured.status_code == 200
    body = measured.json()
    assert body["schema_version"] == "diagnostics/v1"
    assert body["hint_curve"]["status"] == "measured"
    assert body["hint_curve"]["runs"][0]["points"][0]["aggregate_score"] == 0.0


async def test_gate_history_exposes_only_categorical_diagnostics(
    session, users, client, api_app
) -> None:
    task = await _task(session, name="safe-gate-history", digest="sha256:" + "91" * 32)
    job = await _gate_job(session, task, GateRung.NOP)
    secret = "sk-private-diagnostic-value"
    history = GateHistory(
        digest=task.digest,
        task_id=task.task_id,
        checked_at=datetime.now(UTC),
        outcome=GateOutcome.VOID,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        quality_check_notes=(
            f"missing required file: instruction.md; /private/{secret}/reference.txt"
        ),
        gate_error=GateError.VERIFIER_FAILED,
        gate_error_detail=f"provider failure exposed {secret}",
        n_rungs=1,
    )
    session.add(history)
    await session.flush()
    session.add(
        GateHistoryRung(
            history_id=history.history_id,
            rung=GateRung.NOP,
            job_id=job.job_id,
            reward=0.0,
            exceptions=1,
            gate_error=GateError.VERIFIER_FAILED,
            gate_error_detail=f"runner failure exposed {secret}",
            n_trials=0,
        )
    )
    await session.flush()

    response = await client.get(
        f"/tasks/{task.task_id}/diagnostics", headers=as_user("dev-contributor")
    )
    assert response.status_code == 200
    body = response.json()
    entry = body["gate_history"]["entries"][0]
    assert entry["schema_diagnostics"] == ["missing_instruction"]
    assert entry["gate_error"] == "verifier_failed"
    assert entry["rungs"][0]["gate_error"] == "verifier_failed"
    assert secret not in repr(body)
    assert {"gate_error_detail", "quality_check_notes"}.isdisjoint(entry)
    assert "gate_error_detail" not in entry["rungs"][0]

    schemas = api_app.openapi()["components"]["schemas"]
    entry_properties = schemas["GateHistoryEntryRead"]["properties"]
    rung_properties = schemas["GateHistoryRungRead"]["properties"]
    assert {"gate_error_detail", "quality_check_notes"}.isdisjoint(entry_properties)
    assert "gate_error_detail" not in rung_properties
    assert entry_properties["schema_diagnostics"]["items"] == {
        "$ref": "#/components/schemas/GateSchemaDiagnostic"
    }


async def test_task_diagnostics_exclude_draft_history_with_the_same_digest(
    session, users, client
) -> None:
    """A shared Harbor digest does not make two gate subjects interchangeable."""
    digest = "sha256:" + "92" * 32
    task = await _task(session, name="immutable-subject", digest=digest)
    draft_id, revision_id = uuid4(), uuid4()
    session.add_all(
        [
            TaskDraft(
                draft_id=draft_id,
                contributor_id="dev-contributor",
                org="acme",
                name="draft-subject",
                base_task_id=None,
                current_revision_id=revision_id,
            ),
            DraftRevision(
                revision_id=revision_id,
                draft_id=draft_id,
                parent_revision_id=None,
                sequence=1,
                manifest_digest="sha256:" + "93" * 32,
                harbor_digest=digest,
                created_by="dev-contributor",
            ),
        ]
    )
    await session.flush()
    session.add(
        GateHistory(
            digest=digest,
            task_id=None,
            draft_revision_id=revision_id,
            checked_at=datetime.now(UTC),
            outcome=GateOutcome.NOP_POSITIVE,
            canary_present=True,
            schema_valid=True,
            quality_check_passed=True,
            n_rungs=1,
        )
    )
    await session.flush()

    response = await client.get(
        f"/tasks/{task.task_id}/diagnostics",
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 200
    assert response.json()["gate_history"] == {"status": "not_measured"}


async def test_diagnostics_join_by_digest_not_name(session, users, client) -> None:
    first = await _task(session, name="versioned", digest="sha256:" + "b" * 64)
    second = Task(
        org=first.org,
        name=first.name,
        version=2,
        digest="sha256:" + "c" * 64,
        contributor_id=first.contributor_id,
        title=first.title,
        domain=first.domain,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(second)
    await session.flush()
    await _hint_curve(session, first, score=0.25)

    old = await client.get(
        f"/tasks/{first.task_id}/diagnostics", headers=as_user("dev-contributor")
    )
    revised = await client.get(
        f"/tasks/{second.task_id}/diagnostics", headers=as_user("dev-contributor")
    )

    assert old.json()["digest"] == first.digest
    assert old.json()["hint_curve"]["status"] == "measured"
    assert revised.json()["digest"] == second.digest
    assert revised.json()["hint_curve"] == {"status": "not_measured"}


async def test_diagnostics_visibility_matches_the_exact_task(
    session, users, client
) -> None:
    task = await _task(session, name="private", digest="sha256:" + "7" * 64)
    response = await client.get(
        f"/tasks/{task.task_id}/diagnostics", headers=as_user("dev-reviewer")
    )
    assert response.status_code == 404


async def test_export_is_versioned_and_byte_deterministic(session, users) -> None:
    task = await _task(session, name="export", digest="sha256:" + "8" * 64)
    await _hint_curve(session, task, score=0.0)

    first = export_diagnostics_json(await read_diagnostics(session, task))
    second = export_diagnostics_json(await read_diagnostics(session, task))

    assert first == second
    assert first.startswith(b'{"calibration":')
    assert b'"schema_version":"diagnostics/v1"' in first
    assert b'"aggregate_score":0.0' in first


async def test_model_set_can_intern_a_model_before_any_trial(session, users) -> None:
    first = await get_or_create_model(session, provider="provider", name="new-model")
    second = await get_or_create_model(session, provider="provider", name="new-model")
    await session.flush()

    assert first.model_id == second.model_id
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Model)
            .where(Model.provider == "provider", Model.name == "new-model")
        )
        == 1
    )


async def test_model_interning_converges_across_concurrent_transactions(
    engine, users
) -> None:
    provider = f"concurrent-{uuid4()}"
    name = "same-model"
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def intern() -> Model:
        async with factory() as independent, independent.begin():
            return await get_or_create_model(independent, provider=provider, name=name)

    try:
        first, second = await asyncio.gather(intern(), intern())
        assert first.model_id == second.model_id
    finally:
        async with factory() as cleanup, cleanup.begin():
            await cleanup.execute(
                sa.delete(Model).where(Model.provider == provider, Model.name == name)
            )


async def test_gate_history_parent_and_evidence_are_append_only(session, users) -> None:
    task = await _task(session, name="gate", digest="sha256:" + "d" * 64)
    nop_job = await _gate_job(session, task, GateRung.NOP)
    oracle_job = await _gate_job(session, task, GateRung.ORACLE)
    history = GateHistory(
        digest=task.digest,
        task_id=task.task_id,
        checked_at=datetime.now(UTC),
        outcome=GateOutcome.NOP_POSITIVE,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=2,
    )
    session.add(history)
    await session.flush()
    rung = GateHistoryRung(
        history_id=history.history_id,
        rung=GateRung.NOP,
        job_id=nop_job.job_id,
        reward=0.5,
        exceptions=0,
        n_trials=1,
    )
    trial = Trial(
        trial_id=uuid4(),
        trial_name="gate-evidence",
        task_id=task.task_id,
        task_name="acme/gate",
        task_digest=task.digest,
        job_id=nop_job.job_id,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add_all([rung, trial])
    await session.flush()
    child = GateHistoryTrial(
        history_rung_id=rung.history_rung_id, trial_id=trial.trial_id
    )
    session.add(child)
    session.add(
        GateHistoryRung(
            history_id=history.history_id,
            rung=GateRung.ORACLE,
            job_id=oracle_job.job_id,
            reward=1.0,
            exceptions=0,
            n_trials=0,
        )
    )
    await session.flush()

    for row, field, value in (
        (history, "quality_check_passed", False),
        (rung, "reward", 0.0),
        (child, "trial_id", uuid4()),
    ):
        savepoint = await session.begin_nested()
        setattr(row, field, value)
        with pytest.raises((IntegrityError, DBAPIError), match="append-only"):
            await session.flush()
        await savepoint.rollback()


async def test_gate_history_timestamp_is_not_a_snapshot_identity(
    session, users
) -> None:
    task = await _task(session, name="gate-identity", digest="sha256:" + "f" * 64)
    checked_at = datetime.now(UTC)
    values = dict(
        digest=task.digest,
        task_id=task.task_id,
        checked_at=checked_at,
        outcome=GateOutcome.PASSING,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=1,
    )
    first = GateHistory(**values)
    session.add(first)
    await session.flush()
    savepoint = await session.begin_nested()
    second = GateHistory(**values)
    session.add(second)
    await session.flush()
    assert second.history_id != first.history_id
    await savepoint.rollback()


async def test_hint_curve_point_requires_exact_trial_evidence(session, users) -> None:
    task = await _task(session, name="evidence", digest="sha256:" + "e" * 64)
    model = Model(name="evidence-model", provider="test")
    model_set = DiagnosticModelSet(name="evidence-set", version=1, n_members=1)
    session.add_all([model, model_set])
    await session.flush()
    member = DiagnosticModelSetMember(
        model_set_id=model_set.model_set_id, model_id=model.model_id, ordinal=0
    )
    run = HintCurveRun(
        digest=task.digest,
        task_id=task.task_id,
        model_set_id=model_set.model_set_id,
        n_points=1,
        n_summaries=1,
    )
    session.add_all([member, run])
    await session.flush()
    point = HintCurvePoint(
        run_id=run.run_id,
        member_id=member.member_id,
        agent_name="nop",
        rung=HintRung.L0,
        n_runs=3,
        aggregate_score=0.0,
        aggregation_method="mean",
    )
    summary = HintCurveSummary(
        run_id=run.run_id,
        member_id=member.member_id,
        curve_shape=HintCurveShape.FLAT_FLOOR,
        rung_at_first_pass=None,
        cross_agent_variance_l2=0.0,
    )
    session.add_all([point, summary])
    await session.flush()

    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="evidence count"):
        await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await savepoint.rollback()


async def test_hint_curve_evidence_cannot_cross_model_set_or_task(
    session, users
) -> None:
    first = await _task(session, name="evidence-a", digest="sha256:" + "1" * 64)
    second = await _task(session, name="evidence-b", digest="sha256:" + "2" * 64)
    models = [Model(name=f"model-{index}", provider="test") for index in (1, 2)]
    sets = [
        DiagnosticModelSet(name=f"set-{index}", version=1, n_members=1)
        for index in (1, 2)
    ]
    session.add_all([*models, *sets])
    await session.flush()
    members = [
        DiagnosticModelSetMember(
            model_set_id=model_set.model_set_id,
            model_id=model.model_id,
            ordinal=0,
        )
        for model_set, model in zip(sets, models, strict=True)
    ]
    run = HintCurveRun(
        digest=first.digest,
        task_id=first.task_id,
        model_set_id=sets[0].model_set_id,
        n_points=1,
        n_summaries=1,
    )
    wrong_trial = Trial(
        trial_id=uuid4(),
        trial_name="wrong-evidence",
        task_id=second.task_id,
        task_name="acme/evidence-b",
        task_digest=second.digest,
        agent_name="nop",
        model_id=models[1].model_id,
        model_name=models[1].name,
        model_provider=models[1].provider,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add_all([*members, run, wrong_trial])
    await session.flush()

    savepoint = await session.begin_nested()
    point = HintCurvePoint(
        run_id=run.run_id,
        member_id=members[1].member_id,
        agent_name="nop",
        rung=HintRung.L0,
        n_runs=3,
        aggregate_score=0.0,
        aggregation_method="mean",
    )
    session.add(point)
    with pytest.raises((IntegrityError, DBAPIError), match="model set"):
        await session.flush()
    await savepoint.rollback()

    savepoint = await session.begin_nested()
    point = HintCurvePoint(
        run_id=run.run_id,
        member_id=members[0].member_id,
        agent_name="nop",
        rung=HintRung.L0,
        n_runs=3,
        aggregate_score=0.0,
        aggregation_method="mean",
    )
    session.add(point)
    await session.flush()
    session.add(
        HintCurvePointEvidence(
            run_id=run.run_id,
            point_id=point.point_id,
            trial_id=wrong_trial.trial_id,
            score=0.0,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="task digest"):
        await session.flush()
    await savepoint.rollback()


async def test_gate_history_trial_is_exact_and_append_only(session, users) -> None:
    first = await _task(session, name="gate-a", digest="sha256:" + "3" * 64)
    second = await _task(session, name="gate-b", digest="sha256:" + "4" * 64)
    nop_job = await _gate_job(session, first, GateRung.NOP)
    history = GateHistory(
        digest=first.digest,
        task_id=first.task_id,
        checked_at=datetime.now(UTC),
        outcome=GateOutcome.PASSING,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=1,
    )
    wrong_trial = Trial(
        trial_id=uuid4(),
        trial_name="wrong-gate-trial",
        task_id=second.task_id,
        task_name="acme/gate-b",
        task_digest=second.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add_all([history, wrong_trial])
    await session.flush()
    rung = GateHistoryRung(
        history_id=history.history_id,
        rung=GateRung.NOP,
        job_id=nop_job.job_id,
        reward=0.0,
        exceptions=0,
        n_trials=1,
    )
    session.add(rung)
    await session.flush()

    savepoint = await session.begin_nested()
    session.add(
        GateHistoryTrial(
            history_rung_id=rung.history_rung_id, trial_id=wrong_trial.trial_id
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="task digest"):
        await session.flush()
    await savepoint.rollback()


async def test_failure_attribution_trial_belongs_to_run_model_set(
    session, users
) -> None:
    task = await _task(session, name="failure", digest="sha256:" + "5" * 64)
    included = Model(name="included", provider="test")
    excluded = Model(name="excluded", provider="test")
    model_set = DiagnosticModelSet(name="failure-set", version=1, n_members=1)
    session.add_all([included, excluded, model_set])
    await session.flush()
    member = DiagnosticModelSetMember(
        model_set_id=model_set.model_set_id, model_id=included.model_id, ordinal=0
    )
    trial = Trial(
        trial_id=uuid4(),
        trial_name="excluded-trial",
        task_id=task.task_id,
        task_name="acme/failure",
        task_digest=task.digest,
        agent_name="agent",
        model_id=excluded.model_id,
        model_name=excluded.name,
        model_provider=excluded.provider,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    run = FailureAttributionRun(
        digest=task.digest,
        task_id=task.task_id,
        model_set_id=model_set.model_set_id,
        aggregation_method="agreement_rate",
        n_attributions=1,
    )
    session.add_all([member, trial, run])
    await session.flush()

    savepoint = await session.begin_nested()
    session.add(
        FailureAttribution(
            run_id=run.run_id,
            trial_id=trial.trial_id,
            bucket=FailureAttributionBucket.AGENT,
            mode="agent_error",
            reasoning="The excluded model failed.",
            cross_model_agreement=0.5,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="model set"):
        await session.flush()
    await savepoint.rollback()


async def test_measured_discrimination_requires_normalized_evidence(
    session, users
) -> None:
    task = await _task(session, name="discrimination", digest="sha256:" + "6" * 64)
    model = Model(name="discrimination-model", provider="test")
    model_set = DiagnosticModelSet(name="discrimination-set", version=1, n_members=1)
    session.add_all([model, model_set])
    await session.flush()
    member = DiagnosticModelSetMember(
        model_set_id=model_set.model_set_id, model_id=model.model_id, ordinal=0
    )
    run = DiscriminationRun(
        digest=task.digest,
        task_id=task.task_id,
        model_set_id=model_set.model_set_id,
        aggregation_method="criterion_split_rate",
    )
    session.add_all([member, run])
    await session.flush()
    session.add(
        DiscriminationResult(
            run_id=run.run_id,
            status=MeasurementStatus.MEASURED,
            value=0.0,
            n_evidence=1,
        )
    )
    await session.flush()

    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="evidence"):
        await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await savepoint.rollback()


async def test_completed_diagnostics_freeze_identity_and_cardinality(
    session, users
) -> None:
    task = await _task(session, name="sealed", digest="sha256:" + "9" * 64)
    await _hint_curve(session, task)
    extra_model = Model(name="other-model", provider="test")
    session.add(extra_model)
    await session.flush()
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))

    run = await session.scalar(
        sa.select(HintCurveRun).where(HintCurveRun.digest == task.digest)
    )
    evidence = await session.scalar(sa.select(HintCurvePointEvidence))
    assert run is not None and evidence is not None
    trial = await session.get(Trial, evidence.trial_id)
    member = await session.scalar(
        sa.select(DiagnosticModelSetMember).where(
            DiagnosticModelSetMember.model_set_id == run.model_set_id
        )
    )
    assert trial is not None and member is not None

    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="member count"):
        session.add(
            DiagnosticModelSetMember(
                model_set_id=run.model_set_id,
                model_id=extra_model.model_id,
                ordinal=1,
            )
        )
        await session.flush()
    await savepoint.rollback()

    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="trial identity"):
        await session.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial.trial_id)
            .values(agent_name="different-agent")
        )
    await savepoint.rollback()

    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="model identity"):
        await session.execute(
            sa.update(Model)
            .where(Model.model_id == member.model_id)
            .values(provider="different-provider")
        )
    await savepoint.rollback()


async def test_hint_evidence_requires_exact_agent_and_summary_member(
    session, users
) -> None:
    task = await _task(session, name="hint-binding", digest="sha256:" + "0" * 64)
    included = Model(name="hint-included", provider="test")
    excluded = Model(name="hint-excluded", provider="test")
    model_set = DiagnosticModelSet(name="hint-binding-set", version=1, n_members=1)
    session.add_all([included, excluded, model_set])
    await session.flush()
    member = DiagnosticModelSetMember(
        model_set_id=model_set.model_set_id, model_id=included.model_id, ordinal=0
    )
    run = HintCurveRun(
        digest=task.digest,
        task_id=task.task_id,
        model_set_id=model_set.model_set_id,
        n_points=1,
        n_summaries=1,
    )
    trial = Trial(
        trial_id=uuid4(),
        trial_name="wrong-agent",
        task_id=task.task_id,
        task_name="acme/hint-binding",
        task_digest=task.digest,
        agent_name="other-agent",
        model_id=included.model_id,
        model_name=included.name,
        model_provider=included.provider,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add_all([member, run, trial])
    await session.flush()
    point = HintCurvePoint(
        run_id=run.run_id,
        member_id=member.member_id,
        agent_name="nop",
        rung=HintRung.L0,
        n_runs=3,
        aggregate_score=0.0,
        aggregation_method="mean",
    )
    session.add(point)
    await session.flush()

    savepoint = await session.begin_nested()
    session.add(
        HintCurvePointEvidence(
            run_id=run.run_id,
            point_id=point.point_id,
            trial_id=trial.trial_id,
            score=0.0,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="task digest or model set"):
        await session.flush()
    await savepoint.rollback()

    wrong_set = DiagnosticModelSet(name="wrong-summary-set", version=1, n_members=1)
    session.add(wrong_set)
    await session.flush()
    wrong_member = DiagnosticModelSetMember(
        model_set_id=wrong_set.model_set_id, model_id=excluded.model_id, ordinal=0
    )
    session.add(wrong_member)
    await session.flush()
    savepoint = await session.begin_nested()
    session.add(
        HintCurveSummary(
            run_id=run.run_id,
            member_id=wrong_member.member_id,
            curve_shape=HintCurveShape.FLAT_FLOOR,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="summary member"):
        await session.flush()
    await savepoint.rollback()


async def test_one_trial_cannot_evidence_two_hint_rungs(session, users) -> None:
    task = await _task(session, name="hint-trial-once", digest="sha256:" + "01" * 32)
    await _hint_curve(session, task)
    run = await session.scalar(
        sa.select(HintCurveRun).where(HintCurveRun.digest == task.digest)
    )
    first_evidence = await session.scalar(
        sa.select(HintCurvePointEvidence).order_by(HintCurvePointEvidence.trial_id)
    )
    first_point = await session.scalar(sa.select(HintCurvePoint))
    assert run is not None and first_evidence is not None and first_point is not None

    savepoint = await session.begin_nested()
    second_point = HintCurvePoint(
        run_id=run.run_id,
        member_id=first_point.member_id,
        agent_name=first_point.agent_name,
        rung=HintRung.L1,
        n_runs=3,
        aggregate_score=0.0,
        aggregation_method="mean",
    )
    session.add(second_point)
    await session.flush()
    session.add(
        HintCurvePointEvidence(
            run_id=run.run_id,
            point_id=second_point.point_id,
            trial_id=first_evidence.trial_id,
            score=0.0,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="duplicate key"):
        await session.flush()
    await savepoint.rollback()


async def test_gate_history_binds_exact_gate_job_trial_and_outcome(
    session, users
) -> None:
    task = await _task(session, name="gate-bind", digest="sha256:" + "a1" * 32)
    other = await _task(session, name="gate-other", digest="sha256:" + "a2" * 32)
    wrong_job = await _gate_job(session, other, GateRung.NOP)
    history = GateHistory(
        digest=task.digest,
        task_id=task.task_id,
        checked_at=datetime.now(UTC),
        outcome=GateOutcome.PASSING,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=2,
    )
    session.add(history)
    await session.flush()
    savepoint = await session.begin_nested()
    session.add(
        GateHistoryRung(
            history_id=history.history_id,
            rung=GateRung.NOP,
            job_id=wrong_job.job_id,
            reward=0.0,
            exceptions=0,
            n_trials=0,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="exact gate run"):
        await session.flush()
    await savepoint.rollback()

    nop_job = await _gate_job(session, task, GateRung.NOP)
    oracle_job = await _gate_job(session, task, GateRung.ORACLE)
    session.add_all(
        [
            GateHistoryRung(
                history_id=history.history_id,
                rung=GateRung.NOP,
                job_id=nop_job.job_id,
                reward=0.0,
                exceptions=0,
                n_trials=0,
            ),
            GateHistoryRung(
                history_id=history.history_id,
                rung=GateRung.ORACLE,
                job_id=oracle_job.job_id,
                reward=1.0,
                exceptions=0,
                n_trials=0,
            ),
        ]
    )
    await session.flush()
    nop_rung = await session.scalar(
        sa.select(GateHistoryRung).where(
            GateHistoryRung.history_id == history.history_id,
            GateHistoryRung.rung == GateRung.NOP,
        )
    )
    assert nop_rung is not None
    unrelated_job = await _gate_job(session, task, GateRung.NOP)
    unrelated_trial = Trial(
        trial_id=uuid4(),
        trial_name="wrong-gate-job",
        task_id=task.task_id,
        task_name="acme/gate-bind",
        task_digest=task.digest,
        agent_name="nop",
        job_id=unrelated_job.job_id,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(unrelated_trial)
    await session.flush()
    savepoint = await session.begin_nested()
    session.add(
        GateHistoryTrial(
            history_rung_id=nop_rung.history_rung_id,
            trial_id=unrelated_trial.trial_id,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="job mismatch"):
        await session.flush()
    await savepoint.rollback()
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))

    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="gate trial count"):
        trial = Trial(
            trial_id=uuid4(),
            trial_name="post-hoc",
            task_id=task.task_id,
            task_name="acme/gate-bind",
            task_digest=task.digest,
            agent_name="nop",
            job_id=nop_job.job_id,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
        session.add(trial)
        await session.flush()
        session.add(
            GateHistoryTrial(
                history_rung_id=nop_rung.history_rung_id,
                trial_id=trial.trial_id,
            )
        )
        await session.flush()
    await savepoint.rollback()


async def test_gate_history_rejects_stored_outcome_contradiction(
    session, users
) -> None:
    task = await _task(session, name="gate-outcome", digest="sha256:" + "aa" * 32)
    nop_job = await _gate_job(session, task, GateRung.NOP)
    oracle_job = await _gate_job(session, task, GateRung.ORACLE)
    history = GateHistory(
        digest=task.digest,
        task_id=task.task_id,
        checked_at=datetime.now(UTC),
        outcome=GateOutcome.CHECKS_FAILED,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=2,
    )
    session.add(history)
    await session.flush()
    session.add_all(
        [
            GateHistoryRung(
                history_id=history.history_id,
                rung=GateRung.NOP,
                job_id=nop_job.job_id,
                reward=0.0,
                exceptions=0,
                n_trials=0,
            ),
            GateHistoryRung(
                history_id=history.history_id,
                rung=GateRung.ORACLE,
                job_id=oracle_job.job_id,
                reward=1.0,
                exceptions=0,
                n_trials=0,
            ),
        ]
    )
    await session.flush()
    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="contradicts evidence"):
        await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await savepoint.rollback()


async def test_gate_history_rung_error_requires_parent_error(session, users) -> None:
    savepoint = await session.begin_nested()
    task = await _task(session, name="gate-rung-error", digest="sha256:" + "ab" * 32)
    nop_job = await _gate_job(session, task, GateRung.NOP)
    oracle_job = await _gate_job(session, task, GateRung.ORACLE)
    history = GateHistory(
        digest=task.digest,
        task_id=task.task_id,
        checked_at=datetime.now(UTC),
        outcome=GateOutcome.PASSING,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=2,
    )
    session.add(history)
    await session.flush()
    session.add_all(
        [
            GateHistoryRung(
                history_id=history.history_id,
                rung=GateRung.NOP,
                job_id=nop_job.job_id,
                reward=0.0,
                exceptions=0,
                gate_error=GateError.VERIFIER_FAILED,
                n_trials=0,
            ),
            GateHistoryRung(
                history_id=history.history_id,
                rung=GateRung.ORACLE,
                job_id=oracle_job.job_id,
                reward=1.0,
                exceptions=0,
                n_trials=0,
            ),
        ]
    )
    await session.flush()
    with pytest.raises((IntegrityError, DBAPIError), match="requires parent"):
        await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await savepoint.rollback()


@pytest.mark.parametrize(
    (
        "outcome",
        "nop_reward",
        "oracle_reward",
        "nop_exceptions",
        "oracle_exceptions",
        "gate_error",
        "quality_ok",
    ),
    [
        (GateOutcome.VOID, 0.0, None, 1, None, None, True),
        (GateOutcome.NOP_POSITIVE, 0.5, None, 0, None, None, True),
        (GateOutcome.ORACLE_BELOW_ONE, 0.0, 0.5, 0, 0, None, True),
        (GateOutcome.CHECKS_FAILED, 0.0, 1.0, 0, 0, None, False),
        (GateOutcome.PASSING, 0.0, 1.0, 0, 0, None, True),
        (
            GateOutcome.VOID,
            0.0,
            1.0,
            0,
            0,
            GateError.VERIFIER_FAILED,
            True,
        ),
    ],
)
async def test_gate_history_matches_shared_outcome_semantics(
    session,
    users,
    outcome,
    nop_reward,
    oracle_reward,
    nop_exceptions,
    oracle_exceptions,
    gate_error,
    quality_ok,
) -> None:
    task = await _task(
        session,
        name=f"outcome-{outcome.value}-{uuid4().hex[:8]}",
        digest="sha256:" + uuid4().hex * 2,
    )
    rung_values = [(GateRung.NOP, nop_reward, nop_exceptions)]
    if oracle_reward is not None:
        rung_values.append((GateRung.ORACLE, oracle_reward, oracle_exceptions))
    history = GateHistory(
        digest=task.digest,
        task_id=task.task_id,
        checked_at=datetime.now(UTC),
        outcome=outcome,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=quality_ok,
        gate_error=gate_error,
        n_rungs=len(rung_values),
    )
    session.add(history)
    await session.flush()
    for rung, reward, exceptions in rung_values:
        job = await _gate_job(session, task, rung)
        session.add(
            GateHistoryRung(
                history_id=history.history_id,
                rung=rung,
                job_id=job.job_id,
                reward=reward,
                exceptions=exceptions,
                n_trials=0,
            )
        )
    await session.flush()
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))


async def test_referenced_validity_gate_run_identity_is_immutable(
    session, users
) -> None:
    task = await _task(session, name="gate-run-frozen", digest="sha256:" + "af" * 32)
    job = await _gate_job(session, task, GateRung.NOP)
    history = GateHistory(
        digest=task.digest,
        task_id=task.task_id,
        checked_at=datetime.now(UTC),
        outcome=GateOutcome.NOP_POSITIVE,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=1,
    )
    session.add(history)
    await session.flush()
    session.add(
        GateHistoryRung(
            history_id=history.history_id,
            rung=GateRung.NOP,
            job_id=job.job_id,
            reward=0.5,
            exceptions=0,
            n_trials=0,
        )
    )
    await session.flush()
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="gate run identity"):
        await session.execute(
            sa.update(ValidityGateRun)
            .where(ValidityGateRun.job_id == job.job_id)
            .values(rung=GateRung.ORACLE)
        )
    await savepoint.rollback()

    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="foreign key"):
        await session.execute(
            sa.delete(ValidityGateRun).where(ValidityGateRun.job_id == job.job_id)
        )
    await savepoint.rollback()


async def test_discrimination_run_requires_exactly_one_result(session, users) -> None:
    task = await _task(session, name="missing-result", digest="sha256:" + "b1" * 32)
    model = Model(name="missing-result-model", provider="test")
    model_set = DiagnosticModelSet(name="missing-result-set", version=1, n_members=1)
    session.add_all([model, model_set])
    await session.flush()
    session.add(
        DiagnosticModelSetMember(
            model_set_id=model_set.model_set_id, model_id=model.model_id, ordinal=0
        )
    )
    session.add(
        DiscriminationRun(
            digest=task.digest,
            task_id=task.task_id,
            model_set_id=model_set.model_set_id,
            aggregation_method="criterion_split_rate",
        )
    )
    await session.flush()
    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="exactly one result"):
        await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await savepoint.rollback()


async def test_discrimination_evidence_is_exactly_sealed_and_value_is_unbounded(
    session, users
) -> None:
    task = await _task(session, name="disc-sealed", digest="sha256:" + "b2" * 32)
    model = Model(name="disc-sealed-model", provider="test")
    model_set = DiagnosticModelSet(name="disc-sealed-set", version=1, n_members=1)
    session.add_all([model, model_set])
    await session.flush()
    member = DiagnosticModelSetMember(
        model_set_id=model_set.model_set_id, model_id=model.model_id, ordinal=0
    )
    run = DiscriminationRun(
        digest=task.digest,
        task_id=task.task_id,
        model_set_id=model_set.model_set_id,
        aggregation_method="future-metric",
    )
    trials = [
        Trial(
            trial_id=uuid4(),
            trial_name=f"disc-{index}",
            task_id=task.task_id,
            task_name="acme/disc-sealed",
            task_digest=task.digest,
            agent_name="agent",
            model_id=model.model_id,
            model_name=model.name,
            model_provider=model.provider,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
        for index in range(2)
    ]
    session.add_all([member, run, *trials])
    await session.flush()
    result = DiscriminationResult(
        run_id=run.run_id,
        status=MeasurementStatus.MEASURED,
        value=-2.5,
        n_evidence=1,
    )
    session.add(result)
    await session.flush()
    session.add(
        DiscriminationEvidence(
            result_id=result.result_id,
            trial_id=trials[0].trial_id,
            member_id=member.member_id,
            score=0.0,
        )
    )
    await session.flush()
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))

    savepoint = await session.begin_nested()
    session.add(
        DiscriminationEvidence(
            result_id=result.result_id,
            trial_id=trials[1].trial_id,
            member_id=member.member_id,
            score=1.0,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="evidence count"):
        await session.flush()
    await savepoint.rollback()


async def test_non_finite_diagnostic_scores_are_rejected(session, users) -> None:
    task = await _task(session, name="finite", digest="sha256:" + "c1" * 32)
    model = Model(name="finite-model", provider="test")
    model_set = DiagnosticModelSet(name="finite-set", version=1, n_members=1)
    session.add_all([model, model_set])
    await session.flush()
    member = DiagnosticModelSetMember(
        model_set_id=model_set.model_set_id, model_id=model.model_id, ordinal=0
    )
    run = HintCurveRun(
        digest=task.digest,
        task_id=task.task_id,
        model_set_id=model_set.model_set_id,
        n_points=1,
        n_summaries=1,
    )
    session.add_all([member, run])
    await session.flush()
    savepoint = await session.begin_nested()
    session.add(
        HintCurvePoint(
            run_id=run.run_id,
            member_id=member.member_id,
            agent_name="nop",
            rung=HintRung.L0,
            n_runs=3,
            aggregate_score=float("nan"),
            aggregation_method="mean",
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="aggregate_score_finite"):
        await session.flush()
    await savepoint.rollback()


async def test_calibration_is_bound_to_exact_task_digest(session, users) -> None:
    first = await _task(
        session, name="calibration-version", digest="sha256:" + "d0" * 32
    )
    revised = Task(
        org=first.org,
        name=first.name,
        version=2,
        digest="sha256:" + "d3" * 32,
        contributor_id=first.contributor_id,
        title=first.title,
        domain=first.domain,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(revised)
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        trial_name="calibration-version",
        task_id=first.task_id,
        task_name="acme/calibration-version",
        task_digest=first.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    grade = GtGrade(
        trial_id=trial.trial_id,
        criterion_id="criterion",
        score=1.0,
        is_binary=True,
        grader_id="dev-reviewer",
    )
    session.add(grade)
    await session.flush()
    point = CalibrationPoint(
        trial_id=trial.trial_id,
        gt_grade_id=grade.grade_id,
        criterion_id=grade.criterion_id,
        judge_score=1.0,
        gt_score=grade.score,
        task_id=first.task_id,
        task_digest=first.digest,
    )
    summary = CalibrationSummary(
        criterion_id=grade.criterion_id,
        window_start=datetime.now(UTC) - timedelta(days=1),
        window_end=datetime.now(UTC),
        n_points=1,
        agreement_rate=1.0,
        task_id=first.task_id,
        task_digest=first.digest,
    )
    session.add_all([point, summary])
    await session.flush()

    first_read = await read_diagnostics(session, first)
    revised_read = await read_diagnostics(session, revised)
    assert first_read.calibration.status == "measured"
    assert revised_read.calibration.status == "not_measured"

    savepoint = await session.begin_nested()
    with pytest.raises((IntegrityError, DBAPIError), match="summary identity"):
        await session.execute(
            sa.update(CalibrationSummary)
            .where(CalibrationSummary.summary_id == summary.summary_id)
            .values(task_id=revised.task_id, task_digest=revised.digest)
        )
    await savepoint.rollback()


async def test_calibration_rejects_cross_task_evidence(session, users) -> None:
    requested = await _task(session, name="calibration-a", digest="sha256:" + "d1" * 32)
    actual = await _task(session, name="calibration-b", digest="sha256:" + "d2" * 32)
    trial = Trial(
        trial_id=uuid4(),
        trial_name="calibration-cross-task",
        task_id=actual.task_id,
        task_name="acme/calibration-b",
        task_digest=actual.digest,
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    grade = GtGrade(
        trial_id=trial.trial_id,
        criterion_id="criterion",
        score=1.0,
        is_binary=True,
        grader_id="dev-reviewer",
    )
    session.add(grade)
    await session.flush()
    savepoint = await session.begin_nested()
    session.add(
        CalibrationPoint(
            trial_id=trial.trial_id,
            gt_grade_id=grade.grade_id,
            criterion_id=grade.criterion_id,
            judge_score=1.0,
            gt_score=1.0,
            task_id=requested.task_id,
            task_digest=requested.digest,
        )
    )
    with pytest.raises((IntegrityError, DBAPIError), match="calibration evidence"):
        await session.flush()
    await savepoint.rollback()


async def test_unbound_calibration_does_not_block_later_trial_identity_resolution(
    session, users
) -> None:
    task = await _task(
        session, name="calibration-enrichment", digest="sha256:" + "d6" * 32
    )
    trial = Trial(
        trial_id=uuid4(),
        trial_name="calibration-enrichment",
        task_name="acme/calibration-enrichment",
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    grade = GtGrade(
        trial_id=trial.trial_id,
        criterion_id="criterion",
        score=1.0,
        is_binary=True,
        grader_id="dev-reviewer",
    )
    session.add(grade)
    await session.flush()
    session.add(
        CalibrationPoint(
            trial_id=trial.trial_id,
            gt_grade_id=grade.grade_id,
            criterion_id=grade.criterion_id,
            judge_score=1.0,
            gt_score=grade.score,
        )
    )
    await session.flush()

    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == trial.trial_id)
        .values(task_id=task.task_id, task_digest=task.digest)
    )
    await session.flush()


async def test_calibration_read_ignores_a_different_digest_for_the_same_id(
    session, users
) -> None:
    """The reader compares like-for-like identities even for legacy corruption."""
    requested = await _task(
        session, name="calibration-requested", digest="sha256:" + "d4" * 32
    )
    other = await _task(session, name="calibration-other", digest="sha256:" + "d5" * 32)
    summary_id = uuid4()
    await session.execute(
        sa.text(
            "ALTER TABLE calibration_summaries DISABLE TRIGGER "
            "trg_calibration_summaries_exact_task"
        )
    )
    try:
        await session.execute(
            sa.text(
                "INSERT INTO calibration_summaries "
                "(summary_id, criterion_id, window_start, window_end, n_points, "
                "task_id, task_digest) VALUES "
                "(:summary_id, 'legacy', now() - interval '1 day', now(), 0, "
                ":task_id, :digest)"
            ),
            {
                "summary_id": summary_id,
                "task_id": requested.task_id,
                "digest": other.digest,
            },
        )
        result = await read_diagnostics(session, requested)
        assert result.calibration.status == "not_measured"
    finally:
        await session.execute(
            sa.text("DELETE FROM calibration_summaries WHERE summary_id = :summary_id"),
            {"summary_id": summary_id},
        )
        await session.execute(
            sa.text(
                "ALTER TABLE calibration_summaries ENABLE TRIGGER "
                "trg_calibration_summaries_exact_task"
            )
        )
