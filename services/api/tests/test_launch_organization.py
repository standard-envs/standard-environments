"""A launch's organization is the database's pick, or its source's for a rerun."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from ge_api.db.tables.harness_releases import HarnessReleaseRow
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
from ge_api.services import skill_refinement
from ge_api.services.run_groups import request_intent_digest

ORGANIZATION = UUID(int=1)
CAMPAIGN = UUID(int=2)
ALICE: Any = SimpleNamespace(user_id="alice", is_admin=False)
#: The digest of `_group()` as groups launched before organizations recorded it.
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
#: Each launch: its route, its request and a body.
LAUNCHES: dict[str, tuple[Any, Any, dict[str, Any]]] = {
    "job": (
        job_router.create_job,
        JobSubmitRequest,
        {"task_id": str(UUID(int=8)), "agents": ["claude-code"]},
    ),
    "group": (group_router.create_run_group, RunGroupSubmitRequest, GROUP),
    "comparison": (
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
        campaign_router.start_campaign_route,
        CampaignStartRequest,
        {**RANGE, "dataset_id": DATASET},
    ),
    "campaign join": (campaign_router.join_campaign_route, CampaignJoinRequest, RANGE),
}
EVERY_LAUNCH = pytest.mark.parametrize("kind", list(LAUNCHES))


def _group() -> RunGroupSubmitRequest:
    """A run-group request."""
    return RunGroupSubmitRequest.model_validate(GROUP)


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
        given.append(kwargs.get("organization_id"))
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


def _session() -> MagicMock:
    """A session in which Alice is a member of the organization."""
    return MagicMock(
        scalar=AsyncMock(return_value=ORGANIZATION),
        execute=AsyncMock(),
        get=AsyncMock(return_value=MagicMock(spec=HarnessReleaseRow)),
    )


async def _launch(kind: str, **fields: Any) -> None:
    """Launch *kind* as Alice, with *fields* added to its body."""
    route, request, body = LAUNCHES[kind]
    services = MagicMock()
    services.settings.runner.lane_refusal.return_value = None
    given = {"campaign_id": CAMPAIGN} if kind == "campaign join" else {}
    await route(
        principal=ALICE,
        session=_session(),
        services=services,
        settings=MagicMock(),
        catalogs=MagicMock(),
        harness_registry=MagicMock(),
        image_publisher=None,
        image_liveness=None,
        body=request.model_validate({**body, **fields}),
        **given,
    )


@EVERY_LAUNCH
async def test_a_launch_leaves_its_organization_to_the_database(
    kind: str, payers: list[UUID | None]
) -> None:
    """With no organization from the gate, everything it starts is inserted with none,
    which the trigger fills."""
    await _launch(kind)
    assert payers == [None] * (2 if kind == "comparison" else 1)


@EVERY_LAUNCH
async def test_a_launch_that_names_an_organization_is_refused(
    kind: str, payers: list[UUID | None]
) -> None:
    """Even one the caller is in, and nothing launches."""
    with pytest.raises(ValidationError, match="organization_id"):
        await _launch(kind, organization_id=str(ORGANIZATION))
    assert payers == []


async def test_a_rerun_keeps_its_source_payer(payers: list[UUID | None]) -> None:
    """The organization its source ran under is the one it runs under."""
    await group_router.submit_group(
        ALICE,
        _session(),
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


def test_an_older_groups_digest_is_unchanged() -> None:
    """A repeat of a launch recorded before still finds its group."""
    assert request_intent_digest(_group()) == RECORDED_DIGEST


GROUP_LAUNCHES = pytest.mark.parametrize(
    "kind", ["group", "comparison", "campaign start", "campaign join"]
)


@GROUP_LAUNCHES
async def test_a_group_launch_reads_the_balance_once(
    kind: str, payers: list[UUID | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One prepaid read for the launch, under the payer its children are given."""
    gate = AsyncMock(return_value=None)
    monkeypatch.setattr(group_router, "require_prepaid_launch_balance", gate)
    await _launch(kind)
    gate.assert_awaited_once()
    assert gate.await_args.kwargs == {"user_id": "alice", "organization_id": None}


@GROUP_LAUNCHES
async def test_a_group_is_filed_under_the_organization_its_balance_was_read_for(
    kind: str, payers: list[UUID | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every group gets the organization the gate read, not one the database resolves
    later, so switching organizations mid-request cannot move the bill."""
    gate = AsyncMock(return_value=ORGANIZATION)
    monkeypatch.setattr(group_router, "require_prepaid_launch_balance", gate)
    await _launch(kind)
    assert payers == [ORGANIZATION] * (2 if kind == "comparison" else 1)


@GROUP_LAUNCHES
async def test_a_spent_organization_launches_no_group(
    kind: str, payers: list[UUID | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal is a 402 before any group or child job is written."""
    from fastapi import HTTPException

    from ge_core.ports.meter import CeilingDecision, SpendRefused

    refused = SpendRefused(CeilingDecision(allowed=False, estimated_usd=0.0))
    monkeypatch.setattr(
        group_router, "require_prepaid_launch_balance", AsyncMock(side_effect=refused)
    )
    with pytest.raises(HTTPException) as caught:
        await _launch(kind)
    assert caught.value.status_code == 402
    assert payers == []


async def test_a_rerun_reads_its_source_payers_balance(
    payers: list[UUID | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rerun kept under its source's organization reads that organization."""
    gate = AsyncMock(return_value=ORGANIZATION)
    monkeypatch.setattr(group_router, "require_prepaid_launch_balance", gate)
    await group_router.submit_group(
        ALICE,
        _session(),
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
    gate.assert_awaited_once_with(ANY, user_id="alice", organization_id=ORGANIZATION)
