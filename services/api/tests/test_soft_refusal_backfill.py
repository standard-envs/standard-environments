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


