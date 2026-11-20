"""Settled-at-agent GCP Batch ingest matrix: unrewarded failure records attest
with their own error, while forged rewards or outputs fail attestation cleanly."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa

from ge_api.db.tables import JobSubmission, Trial, TrialReward
from ge_api.services.bundles import ingest_bundle
from ge_api.services.regrade import latest_regrade_choice, regrade_task_choices
from ge_api.services.results import ingest_job_result
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.trial_projection import leaderboard_counted_trial_ids
from ge_api.testing import as_user, write_bundle
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, TIMEOUT_ZERO_KEY
from ge_core.harbor.batch_evidence import tree_digest
from ge_core.harbor.regrade_policy import agent_outputs_recorded
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

FINISHED = {"started_at": "2026-09-03T17:32:58Z", "finished_at": "2026-09-03T17:33:38Z"}


async def _reward_rows(
    session, trial_id: UUID
) -> list[tuple[str, float | None, str, str | None]]:
    """Persisted `TrialReward` summary tuples ordered consistently across collations."""
    rows = await session.execute(
        sa.select(
            TrialReward.dimension,
            TrialReward.value,
            TrialReward.status,
            TrialReward.kind,
        )
        .where(TrialReward.trial_id == trial_id)
        .order_by(TrialReward.dimension.collate("C"))
    )
    return [tuple(row) for row in rows]


def _batch_in_place_tree(tmp_path: Path, *, result: dict, settled: bool):
    """Build a real GCP Batch `InPlaceTree` from the shared ge-core evidence fixture."""
    fixture_path = (
        Path(__file__).parents[3] / "packages/ge-core/tests/test_gcp_batch_evidence.py"
    )
    spec = importlib.util.spec_from_file_location(
        "batch_evidence_fixture", fixture_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.InPlaceTree(tmp_path, result=result, settled=settled)


@pytest.mark.parametrize(
    ("name", "result", "expected_authority", "expected_failure", "expected_retryable"),
    [
        (
            "forged-no-output",
            {"agent_result": None, "verifier_result": {"rewards": {"reward": 1.0}}},
            "invalid",
            "verifier_not_scored",
            False,
        ),
        (
            "forged-step-results",
            {
                "agent_result": None,
                "step_results": [
                    {
                        "step_name": "judge",
                        "verifier_result": {"rewards": {"score": 1.0}},
                    }
                ],
            },
            "invalid",
            "verifier_not_scored",
            False,
        ),
        (
            "recorded-agent-output",
            {
                "agent_result": {
                    "n_input_tokens": 10,
                    "n_cache_tokens": 0,
                    "n_output_tokens": 5,
                },
                "agent_execution": FINISHED,
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            "invalid",
            "verifier_not_scored",
            True,
        ),
        (
            "real-build-failure",
            {
                "agent_result": None,
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            "batch_attested",
            None,
            False,
        ),
        (
            "forged-timeout-verifier-started",
            {
                "agent_result": None,
                "verifier": {"started_at": FINISHED["started_at"]},
                "exception_info": {"exception_type": "AgentTimeoutError"},
            },
            "invalid",
            "verifier_not_scored",
            False,
        ),
        (
            "forged-step-timeout-verifier-started",
            {
                "agent_result": None,
                "step_results": [
                    {
                        "step_name": "judge",
                        "verifier": {"started_at": FINISHED["started_at"]},
                    }
                ],
                "exception_info": {"exception_type": "AgentTimeoutError"},
            },
            "invalid",
            "verifier_not_scored",
            False,
        ),
        (
            "genuine-timeout-no-verifier",
            {
                "agent_result": None,
                "exception_info": {"exception_type": "AgentTimeoutError"},
            },
            "batch_attested",
            None,
            False,
        ),
        (
            "multistep-step-exception",
            {
                "agent_result": None,
                "exception_info": None,
                "step_results": [
                    {
                        "step_name": "solve",
                        "agent_result": None,
                        "exception_info": {
                            "exception_type": "TaskImageBuildError",
                            "exception_message": "docker build failed",
                        },
                    }
                ],
            },
            "batch_attested",
            "task_image_build_failed",
            False,
        ),
        (
            "empty-exception-mapping",
            {
                "agent_result": None,
                "exception_info": {},
            },
            "invalid",
            "verifier_not_scored",
            False,
        ),
        (
            "exception-mapping-without-type",
            {
                "agent_result": None,
                "exception_info": {"exception_message": "missing type"},
            },
            "invalid",
            "verifier_not_scored",
            False,
        ),
    ],
    ids=[
        "forged-no-output",
        "forged-step-results",
        "recorded-agent-output",
        "real-build-failure",
        "forged-timeout-verifier-started",
        "forged-step-timeout-verifier-started",
        "genuine-timeout-no-verifier",
        "multistep-step-exception",
        "empty-exception-mapping",
        "exception-mapping-without-type",
    ],
)
async def test_settled_at_agent_ingest_rejects_forged_or_recorded_trials(
    client,
    session,
    users,
    bundle_storage,
    tmp_path,
    name,
    result,
    expected_authority,
    expected_failure,
    expected_retryable,
) -> None:
    """Settled-at-agent trials attest only unrewarded failures without agent output."""
    contributor = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(
        session,
        bundle_storage,
        contributor,
        write_bundle(tmp_path / f"bundle-{name}", name=f"acme/settled-{name}"),
    )
    tree = _batch_in_place_tree(
        tmp_path / f"tree-{name}",
        result={"finished_at": FINISHED["finished_at"], **result},
        settled=True,
    )
    agent_digest = tree_digest(tree.job_dir / "agent")
    session.add(
        JobSubmission(
            job_id=tree.job_id,
            kind=HARBOR_RUN_KIND,
            submitted_by=users["contributor"],
            task_id=ingested.task.task_id,
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            retained_output_ref=f"cas:{agent_digest}:{tree.job_id}",
            sandbox_graded_in_place=False,
        )
    )
    await session.flush()

    await ingest_job_result(
        session,
        tree.job_id,
        {"id": str(tree.job_id)},
        output_dir=tree.agent_out,
        submitted_by=users["contributor"],
        task_storage=bundle_storage,
        _task_id_overrides={tree.trial_id: ingested.task.task_id},
    )
    await session.commit()

    trial = await session.get(Trial, tree.trial_id)
    assert trial is not None
    payload = trial.harbor_payload or {}
    assert payload.get("_ge_evidence_authority") == expected_authority
    assert tree.trial_id not in await leaderboard_counted_trial_ids(
        session, [tree.trial_id]
    )
    failure = payload.get(ATTEMPT_FAILURE_KEY)
    rows = await _reward_rows(session, tree.trial_id)
    assert all(value is None and status != "scored" for _, value, status, _ in rows)
    assert not payload.get(TIMEOUT_ZERO_KEY)
    if expected_failure is None:
        assert failure is None
        assert trial.exception_type == result["exception_info"]["exception_type"]
        assert rows == []
    else:
        assert failure is not None and failure["code"] == expected_failure
        if name == "multistep-step-exception":
            assert failure["phase"] == "agent"
            assert rows == []
        elif name in (
            "forged-timeout-verifier-started",
            "forged-step-timeout-verifier-started",
        ):
            assert rows == []

    detail_response = await client.get(
        f"/trials/{tree.trial_id}", headers=as_user(users["contributor"])
    )
    assert detail_response.status_code == 200, detail_response.text
    detail = detail_response.json()
    assert detail["grading_retryable"] is expected_retryable

    if expected_retryable:
        assert agent_outputs_recorded(trial.harbor_payload) is True
        choices = await regrade_task_choices(
            session, trial, principal=contributor, storage=bundle_storage
        )
        chosen = await latest_regrade_choice(session, choices, contributor)
        assert chosen is not None and chosen.refusal is None
