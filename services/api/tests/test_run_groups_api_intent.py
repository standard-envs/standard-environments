"""Public run-group submission and read contracts (Ticket 154)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _benchmark,
    _children,
    _comparison,
    _group_count,
    _lanes,
    _listed_codex,
    _oauth_credential,
    _request,
    _request_with_retry,
    _stub_lane_reasons,
    _versioned_codex_launch,
    schedule_automatic_run_group_retries,
)
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_jobs_api import _store_openrouter_list

from ge_api.db.tables import (
    EnvironmentImage,
    Job,
    JobCredential,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptRetryRequest,
    RunGroupOperatorRetryRequest,
    RunGroupTarget,
    Task,
    Trial,
    TrialReward,
    User,
    UserCredential,
)
from ge_api.deps import get_session
from ge_api.schemas import RunGroupComparisonSubmitRequest, RunGroupSubmitRequest
from ge_api.services import run_groups as run_groups_service
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.run_group_retries import (
    AutomaticRetryBatchResult,
)
from ge_api.services.run_groups import (
    RunGroupRefused,
)
from ge_api.testing import (
    allow_only_lanes,
    as_user,
    view_of,
)
from ge_core.config import Settings
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


def test_canonical_intent_folds_exact_target_aliases_and_coerced_values() -> None:
    """Devin / Codex (PR 387 r3): the sole exact target names the harness for the
    effort alias fold, and option values hash by declared kind, not JSON spelling."""

    dataset_id = str(uuid4())

    def request(run: dict) -> RunGroupSubmitRequest:
        return RunGroupSubmitRequest.model_validate(
            {
                "dataset_id": dataset_id,
                "selection": {"mode": "all"},
                "idempotency_key": "canonical",
                "run": {"sandbox": {"provider": "docker"}, **run},
            }
        )

    target = [{"harness": "codex", "provider_model_id": "openai/gpt-5.4"}]
    alias = request({"targets": target, "model_effort": "high"})
    generic = request(
        {"targets": target, "agent_options": {"reasoning_effort": "high"}}
    )
    assert run_groups_service.request_intent_digest(
        alias
    ) == run_groups_service.request_intent_digest(generic)

    typed = request({"agents": ["claude-code"], "agent_options": {"max_turns": 12}})
    spelled = request({"agents": ["claude-code"], "agent_options": {"max_turns": "12"}})
    assert run_groups_service.request_intent_digest(
        typed
    ) == run_groups_service.request_intent_digest(spelled)
    assert run_groups_service._legacy_default_retry_digest(
        typed
    ) == run_groups_service._legacy_default_retry_digest(spelled)
    # Codex (PR 387 r4): the digest is a stable JSON rule, never option discovery.
    flagged = request(
        {"agents": ["claude-code"], "agent_options": {"stream": "false", "note": "12"}}
    )
    assert run_groups_service._canonical_run_intent(flagged)["run"][
        "agent_options"
    ] == {"stream": False, "note": 12}
    import ge_api.services.run_groups as module

    assert not hasattr(module, "admit_launch_options")
    # CodeRabbit / Codex (PR 387 r5): malformed signs never raise, padded
    # booleans stay strings, exactly as admission would treat them.
    odd = request(
        {"agents": ["claude-code"], "agent_options": {"a": "--5", "b": " false "}}
    )
    assert run_groups_service._canonical_run_intent(odd)["run"]["agent_options"] == {
        "a": "--5",
        "b": " false ",
    }














































@pytest.mark.parametrize("phase,stage", [("agent", "agent"), ("verifier", "grader")])
def test_source_builder_setup_failure_enters_bounded_group_retry(phase, stage):
    from ge_api.services.run_group_retries import _retained_retry_classification
    from ge_core.harbor.attempt_outcome import (
        classify_agent_record,
        classify_verifier_phase,
    )
    from ge_core.retry_policy import RetryDisposition, SystemErrorKind

    role = "environment" if phase == "agent" else "tests"
    record = {
        "exception_info": {
            "exception_type": "TaskImageBuildSetupError",
            "exception_message": f"{role}: setup failed",
        }
    }
    failure = (
        classify_agent_record(record)
        if phase == "agent"
        else classify_verifier_phase(record, None)
    )
    classification = _retained_retry_classification(
        JobSubmission(
            failure_reason=failure.code,
            failure_stage=stage,
            failure_retryable=failure.retryable,
        )
    )
    assert classification.disposition is RetryDisposition.RETRY_ELIGIBLE
    assert classification.reason is SystemErrorKind.SANDBOX_STARTUP_LOSS




def test_sandbox_disk_gb_is_gcpbatch_only_and_bounded() -> None:
    """Ticket 415: a launch may size the gcpbatch boot disk (30..2000 GB, the
    stock image is 30); other lanes take no disk, and the kwargs carry it."""
    import pydantic

    from ge_api.schemas import SandboxSelection

    sized = SandboxSelection(provider="gcpbatch", disk_gb=80)
    assert sized.kwargs()["disk_gb"] == 80
    assert "disk_gb" not in SandboxSelection(provider="gcpbatch").kwargs()
    with pytest.raises(pydantic.ValidationError):
        SandboxSelection(provider="docker", disk_gb=80)
    with pytest.raises(pydantic.ValidationError):
        SandboxSelection(provider="gcpbatch", disk_gb=20)


def test_a_job_row_disk_reaches_runner_kwargs_and_the_fingerprint_only_when_set() -> (
    None
):
    """Ticket 415: the stored `sandbox_disk_gib` rides back to the runner as
    `disk_gb`; the comparison fingerprint names it only when set, so historical
    groups keep their digests."""
    from ge_api.db.tables import JobSubmission

    row = JobSubmission(
        environment="gcpbatch",
        sandbox_project_id="proj",
        sandbox_region="us-east1",
        sandbox_disk_gib=80,
    )
    assert row.environment_kwargs["disk_gb"] == 80
    bare = JobSubmission(
        environment="gcpbatch", sandbox_project_id="proj", sandbox_region="us-east1"
    )
    assert "disk_gb" not in bare.environment_kwargs

    def snapshot(disk: int | None) -> run_groups_service.ExecutionSnapshot:
        return run_groups_service.ExecutionSnapshot(
            targets=(("codex", "openai/gpt-5.5"),),
            credentials=(),
            env=(),
            gateway=None,
            n_attempts=1,
            environment="gcpbatch",
            sandbox_project_id="proj",
            sandbox_region="us-east1",
            sandbox_machine_type=None,
            sandbox_provisioning_model=None,
            sandbox_disk_gb=disk,
        )

    sized = run_groups_service._canonical_environment(snapshot(80), [], [])
    plain = run_groups_service._canonical_environment(snapshot(None), [], [])
    assert sized["disk_gb"] == 80
    assert "disk_gb" not in plain
    assert set(plain) == {
        "provider",
        "project_id",
        "region",
        "machine_type",
        "provisioning_model",
        "task_images",
        "dataset_images",
    }


def test_canonical_intent_drops_an_unset_disk_and_keeps_a_named_one() -> None:
    """Ticket 415: `sandbox.disk_gb: null` never enters the request digest, so a
    replay of a pre-415 group still matches; a named disk is intent."""
    dataset_id = str(uuid4())

    def request(sandbox: dict) -> RunGroupSubmitRequest:
        return RunGroupSubmitRequest.model_validate(
            {
                "dataset_id": dataset_id,
                "selection": {"mode": "all"},
                "idempotency_key": "k",
                "run": {"agents": ["codex"], "sandbox": sandbox},
            }
        )

    plain = run_groups_service._canonical_run_intent(request({"provider": "gcpbatch"}))
    assert plain["run"]["sandbox"]["provider"] == "gcpbatch"
    assert "disk_gb" not in plain["run"]["sandbox"]
    sized = run_groups_service._canonical_run_intent(
        request({"provider": "gcpbatch", "disk_gb": 80})
    )
    assert sized["run"]["sandbox"]["disk_gb"] == 80






# --- 427: defer the gcpbatch registry liveness probe to the worker ----------














# --- 429: user-set max concurrency for a subscription-routed run -----------






def test_an_unset_max_concurrency_keeps_the_pre_upgrade_intent_digest() -> None:
    """Codex (PR 433): a null cap must not change an older request's digest."""
    body = RunGroupSubmitRequest.model_validate(
        {
            "dataset_id": str(uuid4()),
            "selection": {"mode": "all"},
            "idempotency_key": "cap-digest",
            "run": {"agents": ["nop"], "sandbox": {"provider": "docker"}},
        }
    )
    assert (
        "max_concurrency" not in run_groups_service._canonical_run_intent(body)["run"]
    )
    capped = body.model_copy(
        update={"run": body.run.model_copy(update={"max_concurrency": 2})}
    )
    assert (
        run_groups_service._canonical_run_intent(capped)["run"]["max_concurrency"] == 2
    )


def _compaction_group(run: dict, compaction: dict[str, bool]) -> RunGroupSubmitRequest:
    """A run group request with each card's compaction choice."""
    return RunGroupSubmitRequest.model_validate(
        {
            "dataset_id": "5f0c1c0e-3f52-4c58-9d5e-3b1a2f0a7c11",
            "selection": {"mode": "all"},
            "idempotency_key": "compaction-digest",
            "run": {"sandbox": {"provider": "docker"}, **run, "compaction": compaction},
        }
    )


_GATEWAY_ORDER = {
    "agents": [],
    "targets": [
        {"harness": name, "provider_model_id": "sh-0123abcd-qwen"}
        for name in ("goose", "codex", "opencode")
    ],
    "gateway": "litellm",
}


def test_default_compaction_keeps_the_pre_upgrade_intent_digest() -> None:
    """Every card on is the default and stays out of the digest; a card off is intent,
    and which card is off matters."""
    default = _compaction_group(_GATEWAY_ORDER, {})
    digest = run_groups_service.request_intent_digest

    assert default.run.compaction == {}
    assert "compaction" not in run_groups_service._canonical_run_intent(default)["run"]
    # An explicit on is the default said aloud.
    assert digest(_compaction_group(_GATEWAY_ORDER, {"goose": True})) == digest(default)
    goose_off = _compaction_group(_GATEWAY_ORDER, {"goose": False})
    codex_off = _compaction_group(_GATEWAY_ORDER, {"codex": False})
    assert run_groups_service._canonical_run_intent(goose_off)["run"]["compaction"] == {
        "goose": False
    }
    assert len({digest(default), digest(goose_off), digest(codex_off)}) == 3


@pytest.mark.parametrize(
    ("run", "compaction"),
    [
        # opencode's row states no setting; swe-agent is not in the order.
        (_GATEWAY_ORDER, {"opencode": False}),
        (_GATEWAY_ORDER, {"swe-agent": False}),
        # A native run has no gateway route, so nothing is ever sent.
        ({"agents": ["goose"], "models": ["openai/gpt-5.5"]}, {"goose": False}),
    ],
)
def test_a_compaction_choice_that_cannot_apply_never_moves_the_digest(
    run: dict, compaction: dict[str, bool]
) -> None:
    """A card switched off that could never compact leaves the digest unchanged."""
    digest = run_groups_service.request_intent_digest

    assert digest(_compaction_group(run, compaction)) == digest(
        _compaction_group(run, {})
    )
























async def _finish(session, group: dict) -> None:
    """Every child job of *group* finished, so Run again may start."""
    await session.execute(
        sa.update(JobSubmission)
        .where(
            JobSubmission.job_id.in_(
                [UUID(child["job_id"]) for child in group["children"]]
            )
        )
        .values(status=RunStatus.SUCCEEDED)
    )
    await session.commit()


























def test_a_comparison_holds_at_most_four_versions_in_its_one_transaction() -> None:
    """Code review 64bb60d71: every version's fan-out shares one held transaction."""
    body = {
        "dataset_id": str(uuid4()),
        "selection": {"mode": "all"},
        "idempotency_key": "compare-many",
    }
    run = {"agents": ["codex"], "sandbox": {"provider": "docker"}}

    assert len(RunGroupComparisonSubmitRequest(**body, runs=[run] * 4).runs) == 4
    with pytest.raises(ValueError, match="at most 4 items"):
        RunGroupComparisonSubmitRequest(**body, runs=[run] * 5)




































