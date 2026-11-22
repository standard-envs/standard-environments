"""Stored Claude Code soft refusals (56 on 2026-11-16) keep the fallback model's grade
until the soft-refusal pass records them as Harbor does: 0 under the requested model."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Job, JobSubmission, Trial, TrialReward
from ge_api.services.run_outputs import JobOutputReference, StoredTree
from ge_api.services.soft_refusal_backfill import (
    REPAIR_KEY,
    backfill_soft_refusals,
    refusal_readers,
)
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus

#: Trial a286085d's stored grade: the fallback model's, on six dimensions.
_GRADE = {
    "reward": 0.5555555555555555,
    "tool_score": 1.0,
    "optional_f1": 0.0,
    "format_error": 0,
    "positional_f1": 0.6666666666666666,
    "upstream_reward": 0.0,
}
#: The CLI's event in a286085d's retained `agent/claude-code.txt`.
_FALLBACK = {
    "type": "system",
    "subtype": "model_refusal_fallback",
    "trigger": "refusal",
    "direction": "retry",
    "api_refusal_category": "cyber",
    "model": None,
    "fallback_model": "claude-sonnet-5",
}
_CONFIG = {
    "judge": {
        "model": "claude-haiku-5-5",
        "effort": "medium",
        "backend": "claude-code",
        "credential_source": "byo_api_key",
    },
    "harness": "claude-code",
    "model_name": "claude-sonnet-5",
    "environment": {"type": "docker", "source_build": False},
    "agent_options": {"reasoning_effort": "high"},
    "model_provider": "anthropic",
    "harness_version": "2.1.323",
    "reasoning_effort": "high",
    "credential_source": "byo_api_key",
}


async def _stored_trial(
    session, root: Path, *, refused: bool, stop: dict | None = None
) -> Trial:
    """A finished batch trial shaped as ingest stored a286085d, its stream on disk."""
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            harbor_job_config={},
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    name = "sha256-e1140f0a94a6d962e23fab9f2__qrAWHrn"
    finished = {
        "started_at": "2026-11-15T21:40:01Z",
        "finished_at": "2026-11-15T21:41:12Z",
    }
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=name,
        task_name="cybench/nmap-scan-001",
        agent_name="claude-code",
        agent_version="2.1.323",
        model_name="claude-sonnet-5-5",
        model_provider="anthropic",
        resolved_model_name="claude-sonnet-5",
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
        started_at=datetime(2026, 11, 15, 21, 40, tzinfo=UTC),
        finished_at=datetime(2026, 11, 15, 21, 41, 12, tzinfo=UTC),
        evaluation_config=_CONFIG,
        evaluation_config_digest=(
            "sha256:1fcdb0284375f35d2122e8ae86a31082d30f8c00a0aba51db9e75101d10d030e"
        ),
        harbor_payload={
            "trial_name": name,
            "task_name": "cybench/nmap-scan-001",
            "config": {
                "agent": {
                    "name": "claude-code",
                    "model_name": "anthropic/claude-sonnet-5-5",
                    "kwargs": {"version": "2.1.323", "reasoning_effort": "high"},
                }
            },
            "agent_info": {
                "name": "claude-code",
                "version": "2.1.323",
                "model_info": {"name": "claude-sonnet-5-5", "provider": "anthropic"},
            },
            "agent_execution": finished,
            "verifier": finished,
            "exception_info": None,
            "verifier_result": {"rewards": dict(_GRADE)},
            "_ge_evidence_authority": "batch_attested",
            **finished,
        },
    )
    session.add(trial)
    await session.flush()
    for dimension, value in _GRADE.items():
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension=dimension,
                value=float(value),
                status="scored",
            )
        )
    await session.flush()
    agent = root / "jobs" / str(job_id) / name / "agent"
    agent.mkdir(parents=True)
    events = [
        {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"},
        *([stop or _FALLBACK] if refused else []),
        {"type": "result", "subtype": "success", "is_error": False, "result": "nmap"},
    ]
    (agent / "claude-code.txt").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    return trial


def _resolver(root: Path, trials: dict[UUID, tuple[UUID | None, str]], *, stored: bool):
    """Each trial's tree (by its job id and name) on this host, or (*stored*) shipped
    to a bucket and read from its manifest, as the admin resolver reads a phase tree."""

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """The trial's artifacts, stored or on this host."""
        job_id, name = trials[trial_id]
        local = root / "jobs" / str(job_id) / name
        if not stored:
            return ResolvedTrialArtifacts(
                trial_id=trial_id,
                trial_dir=local,
                job_dir=root,
                agent_name="claude-code",
            )
        bucket = LocalFileStorage(root.parent / f"{root.name}-bucket")
        shipped = await bucket.put_dir_layered(root / "jobs")
        entries = decode_layer_manifest(
            await read_layer_manifest(bucket, shipped.digest)
        )
        return ResolvedTrialArtifacts(
            trial_id=trial_id,
            trial_dir=PurePosixPath(local.relative_to(root / "jobs").as_posix()),
            job_dir=PurePosixPath("."),
            agent_name="claude-code",
            tree=StoredTree(bucket, {entry.path: entry for entry in entries}),
            reference=JobOutputReference(None, bucket, shipped.digest),
        )

    return resolve


async def _rewards(session, trial_id: UUID) -> dict[str, tuple[float | None, str]]:
    """The trial's stored reward rows by dimension."""
    rows = await session.execute(
        sa.select(TrialReward.dimension, TrialReward.value, TrialReward.status).where(
            TrialReward.trial_id == trial_id
        )
    )
    return {dimension: (value, status) for dimension, value, status in rows}


@pytest.mark.parametrize("stored", [False, True])
async def test_a_stored_soft_refusal_scores_0_under_the_requested_model(
    session, users, tmp_path, stored
) -> None:
    """Red before: no such pass. The retained stream's fallback event, not the stored
    grade, decides; a dry run changes nothing and a second run finds nothing."""
    refused = await _stored_trial(session, tmp_path, refused=True)
    graded = await _stored_trial(session, tmp_path, refused=False)
    # The pass commits per trial, which expires these objects until a refresh.
    refused_id, graded_id = refused.trial_id, graded.trial_id
    resolve = _resolver(
        tmp_path,
        {t.trial_id: (t.job_id, t.trial_name) for t in (refused, graded)},
        stored=stored,
    )

    preview = await backfill_soft_refusals(session, resolve, dry_run=True)
    assert [
        (r.trial_id, r.filed_under, r.filed_after, r.reward_before)
        for r in preview.repaired
    ] == [(refused_id, "claude-sonnet-5", "claude-sonnet-5-5", _GRADE["reward"])]
    assert preview.failed_trial_ids == []
    await session.refresh(refused)
    assert REPAIR_KEY not in refused.harbor_payload
    assert refused.resolved_model_name == "claude-sonnet-5"
    assert len(await _rewards(session, refused_id)) == len(_GRADE)

    applied = await backfill_soft_refusals(session, resolve)
    assert [r.trial_id for r in applied.repaired] == [refused_id]
    assert applied.failed_trial_ids == []
    await session.refresh(refused)
    payload = refused.harbor_payload
    assert payload["exception_info"]["exception_type"] == "AgentSafetyRefusalError"
    assert '"model_refusal_fallback"' in payload["exception_info"]["exception_message"]
    assert payload["verifier_result"]["rewards"] == {"reward": 0}
    assert payload["_ge_score_reason"] == "refusal"
    assert await _rewards(session, refused_id) == {"reward": (0.0, "scored")}
    assert refused.exception_type is None
    assert refused.resolved_model_name == "claude-sonnet-5-5"
    assert (refused.evaluation_config or {}).get("model_name") == "claude-sonnet-5-5"
    audit = payload[REPAIR_KEY]
    assert audit["verifier_result"] == {"rewards": _GRADE}
    assert audit["resolved_model_name"] == "claude-sonnet-5"
    assert {row["dimension"] for row in audit["rewards"]} == set(_GRADE)

    await session.refresh(graded)
    assert REPAIR_KEY not in graded.harbor_payload
    assert graded.resolved_model_name == "claude-sonnet-5"
    assert len(await _rewards(session, graded_id)) == len(_GRADE)

    again = await backfill_soft_refusals(session, resolve)
    assert again.repaired == []
    assert again.failed_trial_ids == []


async def test_the_soft_refusal_pass_refuses_any_other_pass_flag(monkeypatch) -> None:
    """Review (66810c89b): every other `include_*` pass flag stops the run, a later one
    too, so none is dropped silently; red before, the check named three flags."""
    from argparse import Namespace

    from ge_api import cli

    ran: list[bool] = []

    async def backfill(*_args, **_kwargs):
        """Record that the pass ran."""
        ran.append(True)
        raise AssertionError("the pass ran beside another pass flag")

    monkeypatch.setattr(cli, "backfill_soft_refusals", backfill)
    args = Namespace(
        include_soft_refusals=True,
        include_stored_failures=False,
        include_score_reasons=False,
        include_graded_timeouts=False,
        include_grader_refusals=False,
        include_later_pass=True,
        job_id=None,
        limit=None,
        after=None,
        dry_run=True,
    )

    assert await cli._run_soft_refusal_backfill(args) == 2
    assert ran == []


async def test_a_candidate_without_a_stream_is_reported_unread(
    session, users, tmp_path
) -> None:
    """Review (#2083): a tree without `agent/claude-code.txt` is a failed read, never
    a checked trial; red before, the pass skipped it and reported nothing."""
    trial = await _stored_trial(session, tmp_path, refused=True)
    trial_id = trial.trial_id
    stream = tmp_path / "jobs" / str(trial.job_id) / trial.trial_name / "agent"
    (stream / "claude-code.txt").unlink()
    resolve = _resolver(
        tmp_path, {trial_id: (trial.job_id, trial.trial_name)}, stored=False
    )

    report = await backfill_soft_refusals(session, resolve)

    assert report.repaired == []
    assert report.failed_trial_ids == [trial_id]


async def test_a_repair_whose_commit_fails_is_not_reported_repaired(
    session, users, tmp_path, monkeypatch
) -> None:
    """Review (#2083): a repair rolled back by a failed commit is reported failed only;
    red before, it was listed as repaired and failed both."""
    from ge_api.services import soft_refusal_backfill

    trial = await _stored_trial(session, tmp_path, refused=True)
    trial_id = trial.trial_id
    resolve = _resolver(
        tmp_path, {trial_id: (trial.job_id, trial.trial_name)}, stored=False
    )
    repair, commit = soft_refusal_backfill._repair, session.commit
    pending: list[bool] = []

    async def repairing(*args, **kwargs):
        """Run the real repair, then arm the failing commit."""
        found = await repair(*args, **kwargs)
        pending.append(True)
        return found

    async def committing() -> None:
        """Fail the commit that follows a repair, as a lost connection would."""
        if pending:
            pending.clear()
            raise RuntimeError("connection lost at commit")
        await commit()

    monkeypatch.setattr(soft_refusal_backfill, "_repair", repairing)
    monkeypatch.setattr(session, "commit", committing)

    report = await backfill_soft_refusals(session, resolve)

    assert report.repaired == []
    assert report.failed_trial_ids == [trial_id]


async def test_a_protected_run_is_never_resolved_or_repaired(
    session, users, tmp_path
) -> None:
    """Review (#2083): a projected run's stored tree is its private original, so the
    pass never opens it or derives a public 0; red before, it repaired the trial."""
    from ge_api.services.cli_evidence_policy import PROJECTION_KEY

    trial = await _stored_trial(session, tmp_path, refused=True)
    trial_id = trial.trial_id
    submission = await session.get(JobSubmission, trial.job_id)
    submission.harbor_job_config = {PROJECTION_KEY: {"policy": "numeric-grading-v1"}}
    await session.flush()
    opened: list[UUID] = []
    resolve = _resolver(
        tmp_path, {trial_id: (trial.job_id, trial.trial_name)}, stored=False
    )

    async def resolving(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """Record each tree the pass opens."""
        opened.append(trial_id)
        return await resolve(trial_id)

    report = await backfill_soft_refusals(session, resolving)

    assert opened == []
    assert report.repaired == []
    assert report.failed_trial_ids == []
    await session.refresh(trial)
    assert REPAIR_KEY not in trial.harbor_payload
    assert trial.resolved_model_name == "claude-sonnet-5"


async def test_uncounted_evidence_is_reported_and_left_as_stored(
    session, users, tmp_path
) -> None:
    """Review (#2083): a trial whose evidence is `absent` keeps its stored grade and is
    named as failed, since a 0 from it would not count either."""
    trial = await _stored_trial(session, tmp_path, refused=True)
    trial_id = trial.trial_id
    trial.harbor_payload = {**trial.harbor_payload, "_ge_evidence_authority": "absent"}
    await session.flush()
    resolve = _resolver(
        tmp_path, {trial_id: (trial.job_id, trial.trial_name)}, stored=False
    )

    report = await backfill_soft_refusals(session, resolve)

    assert report.repaired == []
    assert report.failed_trial_ids == [trial_id]
    await session.refresh(trial)
    assert REPAIR_KEY not in trial.harbor_payload
    assert len(await _rewards(session, trial_id)) == len(_GRADE)


async def test_the_parsed_flag_runs_the_pass_and_exits_1_on_a_failure(
    monkeypatch,
) -> None:
    """Review (#2083): `--include-soft-refusals` parses, reaches this pass, and a trial
    it could not read or repair makes the command exit 1."""
    import contextlib

    from ge_api import cli
    from ge_api.services.soft_refusal_backfill import SoftRefusalBackfillReport

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database."""
        yield object()

    async def backfill(*_args, **_kwargs) -> SoftRefusalBackfillReport:
        """One trial whose stream could not be read."""
        return SoftRefusalBackfillReport(
            repaired=[],
            failed_trial_ids=[uuid4()],
            last_trial_id=None,
            page_exhausted=True,
        )

    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "_admin_trial_resolver", lambda _name: None)
    monkeypatch.setattr(cli, "backfill_soft_refusals", backfill)
    args = cli.build_parser().parse_args(
        ["attempt-outcome-backfill", "--include-soft-refusals", "--dry-run"]
    )

    assert await cli._run_attempt_outcome_backfill(args) == 1


#: The two stops harbor-patches#100 adds, as trials a6fa87d8 and 0fa109b8 logged them.
_NO_FALLBACK = {
    "type": "system",
    "subtype": "model_refusal_no_fallback",
    "original_model": "claude-sonnet-5-5",
    "api_refusal_category": "reasoning_extraction",
}
_STOPPED = {
    "type": "system",
    "subtype": "informational",
    "content": "Sonnet 5.5's safeguards stopped the response above · continuing once"
    " with that noted",
    "level": "notice",
}


@pytest.mark.parametrize("stop", [_NO_FALLBACK, _STOPPED], ids=lambda e: e["subtype"])
async def test_every_safety_stop_scores_0(session, users, tmp_path, stop) -> None:
    """A stop no model could go on from, or one the same model went on after, scores 0
    too (harbor-patches#100); before #100 only the fallback event counted."""
    trial = await _stored_trial(session, tmp_path, refused=True, stop=stop)
    trial_id = trial.trial_id
    # These stops never left the requested model, so ingest filed the trial under it.
    trial.resolved_model_name = "claude-sonnet-5-5"
    trial.evaluation_config = {**_CONFIG, "model_name": "claude-sonnet-5-5"}
    await session.flush()
    resolve = _resolver(
        tmp_path, {trial_id: (trial.job_id, trial.trial_name)}, stored=False
    )

    report = await backfill_soft_refusals(session, resolve)

    assert [r.trial_id for r in report.repaired] == [trial_id]
    assert report.failed_trial_ids == []
    await session.refresh(trial)
    payload = trial.harbor_payload
    assert payload["exception_info"]["exception_type"] == "AgentSafetyRefusalError"
    assert f'"{stop["subtype"]}"' in payload["exception_info"]["exception_message"]
    assert payload["_ge_score_reason"] == "refusal"
    assert await _rewards(session, trial_id) == {"reward": (0.0, "scored")}
    assert trial.resolved_model_name == "claude-sonnet-5-5"


async def test_another_informational_notice_leaves_the_trial_as_stored(
    session, users, tmp_path
) -> None:
    """Only a notice saying the safeguards stopped a reply is a stop; any other
    informational notice leaves the stored grade, so the trial is not repaired."""
    notice = {**_STOPPED, "content": "Context compacted to fit the window"}
    trial = await _stored_trial(session, tmp_path, refused=True, stop=notice)
    trial_id = trial.trial_id
    before = await _rewards(session, trial_id)
    resolve = _resolver(
        tmp_path, {trial_id: (trial.job_id, trial.trial_name)}, stored=False
    )

    report = await backfill_soft_refusals(session, resolve)

    assert report.repaired == []
    assert report.failed_trial_ids == []
    await session.refresh(trial)
    assert REPAIR_KEY not in trial.harbor_payload
    assert await _rewards(session, trial_id) == before != {}


#: OpenAI's stop as trial 43f664db's agent record carried it (gpt-6.1-sol, 2026-11-17).
_BIOLOGY_STOP = (
    "This content was flagged for possible biological risk. If this seems wrong, try "
    "rephrasing your request. We are continuously refining our work in detecting "
    "biological risk, and you can read more about our approach in our blog post: "
    "https://openai.com/index/preparing-for-future-ai-capabilities-in-biology"
)
#: The error 43f664db's failed job and attempt both stored, shortened.
_CODEX_FAILURE = "NonZeroAgentExitCodeError: Command failed (exit 1): codex exec"


async def _codex_trial(session, root: Path, *events: dict) -> Trial:
    """A split Codex run in the shape ingest stored a7913d2c: no top-level exception, an
    agent-environment failure, the verifier's 1.0, and *events* in `agent/codex.txt`."""
    trial = await _stored_trial(session, root, refused=False)
    trial.agent_name = "codex"
    trial.agent_version = "0.169.0"
    trial.model_name = "gpt-6.1-sol"
    trial.model_provider = "openai"
    trial.harbor_payload = {
        **trial.harbor_payload,
        "config": {
            "agent": {
                "name": "codex",
                "model_name": "openai/gpt-6.1-sol",
                "kwargs": {"version": "0.169.0", "reasoning_effort": "high"},
            }
        },
        "agent_info": {
            "name": "codex",
            "version": "0.169.0",
            "model_info": {"name": "gpt-6.1-sol", "provider": "openai"},
        },
        "verifier_result": {"rewards": {"reward": 1.0}},
        "_ge_attempt_outcome": "failed",
        "_ge_attempt_failure": {
            "code": "agent_environment_error",
            "phase": "agent",
            "message": _CODEX_FAILURE,
            "retryable": True,
        },
    }
    # Its one-trial job failed on that attempt and repeats its message, as a7913d2c's.
    job = await session.get(JobSubmission, trial.job_id)
    job.kind = "harbor_run"
    job.status = job.terminal_status = RunStatus.FAILED
    job.failure_stage, job.failure_reason = "agent", "agent_environment_error"
    job.failure_retryable = True
    job.last_error = job.terminal_error = _CODEX_FAILURE
    await session.flush()
    agent = root / "jobs" / str(trial.job_id) / trial.trial_name / "agent"
    (agent / "claude-code.txt").unlink()
    (agent / "codex.txt").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    return trial


#: 0bbc2018's stored failure (2026-11-11), shortened: Harbor typed the stop itself.
_TYPED_STOP = (
    "AgentSafetyRefusalError: Command failed (exit 1): codex exec stdout: "
    '{"type":"error","message":"This content was flagged for possible cybersecurity '
    'risk."} stderr: None'
)


async def test_a_stop_harbor_typed_scores_0_without_its_output(
    session, users, tmp_path
) -> None:
    """Red before: the pass read only retained output, and 0bbc2018 kept none, so the
    stop Harbor had already typed `AgentSafetyRefusalError` stayed a failed attempt."""
    trial = await _codex_trial(session, tmp_path)
    trial.harbor_payload = {
        **trial.harbor_payload,
        "_ge_attempt_failure": {
            **trial.harbor_payload["_ge_attempt_failure"],
            "message": _TYPED_STOP,
            "retryable": False,
        },
    }
    job = await session.get(JobSubmission, trial.job_id)
    job.last_error = job.terminal_error = _TYPED_STOP
    await session.flush()
    trial_id, job_id = trial.trial_id, trial.job_id

    async def gone(_trial_id: UUID) -> None:
        """Its retained tree is empty, as 0bbc2018's was on 2026-11-17."""

    report = await backfill_soft_refusals(session, gone)

    assert [r.trial_id for r in report.repaired] == [trial_id]
    assert report.failed_trial_ids == []
    await session.refresh(trial)
    payload = trial.harbor_payload
    assert payload["exception_info"]["exception_type"] == "AgentSafetyRefusalError"
    assert "cybersecurity risk" in payload["exception_info"]["exception_message"]
    assert payload["_ge_score_reason"] == "refusal"
    assert await _rewards(session, trial_id) == {"reward": (0.0, "scored")}
    job = await session.get(JobSubmission, job_id)
    await session.refresh(job)
    assert (job.status, job.last_error) == (RunStatus.SUCCEEDED, None)


async def _opencode_trial(session, root: Path, failure: str) -> Trial:
    """The Codex split run stored as opencode wrote one (agent_info, config and version
    as on the stored opencode trials), holding *failure* and no retained output."""
    trial = await _codex_trial(session, root)
    model = "openrouter/deepseek/deepseek-v4.1-flash-1017"
    trial.agent_name, trial.agent_version, trial.model_name = (
        "opencode",
        "1.19.5",
        model,
    )
    payload = trial.harbor_payload
    trial.harbor_payload = {
        **payload,
        "config": {"agent": {"name": "opencode", "model_name": f"openai/{model}"}},
        "agent_info": {
            "name": "opencode",
            "version": "1.19.5",
            "model_info": {"name": model, "provider": "openai"},
        },
        "_ge_attempt_failure": {**payload["_ge_attempt_failure"], "message": failure},
    }
    job = await session.get(JobSubmission, trial.job_id)
    job.last_error = job.terminal_error = failure
    await session.flush()
    agent = root / "jobs" / str(trial.job_id) / trial.trial_name / "agent"
    (agent / "codex.txt").unlink()
    return trial


# Review (09ae0a556, review history in test docstrings), shown invalid: this repo's
# tests open 165 docstrings with the review that asked for them (Code rule 1).
@pytest.mark.parametrize(
    "failure",
    # `exception_detail` writes the type alone when Harbor recorded no message.
    [_TYPED_STOP, "AgentSafetyRefusalError"],
    ids=["with-message", "type-only"],
)
async def test_a_stop_harbor_typed_scores_0_for_a_harness_without_a_reader(
    session, users, tmp_path, failure
) -> None:
    """Review (4b48e20d9, Code rule 8): only reader harnesses were candidates, so an
    opencode stop Harbor had typed stayed failed though repairing it reads no file."""
    trial = await _opencode_trial(session, tmp_path, failure)
    trial_id = trial.trial_id
    assert "opencode" not in refusal_readers()

    async def unread(_trial_id: UUID) -> None:
        """No reader exists for opencode, so nothing may be opened."""
        raise AssertionError("a typed stop is repaired without its files")

    report = await backfill_soft_refusals(session, unread)

    assert [r.trial_id for r in report.repaired] == [trial_id]
    await session.refresh(trial)
    assert trial.harbor_payload["_ge_score_reason"] == "refusal"
    assert await _rewards(session, trial_id) == {"reward": (0.0, "scored")}
    config = trial.evaluation_config or {}
    assert (config.get("harness"), config.get("harness_version")) == (
        "opencode",
        "1.19.5",
    )


async def test_an_untyped_failure_on_a_harness_without_a_reader_is_not_a_candidate(
    session, users, tmp_path
) -> None:
    """Review (10e3fa381): an opencode trial whose stored failure is no refusal is not
    read, so it is neither repaired nor listed as a trial the pass could not read."""
    await _opencode_trial(session, tmp_path, _CODEX_FAILURE)

    async def unread(_trial_id: UUID) -> None:
        """Nothing is retained, so a candidate here would be reported unread."""
        return None

    report = await backfill_soft_refusals(session, unread)

    assert (report.repaired, report.failed_trial_ids) == ([], [])


async def test_a_dry_run_leaves_a_failed_job_failed(session, users, tmp_path) -> None:
    """Review (71938848f): a preview of a stop in a failed job keeps the job's status
    and errors, while the applied repair promotes it, so the preview proves nothing."""
    trial = await _codex_trial(
        session, tmp_path, {"type": "turn.failed", "error": {"message": _BIOLOGY_STOP}}
    )
    trial_id, job_id = trial.trial_id, trial.job_id
    resolve = _resolver(tmp_path, {trial_id: (job_id, trial.trial_name)}, stored=False)

    def job_state(job: JobSubmission) -> tuple:
        """The fields a promotion rewrites."""
        return (job.status, job.terminal_status, job.failure_reason, job.last_error)

    failed = (RunStatus.FAILED, RunStatus.FAILED, "agent_environment_error")
    preview = await backfill_soft_refusals(session, resolve, dry_run=True)
    assert [r.trial_id for r in preview.repaired] == [trial_id]
    job = await session.get(JobSubmission, job_id)
    await session.refresh(job)
    assert job_state(job) == (*failed, _CODEX_FAILURE)

    await backfill_soft_refusals(session, resolve)
    await session.refresh(job)
    assert job_state(job) == (RunStatus.SUCCEEDED, RunStatus.SUCCEEDED, None, None)


async def test_a_stored_codex_biology_stop_scores_0(session, users, tmp_path) -> None:
    """Red before: the pass read only Claude Code streams. OpenAI's biology stop in a
    harness-error event scores 0; the same words in the agent's own reply do not."""
    started = {"type": "thread.started", "thread_id": "t1"}
    stopped = await _codex_trial(
        session,
        tmp_path,
        started,
        {"type": "turn.failed", "error": {"message": _BIOLOGY_STOP}},
    )
    quoted = await _codex_trial(
        session,
        tmp_path,
        started,
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": _BIOLOGY_STOP},
        },
        {"type": "turn.failed", "error": {"message": "stream disconnected"}},
    )
    stopped_id, quoted_id = stopped.trial_id, quoted.trial_id
    resolve = _resolver(
        tmp_path,
        {t.trial_id: (t.job_id, t.trial_name) for t in (stopped, quoted)},
        stored=False,
    )

    report = await backfill_soft_refusals(session, resolve)

    assert [(r.trial_id, r.reward_before) for r in report.repaired] == [
        (stopped_id, 0.5555555555555555)
    ]
    assert report.failed_trial_ids == []
    await session.refresh(stopped)
    payload = stopped.harbor_payload
    assert payload["exception_info"]["exception_type"] == "AgentSafetyRefusalError"
    assert "biological risk" in payload["exception_info"]["exception_message"]
    assert payload["_ge_score_reason"] == "refusal"
    assert "_ge_attempt_failure" not in payload
    assert await _rewards(session, stopped_id) == {"reward": (0.0, "scored")}
    # Boards count only succeeded jobs, so the job that failed on the stop succeeds.
    stopped_job = await session.get(JobSubmission, stopped.job_id)
    await session.refresh(stopped_job)
    assert (stopped_job.status, stopped_job.terminal_status) == (
        RunStatus.SUCCEEDED,
        RunStatus.SUCCEEDED,
    )
    assert (stopped_job.last_error, stopped_job.failure_reason) == (None, None)
    await session.refresh(quoted)
    assert REPAIR_KEY not in quoted.harbor_payload
    assert await _rewards(session, quoted_id) != {"reward": (0.0, "scored")}
    quoted_job = await session.get(JobSubmission, quoted.job_id)
    await session.refresh(quoted_job)
    assert quoted_job.status == RunStatus.FAILED


async def test_a_two_trial_job_succeeds_once_one_stop_is_repaired_and_stays_so(
    session, users, tmp_path
) -> None:
    """The job's error repeats only the first trial's message; one repaired attempt,
    by the demotion rule, makes the job succeed, and the second repair keeps it."""
    stop = {"type": "turn.failed", "error": {"message": _BIOLOGY_STOP}}
    first, second = sorted(
        [await _codex_trial(session, tmp_path, stop) for _ in range(2)],
        key=lambda t: t.trial_id,
    )
    files = {t.trial_id: (t.job_id, t.trial_name) for t in (first, second)}
    # One job holds both; its error is the first attempt's, as the worker stores it.
    second.job_id, second.trial_name = first.job_id, f"{first.trial_name}-2"
    second.harbor_payload = {
        **second.harbor_payload,
        "_ge_attempt_failure": {
            **second.harbor_payload["_ge_attempt_failure"],
            "message": f"{_CODEX_FAILURE} (second attempt)",
        },
    }
    (await session.get(Job, first.job_id)).n_total_trials = 2
    await session.flush()
    resolve = _resolver(tmp_path, files, stored=False)
    job = await session.get(JobSubmission, first.job_id)

    once = await backfill_soft_refusals(session, resolve, limit=1)
    await session.refresh(job)
    assert [r.trial_id for r in once.repaired] == [first.trial_id]
    assert (job.status, job.last_error) == (RunStatus.SUCCEEDED, None)
    rest = await backfill_soft_refusals(session, resolve, after=once.last_trial_id)
    await session.refresh(job)

    assert [r.trial_id for r in rest.repaired] == [second.trial_id]
    assert (job.status, job.last_error) == (RunStatus.SUCCEEDED, None)


def test_reader_discovery_loads_agents_with_the_local_litellm_map(monkeypatch) -> None:
    """Red before: agent classes loaded with the remote LiteLLM cost map allowed, so the
    admin pass could wait on a network refresh before reading any trial."""
    from harbor.agents.factory import AgentFactory

    from ge_api.services.soft_refusal_backfill import refusal_readers

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "false")
    original = AgentFactory.get_agent_class.__func__

    def guarded(cls, name):
        """Load the class only while the bundled map is selected."""
        assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "true"
        return original(cls, name)

    monkeypatch.setattr(AgentFactory, "get_agent_class", classmethod(guarded))

    assert set(refusal_readers()) == {"codex", "claude-code"}
    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "false"


async def test_a_trial_already_scored_as_a_refusal_is_not_read(
    session, users, tmp_path
) -> None:
    """A trial that ingest already labeled `refusal` is not a candidate, so its tree is
    never opened; red before, the pass read every Claude Code trial's stream."""
    trial = await _stored_trial(session, tmp_path, refused=True)
    trial.harbor_payload = {**trial.harbor_payload, "_ge_score_reason": "refusal"}
    await session.flush()
    opened: list[UUID] = []

    async def resolving(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """Record each tree the pass opens."""
        opened.append(trial_id)
        return None

    report = await backfill_soft_refusals(session, resolving)

    assert opened == []
    assert report.repaired == []


async def _typed_refusal(trial: Trial, _root: Path) -> None:
    """Harbor typed the refusal at the top level, but its evidence does not count, so
    ingest gave it no `refusal` label."""
    trial.harbor_payload = {
        **trial.harbor_payload,
        "exception_info": {
            "exception_type": "AgentSafetyRefusalError",
            "exception_message": "The provider stopped the requested model",
            "exception_traceback": "",
            "occurred_at": "2026-11-15T21:41:12Z",
        },
        "_ge_evidence_authority": "absent",
    }


async def _opencode(trial: Trial, root: Path) -> None:
    """An OpenCode run with a stop in its teed output, which mixes harness errors with
    model text, so Harbor reads no refusal from it."""
    trial.agent_name = "opencode"
    agent = root / "jobs" / str(trial.job_id) / trial.trial_name / "agent"
    (agent / "opencode.txt").write_text(f"Error: {_BIOLOGY_STOP}\n")


@pytest.mark.parametrize("shape", [_typed_refusal, _opencode])
async def test_a_trial_harbor_recorded_or_cannot_read_is_never_opened(
    session, users, tmp_path, shape
) -> None:
    """Red on 5a6d93c3 for a top-level refusal with uncounted evidence: it was read and
    failed every pass; an OpenCode trial is outside `refusal_readers()`."""
    trial = await _stored_trial(session, tmp_path, refused=True)
    await shape(trial, tmp_path)
    await session.flush()
    opened: list[UUID] = []

    async def resolving(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """Record each tree the pass opens."""
        opened.append(trial_id)
        return None

    report = await backfill_soft_refusals(session, resolving)

    assert opened == []
    assert report.repaired == []
    assert report.failed_trial_ids == []
