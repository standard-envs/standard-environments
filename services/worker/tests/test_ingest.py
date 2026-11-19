"""Ingestion writes Harbor's results down faithfully -- and computes nothing.

Two properties, and the second is as important as the first.

**Faithful.** Promoted columns carry Harbor's field names and Harbor's
semantics. `n_input_tokens` is total input *including* cache, because that is
what `AgentContext` means by it; a "clearer" definition here would make every
number a customer compares against a Harbor report silently disagree.

**Idempotent.** `trials.trial_id` is Harbor's own `TrialResult.id`, so
re-ingesting the same `result.json` -- which happens after any crash between
collect and ack -- converges instead of double-counting. That is what makes
at-least-once delivery safe, and at-least-once is the only guarantee that
survives a hard kill.

The fixtures below are shaped from the real models at
`harbor/src/harbor/models/` -- `TrialResult`, `JobResult`, `JobStats`,
`VerifierResult`, `AgentInfo`, `ModelInfo` -- not invented.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_fixtures import CHECKSUM, DIGEST, job_result, trial_result
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    UNKNOWN_PROVIDER,
    Agent,
    CostAttribution,
    Job,
    JobSubmission,
    Model,
    Trial,
    TrialReward,
)
from ge_api.services import results as results_service
from ge_api.services.results import _scrubbed, _TrialCandidate, _TrialEvidence
from ge_core.models.market import CredentialSource, is_delivery_eligible
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import Scrubber
from ge_worker.ingest import ingest_job_result, ingest_trial_result


@pytest.fixture
async def submission(session, users) -> JobSubmission:
    job = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        harbor_job_config={"jobs": []},
    )
    session.add(job)
    await session.flush()
    return job


# --------------------------------------------------------------------------
# trials
# --------------------------------------------------------------------------


async def test_promoted_columns_use_harbors_field_names(session, users) -> None:
    payload = trial_result()
    await ingest_trial_result(session, payload, submitted_by="dev-contributor")

    trial = await session.get(Trial, payload["id"])
    assert trial.task_name == "acme/widget"
    assert trial.trial_name.startswith("widget__")
    # Harbor's deprecated dirhash, stored verbatim and never used as a key.
    assert trial.task_checksum == CHECKSUM
    # The durable digest from the lock file -- this is the join key.
    assert trial.task_digest == DIGEST
    # `TrialResult.source` -- the dataset a trial came from, and the key
    # `JobStats` aggregates on.
    assert trial.dataset_source == "acme/benchmark-v1"
    assert trial.agent_name == "claude-code"
    assert trial.agent_version == "1.4.2"
    assert trial.model_name == "claude-opus-5"
    assert trial.model_provider == "anthropic"
    assert trial.verifier_environment_mode == "separate"
    assert trial.exception_type is None
    # Harbor's semantics: total input INCLUDING cache.
    assert trial.n_input_tokens == 1200
    assert trial.n_cache_tokens == 400
    assert trial.n_output_tokens == 300
    assert trial.cost_usd == pytest.approx(0.42)


async def test_the_whole_document_is_kept(session, users) -> None:
    """Fields we never promoted survive, which is the point of the payload.

    A Harbor release that adds a field costs us nothing; we regenerate a
    promoted column only when we want to query on it.
    """
    payload = trial_result(
        environment_setup={"started_at": "2026-08-17T09:59:00+00:00"}
    )
    await ingest_trial_result(session, payload)

    trial = await session.get(Trial, payload["id"])
    assert trial.harbor_payload["environment_setup"]["started_at"].startswith("2026")
    assert trial.harbor_payload["config"]["trial_name"] == payload["trial_name"]


async def test_structured_auth_material_is_scrubbed_before_the_jsonb_write(
    session, users
) -> None:
    """Opaque auth fields cannot rely on token shape once JSON is structured."""
    jwt = (
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    auth_blob = json.dumps(
        {
            "tokens": {
                "access_token": jwt,
                "refresh_token": "rt_live_9f8e7d6c5b4a32100987654321abcdef",
                "account_id": "acct_884412_not_a_real_one",
            }
        }
    )
    shell_escaped = auth_blob.replace('"', r"\"")
    payload = trial_result()
    payload["debug"] = {
        "tokens": {
            "access_token": jwt,
            "refresh_token": "rt_live_9f8e7d6c5b4a32100987654321abcdef",
            "account_id": "acct_884412_not_a_real_one",
        },
        "attempt": 101,
        "score": 1.01,
        "double_encoded": json.dumps(json.dumps(auth_blob)),
        "shell_escaped": f"shell --auth '{shell_escaped}'",
        "partial_shape": {"refresh_token": f"renewable-prefix::{jwt}"},
        "container": {
            "account_id": [
                "opaque-array-account",
                {"value": "opaque-nested-account", "attempt": 101},
            ]
        },
        "credential_fields": {
            "api_key": "k7",
            "vendor_api_key": "opaque-vendor-api-key",
            "password": "opaque-password",
            "database_password": "opaque-database-password",
            "secret": "opaque-secret",
            "signing_secret": "opaque-signing-secret",
            "authorization": "opaque-authorization",
            "cookie": "opaque-cookie",
            "AWS_SECRET_ACCESS_KEY": "opaque-aws-secret",
            "aws_session_token": "opaque-aws-session",
            "azure_client_secret": "opaque-azure-secret",
            "google_application_credentials": "opaque-google-credentials",
        },
    }

    await ingest_trial_result(session, payload)

    trial = await session.get(Trial, payload["id"])
    stored = json.dumps(trial.harbor_payload)
    assert "SflKxwRJSMeK" not in stored
    assert "rt_live_9f8e" not in stored
    assert "acct_884412" not in stored
    assert "renewable-prefix" not in stored
    assert "opaque-array-account" not in stored
    assert "opaque-nested-account" not in stored
    for sensitive_value in (
        "opaque-vendor-api-key",
        "opaque-password",
        "opaque-database-password",
        "opaque-secret",
        "opaque-signing-secret",
        "opaque-authorization",
        "opaque-cookie",
        "opaque-aws-secret",
        "opaque-aws-session",
        "opaque-azure-secret",
        "opaque-google-credentials",
    ):
        assert sensitive_value not in stored
    assert trial.harbor_payload["debug"]["attempt"] == 101
    assert trial.harbor_payload["debug"]["score"] == pytest.approx(1.01)
    assert trial.harbor_payload["debug"]["credential_fields"]["api_key"] == (
        "[redacted:keyed-secret]"
    )
    assert trial.harbor_payload["debug"]["partial_shape"]["refresh_token"] == (
        "[redacted:keyed-secret]"
    )
    assert trial.harbor_payload["debug"]["container"]["account_id"] == [
        "[redacted:keyed-secret]",
        {"value": "[redacted:keyed-secret]", "attempt": 101},
    ]


def test_scrubbed_collision_keys_are_order_independent() -> None:
    first = "sk-proj-" + "FirstCredential9" * 2
    second = "sk-proj-" + "SecondCredential8" * 2
    existing_marker = "[redacted:credential-key-1]"
    forward = _scrubbed(
        {first: "first", existing_marker: "safe", second: "second"}, Scrubber()
    )
    reverse = _scrubbed(
        {second: "second", existing_marker: "safe", first: "first"}, Scrubber()
    )

    assert forward == reverse
    assert forward == {
        existing_marker: "safe",
        "[redacted:credential-key-2]": "first",
        "[redacted:credential-key-3]": "second",
    }
    rendered = json.dumps(forward)
    assert first not in rendered
    assert second not in rendered


async def test_every_served_trial_string_comes_from_the_scrubbed_mapping(
    session, users, client
) -> None:
    token = "opaque_promoted_secret_4f72c9a8"
    payload = trial_result(
        trial_name=f"trial-{token}",
        trial_uri=f"file:///trials/{token}",
        task_name=f"acme/{token}",
        source=f"suite-{token}",
        agent_info={
            "name": f"agent-{token}",
            "version": f"version-{token}",
            "model_info": {
                "name": f"model-{token}",
                "provider": f"provider-{token}",
            },
        },
        verifier_result={"rewards": {f"dimension-{token}": 1.0}},
        verifier_environment_mode=f"mode-{token}",
        exception_info={
            "exception_type": f"Failure-{token}",
            "exception_message": f"message-{token}",
        },
    )

    await ingest_trial_result(
        session,
        payload,
        submitted_by=users["contributor"],
        scrub=Scrubber([token]),
    )

    trial = await session.get(Trial, payload["id"])
    agent = await session.get(Agent, trial.agent_id)
    model = await session.get(Model, trial.model_id)
    cost = await session.get(CostAttribution, trial.trial_id)
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    stored = json.dumps(
        {
            "trial": {
                column: getattr(trial, column)
                for column in (
                    "trial_name",
                    "trial_uri",
                    "task_name",
                    "dataset_source",
                    "agent_name",
                    "agent_version",
                    "model_name",
                    "model_provider",
                    "verifier_environment_mode",
                    "exception_type",
                )
            },
            "agent": {"name": agent.name, "version": agent.version},
            "model": {"name": model.name, "provider": model.provider},
            "cost_model": cost.model_name,
            "reward_dimension": reward.dimension,
            "payload": trial.harbor_payload,
        },
        default=str,
    )
    assert token not in stored
    assert trial.task_digest == DIGEST
    assert trial.exception_type is not None

    headers = {"X-Dev-User": users["contributor"]}
    listing = await client.get("/trials?failed_only=true", headers=headers)
    detail = await client.get(f"/trials/{trial.trial_id}", headers=headers)
    assert listing.status_code == 200
    assert detail.status_code == 200
    assert token not in listing.text
    assert token not in detail.text


@pytest.mark.parametrize(
    ("identity", "error"),
    [("trial_id", "id contains credential material"), ("task_digest", "task digest")],
)
async def test_structural_trial_identity_is_refused_instead_of_redacted(
    session, users, identity: str, error: str
) -> None:
    payload = trial_result()
    secret = str(payload["id"]) if identity == "trial_id" else DIGEST

    with pytest.raises(ValueError, match=error):
        await ingest_trial_result(session, payload, scrub=Scrubber([secret]))

    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(Agent)) == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(Model)) == 0


async def test_rewards_are_flattened_into_queryable_rows(session, users) -> None:
    """A reward map inside jsonb is not queryable across trials.

    Flattening is what makes "every trial that scored below 0.5 on accuracy" a
    query rather than a scan of every payload in the table.
    """
    payload = trial_result()
    await ingest_trial_result(session, payload)

    rows = {
        row.dimension: row.value
        for row in await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == payload["id"])
        )
    }
    assert rows == {"reward": 1.0, "accuracy": 0.75}

    low = list(
        await session.scalars(
            sa.select(TrialReward.trial_id).where(
                TrialReward.dimension == "accuracy", TrialReward.value < 0.8
            )
        )
    )
    assert len(low) == 1


async def test_errored_judge_dimension_is_stored_without_a_false_zero(
    session, users
) -> None:
    payload = trial_result(verifier_result={"rewards": {"programmatic": 1.0}})
    evidence = _TrialEvidence(
        reward_errors={
            "judged": {
                "status": "errored",
                "kind": "llm",
                "error": "RateLimitError: provider overloaded",
                "attempts": 3,
            }
        }
    )

    await ingest_trial_result(session, payload, _evidence=evidence)

    rows = {
        row.dimension: row
        for row in await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == payload["id"])
        )
    }
    assert rows["programmatic"].status == "scored"
    assert rows["programmatic"].value == 1.0
    assert rows["judged"].status == "errored"
    assert rows["judged"].value is None
    assert rows["judged"].attempts == 3
    assert "overloaded" in rows["judged"].error


async def test_multi_step_rewards_are_namespaced_by_step(session, users) -> None:
    """Two steps scoring the same dimension must not collide into one row."""
    payload = trial_result(
        verifier_result=None,
        agent_result=None,
        step_results=[
            {
                "step_name": "setup",
                "agent_result": {"n_input_tokens": 100, "cost_usd": 0.01},
                "verifier_result": {"rewards": {"reward": 1.0}},
            },
            {
                "step_name": "solve",
                "agent_result": {"n_input_tokens": 500, "cost_usd": 0.09},
                "verifier_result": {"rewards": {"reward": 0.5}},
            },
        ],
    )
    await ingest_trial_result(session, payload)

    rows = {
        row.dimension: row.value
        for row in await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == payload["id"])
        )
    }
    assert rows == {"setup/reward": 1.0, "solve/reward": 0.5}

    # Totals sum across steps, exactly as `compute_token_cost_totals` does.
    trial = await session.get(Trial, payload["id"])
    assert trial.n_input_tokens == 600
    assert trial.cost_usd == pytest.approx(0.10)


async def test_duplicate_and_unnamed_step_rewards_use_stable_ordinals(
    session, users
) -> None:
    payload = trial_result(
        verifier_result=None,
        agent_result=None,
        step_results=[
            {"verifier_result": {"rewards": {"quality": 0.1}}},
            {"verifier_result": {"rewards": {"quality": 0.2}}},
            {
                "step_name": "review",
                "verifier_result": {"rewards": {"quality": 0.3}},
            },
            {
                "step_name": "review",
                "verifier_result": {"rewards": {"quality": 0.4}},
            },
        ],
    )

    await ingest_trial_result(session, payload)
    await ingest_trial_result(session, payload)

    rows = dict(
        (
            await session.execute(
                sa.select(TrialReward.dimension, TrialReward.value).where(
                    TrialReward.trial_id == payload["id"]
                )
            )
        )
        .tuples()
        .all()
    )
    assert rows == {
        "step[1]/quality": 0.1,
        "step[2]/quality": 0.2,
        "review[3]/quality": 0.3,
        "review[4]/quality": 0.4,
    }


async def test_reingest_without_reward_evidence_preserves_existing_rows(
    session, users
) -> None:
    payload = trial_result(verifier_result={"rewards": {"quality": 0.8}})
    await ingest_trial_result(session, payload)

    stripped = dict(payload)
    stripped.pop("verifier_result", None)
    stripped.pop("step_results", None)
    await ingest_trial_result(session, stripped)

    rows = dict(
        (
            await session.execute(
                sa.select(TrialReward.dimension, TrialReward.value).where(
                    TrialReward.trial_id == payload["id"]
                )
            )
        )
        .tuples()
        .all()
    )
    assert rows == {"quality": 0.8}


async def test_explicit_reward_map_authoritatively_replaces_existing_rows(
    session, users
) -> None:
    payload = trial_result(verifier_result={"rewards": {"quality": 0.8, "legacy": 0.4}})
    await ingest_trial_result(session, payload)

    updated = dict(payload)
    updated["verifier_result"] = {"rewards": {"replacement": 0.25}}
    updated.pop("step_results", None)
    await ingest_trial_result(session, updated)

    rows = dict(
        (
            await session.execute(
                sa.select(TrialReward.dimension, TrialReward.value).where(
                    TrialReward.trial_id == payload["id"]
                )
            )
        )
        .tuples()
        .all()
    )
    assert rows == {"replacement": 0.25}


async def test_scored_aggregate_ignores_its_same_named_dependent_error(
    session, users, submission
) -> None:
    payload = trial_result(
        verifier_result={"rewards": {"reward": 1.0, "programmatic": 1.0}}
    )
    evidence = _TrialEvidence(
        reward_errors={
            "reward": {
                "status": "errored",
                "kind": "aggregate",
                "error": "depends on incomplete dimension(s): judged",
                "attempts": 0,
            },
            "judged": {
                "status": "errored",
                "kind": "llm",
                "error": "judge unavailable",
                "attempts": 3,
            },
        }
    )

    summary = await ingest_job_result(
        session,
        submission.job_id,
        job_result([payload]),
        _trial_candidates=[_TrialCandidate(payload, evidence)],
    )

    assert summary.n_trials == 1
    assert summary.n_quarantined == 0
    rows = {row.dimension: row for row in await session.scalars(sa.select(TrialReward))}
    assert rows["reward"].status == "scored"
    assert rows["reward"].value == 1.0
    assert rows["programmatic"].status == "scored"
    assert rows["judged"].status == "errored"


async def test_unmeasured_totals_stay_null(session, users) -> None:
    """None and 0 are different claims.

    A trial that reported no token counts must not look like one that used no
    tokens -- the second is a cost report, the first is a gap in it.
    """
    payload = trial_result(agent_result=None, step_results=None)
    await ingest_trial_result(session, payload)

    trial = await session.get(Trial, payload["id"])
    assert trial.n_input_tokens is None
    assert trial.cost_usd is None


async def test_a_failed_trial_records_its_exception_type(session, users) -> None:
    payload = trial_result(
        verifier_result=None,
        exception_info={
            "exception_type": "TimeoutError",
            "exception_message": "agent exceeded 1800s",
            "exception_traceback": "...",
            "occurred_at": datetime(2026, 8, 17, 10, 4, tzinfo=UTC).isoformat(),
        },
    )
    await ingest_trial_result(session, payload)

    trial = await session.get(Trial, payload["id"])
    assert trial.exception_type == "TimeoutError"
    # The message and traceback stay in the payload: we filter on the type and
    # read the rest.
    assert "1800s" in trial.harbor_payload["exception_info"]["exception_message"]


async def test_ingest_is_idempotent(session, users) -> None:
    """The same result.json twice is one trial and one set of rewards."""
    payload = trial_result()
    await ingest_trial_result(session, payload)
    await ingest_trial_result(session, payload)

    trials = await session.scalar(sa.select(sa.func.count()).select_from(Trial))
    rewards = await session.scalar(sa.select(sa.func.count()).select_from(TrialReward))
    assert trials == 1
    assert rewards == 2


async def test_a_regrade_replaces_rewards_rather_than_merging(session, users) -> None:
    """A regrade is authoritative.

    Merging would leave a stale dimension behind, showing a score the verifier
    no longer emits.
    """
    payload = trial_result()
    await ingest_trial_result(session, payload)

    regraded = dict(payload)
    regraded["verifier_result"] = {"rewards": {"reward": 0.0}}
    await ingest_trial_result(session, regraded)

    rows = {
        row.dimension: row.value
        for row in await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == payload["id"])
        )
    }
    assert rows == {"reward": 0.0}


async def test_trials_resolve_to_the_task_they_ran(
    session, users, indexed_task
) -> None:
    """Content addressing paying off.

    The trial names the exact bytes it ran, so the join to our index needs no
    lookup table and no naming convention.
    """
    payload = trial_result(task_checksum=indexed_task.digest)
    await ingest_trial_result(session, payload)

    trial = await session.get(Trial, payload["id"])
    assert trial.task_id == indexed_task.task_id


async def test_trial_ingest_can_preserve_a_digest_without_resolving_a_task(
    session, users, indexed_task
) -> None:
    """A draft gate may share bytes with a Task without becoming that Task."""
    payload = trial_result(_lock_task_digest=indexed_task.digest)

    await ingest_trial_result(session, payload, resolve_task_by_digest=False)

    trial = await session.get(Trial, payload["id"])
    assert trial.task_digest == indexed_task.digest
    assert trial.task_id is None


async def test_an_unknown_digest_still_records_the_trial(session, users) -> None:
    """A local task we never indexed is a legitimate case.

    Refusing the trial would lose the run rather than the ambiguity.
    """
    payload = trial_result(_lock_task_digest="sha256:" + "f" * 64)
    await ingest_trial_result(session, payload)

    trial = await session.get(Trial, payload["id"])
    assert trial.task_id is None
    assert trial.task_digest is not None


async def test_a_malformed_lock_digest_is_dropped_not_fatal(session, users) -> None:
    """Losing a join for one trial beats losing a whole job's results.

    A malformed digest would fail the column's CHECK constraint and take the
    entire ingest down with it. The bare-hex checksum beside it is unaffected --
    it carries no format constraint precisely because Harbor's value has no
    prefix.
    """
    payload = trial_result(_lock_task_digest="not-a-digest")
    await ingest_trial_result(session, payload)

    trial = await session.get(Trial, payload["id"])
    assert trial.task_digest is None
    assert trial.task_checksum == CHECKSUM


async def test_agents_and_models_are_interned(session, users) -> None:
    """Dimension tables, not repeated strings.

    "Every trial run by claude-code at any version" is a question the catalog
    asks constantly.
    """
    await ingest_trial_result(session, trial_result())
    await ingest_trial_result(session, trial_result())

    agents = list(await session.scalars(sa.select(Agent)))
    models = list(await session.scalars(sa.select(Model)))
    assert len(agents) == 1
    assert (agents[0].name, agents[0].version) == ("claude-code", "1.4.2")
    assert len(models) == 1
    assert (models[0].name, models[0].provider) == ("claude-opus-5", "anthropic")


async def test_a_model_with_no_provider_gets_harbors_sentinel(session, users) -> None:
    """`-m gpt-5.4` with no `<provider>/` prefix.

    Harbor's own DB defaults this to 'unknown'; reusing their sentinel rather
    than NULL keeps the unique constraint working, since NULLs never conflict
    and would intern a duplicate on every trial.
    """
    payload = trial_result(
        agent_info={
            "name": "codex",
            "version": "2.0",
            "model_info": {"name": "gpt-5.4", "provider": None},
        }
    )
    await ingest_trial_result(session, payload)
    await ingest_trial_result(
        session, trial_result(**{"agent_info": payload["agent_info"]})
    )

    models = list(
        await session.scalars(sa.select(Model).where(Model.name == "gpt-5.4"))
    )
    assert len(models) == 1
    assert models[0].provider == UNKNOWN_PROVIDER


# --------------------------------------------------------------------------
# jobs
# --------------------------------------------------------------------------


async def test_job_stats_are_promoted_and_the_payload_kept(
    session, users, submission
) -> None:
    trials = [trial_result(), trial_result()]
    summary = await ingest_job_result(
        session, submission.job_id, job_result(trials), submitted_by="dev-contributor"
    )

    assert summary.n_trials == 2
    job = await session.get(Job, submission.job_id)
    assert job.n_completed_trials == 2
    assert job.n_total_trials == 2
    assert job.n_input_tokens == 2400
    assert job.cost_usd == pytest.approx(0.84)


async def test_quality_association_is_locked_once_per_multi_trial_job(
    session, users, submission, engine
) -> None:
    quality_queries = 0

    def count_quality_query(*args) -> None:
        nonlocal quality_queries
        statement = args[2]
        if "FROM draft_quality_check_runs" in statement and "FOR UPDATE" in statement:
            quality_queries += 1

    sa.event.listen(engine.sync_engine, "before_cursor_execute", count_quality_query)
    try:
        await ingest_job_result(
            session,
            submission.job_id,
            job_result([trial_result(), trial_result(), trial_result()]),
        )
    finally:
        sa.event.remove(
            engine.sync_engine, "before_cursor_execute", count_quality_query
        )

    assert quality_queries == 1


async def test_pass_at_k_is_never_recomputed(session, users, submission) -> None:
    """Harbor computes pass@k. We store it and do not touch it.

    There is deliberately no column for it: a column invites recomputation, and
    the moment we recompute, our number and theirs start disagreeing in front
    of a customer (D11, SPEC 8.7).
    """
    result = job_result([trial_result()])
    await ingest_job_result(session, submission.job_id, result)

    job = await session.get(Job, submission.job_id)
    assert not hasattr(job, "pass_at_k")
    evals = job.harbor_payload["stats"]["evals"]
    assert evals["claude-code__claude-opus-5__acme/benchmark-v1"]["pass_at_k"] == {
        "1": 1.0
    }


async def test_trial_results_are_not_duplicated_into_the_job_payload(
    session, users, submission
) -> None:
    """They become rows. Keeping the array too would make a 5,000-trial job's
    row unreadable for no query anyone runs."""
    await ingest_job_result(
        session, submission.job_id, job_result([trial_result(), trial_result()])
    )
    job = await session.get(Job, submission.job_id)
    assert "trial_results" not in job.harbor_payload
    assert job.harbor_payload["stats"]["n_completed_trials"] == 2


async def test_job_ingest_is_idempotent(session, users, submission) -> None:
    """An identical same-job replay still accepts each trial."""
    result = job_result([trial_result(), trial_result()])
    initial = await ingest_job_result(session, submission.job_id, result)
    replay = await ingest_job_result(session, submission.job_id, result)
    assert replay.n_trials == initial.n_trials == 2
    assert replay.quarantined == ()

    jobs = await session.scalar(sa.select(sa.func.count()).select_from(Job))
    trials = await session.scalar(sa.select(sa.func.count()).select_from(Trial))
    assert jobs == 1
    assert trials == 2


def _trial_output(root: Path, job: JobSubmission, payloads: list[dict]) -> Path:
    """Write ordinary trial outputs for the local or graded-in-place test job."""
    output = root
    if job.environment == "gcpbatch":
        output = root / str(job.job_id) / "agent" / "jobs" / str(job.job_id)
    for payload in payloads:
        trial_dir = output / payload["trial_name"]
        trial_dir.mkdir(parents=True)
        (trial_dir / "result.json").write_text(json.dumps(payload))
    if job.environment == "gcpbatch":
        from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
        from ge_core.gcp_batch.manifest import BatchPhase
        from ge_core.harbor.batch_evidence import tree_digest

        job_root = output.parents[2]
        phase_root = job_root / "agent"
        state = phase_root / "evidence" / (".harbor-state-" + "a" * 32)
        state.mkdir(parents=True)
        (state / "hmac.key").write_bytes(b"test")
        (state / "child-exit.json").write_text("{}")
        handle = GcpBatchHandle(
            job_id=job.job_id,
            project="p",
            region="r",
            bucket="b",
            phase=BatchPhase.AGENT,
            agent=PhaseRecord(
                state="SUCCEEDED",
                harbor_status="succeeded",
                output_digest=tree_digest(phase_root),
            ),
            graded_in_place=True,
        )
        (job_root / "handle.json").write_text(handle.model_dump_json())
    return output


async def _trial_write_snapshot(
    session: AsyncSession, trial_id: UUID
) -> tuple[list[str], ...]:
    """Read every stored column of the trial, reward, and cost rows as JSON text."""
    snapshots = []
    for model in (Trial, TrialReward, CostAttribution):
        table = model.__table__
        statement = (
            sa.select(sa.cast(sa.func.row_to_json(table.table_valued()), sa.Text))
            .select_from(table)
            .where(table.c.trial_id == trial_id)
            .order_by(*table.primary_key.columns)
        )
        snapshots.append(list(await session.scalars(statement)))
    return tuple(snapshots)


@pytest.mark.parametrize("environment", ["docker", "gcpbatch"])
async def test_ingest_quarantines_a_trial_owned_by_another_job(
    session, users, submission, tmp_path: Path, environment: str
) -> None:
    """One duplicate UUID leaves the original rows intact and the sibling ingests."""
    original = trial_result()
    trial_id = UUID(original["id"])
    await ingest_job_result(session, submission.job_id, job_result([original]))
    before = await _trial_write_snapshot(session, trial_id)
    assert all(before)
    incoming = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment=environment,
        harbor_job_config={},
    )
    session.add(incoming)
    await session.flush()
    duplicate = trial_result(id=original["id"], verifier_result=None)
    sibling = trial_result()
    output = _trial_output(tmp_path, incoming, [duplicate, sibling])

    summary = await ingest_job_result(
        session,
        incoming.job_id,
        job_result([duplicate, sibling], trial_results=[]),
        output_dir=output,
    )

    assert [(item.trial_id, item.reason) for item in summary.quarantined] == [
        (trial_id, "trial-job-mismatch")
    ]
    assert summary.n_trials == 1
    assert await _trial_write_snapshot(session, trial_id) == before
    stored_sibling = await session.get(Trial, UUID(sibling["id"]))
    assert stored_sibling is not None and stored_sibling.job_id == incoming.job_id
    if environment == "gcpbatch":
        assert (
            stored_sibling.harbor_payload["_ge_evidence_authority"] == "batch_attested"
        )


async def test_receipt_replay_refuses_a_trial_owned_by_another_job(
    session, users, submission, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Receipt authority cannot make another job's trial eligible for replay."""
    original = trial_result()
    trial_id = UUID(original["id"])
    evidence = _TrialEvidence(authority="batch_attested", receipt_digest=DIGEST)
    candidate = _TrialCandidate(result=original, evidence=evidence)
    await ingest_job_result(
        session,
        submission.job_id,
        job_result([original]),
        _trial_candidates=[candidate],
    )
    before = await _trial_write_snapshot(session, trial_id)
    incoming = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        harbor_job_config={},
    )
    session.add(incoming)
    await session.flush()
    payload = job_result([])
    await ingest_job_result(session, incoming.job_id, payload)
    backfill = AsyncMock(wraps=results_service._backfill_replayed_usage)
    monkeypatch.setattr(results_service, "_backfill_replayed_usage", backfill)

    summary = await ingest_job_result(
        session, incoming.job_id, payload, _trial_candidates=[candidate]
    )

    assert [(item.trial_id, item.reason) for item in summary.quarantined] == [
        (trial_id, "trial-job-mismatch")
    ]
    assert summary.n_trials == 0
    backfill.assert_not_awaited()
    assert await _trial_write_snapshot(session, trial_id) == before


async def test_grading_retry_ingests_a_new_trial_and_preserves_its_source(
    session, users, submission
) -> None:
    """A regrade's lineage is distinct from the trial UUID it stores."""
    original = trial_result()
    source_trial_id = UUID(original["id"])
    await ingest_job_result(session, submission.job_id, job_result([original]))
    before = await _trial_write_snapshot(session, source_trial_id)
    retry = JobSubmission(
        submitted_by=submission.submitted_by,
        status=RunStatus.RUNNING,
        harbor_job_config={},
        retry_of_trial_id=source_trial_id,
        source_agent_job_id=submission.job_id,
    )
    session.add(retry)
    await session.flush()
    regraded = trial_result(trial_name=original["trial_name"])

    summary = await ingest_job_result(session, retry.job_id, job_result([regraded]))

    assert summary.n_trials == 1 and summary.quarantined == ()
    stored = await session.get(Trial, UUID(regraded["id"]))
    assert stored is not None and stored.job_id == retry.job_id
    assert await _trial_write_snapshot(session, source_trial_id) == before


async def test_cost_is_attributed_per_trial_and_deduplicated(
    session, users, submission
) -> None:
    """`CostMeter.record` must be idempotent per trial.

    Primary-keying `cost_attribution` on `trial_id` makes that true rather than
    intended -- a duplicate LiteLLM webhook becomes a conflict the upsert
    absorbs instead of double-billing a contributor.
    """
    result = job_result([trial_result()])
    await ingest_job_result(
        session,
        submission.job_id,
        result,
        submitted_by="dev-contributor",
        litellm_key="sk-virtual-123",
    )
    await ingest_job_result(
        session,
        submission.job_id,
        result,
        submitted_by="dev-contributor",
        litellm_key="sk-virtual-123",
    )

    rows = list(await session.scalars(sa.select(CostAttribution)))
    assert len(rows) == 1
    assert rows[0].user_id == "dev-contributor"
    assert rows[0].litellm_key == "sk-virtual-123"
    assert rows[0].cost_usd == pytest.approx(0.42)


@pytest.fixture
async def indexed_task(session, users):
    from ge_api.db.tables import Task

    task = Task(
        org="acme",
        name="widget",
        version=1,
        digest=DIGEST,
        contributor_id="dev-contributor",
        title="Widget",
        domain="office",
    )
    session.add(task)
    await session.flush()
    return task


# --------------------------------------------------------------------------
# reading trials off disk -- the shape a real `harbor run` leaves behind
# --------------------------------------------------------------------------


def write_job_output(root: Path, trials: list[dict]) -> Path:
    """Lay out a job output directory the way Harbor actually does.

    `<job_dir>/<trial_name>/result.json` + `lock.json` per trial, and a job
    `result.json` that carries stats but **no** `trial_results`. That omission
    is the real behaviour, verified against `harbor run`; a fixture that
    included them would test a code path Harbor never exercises.
    """
    root.mkdir(parents=True, exist_ok=True)
    for payload in trials:
        trial_dir = root / payload["trial_name"]
        trial_dir.mkdir(parents=True, exist_ok=True)
        digest = payload.pop("_lock_task_digest", None)
        (trial_dir / "result.json").write_text(json.dumps(payload))
        (trial_dir / "lock.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "task": {
                        "name": payload["task_name"].split("/")[-1],
                        "type": "local",
                        "digest": digest,
                    },
                }
            )
        )
    document = job_result(trials)
    document.pop("trial_results")
    (root / "result.json").write_text(json.dumps(document))
    return root


async def test_reads_trials_from_disk_when_the_document_omits_them(
    session, users, submission, tmp_path
) -> None:
    """The bug a fake runner could not catch.

    Harbor's persisted job `result.json` has no `trial_results` key at all. An
    ingest that trusted the document recorded a job with correct counters and
    zero trials, and reported success.
    """
    output = write_job_output(tmp_path / "job", [trial_result(), trial_result()])
    document = json.loads((output / "result.json").read_text())
    assert "trial_results" not in document

    summary = await ingest_job_result(
        session, submission.job_id, document, output_dir=output
    )

    assert summary.n_trials == 2
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 2


async def test_reward_error_sidecar_reaches_trial_rewards(
    session, users, submission, tmp_path
) -> None:
    payload = trial_result(verifier_result={"rewards": {"programmatic": 1.0}})
    output = write_job_output(tmp_path / "job", [payload])
    trial_dir = output / payload["trial_name"] / "verifier"
    trial_dir.mkdir()
    (trial_dir / "reward-errors.json").write_text(
        json.dumps(
            {
                "judged": {
                    "status": "errored",
                    "kind": "llm",
                    "error": "judge timed out",
                    "attempts": 3,
                }
            }
        )
    )
    document = json.loads((output / "result.json").read_text())

    await ingest_job_result(session, submission.job_id, document, output_dir=output)

    errored = await session.scalar(
        sa.select(TrialReward).where(TrialReward.dimension == "judged")
    )
    assert errored is not None
    assert errored.status == "errored"
    assert errored.value is None
    assert errored.attempts == 3
    assert errored.kind == "llm"


async def test_untrusted_reward_error_kind_is_not_persisted(session, users) -> None:
    secret_kind = "sk-proj-" + "SensitiveKind9" * 2
    payload = trial_result(verifier_result={"rewards": {}})
    evidence = _TrialEvidence(
        reward_errors={
            "judged": {
                "status": "errored",
                "kind": secret_kind,
                "error": "future verifier category",
            }
        }
    )

    await ingest_trial_result(session, payload, _evidence=evidence)

    row = await session.scalar(
        sa.select(TrialReward).where(TrialReward.dimension == "judged")
    )
    assert row is not None
    assert row.kind == "unknown"
    assert secret_kind not in json.dumps(
        (await session.get(Trial, payload["id"])).harbor_payload
    )


async def test_multi_step_reward_error_sidecars_are_namespaced(
    session, users, submission, tmp_path
) -> None:
    payload = trial_result(
        verifier_result={"rewards": {"programmatic": 1.0}},
        step_results=[
            {
                "step_name": "analyze",
                "verifier_result": {"rewards": {"programmatic": 0.5}},
            }
        ],
    )
    output = write_job_output(tmp_path / "job", [payload])
    verifier_dir = output / payload["trial_name"] / "steps/analyze/verifier"
    verifier_dir.mkdir(parents=True)
    (verifier_dir / "reward-errors.json").write_text(
        json.dumps(
            {
                "judged": {
                    "status": "errored",
                    "error": "provider overloaded",
                    "attempts": 3,
                }
            }
        )
    )
    document = json.loads((output / "result.json").read_text())

    await ingest_job_result(session, submission.job_id, document, output_dir=output)

    rows = {row.dimension: row for row in await session.scalars(sa.select(TrialReward))}
    assert rows["analyze/programmatic"].value == 0.5
    assert rows["analyze/judged"].status == "errored"
    assert rows["analyze/judged"].attempts == 3
    assert rows["analyze/judged"].kind == "unknown"


async def test_malformed_reward_error_sidecar_persists_verifier_error(
    session, users, submission, tmp_path
) -> None:
    payload = trial_result(verifier_result={"rewards": {"programmatic": 1.0}})
    output = write_job_output(tmp_path / "job", [payload])
    verifier_dir = output / payload["trial_name"] / "verifier"
    verifier_dir.mkdir()
    (verifier_dir / "reward-errors.json").write_text("{not-json")
    document = json.loads((output / "result.json").read_text())

    await ingest_job_result(session, submission.job_id, document, output_dir=output)

    row = await session.scalar(
        sa.select(TrialReward).where(TrialReward.dimension == "__verifier__")
    )
    assert row is not None
    assert row.status == "errored"
    assert row.value is None
    assert row.error == "reward-errors.json is present but unreadable or malformed"
    assert row.kind == "verifier"


async def test_unreadable_reward_error_sidecar_persists_verifier_error(
    session, users, submission, tmp_path, monkeypatch
) -> None:
    payload = trial_result(verifier_result={"rewards": {"programmatic": 1.0}})
    output = write_job_output(tmp_path / "job", [payload])
    verifier_dir = output / payload["trial_name"] / "verifier"
    verifier_dir.mkdir()
    sidecar = verifier_dir / "reward-errors.json"
    sidecar.write_text("{}")
    document = json.loads((output / "result.json").read_text())
    original_read_text = Path.read_text

    def denied(path: Path, *args, **kwargs):
        if path == sidecar:
            raise PermissionError("sidecar mode denies verifier reader")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", denied)
    await ingest_job_result(session, submission.job_id, document, output_dir=output)

    row = await session.scalar(
        sa.select(TrialReward).where(TrialReward.dimension == "__verifier__")
    )
    assert row is not None
    assert row.status == "errored"
    assert row.value is None
    assert row.error == "reward-errors.json is present but unreadable or malformed"
    assert row.kind == "verifier"


async def test_disk_trials_resolve_through_their_lock_files(
    session, users, submission, tmp_path, indexed_task
) -> None:
    """The lock digest travels with the trial, so the join survives the trip."""
    output = write_job_output(
        tmp_path / "job", [trial_result(_lock_task_digest=indexed_task.digest)]
    )
    document = json.loads((output / "result.json").read_text())

    await ingest_job_result(session, submission.job_id, document, output_dir=output)

    trial = await session.scalar(sa.select(Trial))
    assert trial.task_id == indexed_task.task_id


async def test_a_corrupt_trial_file_does_not_sink_the_job(
    session, users, submission, tmp_path
) -> None:
    """One unreadable trial must not cost us the other four thousand."""
    output = write_job_output(tmp_path / "job", [trial_result(), trial_result()])
    corrupt = next(output.glob("*/result.json"))
    corrupt.write_text("{ this is not json")

    document = json.loads((output / "result.json").read_text())
    summary = await ingest_job_result(
        session, submission.job_id, document, output_dir=output
    )

    assert summary.n_trials == 1
    assert summary.n_unreadable == 1
    assert summary.n_quarantined == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 1


async def test_refused_trial_is_quarantined_without_rolling_back_siblings(
    session, users, submission
) -> None:
    valid = trial_result(verifier_result={"rewards": {"quality": 1.0}})
    refused = trial_result(
        verifier_result={
            "rewards": {
                "sk-proj-" + "FirstCredential9" * 2: 0.2,
                "sk-proj-" + "SecondCredential8" * 2: 0.8,
            }
        }
    )

    summary = await ingest_job_result(
        session, submission.job_id, job_result([valid, refused])
    )

    assert summary.n_trials == 1
    assert summary.n_quarantined == 1
    assert str(summary.quarantined[0].trial_id) == refused["id"]
    assert summary.quarantined[0].reason == "reward-dimension-collision"
    assert await session.get(Trial, valid["id"]) is not None
    assert await session.get(Trial, refused["id"]) is None
    rewards = list(await session.scalars(sa.select(TrialReward)))
    assert [(row.dimension, row.value) for row in rewards] == [("quality", 1.0)]


async def test_a_missing_output_directory_is_not_an_error(
    session, users, submission, tmp_path
) -> None:
    """A job that produced nothing still gets its row.

    The counters are what tell an operator the job ran and yielded no trials;
    raising here would lose that.
    """
    summary = await ingest_job_result(
        session, submission.job_id, job_result([]), output_dir=tmp_path / "absent"
    )
    assert summary.n_trials == 0
    assert await session.get(Job, submission.job_id) is not None


# --------------------------------------------------------------------------
# credential source (SPEC 5.3c, D14)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("source", list(CredentialSource))
async def test_every_credential_tier_round_trips(
    session, users, submission, source: CredentialSource
) -> None:
    """Each tier is writable and reads back as itself.

    Parametrised over the enum rather than spot-checked, so adding a fifth tier
    to `CredentialSource` without a migration fails here instead of at the
    first write in production.
    """
    await ingest_job_result(
        session,
        submission.job_id,
        job_result([trial_result()]),
        submitted_by="dev-contributor",
        credential_source=source,
    )

    row = await session.scalar(sa.select(CostAttribution))
    trial = await session.scalar(sa.select(Trial))
    assert row.credential_source is source
    assert trial.credential_source is source
    # Every *recorded* tier is eligible since the 2026-08-26 ruling; only
    # `unknown` is not, and for a reason about evidence rather than payment.
    # Expressed against `UNKNOWN` rather than listing the eligible tiers, so a
    # fifth tier added without a decision fails here instead of quietly
    # inheriting eligibility.
    assert row.delivery_eligible is (source is not CredentialSource.UNKNOWN)


async def test_a_caller_that_says_nothing_gets_unknown_not_platform(
    session, users, submission
) -> None:
    """The default has to be the answer that refuses delivery.

    A writer that has not been taught about credentials must not be able to
    produce a row that reads as attributed. Ignorance is recorded as ignorance.

    This survived the 2026-08-26 widening unchanged, which is the point of it:
    the ruling removed every objection about *which* credential paid, and this
    objection was never about that. A run nobody attributed has no receipt
    chain to deliver on.
    """
    await ingest_job_result(
        session,
        submission.job_id,
        job_result([trial_result()]),
        submitted_by="dev-contributor",
    )

    row = await session.scalar(sa.select(CostAttribution))
    trial = await session.scalar(sa.select(Trial))
    assert row.credential_source is CredentialSource.UNKNOWN
    assert trial.credential_source is CredentialSource.UNKNOWN
    assert not row.delivery_eligible


async def test_costless_trial_retains_credential_source(
    session, users, submission
) -> None:
    payload = trial_result(agent_result=None)

    await ingest_job_result(
        session,
        submission.job_id,
        job_result([payload]),
        credential_source=CredentialSource.BYO_OAUTH,
    )

    trial = await session.get(Trial, payload["id"])
    assert trial.credential_source is CredentialSource.BYO_OAUTH
    assert await session.get(CostAttribution, payload["id"]) is None


async def test_costless_reingest_keeps_trial_and_later_cost_source_identical(
    session, users, submission
) -> None:
    payload = trial_result(agent_result=None)
    await ingest_job_result(
        session,
        submission.job_id,
        job_result([payload]),
        credential_source=CredentialSource.BYO_OAUTH,
    )

    payload["agent_result"] = trial_result()["agent_result"]
    await ingest_job_result(
        session,
        submission.job_id,
        job_result([payload]),
        credential_source=CredentialSource.OWNER_KEYS,
    )

    trial = await session.get(Trial, payload["id"])
    cost = await session.get(CostAttribution, payload["id"])
    await session.refresh(trial)
    assert trial.credential_source is CredentialSource.BYO_OAUTH
    assert cost.credential_source is CredentialSource.BYO_OAUTH


async def test_harbor_payload_cannot_claim_credential_provenance(
    session, users, submission
) -> None:
    payload = trial_result(credential_source="platform")

    await ingest_job_result(
        session,
        submission.job_id,
        job_result([payload]),
        credential_source=CredentialSource.BYO_OAUTH,
    )

    trial = await session.get(Trial, payload["id"])
    cost = await session.get(CostAttribution, payload["id"])
    assert trial.harbor_payload["credential_source"] == "platform"
    assert trial.credential_source is CredentialSource.BYO_OAUTH
    assert cost.credential_source is CredentialSource.BYO_OAUTH


async def test_reingest_cannot_rewrite_credential_provenance(
    session, users, submission
) -> None:
    payload = trial_result()
    await ingest_job_result(
        session,
        submission.job_id,
        job_result([payload]),
        credential_source=CredentialSource.BYO_OAUTH,
    )
    await ingest_job_result(
        session,
        submission.job_id,
        job_result([payload]),
        credential_source=CredentialSource.OWNER_KEYS,
    )

    trial = await session.get(Trial, payload["id"])
    cost = await session.get(CostAttribution, payload["id"])
    await session.refresh(trial)
    await session.refresh(cost)
    assert trial.credential_source is CredentialSource.BYO_OAUTH
    assert cost.credential_source is CredentialSource.BYO_OAUTH


async def test_trial_api_exposes_credential_source(
    session, users, submission, client
) -> None:
    payload = trial_result()
    await ingest_job_result(
        session,
        submission.job_id,
        job_result([payload]),
        submitted_by="dev-contributor",
        credential_source=CredentialSource.BYO_API_KEY,
    )

    headers = {"X-Dev-User": "dev-contributor"}
    listing = await client.get("/trials", headers=headers)
    detail = await client.get(f"/trials/{payload['id']}", headers=headers)
    assert listing.status_code == detail.status_code == 200
    assert listing.json()["items"][0]["credential_source"] == "byo_api_key"
    assert detail.json()["credential_source"] == "byo_api_key"


async def test_a_key_without_a_launch_snapshot_is_unknown(
    session, users, submission
) -> None:
    """A key alone is not authoritative evidence of who paid for the run."""
    await ingest_job_result(
        session,
        submission.job_id,
        job_result([trial_result()]),
        submitted_by="dev-contributor",
        litellm_key="sk-virtual-123",
    )

    row = await session.scalar(sa.select(CostAttribution))
    trial = await session.scalar(sa.select(Trial))
    assert row.credential_source is CredentialSource.UNKNOWN
    assert trial.credential_source is CredentialSource.UNKNOWN
    assert not row.delivery_eligible


async def test_an_explicit_byo_tier_beats_a_key_hint(
    session, users, submission
) -> None:
    """A caller that knows is believed.

    A `litellm_key` says compute routed through our infrastructure, which is
    true of BYO runs too (§5.3c meters compute for them). Inferring the tier
    from it would overwrite a fact the caller stated with a guess, and the
    recorded tier is what a cost row is attributed by -- so the explicit value
    wins.

    The eligibility assertion below flipped with the 2026-08-26 ruling, and the
    *attribution* assertion above is the one that matters here and did not:
    this test is about believing the caller, not about what eligibility then
    follows.
    """
    await ingest_job_result(
        session,
        submission.job_id,
        job_result([trial_result()]),
        submitted_by="dev-contributor",
        litellm_key="sk-virtual-123",
        credential_source=CredentialSource.BYO_OAUTH,
    )

    row = await session.scalar(sa.select(CostAttribution))
    assert row.credential_source is CredentialSource.BYO_OAUTH
    assert row.delivery_eligible


def test_delivery_eligibility_refuses_anything_it_cannot_recognise() -> None:
    """Total, and total in the safe direction.

    The predicate is meant to be callable from a place that has not finished
    thinking. Raising there would tempt the caller into a `try` whose `except`
    says yes, which is the failure this exists to prevent.

    Both directions, deliberately. Every recorded tier is eligible after the
    2026-08-26 ruling -- asserting only the refusals would let a change that
    made *everything* ineligible pass, and asserting only the acceptances would
    let one that made everything eligible pass.
    """
    assert is_delivery_eligible(CredentialSource.OWNER_KEYS)
    assert is_delivery_eligible("platform")
    assert is_delivery_eligible(CredentialSource.BYO_OAUTH)
    assert is_delivery_eligible("byo_oauth")
    assert is_delivery_eligible(CredentialSource.BYO_API_KEY)
    assert is_delivery_eligible("byo_api_key")

    # Un-attributed provenance stays refused: the receipt chain, not payment,
    # is what the rule is about.
    assert not is_delivery_eligible(CredentialSource.UNKNOWN)
    assert not is_delivery_eligible("unknown")
    assert not is_delivery_eligible(None)
    assert not is_delivery_eligible("whatever-a-future-writer-invents")


# --------------------------------------------------------------------------
# SN-U11: a remote lane is ingested from its shipped manifests
# --------------------------------------------------------------------------

RECOVERY = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"


def _shipped_batch_job(
    root: Path, job_id: UUID, *, grader_commit: str | None = None
) -> tuple[Path, str]:
    """The real recovery trial as a GCP Batch job lays it out (agent phase, the
    grader's regrade, shim state); returns the grader output and the handle."""
    import shutil

    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.harbor.batch_evidence import tree_digest

    source = next(path.parent for path in RECOVERY.glob("*/result.json"))
    agent_trial_id = uuid4()
    job_dir = root / str(job_id)
    for phase, trial_id in (("agent", agent_trial_id), ("grader", uuid4())):
        output = job_dir / phase / "jobs" / str(job_id)
        trial = output / source.name
        shutil.copytree(source, trial)
        payload = json.loads((trial / "result.json").read_text())
        payload["id"] = str(trial_id)
        (trial / "result.json").write_text(json.dumps(payload))
        lock = json.loads((trial / "lock.json").read_text())
        if phase == "grader":
            lock["source_trial"] = {
                "action": "regrade",
                "type": "local",
                "trial_id": str(agent_trial_id),
                "task": lock["task"],
            }
        (trial / "lock.json").write_text(json.dumps(lock))
        (trial / "artifacts").mkdir(exist_ok=True)
        (trial / "artifacts" / "manifest.json").write_text('{"entries":[]}')
        shutil.copy(RECOVERY / "result.json", output / "result.json")
        state = job_dir / phase / "evidence" / (".harbor-state-" + "a" * 32)
        state.mkdir(parents=True)
        (state / "hmac.key").write_bytes(b"k")
        (state / "child-exit.json").write_text("{}")
    now = datetime(2026, 10, 1, tzinfo=UTC)
    records = {
        phase: PhaseRecord(
            job_name=f"projects/p/locations/r/jobs/ge-{job_id}-{phase}",
            state="SUCCEEDED",
            harbor_status="succeeded",
            harbor_exit_code=0,
            output_digest=tree_digest(job_dir / phase),
            created_at=now,
            ended_at=now,
            harbor_commit=grader_commit if phase == "grader" else None,
        )
        for phase in ("agent", "grader")
    }
    handle = GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="r",
        bucket="b",
        phase=BatchPhase.GRADER,
        agent=records["agent"],
        grader=records["grader"],
        secret_deleted=True,
    ).model_dump_json()
    (job_dir / "handle.json").write_text(handle)
    return job_dir / "grader" / "jobs" / str(job_id), handle


async def _ingested_rows(session, job_id: UUID) -> list[object]:
    """Every row ingest wrote for *job_id*, with its own ids masked out."""
    from ge_api.db.tables import TrialCriterionResult

    trials = list(await session.scalars(sa.select(Trial).where(Trial.job_id == job_id)))
    masks = {str(job_id): "JOB"}
    for trial in trials:
        masks[str(trial.trial_id)] = "TRIAL"
        source = (trial.harbor_payload.get("_ge_agent_record") or {}).get("id")
        if source:
            masks[str(source)] = "AGENT"

    def masked(value: object) -> object:
        """*value* with every raw secret replaced by its alias."""
        text = json.dumps(value, sort_keys=True, default=str)
        for raw, alias in masks.items():
            text = text.replace(raw, alias)
        return json.loads(text)

    rows: list[object] = []
    for trial in trials:
        columns = {
            column.key: getattr(trial, column.key)
            for column in Trial.__table__.columns
            if column.key not in {"trial_id", "job_id", "created_at"}
        }
        rewards = await session.execute(
            sa.select(
                TrialReward.dimension,
                TrialReward.value,
                TrialReward.status,
                TrialReward.kind,
            )
            .where(TrialReward.trial_id == trial.trial_id)
            .order_by(TrialReward.dimension)
        )
        criteria = await session.execute(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
        rows.append(
            masked(
                {
                    "trial": columns,
                    "rewards": [list(row) for row in rewards],
                    "criteria": sorted(
                        (
                            {
                                column.key: getattr(row, column.key)
                                for column in TrialCriterionResult.__table__.columns
                                if column.key not in {"trial_id", "created_at"}
                            }
                            for row in criteria.scalars()
                        ),
                        key=lambda row: json.dumps(row, sort_keys=True, default=str),
                    ),
                }
            )
        )
    return rows


async def test_a_batch_job_ingests_the_same_rows_from_its_manifests_as_from_disk(
    session, users, tmp_path
) -> None:
    """SN-U11 golden: the same shipped job read from the bucket's manifests (no
    tree on this host) writes the rows an extracted tree on disk did."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.harbor.batch_evidence import load_phase_tree

    jobs = []
    for _ in range(2):
        job = JobSubmission(
            submitted_by="dev-contributor",
            status=RunStatus.RUNNING,
            environment="gcpbatch",
            harbor_job_config={"jobs": []},
        )
        session.add(job)
        jobs.append(job)
    await session.flush()
    document = json.loads((RECOVERY / "result.json").read_text())

    on_disk, _ = _shipped_batch_job(tmp_path / "disk", jobs[0].job_id)
    await ingest_job_result(session, jobs[0].job_id, document, output_dir=on_disk)

    shipped, handle = _shipped_batch_job(tmp_path / "vm", jobs[1].job_id)
    bucket = LocalFileStorage(tmp_path / "bucket")
    phases = [
        (
            phase,
            bucket,
            (await bucket.put_dir_layered(shipped.parents[2] / phase.value)).digest,
        )
        for phase in BatchPhase
    ]
    import shutil

    shutil.rmtree(tmp_path / "vm")  # nothing of the job is left on this host
    tree = await load_phase_tree(jobs[1].job_id, phases, handle)
    job_dir = tree.root / str(jobs[1].job_id)
    output = job_dir / "grader" / "jobs" / str(jobs[1].job_id)
    await ingest_job_result(session, jobs[1].job_id, document, output_dir=output)

    from_disk = await _ingested_rows(session, jobs[0].job_id)
    from_manifests = await _ingested_rows(session, jobs[1].job_id)
    assert from_disk and from_disk == from_manifests
    trial = from_manifests[0]["trial"]  # type: ignore[index]
    assert trial["harbor_payload"]["_ge_evidence_authority"] == "batch_attested"


async def test_ingest_names_the_harbor_that_wrote_each_record(
    session, users, submission, tmp_path
) -> None:
    """A refusal binds only while its Harbor runs, so a VM's record carries the commit
    the VM reported, a local lane's this worker's commit, and an import's none."""
    from ge_api.services.results import _read_trial_results
    from ge_core.harbor.pin import running_harbor_commit
    from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY

    output = write_job_output(tmp_path / "job", [trial_result()])
    document = json.loads((output / "result.json").read_text())
    await ingest_job_result(session, submission.job_id, document, output_dir=output)
    batch = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        harbor_job_config={"jobs": []},
    )
    session.add(batch)
    await session.flush()
    graded, _ = _shipped_batch_job(
        tmp_path / "vm", batch.job_id, grader_commit="b" * 40
    )
    recovered = json.loads((RECOVERY / "result.json").read_text())
    await ingest_job_result(session, batch.job_id, recovered, output_dir=graded)

    local = await session.scalar(
        sa.select(Trial).where(Trial.job_id == submission.job_id)
    )
    remote = await session.scalar(sa.select(Trial).where(Trial.job_id == batch.job_id))
    assert local is not None and remote is not None
    assert running_harbor_commit() is not None
    assert local.harbor_payload[HARBOR_COMMIT_KEY] == running_harbor_commit()
    assert remote.harbor_payload[HARBOR_COMMIT_KEY] == "b" * 40
    unbound = _read_trial_results(output).candidates
    assert [candidate.evidence.harbor_commit for candidate in unbound] == [None]


async def test_failed_estimate_catalog_is_attempted_once_per_job(
    session, users, submission
) -> None:
    """An optional timeout cannot repeat for every trial in the same transaction."""
    from types import SimpleNamespace

    from ge_core.harbor.trajectory_metrics import summarize_trajectories

    class Catalogs:
        """Fail the existing catalog read and count provider attempts."""

        providers = {
            "openrouter": SimpleNamespace(
                id="openrouter", harbor_model_prefix="openrouter"
            )
        }

        def __init__(self):
            """Start without a provider attempt."""
            self.calls = 0

        async def catalog(self, provider, *, freshness):
            """An unreachable provider makes estimates unavailable."""
            self.calls += 1
            raise TimeoutError

    catalog = Catalogs()
    trials = [trial_result(agent_result=None) for _ in range(2)]
    summary = summarize_trajectories(
        [{}], [{"total_prompt_tokens": 100, "total_completion_tokens": 10}]
    )
    summary["trajectories"] = [
        {
            "model_name": "openrouter/vendor/model",
            "metrics": {"total_prompt_tokens": 100, "total_completion_tokens": 10},
        }
    ]
    candidates = [
        _TrialCandidate(
            result=trial,
            evidence=_TrialEvidence(
                authority="legacy_unverified", retained_metrics=summary
            ),
        )
        for trial in trials
    ]
    await ingest_job_result(
        session,
        submission.job_id,
        job_result(trials),
        _trial_candidates=candidates,
        model_catalogs=catalog,
    )
    assert catalog.calls == 1


@pytest.mark.parametrize("gateway_spend", [None, 1.23])
async def test_harbor_price_guess_never_becomes_measured_trial_spend(
    session, users, gateway_spend
):
    """An explicit harness estimate remains visible outside the billed-cost columns."""
    from ge_core.harbor.trajectory_metrics import (
        summarize_trajectories,
        trajectory_metrics,
    )
    from ge_core.ports.gateway_route import GatewayUsage

    document = {
        "final_metrics": {
            "total_cost_usd": 0.13,
            "extra": {"cost_source": "litellm_estimate"},
        }
    }
    payload = trial_result(
        agent_result={
            "n_input_tokens": None,
            "n_cache_tokens": None,
            "n_output_tokens": None,
            "cost_usd": 0.13,
        }
    )
    summary = summarize_trajectories([document])
    summary["trajectories"] = [
        {"model_name": "claude-opus-5", "metrics": trajectory_metrics(document)}
    ]
    await ingest_trial_result(
        session,
        payload,
        _evidence=_TrialEvidence(retained_metrics=summary),
        _gateway_usage=(
            GatewayUsage(
                requests=1,
                prompt_tokens=100,
                completion_tokens=10,
                spend_usd=gateway_spend,
            )
            if gateway_spend is not None
            else None
        ),
    )
    trial = await session.get(Trial, payload["id"])
    assert trial.cost_usd == gateway_spend
    assert trial.cost_measurement_source == (
        "model_gateway_snapshot" if gateway_spend is not None else None
    )
    assert trial.harbor_payload["_ge_retained_metrics"]["estimated_cost_usd"] == (
        None if gateway_spend is not None else 0.13
    )
    attribution = await session.get(CostAttribution, trial.trial_id)
    if attribution is not None:
        assert attribution.cost_usd == gateway_spend
        assert attribution.cost_measurement_source == trial.cost_measurement_source


@pytest.mark.parametrize(
    ("costs", "existing", "reported"),
    [
        ([0.2, None], False, 1.5),
        ([0.2, 0.3], False, 1.5),
        ([0.2, None], True, None),
        ([0.2, None], True, 0),
        ([0.2, None], True, 0.4),
    ],
)
async def test_recorded_job_cost_survives_retained_trial_aggregation(
    session, submission, costs, existing, reported
):
    """A recorded aggregate is not replaced by missing or smaller trial totals."""
    from ge_core.harbor.trajectory_metrics import summarize_trajectories

    if existing:
        session.add(Job(job_id=submission.job_id, cost_usd=1.5, harbor_payload={}))
        await session.flush()
    trials = [trial_result(agent_result={"cost_usd": cost}) for cost in costs]
    payload = job_result(trials)
    if reported is None:
        payload["stats"].pop("cost_usd")
    else:
        payload["stats"]["cost_usd"] = reported
    candidates = []
    for trial, cost in zip(trials, costs, strict=True):
        metrics = {"total_prompt_tokens": 10} if cost is not None else {}
        if cost is not None:
            metrics["total_cost_usd"] = cost
        retained = summarize_trajectories([{}], [metrics])
        retained["trajectories"] = [{"metrics": metrics}]
        candidates.append(
            _TrialCandidate(
                result=trial, evidence=_TrialEvidence(retained_metrics=retained)
            )
        )
    await ingest_job_result(
        session, submission.job_id, payload, _trial_candidates=candidates
    )
    job = await session.get(Job, submission.job_id, populate_existing=True)
    assert job.cost_usd == 1.5
    summary = job.harbor_payload["_ge_retained_metrics"]
    assert summary["known_cost_usd"] == 1.5
    assert summary["cost_usd_covered_trajectories"] == 2
    assert summary["recorded_cost_scope"] == "job"
    assert summary["estimated_cost_usd"] is None
    assert summary["prompt_tokens_covered_trajectories"] == sum(
        cost is not None for cost in costs
    )
    recorded = (
        (
            await session.execute(
                sa.select(Trial.cost_usd).where(Trial.job_id == submission.job_id)
            )
        )
        .scalars()
        .all()
    )
    assert sorted(value for value in recorded if value is not None) == sorted(
        value for value in costs if value is not None
    )
    assert recorded.count(None) == costs.count(None)
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TrialReward)
            .join(Trial)
            .where(Trial.job_id == submission.job_id)
        )
        == 4
    )


@pytest.mark.parametrize(
    ("gateway_spend", "source_agent"),
    [(None, False), (0.26, False), (1.23, False), (1.23, True)],
)
async def test_copied_job_harness_estimate_yields_to_gateway_receipt(
    session, submission, gateway_spend, source_agent
):
    """Copied guesses stay estimates; job receipts need no allocation."""
    from ge_core.harbor.trajectory_metrics import (
        summarize_trajectories,
        trajectory_metrics,
    )
    from ge_core.ports.gateway_route import GatewayUsage

    document = {
        "final_metrics": {
            "total_cost_usd": 0.13,
            "extra": {"cost_source": "litellm_estimate"},
        }
    }
    trials = [trial_result(agent_result={"cost_usd": 0.13}) for _ in range(2)]
    payload = job_result(trials)
    payload["stats"]["cost_usd"] = 0.26
    candidates = []
    for trial in trials:
        summary = summarize_trajectories([document])
        summary["trajectories"] = [{"metrics": trajectory_metrics(document)}]
        candidates.append(
            _TrialCandidate(
                result=trial,
                evidence=_TrialEvidence(
                    retained_metrics=summary,
                    agent_record=trial if source_agent else None,
                ),
            )
        )
    await ingest_job_result(
        session,
        submission.job_id,
        payload,
        _trial_candidates=candidates,
        gateway_usage=(
            GatewayUsage(
                requests=2,
                prompt_tokens=100,
                completion_tokens=10,
                spend_usd=gateway_spend,
            )
            if gateway_spend is not None
            else None
        ),
    )
    job = await session.get(Job, submission.job_id, populate_existing=True)
    expected = 0.26 if source_agent else gateway_spend
    assert job.cost_usd == expected
    summary = job.harbor_payload["_ge_retained_metrics"]
    assert summary["estimated_cost_usd"] == (0.26 if gateway_spend is None else None)
    assert summary["known_cost_usd"] == expected
    costs = (
        (
            await session.execute(
                sa.select(Trial.cost_usd).where(Trial.job_id == submission.job_id)
            )
        )
        .scalars()
        .all()
    )
    assert costs == [None, None]


async def test_distinct_context_cost_is_not_discarded_because_atif_has_an_estimate(
    session, users
):
    """An estimate with another amount does not identify a recorded cost as its copy."""
    from ge_core.harbor.trajectory_metrics import (
        summarize_trajectories,
        trajectory_metrics,
    )

    document = {
        "final_metrics": {
            "total_cost_usd": 0.13,
            "extra": {"cost_source": "litellm_estimate"},
        }
    }
    summary = summarize_trajectories([document])
    summary["trajectories"] = [{"metrics": trajectory_metrics(document)}]
    payload = trial_result(agent_result={"cost_usd": 1.5})
    await ingest_trial_result(
        session, payload, _evidence=_TrialEvidence(retained_metrics=summary)
    )
    trial = await session.get(Trial, payload["id"])
    assert trial.cost_usd == 1.5
    assert trial.cost_measurement_source == "harbor_context"
    assert trial.harbor_payload["_ge_retained_metrics"]["estimated_cost_usd"] is None


@pytest.mark.parametrize(
    ("source", "amount", "incoming"),
    [
        ("model_gateway_snapshot", 0.13, None),
        ("model_gateway_snapshot", 1.23, None),
        ("model_gateway_snapshot", 1.23, 0.42),
        ("atif_final_metrics", 0.7, None),
        ("atif_final_metrics", 0.0, None),
    ],
)
async def test_reingest_preserves_recorded_trial_cost_and_ledger(
    session, users, source, amount, incoming
):
    """Missing or weaker retained evidence cannot erase an existing measurement."""
    from ge_core.harbor.trajectory_metrics import (
        summarize_trajectories,
        trajectory_metrics,
    )
    from ge_core.ports.gateway_route import GatewayUsage

    payload = trial_result(agent_result=None)
    await ingest_trial_result(
        session,
        payload,
        _evidence=(
            _TrialEvidence(atif_final_metrics={"total_cost_usd": amount})
            if source == "atif_final_metrics"
            else None
        ),
        _gateway_usage=(
            GatewayUsage(
                requests=1, prompt_tokens=100, completion_tokens=10, spend_usd=amount
            )
            if source == "model_gateway_snapshot"
            else None
        ),
    )
    document = {
        "final_metrics": {
            "total_cost_usd": 0.13,
            "extra": {"cost_source": "litellm_estimate"},
        }
    }
    summary = summarize_trajectories([document])
    summary["trajectories"] = [{"metrics": trajectory_metrics(document)}]
    updated = {**payload, "agent_result": {"cost_usd": incoming}}
    await ingest_trial_result(
        session, updated, _evidence=_TrialEvidence(retained_metrics=summary)
    )
    trial = await session.get(Trial, payload["id"], populate_existing=True)
    ledger = await session.get(CostAttribution, payload["id"], populate_existing=True)
    assert trial.cost_usd == amount
    assert trial.cost_measurement_source == source
    assert ledger.cost_usd == amount
    assert ledger.cost_measurement_source == source
    assert trial.harbor_payload["_ge_retained_metrics"]["estimated_cost_usd"] is None
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TrialReward)
            .where(TrialReward.trial_id == trial.trial_id)
        )
        == 2
    )


async def test_reingest_explicit_estimate_clears_old_trial_and_ledger_guess(
    session, users
):
    """Clearing a proven old estimate updates both mirrors and preserves grades."""
    from ge_core.harbor.trajectory_metrics import (
        summarize_trajectories,
        trajectory_metrics,
    )

    payload = trial_result(agent_result={"cost_usd": 0.13})
    await ingest_trial_result(session, payload)
    document = {
        "final_metrics": {
            "total_cost_usd": 0.13,
            "extra": {"cost_source": "litellm_estimate"},
        }
    }
    summary = summarize_trajectories([document])
    summary["trajectories"] = [{"metrics": trajectory_metrics(document)}]
    await ingest_trial_result(
        session, payload, _evidence=_TrialEvidence(retained_metrics=summary)
    )
    trial = await session.get(Trial, payload["id"], populate_existing=True)
    ledger = await session.get(CostAttribution, payload["id"], populate_existing=True)
    assert trial.cost_usd is None
    assert ledger.cost_usd is None
    assert ledger.cost_measurement_source is None
    assert trial.harbor_payload["_ge_retained_metrics"]["estimated_cost_usd"] == 0.13
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TrialReward)
            .where(TrialReward.trial_id == trial.trial_id)
        )
        == 2
    )


def _placeholder_cost_fixture(*, zero_confirmed=False, positive_second=False):
    """Create Harbor contexts with independently covered ATIF costs."""
    from ge_core.harbor.trajectory_metrics import summarize_trajectories

    second_cost = 0.3 if positive_second else 0.0
    payload = trial_result(
        agent_result=None,
        step_results=[
            {"agent_result": {"cost_usd": 0.2}},
            {"agent_result": {"cost_usd": second_cost}},
        ],
    )
    metrics = [
        {"total_cost_usd": 0.2},
        {"total_cost_usd": 0.0} if zero_confirmed else {},
    ]
    summary = summarize_trajectories([{}, {}], metrics)
    summary["trajectories"] = [{"metrics": value} for value in metrics]
    return payload, summary


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("reported", [None, 0, 0.2])
async def test_placeholder_harbor_subtotal_never_becomes_complete_job_cost(
    session, submission, legacy, reported
):
    """A default zero cannot complete a cost total on first ingest or exact replay."""
    from ge_api.services.runs import retained_trial_cost_totals

    trial_payload, retained = _placeholder_cost_fixture()
    payload = job_result([trial_payload])
    payload["stats"]["cost_usd"] = 0.2
    if legacy:
        await ingest_job_result(session, submission.job_id, payload)
    if reported is None:
        payload["stats"].pop("cost_usd")
    else:
        payload["stats"]["cost_usd"] = reported
    await ingest_job_result(
        session,
        submission.job_id,
        payload,
        _trial_candidates=[
            _TrialCandidate(
                result=trial_payload, evidence=_TrialEvidence(retained_metrics=retained)
            )
        ],
    )
    trial = await session.get(Trial, trial_payload["id"], populate_existing=True)
    ledger = await session.get(
        CostAttribution, trial_payload["id"], populate_existing=True
    )
    job = await session.get(Job, submission.job_id, populate_existing=True)
    assert trial.cost_usd is None
    assert ledger is None or ledger.cost_usd is None
    assert job.cost_usd is None
    assert await retained_trial_cost_totals(session, [submission.job_id]) == {}
    summary = job.harbor_payload["_ge_retained_metrics"]
    assert summary["known_cost_usd"] == 0.2
    assert summary["cost_usd_covered_trajectories"] == 1
    assert summary["total_trajectories"] == 2
    assert not summary.get("recorded_cost_scope")
    assert trial.harbor_payload["step_results"][1]["agent_result"]["cost_usd"] == 0
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TrialReward)
            .where(TrialReward.trial_id == trial.trial_id)
        )
        == 2
    )


@pytest.mark.parametrize(
    "receipt",
    [
        "prior_gateway",
        "prior_atif",
        "fresh_gateway",
        "distinct_job",
        "same_job_without_copy",
    ],
)
async def test_placeholder_proof_preserves_independent_recorded_cost(
    session, submission, receipt
):
    """Partial Harbor contexts cannot erase a separately recorded currency receipt."""
    from ge_core.ports.gateway_route import GatewayUsage

    trial_payload, retained = _placeholder_cost_fixture()
    gateway = GatewayUsage(
        requests=1, prompt_tokens=10, completion_tokens=1, spend_usd=0.2
    )
    if receipt in {"prior_gateway", "prior_atif"}:
        session.add(Job(job_id=submission.job_id, n_total_trials=1, harbor_payload={}))
        await session.flush()
        seed = {**trial_payload, "agent_result": None, "step_results": []}
        await ingest_trial_result(
            session,
            seed,
            job_id=submission.job_id,
            _gateway_usage=gateway if receipt == "prior_gateway" else None,
            _evidence=_TrialEvidence(atif_final_metrics={"total_cost_usd": 0.2})
            if receipt == "prior_atif"
            else None,
        )
    if receipt in {"distinct_job", "same_job_without_copy"}:
        amount = 1.5 if receipt == "distinct_job" else 0.2
        session.add(Job(job_id=submission.job_id, cost_usd=amount, harbor_payload={}))
        await session.flush()
    payload = job_result([trial_payload])
    payload["stats"]["cost_usd"] = 0.2
    await ingest_job_result(
        session,
        submission.job_id,
        payload,
        _trial_candidates=[
            _TrialCandidate(
                result=trial_payload, evidence=_TrialEvidence(retained_metrics=retained)
            )
        ],
        gateway_usage=gateway if receipt == "fresh_gateway" else None,
    )
    job = await session.get(Job, submission.job_id, populate_existing=True)
    trial = await session.get(Trial, trial_payload["id"], populate_existing=True)
    if receipt in {"prior_gateway", "prior_atif", "fresh_gateway"}:
        assert trial.cost_usd == 0.2
        assert trial.cost_measurement_source == (
            "atif_final_metrics"
            if receipt == "prior_atif"
            else "model_gateway_snapshot"
        )
        assert job.cost_usd == 0.2
    else:
        assert trial.cost_usd is None
        assert job.cost_usd == (1.5 if receipt == "distinct_job" else 0.2)
    assert job.harbor_payload["_ge_retained_metrics"]["known_cost_usd"] == job.cost_usd


@pytest.mark.parametrize("complete", ["confirmed_zero", "all_positive"])
async def test_complete_harbor_currency_survives_sparse_atif(session, users, complete):
    """Complete Harbor values or an ATIF zero retain the full amount."""
    trial_payload, retained = _placeholder_cost_fixture(
        zero_confirmed=complete == "confirmed_zero",
        positive_second=complete == "all_positive",
    )
    await ingest_trial_result(
        session, trial_payload, _evidence=_TrialEvidence(retained_metrics=retained)
    )
    trial = await session.get(Trial, trial_payload["id"])
    assert trial.cost_usd == (0.2 if complete == "confirmed_zero" else 0.5)
    assert trial.cost_measurement_source == "harbor_context"
    assert (
        trial.harbor_payload["_ge_retained_metrics"]["cost_usd_covered_trajectories"]
        == 2
    )


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("independent", [None, 0.2, 1.5])
async def test_job_component_placeholder_zero_keeps_unknown_total(
    session, submission, legacy, independent
):
    """Copied job costs stay partial; independent receipts keep their amounts."""
    from ge_api.services.runs import retained_trial_cost_totals
    from ge_core.harbor.trajectory_metrics import summarize_trajectories
    from ge_core.ports.gateway_route import GatewayUsage

    trials = [trial_result(agent_result={"cost_usd": value}) for value in [0.2, 0.0]]
    payload = job_result(trials)
    payload["stats"]["cost_usd"] = 0.2
    if legacy:
        await ingest_job_result(session, submission.job_id, payload)
    if independent is not None:
        job = (
            await session.get(Job, submission.job_id)
            if legacy
            else Job(job_id=submission.job_id, harbor_payload={})
        )
        if not legacy:
            session.add(job)
        job.cost_usd = independent
        if legacy and independent == 0.2:
            job.harbor_payload = {
                **job.harbor_payload,
                "_ge_gateway_usage": GatewayUsage(
                    requests=1, prompt_tokens=10, completion_tokens=1, spend_usd=0.2
                ).projection(),
            }
        await session.flush()
    candidates = []
    for trial, metrics in zip(trials, [{"total_cost_usd": 0.2}, {}], strict=True):
        summary = summarize_trajectories([{}], [metrics])
        summary["trajectories"] = [{"metrics": metrics}]
        candidates.append(
            _TrialCandidate(
                result=trial, evidence=_TrialEvidence(retained_metrics=summary)
            )
        )
    await ingest_job_result(
        session, submission.job_id, payload, _trial_candidates=candidates
    )
    job = await session.get(Job, submission.job_id, populate_existing=True)
    rows = [
        await session.get(Trial, trial["id"], populate_existing=True)
        for trial in trials
    ]
    assert [row.cost_usd for row in rows] == [0.2, None]
    assert job.cost_usd == independent
    assert await retained_trial_cost_totals(session, [submission.job_id]) == {}
    summary = job.harbor_payload["_ge_retained_metrics"]
    assert summary["known_cost_usd"] == (0.2 if independent is None else independent)
    assert summary["cost_usd_covered_trajectories"] == (1 if independent is None else 2)
    assert summary["total_trajectories"] == 2
    assert bool(summary.get("recorded_cost_scope")) is (independent is not None)
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TrialReward)
            .join(Trial)
            .where(Trial.job_id == submission.job_id)
        )
        == 4
    )
