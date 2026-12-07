"""A launch may name its organization, and the server decides whether it may."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from ge_api import deps
from ge_api.routers import campaigns as campaign_router
from ge_api.routers import jobs as job_router
from ge_api.routers import run_groups as group_router
from ge_api.schemas import (
    CampaignJoinRequest,
    CampaignStartRequest,
    JobSubmitRequest,
    RunGroupComparisonSubmitRequest,
    RunGroupSubmitRequest,
)
from ge_api.services import jobs, skill_refinement
from ge_api.services.launch_organization import chosen_organization, retry_organization
from ge_api.services.run_groups import (
    RunGroupRefused,
    prepare_run_group,
    request_intent_digest,
)

ORGANIZATION = UUID(int=1)
CAMPAIGN = UUID(int=2)
ALICE: Any = SimpleNamespace(user_id="alice", is_admin=False)
#: The digest of `_group()` before a request could name an organization.
RECORDED_DIGEST = (
    "sha256:bf47bd3578a0b9fe61afe6b15467ea174484019845573a3a3c5c5326d53a1750"
)

RUN: dict[str, Any] = {"agents": ["claude-code"], "sandbox": {"provider": "docker"}}
DATASET = str(UUID(int=9))
GROUP = {
    "dataset_id": DATASET,
    "selection": {"mode": "all"},
    "idempotency_key": "key",
    "run": RUN,
}
RANGE = {"from_ordinal": 0, "to_ordinal": 1, "idempotency_key": "key", "run": RUN}
#: Each launch: its path, its route, its request and a body that names no organization.
LAUNCHES: dict[str, tuple[str, Any, Any, dict[str, Any]]] = {
    "job": (
        "/jobs",
        job_router.create_job,
        JobSubmitRequest,
        {"task_id": str(UUID(int=8)), "agents": ["claude-code"]},
    ),
    "group": (
        "/run-groups",
        group_router.create_run_group,
        RunGroupSubmitRequest,
        GROUP,
    ),
    "comparison": (
        "/run-groups/comparisons",
        group_router.create_run_group_comparison,
        RunGroupComparisonSubmitRequest,
        {
            "dataset_id": DATASET,
            "selection": {"mode": "all"},
            "idempotency_key": "key",
            "runs": [
                {**RUN, "harness_versions": {"claude-code": version}}
                for version in ("1.0.0", "2.0.0")
            ],
        },
    ),
    "campaign start": (
        "/campaigns",
        campaign_router.start_campaign_route,
        CampaignStartRequest,
        {**RANGE, "dataset_id": DATASET},
    ),
    "campaign join": (
        f"/campaigns/{CAMPAIGN}/joins",
        campaign_router.join_campaign_route,
        CampaignJoinRequest,
        RANGE,
    ),
}
EVERY_LAUNCH = pytest.mark.parametrize("kind", list(LAUNCHES))


def _group(**fields: Any) -> RunGroupSubmitRequest:
    """A run-group request, with *fields* added."""
    return RunGroupSubmitRequest.model_validate({**GROUP, **fields})


def _session(allowed: UUID | None) -> MagicMock:
    """A session whose one read is the entitlement check, answering *allowed*."""
    session = MagicMock()
    session.scalar = AsyncMock(return_value=allowed)
    session.execute = AsyncMock()
    return session


def _remembered(session: MagicMock) -> list[UUID]:
    """The organizations written as the account's last used."""
    return [
        call.args[0]
        .compile(dialect=postgresql.dialect())
        .params["last_launch_organization_id"]
        for call in session.execute.await_args_list
    ]


@pytest.fixture
def payers(monkeypatch: pytest.MonkeyPatch) -> list[UUID | None]:
    """The payer each launched group or job was given, every other step passing."""
    given: list[UUID | None] = []

    async def fan_out(**kwargs: Any) -> tuple[MagicMock, list[Any]]:
        """Record a group's payer instead of writing the group and its jobs."""
        given.append(kwargs["organization_id"])
        return MagicMock(group_id=uuid4()), []

    async def submit(*_args: Any, **kwargs: Any) -> MagicMock:
        """Record a single job's payer instead of writing the job."""
        given.append(kwargs["organization_id"])
        return MagicMock()

    async def versions(*_args: Any, requested: Any, **_kwargs: Any) -> dict[str, str]:
        """Freeze exactly the releases that were asked for."""
        return dict(requested)

    async def same(_session: Any, _principal: Any, body: Any) -> Any:
        """Apply no default skill."""
        return body

    async def launch(*_args: Any, launch: Any, **_kwargs: Any) -> Any:
        """A campaign that claims nothing and launches its group at once."""
        return await launch(_group(), CAMPAIGN)

    def step(result: Any = None) -> AsyncMock:
        """A launch step that passes."""
        return AsyncMock(return_value=result)

    new = SimpleNamespace(replayed=False, group_id=uuid4(), tasks=[])
    for router, steps in (
        (
            group_router,
            {
                "prepare_run_group": step(new),
                "freeze_launch_versions": versions,
                "_check_launch": step(),
                "with_task_drafts": step(new),
                "_preflight_lane": step(),
                "CredentialPreflight": lambda *_args, **_kwargs: step(),
                "_cover_longest_run": step({}),
                "_resolve_sandboxes": step([]),
                "_fan_out_group": fan_out,
                "enforce_ceiling": step(),
                "record_origin": step(),
                "read_run_group": step(),
                "read_run_groups": step([None, None]),
                "store_run_group": step(),
                "store_group_keys": step(),
                "RunGroupComparisonRead": MagicMock(),
                "ModelAdmission": lambda: MagicMock(prime=step()),
            },
        ),
        (
            job_router,
            {
                "_submitted_subject": step(MagicMock()),
                "launch_overlay_record": step(),
                "CredentialPreflight": lambda *_args, **_kwargs: step(),
                "freeze_launch_versions": versions,
                "resolve_sandbox": step(("docker", {})),
                "remote_lane_reasons": step([]),
                "read_task_continuation": step(),
                "gateway_when_reachable": lambda *_args: None,
                "may_spend_owner_keys": lambda *_args: False,
                "submit_task_job": submit,
                "_read": step(),
                "ModelAdmission": lambda: MagicMock(prime=step()),
            },
        ),
        (campaign_router, {"start_campaign": launch, "join_campaign": launch}),
    ):
        for name, replacement in steps.items():
            monkeypatch.setattr(router, name, replacement)
    monkeypatch.setattr(skill_refinement, "benchmark_skill_default", same)
    return given


async def _launch(kind: str, session: MagicMock, **fields: Any) -> None:
    """Launch *kind* from a browser session as Alice."""
    _path, route, request, body = LAUNCHES[kind]
    services = MagicMock()
    services.settings.runner.lane_refusal.return_value = None
    given = {"campaign_id": CAMPAIGN} if kind == "campaign join" else {}
    await route(
        principal=ALICE,
        session=session,
        services=services,
        settings=MagicMock(),
        catalogs=MagicMock(),
        harness_registry=MagicMock(),
        image_publisher=None,
        image_liveness=None,
        by_api_key=False,
        body=request.model_validate({**body, **fields}),
        **given,
    )


@EVERY_LAUNCH
async def test_a_launch_runs_under_the_organization_it_names(
    kind: str, payers: list[UUID | None]
) -> None:
    """Everything it starts gets that payer, which becomes the account's last used."""
    session = _session(allowed=ORGANIZATION)
    await _launch(kind, session, organization_id=str(ORGANIZATION))
    assert payers == [ORGANIZATION] * (2 if kind == "comparison" else 1)
    assert _remembered(session) == [ORGANIZATION]


@EVERY_LAUNCH
async def test_an_organization_the_caller_may_not_use_is_refused(
    kind: str, payers: list[UUID | None]
) -> None:
    """It launches nothing, and reads the same as one that does not exist."""
    session = _session(allowed=None)
    with pytest.raises(HTTPException) as refused:
        await _launch(kind, session, organization_id=str(ORGANIZATION))
    assert (refused.value.status_code, refused.value.detail) == (
        404,
        "no such organization",
    )
    assert payers == []
    assert _remembered(session) == []


@EVERY_LAUNCH
@pytest.mark.parametrize("fields", [{}, {"organization_id": None}])
async def test_a_launch_that_names_none_keeps_the_default(
    kind: str, fields: dict[str, None], payers: list[UUID | None]
) -> None:
    """The database picks the payer, and the last used one stays."""
    session = _session(allowed=None)
    await _launch(kind, session, **fields)
    assert set(payers) == {None}
    session.scalar.assert_not_awaited()
    assert _remembered(session) == []


async def test_a_rerun_keeps_its_source_payer_and_the_last_used(
    payers: list[UUID | None],
) -> None:
    """A rerun's payer was already checked, and the caller did not choose it."""
    session = _session(allowed=None)
    await group_router.submit_group(
        ALICE,
        session,
        services=MagicMock(),
        settings=MagicMock(),
        catalogs=MagicMock(),
        harness_registry=MagicMock(),
        body=_group(),
        image_publisher=None,
        image_liveness=None,
        model_admission=MagicMock(),
        organization_id=ORGANIZATION,
    )
    assert payers == [ORGANIZATION]
    assert _remembered(session) == []


@pytest.mark.parametrize("kind", ["group", "comparison"])
async def test_a_replay_needs_no_entitlement_and_changes_no_last_used(
    kind: str, payers: list[UUID | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeat answers with what it launched, even after its caller left."""
    replayed = SimpleNamespace(replayed=True, group_id=uuid4(), tasks=[])
    groups = [SimpleNamespace(comparison_id=UUID(int=5))] * 2
    for name, result in (
        ("prepare_run_group", replayed),
        ("read_run_groups", groups),
        ("comparison_group_count", 2),
    ):
        monkeypatch.setattr(group_router, name, AsyncMock(return_value=result))
    session = _session(allowed=None)
    await _launch(kind, session, organization_id=str(ORGANIZATION))
    assert payers == []
    assert _remembered(session) == []


@EVERY_LAUNCH
@pytest.mark.parametrize(
    "token, fields, expected",
    [
        ("ge-sk-key", {"organization_id": str(ORGANIZATION)}, 403),
        ("ge-sk-key", {"organization_id": None}, 418),
        ("ge-sk-key", {}, 418),
        ("browser", {"organization_id": str(ORGANIZATION)}, 418),
    ],
)
def test_an_api_key_may_not_name_an_organization(
    kind: str,
    token: str,
    fields: dict[str, str | None],
    expected: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its launches take its owner's default; 418 is a launch that was let through."""
    path, _route, _request, body = LAUNCHES[kind]
    app = FastAPI()
    for router in (job_router, group_router, campaign_router):
        app.include_router(router.router)
        monkeypatch.setattr(
            router, "ModelAdmission", MagicMock(side_effect=HTTPException(418))
        )
    services = MagicMock()
    services.settings.identity.api_key_prefix = "ge-sk-"
    for dependency in (
        deps.get_session,
        deps.get_services,
        deps.get_api_config,
        deps.get_model_catalogs,
        deps.get_harness_registry,
        deps.get_image_publisher,
        deps.get_image_liveness,
    ):
        app.dependency_overrides[dependency] = lambda: services
    app.dependency_overrides[deps.get_current_user] = lambda: ALICE
    monkeypatch.setattr(deps, "get_services", lambda _request: services)
    answer = TestClient(app).post(
        path, json={**body, **fields}, headers={"authorization": f"Bearer {token}"}
    )
    assert answer.status_code == expected, answer.text


async def test_a_launch_and_a_retry_ask_the_same_entitlement() -> None:
    """One rule decides who may launch under an organization."""
    session = _session(allowed=ORGANIZATION)
    await chosen_organization(session, "alice", ORGANIZATION)
    source = SimpleNamespace(submitted_by="alice", organization_id=ORGANIZATION)
    await retry_organization(session, source, "alice")
    chosen, retried = (
        str(
            call.args[0].compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        for call in session.scalar.await_args_list
    )
    assert chosen == retried


@pytest.mark.parametrize("fields", [{}, {"organization_id": None}])
def test_naming_no_organization_keeps_an_older_groups_digest(
    fields: dict[str, None],
) -> None:
    """A repeat of a launch made before the field existed still finds its group."""
    assert request_intent_digest(_group(**fields)) == RECORDED_DIGEST


def _stored_group() -> MagicMock:
    """A session that already holds `_group()`'s run group."""
    session = _session(None)
    session.scalar.return_value = SimpleNamespace(
        group_id=UUID(int=6),
        request_digest=RECORDED_DIGEST,
        retry_max_retries=1,
        retry_spend_ceiling_usd=1,
    )
    return session


async def test_a_repeat_under_another_organization_is_another_launch() -> None:
    """One key cannot stand for two payers, so the repeat is refused."""
    with pytest.raises(RunGroupRefused, match="another run intent"):
        await prepare_run_group(
            _stored_group(), ALICE, _group(organization_id=str(ORGANIZATION))
        )


async def test_a_campaign_repeat_ignores_the_organization() -> None:
    """A repeated pledge finds its group whichever payer it names."""
    prepared = await prepare_run_group(
        _stored_group(),
        ALICE,
        _group(organization_id=str(ORGANIZATION)),
        campaign_id=CAMPAIGN,
    )
    assert prepared.replayed


def test_every_compared_version_carries_the_organization() -> None:
    """A repeat under another payer differs from each version's stored intent."""
    _path, _route, request, body = LAUNCHES["comparison"]
    siblings = group_router._comparison_siblings(
        request.model_validate({**body, "organization_id": str(ORGANIZATION)})
    )
    assert [sibling.organization_id for sibling in siblings] == [ORGANIZATION] * 2


@pytest.fixture
def active_job(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Alice's live job for a task, which the launch in `_repeat_job` matches."""
    job = SimpleNamespace(
        job_id=UUID(int=7),
        organization_id=ORGANIZATION,
        gateway_route=None,
        harbor_job_config={},
        environment="docker",
        environment_kwargs=None,
        wait_reason=None,
        estimated_usd=0,
        model_route=None,
        max_attempts=3,
        litellm_key=None,
        credentials=[],
        env=[],
    )
    for name, replacement in {
        "require_stored_archive": lambda *_: None,
        "_declared_run_seconds": lambda *_: 1,
        "_launch_estimate_usd": lambda *_args, **_kwargs: (0, 0, 0),
        "_refuse_a_tiered_model_without_effort": lambda *_: None,
        "task_job_config": lambda *_args, **_kwargs: {},
        "plan_continuation": lambda *_: None,
        "_lock_submission_scope": AsyncMock(),
        "_active_subject_job": AsyncMock(return_value=job),
        "_save_legacy_replay_price": AsyncMock(),
    }.items():
        monkeypatch.setattr(jobs, name, replacement)
    return job


async def _repeat_job(organization_id: UUID | None) -> Any:
    """Launch the live job's task again, naming *organization_id*."""
    admission = AsyncMock(can_be_held=False)
    admission.select.return_value = {}
    admission.digests.return_value = {}
    task: Any = SimpleNamespace(task_id=UUID(int=8), draft_revision_id=None)
    return await jobs.submit_task_job(
        MagicMock(),
        task,
        meter=MagicMock(),
        model_catalogs=[],
        agents=["nop"],
        submitted_by="alice",
        organization_id=organization_id,
        may_spend_owner_keys=False,
        model_admission=admission,
    )


async def test_a_repeated_job_under_another_organization_is_refused(
    active_job: SimpleNamespace,
) -> None:
    """The live job has a payer already, so it cannot answer for a second one."""
    with pytest.raises(jobs.JobSubmissionRefused, match="intent: organization$"):
        await _repeat_job(UUID(int=3))


@pytest.mark.parametrize("named", [ORGANIZATION, None])
async def test_a_repeated_job_that_agrees_on_the_payer_is_the_live_one(
    named: UUID | None, active_job: SimpleNamespace
) -> None:
    """Naming its organization, or none, answers with the job already running."""
    assert await _repeat_job(named) is active_job
