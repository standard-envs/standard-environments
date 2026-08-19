"""`POST /jobs` -- the lab's front door (ticket 014, SPEC 8.7 item 1).

The service-level behaviour is `services/worker/tests/test_job_submission.py`.
What is defended here is the seam an actual caller meets: who may submit, what a
refusal looks like on the wire, and whether a job is still answerable after the
process that accepted it is gone.

**The refusal is the reason this file exists.** SPEC 5.5 says the pre-flight
ceiling check is the only point at which spend can still be refused, and a
refusal nobody receives is not a refusal. So the 402 test runs the *real*
`NoopCostMeter` -- real arithmetic on a real `SpendCeiling`, only the balance is
configured -- rather than a stub that always says no. A stub would prove the
route catches an exception; this proves the ceiling produces one.
"""

from __future__ import annotations

import builtins
import json
from dataclasses import replace
from pathlib import Path

import pytest
import sqlalchemy as sa

from ge_api.db.tables import JobCredential, JobSubmission
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.adapters.factory import build_services
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings, Settings
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
_PRIVATE_KEY_BODY = "g" * 40
_PRIVATE_KEY = (
    f"-----BEGIN PRIVATE KEY-----\n{_PRIVATE_KEY_BODY}\n-----END PRIVATE KEY-----"
)


@pytest.fixture
async def task(session, users, bundle_storage, tmp_path):
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


def _with_meter(api_app, tmp_path: Path, *, max_job_usd: float | None) -> None:
    """Point the app at a meter with a real ceiling, and its own data dir.

    `data_dir` moves with it so a submitted job's bundle path is inside the
    test's directory rather than the developer's `~/.ge`.
    """
    settings = Settings(
        data_dir=tmp_path / "data",
        meter=MeterSettings(default_max_job_usd=max_job_usd),
    )
    # `replace` rather than a field-by-field `Services(...)`: the container gains
    # ports over time, and a literal constructor here breaks these tests the day
    # someone adds one, for reasons unrelated to what they assert.
    api_app.state.services = replace(
        build_services(settings),
        storage=api_app.state.bundle_storage,
        meter=NoopCostMeter(settings.meter),
    )


async def test_a_submitted_job_is_queued_and_answerable(
    client, api_app, session, users, task, tmp_path
) -> None:
    """202, a durable row, and a `GET` that reads it back.

    202 rather than 200 because nothing has run: the response is a receipt for a
    job the worker has not claimed yet, and returning 200 would suggest a result
    exists somewhere.
    """
    _with_meter(api_app, tmp_path, max_job_usd=None)

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"], "estimated_usd": 0.0},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["kind"] == "harbor_run"
    assert body["status"] == "pending"
    assert body["external_ref"] is None  # nothing launched yet

    job = await session.get(JobSubmission, body["job_id"])
    assert job is not None
    assert job.submitted_by == "dev-contributor"
    assert job.harbor_job_config["agents"] == [{"name": "nop"}]

    read_back = await client.get(
        f"/jobs/{body['job_id']}", headers=as_user("dev-contributor")
    )
    assert read_back.status_code == 200
    assert read_back.json()["job_id"] == body["job_id"]


async def test_submission_uses_pinned_credential_mapping_when_harbor_is_absent(
    client, api_app, session, task, tmp_path, monkeypatch
) -> None:
    """An API-only deployment can queue known agents without importing Harbor."""
    from ge_api.adapters.harbor_roster import clear_native_agent_cache

    _with_meter(api_app, tmp_path, max_job_usd=None)
    secret = json.dumps(
        {
            "tokens": {
                "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
                "refresh_token": "rt_" + "G7vQm4x" * 6,
            }
        }
    )
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "oauth_subscription",
            "label": "codex subscription",
            "secret": secret,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text

    original_import = builtins.__import__
    attempted_factory_imports = 0

    def no_harbor(name, globals=None, locals=None, fromlist=(), level=0):
        nonlocal attempted_factory_imports
        if name == "harbor" or name.startswith("harbor."):
            if name == "harbor.agents.factory":
                attempted_factory_imports += 1
            raise ImportError("Harbor is intentionally absent")
        return original_import(name, globals, locals, fromlist, level)

    clear_native_agent_cache()
    monkeypatch.setattr(builtins, "__import__", no_harbor)
    try:
        responses = [
            await client.post(
                "/jobs",
                json={"task_id": str(task.task_id), "agents": ["codex"]},
                headers=as_user("dev-contributor"),
            )
            for _ in range(2)
        ]
    finally:
        clear_native_agent_cache()

    assert attempted_factory_imports == 1
    assert all(response.status_code == 202 for response in responses)
    assert all(secret not in response.text for response in responses)
    for response in responses:
        binding = await session.scalar(
            sa.select(JobCredential).where(
                JobCredential.job_id == response.json()["job_id"]
            )
        )
        assert binding is not None
        assert str(binding.credential_id) == created.json()["credential_id"]


@pytest.mark.parametrize("explicit", [False, True])
async def test_submission_binds_codex_credential_with_spendless_sibling(
    client, api_app, session, task, tmp_path, explicit
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "codex api",
            "secret": "sk-proj-" + "Nr6Wx3p" * 7,
        },
        headers=as_user("dev-contributor"),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]
    payload: dict[str, object] = {
        "task_id": str(task.task_id),
        "agents": ["nop", "codex"],
    }
    if explicit:
        payload["credential_id"] = credential_id

    response = await client.post(
        "/jobs", json=payload, headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    binding = await session.scalar(
        sa.select(JobCredential).where(
            JobCredential.job_id == response.json()["job_id"]
        )
    )
    assert binding is not None
    assert str(binding.credential_id) == credential_id


async def test_explicit_non_secret_environment_is_preserved(
    client, api_app, session, users, task, tmp_path
) -> None:
    """An intentional selector uses job_env, not the worker's ambient env."""
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "estimated_usd": 0.0,
            "env": {"REWARDKIT_JUDGE": "codex"},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert response.json()["env"] == {"REWARDKIT_JUDGE": "codex"}
    row = await session.get(JobEnv, (job_id, "REWARDKIT_JUDGE"))
    assert row is not None
    assert row.value == "codex"


async def test_claude_selector_is_accepted_and_returned(
    client, api_app, session, users, task, tmp_path
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "estimated_usd": 0.0,
            "env": {"REWARDKIT_JUDGE": "claude-code"},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    assert response.json()["env"] == {"REWARDKIT_JUDGE": "claude-code"}


async def test_legacy_unapproved_environment_is_never_echoed_on_read(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Rolling deploy reads remain safe until the data sweep has completed."""
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    opaque = "legacy-opaque-value-that-must-not-be-served"

    # Recreate a pre-remediation row inside the fixture's rolled-back outer
    # transaction.  Production head rejects it; this preserves coverage for a
    # new API process briefly reading an old database during migration rollout.
    await session.execute(
        sa.text("ALTER TABLE job_env DROP CONSTRAINT ck_job_env_exact_selector")
    )
    session.add(JobEnv(job_id=job_id, name="LEGACY_SELECTOR", value=opaque))
    await session.flush()

    read_back = await client.get(f"/jobs/{job_id}", headers=as_user("dev-contributor"))

    assert read_back.status_code == 200
    assert read_back.json()["env"] == {}
    assert read_back.json()["refused_env_names"] == ["LEGACY_SELECTOR"]
    assert read_back.json()["refused_env_count"] == 1
    assert opaque not in read_back.text


async def test_api_persistence_reaches_the_worker_jobspec(
    client, api_app, session, users, task, tmp_path
) -> None:
    """HTTP -> job_env rows -> worker boundary, before Harbor consumes it."""
    from datetime import UTC, datetime

    from ge_core.ports.runner import RunHandle, RunStatus
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    class CapturingRunner:
        def __init__(self) -> None:
            self.specs = []

        async def submit(self, spec):
            self.specs.append(spec)
            return RunHandle(
                job_id=spec.job_id,
                status=RunStatus.RUNNING,
                external_ref="captured",
                started_at=datetime.now(UTC),
            )

    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "estimated_usd": 0.0,
            "env": {
                "REWARDKIT_JUDGE": "codex",
                "REWARDKIT_MODEL": "gpt-5.2",
            },
        },
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 202, response.text
    runner = CapturingRunner()
    services = replace(api_app.state.services, runner=runner)
    worker = JobService(
        lambda: session,
        services,
        WorkerSettings(lease_seconds=60, max_attempts=1),
    )

    await worker.claim_and_launch(session)

    assert runner.specs[0].extra_env == {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "gpt-5.2",
    }


def test_openapi_selector_input_lists_only_complete_safe_variants(api_app) -> None:
    schemas = api_app.openapi()["components"]["schemas"]
    selector = schemas["JobEnvSelectors"]
    union_name = selector["$ref"].rsplit("/", 1)[-1]
    variants = {
        reference["$ref"].rsplit("/", 1)[-1]
        for reference in schemas[union_name]["anyOf"]
    }

    assert variants == {
        "NoJobEnvSelectors",
        "ClaudeJobEnvSelectors",
        "CodexJobEnvSelectors",
        "CodexModelJobEnvSelectors",
    }
    for name in variants:
        assert schemas[name]["additionalProperties"] is False

    read_schema = schemas["JobSubmissionRead"]
    assert read_schema["properties"]["refused_env_names"]["items"] == {"type": "string"}
    assert read_schema["properties"]["refused_env_count"]["minimum"] == 0


@pytest.mark.parametrize(
    "env",
    [
        {"REWARDKIT_MODEL": "gpt-5.2"},
        {
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "gpt-5.2",
        },
    ],
)
async def test_model_selector_requires_codex_before_any_environment_is_persisted(
    client, api_app, session, users, task, tmp_path, env
) -> None:
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    count = sa.select(sa.func.count()).select_from(JobEnv)
    before = await session.scalar(count)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "env": env,
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 422, response.text
    assert "REWARDKIT_MODEL" in response.text
    assert all(value not in response.text for value in env.values())
    assert await session.scalar(count) == before


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("REWARDKIT_MODEL", "ghp_" + "c" * 36),
        ("REWARDKIT_MODEL", "AKIAIOSFODNN7EXAMPLE"),
        ("REWARDKIT_MODEL", "Bearer " + "f" * 40),
        ("REWARDKIT_MODEL", _PRIVATE_KEY),
        ("REWARDKIT_MODEL", "opaque-renewable-material-4f72c9a8"),
        ("REWARDKIT_JUDGE", "anthropic/claude-sonnet-4-6"),
    ],
)
async def test_unapproved_selector_values_are_never_persisted(
    client, api_app, session, users, task, tmp_path, name, value
) -> None:
    from ge_api.db.tables import JobEnv

    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "env": {name: value},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 422, response.text
    assert name in response.text
    assert value not in response.text
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(JobEnv).where(JobEnv.value == value)
        )
        == 0
    )


async def test_secret_named_environment_is_refused_without_echoing_its_value(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Intentional job_env is non-secret configuration, never a second vault."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    value = "short-opaque-password"
    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "env": {"AWS_SECRET_ACCESS_KEY": value},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 422, response.text
    assert "AWS_SECRET_ACCESS_KEY" in response.text
    assert value not in response.text


@pytest.mark.parametrize("name", ["PATH", "PGPASSWORD", "HARMLESS_NAME"])
async def test_non_selector_environment_is_refused_at_submission(
    client, api_app, session, users, task, tmp_path, name
) -> None:
    _with_meter(api_app, tmp_path, max_job_usd=None)
    value = "opaque-value-that-does-not-look-like-a-token"

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["nop"],
            "env": {name: value},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 422, response.text
    assert name in response.text
    assert value not in response.text


async def test_a_job_over_the_ceiling_is_refused_with_402(
    client, api_app, session, users, task, tmp_path
) -> None:
    """`SpendRefused` reaches the caller, and nothing is enqueued.

    402 rather than 400: the request was well-formed and the caller was
    authorized. What was missing is budget, which is the one thing a client can
    act on.
    """
    _with_meter(api_app, tmp_path, max_job_usd=1.00)

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"], "estimated_usd": 500.0},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 402, response.text
    assert "exceeds the per-job ceiling" in response.json()["detail"]

    # The half that matters: a refusal that had enqueued would leave a job
    # somebody has to notice and cancel.
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    ) == 0


async def test_a_caller_who_cannot_see_the_task_gets_404(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Visibility decides, and it decides with the same 404 every other route
    gives -- so "does not exist" and "is not yours" stay indistinguishable."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"]},
        headers=as_user("dev-reviewer"),
    )
    assert response.status_code == 404, response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
    ) == 0


async def test_a_stranger_cannot_read_someone_elses_job(
    client, api_app, session, users, task, tmp_path
) -> None:
    """A job row carries `last_error` and a live process reference. Those are
    operational details of someone else's spend, so a non-owner gets 404 rather
    than 403 -- the existence of the job is itself not theirs to learn."""
    _with_meter(api_app, tmp_path, max_job_usd=None)
    created = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": ["nop"], "estimated_usd": 0.0},
        headers=as_user("dev-contributor"),
    )
    job_id = created.json()["job_id"]

    assert (
        await client.get(f"/jobs/{job_id}", headers=as_user("dev-reviewer"))
    ).status_code == 404
    # An admin may, because operating the queue is what the role is for.
    assert (
        await client.get(f"/jobs/{job_id}", headers=as_user("dev-admin"))
    ).status_code == 200


async def test_a_job_needs_at_least_one_agent(
    client, api_app, session, users, task, tmp_path
) -> None:
    """Rejected by the schema, not by the service.

    `agents` is Harbor's fan-out dimension and an empty one asks for zero
    trials, which is a request nobody means to make. 422 is right: the body is
    malformed, unlike the 402 and 409 cases where it is not.
    """
    _with_meter(api_app, tmp_path, max_job_usd=None)
    response = await client.post(
        "/jobs",
        json={"task_id": str(task.task_id), "agents": []},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 422, response.text
