"""`POST /jobs` runs one team lineup of one task, and its failed job runs it again."""

from __future__ import annotations

import sys
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_endpoint_lifecycle_decisions import endpoint_row, model_row
from test_harness_route_matrix import registry_view  # noqa: F401
from test_team_run_groups import (
    ALICE,
    GRID,
    JUDGE_ENV,
    JUDGE_KEY,
    LEAD_KEY,
    LISTED_RELEASE,
    LOGIN,
    ROSTERS,
    SAVED,
    SPARE_KEY,
    TASK_ID,
    TEAM,
    WORKER_KEY,
    Recorder,
    RetrySession,
    _columns,
    _prepared,
    listing,
    roster,
    saved,
    stored_lists,
)
from test_team_run_groups import _body as group_body

from ge_api.db.tables import (
    JobSeatCredential,
    JobSubmission,
    JobTeamLineup,
    JobTeamSeat,
    PluginRunGatewayRoute,
    Task,
    UserCredential,
)
from ge_api.routers import jobs as router
from ge_api.schemas import JobSubmitRequest
from ge_api.services import (
    credentials,
    endpoints,
    run_group_lanes,
    team_submission,
)
from ge_api.services import jobs as jobs_service
from ge_api.services.credentials import (
    RAW_JUDGE_CREDENTIAL_REFUSAL,
    CredentialNotFound,
    CredentialUnusable,
)
from ge_api.services.evaluation_config import _normalize_team_seats
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings
from ge_core.harbor.provider_support import provider_for_harness
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import SpendRefused
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    ModelCatalog,
    ModelPrice,
    ModelTarget,
)
from ge_core.ports.runner import RunStatus

ORGANIZATION = UUID(int=31)
#: The lead's Claude login, and one Codex login both workers share.
KEYS = {
    "lead": str(LEAD_KEY),
    "worker-1": str(WORKER_KEY),
    "worker-2": str(WORKER_KEY),
}
WORKERS = {
    name: {"credential_id": str(WORKER_KEY)} for name in ("worker-1", "worker-2")
}
SELF_HOSTED = "sh-0a1b2c3d-qwen2.5-7b-instruct"


def _body(lineup: dict[str, Any] | None = None, **fields: Any) -> JobSubmitRequest:
    """One team launch of one task, by default the authored lineup on `KEYS`."""
    return JobSubmitRequest.model_validate(
        {
            "task_id": str(TASK_ID),
            "team_lineup": lineup or {"authored": True},
            "sandbox": {"provider": "gcpbatch"},
            "env": JUDGE_ENV,
            "judge_credential_id": str(JUDGE_KEY),
            **(
                {}
                if lineup or "team_lineup" in fields
                else {"profile_credentials": KEYS}
            ),
            **fields,
        }
    )


class Launch:
    """The route `POST /jobs` with a recording session and nothing outside it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Turn the lane flag on and stand in for storage, keys, prices and the lane."""
        digest = "sha256:" + "a" * 64
        self.task = Task(
            task_id=TASK_ID, digest=digest, archive_digest=digest, org="o", name="n"
        )
        self.session: Any = Recorder()
        self.session.scalar = AsyncMock(return_value=self.task)
        self.admission: Any = AsyncMock(return_value={})
        self.admission.select = AsyncMock(
            return_value={CredentialRole.JUDGE: SAVED[JUDGE_KEY]}
        )
        self.catalogs: Any = SimpleNamespace(provider_for_harness=lambda _name: None)
        self.preflight = AsyncMock()
        self.registry: Any = MagicMock()
        self.services: Any = SimpleNamespace(
            settings=SimpleNamespace(
                harness_versions_enabled=False,
                cheaperinference_byok_enabled=False,
                is_local_environment=False,
                secrets=SimpleNamespace(live_probe=False),
                runner=SimpleNamespace(
                    environment=SimpleNamespace(value="gke"),
                    lane_refusal=lambda _lane: None,
                ),
            ),
            storage=MagicMock(),
            secrets=MagicMock(),
            meter=MagicMock(),
            gateway_route_lifecycle=None,
        )
        monkeypatch.setattr(
            run_group_lanes,
            "EXECUTION_LANES",
            tuple(
                replace(lane, supports_team_harness=True)
                for lane in run_group_lanes.EXECUTION_LANES
            ),
        )
        prime = SimpleNamespace(prime=AsyncMock(return_value=self.admission))
        for name, value in {
            "ModelAdmission": lambda: prime,
            "CredentialPreflight": lambda *_, **__: self.preflight,
            "resolve_sandbox": AsyncMock(return_value=("gcpbatch", {})),
            "remote_lane_reasons": AsyncMock(return_value=[]),
            "read_task_continuation": AsyncMock(return_value=None),
            "_read": AsyncMock(side_effect=lambda _session, job, _principal: job),
        }.items():
            monkeypatch.setattr(router, name, value)
        self.ceiling: Any = AsyncMock()
        for name, value in {
            "read_bundle_files": AsyncMock(return_value={"task.toml": TEAM}),
            "require_judge_key": MagicMock(),
            "assert_usable_for_run": AsyncMock(
                side_effect=lambda *_, credential_id, **__: SAVED[credential_id]
            ),
            # Neither authored CLI has a key kind here; loading the roster is slow.
            "credential_requirements_for_agents": lambda agents: [None for _ in agents],
            "enforce_ceiling": self.ceiling,
            "admit_launch": AsyncMock(return_value=ORGANIZATION),
        }.items():
            monkeypatch.setattr(team_submission, name, value, raising=False)

    async def submit(self, body: JobSubmitRequest) -> JobSubmission:
        """Call the route as FastAPI does and return the job it answered with."""
        job: Any = await router.create_job(
            principal=ALICE,
            session=self.session,
            services=self.services,
            settings=SimpleNamespace(  # type: ignore[arg-type]
                credential_model_catalogs=[],
                job_estimated_tokens_per_trial=1_000_000,
                job_blended_usd_per_million_tokens=2.0,
            ),
            catalogs=self.catalogs,
            harness_registry=self.registry,
            body=body,
            image_publisher=MagicMock(),
            image_liveness=MagicMock(),
        )
        return job


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, tuple[str, ...]]]:
    """The stored lists every admission here reads."""
    return stored_lists(monkeypatch)


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch, listed: Any) -> Launch:
    """A launch on a lane that runs teams."""
    return Launch(monkeypatch)


async def test_a_job_freezes_its_one_lineup(launch: Launch) -> None:
    """The authored team becomes one pending job priced at one trial per seat, with
    its lineup, its three seats, their named keys and its judge."""
    job = await launch.submit(_body(profile_credentials=KEYS))
    assert launch.session.of(JobSubmission) == [job]
    assert (job.status, job.task_id, job.submitted_by) == (
        RunStatus.PENDING,
        TASK_ID,
        "alice",
    )
    assert job.organization_id == ORGANIZATION
    assert job.estimated_usd == 6.0
    assert job.harbor_job_config["agents"] == [{"name": "team-harness"}]
    assert job.harbor_job_config["n_attempts"] == 1
    assert [(c.role, c.credential_id) for c in job.credentials] == [
        (CredentialRole.JUDGE, JUDGE_KEY)
    ]
    [lineup] = launch.session.of(JobTeamLineup)
    assert (lineup.job_id, lineup.n_seats) == (job.job_id, 3)
    assert lineup.source_task_digest == launch.task.digest
    assert [(s.seat_name, s.model) for s in launch.session.of(JobTeamSeat)] == [
        ("lead", "opus"),
        ("worker-1", "sol"),
        ("worker-2", "sol"),
    ]
    assert {
        (k.job_id, k.seat_name, k.credential_id)
        for k in launch.session.of(JobSeatCredential)
    } == {
        (job.job_id, "lead", LEAD_KEY),
        (job.job_id, "worker-1", WORKER_KEY),
        (job.job_id, "worker-2", WORKER_KEY),
    }


@pytest.mark.parametrize("clis, leads, plugin", ROSTERS.values(), ids=ROSTERS)
async def test_a_job_takes_a_team_of_any_size_as_written(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    clis: list[str],
    leads: tuple[int, ...],
    plugin: str,
) -> None:
    """The frozen roster is the author's, agent for agent, with whoever leads it, and
    each agent holds its own key and runs at its CLI's own effort."""
    raw = roster(clis, leads, plugin)
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(return_value={"task.toml": raw}),
    )
    keys = {"claude": str(LEAD_KEY), "codex": str(WORKER_KEY)}
    named = {f"bee-{n}": keys[cli] for n, cli in enumerate(clis)}
    job = await launch.submit(_body(profile_credentials=named))
    assert job.estimated_usd == 2.0 * len(clis)
    [lineup] = launch.session.of(JobTeamLineup)
    team = lineup.effective_team
    wrote = tomllib.loads(raw.decode())["metadata"]["team"]
    assert lineup.n_seats == len(clis)
    assert team["ends_when"] == wrote["ends_when"]
    assert [
        {key: member[key] for key in authored}
        for member, authored in zip(team["members"], wrote["members"], strict=True)
    ] == wrote["members"]
    assert {
        name: (binding["harness"], binding["effort"])
        for name, binding in _bindings(launch.session).items()
    } == {
        f"bee-{n}": ({"claude": "claude-code"}.get(cli, cli), None)
        for n, cli in enumerate(clis)
    }


@pytest.mark.parametrize("lane", ["docker", "gcpbatch", None], ids=str)
async def test_an_unready_lane_refuses_before_anything_runs(
    monkeypatch: pytest.MonkeyPatch, lane: str | None
) -> None:
    """No lane runs teams yet: the route answers 409 before a version refresh, a task
    read, a key probe or a row. A launch naming no lane takes the runner's, here gke."""
    lanes = run_group_lanes.EXECUTION_LANES
    launch = Launch(monkeypatch)
    monkeypatch.setattr(run_group_lanes, "EXECUTION_LANES", lanes)
    refresh = AsyncMock()
    monkeypatch.setattr(router, "refresh_missing_picks", refresh)
    body = _body(sandbox={"provider": lane} if lane else None)
    with pytest.raises(HTTPException, match="cannot run team lineups") as refused:
        await launch.submit(body)
    assert refused.value.status_code == 409
    assert f"the {lane or 'gke'} lane" in refused.value.detail
    refresh.assert_not_awaited()
    launch.session.scalar.assert_not_awaited()
    launch.preflight.assert_not_awaited()
    assert launch.session.rows == []


async def test_more_than_one_lineup_goes_to_a_run_group(launch: Launch) -> None:
    """A job is one trial, so a grid is refused by its size and pointed to the route
    that runs it."""
    with pytest.raises(HTTPException, match="not 6; .*POST /run-groups") as refused:
        await launch.submit(_body(GRID))
    assert refused.value.status_code == 409
    assert launch.session.rows == []


@pytest.mark.parametrize(
    "fields, message",
    [
        ({"n_attempts": 2}, "one round; launch more through POST /run-groups"),
        ({"agents": ["codex"]}, "cannot be combined with agents"),
        ({"credential_id": str(LEAD_KEY)}, "cannot be combined with credential_id"),
        ({"gateway": "litellm"}, "cannot be combined with gateway"),
        ({"compaction": {"codex": True}}, "cannot be combined with compaction"),
        ({"estimated_usd": 3}, "cannot be combined with estimated_usd"),
        ({"team": {"budget_usd": 1}}, "cannot be combined with team"),
        (
            {
                "task_id": None,
                "draft_id": str(UUID(int=5)),
                "expected_revision_id": str(UUID(int=6)),
            },
            "cannot be combined with draft_id",
        ),
        ({"team_lineup": None, "agents": ["codex"]}, "needs a team_lineup"),
        (
            {"team_lineup": {"seats": {"lead": {"credential_id": str(LEAD_KEY)}}}},
            "names its own credential_id",
        ),
    ],
)
def test_a_team_job_takes_no_other_shape(fields: dict[str, Any], message: str) -> None:
    """More rounds, a draft, a single agent's field, or keys with nothing to key."""
    with pytest.raises(ValidationError, match=message):
        _body(profile_credentials=KEYS, **fields)


def _stored(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, *keys: UserCredential
) -> None:
    """Alice's saved *keys*, read by the selection an ordinary run uses."""
    real = jobs_service.ModelAdmission()
    launch.admission.select = real.select
    needs = {
        "claude-code": (CredentialProvider.ANTHROPIC, frozenset({LOGIN})),
        "codex": (CredentialProvider.OPENAI, frozenset({LOGIN})),
    }
    for name, value in {
        "list_credentials": AsyncMock(return_value=list(keys)),
        "assert_usable_for_run": AsyncMock(
            side_effect=lambda *_, credential_id, **__: SAVED[credential_id]
        ),
        # What Harbor's roster answers; loading it takes seconds.
        "credential_requirements_for_agents": lambda agents: [
            needs.get(agent) for agent in agents
        ],
    }.items():
        monkeypatch.setattr(credentials, name, value)


@pytest.mark.parametrize("default", [False, True], ids=["the only one", "the default"])
async def test_an_untouched_seat_gets_the_sign_in_an_ordinary_run_would(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, default: bool
) -> None:
    """The judge's key is left out, then the only sign-in or the default one runs the
    seat, stored and refreshed like one that was picked."""
    keys = [SAVED[LEAD_KEY], SAVED[WORKER_KEY], SAVED[JUDGE_KEY]]
    if default:
        keys.append(saved(SPARE_KEY, "openai", is_default=True))
        monkeypatch.setitem(SAVED, SPARE_KEY, keys[-1])
    worker = SPARE_KEY if default else WORKER_KEY
    _stored(monkeypatch, launch, *keys)
    await launch.submit(_body(profile_credentials={}))
    rows = launch.session.of(JobSeatCredential)
    assert {row.seat_name: row.credential_id for row in rows} == {
        "lead": LEAD_KEY,
        "worker-1": worker,
        "worker-2": worker,
    }
    assert {row.binding["provider"] for row in rows} == {"anthropic", "openai"}
    assert set(launch.preflight.await_args.args[0]) == {LEAD_KEY, worker, JUDGE_KEY}


async def test_a_harness_picked_with_no_sign_in_gets_one_too(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, relist: Callable[[str], None]
) -> None:
    """A catalog pick that names no credential is chosen for like an untouched seat."""
    _stored(monkeypatch, launch, SAVED[WORKER_KEY])
    pick = {"harness": "codex", "provider_model_id": "openai/sol"}
    await launch.submit(_body({"seats": {"lead": pick}}))
    [lead] = [
        row for row in launch.session.of(JobSeatCredential) if row.seat_name == "lead"
    ]
    assert (lead.credential_id, lead.binding["model"]) == (WORKER_KEY, "sol")


@pytest.mark.parametrize(
    "keys, message",
    [
        ((LEAD_KEY, WORKER_KEY, SPARE_KEY), "'worker-1': more than one stored cred"),
        ((LEAD_KEY, JUDGE_KEY), "'worker-1': a model seat needs a saved credential"),
        ((), "'lead': a model seat needs a saved credential"),
    ],
    ids=["two and no default", "only the judge's", "none"],
)
async def test_a_seat_no_sign_in_can_be_chosen_for_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    keys: tuple[UUID, ...],
    message: str,
) -> None:
    """Choosing between two would guess who pays, so the launch names the seat."""
    _stored(monkeypatch, launch, *(SAVED[key] for key in keys))
    with pytest.raises(HTTPException, match=message) as refused:
        await launch.submit(_body(profile_credentials={}))
    assert refused.value.status_code == 409
    assert launch.session.rows == []


GROK, CURSOR, DEEPSEEK_KEY, OTHER_KEY = (UUID(int=n) for n in range(41, 45))
API_KEY = CredentialKind.API_KEY


async def _chosen(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    cli: str,
    model: str,
    keys: Mapping[UserCredential, tuple[str, ...] | None],
    pick: UserCredential | None = None,
) -> team_submission.TeamTargetSeat:
    """A *cli* seat as admitted, untouched or on *pick*, with each saved key's own model
    list, or None for a list that cannot be read."""
    lists = {key.credential_id: names for key, names in keys.items()}

    async def read(
        _session: Any, _source: Any, key: UserCredential, **_: Any
    ) -> ModelCatalog:
        """The list this key's provider answers with."""
        names = lists[key.credential_id]
        catalog = listing(key, dict.fromkeys(names or (), ()))
        down = CatalogFreshness.UNAVAILABLE
        return catalog if names is not None else replace(catalog, freshness=down)

    monkeypatch.setattr(team_submission, "user_listed_catalog", read)
    monkeypatch.setattr(team_submission, "credential_models_catalog", read)
    monkeypatch.setattr(
        jobs_service, "list_credentials", AsyncMock(return_value=list(keys))
    )
    monkeypatch.setattr(
        team_submission, "assert_usable_for_run", AsyncMock(return_value=pick)
    )
    seat = team_submission.TeamTargetSeat(
        "s",
        None,
        cli,
        model,
        None,
        True,
        False,
        False,
        False,
        credential_id=pick.credential_id if pick else None,
    )
    context = team_submission.TeamLaunch(
        launch.session,
        ALICE,
        launch.services,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        jobs_service.ModelAdmission(),
    )
    target = team_submission.TeamTarget("d", "d", (seat,))
    [admitted] = await context.admit(_body(), [target])
    return admitted.seats[0]


@pytest.mark.parametrize(
    "model, grok, cursor, harness",
    [
        ("grok-4.7", ("grok-4.7",), ("grok-4.7",), "grok-build"),
        ("grok-4.7", None, ("grok-4.7",), "cursor-cli"),
        ("grok-4.7", ("grok-4",), ("grok-4.7",), "cursor-cli"),
        ("composer-2", ("grok-4.7",), ("composer-2",), "cursor-cli"),
    ],
    ids=["both", "only Cursor's", "only Cursor's lists it", "a Cursor model"],
)
async def test_an_untouched_cursor_agent_seat_gets_a_key_that_runs_it(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    model: str,
    grok: tuple[str, ...] | None,
    cursor: tuple[str, ...],
    harness: str,
) -> None:
    """Two harnesses install `cursor-agent`: the one the model names goes first, and
    the other runs the seat when the first has no key whose list has the model."""
    keys = {saved(CURSOR, "cursor", API_KEY): cursor}
    if grok is not None:
        keys[saved(GROK, "xai")] = grok
    seat = await _chosen(monkeypatch, launch, "cursor-agent", model, keys)
    want = GROK if harness == "grok-build" else CURSOR
    assert (seat.credential_id, (seat.binding or {})["harness"]) == (want, harness)


@pytest.mark.parametrize(
    "cli, harness, default",
    [("pi", "pi", False), ("pi", "pi", True), ("kimi", "kimi-code", False)],
)
async def test_a_harness_with_no_provider_of_its_own_gets_a_key_listing_its_model(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    cli: str,
    harness: str,
    default: bool,
) -> None:
    """The default key or the only one whose list has the model, never one that
    lacks it, has expired or is the judge's."""
    past = datetime(2026, 1, 1, tzinfo=UTC)
    keys = {
        saved(DEEPSEEK_KEY, "deepseek", API_KEY, is_default=default): ("flash",),
        saved(OTHER_KEY, "openai", API_KEY, is_default=True): ("sol",),
        saved(SPARE_KEY, "openai", API_KEY, expires_at=past): ("flash",),
        saved(JUDGE_KEY, "openai", API_KEY): ("flash",),
    }
    if default:
        keys[saved(LEAD_KEY, "cheaperinference", API_KEY)] = ("flash",)
    seat = await _chosen(monkeypatch, launch, cli, "flash", keys)
    binding = seat.binding or {}
    assert (seat.credential_id, binding["harness"]) == (DEEPSEEK_KEY, harness)


@pytest.mark.parametrize(
    "cli, keys, message",
    [
        ("cursor-agent", {(CURSOR, "cursor"): ("sol",)}, "needs a saved credential"),
        ("pi", {(JUDGE_KEY, "openai"): ("flash",)}, "needs a saved credential"),
        (
            "pi",
            {(DEEPSEEK_KEY, "deepseek"): ("flash",), (OTHER_KEY, "openai"): ("flash",)},
            "more than one stored credential .*'deepseek', 'openai'",
        ),
    ],
    ids=["a list without the model", "only the judge's", "two and no default"],
)
async def test_a_seat_no_listed_key_can_be_chosen_for_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    cli: str,
    keys: dict[tuple[UUID, str], tuple[str, ...]],
    message: str,
) -> None:
    """No key that runs the seat, or two with nothing between them, names the seat."""
    rows = {saved(*key, API_KEY): names for key, names in keys.items()}
    with pytest.raises(team_submission.RunGroupRefused, match=f"'s': .*{message}"):
        await _chosen(monkeypatch, launch, cli, "flash", rows)


@pytest.mark.parametrize(
    "cli, provider, others, message",
    [
        ("cursor-agent", "cursor", (), "expected a fresh catalog"),
        ("pi", "deepseek", (), "expected a fresh catalog"),
        ("pi", "deepseek", ("sol",), "expected a fresh catalog"),
        ("pi", "deepseek", ("flash",), None),
    ],
    ids=["cursor-agent", "pi", "another key lacks the model", "another key has it"],
)
async def test_a_seat_whose_keys_list_cannot_be_read_says_so(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    cli: str,
    provider: str,
    others: tuple[str, ...],
    message: str | None,
) -> None:
    """An unreadable list is not a missing key: the reason is given when no other key
    runs the seat, and the key is passed over when one does."""
    keys: dict[UserCredential, tuple[str, ...] | None] = {
        saved(CURSOR, provider, API_KEY, is_default=True): None
    }
    if others:
        keys[saved(OTHER_KEY, "openai", API_KEY)] = others
    if message is None:
        seat = await _chosen(monkeypatch, launch, cli, "flash", keys)
        assert seat.credential_id == OTHER_KEY
        return
    with pytest.raises(team_submission.RunGroupRefused, match=f"'s': {message}"):
        await _chosen(monkeypatch, launch, cli, "flash", keys)


@pytest.mark.parametrize("names", [("maker/m",), None], ids=["listed", "unreadable"])
async def test_a_key_its_cli_would_hold_runs_a_seat_only_when_picked(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, names: tuple[str, ...] | None
) -> None:
    """Junie holds an OpenRouter key itself, so an untouched seat never gets one,
    whatever its list says; picked on the seat, it runs."""
    key = saved(OTHER_KEY, "openrouter", API_KEY)
    with pytest.raises(team_submission.RunGroupRefused, match="needs a saved cred"):
        await _chosen(monkeypatch, launch, "junie", "maker/m", {key: names})
    seat = await _chosen(
        monkeypatch, launch, "junie", "maker/m", {key: ("maker/m",)}, pick=key
    )
    assert (seat.credential_id, (seat.binding or {})["route"]) == (OTHER_KEY, "direct")


async def test_a_judge_on_the_platform_gateway_is_refused(launch: Launch) -> None:
    """Such a judge rides its run's agent route, which a team job does not have."""
    body = _body(
        env={"REWARDKIT_JUDGE": "openai/cheaperinference/m"}, judge_credential_id=None
    )
    with pytest.raises(HTTPException, match="needs a platform gateway") as refused:
        await launch.submit(body)
    assert refused.value.status_code == 409
    assert launch.session.rows == []


async def test_a_seat_key_that_cannot_run_refuses_by_seat(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A revoked key stops the launch and names the seat that asked for it."""

    async def usable(_session: Any, *, credential_id: UUID, user_id: str) -> Any:
        """Only the worker's key is dead."""
        if credential_id == WORKER_KEY:
            raise CredentialUnusable("agent credential is revoked")
        return SAVED[credential_id]

    monkeypatch.setattr(team_submission, "assert_usable_for_run", usable)
    with pytest.raises(HTTPException, match="seat 'worker-1': .* revoked") as refused:
        await launch.submit(_body(profile_credentials=KEYS))
    assert refused.value.status_code == 409
    assert launch.session.rows == []


async def test_a_gateway_seat_is_the_owners_to_launch(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A gateway seat with no key of its own would spend the owner's, so another
    person's launch is refused."""
    launch.services.gateway_route_lifecycle = MagicMock()
    intent = SimpleNamespace(
        plan=SimpleNamespace(gateway_model="openrouter/m"), deployment_alias=None
    )
    monkeypatch.setattr(
        team_submission, "_platform_gateway_intent", lambda *_, **__: intent
    )
    with pytest.raises(HTTPException, match="seat 'lead': .*the owner's own"):
        await launch.submit(_body({"seats": {"lead": GATEWAY_SEAT}}))
    assert launch.session.rows == []


async def test_every_key_is_probed_for_the_run_before_the_lock(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A key refresh locks its row from another connection, so each seat's and the
    judge's key is covered for the declared run before this launch locks or writes."""
    order: list[str] = []
    monkeypatch.setattr(team_submission, "_declared_run_seconds", lambda _task: 90.0)
    launch.preflight.side_effect = lambda *_, **__: order.append("keys")
    monkeypatch.setattr(
        team_submission,
        "_lock_submission_scope",
        AsyncMock(side_effect=lambda *_, **__: order.append("lock")),
    )
    await launch.submit(_body(profile_credentials=KEYS))
    named, covered = launch.preflight.await_args_list
    assert set(named.args[0]) == {None, LEAD_KEY, WORKER_KEY, JUDGE_KEY}
    assert set(covered.args[0]) == {LEAD_KEY, WORKER_KEY, JUDGE_KEY}
    assert covered.kwargs == {"run_seconds": 90.0}
    assert order == ["keys", "keys", "lock"]


async def test_a_launch_over_the_ceiling_writes_nothing(launch: Launch) -> None:
    """The estimate of every model-backed seat is checked before the job is written."""
    launch.ceiling.side_effect = SpendRefused(
        SimpleNamespace(reason="over the ceiling")  # type: ignore[arg-type]
    )
    with pytest.raises(HTTPException, match="over the ceiling") as refused:
        await launch.submit(_body())
    assert refused.value.status_code == 402
    assert launch.ceiling.await_args.kwargs["estimated_usd"] == 6.0
    assert launch.session.rows == []


def _replay(launch: Launch, job: JobSubmission) -> None:
    """Let the next launch find *job* still active, with the rows it wrote."""
    written = launch.session
    launch.session = RetrySession(written, [launch.task, launch.task])
    stored = launch.session.scalars.side_effect

    async def select(statement: Any) -> list[Any]:
        """The active job, else the rows the statement names."""
        kind = statement.column_descriptions[0]["entity"]
        return [job] if kind is JobSubmission else await stored(statement)

    launch.session.scalars = AsyncMock(side_effect=select)


SEAT = {
    "harness": "codex",
    "provider_model_id": "openai/sol",
    "credential_id": str(SPARE_KEY),
}
#: One catalog seat; both workers keep the task's own runtime on their own key.
SEATS = {"seats": {"lead": SEAT, **WORKERS}}
GATEWAY_SEAT = {"harness": "codex", "provider_model_id": "m", "gateway": "litellm"}


@pytest.fixture
def relist(monkeypatch: pytest.MonkeyPatch, launch: Launch) -> Callable[[str], None]:
    """Catalog seats pass the options check; the returned call moves the codex release
    the stored list was read at."""
    monkeypatch.setattr(
        team_submission.TeamLaunch, "_catalog_options", AsyncMock(return_value={})
    )

    async def freeze(*_: Any, requested: Any, **__: Any) -> dict[str, str]:
        """Each pick, else a newest release no sign-in has listed yet."""
        return {"codex": "9.9.9", "claude-code": "2.2.0", **requested}

    monkeypatch.setattr(router, "freeze_launch_versions", freeze)
    monkeypatch.setattr(router, "refresh_missing_picks", AsyncMock())

    def move(version: str) -> None:
        """List codex's models at *version*."""
        stored_lists(monkeypatch, version)

    return move


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch, launch: Launch, listed: Any) -> Launch:
    """A launch whose seat picks go through the real model, option and level checks."""
    listed["openai"]["luna"] = ("low", "high")
    launch.admission = jobs_service.ModelAdmission()
    prime = SimpleNamespace(prime=AsyncMock(return_value=launch.admission))
    select = AsyncMock(return_value={CredentialRole.JUDGE: SAVED[JUDGE_KEY]})
    monkeypatch.setattr(launch.admission, "select", select)
    monkeypatch.setattr(router, "ModelAdmission", lambda: prime)
    launch.catalogs = SimpleNamespace(provider_for_harness=provider_for_harness)

    async def stored(_session: Any, _row: Any, key: Any, *, version: str) -> Any:
        """The key's list, read by the check as the seat's own lookup reads it."""
        return listing(key, listed[key.provider.value], version or LISTED_RELEASE)

    codex = NativeAgentDefinition(
        "codex",
        CredentialProvider.OPENAI,
        (LOGIN,),
        ModelCatalogState.RUNTIME_DEFAULT,
    )
    for name, value in {
        "_listed_for_admission": stored,
        "list_credentials": AsyncMock(return_value=[]),
        # What Harbor's roster answers; loading it takes seconds.
        "credential_requirements_for_agents": lambda agents: [
            (CredentialProvider.OPENAI, frozenset({LOGIN})) for _ in agents
        ],
        "native_agent_definitions": lambda: (codex,),
    }.items():
        monkeypatch.setattr(jobs_service, name, value)
    return launch


@pytest.mark.parametrize("model", ["luna", "openai/luna"], ids=["id", "Harbor name"])
async def test_a_picked_model_launches_by_either_name(
    checked: Launch, model: str
) -> None:
    """The page sends the id its key's list shows; the seat runs that listed row, with
    the level picked for it."""
    options = {"reasoning_effort": "high"}
    pick = {**SEAT, "provider_model_id": model, "options": options}
    await checked.submit(_body({"seats": {"lead": pick, **WORKERS}}))
    [key] = [k for k in checked.session.of(JobSeatCredential) if k.seat_name == "lead"]
    assert (key.credential_id, key.binding["model"]) == (SPARE_KEY, "luna")
    assert key.binding["effort"] == "high"
    [seat] = [s for s in checked.session.of(JobTeamSeat) if s.seat_name == "lead"]
    assert (seat.model, seat.reasoning, seat.options) == (model, "high", options)


@pytest.mark.parametrize("model", ["luna", "openai/luna"], ids=["id", "Harbor name"])
@pytest.mark.parametrize(
    "options, message",
    [
        ({}, "seat 'lead': codex needs a reasoning effort for openai/luna"),
        ({"reasoning_effort": "max"}, "seat 'lead': .*not offered for the picked"),
    ],
    ids=["no level", "a level the model lacks"],
)
async def test_a_picked_models_levels_are_checked_by_either_name(
    checked: Launch, model: str, options: dict[str, str], message: str
) -> None:
    """A pick by id meets the rules a single launch of that listed model meets."""
    pick = {**SEAT, "provider_model_id": model, "options": options}
    with pytest.raises(HTTPException, match=message) as refused:
        await checked.submit(_body({"seats": {"lead": pick, **WORKERS}}))
    assert refused.value.status_code == 409
    assert checked.session.rows == []


async def test_the_same_launch_answers_with_its_active_job(
    launch: Launch, relist: Callable[[str], None]
) -> None:
    """A repeated launch returns the running job, spends nothing again, and keeps the
    release that job froze even after a newer one was listed."""
    body = _body(SEATS)
    job = await launch.submit(body)
    # The release the launch froze, not the one codex's models were listed at.
    assert [s.harness_version for s in launch.session.of(JobTeamSeat)] == [
        "9.9.9",
        None,
        None,
    ]
    relist("0.179.0")
    _replay(launch, job)
    launch.ceiling.reset_mock()
    assert await launch.submit(body) is job
    assert launch.session.rows == []
    launch.ceiling.assert_not_awaited()


@pytest.mark.parametrize(
    "other, field",
    [
        (
            {"team_lineup": {"authored": True}, "profile_credentials": KEYS},
            "team lineup",
        ),
        (
            {
                "team_lineup": {
                    "seats": {
                        "lead": {**SEAT, "credential_id": str(WORKER_KEY)},
                        **WORKERS,
                    }
                }
            },
            "team lineup",
        ),
        ({"harness_versions": {"codex": "0.179.0"}}, "team lineup"),
        ({"env": {**JUDGE_ENV, "CODEX_MODEL_EFFORT": "high"}}, "env"),
    ],
    ids=["lineup", "seat key", "picked release", "judge"],
)
async def test_another_launch_does_not_answer_with_the_active_job(
    launch: Launch, relist: Callable[[str], None], other: dict[str, Any], field: str
) -> None:
    """While one lineup runs, a different one is refused by what differs."""
    first = {"team_lineup": SEATS}
    job = await launch.submit(_body(**first))
    _replay(launch, job)
    with pytest.raises(HTTPException) as refused:
        await launch.submit(_body(**{**first, **other}))
    assert refused.value.detail == f"active job has incompatible intent: {field}"
    assert launch.session.rows == []


async def test_a_profile_key_is_part_of_the_launch(launch: Launch) -> None:
    """A profile's key moves no lineup digest, so the replay compares it itself."""
    job = await launch.submit(_body(profile_credentials=KEYS))
    _replay(launch, job)
    with pytest.raises(HTTPException, match="incompatible intent: team lineup$"):
        await launch.submit(
            _body(profile_credentials={**KEYS, "worker-2": str(SPARE_KEY)})
        )


def _retried(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, source: JobSubmission
) -> RetrySession:
    """Fail *source*'s agent and stand in for what an ungrouped retry reads."""
    source.status, source.failure_stage = RunStatus.FAILED, "agent"
    source.failure_retryable, source.attempts = True, 3
    source.external_ref, source.last_error = "vm-1", "agent died"
    session = RetrySession(launch.session, [False, source, None, launch.task])
    for name, value in {
        "select_credentials_for_job": AsyncMock(
            return_value={CredentialRole.JUDGE: SAVED[JUDGE_KEY]}
        ),
        "raw_judge_credential_refusal": lambda *_, **__: None,
        "_subject_admits_raw_judge": lambda *_: True,
        "_lock_retry_scope_and_refuse_active": AsyncMock(),
        "retry_organization": AsyncMock(return_value=None),
        "admit_launch": AsyncMock(return_value=ORGANIZATION),
        "enforce_ceiling": AsyncMock(),
        "replacement_images": AsyncMock(return_value=([], {})),
    }.items():
        monkeypatch.setattr(jobs_service, name, value)
    monkeypatch.setattr(team_submission, "reresolve_for_retry", AsyncMock())
    return session


async def _retry(launch: Launch, session: RetrySession, source: JobSubmission) -> Any:
    """Press Retry on *source* through its route."""
    return await router.retry_agent(
        principal=ALICE,
        session=session,
        services=launch.services,
        settings=SimpleNamespace(  # type: ignore[arg-type]
            credential_model_catalogs=[], job_estimated_tokens_per_trial=1_000_000
        ),
        catalogs=launch.catalogs,
        job_id=source.job_id,
    )


def _bindings(session: Recorder) -> dict[str, Any]:
    """Seat name -> the binding stored beside its key."""
    return {row.seat_name: row.binding for row in session.of(JobSeatCredential)}


async def test_a_launch_freezes_each_seats_binding(launch: Launch) -> None:
    """Every seat stores what it was admitted to run; two seats may share one login. No
    row holds a secret, and the seat rows stay fit for the public evaluation digest."""
    await launch.submit(_body())
    codex = {
        "provider": "openai",
        "kind": "oauth_subscription",
        "route": "login",
        "protocol": "responses",
        "harness": "codex",
        "version": LISTED_RELEASE,
        "model": "sol",
        "effort": None,
    }
    claude = {
        **codex,
        "provider": "anthropic",
        "protocol": "messages",
        "harness": "claude-code",
        # Its list names no release, and the task image brings the CLI.
        "version": None,
        "model": "opus",
    }
    assert _bindings(launch.session) == {
        "lead": claude,
        "worker-1": codex,
        "worker-2": codex,
    }
    stored = [
        _columns(row)
        for kind in (JobSubmission, JobTeamLineup, JobTeamSeat, JobSeatCredential)
        for row in launch.session.of(kind)
    ]
    assert "vault/" not in repr(stored)
    seats = {row.seat_name: _columns(row) for row in launch.session.of(JobTeamSeat)}
    assert _normalize_team_seats(seats) is not None


async def test_a_tier_in_a_picks_model_name_reaches_the_team_that_runs(
    launch: Launch, relist: Callable[[str], None], listed: Any
) -> None:
    """The team, the seat row and the grant name one model and effort: the hub refuses
    a model its grant does not name, and the CLI takes the effort apart from it."""
    listed["openai"]["sol"] = ("medium", "high")
    seats = {
        "lead": {**SEAT, "provider_model_id": "openai/sol-high"},
        "worker-1": {**SEAT, "options": {"reasoning_effort": "medium"}},
        "worker-2": {**SEAT, "options": {"reasoning_effort": "high"}},
    }
    await launch.submit(_body({"seats": seats}))
    want = {
        "lead": ("openai/sol", "high"),
        "worker-1": ("openai/sol", "medium"),
        "worker-2": ("openai/sol", "high"),
    }
    [lineup] = launch.session.of(JobTeamLineup)
    members = lineup.effective_team["members"]
    assert {m["name"]: (m["model"], m["reasoning"]) for m in members} == want
    rows = launch.session.of(JobTeamSeat)
    assert {s.seat_name: (s.model, s.reasoning) for s in rows} == want
    grants = _bindings(launch.session)
    assert {n: (f"openai/{b['model']}", b["effort"]) for n, b in grants.items()} == want


async def test_a_pick_keeps_every_option_its_launch_admitted(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    relist: Callable[[str], None],
    listed: Any,
) -> None:
    """An option beside the effort is stored on the seat, where its page reads it."""
    listed["openai"]["sol"] = ("medium", "high")
    options = {"reasoning_effort": "high", "web_search": "live"}
    monkeypatch.setattr(
        team_submission.TeamLaunch, "_catalog_options", AsyncMock(return_value=options)
    )
    pick = {**SEAT, "options": options}
    await launch.submit(
        _body({"seats": {"lead": pick, **dict.fromkeys(WORKERS, pick)}})
    )
    rows = launch.session.of(JobTeamSeat)
    assert len(rows) == 3
    assert all((s.options, s.reasoning) == (options, "high") for s in rows)


@pytest.mark.parametrize(
    "command, model, reasoning, granted, runs",
    [
        (None, "openai/sol-high", None, "sol", ("openai/sol", "high")),
        ("x {model} {reasoning}", "sol-high", None, "sol", ("sol", "high")),
        ("x {model} {reasoning}", "sol-{reasoning}", "high", "sol", ("sol", "high")),
        ("agy --model {model}", "sol-high", "high", "sol", ("sol-high", "high")),
        ("x {model} {reasoning}", "sol-high", "high", "sol-high", ("sol-high", "high")),
    ],
    ids=["a pick", "an effort argument", "a template", "no argument", "a whole name"],
)
def test_a_seat_keeps_its_tier_where_its_command_can_pass_it(
    command: str | None,
    model: str,
    reasoning: str | None,
    granted: str,
    runs: tuple[str, str],
) -> None:
    """A command with no effort argument, as Roll Call's agy seats have, says its effort
    only in the model name, and a listed name that ends in a tier is a whole name."""
    member = {"name": "a", "cli": "x", "command": command}
    member |= {"model": model, "reasoning": reasoning}
    frozen = team_submission._frozen_runtime(
        member, {"kind": "api_key", "model": granted, "effort": "high"}
    )
    assert (frozen["model"], frozen["reasoning"]) == runs


@pytest.mark.parametrize(
    "route, command, written, level",
    [
        ("native", "pi {model}", {"model": "sol-ultra"}, "ultra"),
        ("byok", "pi {model}", {"model": "sol-ultra"}, None),
        ("byok", "pi {model}", {"model": "sol-ultra", "reasoning": "ultra"}, None),
        ("byok", "pi {reasoning}", {"model": "sol", "reasoning": "ultra"}, "ultra"),
        ("native", None, {"model": "sol", "reasoning": "ultra"}, None),
    ],
    ids=[
        "its own key",
        "a gateway key",
        "written twice",
        "a place for the level",
        "no command",
    ],
)
def test_a_gateway_seat_claims_no_level_that_only_its_models_name_holds(
    route: str, command: str | None, written: dict[str, str], level: str | None
) -> None:
    """There the worker gives the task's command the served name, which has no level."""
    binding = {"route": route, "kind": "api_key", "model": "openai/sol", "effort": None}
    seat = team_submission.TeamTargetSeat(
        "a", None, "pi", written["model"], None, True, False, False, False
    )
    member = {"name": "a", "cli": "pi", "command": command, **written}
    row = team_submission._frozen_seat(replace(seat, binding=binding), member)
    assert (row.model, row.reasoning) == ("sol", level)


def _worker(
    monkeypatch: pytest.MonkeyPatch, cli: str, key: UserCredential, wrote: str
) -> None:
    """Give `TEAM`'s first worker this CLI, saved *key* and these task.toml lines."""
    head, _, tail = TEAM.decode().partition(
        'model = "sol"\ncommand = "codex -m {model}"'
    )
    above, _, below = head.rpartition('cli = "codex"')
    toml = f'{above}cli = "{cli}"{below}{wrote}{tail}'
    monkeypatch.setitem(SAVED, WORKER_KEY, key)
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(return_value={"task.toml": toml.encode()}),
    )


def _ran(session: Any) -> tuple[Any, ...]:
    """What the first worker's roster entry, seat row and grant say."""
    [lineup] = session.of(JobTeamLineup)
    [entry] = [m for m in lineup.effective_team["members"] if m["name"] == "worker-1"]
    [row] = [s for s in session.of(JobTeamSeat) if s.seat_name == "worker-1"]
    return (
        (entry["model"], entry.get("reasoning")),
        (row.model, row.reasoning),
        _bindings(session)["worker-1"]["effort"],
    )


PASSES = "codex -m {model} -c effort={reasoning}"
PI = "pi --model {model} --thinking {reasoning}"


@pytest.mark.parametrize(
    "command, model, reasoning, member, seat, granted",
    [
        (PASSES, "sol", "xhigh", ("sol", "xhigh"), ("sol", "xhigh"), "xhigh"),
        (PASSES, "sol", "ultra", ("sol", "ultra"), ("sol", None), None),
        (PASSES, "sol-low", "high", ("sol-low", "high"), ("sol", "high"), "high"),
        (None, "sol-low", "high", ("sol-low", "high"), ("sol", "high"), "high"),
        ("codex -m {model}", "sol", "high", ("sol", None), ("sol", None), None),
        ("x {model}", "sol-low", "high", ("sol-low", "low"), ("sol", "low"), "low"),
        ("pi {model}", "sol-low", "high", ("sol-low", "low"), ("sol", "low"), "low"),
        (
            "x {model}",
            "sol-high",
            "high",
            ("sol-high", "high"),
            ("sol", "high"),
            "high",
        ),
        (
            "x {model}",
            "sol-{reasoning}",
            "ultra",
            ("sol-{reasoning}", "ultra"),
            ("sol", None),
            None,
        ),
        (PASSES, "sol-bogus", "bogus", ("sol-bogus", "bogus"), ("sol", None), None),
        (None, "sol-bogus", "bogus", ("sol-bogus", "bogus"), ("sol", None), None),
        (PI, "sol", "bogus", *[("sol", "bogus")] * 2, None),
        (PI, "sol-bogus", "bogus", ("sol-bogus", "bogus"), ("sol", "bogus"), None),
        (PI, "sol-low", "bogus", *[("sol", "low")] * 2, "low"),
        (
            "pi {model}",
            "sol-bogus",
            "bogus",
            ("sol-bogus", "bogus"),
            ("sol", "bogus"),
            None,
        ),
        (
            "pi {model}",
            "sol-{reasoning}",
            "bogus",
            ("sol-{reasoning}", "bogus"),
            ("sol", "bogus"),
            None,
        ),
        (
            "x {model}",
            "sol-{reasoning}",
            "xhigh",
            ("sol-{reasoning}", "xhigh"),
            ("sol-xhigh", "xhigh"),
            "xhigh",
        ),
        (PASSES, "sol-ultra", None, ("sol-ultra", None), ("sol", None), None),
        (None, "sol-ultra", None, ("sol-ultra", None), ("sol", None), None),
        (PI, "sol-ultra", None, ("sol-ultra", "ultra"), ("sol", "ultra"), None),
        (
            "pi {model}",
            "sol-ultra",
            None,
            ("sol-ultra", "ultra"),
            ("sol", "ultra"),
            None,
        ),
    ],
    ids=[
        "unlisted",
        "not taken by Harbor",
        "in the name and the command",
        "one in the name and another written, with no command",
        "no place in the command",
        "no place, one in the name",
        "no place, one in the name its command passes",
        "no place, the same one in the name and unlisted",
        "not taken, filled into the name",
        "not taken, in the name, on a CLI whose command never runs",
        "not taken, in the name, with no command",
        "not taken, passed by its command",
        "not taken, in the name and passed by its command",
        "not taken, beside one in the name that is",
        "not taken, in the name its command passes",
        "not taken, filled into the name its command passes",
        "filled into a name the list holds whole",
        "not taken, only in the name, on a CLI whose command never runs",
        "not taken, only in the name, with no command",
        "not taken, only in the name, by a command with a place for both",
        "not taken, only in the name its command passes",
    ],
)
async def test_an_untouched_seat_launches_and_retries_with_the_effort_it_can_run(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    listed: Any,
    relist: Callable[[str], None],
    command: str | None,
    model: str,
    reasoning: str | None,
    member: tuple[str, str | None],
    seat: tuple[str, str | None],
    granted: str | None,
) -> None:
    """The seat says what it launched with, also a level only its own command passes,
    and a retry of it gives the same grant, also when its list has no level left."""
    listed["openai"] |= {"sol": ("low", "ultra"), "sol-xhigh": ()}
    wrote = f'model = "{model}"\n'
    if reasoning is not None:
        wrote += f'reasoning = "{reasoning}"\n'
    if command is not None:
        wrote += f'command = "{command}"'
    cli, kind = "codex", CredentialKind.OAUTH_SUBSCRIPTION
    if command and command.startswith("pi "):
        cli, kind = "pi", CredentialKind.API_PROXY
        monkeypatch.setattr(
            team_submission,
            "credential_models_catalog",
            AsyncMock(side_effect=lambda _s, _c, key: listing(key, listed["openai"])),
        )
    _worker(monkeypatch, cli, saved(WORKER_KEY, "openai", kind), wrote)
    source = await launch.submit(_body())
    assert _ran(launch.session) == (member, seat, granted)
    launch.services.model_gateway = None
    for levels in (("low", "ultra"), ()):
        listed["openai"]["sol"] = levels
        session = _retried(monkeypatch, launch, source)
        await _retry(launch, session, source)
        assert _ran(session) == (member, seat, granted)


async def test_a_row_that_kept_its_level_in_the_name_still_retries(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    listed: Any,
    relist: Callable[[str], None],
) -> None:
    """Rows from before 2026-12-24 say `gemini-helium-high`, and a retry copies them."""
    others = team_submission.user_listed_catalog

    async def read(session: Any, row: Any, key: UserCredential, **kw: Any) -> Any:
        """Antigravity's list names a release, as codex's does."""
        if key.credential_id != WORKER_KEY:
            return await others(session, row, key, **kw)
        return listing(key, {"gemini-helium": ("high",)}, "1.2.0")

    monkeypatch.setattr(team_submission, "user_listed_catalog", read)
    codex = b'cli = "codex"\nmodel = "sol"\ncommand = "codex -m {model}"'
    agy = b'cli = "agy"\nmodel = "gemini-helium-high"\ncommand = "agy --model {model}"'
    monkeypatch.setitem(SAVED, WORKER_KEY, saved(WORKER_KEY, "antigravity"))
    files = {"task.toml": TEAM.replace(codex, agy)}
    monkeypatch.setattr(
        team_submission, "read_bundle_files", AsyncMock(return_value=files)
    )
    source = await launch.submit(_body())
    named, granted = ("gemini-helium-high", "high"), "high"
    assert _ran(launch.session) == (named, ("gemini-helium", "high"), granted)
    [row] = [s for s in launch.session.of(JobTeamSeat) if s.seat_name == "worker-1"]
    row.model = "gemini-helium-high"
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    await _retry(launch, session, source)
    assert _ran(session) == (named, named, granted)


async def test_a_retry_runs_what_ran_after_its_model_gains_a_level(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    listed: Any,
    relist: Callable[[str], None],
) -> None:
    """A seat that ran with no level runs so again, whatever its list says now."""
    source = await launch.submit(_body())
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    listed["openai"]["sol"] = ("medium",)
    assert (await _retry(launch, session, source)).retry_of_job_id == source.job_id
    assert _bindings(session)["worker-1"]["effort"] is None


def _lead(**seat: Any) -> dict[str, Any]:
    """A launch whose lead is `SEAT` with these changes."""
    return {"lineup": {"seats": {"lead": {**SEAT, **seat}, **WORKERS}}}


@pytest.mark.parametrize(
    "fields, message",
    [
        (
            {"profile_credentials": {**KEYS, "worker-2": str(LEAD_KEY)}},
            "seat 'worker-2': codex has no team route for anthropic",
        ),
        (
            {"profile_credentials": {k: KEYS[k] for k in ("lead", "worker-1")}},
            "seat 'worker-2': a model seat needs a saved credential, and none was",
        ),
        (_lead(provider_model_id="openai/other"), "seat 'lead': .*exact team model"),
        (_lead(compaction=True), "seat 'lead': unsupported team seat option"),
        (
            _lead(harness="opencode"),
            "seat 'lead': opencode has no team route for openai",
        ),
        (_lead(gateway="litellm"), "seat 'lead': seat gateway and credential route"),
        (
            {**_lead(), "harness_versions": {"codex": "0.177.0"}},
            "seat 'lead': catalog does not match the selected executable version",
        ),
        (
            {"harness_versions": {"codex": "0.177.0"}},
            "seat 'worker-1': catalog does not match the selected executable version",
        ),
    ],
    ids=[
        "provider",
        "no key",
        "model",
        "compaction",
        "cli",
        "gateway",
        "version",
        "version of a seat's own command",
    ],
)
async def test_an_incompatible_seat_is_refused_by_name(
    launch: Launch, relist: Any, fields: dict[str, Any], message: str
) -> None:
    """Nothing is written or charged for a seat its own key cannot run."""
    with pytest.raises(HTTPException, match=message) as refused:
        await launch.submit(_body(**fields))
    assert refused.value.status_code == 409
    assert launch.session.rows == []
    launch.ceiling.assert_not_awaited()


@pytest.mark.parametrize(
    "fields, status, message",
    [
        ({"user_id": "bob"}, 403, "belongs to the user who registered it"),
        ({"revoked_at": datetime(2026, 12, 1, tzinfo=UTC)}, 409, "'worker-1': .*revo"),
    ],
    ids=["another user's", "revoked"],
)
async def test_a_seat_runs_only_on_its_launchers_live_key(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    fields: dict[str, Any],
    status: int,
    message: str,
) -> None:
    """Ownership and health come from the stored credential, by the real check."""
    keys = {**SAVED, WORKER_KEY: saved(WORKER_KEY, "openai", **fields)}
    launch.session.get = AsyncMock(side_effect=lambda _kind, key: keys.get(key))
    monkeypatch.setattr(
        team_submission, "assert_usable_for_run", credentials.assert_usable_for_run
    )
    with pytest.raises(HTTPException, match=message) as refused:
        await launch.submit(_body())
    assert refused.value.status_code == status
    assert launch.session.rows == []


async def test_a_seat_that_waits_for_a_message_is_checked_like_any_other(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, listed: Any
) -> None:
    """A deferred seat spends its key later, so its model is still checked now."""
    head, worker = TEAM.rsplit(b'model = "sol"', 1)
    waiting = head + b'model = "luna"\nstart = "on_message"' + worker
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(return_value={"task.toml": waiting}),
    )
    await launch.submit(_body())
    assert _bindings(launch.session)["worker-2"]["model"] == "luna"
    del listed["openai"]["luna"]
    launch.session.rows.clear()
    with pytest.raises(HTTPException, match="seat 'worker-2': .*exact team model"):
        await launch.submit(_body())
    assert launch.session.rows == []


async def test_lineups_that_differ_only_in_effort_freeze_their_own_binding(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, listed: Any
) -> None:
    """The effort is part of what a seat runs, so one check cannot stand for two."""
    listed["openai"]["sol"] = ("medium", "high")
    seat = team_submission.TeamTargetSeat(
        "worker-1",
        None,
        "codex",
        "sol",
        "medium",
        False,
        False,
        False,
        False,
        credential_id=WORKER_KEY,
    )
    targets = [
        team_submission.TeamTarget(level, level, (replace(seat, reasoning=level),))
        for level in ("medium", "high")
    ]
    context = team_submission.TeamLaunch(
        launch.session,
        ALICE,
        launch.services,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        launch.admission,
    )
    admitted = await context.admit(_body(), targets)
    assert [(target.seats[0].binding or {})["effort"] for target in admitted] == [
        "medium",
        "high",
    ]


DEEPSEEK = "deepseek-flash"


@pytest.fixture
def pi_launch(monkeypatch: pytest.MonkeyPatch, launch: Launch) -> Launch:
    """Give both Pi workers the same saved key and priced model."""
    key = saved(WORKER_KEY, "deepseek", CredentialKind.API_KEY)
    monkeypatch.setitem(SAVED, WORKER_KEY, key)
    team = TEAM.replace(b"codex", b"pi").replace(b'"sol"', b'"deepseek-flash"')
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(return_value={"task.toml": team}),
    )
    catalog = listing(key, {DEEPSEEK: ()})
    price = ModelPrice(Decimal("0.000002"), Decimal("0.000004"), datetime.now(UTC))
    priced = replace(catalog, models=(replace(catalog.models[0], price=price),))
    monkeypatch.setattr(
        team_submission, "credential_models_catalog", AsyncMock(return_value=priced)
    )
    admission = jobs_service.ModelAdmission()
    launch.admission.own_key_listing = admission.own_key_listing
    launch.admission.keep_own_key_listing = admission.keep_own_key_listing
    launch.catalogs.own_key_catalog = AsyncMock(return_value=priced)
    launch.session.get = AsyncMock(return_value=key)
    launch.session.refresh = AsyncMock()
    launch.services.settings.cheaperinference_byok_enabled = True
    launch.services.gateway_route_lifecycle = SimpleNamespace(
        gateway_id="gateway", secret_ref=lambda route_id: f"vault/{route_id}"
    )
    monkeypatch.setattr(jobs_service, "get_settings", lambda: launch.services.settings)
    return launch


async def test_shared_key_freezes_one_route_per_seat(pi_launch: Launch) -> None:
    """Two Pi seats sharing a key each get a virtual key of their own, and every key
    answers to the real model name the CLI sends."""
    launch = pi_launch
    job = await launch.submit(_body())
    routes = launch.session.of(PluginRunGatewayRoute)
    assert {route.role for route in routes} == {"seat/worker-1", "seat/worker-2"}
    assert len(routes) == 2
    for attr in ("route_id", "key_alias", "secret_ref"):
        assert len({getattr(route, attr) for route in routes}) == 2
    assert routes[0].deployment_alias == routes[1].deployment_alias
    for route in routes:
        assert route.run_id == job.job_id
        assert route.credential_id == WORKER_KEY
        assert route.credential_secret_ref == SAVED[WORKER_KEY].secret_ref
        assert route.model == route.cli_model == "deepseek/deepseek-flash"
        assert route.protocol == "openai_compatible"
        assert (route.input_cost_per_token, route.output_cost_per_token) == (2e-6, 4e-6)
        assert route.token_id is route.minted_at is None
    _replay(launch, job)
    assert await launch.submit(_body()) is job
    assert launch.session.rows == []


@pytest.mark.parametrize("contributor", [ALICE.user_id, "other"])
async def test_launcher_retries_freeze_fresh_seat_roles(
    monkeypatch: pytest.MonkeyPatch, pi_launch: Launch, contributor: str
) -> None:
    """Only the package contributor can retry with fresh seat routes."""
    launch = pi_launch
    launch.task.contributor_id = contributor
    binding = {
        "provider": "deepseek",
        "kind": "api_key",
        "route": "byok",
        "protocol": "chat_completions",
        "harness": "pi",
        "version": "1.10.0",
        "model": "deepseek/deepseek-flash",
        "effort": None,
    }
    source = await launch.submit(_body())
    old = launch.session.of(PluginRunGatewayRoute)
    source.harbor_job_config = source.harbor_job_config | {
        "start_sh": {
            "gateway_seats": {
                name: {"credential_id": str(WORKER_KEY), "binding": binding}
                for name in ("worker-1", "worker-2")
            }
        }
    }
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    if contributor != ALICE.user_id:
        with pytest.raises(HTTPException, match="only the person who added"):
            await _retry(launch, session, source)
        assert not session.of(PluginRunGatewayRoute)
        return
    replacement = await _retry(launch, session, source)
    routes = session.of(PluginRunGatewayRoute)
    assert {route.run_id for route in routes} == {replacement.job_id}
    assert {route.role for route in routes} == {"seat/worker-1", "seat/worker-2"}
    assert {route.secret_ref for route in routes}.isdisjoint(r.secret_ref for r in old)
    assert all(route.token_id is None for route in routes)
    assert not session.of(JobSeatCredential)


async def test_a_retry_prices_new_seat_routes(
    monkeypatch: pytest.MonkeyPatch, pi_launch: Launch
) -> None:
    """A new attempt has fresh keys and reads the current rates."""
    source = await pi_launch.submit(_body())
    old = pi_launch.session.of(PluginRunGatewayRoute)
    pi_launch.services.model_gateway = None
    session = _retried(monkeypatch, pi_launch, source)
    pi_launch.catalogs.own_key_catalog.return_value = listing(
        SAVED[WORKER_KEY], {DEEPSEEK: ()}
    )
    replacement = await _retry(pi_launch, session, source)
    routes = session.of(PluginRunGatewayRoute)
    assert {r.role for r in routes} == {"seat/worker-1", "seat/worker-2"}
    assert {r.run_id for r in routes} == {replacement.job_id}
    assert {r.key_alias for r in routes}.isdisjoint(r.key_alias for r in old)
    assert all(r.input_cost_per_token is None for r in routes)


def _pi_worker(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    kind: CredentialKind,
    command: str,
    model: str,
    reasoning: str | None,
) -> Callable[..., None]:
    """Give the first Pi worker this seat on a key of this *kind*, whose list has two
    levels; the result lists the model with other ones."""
    key = saved(WORKER_KEY, "deepseek", kind)
    monkeypatch.setitem(SAVED, WORKER_KEY, key)
    launch.session.get = AsyncMock(return_value=key)
    team = TEAM.decode().replace("codex", "pi").replace('"sol"', f'"{DEEPSEEK}"')
    old = f'model = "{DEEPSEEK}"\ncommand = "pi -m {{model}}"'
    assert old in team
    wrote = f'model = "{model}"\ncommand = "{command}"'
    if reasoning is not None:
        wrote += f'\nreasoning = "{reasoning}"'
    files = {"task.toml": team.replace(old, wrote, 1).encode()}
    monkeypatch.setattr(
        team_submission, "read_bundle_files", AsyncMock(return_value=files)
    )

    def lists(*levels: str) -> None:
        """The key's list names these levels, and one model whose name ends in one."""
        catalog = listing(key, {DEEPSEEK: levels, f"{DEEPSEEK}-max": ()})
        monkeypatch.setattr(
            team_submission,
            "credential_models_catalog",
            AsyncMock(return_value=catalog),
        )
        launch.catalogs.own_key_catalog = AsyncMock(return_value=catalog)

    lists("high", "bogus")
    return lists


GATEWAY_KEY, PROXY_KEY = CredentialKind.API_KEY, CredentialKind.API_PROXY


@pytest.mark.parametrize(
    "kind, command, model, reasoning, member, seat, granted",
    [
        (GATEWAY_KEY, "pi {model}", "-high", None, ("-high", None), ("", None), None),
        (
            GATEWAY_KEY,
            "pi {model}",
            "-{reasoning}",
            "high",
            ("-{reasoning}", None),
            ("", None),
            None,
        ),
        (GATEWAY_KEY, "pi", "-high", None, ("-high", None), ("", None), None),
        (PROXY_KEY, "pi", "-high", None, ("-high", None), ("", None), None),
        (
            PROXY_KEY,
            "pi {model}",
            "-high",
            None,
            ("-high", "high"),
            ("", "high"),
            "high",
        ),
        (GATEWAY_KEY, PI, "-high", None, *[("", "high")] * 2, "high"),
        (GATEWAY_KEY, "pi {model}", "-max", "max", *[("-max", "max")] * 2, "max"),
        (GATEWAY_KEY, PI, "-bogus", None, ("-bogus", "bogus"), ("", "bogus"), None),
        (PROXY_KEY, PI, "-bogus", None, ("-bogus", "bogus"), ("", "bogus"), None),
        (
            PROXY_KEY,
            "pi {model}",
            "-bogus",
            "high",
            ("-bogus", "bogus"),
            ("", "bogus"),
            None,
        ),
    ],
    ids=[
        "gateway: only in the name",
        "gateway: filled into the name",
        "gateway: a command that takes neither",
        "proxy: a command that takes neither",
        "proxy: in the name its command passes",
        "gateway: moved to the place its command has",
        "gateway: a name the list holds whole",
        "gateway: one Harbor cannot take moves to that place",
        "proxy: one Harbor cannot take moves to that place",
        "proxy: one Harbor cannot take, and a written one with no place",
    ],
)
async def test_a_seat_and_its_grant_say_only_a_level_its_own_command_passes(
    monkeypatch: pytest.MonkeyPatch,
    pi_launch: Launch,
    kind: CredentialKind,
    command: str,
    model: str,
    reasoning: str | None,
    member: tuple[str, str | None],
    seat: tuple[str, str | None],
    granted: str | None,
) -> None:
    """A gateway key's command gets the served name, which holds no level. A retry gives
    the same row and grant, also when the list has no level left."""
    lists = _pi_worker(
        monkeypatch, pi_launch, kind, command, f"{DEEPSEEK}{model}", reasoning
    )
    want = (
        (f"{DEEPSEEK}{member[0]}", member[1]),
        (f"{DEEPSEEK}{seat[0]}", seat[1]),
        granted,
    )
    source = await pi_launch.submit(_body())
    assert _ran(pi_launch.session) == want
    pi_launch.services.model_gateway = None
    for levels in (("high", "bogus"), ()):
        lists(*levels)
        session = _retried(monkeypatch, pi_launch, source)
        await _retry(pi_launch, session, source)
        assert _ran(session) == want


async def test_a_gateway_seat_stored_with_a_level_it_never_got_still_retries(
    monkeypatch: pytest.MonkeyPatch, pi_launch: Launch
) -> None:
    """Rows from before this rule name the level in the row and in the grant."""
    _pi_worker(
        monkeypatch, pi_launch, GATEWAY_KEY, "pi {model}", f"{DEEPSEEK}-high", None
    )
    source = await pi_launch.submit(_body())
    [row] = [s for s in pi_launch.session.of(JobTeamSeat) if s.seat_name == "worker-1"]
    [grant] = [
        g for g in pi_launch.session.of(JobSeatCredential) if g.seat_name == "worker-1"
    ]
    row.reasoning, grant.binding = "high", {**grant.binding, "effort": "high"}
    pi_launch.services.model_gateway = None
    session = _retried(monkeypatch, pi_launch, source)
    await _retry(pi_launch, session, source)
    assert _ran(session)[1:] == ((DEEPSEEK, "high"), "high")


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[tuple[UUID, int]]:
    """Each admission lock taken, with how many rows its session had written by then."""
    locks: list[tuple[UUID, int]] = []

    async def lock(session: Any, *, credential_id: UUID, shared: bool = False) -> None:
        """Record one lock; a launch that took it alone would wait on another."""
        assert shared
        locks.append((credential_id, len(session.rows)))

    monkeypatch.setattr(team_submission, "lock_credential_admission_scope", lock)
    return locks


async def test_a_launch_and_its_retry_hold_a_seats_key_before_they_write(
    monkeypatch: pytest.MonkeyPatch, pi_launch: Launch, held: list[tuple[UUID, int]]
) -> None:
    """Two seats on one key take one lock, ahead of any row a revoke would wait on;
    the Claude sign-in has no route and takes none."""
    source = await pi_launch.submit(_body())
    assert held == [(WORKER_KEY, 0)]
    pi_launch.services.model_gateway = None
    session = _retried(monkeypatch, pi_launch, source)
    held.clear()
    await _retry(pi_launch, session, source)
    assert held == [(WORKER_KEY, 0)]


@pytest.mark.parametrize("attempt", ["launch", "retry"])
async def test_a_key_revoked_while_its_seat_waits_is_refused(
    monkeypatch: pytest.MonkeyPatch, pi_launch: Launch, attempt: str
) -> None:
    """A key found revoked once the lock is held leaves no job behind."""
    # Review finding (race two real sessions here) shown invalid: no test uses a
    # database (STA-107). The test above pins the lock before any write; this one
    # pins the read after it.
    source = await pi_launch.submit(_body()) if attempt == "retry" else None
    pi_launch.services.model_gateway = None
    session: Any = (
        _retried(monkeypatch, pi_launch, source) if source else pi_launch.session
    )

    async def revoked(key: Any, **_: Any) -> None:
        """Read the row as the revoke left it."""
        key.revoked_at = datetime.now(UTC)

    session.refresh = AsyncMock(side_effect=revoked)
    with pytest.raises(HTTPException, match="seat 'worker-.': .*unusable") as refusal:
        if source is None:
            await pi_launch.submit(_body())
        else:
            await _retry(pi_launch, session, source)
    assert refusal.value.status_code == 409
    assert session.rows == []


async def test_seat_keys_are_held_in_id_order(held: list[tuple[UUID, int]]) -> None:
    """The keys' locks are taken in one order; a proxy, a sign-in and a key with no
    binding freeze no route, so take no lock."""
    session: Any = Recorder()
    session.get = AsyncMock(side_effect=lambda _kind, key: SAVED[key])
    await team_submission.hold_seat_keys(
        session,
        [
            ("a", (SPARE_KEY, {"route": "byok"})),
            ("b", (WORKER_KEY, {"route": "byok"})),
            ("c", (LEAD_KEY, {"route": "proxy"})),
            ("d", (JUDGE_KEY, None)),
        ],
    )
    assert [key for key, _ in held] == [WORKER_KEY, SPARE_KEY]


async def test_a_byok_binding_requires_enabled_routing(pi_launch: Launch) -> None:
    """Even an authored Pi command needs its gateway."""
    pi_launch.services.settings.cheaperinference_byok_enabled = False
    with pytest.raises(HTTPException, match="seat 'worker-1'") as refusal:
        await pi_launch.submit(_body())
    assert refusal.value.status_code == 409
    assert pi_launch.session.of(PluginRunGatewayRoute) == []


async def test_native_and_subscription_seats_need_no_gateway(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A native Codex key and a Claude sign-in get no gateway rows."""
    monkeypatch.setitem(
        SAVED, WORKER_KEY, saved(WORKER_KEY, "openai", CredentialKind.API_KEY)
    )
    await launch.submit(_body())
    assert _bindings(launch.session)["worker-1"]["route"] == "native"
    assert launch.session.of(PluginRunGatewayRoute) == []


@pytest.mark.parametrize(
    "cli, provider, kind, model, expected",
    [
        (
            "agy",
            "google",
            CredentialKind.API_KEY,
            "gemini-2.5-pro",
            ("gemini", "gemini"),
        ),
        (
            "pi",
            "deepseek",
            CredentialKind.API_KEY,
            DEEPSEEK,
            ("byok", "chat_completions"),
        ),
        (
            "pi",
            "deepseek",
            CredentialKind.API_PROXY,
            DEEPSEEK,
            ("proxy", "chat_completions"),
        ),
        (
            "claude",
            "anthropic",
            CredentialKind.API_PROXY,
            "opus",
            ("proxy", "messages"),
        ),
    ],
)
async def test_a_key_kind_picks_its_own_route(
    monkeypatch: pytest.MonkeyPatch,
    cli: str,
    provider: str,
    kind: CredentialKind,
    model: str,
    expected: tuple[str, str],
) -> None:
    """An API key and a proxy read the credential's own list, and a proxy's protocol
    comes from its recorded family."""
    key = saved(SPARE_KEY, provider, kind)
    read: Any = AsyncMock(return_value=listing(key, {model: ()}))
    monkeypatch.setattr(team_submission, "credential_models_catalog", read)
    requested = f"gemini-api://{model}" if cli == "agy" else model
    seat: Any = SimpleNamespace(
        cli=cli, model=requested, reasoning=None, is_scripted=False
    )
    catalogs: Any = object()
    binding = await team_submission._seat_binding(
        AsyncMock(), catalogs, seat, key, versions={}
    )
    assert binding is not None
    assert (binding["route"], binding["protocol"]) == expected
    assert read.await_args.args[1:] == (catalogs, key)
    if expected[0] != "byok":
        grant = JobSeatCredential(
            job_id=UUID(int=91),
            seat_name="worker",
            credential_id=SPARE_KEY,
            binding=binding,
        )
        gateway = team_submission.SeatGateway(None, None, None)
        assert await gateway.freeze(AsyncMock(), grant) is None


@pytest.mark.parametrize(
    "env, key, message",
    [
        (JUDGE_ENV, saved(JUDGE_KEY, "anthropic"), "judge: codex has no team route"),
        ({**JUDGE_ENV, "REWARDKIT_MODEL": "gone"}, SAVED[JUDGE_KEY], "judge: .*exact"),
        (JUDGE_ENV, None, "needs both"),
        ({}, SAVED[JUDGE_KEY], "needs both"),
    ],
    ids=["provider", "model", "no key", "no selector"],
)
async def test_a_judge_its_own_key_cannot_run_is_refused(
    launch: Launch, env: dict[str, str], key: Any, message: str
) -> None:
    """The judge is checked on its own key, never on a seat's."""
    launch.admission.select.return_value = {CredentialRole.JUDGE: key} if key else {}
    with pytest.raises(HTTPException, match=message) as refused:
        await launch.submit(
            _body(env=env, judge_credential_id=str(JUDGE_KEY) if key else None)
        )
    assert refused.value.status_code == 409
    assert launch.session.rows == []


async def test_a_team_that_names_no_judge_keeps_the_tasks_own_grading(
    launch: Launch,
) -> None:
    """Neither a selector nor a judge key is no choice to check."""
    launch.admission.select.return_value = {}
    job = await launch.submit(_body(env={}, judge_credential_id=None))
    assert job.credentials == []


async def test_a_raw_judge_key_on_anothers_unreviewed_task_is_refused_for_an_admin(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """ADR-0066: the task's verifier could read the key, and no role lifts that."""
    launch.task.contributor_id = "bob"
    launch.task.state, launch.task.visibility = (
        ReviewState.DRAFT,
        TaskVisibility.PRIVATE,
    )
    monkeypatch.setattr(
        team_submission, "require_judge_key", jobs_service.require_judge_key
    )
    monkeypatch.setattr(
        sys.modules[__name__], "ALICE", Principal(user_id="alice", role=Role.ADMIN)
    )
    with pytest.raises(HTTPException) as refused:
        await launch.submit(_body())
    assert refused.value.detail == RAW_JUDGE_CREDENTIAL_REFUSAL
    assert launch.session.rows == []


async def test_a_replay_compares_what_each_seat_froze(launch: Launch) -> None:
    """A request that now resolves to another way of paying is not the running job,
    and is refused before anything is charged."""
    job = await launch.submit(_body())
    [row] = [r for r in launch.session.of(JobSeatCredential) if r.seat_name == "lead"]
    row.binding = {**row.binding, "route": "native", "kind": "api_key"}
    _replay(launch, job)
    launch.ceiling.reset_mock()
    with pytest.raises(HTTPException, match="incompatible intent: team lineup$"):
        await launch.submit(_body())
    launch.ceiling.assert_not_awaited()
    assert launch.session.rows == []


async def test_a_picked_release_counts_for_a_seat_that_kept_its_command(
    launch: Launch, relist: Callable[[str], None]
) -> None:
    """Such a seat stores no release of its own, so its binding holds the difference."""
    job = await launch.submit(_body())
    _replay(launch, job)
    relist("0.179.0")
    with pytest.raises(HTTPException, match="incompatible intent: team lineup$"):
        await launch.submit(_body(harness_versions={"codex": "0.179.0"}))
    assert await launch.submit(_body()) is job


async def test_a_retry_runs_the_exact_team_with_fresh_state(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A failed team job's retry is a new pending job with the same lineup, seats, seat
    keys and judge, and nothing of the failed one's state."""
    source = await launch.submit(_body(profile_credentials=KEYS))
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    new = await _retry(launch, session, source)
    assert session.of(JobSubmission) == [new]
    assert new.job_id != source.job_id
    assert (new.status, new.retry_of_job_id) == (RunStatus.PENDING, source.job_id)
    assert (new.external_ref, new.last_error, new.attempts) == (None,) * 3
    assert new.harbor_job_config == source.harbor_job_config
    env = {row.name: row.value for row in new.env}
    assert env == {row.name: row.value for row in source.env}
    assert env == JUDGE_ENV
    assert [(c.role, c.credential_id) for c in new.credentials] == [
        (CredentialRole.JUDGE, JUDGE_KEY)
    ]
    for kind, count in ((JobTeamLineup, 1), (JobTeamSeat, 3), (JobSeatCredential, 3)):
        before, after = launch.session.of(kind), session.of(kind)
        assert {row.job_id for row in after} == {new.job_id}
        assert len(after) == count
        assert [_columns(row, "job_id") for row in after] == [
            _columns(row, "job_id") for row in before
        ]
    assert all(row.binding for row in session.of(JobSeatCredential))


@pytest.mark.parametrize(
    "error, message",
    [
        (CredentialNotFound("gone"), "seat 'worker-1': the original credential is un"),
        (CredentialUnusable("agent credential is revoked"), "seat 'worker-1': agent"),
    ],
)
async def test_a_retry_names_the_seat_whose_key_is_gone(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, error: Exception, message: str
) -> None:
    """A deleted key is only revoked, so its seat is still named; the seat never runs
    without the key it launched on."""
    source = await launch.submit(_body(profile_credentials=KEYS))
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)

    async def reresolve(*_: Any, bindings: Any, **__: Any) -> None:
        """Fail for the worker's key only."""
        if any(key == WORKER_KEY for _, key in bindings):
            raise error

    monkeypatch.setattr(team_submission, "reresolve_for_retry", reresolve)
    with pytest.raises(HTTPException, match=message) as refused:
        await _retry(launch, session, source)
    assert refused.value.status_code == 409
    assert session.rows == []


@pytest.mark.parametrize(
    "stored, refusal",
    [
        ({"gateway": "litellm", "model": "m"}, "the owner's own"),
        ({"gateway": "litellm", "model": SELF_HOSTED}, "needs a saved credential"),
        ({}, "needs a saved credential"),
        (None, None),
    ],
    ids=["owner's keys", "self-hosted", "no gateway", "own key"],
)
async def test_a_retry_never_runs_a_seat_that_has_no_key_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    relist: Callable[[str], None],
    stored: dict[str, Any] | None,
    refusal: str | None,
) -> None:
    """A stored gateway seat with no key would spend the owner's again, and any other
    keyless seat would need a host login; only one on its own key runs again."""
    source = await launch.submit(_body(SEATS))
    if stored is not None:
        rows = launch.session.rows
        [lead] = [s for s in launch.session.of(JobTeamSeat) if s.seat_name == "lead"]
        for name, value in stored.items():
            setattr(lead, name, value)
        rows[:] = [
            row
            for row in rows
            if not (type(row) is JobSeatCredential and row.seat_name == "lead")
        ]
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    if refusal is None:
        assert (await _retry(launch, session, source)).retry_of_job_id == source.job_id
        return
    with pytest.raises(HTTPException, match=refusal) as answer:
        await _retry(launch, session, source)
    assert answer.value.status_code == 409
    assert session.rows == []


async def test_a_retry_refuses_a_seat_that_no_longer_resolves_as_it_froze(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    listed: Any,
    relist: Callable[[str], None],
) -> None:
    """The key still runs, but not the model the job froze on it: the retry stops
    instead of running another."""
    source = await launch.submit(_body())
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    del listed["openai"]["sol"]
    with pytest.raises(HTTPException, match="seat 'worker-1': ") as refused:
        await _retry(launch, session, source)
    assert refused.value.status_code == 409
    assert session.rows == []


@pytest.mark.parametrize(
    "lineup, seat, version",
    [(None, "worker-1", LISTED_RELEASE), (SEATS, "lead", "9.9.9")],
    ids=["its list's release", "the launch's release, which no list has"],
)
async def test_a_retry_keeps_its_release_after_a_newer_one_is_listed(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    relist: Callable[[str], None],
    lineup: dict[str, Any] | None,
    seat: str,
    version: str,
) -> None:
    """A new CLI release changes neither whether a seat may retry nor what it runs."""
    source = await launch.submit(_body(lineup) if lineup else _body())
    frozen = _bindings(launch.session)
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    relist("0.179.0")
    await _retry(launch, session, source)
    assert _bindings(session) == frozen
    assert frozen[seat]["version"] == version


async def test_a_catalog_seat_runs_the_newest_release_when_its_list_names_none(
    launch: Launch, relist: Callable[[str], None]
) -> None:
    """Claude's list serves every release, so the seat takes the launch's own."""
    lead = {
        "harness": "claude-code",
        "provider_model_id": "anthropic/opus",
        "credential_id": str(LEAD_KEY),
    }
    await launch.submit(_body({"seats": {"lead": lead, **WORKERS}}))
    [seat] = [s for s in launch.session.of(JobTeamSeat) if s.seat_name == "lead"]
    assert seat.harness_version == "2.2.0"
    assert _bindings(launch.session)["lead"]["version"] == "2.2.0"


async def test_a_retry_refuses_a_key_that_now_pays_another_way(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A login's seat never continues on an API key, even one that lists its model."""
    source = await launch.submit(_body())
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    monkeypatch.setitem(
        SAVED, WORKER_KEY, saved(WORKER_KEY, "openai", CredentialKind.API_KEY)
    )
    with pytest.raises(HTTPException, match="seat 'worker-1': .*this run froze"):
        await _retry(launch, session, source)
    assert session.rows == []


async def test_a_retry_checks_its_judge_again(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, listed: Any
) -> None:
    """A judge model its key no longer lists refuses the retry before it spends."""
    source = await launch.submit(_body())
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, source)
    del listed["openai"]["sol-judge"]
    with pytest.raises(HTTPException, match="judge: ") as refused:
        await _retry(launch, session, source)
    assert refused.value.status_code == 409
    assert session.rows == []


async def test_a_trial_regrade_carries_only_the_judges_key(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """Grading a team's kept output again reads no seat key, so a dead one cannot block
    it, and the new job holds only the judge's."""
    source = await launch.submit(_body())
    trial = SimpleNamespace(
        trial_id=UUID(int=40),
        job_id=source.job_id,
        task_id=TASK_ID,
        submitted_by="alice",
        harbor_payload={},
        trial_name="trial",
    )
    session: Any = Recorder()

    async def select(statement: Any) -> list[Any]:
        """The locked source job; any seat table read fails the test."""
        assert statement.column_descriptions[0]["entity"] is JobSubmission
        return [source]

    session.scalars = AsyncMock(side_effect=select)
    found: Any = AsyncMock(side_effect=[trial, source, source])
    session.get = found
    session.scalar = AsyncMock(side_effect=[trial, None])
    chosen: Any = AsyncMock(return_value={CredentialRole.JUDGE: SAVED[JUDGE_KEY]})
    root = SimpleNamespace(
        cyclic=False, trial=trial, source_failure=None, trial_count=1
    )
    choice = SimpleNamespace(task=launch.task, refusal=None)
    for name, value in {
        "may_grade": AsyncMock(return_value=True),
        "regrade_root_trial": AsyncMock(return_value=trial),
        "resolve_regrade_roots": AsyncMock(return_value={trial.trial_id: root}),
        "campaign_regrade_refusal": AsyncMock(return_value=None),
        "agent_outputs_recorded": lambda *_: True,
        "source_agent_refusal": lambda *_: None,
        "source_agent_requests": lambda *_: [],
        "regrade_task_choices": AsyncMock(return_value=[choice]),
        "latest_regrade_choice": AsyncMock(return_value=choice),
        "grading_evidence_refusal": lambda *_: None,
        "launch_lane_refusal": lambda *_: None,
        "regrade_lane_refusal": lambda *_: None,
        "replacement_images": AsyncMock(return_value=([], {})),
        "source_output_tree": lambda *_: ("sha256:" + "c" * 64, "agent"),
        "select_credentials_for_job": chosen,
        "raw_judge_credential_refusal": lambda *_, **__: None,
        "_lock_retry_scope_and_refuse_active": AsyncMock(),
        "grading_estimate_usd": lambda *_, **__: 1.0,
        "enforce_ceiling": AsyncMock(),
        "retry_organization": AsyncMock(return_value=None),
        "admit_launch": AsyncMock(return_value=ORGANIZATION),
        "source_agent_provenance": AsyncMock(return_value=None),
    }.items():
        monkeypatch.setattr(jobs_service, name, value)
    new = await jobs_service.retry_grading_job(
        session,
        trial.trial_id,
        meter=MagicMock(),
        principal=ALICE,
        storage=MagicMock(),
        may_spend_owner_keys=False,
    )
    assert chosen.await_args.kwargs["agents"] == ()
    assert "agent_credential_id" not in chosen.await_args.kwargs
    assert [(row.role, row.credential_id) for row in new.credentials] == [
        (CredentialRole.JUDGE, JUDGE_KEY)
    ]
    assert session.rows == [new]


def _single_agent(launch: Launch, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let `submit_task_job` run too: no gateway, and its spend checks pass."""
    launch.services.model_gateway = None
    launch.services.settings.meter = SimpleNamespace(
        cloud_unreachable_host=lambda _lane: None
    )
    launch.admission.digests = AsyncMock(return_value={})
    launch.admission.can_be_held = False
    for name, value in {
        "enforce_ceiling": AsyncMock(),
        "admit_launch": AsyncMock(return_value=ORGANIZATION),
        "require_judge_key": MagicMock(),
        # Neither agent takes an effort level; loading the roster to ask is slow.
        "_effort_option": lambda *_, **__: None,
    }.items():
        monkeypatch.setattr(jobs_service, name, value)


def _agent_body(agent: str, **changes: Any) -> JobSubmitRequest:
    """A launch of one agent on the task, lane and judge a team launch names."""
    team = _body().model_dump(mode="json", include={"task_id", "sandbox", "env"})
    return JobSubmitRequest.model_validate(
        {
            **team,
            "agents": [agent],
            "judge_credential_id": str(JUDGE_KEY),
            **changes,
        }
    )


async def test_a_launch_naming_the_team_harness_is_not_answered_with_a_team(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """A team job's config names only its harness, so a launch of that bare name with
    its estimate matches every field but the lineup it does not have."""
    _single_agent(launch, monkeypatch)
    team = await launch.submit(_body())
    _replay(launch, team)
    body = _agent_body("team-harness", estimated_usd=team.estimated_usd)
    with pytest.raises(HTTPException, match="incompatible intent: team lineup$") as no:
        await launch.submit(body)
    assert no.value.status_code == 409
    assert launch.session.rows == []


async def test_a_single_agent_launch_still_replays_its_own_job(
    monkeypatch: pytest.MonkeyPatch, launch: Launch
) -> None:
    """The lineup comparison leaves an ordinary replay as it was."""
    _single_agent(launch, monkeypatch)
    job = await launch.submit(_agent_body("oracle"))
    _replay(launch, job)
    assert await launch.submit(_agent_body("oracle")) is job
    assert launch.session.rows == []


def test_a_single_agent_launch_compares_no_lineup() -> None:
    """Two launches that name no team differ on nothing new."""
    job: Any = SimpleNamespace(
        harbor_job_config={},
        environment="docker",
        environment_kwargs=None,
        wait_reason=None,
        estimated_usd=1.0,
        max_attempts=3,
        litellm_key=None,
        gateway_route=None,
        model_route=None,
        credentials=[],
        env=[],
    )
    compared: dict[str, Any] = {
        "config": {},
        "environment": "docker",
        "estimated_usd": 1.0,
        "max_attempts": 3,
        "litellm_key": None,
        "bindings": {},
        "env_rows": [],
        "model_route": None,
    }
    assert jobs_service._incompatible_active_fields(job, **compared) == []
    assert jobs_service._incompatible_active_fields(
        job, **compared, team_lineup=("digest", {}, {})
    ) == ["team lineup"]


@pytest.mark.parametrize("in_place", [False, True])
async def test_a_team_job_takes_the_sandbox_an_ordinary_run_of_its_task_takes(
    launch: Launch, monkeypatch: pytest.MonkeyPatch, in_place: bool
) -> None:
    """A draft task with only a Dockerfile and no package stamp launches, and is graded
    on its agents' machine only when the task's own admission said so."""
    kwargs = {"project_id": "p", "region": "r", "images": {"base:1": "copy:1"}}
    if in_place:
        kwargs["graded_in_place"] = True
    monkeypatch.setattr(
        router, "resolve_sandbox", AsyncMock(return_value=("gcpbatch", kwargs))
    )
    launch.task.state = ReviewState.DRAFT
    job = await launch.submit(_body())
    assert job.environment_kwargs == kwargs
    config = job.harbor_job_config
    assert config["agents"] == [{"name": "team-harness"}]
    assert {"team_execution", "team_operator", "environment"}.isdisjoint(config)
    _replay(launch, job)
    launch.ceiling.reset_mock()
    assert await launch.submit(_body()) is job
    launch.ceiling.assert_not_awaited()


OWNER_MODEL = "openrouter/inclusionai/ling-3.0-flash"
SELF_HOSTED_MODEL = "self-hosted/unsloth/Qwen2.5-7B"


def _alias_facts(**fields: Any) -> endpoints.SelfHostedAliasFacts:
    """One loaded self-hosted model of the launcher's, as its endpoint reports it."""
    facts: dict[str, Any] = {
        "alias": SELF_HOSTED,
        "model_id": "unsloth/Qwen2.5-7B",
        "endpoint_id": UUID(int=70),
        "endpoint_label": "studio",
        "judge_certified": False,
        "quantization": "Q8_0",
        "requires_quantization": False,
        "parallel_slots": 2,
        "loaded": True,
        "lane_bearing": True,
        "sampling": {"temperature": 0.5},
        "context_length": 32768,
        "load_settings": {
            "cache_type_kv": "q8_0",
            "speculative_type": "ngram-simple",
            "llama_extra_args": ("--jinja", "--seed 7"),
        },
    }
    return endpoints.SelfHostedAliasFacts(**{**facts, **fields})


def _serves(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> None:
    """The launcher's endpoint lists the model with *fields* changed."""
    served = _alias_facts(**fields)
    facts: Any = AsyncMock(return_value={served.alias: served})
    monkeypatch.setattr(team_submission, "owned_alias_facts", facts)
    monkeypatch.setattr(endpoints, "owned_alias_facts", facts)


@pytest.fixture
def owner_launch(
    gateway_launch: Launch,
    relist: Callable[[str], None],
) -> Launch:
    """A gateway launch with the options check stubbed by relist."""
    return gateway_launch


@pytest.fixture
def gateway_launch(
    monkeypatch: pytest.MonkeyPatch,
    launch: Launch,
    registry_view: Any,  # noqa: F811
) -> Launch:
    """The owner launches, on a gateway whose harness runs are all proven, with the
    switch for saved keys on the gateway off."""
    owner = Principal(user_id="alice", role=Role.ADMIN)
    monkeypatch.setattr(sys.modules[__name__], "ALICE", owner)
    launch.registry = replace(
        registry_view,
        rows=tuple(
            replace(row, gateway_smoke_proven=True, self_hosted_smoke_proven=True)
            for row in registry_view.rows
        ),
    )
    launch.services.model_gateway = None
    launch.services.gateway_route_lifecycle = SimpleNamespace(
        gateway_id="gateway", secret_ref=lambda route_id: f"vault/{route_id}"
    )
    monkeypatch.setattr(jobs_service, "get_settings", lambda: launch.services.settings)
    return launch


def _owner_seats(model: str = OWNER_MODEL, harness: str = "codex") -> dict[str, Any]:
    """A lead on the platform's gateway, beside two workers on their own sign-in."""
    lead = {"harness": harness, "provider_model_id": model, "gateway": "litellm"}
    return {"seats": {"lead": lead, **WORKERS}}


async def test_an_owner_paid_seat_freezes_its_binding_and_route(
    owner_launch: Launch,
) -> None:
    """The seat names no key, and its route names the gateway entry that serves the
    model."""
    job = await owner_launch.submit(_body(_owner_seats()))
    [grant] = [
        row
        for row in owner_launch.session.of(JobSeatCredential)
        if row.seat_name == "lead"
    ]
    assert grant.credential_id is None
    assert grant.binding == {
        "provider": "openrouter",
        "kind": None,
        "route": "byok",
        "protocol": "responses",
        "harness": "codex",
        "version": "9.9.9",
        "model": OWNER_MODEL,
        "effort": None,
    }
    [route] = owner_launch.session.of(PluginRunGatewayRoute)
    assert (route.run_id, route.role) == (job.job_id, "seat/lead")
    assert (route.credential_id, route.credential_secret_ref) == (None, None)
    assert (route.model, route.upstream_model) == (OWNER_MODEL, OWNER_MODEL)
    assert route.deployment_alias == OWNER_MODEL
    assert route.provider.value == "openrouter"
    [seat] = [s for s in owner_launch.session.of(JobTeamSeat) if s.seat_name == "lead"]
    assert (seat.model, seat.gateway) == (OWNER_MODEL, "litellm")
    [lineup] = owner_launch.session.of(JobTeamLineup)
    members = {m["name"]: m["model"] for m in lineup.effective_team["members"]}
    assert members["lead"] == OWNER_MODEL


@pytest.fixture
def studio(
    monkeypatch: pytest.MonkeyPatch, gateway_launch: Launch, checked: Launch
) -> AsyncMock:
    """An owned Studio deployment with a real gateway and option check."""
    row = model_row(
        "unsloth/Qwen2.5-7B",
        gateway_alias=SELF_HOSTED,
        reasoning_efforts=["low", "high", "minimal"],
        loaded=True,
        parallel_slots=2,
    )
    facts = endpoints._alias_facts(SELF_HOSTED, row, endpoint_row(user_id="alice"))
    read = AsyncMock(return_value={SELF_HOSTED: facts})
    monkeypatch.setattr(team_submission, "owned_alias_facts", read)
    monkeypatch.setattr(jobs_service, "owned_alias_facts", read)
    monkeypatch.setattr(
        jobs_service, "admit_launch", AsyncMock(return_value=ORGANIZATION)
    )
    return read


async def _submit_picks(checked: Launch, seats: dict[str, Any], group: bool) -> None:
    """Submit the same seat map through the group or single-job path."""
    session = checked.session
    if group:
        context = team_submission.TeamLaunch(
            session,
            ALICE,
            checked.services,
            SimpleNamespace(  # type: ignore[arg-type]
                credential_model_catalogs=[],
                job_estimated_tokens_per_trial=1_000_000,
                job_blended_usd_per_million_tokens=2.0,
            ),
            checked.catalogs,
            checked.registry,
            checked.admission,
        )
        run = group_body(
            {"seats": seats}, env=JUDGE_ENV, judge_credential_id=str(JUDGE_KEY)
        ).run
        prepared = _prepared()
        await team_submission.submit_team_jobs(
            context,
            run,
            prepared,
            [team_submission.ChildSandbox("gcpbatch", {})],
            {prepared.tasks[0].ran.archive_digest: None},  # type: ignore[dict-item]
            None,
            AsyncMock(),
        )
    else:
        await checked.submit(_body({"seats": seats}))


@pytest.mark.parametrize("group", [False, True])
async def test_self_hosted_effort_stays_with_the_picked_worker(
    studio: AsyncMock, checked: Launch, group: bool
) -> None:
    """The selected alias supplies the worker's levels beside two saved logins."""
    pick = _owner_seats(SELF_HOSTED)["seats"]["lead"]
    pick["options"] = {"reasoning_effort": "high"}
    seats = {"lead": {"credential_id": str(LEAD_KEY)}, **WORKERS, "worker-1": pick}
    await _submit_picks(checked, seats, group)
    session = checked.session
    assert _ran(session) == (
        (SELF_HOSTED_MODEL, "high"),
        (SELF_HOSTED_MODEL, "high"),
        "high",
    )
    assert {s.seat_name: s.options for s in session.of(JobTeamSeat)} == {
        "lead": {},
        "worker-1": {"reasoning_effort": "high"},
        "worker-2": {},
    }
    [route] = session.of(PluginRunGatewayRoute)
    assert (route.deployment_alias, route.credential_id) == (SELF_HOSTED, None)
    assert _bindings(session)["worker-2"]["effort"] is None
    studio.assert_awaited_once_with(
        session, user_id="alice", aliases=[SELF_HOSTED], hold_sampling=True
    )


@pytest.mark.parametrize(
    "harness,shared", [("codex", False), ("claude-code", False), ("claude-code", True)]
)
async def test_endpoint_effort_and_sampling_follow_the_seat(
    studio: AsyncMock, checked: Launch, harness: str, shared: bool
) -> None:
    """Two deployments of the same model can offer different levels and windows."""
    first, second = "sh-aaaa1111-qwen2.5-7b", "sh-bbbb2222-qwen2.5-7b"
    for number, name, window, levels, sampling in (
        (
            70,
            first,
            8192,
            ["low", "high"],
            {"temperature": 0.2, "top_p": 0.83, "top_k": 0},
        ),
        (71, second, 32768, ["high"], {"temperature": 0.7, "top_p": 0.95, "top_k": 20}),
    ):
        server = endpoint_row(user_id="alice", endpoint_id=UUID(int=number))
        model = model_row(
            "unsloth/Qwen2.5-7B",
            gateway_alias=name,
            endpoint_id=server.endpoint_id,
            context_length=window,
            reasoning_efforts=levels,
            loaded=True,
            parallel_slots=2,
        )
        model.sampling = sampling
        studio.return_value[name] = endpoints._alias_facts(name, model, server)
    alias = first if shared else second
    lead = _owner_seats(first)["seats"]["lead"]
    lead["options"] = {"reasoning_effort": "low"}
    worker = _owner_seats(alias, harness)["seats"]["lead"]
    worker["options"] = {"reasoning_effort": "high"}
    lineup = {"seats": {**WORKERS, "lead": lead, "worker-1": worker}}
    await checked.submit(_body(lineup))
    bindings = _bindings(checked.session)
    a, b = bindings["lead"], bindings["worker-1"]
    assert a["model"] == b["model"] == SELF_HOSTED_MODEL
    assert (a["effort"], b["effort"], bindings["worker-2"]["route"]) == (
        "low",
        "high",
        "login",
    )
    assert (a["self_hosted"]["entry"], b["self_hosted"]["entry"]) == (first, alias)
    assert a["self_hosted"]["context_length"] == 8192
    assert b["self_hosted"]["context_length"] == (8192 if shared else 32768)
    assert a["self_hosted"]["sampling"] == {
        "temperature": 0.2,
        "top_p": 0.83,
        "top_k": 0,
    }
    assert b["self_hosted"]["sampling"] == {
        "temperature": 0.2 if shared else 0.7,
        "top_p": 0.83 if shared else 0.95,
        **({"top_k": 20} if harness == "codex" else {}),
    }
    if not shared:
        worker["options"] = {"reasoning_effort": "low"}
        with pytest.raises(HTTPException, match="worker-1.*not offered"):
            await checked.submit(_body(lineup))


@pytest.mark.parametrize("harness", ["codex", "grok-build"])
@pytest.mark.parametrize("exact", [False, True])
async def test_individual_self_hosted_effort(
    studio: AsyncMock, checked: Launch, exact: bool, harness: str
) -> None:
    """An individual agent and an exact group target use the same selected alias."""
    job = await jobs_service.submit_task_job(
        checked.session,
        checked.task,
        meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
        model_catalogs=(),
        agents=[] if exact else [harness],
        models=None if exact else [SELF_HOSTED],
        targets=[ModelTarget(harness, SELF_HOSTED)] if exact else None,
        platform_gateway=checked.services.gateway_route_lifecycle,
        harness_registry=checked.registry,
        submitted_by="alice",
        run_group_id=UUID(int=79) if exact else None,
        may_spend_owner_keys=False,
        agent_options={"reasoning_effort": "high"},
    )
    [agent] = job.harbor_job_config["agents"]
    assert agent["kwargs"]["reasoning_effort"] == "high"
    assert agent["model_name"] == f"openai/{SELF_HOSTED_MODEL}"
    assert job.gateway_route is not None
    assert job.gateway_route.deployment_alias == SELF_HOSTED
    studio.assert_awaited_once_with(
        checked.session, user_id="alice", aliases={SELF_HOSTED}, hold_sampling=True
    )


async def test_self_hosted_seat_keeps_an_omitted_effort(
    studio: AsyncMock, checked: Launch
) -> None:
    """A listed level does not require a selection or a second read."""
    await checked.submit(_body(_owner_seats(SELF_HOSTED)))
    assert _bindings(checked.session)["lead"]["effort"] is None
    assert all(not seat.options for seat in checked.session.of(JobTeamSeat))
    studio.assert_awaited_once_with(
        checked.session, user_id="alice", aliases=[SELF_HOSTED], hold_sampling=True
    )


@pytest.mark.parametrize(
    "options,reason",
    [
        ({"reasoning_effort": "minimal"}, "does not accept this value"),
        ({"reasoning_effort": "xhigh"}, "not offered"),
    ],
)
async def test_self_hosted_seat_needs_a_level_both_sides_take(
    studio: AsyncMock, checked: Launch, options: dict[str, str], reason: str
) -> None:
    """Codex lacks minimal and the server lacks xhigh."""
    lineup = _owner_seats(SELF_HOSTED)
    lineup["seats"]["lead"]["options"] = options
    with pytest.raises(HTTPException, match=f"lead.*{reason}"):
        await checked.submit(_body(lineup))
    assert not checked.session.of(JobSubmission)


async def test_a_self_hosted_seat_freezes_its_model_and_gateway_entry(
    monkeypatch: pytest.MonkeyPatch, owner_launch: Launch
) -> None:
    """The seat runs under the model's own name; its route names the entry serving it,
    and its binding holds what an ordinary run's route freezes for that model."""
    _serves(monkeypatch)
    await owner_launch.submit(_body(_owner_seats(SELF_HOSTED)))
    lead = _bindings(owner_launch.session)["lead"]
    assert lead == {
        "provider": "self_hosted",
        "kind": None,
        "route": "byok",
        "protocol": "responses",
        "harness": "codex",
        "version": "9.9.9",
        "model": SELF_HOSTED_MODEL,
        "effort": None,
        "self_hosted": {
            "entry": SELF_HOSTED,
            "quantization": "Q8_0",
            "context_length": 32768,
            "sampling": {"temperature": 0.5},
            # As JSON gives them back; the speed-only setting is left out.
            "load_settings": {
                "cache_type_kv": "q8_0",
                "llama_extra_args": ["--jinja", "--seed 7"],
            },
        },
    }
    [route] = owner_launch.session.of(PluginRunGatewayRoute)
    assert (route.model, route.upstream_model) == (SELF_HOSTED_MODEL,) * 2
    assert (route.deployment_alias, route.credential_id) == (SELF_HOSTED, None)
    assert route.provider.value == "self_hosted"
    [seat] = [s for s in owner_launch.session.of(JobTeamSeat) if s.seat_name == "lead"]
    assert (seat.model, seat.gateway) == (SELF_HOSTED_MODEL, "litellm")
    [lineup] = owner_launch.session.of(JobTeamLineup)
    members = {m["name"]: m["model"] for m in lineup.effective_team["members"]}
    assert members["lead"] == SELF_HOSTED_MODEL


@pytest.mark.parametrize(
    "served, refusal",
    [
        ({"requires_quantization": True}, "quantization is unknown"),
        ({"loaded": False}, "load the model on studio before launching"),
    ],
    ids=["unknown build", "not loaded"],
)
async def test_a_self_hosted_seat_is_refused_as_an_ordinary_run_is(
    monkeypatch: pytest.MonkeyPatch,
    owner_launch: Launch,
    served: dict[str, Any],
    refusal: str,
) -> None:
    """The endpoint's own reasons name the seat, before a row is written."""
    _serves(monkeypatch, **served)
    with pytest.raises(HTTPException, match=f"seat 'lead': .*{refusal}"):
        await owner_launch.submit(_body(_owner_seats(SELF_HOSTED)))
    assert owner_launch.session.rows == []


async def test_a_person_without_the_owners_keys_launches_and_retries_their_own_model(
    monkeypatch: pytest.MonkeyPatch, owner_launch: Launch
) -> None:
    """A self-hosted model spends nobody's key, so no owner is needed; the retry freezes
    a new route on the same entry, and the same launch answers with its job."""
    other = Principal(user_id="alice", role=Role.DEV)
    monkeypatch.setattr(sys.modules[__name__], "ALICE", other)
    _serves(monkeypatch)
    body = _body(_owner_seats(SELF_HOSTED))
    source = await owner_launch.submit(body)
    session = _retried(monkeypatch, owner_launch, source)
    new = await _retry(owner_launch, session, source)
    assert _bindings(session) == _bindings(owner_launch.session)
    [route] = session.of(PluginRunGatewayRoute)
    assert (route.run_id, route.deployment_alias) == (new.job_id, SELF_HOSTED)
    source.status = RunStatus.PENDING
    _replay(owner_launch, source)
    assert await owner_launch.submit(body) is source


async def test_a_self_hosted_model_named_like_an_effort_launches_and_retries_whole(
    monkeypatch: pytest.MonkeyPatch, owner_launch: Launch
) -> None:
    """A level that ends the model's own name stays in it and is no effort, on the
    roster, the seat row, the grant and the route, and on the retry's."""
    entry, model = "sh-0a1b2c3d-qwen-7b-high", "self-hosted/unsloth/qwen-7b-high"
    _serves(monkeypatch, alias=entry, model_id="unsloth/qwen-7b-high")
    pick = _owner_seats(entry)["seats"]["lead"]
    seats = {"lead": {"credential_id": str(LEAD_KEY)}, **WORKERS, "worker-1": pick}
    source = await owner_launch.submit(_body({"seats": seats}))
    session = _retried(monkeypatch, owner_launch, source)
    await _retry(owner_launch, session, source)
    for rows in (owner_launch.session, session):
        assert _ran(rows) == ((model, None), (model, None), None)
        assert _bindings(rows)["worker-1"]["model"] == model
        [route] = rows.of(PluginRunGatewayRoute)
        assert (route.model, route.deployment_alias) == (model, entry)


async def test_a_harness_picked_on_the_platform_keeps_the_effort_picked_with_it(
    monkeypatch: pytest.MonkeyPatch, owner_launch: Launch
) -> None:
    """The pick replaces the task's command, which has no place for an effort, so the
    roster, the seat row and the grant name the picked one, and the retry's do too."""
    pick = _owner_seats()["seats"]["lead"]
    pick["options"] = {"reasoning_effort": "high"}
    seats = {"lead": {"credential_id": str(LEAD_KEY)}, **WORKERS, "worker-1": pick}
    source = await owner_launch.submit(_body({"seats": seats}))
    session = _retried(monkeypatch, owner_launch, source)
    await _retry(owner_launch, session, source)
    for rows in (owner_launch.session, session):
        assert _ran(rows) == ((OWNER_MODEL, "high"), (OWNER_MODEL, "high"), "high")


@pytest.mark.parametrize(
    "now, refusal",
    [
        (None, "no longer served"),
        ({"quantization": "Q4_K_M"}, "quantization changed from Q8_0 to Q4_K_M"),
        ({"sampling": {"temperature": 0.9}}, "submit a new run"),
        ({"load_settings": {"cache_type_kv": "f16"}}, "submit a new run"),
    ],
    ids=["gone", "quantization", "sampling", "load settings"],
)
async def test_a_retry_refuses_a_self_hosted_model_that_changed(
    monkeypatch: pytest.MonkeyPatch,
    owner_launch: Launch,
    now: dict[str, Any] | None,
    refusal: str,
) -> None:
    """The endpoint is asked again under the entry the job froze, as on an ordinary
    retry, and a model that is not what the run froze refuses it."""
    _serves(monkeypatch)
    source = await owner_launch.submit(_body(_owner_seats(SELF_HOSTED)))
    session = _retried(monkeypatch, owner_launch, source)
    _serves(monkeypatch, **(now or {}))
    if now is None:
        gone = AsyncMock(return_value={})
        monkeypatch.setattr(endpoints, "owned_alias_facts", gone)
    with pytest.raises(HTTPException, match=f"seat 'lead': .*{refusal}") as refused:
        await _retry(owner_launch, session, source)
    assert refused.value.status_code == 409
    assert session.rows == []


async def test_a_launch_and_its_retry_share_each_seats_endpoint_lock(
    monkeypatch: pytest.MonkeyPatch, owner_launch: Launch
) -> None:
    """Seats on endpoints B then A take both locks shared, so a team that takes them
    as A then B never waits for this one: exclusive, the two deadlock."""
    second = "sh-1b2c3d4e-llama-3.2-3b"
    boxes = {SELF_HOSTED: UUID(int=70), second: UUID(int=71)}
    locks: list[tuple[str, str]] = []
    read_facts = endpoints.owned_alias_facts

    async def lock(statement: Any, params: Any = None) -> Any:
        """Record a lock by its function; the facts read finds no row."""
        if params is not None:
            locks.append((statement.text.partition("(")[0], params["key"]))
        return SimpleNamespace(all=lambda: [])

    async def facts(_session: Any, *, aliases: Any, **asked: Any) -> dict[str, Any]:
        """Take the locks the real read takes, then list each model asked for."""
        aliases = list(aliases)
        reader: Any = SimpleNamespace(
            scalars=AsyncMock(return_value=[boxes[alias] for alias in aliases]),
            execute=lock,
        )
        await read_facts(reader, aliases=aliases, **asked)
        return {
            alias: _alias_facts(alias=alias, endpoint_id=boxes[alias])
            for alias in aliases
        }

    monkeypatch.setattr(team_submission, "owned_alias_facts", facts)
    monkeypatch.setattr(endpoints, "owned_alias_facts", facts)
    seat = {"harness": "codex", "gateway": "litellm"}
    seats = {
        "lead": {**seat, "provider_model_id": second},
        "worker-1": {**seat, "provider_model_id": SELF_HOSTED},
        "worker-2": {"credential_id": str(WORKER_KEY)},
    }
    in_seat_order = [
        ("SELECT pg_advisory_xact_lock_shared", f"endpoint-sampling:{boxes[alias]}")
        for alias in (second, SELF_HOSTED)
    ]
    source = await owner_launch.submit(_body({"seats": seats}))
    assert locks == in_seat_order
    session = _retried(monkeypatch, owner_launch, source)
    locks.clear()
    await _retry(owner_launch, session, source)
    assert locks == in_seat_order


async def test_a_speed_only_setting_does_not_stop_a_retry(
    monkeypatch: pytest.MonkeyPatch, owner_launch: Launch
) -> None:
    """Lanes and speed-only load settings change no answer, so the seat still runs."""
    _serves(monkeypatch)
    source = await owner_launch.submit(_body(_owner_seats(SELF_HOSTED)))
    session = _retried(monkeypatch, owner_launch, source)
    held = {**_alias_facts().load_settings, "speculative_type": "off"}
    _serves(monkeypatch, load_settings=held, parallel_slots=1)
    assert (await _retry(owner_launch, session, source)).retry_of_job_id == (
        source.job_id
    )


async def test_only_the_owner_launches_a_seat_on_their_keys(
    monkeypatch: pytest.MonkeyPatch, owner_launch: Launch
) -> None:
    """A dev, who operates as an admin, is refused the owner's keys."""
    other = Principal(user_id="alice", role=Role.DEV)
    monkeypatch.setattr(sys.modules[__name__], "ALICE", other)
    with pytest.raises(HTTPException, match="seat 'lead': .*the owner's own"):
        await owner_launch.submit(_body(_owner_seats()))
    assert owner_launch.session.rows == []


async def test_an_owner_paid_seat_replays_and_retries_as_launched(
    monkeypatch: pytest.MonkeyPatch, owner_launch: Launch
) -> None:
    """The same launch answers with its job, and a retry freezes a new route on the
    same entry with every seat unchanged."""
    body = _body(_owner_seats())
    source = await owner_launch.submit(body)
    [old] = owner_launch.session.of(PluginRunGatewayRoute)
    session = _retried(monkeypatch, owner_launch, source)
    new = await _retry(owner_launch, session, source)
    for kind in (JobTeamSeat, JobSeatCredential):
        assert [_columns(row, "job_id") for row in session.of(kind)] == [
            _columns(row, "job_id") for row in owner_launch.session.of(kind)
        ]
    [route] = session.of(PluginRunGatewayRoute)
    assert route.run_id == new.job_id
    assert route.key_alias != old.key_alias
    assert route.cli_model == old.cli_model == OWNER_MODEL
    assert (route.credential_id, route.deployment_alias) == (None, OWNER_MODEL)
    source.status = RunStatus.PENDING
    _replay(owner_launch, source)
    assert await owner_launch.submit(body) is source


async def test_a_retry_on_the_owners_keys_needs_the_owner(
    monkeypatch: pytest.MonkeyPatch, owner_launch: Launch
) -> None:
    """Whoever presses Retry spends, so another person's retry is refused."""
    source = await owner_launch.submit(_body(_owner_seats()))
    session = _retried(monkeypatch, owner_launch, source)
    other = Principal(user_id="alice", role=Role.DEV)
    monkeypatch.setattr(sys.modules[__name__], "ALICE", other)
    with pytest.raises(HTTPException, match="the owner's own") as refused:
        await _retry(owner_launch, session, source)
    assert refused.value.status_code == 409
    assert session.rows == []


async def test_a_model_typed_like_a_self_hosted_one_still_needs_the_owner(
    monkeypatch: pytest.MonkeyPatch, owner_launch: Launch
) -> None:
    """OpenRouter serves a typed `self-hosted/x`, so the seat stores the model its keys
    are spent on, and another person's retry is refused."""
    source = await owner_launch.submit(_body(_owner_seats("self-hosted/x")))
    [seat] = [s for s in owner_launch.session.of(JobTeamSeat) if s.seat_name == "lead"]
    assert seat.model == "openrouter/self-hosted/x"
    session = _retried(monkeypatch, owner_launch, source)
    other = Principal(user_id="alice", role=Role.DEV)
    monkeypatch.setattr(sys.modules[__name__], "ALICE", other)
    with pytest.raises(HTTPException, match="the owner's own"):
        await _retry(owner_launch, session, source)
    assert session.rows == []


@pytest.mark.parametrize("gone", ["revoked", "row deleted", "key cleared"])
async def test_a_seat_whose_key_was_deleted_never_moves_to_the_owners_keys(
    monkeypatch: pytest.MonkeyPatch, pi_launch: Launch, gone: str
) -> None:
    """Even the owner's retry is refused when a gateway seat's saved key is gone, by
    whichever trace the deletion left."""
    owner = Principal(user_id="alice", role=Role.ADMIN)
    monkeypatch.setattr(sys.modules[__name__], "ALICE", owner)
    source = await pi_launch.submit(_body())
    pi_launch.services.model_gateway = None
    session = _retried(monkeypatch, pi_launch, source)
    rows = pi_launch.session.rows
    [grant] = [
        r for r in pi_launch.session.of(JobSeatCredential) if r.seat_name == "worker-1"
    ]
    [seat] = [r for r in pi_launch.session.of(JobTeamSeat) if r.seat_name == "worker-1"]
    seat.gateway = "litellm"
    if gone == "revoked":

        async def reresolve(*_: Any, bindings: Any, **__: Any) -> None:
            """Refuse the worker's key, as its revoked row does."""
            if any(key == WORKER_KEY for _, key in bindings):
                raise CredentialUnusable("agent credential is revoked")

        monkeypatch.setattr(team_submission, "reresolve_for_retry", reresolve)
    elif gone == "row deleted":
        rows.remove(grant)
    else:
        grant.credential_id = None
    with pytest.raises(HTTPException, match="seat 'worker-1'") as refused:
        await _retry(pi_launch, session, source)
    assert refused.value.status_code == 409
    assert session.rows == []


@pytest.mark.parametrize("command", ["", 'command = "codex -m literal"'])
async def test_named_override_retries_as_a_native_seat(
    monkeypatch: pytest.MonkeyPatch, launch: Launch, listed: Any, command: str
) -> None:
    """A native seat keeps its unpicked runtime and its grant through retry."""
    team = TEAM.replace(b'command = "codex -m {model}"', command.encode())
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(return_value={"task.toml": team}),
    )
    listed["openai"]["sol"] = ("low", "high")
    seats = {name: {"credential_id": key} for name, key in KEYS.items()}
    request = _body(
        {
            "seats": {
                **seats,
                "worker-1": {**seats["worker-1"], "override": {"reasoning": "high"}},
                "worker-2": {
                    "credential_id": str(SPARE_KEY),
                    "override": {"reasoning": "high"},
                },
            }
        }
    )
    job = await launch.submit(request)
    launch.services.model_gateway = None
    session = _retried(monkeypatch, launch, job)
    await _retry(launch, session, job)
    for rows in (launch.session, session):
        assert _ran(rows) == (("sol", "high"), ("sol", "high"), "high")
        assert [
            (r.seat_name, r.is_override)
            for r in rows.of(JobTeamSeat)
            if r.cli == "codex"
        ] == [
            ("worker-1", False),
            ("worker-2", False),
        ]
        assert {g.seat_name: g.credential_id for g in rows.of(JobSeatCredential)} == {
            "lead": LEAD_KEY,
            "worker-1": WORKER_KEY,
            "worker-2": SPARE_KEY,
        }


@pytest.mark.parametrize(
    "kind,command,fields",
    [
        (PROXY_KEY, "pi -m literal", {"model": f"{DEEPSEEK}-max"}),
        (PROXY_KEY, "pi -m {model}", {"reasoning": "high"}),
        (PROXY_KEY, PI, {"reasoning": "low"}),
        (PROXY_KEY, PI, {"reasoning": "bogus"}),
        (GATEWAY_KEY, "pi -m {model}", {"reasoning": "high"}),
    ],
)
async def test_named_override_must_reach_the_command_and_match_the_listing(
    monkeypatch: pytest.MonkeyPatch,
    pi_launch: Launch,
    kind: CredentialKind,
    command: str,
    fields: dict[str, str],
) -> None:
    """An explicit effort must work on this route even if the task names it."""
    model = DEEPSEEK + ("-{reasoning}" if kind == GATEWAY_KEY else "")
    _pi_worker(monkeypatch, pi_launch, kind, command, model, "low")
    seats = {name: {"credential_id": key} for name, key in KEYS.items()}
    pick = {**seats["worker-1"], "override": fields}
    with pytest.raises(HTTPException, match="worker-1") as refused:
        await pi_launch.submit(_body({"seats": {**seats, "worker-1": pick}}))
    assert refused.value.status_code == 409
    assert not pi_launch.session.of(JobTeamLineup)


@pytest.mark.parametrize("group", [False, True])
async def test_named_override_beside_an_owner_gateway(
    studio: AsyncMock, checked: Launch, group: bool
) -> None:
    """One model changes on its own login while the lead uses the owner's gateway."""
    seats = _owner_seats(SELF_HOSTED)["seats"]
    seats["worker-1"] = {**WORKERS["worker-1"], "override": {"model": "luna"}}
    await _submit_picks(checked, seats, group)
    assert _ran(checked.session) == (("luna", None), ("luna", None), None)
    [route] = checked.session.of(PluginRunGatewayRoute)
    assert (route.deployment_alias, route.credential_id) == (SELF_HOSTED, None)
    assert _bindings(checked.session)["worker-2"]["model"] == "sol"
    studio.assert_awaited_once_with(
        checked.session, user_id="alice", aliases=[SELF_HOSTED], hold_sampling=True
    )


@pytest.mark.parametrize(
    "command, suffix", [(PI, ""), ("pi -m {model}", "-{reasoning}")]
)
async def test_named_override_passes_the_level_on_a_proxy(
    monkeypatch: pytest.MonkeyPatch, pi_launch: Launch, command: str, suffix: str
) -> None:
    """Pi takes a selected level directly or in the model name."""
    model = DEEPSEEK + suffix
    _pi_worker(monkeypatch, pi_launch, PROXY_KEY, command, model, "low")
    seats = {name: {"credential_id": key} for name, key in KEYS.items()}
    pick = {**seats["worker-1"], "override": {"reasoning": "high"}}
    await pi_launch.submit(_body({"seats": {**seats, "worker-1": pick}}))
    assert _ran(pi_launch.session) == ((model, "high"), (DEEPSEEK, "high"), "high")
