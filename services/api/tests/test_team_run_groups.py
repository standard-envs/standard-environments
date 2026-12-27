"""A team run group freezes one lineup per target and runs one job per slot."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from selected_reads_support import Reads, bound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import make_transient_to_detached, raiseload
from test_run_group_skill_overlay_visibility import _patch_calc_helpers, _Result

from ge_api.db.session import SETTLED_KEY
from ge_api.db.tables import (
    EnvironmentImage,
    JobCredential,
    JobEnv,
    JobSeatCredential,
    JobSubmission,
    JobTeamLineup,
    JobTeamSeat,
    PluginRunGatewayRoute,
    Task,
    UserCredential,
)
from ge_api.db.tables.run_groups import (
    RunGroup,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupTarget,
    RunGroupTeamTargetSeat,
)
from ge_api.routers import run_groups as router
from ge_api.schemas import (
    RunGroupComparisonSubmitRequest,
    RunGroupLaunchRequest,
    RunGroupSubmitRequest,
)
from ge_api.services import jobs as jobs_service
from ge_api.services import run_group_retries as retries
from ge_api.services import run_groups, start_env, team_submission
from ge_api.services.credentials import CredentialNotFound, CredentialUnusable
from ge_api.services.owner_key_spend import group_spends_owner_keys
from ge_api.services.run_group_lanes import EXECUTION_LANES, team_lane_refusal
from ge_api.services.run_groups import (
    PreparedRunGroup,
    RunGroupRefused,
    SelectedTask,
    execution_snapshot,
    finalize_run_group,
    request_intent_digest,
)
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings
from ge_core.gcp_batch.start_sh import literal_start_sh_args
from ge_core.models.catalog import ImageDigestSource
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.ports.identity import Principal, Role
from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog
from ge_core.ports.runner import RunStatus
from ge_worker.run_group_concurrency import run_group_concurrency_for_tick

ALICE = Principal(user_id="alice", role=Role.CONTRIBUTOR)
TASK_ID = UUID(int=4)
#: Two leads and three workers, with the two workers linked to one choice.
TEAM = b"""
[metadata.team]
name = "pair"

[[metadata.team.members]]
name = "lead"
cli = "claude"
model = "opus"
command = "claude --model {model}"

[[metadata.team.members]]
name = "worker-1"
cli = "codex"
model = "sol"
command = "codex -m {model}"

[[metadata.team.members]]
name = "worker-2"
cli = "codex"
model = "sol"
command = "codex -m {model}"
"""


def roster(clis: Sequence[str], leads: Sequence[int] = (0,), plugin: str = "") -> bytes:
    """A task.toml whose team has one agent per CLI and names no effort; those at
    *leads* end the run, and each agent loads *plugin*."""
    models = {"claude": "opus", "codex": "sol"}
    lines = [f"ends_when = {json.dumps([f'bee-{n}' for n in leads])}"]
    if plugin:
        source = f"team/plugins/{plugin}"
        lines += ["[[metadata.team.plugins]]", f'name = "{plugin}"']
        lines += [f'source = "{source}"']
    for n, cli in enumerate(clis):
        lines += ["[[metadata.team.members]]", f'name = "bee-{n}"', f'cli = "{cli}"']
        lines += [f'model = "{models[cli]}"', f'command = "{cli} --model {{model}}"']
        lines += [f'plugins = ["{plugin}"]'] if plugin else []
    return "\n".join(['[metadata.team]\nname = "hive"', *lines]).encode()


#: Teams of other sizes, CLIs, leads and plugins than `TEAM`'s.
ROSTERS = {
    "1 agent": (["claude"], (0,), ""),
    "2 agents, both lead": (["codex"] * 2, (0, 1), ""),
    "11 agents, a plugin, another lead": (["claude", *["codex"] * 10], (7,), "hive"),
    "40 agents, mixed, 3 leads": (["claude", "codex"] * 20, (3, 21, 39), "hive"),
}


GRID: dict[str, Any] = {
    "profiles": {
        "sonnet": {"source": "lead", "model": "sonnet"},
        "luna": {"source": "worker-1", "model": "luna"},
        "terra": {"source": "worker-1", "model": "terra"},
    },
    "axes": [
        {"seats": ["lead"], "choices": ["lead", "sonnet"]},
        {
            "seats": ["worker-1", "worker-2"],
            "choices": ["worker-1", "luna", "terra"],
        },
    ],
}


class Recorder:
    """A session that keeps every added row and reads nothing back."""

    def __init__(self) -> None:
        """Start with no rows and no stored credentials or images."""
        self.rows: list[Any] = []
        self.flush = AsyncMock()
        self.refresh = AsyncMock()
        self.scalars = AsyncMock(return_value=[])
        empty = MagicMock()
        empty.tuples.return_value.all.return_value = []
        self.execute = AsyncMock(return_value=empty)

    def add(self, row: Any) -> None:
        """Keep one row."""
        self.rows.append(row)

    def add_all(self, rows: Any) -> None:
        """Keep several rows."""
        self.rows.extend(rows)

    def of(self, kind: type) -> list[Any]:
        """The added rows of one table."""
        return [row for row in self.rows if type(row) is kind]


def _body(lineup: dict[str, Any], **run: Any) -> RunGroupSubmitRequest:
    """A team launch of one task."""
    return RunGroupSubmitRequest.model_validate(
        {
            "dataset_id": str(UUID(int=9)),
            "selection": {"mode": "all"},
            "idempotency_key": "key",
            "run": {
                "team_lineup": lineup,
                "sandbox": {"provider": "gcpbatch"},
                **run,
            },
        }
    )


def _prepared() -> PreparedRunGroup:
    """One selected task whose stored bundle is `TEAM`."""
    digest = "sha256:" + "a" * 64
    task = SimpleNamespace(
        task_id=TASK_ID, digest=digest, archive_digest=digest, org="o", name="n"
    )
    selected: Any = SimpleNamespace(
        ordinal=0,
        task=task,
        ran=task,
        draft=None,
        review_snapshot=None,
        machine_result_role=None,
    )
    return PreparedRunGroup(uuid4(), (selected,), digest, digest, False, 1)


LEAD_KEY, WORKER_KEY, JUDGE_KEY = UUID(int=21), UUID(int=22), UUID(int=23)
SPARE_KEY = UUID(int=24)
#: A key for every runtime of `GRID`: only the luna profile names the worker's.
KEYS = {
    "lead": str(LEAD_KEY),
    "sonnet": str(LEAD_KEY),
    "luna": str(WORKER_KEY),
    "worker-1": str(SPARE_KEY),
    "terra": str(SPARE_KEY),
}
JUDGE_ENV = {
    "REWARDKIT_JUDGE": "codex",
    "REWARDKIT_MODEL": "sol-judge",
    "CODEX_MODEL_EFFORT": "medium",
}
LOGIN = CredentialKind.OAUTH_SUBSCRIPTION


def saved(
    credential_id: UUID, provider: str, kind: CredentialKind = LOGIN, **fields: Any
) -> UserCredential:
    """One of Alice's saved credentials, live unless *fields* say otherwise."""
    return UserCredential(
        **{
            "credential_id": credential_id,
            "user_id": "alice",
            "provider": CredentialProvider(provider),
            "kind": kind,
            "label": provider,
            "secret_ref": f"vault/{credential_id}",
            **fields,
        }
    )


SAVED = {
    LEAD_KEY: saved(LEAD_KEY, "anthropic"),
    WORKER_KEY: saved(WORKER_KEY, "openai"),
    SPARE_KEY: saved(SPARE_KEY, "openai"),
    JUDGE_KEY: saved(JUDGE_KEY, "openai"),
}
#: The models each provider's sign-ins list, with the levels each takes.
LISTED: dict[str, dict[str, tuple[str, ...]]] = {
    "anthropic": {"opus": (), "sonnet": ()},
    "openai": {"sol": (), "luna": (), "terra": (), "sol-judge": ("medium", "high")},
}


def listing(
    credential: UserCredential,
    models: dict[str, tuple[str, ...]],
    release: str | None = None,
) -> ModelCatalog:
    """The fresh list *credential*'s group stored, as `user_listed_catalog` reads it."""
    provider = credential.provider.value
    return ModelCatalog(
        provider=credential.provider,
        credential_id=credential.credential_id,
        endpoint="stored",
        freshness=CatalogFreshness.FRESH,
        models=tuple(
            CatalogModel(
                name,
                f"{provider}/{name}",
                name,
                provider=None if release else provider,
                efforts=efforts,
            )
            for name, efforts in models.items()
        ),
        observed_at=datetime.now(UTC),
        fresh_until=None,
        stale_until=None,
        listed_release=release,
    )


#: The codex release the stored list was read at, when a launch picks none.
LISTED_RELEASE = "0.178.0"
#: Every codex release with a stored list; a pick of another reads the newest one.
LISTED_RELEASES = (LISTED_RELEASE, "0.179.0")


def stored_lists(
    monkeypatch: pytest.MonkeyPatch, newest: str = LISTED_RELEASE
) -> dict[str, dict[str, tuple[str, ...]]]:
    """Each provider's stored list, which a test may change between two launches."""
    models = {provider: dict(rows) for provider, rows in LISTED.items()}

    async def read(
        _session: Any, _row: Any, credential: UserCredential, *, version: str | None
    ) -> ModelCatalog:
        """Only codex lists per release here, as in production."""
        provider = credential.provider.value
        release = version if version in LISTED_RELEASES else newest
        release = release if provider == "openai" else None
        return listing(credential, models[provider], release)

    monkeypatch.setattr(team_submission, "user_listed_catalog", read)
    return models


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, tuple[str, ...]]]:
    """The stored lists every admission here reads."""
    return stored_lists(monkeypatch)


async def _launch(
    session: Recorder,
    body: RunGroupSubmitRequest,
    context: team_submission.TeamLaunch | None = None,
    raw: bytes | None = None,
) -> tuple[RunGroup, list[JobSubmission]]:
    """Plan *raw*'s team, else `TEAM`, admit it when given a *context*, write its jobs
    and freeze the group, as a launch does."""
    prepared = _prepared()
    targets, teams = team_submission.plan_lineups(raw or TEAM, body.run, {})
    if context is not None:
        targets = await context.admit(body.run, targets)
    db = cast(AsyncSession, session)
    jobs = await team_submission.add_team_jobs(
        db,
        prepared,
        team_submission.TeamPlan(targets, {TASK_ID: teams}),
        gateway=context.seat_gateway
        if context
        else team_submission.SeatGateway(None, None, None),
        n_attempts=body.run.n_attempts,
        build=lambda selected, target: JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            submitted_by="alice",
            task_id=selected.task.task_id,
            status=RunStatus.PENDING,
            environment="gcpbatch",
            harbor_job_config=team_submission.team_job_config(selected.ran),
            estimated_usd=0.5,
            max_attempts=3,
            env=[JobEnv(name=name, value=value) for name, value in JUDGE_ENV.items()],
            credentials=[
                JobCredential(role=CredentialRole.JUDGE, credential_id=JUDGE_KEY)
            ],
        ),
    )
    session.execute.return_value.tuples.return_value.all.return_value = [
        (key, SimpleNamespace(value="anthropic"))
        for key in (LEAD_KEY, WORKER_KEY, SPARE_KEY, JUDGE_KEY)
    ]
    group = await finalize_run_group(
        db, ALICE, body, prepared, jobs, team_targets=targets
    )
    return group, jobs


@pytest.fixture
async def grid(
    monkeypatch: pytest.MonkeyPatch, listed: Any
) -> tuple[Recorder, RunGroup, list[JobSubmission]]:
    """The 2 by 3 linked grid at three rounds, capped at three running trials."""
    session = Recorder()
    body = _body(GRID, n_attempts=3, max_concurrency=3, profile_credentials=KEYS)
    group, jobs = await _launch(session, body, _keyed(monkeypatch))
    return session, group, jobs


@pytest.mark.parametrize("clis, leads, plugin", ROSTERS.values(), ids=ROSTERS)
async def test_a_run_group_takes_a_team_of_any_size(
    monkeypatch: pytest.MonkeyPatch,
    listed: Any,
    clis: list[str],
    leads: tuple[int, ...],
    plugin: str,
) -> None:
    """Every agent gets its seat and its own runtime, with no effort named."""
    session = Recorder()
    keys = {"claude": str(LEAD_KEY), "codex": str(WORKER_KEY)}
    named = {f"bee-{n}": keys[cli] for n, cli in enumerate(clis)}
    body = _body({"authored": True}, n_attempts=2, profile_credentials=named)
    raw = roster(clis, leads, plugin)
    _group, jobs = await _launch(session, body, _keyed(monkeypatch), raw)
    assert len(jobs) == 2
    for job in jobs:
        seats = [s for s in session.of(JobTeamSeat) if s.job_id == job.job_id]
        assert {(s.seat_name, s.cli, s.reasoning) for s in seats} == {
            (f"bee-{n}", cli, None) for n, cli in enumerate(clis)
        }


def _plan(lineup: dict[str, Any], raw: bytes = TEAM, **run: Any) -> tuple[Any, ...]:
    """The targets one lineup selection gives `TEAM`."""
    return team_submission.plan_lineups(raw, _body(lineup, **run).run, {})[0]


def _models(target: team_submission.TeamTarget) -> tuple[str | None, ...]:
    """Each seat's model, in roster order."""
    return tuple(seat.model for seat in target.seats)


async def test_a_linked_grid_makes_one_job_per_slot(grid: Any) -> None:
    """Two leads by three linked workers by three rounds freeze 6 targets and 18
    slots, each on its own job, and each job carries its slot's lineup."""
    session, group, jobs = grid
    assert (group.target_count, group.n_attempts, group.max_concurrency) == (6, 3, 3)
    assert group.planned_trial_count == len(jobs) == 18
    frozen = {row.ordinal: row.lineup_digest for row in session.of(RunGroupTarget)}
    assert sorted(frozen) == list(range(6))
    assert len(set(frozen.values())) == 6
    slots = {row.slot_id: row for row in session.of(RunGroupAttemptSlot)}
    assert Counter(slot.target_ordinal for slot in slots.values()) == dict.fromkeys(
        range(6), 3
    )
    links = session.of(RunGroupAttemptInitialJob)
    assert len(links) == len({link.job_id for link in links}) == 18
    lineups = {row.job_id: row.lineup_digest for row in session.of(JobTeamLineup)}
    for link in links:
        assert lineups[link.job_id] == frozen[slots[link.slot_id].target_ordinal]


@pytest.mark.parametrize(
    "lineup, expected",
    [
        ({"authored": True}, [("opus", "sol", "sol")]),
        ({"uniform": ["luna"]}, [("luna", "luna", "luna")]),
        ({"mixed": [{"worker-2": "luna"}]}, [("opus", "sol", "luna")]),
        (
            {
                "axes": [
                    {"seats": ["worker-1", "worker-2"], "choices": ["same", "luna"]}
                ]
            },
            [("opus", "sol", "sol"), ("opus", "luna", "luna")],
        ),
        (
            # The authored team, a copy of it and the grid's first row are one lineup.
            {
                "authored": True,
                "mixed": [{"worker-1": "same"}, {"worker-1": "luna"}],
                "axes": [{"seats": ["worker-1"], "choices": ["worker-1", "luna"]}],
            },
            [("opus", "sol", "sol"), ("opus", "luna", "sol")],
        ),
    ],
    ids=["authored", "uniform", "mixed", "linked grid", "duplicates"],
)
def test_every_selection_mode_gives_its_distinct_lineups(
    lineup: dict[str, Any], expected: list[tuple[str, ...]]
) -> None:
    """Each mode yields its own rosters, and the same runtimes twice are one target."""
    profiles = {
        "luna": {"source": "worker-1", "model": "luna"},
        "same": {"source": "worker-1", "model": "sol"},
    }
    targets = _plan({"profiles": profiles, **lineup})
    assert [_models(target) for target in targets] == expected
    assert len({target.lineup_digest for target in targets}) == len(expected)


def test_a_seat_selection_keeps_its_route_and_key() -> None:
    """A catalog seat stores its harness, frozen release, route, options and key; the
    seats it leaves alone stay as the task wrote them."""
    seat = {
        "harness": "claude-code",
        "provider_model_id": "anthropic/sonnet",
        "credential_id": str(LEAD_KEY),
        "gateway": "litellm",
        "options": {"reasoning_effort": "high"},
    }
    run = _body({"seats": {"lead": seat}}).run
    [target], _ = team_submission.plan_lineups(TEAM, run, {"claude-code": "2.0.1"})
    lead, worker, _ = target.seats
    assert (lead.cli, lead.model, lead.reasoning) == (
        "claude-code",
        "anthropic/sonnet",
        "high",
    )
    assert (lead.gateway, lead.harness_version, lead.credential_id) == (
        "litellm",
        "2.0.1",
        LEAD_KEY,
    )
    assert (lead.is_override, worker.is_override) == (True, False)
    assert (worker.cli, worker.credential_id) == ("codex", None)


@pytest.mark.parametrize(
    "seat, same_cohort",
    [
        ({"credential_id": str(WORKER_KEY)}, True),
        ({"compaction": True}, True),
        ({"provider_model_id": "openai/other"}, False),
        ({"options": {"reasoning_effort": "low"}}, False),
    ],
    ids=["key", "compaction", "model", "option"],
)
async def test_a_cohort_ignores_whose_key_and_compaction(
    seat: dict[str, Any], same_cohort: bool
) -> None:
    """One team on another key of the same provider, or compacting, is one cohort
    (ADR-0070); another model or effort is not. The lineup digest changes for each."""
    base = {
        "harness": "codex",
        "provider_model_id": "openai/sol",
        "credential_id": str(LEAD_KEY),
    }
    first, second = [
        (await _launch(session, _body({"seats": {"lead": choice}})))[0]
        for session, choice in ((Recorder(), base), (Recorder(), {**base, **seat}))
    ]
    digests = [group.comparison_fingerprint_digest for group in (first, second)]
    assert (digests[0] == digests[1]) is same_cohort
    [one], [other] = (
        _plan({"seats": {"lead": base}}),
        _plan({"seats": {"lead": {**base, **seat}}}),
    )
    assert one.lineup_digest != other.lineup_digest


async def _self_hosted_group(**facts: Any) -> str:
    """The comparison fingerprint of a team whose lead froze *facts* of its model."""
    build = {
        "entry": "sh-1a2b3c4d-qwen",
        "quantization": "Q8_0",
        "context_length": 32768,
        "sampling": {"temperature": 0.5},
        "load_settings": {"cache_type_kv": "q8_0"},
        **facts,
    }

    async def admit(_run: Any, targets: Any) -> tuple[team_submission.TeamTarget, ...]:
        """Freeze *build* on the lead, as admission does."""
        [target] = targets
        lead, *rest = target.seats
        lead = replace(lead, binding={"model": lead.model, "self_hosted": build})
        return (replace(target, seats=(lead, *rest)),)

    context: Any = SimpleNamespace(
        admit=admit,
        seat_gateway=SimpleNamespace(freeze=AsyncMock(return_value=None)),
    )
    seat = {
        "harness": "codex",
        "provider_model_id": "self-hosted/qwen",
        "gateway": "litellm",
    }
    group, _ = await _launch(Recorder(), _body({"seats": {"lead": seat}}), context)
    return group.comparison_fingerprint_digest


async def test_a_self_hosted_seats_build_is_part_of_its_groups_fingerprint() -> None:
    """Team groups on another build of one self-hosted model are not one cohort; another
    window or server is. A team with no such seat keeps the digest it had."""
    first = await _self_hosted_group()
    assert first == await _self_hosted_group(
        context_length=8192, entry="sh-9f8e7d6c-qwen"
    )
    others = [
        await _self_hosted_group(quantization="Q4_K_M"),
        await _self_hosted_group(sampling={"temperature": 0.9}),
        await _self_hosted_group(load_settings={"cache_type_kv": "f16"}),
    ]
    assert len({first, *others}) == 4
    seat = {
        "harness": "codex",
        "provider_model_id": "openai/sol",
        "credential_id": str(LEAD_KEY),
    }
    kept, _ = await _launch(Recorder(), _body({"seats": {"lead": seat}}))
    # Printed by the code of `02181d70e`; stored groups are compared by it.
    assert kept.comparison_fingerprint_digest == (
        "sha256:3fd2cfada3da3384cee42e7b5302d944050ad3a916096786ae83fecca0d25f77"
    )


async def test_a_target_names_the_lineup_its_jobs_ran() -> None:
    """A seat's own key and compaction are in its jobs' lineup digest, so the target
    row holds that digest and not the cohort's."""
    seat = {
        "harness": "codex",
        "provider_model_id": "openai/sol",
        "credential_id": str(LEAD_KEY),
        "compaction": True,
    }
    session = Recorder()
    await _launch(session, _body({"seats": {"lead": seat}}))
    [target], [job] = session.of(RunGroupTarget), session.of(JobTeamLineup)
    assert target.lineup_digest == job.lineup_digest


async def test_a_key_follows_the_runtime_a_seat_takes(grid: Any) -> None:
    """The luna profile's key reaches both workers only in the lineups that run luna,
    and no key moves a lineup's digest."""
    session, _, _ = grid
    seats = session.of(RunGroupTeamTargetSeat)
    assert len(seats) == 18
    for seat in seats:
        named = {
            **{"opus": LEAD_KEY, "sonnet": LEAD_KEY, "luna": WORKER_KEY},
            **{"sol": SPARE_KEY, "terra": SPARE_KEY},
        }
        assert seat.credential_id == named[seat.model]
    stored = {(k.job_id, k.seat_name) for k in session.of(JobSeatCredential)}
    expected = {(seat.job_id, seat.seat_name) for seat in session.of(JobTeamSeat)}
    assert stored == expected
    bare = {target.lineup_digest for target in _plan(GRID)}
    assert {row.lineup_digest for row in session.of(RunGroupTarget)} == bare


@pytest.mark.parametrize(
    "lineup, run, message",
    [
        (
            GRID,
            {
                "profile_credentials": {
                    "worker-1": KEYS["lead"],
                    "worker-2": KEYS["luna"],
                }
            },
            "different credential",
        ),
        (
            GRID,
            {"profile_credentials": {"nobody": KEYS["lead"]}},
            "names no agent seat",
        ),
        ({"uniform": ["nobody"]}, {}, "unknown profile"),
        (
            {
                "profiles": {
                    f"p{i}": {"source": "lead", "model": f"m{i}"} for i in range(33)
                },
                "uniform": [f"p{i}" for i in range(33)],
            },
            {},
            "33 lineups are more than the 32",
        ),
    ],
)
def test_a_selection_a_group_cannot_store_is_refused(
    lineup: dict[str, Any], run: dict[str, Any], message: str
) -> None:
    """Conflicting or unknown names, and more lineups than a group holds."""
    with pytest.raises(ValueError, match=message):
        _plan(lineup, **run)


@pytest.mark.parametrize("extra", ["agents", "targets", "credential_id", "gateway"])
def test_a_team_launch_takes_no_single_agent_field(extra: str) -> None:
    """A team names its runtimes per seat, so a run-wide one is refused."""
    value: Any = {
        "agents": ["codex"],
        "targets": [{"harness": "codex", "provider_model_id": "m"}],
        "credential_id": str(LEAD_KEY),
        "gateway": "litellm",
    }[extra]
    with pytest.raises(ValidationError, match=f"cannot be combined with {extra}"):
        _body(GRID, **{extra: value})


def test_a_comparison_refuses_team_lineups() -> None:
    """Compared versions share one selection, so they cannot hold teams."""
    run = {"team_lineup": GRID, "sandbox": {"provider": "gcpbatch"}}
    with pytest.raises(ValidationError, match="cannot hold team lineups"):
        RunGroupComparisonSubmitRequest.model_validate(
            {
                "dataset_id": str(UUID(int=9)),
                "selection": {"mode": "all"},
                "idempotency_key": "key",
                "runs": [run, run],
            }
        )


def test_native_group_selects_an_invocation_per_stored_version() -> None:
    """Round count stays on the group, and each launcher gets its own ordered argv."""
    first, second = UUID(int=1), UUID(int=2)
    try:
        launch = RunGroupLaunchRequest.model_validate(
            {
                "n_attempts": 2,
                "sandbox": {"provider": "gcpbatch"},
                "start_sh": {
                    str(first): {"args": [], "literal_args": True},
                    str(second): {"args": ["--name", "two words", "0", ""]},
                },
            }
        )
    except ValidationError as exc:
        pytest.fail(f"the package group request was refused: {exc.errors()}")
    assert launch.n_attempts == 2
    for task_id, args in ((first, []), (second, ["--name", "two words", "0", ""])):
        job = launch.package_job(task_id)
        assert job.task_id == task_id
        assert job.n_attempts == 1
        assert job.agents == ["team-harness"]
        assert job.start_sh is not None
        assert job.start_sh.args == args
    assert launch.package_job(first).start_sh.literal_args


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ("default", None),
        ("selected", None),
        ("bad native", "cannot apply selected launcher fields"),
        ("foreign", "only the person who added"),
        ("partial", "every selected task version"),
        ("docker", "gcpbatch only"),
        ("mixed", "different grading placements"),
        ("shared edit", "task o/other"),
        ("grid", r"choose one lineup with team_lineup\.seats"),
    ],
)
async def test_package_group_admits_all_children_before_writing_jobs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str, refusal: str | None
) -> None:
    """Two authored shapes can launch together, with no partial writes on refusal."""
    prepared = _prepared()
    first = SelectedTask(ordinal=0, task=prepared.tasks[0].task)
    first.task.contributor_id = ALICE.user_id
    other = SimpleNamespace(
        task_id=UUID(int=42),
        digest="sha256:" + "b" * 64,
        archive_digest="sha256:" + "b" * 64,
        org="o",
        name="other",
        contributor_id="other" if change == "foreign" else ALICE.user_id,
    )
    second = SelectedTask(ordinal=1, task=other)
    prepared = replace(prepared, tasks=(first, second), total_task_count=2)
    package = {
        str(first.task.task_id): {"args": [], "literal_args": True},
        str(other.task_id): {"args": ["--name", "two words", "0", ""]},
    }
    if change == "partial":
        package.pop(str(other.task_id))
    if change == "mixed":
        package[str(other.task_id)] = {}
    run: dict[str, Any] = {
        "n_attempts": 2,
        "sandbox": {"provider": "docker" if change == "docker" else "gcpbatch"},
        "start_sh": package,
        **(
            {"team_lineup": {"seats": {"lead": {"credential_id": str(LEAD_KEY)}}}}
            if change == "shared edit"
            else {}
        ),
    }
    storage: Any = MagicMock()
    mapped = change in {"selected", "bad native"}
    if mapped:
        from test_package_regrade_provenance import _store_package

        from ge_api.services.bundles import _register_launcher_inputs
        from ge_core.adapters.local_storage import LocalFileStorage

        storage = LocalFileStorage(tmp_path / "cas")
        run["team_lineup"] = {
            "seats": {"worker-1": {"harness": "codex", "provider_model_id": "sol"}}
        }
        for task in (first.task, other):
            package[str(task.task_id)]["selected_fields"] = {"worker-1": ["model"]}
            source = "team/launcher/" + task.name + ".json"
            stored = await _store_package(
                storage,
                tmp_path,
                name=task.name,
                task_toml='schema_version="1.4"\n[task]\nname="example/demo"\n'
                + TEAM.decode(),
                extra_files={source: json.dumps({task.name: {"model": "old"}})},
            )
            task.digest = stored.digest
            task.archive_digest = stored.archive_digest
            key = "missing" if task is other and change == "bad native" else task.name
            _register_launcher_inputs(
                task,
                [
                    {
                        "path": source,
                        "rosters": [
                            {
                                "members": {
                                    "worker-1": {"name": key, "fields": ["model"]}
                                }
                            }
                        ],
                    }
                ],
            )
    if change == "grid":
        run["team_lineup"] = GRID
    body = RunGroupSubmitRequest.model_validate(
        {
            "dataset_id": str(UUID(int=9)),
            "selection": {"mode": "all"},
            "idempotency_key": "package-group",
            "run": run,
        }
    )
    db = Recorder()
    sandbox = AsyncMock(return_value=[("gcpbatch", {}), ("gcpbatch", {})])
    publisher = AsyncMock()

    async def bundle(_storage: Any, digest: str, _names: Any) -> dict[str, bytes]:
        """Provide distinct authored teams for the two immutable archives."""
        return {
            "task.toml": TEAM
            if digest == first.task.archive_digest or change == "grid" or mapped
            else roster(["codex"])
        }

    for name, double in {
        "prepare_run_group": AsyncMock(return_value=prepared),
        "admit_launch": AsyncMock(return_value=None),
        "freeze_launch_versions": AsyncMock(return_value={}),
        "_preflight_lane": AsyncMock(),
        "resolve_run_group_sandboxes": sandbox,
        "_cover_longest_run": AsyncMock(
            return_value={
                first.task.archive_digest: None,
                other.archive_digest: None,
            }
        ),
        "CredentialPreflight": MagicMock(return_value=AsyncMock()),
        "read_credential": AsyncMock(),
        "may_spend_owner_keys": MagicMock(return_value=False),
        "read_run_group": AsyncMock(),
        "store_run_group": AsyncMock(),
        "store_group_keys": AsyncMock(),
    }.items():
        monkeypatch.setattr(router, name, double)
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.release_runs_teams", lambda: True
    )
    monkeypatch.setattr(team_submission, "read_bundle_files", bundle)
    monkeypatch.setattr(jobs_service, "native_agent_definitions", lambda: ())
    monkeypatch.setattr(
        start_env, "stored_task_toml", AsyncMock(return_value='version = "1.0"')
    )
    session = cast(Any, db)
    session.refresh = AsyncMock()
    session.get = AsyncMock(return_value=None)
    session.scalar = AsyncMock(return_value=None)
    meter = MeterSettings(default_max_job_usd=10.0)
    services = SimpleNamespace(
        storage=storage,
        secrets=MagicMock(),
        settings=SimpleNamespace(
            secrets=SimpleNamespace(live_probe=False),
            harness_versions_enabled=False,
            cheaperinference_byok_enabled=False,
            meter=meter,
        ),
        meter=NoopCostMeter(meter),
        model_gateway=None,
        gateway_route_lifecycle=None,
    )
    settings = SimpleNamespace(
        credential_model_catalogs=[],
        job_estimated_tokens_per_trial=100_000,
        job_blended_usd_per_million_tokens=15.0,
    )
    catalogs = SimpleNamespace(provider_for_harness=lambda _: None)

    async def submit() -> None:
        """Exercise group admission, job construction and slot registration."""
        await router.submit_group(
            ALICE,
            session,
            services,
            settings,
            catalogs,
            None,
            body,
            publisher,
            None,
            model_admission=jobs_service.ModelAdmission(),
        )

    if refusal:
        with pytest.raises(RunGroupRefused, match=refusal):
            await submit()
        assert not db.of(JobSubmission)
        assert not db.of(RunGroupAttemptSlot)
        publisher.assert_not_awaited()
        if change in {"foreign", "partial", "docker"}:
            sandbox.assert_not_awaited()
        return
    await submit()
    assert sandbox.await_args.kwargs["start_sh"] is True
    jobs = db.of(JobSubmission)
    assert [job.task_id for job in jobs] == [first.task.task_id] * 2 + [
        other.task_id
    ] * 2
    assert all(
        job.sandbox_graded_in_place and job.harbor_job_config["n_attempts"] == 1
        for job in jobs
    )
    assert [
        literal_start_sh_args(job.harbor_job_config["start_sh"]) for job in jobs
    ] == [
        [],
        [],
        ["--name", "two words", "0", ""],
        ["--name", "two words", "0", ""],
    ]
    if mapped:
        assert session.refresh.await_count == 2
        for job in jobs:
            config = job.harbor_job_config["start_sh"]
            assert "selected_fields" not in config
            frozen = config["launcher_inputs"]
            assert (
                frozen["task_id"]
                == str(job.task_id)
                == frozen["declaration"]["task_id"]
            )
            assert frozen["members"]["worker-1"]["values"] == {"model": "sol"}
            expected = first.task if job.task_id == first.task.task_id else other
            assert frozen["declaration"]["archive_digest"] == expected.archive_digest
            assert (
                frozen["declaration"]["inputs"][0]["path"]
                == f"team/launcher/{expected.name}.json"
            )
    else:
        session.refresh.assert_not_awaited()
        assert all("members" not in job.harbor_job_config["start_sh"] for job in jobs)
    assert [slot.sample_ordinal for slot in db.of(RunGroupAttemptSlot)] == [0, 1, 0, 1]
    assert [row.job_id for row in db.of(RunGroupAttemptInitialJob)] == [
        job.job_id for job in jobs
    ]
    assert not db.of(JobTeamSeat)


@pytest.mark.parametrize("mode", ["ordinary", "package site", "package in place"])
async def test_group_image_identity_uses_the_admitted_grading_placement(
    mode: str,
) -> None:
    """Only a package that grades in place is independent of registry image rows."""
    package = mode != "ordinary"
    in_place = mode == "package in place"
    launch = {"args": [], "literal_args": in_place}
    body = RunGroupSubmitRequest.model_validate(
        {
            "dataset_id": str(UUID(int=9)),
            "selection": {"mode": "all"},
            "idempotency_key": "package-images",
            "run": {
                "sandbox": {"provider": "gcpbatch"},
                **(
                    {"start_sh": {str(TASK_ID): launch}}
                    if package
                    else {"agents": ["nop"]}
                ),
            },
        }
    )
    job = JobSubmission(
        job_id=uuid4(),
        task_id=TASK_ID,
        environment="gcpbatch",
        sandbox_graded_in_place=in_place,
        harbor_job_config={
            "agents": [{"name": "team-harness" if package else "nop"}],
            "n_attempts": 1,
            **({"start_sh": launch} if package else {}),
        },
    )
    image = EnvironmentImage(
        reference="package-image:local",
        resolved_digest=None,
        digest_source=ImageDigestSource.UNRESOLVED,
    )
    db = Recorder()
    db.scalars.return_value = [image]
    session = cast(AsyncSession, db)
    if in_place:
        before = await finalize_run_group(session, ALICE, body, _prepared(), [job])
        db.scalars.assert_not_awaited()
    else:
        with pytest.raises(RunGroupRefused, match="requires resolved dataset image"):
            await finalize_run_group(session, ALICE, body, _prepared(), [job])
        assert not db.of(RunGroup)

    image.resolved_digest = "sha256:" + "b" * 64
    image.digest_source = ImageDigestSource.LOCAL_IMAGE_ID
    after = await finalize_run_group(session, ALICE, body, _prepared(), [job])
    if in_place:
        assert (
            before.comparison_fingerprint_digest == after.comparison_fingerprint_digest
        )
        db.scalars.assert_not_awaited()
    assert db.of(RunGroupAttemptInitialJob)[-1].job_id == job.job_id


def test_package_snapshot_keeps_effective_identity_as_a_digest() -> None:
    """Literal order, placement and saved references all affect native comparison."""
    config = {"agents": [{"name": "team-harness"}], "n_attempts": 1}
    job = JobSubmission(harbor_job_config=config, sandbox_graded_in_place=False)

    def digest(launch: dict[str, Any]) -> str | None:
        """Read the package attempt through the snapshot builder."""
        job.harbor_job_config = config | {"start_sh": launch}
        return execution_snapshot(job, package=True).package_digest

    assert digest({}) != digest({"args": [], "literal_args": True})
    args = {"args": ["--name", "two words", "0", ""]}
    first = digest(args)
    assert first == digest(args | {"literal_args": True})
    assert first != digest({"args": list(reversed(args["args"]))})
    assert first != digest(args | {"env": {"KEY": {"credential": str(LEAD_KEY)}}})
    job.sandbox_graded_in_place = True
    assert first != digest(args)
    assert first is not None and first.startswith("sha256:")
    assert "two words" not in repr(execution_snapshot(job, package=True))


def _tasks(monkeypatch: pytest.MonkeyPatch, *bundles: bytes) -> PreparedRunGroup:
    """A selection of one task per stored task.toml."""
    tasks = tuple(
        SimpleNamespace(
            task=SimpleNamespace(task_id=UUID(int=i), org="o", name=f"n{i}"),
            ran=SimpleNamespace(archive_digest=f"sha256:{i:064x}"),
        )
        for i in range(len(bundles))
    )

    async def read(_storage: Any, digest: str, _names: Any) -> dict[str, bytes]:
        """The stored task.toml of one bundle."""
        return {"task.toml": bundles[int(digest[-4:], 16)]}

    monkeypatch.setattr(team_submission, "read_bundle_files", read)
    return PreparedRunGroup(uuid4(), tasks, "s", "r", False, len(tasks))  # type: ignore[arg-type]


async def test_tasks_with_other_teams_are_refused_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Equal lineup counts are not enough: a second task whose workers run another
    model would be stored under the first task's lineup."""
    other = TEAM.replace(b'model = "sol"', b'model = "luna"')
    run = _body({"authored": True}).run
    with pytest.raises(RunGroupRefused, match="task o/n1 has a different team"):
        await team_submission.plan_group(
            MagicMock(), _tasks(monkeypatch, TEAM, other), run, {}
        )


async def test_tasks_with_one_roster_keep_their_own_prompts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prompts are not part of a lineup, so each task keeps its own full team."""
    prompts = [
        TEAM.replace(b"[metadata.team]", b"[metadata.team]\ntask = " + t)
        for t in (b'"first"', b'"second"')
    ]
    plan = await team_submission.plan_group(
        MagicMock(), _tasks(monkeypatch, *prompts), _body({"authored": True}).run, {}
    )
    assert [team["task"] for [team] in plan.teams.values()] == ["first", "second"]


async def test_a_host_only_field_is_refused_without_its_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A seat that sets environment variables cannot run hosted, and the refusal
    names the field, never what the task put in it."""
    raw = TEAM + b'env = { TOKEN = "hidden-value" }\n'
    with pytest.raises(RunGroupRefused, match="members.2.env") as refused:
        await team_submission.plan_group(
            MagicMock(), _tasks(monkeypatch, raw), _body({"authored": True}).run, {}
        )
    assert "hidden-value" not in str(refused.value)


@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
async def test_an_unready_lane_refuses_before_anything_is_written(
    monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    """No lane runs teams yet: the launch stops before the balance, a credential
    probe, a sandbox or a row, while its replay is still answered."""
    body = _body(GRID, sandbox={"provider": provider})
    prepare = AsyncMock(return_value=_prepared())
    later = AsyncMock(side_effect=AssertionError("ran after the lane refusal"))
    monkeypatch.setattr(router, "prepare_run_group", prepare)
    monkeypatch.setattr(router, "admit_launch", later)
    session = Recorder()
    arguments: Any = (ALICE, session, *([MagicMock()] * 4), body, None, None)
    with pytest.raises(RunGroupRefused, match=f"{provider} lane cannot run team"):
        await router.submit_group(*arguments, model_admission=MagicMock())
    assert session.rows == []
    prepare.return_value = SimpleNamespace(replayed=True, group_id=uuid4())
    monkeypatch.setattr(router, "read_run_group", AsyncMock(return_value="replay"))
    assert (
        await router.submit_group(*arguments, model_admission=MagicMock()) == "replay"
    )
    assert not any(lane.supports_team_harness for lane in EXECUTION_LANES)
    # gke has no lane row, which is no reason to let a team through.
    assert team_lane_refusal("gke") is not None


@pytest.mark.parametrize(
    "team, replayed, order",
    [
        (True, False, []),
        (True, True, ["refresh", "submit"]),
        (False, False, ["refresh", "submit"]),
    ],
)
async def test_the_lane_refuses_a_team_before_its_version_picks_refresh(
    monkeypatch: pytest.MonkeyPatch, team: bool, replayed: bool, order: list[str]
) -> None:
    """A refresh may fetch the release feed and commit, so an unready lane refuses
    first; a team's replay and an ordinary launch still go through."""
    ran: list[str] = []
    seats = {"lead": {"harness": "codex", "provider_model_id": "openai/gpt-5"}}
    body = _body({"seats": seats}, harness_versions={"codex": "9.9.9"})
    if not team:
        run = body.run.model_copy(update={"team_lineup": None, "agents": ["codex"]})
        body = body.model_copy(update={"run": run})

    async def refresh(*_: Any, **__: Any) -> None:
        """Stand in for the release feed read."""
        ran.append("refresh")

    async def submit(*_: Any, **__: Any) -> str:
        """Stand in for the checks and rows after the refresh."""
        ran.append("submit")
        return "read"

    monkeypatch.setattr(router, "refresh_missing_picks", refresh)
    monkeypatch.setattr(router, "submit_group", submit)
    monkeypatch.setattr(router.ModelAdmission, "prime", AsyncMock())
    session = MagicMock(scalar=AsyncMock(return_value=replayed))
    arguments: Any = (ALICE, session, *([MagicMock()] * 4), body, None, None)
    if order:
        assert await router.create_run_group(*arguments) == "read"
    else:
        with pytest.raises(HTTPException, match="cannot run team lineups") as refused:
            await router.create_run_group(*arguments)
        assert refused.value.status_code == 409
    assert ran == order


def _candidates(jobs: Sequence[JobSubmission], group: RunGroup) -> Any:
    """The admission query's rows for these pending jobs."""
    return MagicMock(
        tuples=lambda: [
            (j.job_id, j.harbor_job_config, group.group_id, 3, None, "alice")
            for j in jobs
        ]
    )


def _running(jobs: Sequence[JobSubmission], group: RunGroup) -> Any:
    """The admission query's rows for these running jobs."""
    return MagicMock(
        tuples=lambda: [
            (j.harbor_job_config, None, "ref", group.group_id, None, "alice")
            for j in jobs
        ]
    )


async def test_a_cap_of_three_admits_three_and_the_fourth_when_one_ends(
    grid: Any,
) -> None:
    """Each job is one trial, so the tick admits three of 18 and holds 15; with two
    left running it admits one more."""
    _, group, jobs = grid
    session = MagicMock()
    session.execute = AsyncMock(
        side_effect=[_running([], group), _candidates(jobs, group)]
    )
    first = await run_group_concurrency_for_tick(session)
    assert first.reservations == {job.job_id: 1 for job in jobs[:3]}
    assert first.blocked_job_ids == [job.job_id for job in jobs[3:]]
    session.execute = AsyncMock(
        side_effect=[_running(jobs[1:3], group), _candidates(jobs[3:], group)]
    )
    second = await run_group_concurrency_for_tick(session)
    assert second.reservations == {jobs[3].job_id: 1}


async def test_cancel_empty_group_stamps_without_a_settlement_read() -> None:
    """The job lock alone establishes that an empty group owes no settlement ask."""
    group = RunGroup(group_id=uuid4())
    session = Reads({}, scalars=[[]])
    session.sync_session = SimpleNamespace(info={})
    await run_groups.request_group_cancel(session, group)
    assert group.cancel_requested_at is not None
    assert session.sync_session.info == {}
    assert sum(map(len, session.asked.values())) == 1


@pytest.mark.parametrize("count", [0, 115])
async def test_cancel_jobless_groups_together(count: int) -> None:
    """An empty selection needs no read, a nonempty one locks jobs once."""
    groups = [RunGroup(group_id=uuid4()) for _ in range(count)]
    session = Reads({}, scalars=[[]])
    session.sync_session = SimpleNamespace(info={})
    await run_groups.request_groups_cancel(session, groups)
    assert all(group.cancel_requested_at is not None for group in groups)
    assert session.sync_session.info == {}
    assert sum(map(len, session.asked.values())) == (1 if count else 0)
    if groups:
        (lock,) = session.asked[("group_id", "JobSubmission")]
        assert set(bound(lock)[0]) == {group.group_id for group in groups}


@pytest.mark.parametrize("operator", [False, True])
async def test_cancel_asks_for_open_groups_and_preserves_grader_requests(
    monkeypatch: pytest.MonkeyPatch, operator: bool
) -> None:
    """Ask for siblings in open groups and keep earlier cancellation stamps."""
    old = datetime(2026, 12, 1, tzinfo=UTC)
    first = RunGroup(group_id=uuid4(), paused_at=old)
    second = RunGroup(group_id=uuid4(), cancel_requested_at=old)
    settled = RunGroup(group_id=uuid4())
    queued, sibling, grader, previous, failed = [
        JobSubmission(job_id=uuid4(), status=status, environment="gcpbatch")
        for status in (
            RunStatus.PENDING,
            RunStatus.SUCCEEDED,
            RunStatus.RUNNING,
            RunStatus.RUNNING,
            RunStatus.FAILED,
        )
    ]
    previous.batch_grader_cancel_requested_at = old
    failed.cancel_requested_at = old
    rows = [
        (first.group_id, queued),
        (first.group_id, sibling),
        (second.group_id, grader),
        (second.group_id, previous),
        (settled.group_id, failed),
    ]
    session = Reads(
        {
            ("group_id", "JobSubmission"): [rows],
            ("group_id",): [[first.group_id, second.group_id]],
            ("job_id",): [[grader.job_id, previous.job_id]],
        }
    )
    session.sync_session = SimpleNamespace(info={})
    wake = MagicMock()
    monkeypatch.setattr(run_groups, "wake_dispatcher_on_commit", wake)
    ask = MagicMock(wraps=run_groups.ask_at_commit)
    monkeypatch.setattr(run_groups, "ask_at_commit", ask)
    await run_groups.request_groups_cancel(
        session,
        [first, second, settled],
        include_running=operator,
        cancel_unstarted_graders=not operator,
    )
    assert (
        first.cancel_requested_at is not None
        and settled.cancel_requested_at is not None
    )
    assert second.cancel_requested_at == failed.cancel_requested_at == old
    assert queued.cancel_requested_at == first.cancel_requested_at
    assert sibling.cancel_requested_at is None
    assert previous.batch_grader_cancel_requested_at == old
    assert (grader.cancel_requested_at is not None) == operator
    assert (previous.cancel_requested_at is not None) == operator
    assert grader.batch_grader_cancel_requested_at == (None if operator else old)
    assert wake.call_count == (0 if operator else 1)
    assert ask.call_count == 1
    assert session.sync_session.info[SETTLED_KEY] == {
        queued.job_id,
        sibling.job_id,
        grader.job_id,
        previous.job_id,
    }
    (lock,) = session.asked[("group_id", "JobSubmission")]
    # Several slots can share a job. Lock one row per group and job.
    pairs = lock.selected_columns.group_id.table.element
    assert pairs._distinct and list(pairs.selected_columns.keys()) == [
        "group_id",
        "job_id",
    ]
    assert tuple(col.key for col in lock._order_by_clauses) == ("job_id",)
    assert lock._for_update_arg.key_share and not lock._for_update_arg.read
    assert [table.name for table in lock._for_update_arg.of] == ["job_submissions"]
    # The seven select-in relationships otherwise load after the job lock.
    no_relations: Any = raiseload("*")
    assert no_relations.strategy in [option.strategy for option in lock._with_options]
    assert sum(map(len, session.asked.values())) == (2 if operator else 3)
    if not operator:
        (handles,) = session.asked[("job_id",)]
        assert {queued.job_id, grader.job_id, previous.job_id} in [
            set(value) for value in bound(handles) if isinstance(value, list)
        ]


async def test_cancel_stops_queued_slots_and_leaves_started_ones(
    monkeypatch: pytest.MonkeyPatch, grid: Any
) -> None:
    """Fifteen queued jobs are cancelled; the three that started finish and grade."""
    _, group, jobs = grid
    started = {job.job_id for job in jobs[:3]}
    for job in jobs[:3]:
        job.status = RunStatus.RUNNING
    monkeypatch.setattr(run_groups, "_has_started", lambda job: job.job_id in started)
    session = Reads(
        {
            ("group_id", "JobSubmission"): [[(group.group_id, job) for job in jobs]],
            ("group_id",): [[group.group_id]],
            ("job_id",): [[]],
        }
    )
    session.sync_session = SimpleNamespace(info={})
    await run_groups.request_group_cancel(session, group)
    assert group.cancel_requested_at is not None
    assert [job.cancel_requested_at is not None for job in jobs] == [False] * 3 + [
        True
    ] * 15


async def test_pause_holds_the_group_and_resume_releases_it(
    monkeypatch: pytest.MonkeyPatch, grid: Any
) -> None:
    """Pausing stamps the one row every slot's claim reads and touches no job."""
    _, group, jobs = grid
    monkeypatch.setattr(run_groups, "can_read_run_group", lambda *_: True)
    monkeypatch.setattr(run_groups, "read_run_group", AsyncMock())
    monkeypatch.setattr(run_groups, "wake_dispatcher_on_commit", MagicMock())
    session = MagicMock(scalar=AsyncMock(return_value=group), commit=AsyncMock())
    await run_groups.pause_run_group(session, group.group_id, ALICE)
    assert group.paused_at is not None
    assert {job.status for job in jobs} == {RunStatus.PENDING}
    await run_groups.resume_run_group(session, group.group_id, ALICE)
    assert group.paused_at is None


class RetrySession(Recorder):
    """A session that also reads back the launch's own rows for one slot's retry."""

    def __init__(self, launch: Recorder, scalars: list[Any]) -> None:
        """Answer reads from *launch* and single values from *scalars*, in order."""
        super().__init__()
        self.launch = launch
        self.scalar = AsyncMock(side_effect=scalars)
        self.scalars = AsyncMock(side_effect=self._select)

    async def get(self, kind: type, key: Any) -> Any:
        """The launch's row of *kind* under *key*, a saved credential, or none."""
        if kind is UserCredential:
            return SAVED.get(key)
        named: dict[type, str] = {
            RunGroupAttemptSlot: "slot_id",
            JobTeamLineup: "job_id",
        }
        name = named.get(kind)
        rows = self.launch.of(kind) if name else []
        return next((row for row in rows if getattr(row, name or "") == key), None)

    async def _select(self, statement: Any) -> list[Any]:
        """The launch's rows the statement's own WHERE values name."""
        kind = statement.column_descriptions[0]["entity"]
        wanted = {
            clause.left.name: clause.right.value
            for clause in statement.whereclause.get_children()
            if hasattr(getattr(clause, "right", None), "value")
        } or {statement.whereclause.left.name: statement.whereclause.right.value}
        keyed = "credential_id IS NOT NULL" in str(statement.whereclause)
        return [
            row
            for row in self.launch.of(kind)
            if all(getattr(row, name) == value for name, value in wanted.items())
            and not (keyed and row.credential_id is None)
        ]


async def _retry(
    monkeypatch: pytest.MonkeyPatch,
    grid: Any,
    slot: Any,
    *,
    operator: bool,
    context: Any = None,
    **patch: Any,
) -> RetrySession:
    """Replace *slot*'s failed first job, automatically or as an operator."""
    launch, group, jobs = grid
    [link] = [
        row
        for row in launch.of(RunGroupAttemptInitialJob)
        if row.slot_id == slot.slot_id
    ]
    [source] = [job for job in jobs if job.job_id == link.job_id]
    source.status = RunStatus.FAILED
    group.retry_max_retries, group.retry_spend_ceiling_usd = 1, Decimal("9")
    current = SimpleNamespace(
        slot_id=slot.slot_id, job_id=source.job_id, attempt_number=0
    )
    now = datetime.now(UTC)
    schedule = SimpleNamespace(
        reason=retries.RetryScheduleReason.SCHEDULED, next_attempt_at=now
    )
    classification = SimpleNamespace(reason="infrastructure")
    for name, value in {
        "_locked_run_group": AsyncMock(return_value=group),
        "can_read_run_group": lambda *_: True,
        "_replaceable_execution": lambda *_, **__: True,
        "_retained_retry_classification": lambda *_: classification,
        "_operator_retry_classification": lambda *_: classification,
        "_retained_group_spend": AsyncMock(return_value=Decimal(0)),
        "decide_retry_schedule": lambda *_, **__: schedule,
        "_retry_request_digest": lambda **_: "digest",
        "_is_grader_regrade": lambda *_: False,
        "reresolve_for_retry": AsyncMock(
            side_effect=lambda *_, bindings, **__: list(bindings)
        ),
        "replacement_images": AsyncMock(return_value=([], {})),
        "is_raw_judge_credential": lambda *_: False,
        "retry_organization": AsyncMock(return_value=None),
        "_execution_read": lambda *_: None,
        **patch,
    }.items():
        monkeypatch.setattr(retries, name, value)
        if name == "reresolve_for_retry":
            # Each seat's key is checked by the code both team retries share.
            monkeypatch.setattr(team_submission, name, value)
    session = RetrySession(launch, [current, None, source, None, True])
    await retries._create_run_group_attempt_replacement(
        session,  # type: ignore[arg-type]
        slot.slot_id,
        ALICE,
        idempotency_key="again",
        policy=retries.AttemptRetryPolicy(
            max_retries=1, spend_ceiling_usd=None if operator else Decimal("9")
        ),
        now=now,
        operator_request_id=uuid4() if operator else None,
        gateway_route_lifecycle=context.services.gateway_route_lifecycle
        if context
        else None,
        catalogs=context.catalogs if context else None,
        acquire_idempotency_lock=False,
    )
    return session


@pytest.mark.parametrize(
    ("operator", "case"),
    [(True, "agent"), (False, "agent"), (True, "foreign"), (False, "regrade")],
)
async def test_package_group_retries_use_the_original_authority_and_invocation(
    monkeypatch: pytest.MonkeyPatch, operator: bool, case: str
) -> None:
    """Retry agents under the package owner and regrade from retained output."""
    from test_package_regrade_provenance import _native_inputs

    launch = Recorder()
    group, [source] = await _launch(launch, _body({"authored": True}))
    [slot] = launch.of(RunGroupAttemptSlot)
    invocation = {
        "literal_args": True,
        "args": [],
        "env": {},
        "gateway_seats": {"lead": {"credential_id": str(LEAD_KEY), "binding": {}}},
    }
    invocation["launcher_inputs"] = _native_inputs(source.task_id, "sha256:" + "a" * 64)
    source.harbor_job_config = source.harbor_job_config | {"start_sh": invocation}
    source.retained_output_ref = "sha256:" + "f" * 64
    saved_get = RetrySession.get

    async def get(session: RetrySession, kind: type, key: Any) -> Any:
        """Read the original task's contributor from the recording session."""
        if kind is Task:
            assert key == source.task_id
            return SimpleNamespace(
                contributor_id="other" if case == "foreign" else ALICE.user_id
            )
        return await saved_get(session, kind, key)

    monkeypatch.setattr(RetrySession, "get", get)
    frozen = AsyncMock()
    monkeypatch.setattr(retries, "freeze_launcher_seats", frozen)
    monkeypatch.setattr(
        retries,
        "get_settings",
        lambda: SimpleNamespace(cheaperinference_byok_enabled=True),
    )

    if case == "foreign":
        with pytest.raises(RunGroupRefused, match="only the person who added"):
            await _retry(
                monkeypatch, (launch, group, [source]), slot, operator=operator
            )
        frozen.assert_not_awaited()
        return

    session = await _retry(
        monkeypatch,
        (launch, group, [source]),
        slot,
        operator=operator,
        _is_grader_regrade=lambda _: case == "regrade",
        _checked_source_provenance=AsyncMock(return_value=None),
    )
    [replacement] = session.of(JobSubmission)
    assert replacement.job_id != source.job_id
    assert replacement.task_id == source.task_id
    if case == "regrade":
        assert "start_sh" not in replacement.harbor_job_config
        assert (
            replacement.harbor_job_config["source_jobs"][0]["path"]
            == source.retained_output_ref
        )
        frozen.assert_not_awaited()
    else:
        assert replacement.harbor_job_config["start_sh"] == invocation
        frozen.assert_awaited_once()
        assert frozen.await_args.args == (session, replacement)
        assert frozen.await_args.kwargs["retry"] is True


def _columns(row: Any, *left_out: str) -> dict[str, Any]:
    """A row's stored values without the named columns."""
    return {
        column.name: getattr(row, column.name)
        for column in row.__table__.columns
        if column.name not in left_out
    }


@pytest.mark.parametrize("operator", [False, True], ids=["automatic", "operator"])
@pytest.mark.parametrize("ordinal", [0, 1, 5])
async def test_a_retry_runs_its_slots_exact_team_with_fresh_state(
    monkeypatch: pytest.MonkeyPatch, grid: Any, ordinal: int, operator: bool
) -> None:
    """Any target's retry carries the same lineup, seats, seat keys and judge onto a
    new pending job with nothing of the failed one's state."""
    launch, _, jobs = grid
    slot = next(
        s for s in launch.of(RunGroupAttemptSlot) if s.target_ordinal == ordinal
    )
    session = await _retry(monkeypatch, grid, slot, operator=operator)
    [new] = session.of(JobSubmission)
    source = next(j for j in jobs if j.status is RunStatus.FAILED)
    assert new.job_id != source.job_id
    assert new.status is RunStatus.PENDING
    assert (new.external_ref, new.terminal_status, new.last_error) == (None,) * 3
    assert new.harbor_job_config["agents"] == [{"name": "team-harness"}]
    assert {e.name: e.value for e in new.env} == JUDGE_ENV
    assert [(c.role, c.credential_id) for c in new.credentials] == [
        (CredentialRole.JUDGE, JUDGE_KEY)
    ]
    for kind in (JobTeamLineup, JobTeamSeat, JobSeatCredential):
        before = [
            _columns(r, "job_id") for r in launch.of(kind) if r.job_id == source.job_id
        ]
        after = session.of(kind)
        assert {row.job_id for row in after} <= {new.job_id}
        assert sorted(map(repr, before)) == sorted(
            repr(_columns(row, "job_id")) for row in after
        )
    [lineup] = session.of(JobTeamLineup)
    [target] = [t for t in launch.of(RunGroupTarget) if t.ordinal == ordinal]
    assert lineup.lineup_digest == target.lineup_digest


@pytest.mark.parametrize(
    "error, message",
    [
        (CredentialNotFound("gone"), "seat 'lead': the original credential is unavail"),
        (CredentialUnusable("agent credential is expired"), "seat 'lead': agent cred"),
    ],
)
async def test_a_retry_names_the_seat_whose_key_is_gone(
    monkeypatch: pytest.MonkeyPatch, grid: Any, error: Exception, message: str
) -> None:
    """A deleted or expired seat key refuses the retry; the seat never runs without
    the key it launched on."""
    launch, _, _ = grid
    slot = launch.of(RunGroupAttemptSlot)[0]

    async def reresolve(*_: Any, bindings: Any, **__: Any) -> Any:
        """Fail for the lead's key only."""
        if any(key == LEAD_KEY for _, key in bindings):
            raise error
        return list(bindings)

    with pytest.raises(retries.RunGroupCredentialRefused, match=message):
        await _retry(
            monkeypatch, grid, slot, operator=False, reresolve_for_retry=reresolve
        )


async def test_a_retry_refuses_a_seat_whose_model_its_key_dropped(
    monkeypatch: pytest.MonkeyPatch, grid: Any, listed: Any
) -> None:
    """The key is still live, but no longer gives what this slot's job froze."""
    launch, _, _ = grid
    slot = launch.of(RunGroupAttemptSlot)[0]
    del listed["openai"]["sol"]
    with pytest.raises(retries.RunGroupCredentialRefused, match="seat 'worker-1': "):
        await _retry(monkeypatch, grid, slot, operator=False)


@pytest.mark.parametrize("trace", ["target only", "grant only", "both"])
async def test_a_group_retry_never_gives_a_deleted_keys_seat_to_the_owner(
    monkeypatch: pytest.MonkeyPatch, grid: Any, trace: str
) -> None:
    """The operator's own retry is refused too when a seat's saved key is gone from its
    target, its grant or both: the frozen binding says a key paid."""
    launch, _, _ = grid
    slot = launch.of(RunGroupAttemptSlot)[0]
    for kind, kept in (
        (RunGroupTeamTargetSeat, "grant only"),
        (JobSeatCredential, "target only"),
    ):
        for row in launch.of(kind):
            if row.seat_name == "lead" and trace != kept:
                row.credential_id = None
    for seat in launch.of(JobTeamSeat):
        if seat.seat_name == "lead":
            seat.gateway = "litellm"
    with pytest.raises(
        retries.RunGroupCredentialRefused, match="seat 'lead': .*credential is gone"
    ):
        await _retry(monkeypatch, grid, slot, operator=True)


async def test_a_group_retry_keeps_an_owner_paid_seat_on_its_entry(
    monkeypatch: pytest.MonkeyPatch, grid: Any
) -> None:
    """A seat launched with no saved key freezes a new route on the same entry."""
    launch, _, _ = grid
    slot = launch.of(RunGroupAttemptSlot)[0]
    model = "openrouter/inclusionai/ling-3.0-flash"
    binding = {
        "provider": "openrouter",
        "kind": None,
        "route": "byok",
        "protocol": "responses",
        "harness": "codex",
        "version": "9.9.9",
        "model": model,
        "effort": None,
    }
    for kind in (RunGroupTeamTargetSeat, JobSeatCredential):
        for row in launch.of(kind):
            if row.seat_name == "lead":
                row.credential_id = None
                row.binding = binding
    context = _keyed(monkeypatch)
    context.services.gateway_route_lifecycle = SimpleNamespace(
        gateway_id="gateway", secret_ref=lambda route_id: f"vault/{route_id}"
    )
    session = await _retry(monkeypatch, grid, slot, operator=False, context=context)
    [route] = session.of(PluginRunGatewayRoute)
    assert (route.credential_id, route.deployment_alias) == (None, model)


async def test_a_group_retry_checks_its_judge_again(
    monkeypatch: pytest.MonkeyPatch, grid: Any, listed: Any
) -> None:
    """A judge model its key no longer lists refuses the retry before it spends."""
    launch, _, _ = grid
    slot = launch.of(RunGroupAttemptSlot)[0]
    del listed["openai"]["sol-judge"]
    with pytest.raises(retries.RunGroupCredentialRefused, match="judge: expected one"):
        await _retry(monkeypatch, grid, slot, operator=False)


async def test_group_jobs_and_retries_keep_separate_byok_routes(
    monkeypatch: pytest.MonkeyPatch, listed: Any
) -> None:
    """Same-model Pi seats spend separate keys in every group attempt."""
    context = _keyed(monkeypatch)
    monkeypatch.setattr(
        sys.modules[__name__],
        "TEAM",
        TEAM.replace(b"codex", b"pi").replace(b'"sol"', b'"gpt-5"'),
    )
    for key in (WORKER_KEY, SPARE_KEY):
        monkeypatch.setitem(SAVED, key, saved(key, "openai", CredentialKind.API_KEY))
    context.services.settings.cheaperinference_byok_enabled = True
    context.services.gateway_route_lifecycle = SimpleNamespace(
        gateway_id="gateway", secret_ref=lambda route_id: f"vault/{route_id}"
    )
    monkeypatch.setattr(jobs_service, "get_settings", lambda: context.services.settings)
    monkeypatch.setattr(
        team_submission,
        "credential_models_catalog",
        AsyncMock(side_effect=lambda _s, _c, key: listing(key, {"gpt-5": ()})),
    )
    context.catalogs.own_key_catalog = AsyncMock(
        side_effect=lambda _, *, credential, **kw: listing(
            SAVED[credential.credential_id], {"gpt-5": ()}
        )
    )
    admission = jobs_service.ModelAdmission()
    context.admission.own_key_listing = admission.own_key_listing
    context.admission.keep_own_key_listing = admission.keep_own_key_listing
    session = context.session
    session.get = AsyncMock(side_effect=lambda _, key: SAVED[key])
    body = _body(
        {"authored": True},
        n_attempts=2,
        profile_credentials={
            "lead": str(LEAD_KEY),
            "worker-1": str(WORKER_KEY),
            "worker-2": str(SPARE_KEY),
        },
    )
    held: list[tuple[UUID, int]] = []

    async def lock(session: Any, *, credential_id: UUID, shared: bool = False) -> None:
        """Record one shared admission lock and how many rows were written before it."""
        assert shared
        held.append((credential_id, len(session.rows)))

    monkeypatch.setattr(team_submission, "lock_credential_admission_scope", lock)
    group, jobs = await _launch(session, body, context)
    slot = session.of(RunGroupAttemptSlot)[0]
    retry = await _retry(
        monkeypatch, (session, group, jobs), slot, operator=False, context=context
    )
    # Once per key for the whole group, then again for the retry's own job.
    assert held == [(WORKER_KEY, 0), (SPARE_KEY, 0)] * 2
    routes = session.of(PluginRunGatewayRoute) + retry.of(PluginRunGatewayRoute)
    assert len({r.route_id for r in routes}) == len(routes) == 6
    for job in [*jobs, *retry.of(JobSubmission)]:
        pair = [r for r in routes if r.run_id == job.job_id]
        assert {r.role: r.credential_id for r in pair} == {
            "seat/worker-1": WORKER_KEY,
            "seat/worker-2": SPARE_KEY,
        }
        assert {r.model for r in pair} == {"openai/gpt-5"}
        assert len({r.deployment_alias for r in pair}) == 2


async def test_a_group_regrade_needs_only_the_judges_key(
    monkeypatch: pytest.MonkeyPatch, grid: Any
) -> None:
    """Every seat's key is dead; the regrade still runs, on the judge's alone."""
    launch, _, jobs = grid
    slot = launch.of(RunGroupAttemptSlot)[0]
    for job in jobs:
        job.retained_output_ref = "cas:sha256:" + "c" * 64

    async def reresolve(*_: Any, bindings: Any, **__: Any) -> Any:
        """Only the judge's key is live."""
        if any(role is not CredentialRole.JUDGE for role, _ in bindings):
            raise CredentialUnusable("agent credential is revoked")
        return list(bindings)

    session = await _retry(
        monkeypatch,
        grid,
        slot,
        operator=False,
        reresolve_for_retry=reresolve,
        _is_grader_regrade=lambda *_: True,
        _checked_source_provenance=AsyncMock(return_value=None),
    )
    [new] = session.of(JobSubmission)
    assert [(c.role, c.credential_id) for c in new.credentials] == [
        (CredentialRole.JUDGE, JUDGE_KEY)
    ]
    assert session.of(JobSeatCredential) == session.of(JobTeamSeat) == []
    assert session.of(PluginRunGatewayRoute) == []


async def test_only_the_submitter_runs_a_team_with_seat_keys_again(grid: Any) -> None:
    """Run again reuses the named seat keys, so another reader is refused."""
    _, group, _ = grid
    group.judge_credential_id = None
    bob: Any = SimpleNamespace(user_id="bob")
    with pytest.raises(run_groups.RunGroupForbidden, match="stored credentials"):
        retries.stored_launch_runs(group, [group], bob)
    [run] = retries.stored_launch_runs(group, [group], ALICE)
    assert run.team_lineup == _body(GRID).run.team_lineup
    assert set(run.seat_credential_ids) == {LEAD_KEY, WORKER_KEY, SPARE_KEY}


@pytest.mark.parametrize(
    "user, lineup, bound, forbidden",
    [
        ("bob", True, True, True),
        ("bob", True, False, False),
        ("bob", False, True, False),
        ("alice", True, True, False),
    ],
    ids=["picked keys", "no seat key", "one agent", "the submitter"],
)
async def test_only_the_submitter_reruns_a_team_whose_keys_were_picked_for_it(
    user: str, lineup: bool, bound: bool, forbidden: bool
) -> None:
    """The launch names no key, but its seats still ran on the submitter's."""
    run = {"team_lineup": {"authored": True}} if lineup else {"agents": ["nop"]}
    group = RunGroup(
        group_id=uuid4(), submitted_by="alice", launch_request={"run": run}
    )
    session: Any = SimpleNamespace(scalar=AsyncMock(return_value=bound))
    who: Any = SimpleNamespace(user_id=user)
    checked = retries.require_own_seat_keys(session, [group], who)
    if not forbidden:
        await checked
        return
    with pytest.raises(run_groups.RunGroupForbidden, match="stored credentials"):
        await checked


async def test_a_void_rerun_finds_a_team_slot_of_any_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A one-agent job's trial fills its own slot when that slot's target is not the
    first, and a job listing every target still matches by position."""
    monkeypatch.setattr(retries, "rerunnable_trial", lambda _: True)
    monkeypatch.setattr(retries, "authoritative_trial", lambda _: True)
    team, matrix = UUID(int=31), UUID(int=32)
    entries = [{"name": "codex", "model_name": m} for m in ("a", "b")]
    session = MagicMock()
    session.execute = AsyncMock(
        side_effect=[
            [("team-slot", 0, 3, team), ("b-slot", 0, 1, matrix)],
            [
                (team, {"agents": [{"name": "team-harness"}]}),
                (matrix, {"agents": entries}),
            ],
            [
                ("team-trial", team, {"name": "team-harness"}),
                ("b-trial", matrix, entries[1]),
            ],
        ]
    )
    group: Any = SimpleNamespace(group_id=uuid4(), cancel_requested_at=None)
    assert await retries._void_rerun_pairs(session, group) == {
        "team-slot": "team-trial",
        "b-slot": "b-trial",
    }


def test_only_a_team_launch_reads_a_team_job(grid: Any) -> None:
    """Round completion and campaigns skip a job this refuses, so a team job must
    stay refused for them."""
    _, _, jobs = grid
    with pytest.raises(RunGroupRefused, match="resolved without a model"):
        execution_snapshot(jobs[0])
    assert execution_snapshot(jobs[0], team=True).targets == (("team-harness", None),)


def test_a_team_changes_only_its_own_intent() -> None:
    """Two lineups are two intents, and a launch that names no team hashes as one
    that never had the fields."""
    assert request_intent_digest(_body(GRID)) != request_intent_digest(
        _body({"authored": True})
    )
    single = _body(GRID)
    single.run = RunGroupLaunchRequest.model_validate(
        {"agents": ["nop"], "sandbox": {"provider": "docker"}}
    )
    intent = run_groups._canonical_run_intent(single)["run"]
    assert not {"team_lineup", "profile_credentials"} & set(intent)


async def test_no_row_holds_a_key_or_a_prompt_outside_the_team(grid: Any) -> None:
    """The launch record and job config name lineups and credential ids only."""
    _, group, jobs = grid
    text = json.dumps([group.launch_request, jobs[0].harbor_job_config])
    assert "claude --model" not in text
    assert str(LEAD_KEY) not in json.dumps(jobs[0].harbor_job_config)


def _context(**services: Any) -> team_submission.TeamLaunch:
    """A launch by Alice, who may not spend the owner's keys."""
    settings = SimpleNamespace(
        cheaperinference_byok_enabled=False, is_local_environment=False
    )
    admission = AsyncMock(return_value={})
    admission.select = AsyncMock(return_value={})
    return team_submission.TeamLaunch(
        Recorder(),  # type: ignore[arg-type]
        ALICE,
        SimpleNamespace(  # type: ignore[arg-type]
            settings=settings,
            storage=MagicMock(),
            gateway_route_lifecycle=None,
            **services,
        ),
        SimpleNamespace(  # type: ignore[arg-type]
            credential_model_catalogs=[],
            job_estimated_tokens_per_trial=1_000_000,
            job_blended_usd_per_million_tokens=2.0,
        ),
        MagicMock(provider_for_harness=lambda _name: None),
        MagicMock(),
        admission,
    )


def _keyed(monkeypatch: pytest.MonkeyPatch, **services: Any) -> Any:
    """`_context` whose saved keys are all Alice's and live."""

    async def usable(_session: Any, *, credential_id: UUID, user_id: str) -> Any:
        """The saved credential of that id."""
        return SAVED[credential_id]

    monkeypatch.setattr(team_submission, "assert_usable_for_run", usable)
    # Neither authored CLI has a key kind here; loading the roster is slow.
    monkeypatch.setattr(
        team_submission,
        "credential_requirements_for_agents",
        lambda agents: [None for _ in agents],
    )
    return _context(**services)


async def test_a_kept_command_takes_only_a_key_its_cli_can_use(
    monkeypatch: pytest.MonkeyPatch, listed: Any
) -> None:
    """Harbor knows codex, so its key must fit it; it does not know claude, so that
    key must only be Alice's and live. A refusal names the seat."""
    context = _context()
    usable = AsyncMock(return_value=SAVED[LEAD_KEY])
    monkeypatch.setattr(team_submission, "assert_usable_for_run", usable)
    context.admission.select.return_value = {  # type: ignore[attr-defined]
        CredentialRole.AGENT: SAVED[WORKER_KEY]
    }
    # What Harbor's roster answers for these two names; loading it takes seconds.
    monkeypatch.setattr(
        team_submission,
        "credential_requirements_for_agents",
        lambda agents: [None if name == "claude" else MagicMock() for name in agents],
    )
    keys = {seat: str(WORKER_KEY) for seat in ("worker-1", "worker-2")}
    keys["lead"] = str(LEAD_KEY)
    run = _body({"authored": True}, profile_credentials=keys).run
    targets, _ = team_submission.plan_lineups(TEAM, run, {})
    await context.admit(run, targets)
    assert usable.await_args is not None
    assert usable.await_args.kwargs == {"credential_id": LEAD_KEY, "user_id": "alice"}
    checked = context.admission.select.await_args_list  # type: ignore[attr-defined]
    assert [call.kwargs for call in checked] == 2 * [
        {
            "user_id": "alice",
            "agents": ["codex"],
            "agent_credential_id": WORKER_KEY,
        }
    ]
    context.admission.select.side_effect = CredentialUnusable("cannot run codex")  # type: ignore[attr-defined]
    with pytest.raises(RunGroupRefused, match="seat 'worker-1': cannot run codex"):
        await context.admit(run, targets)


@pytest.mark.parametrize(
    "lifecycle, message",
    [(None, "gateway is not configured"), (MagicMock(), "the owner's own")],
)
async def test_a_gateway_seat_never_spends_the_owners_keys(
    monkeypatch: pytest.MonkeyPatch, lifecycle: Any, message: str
) -> None:
    """A platform-gateway seat with no key of its own is the owner's to launch."""
    context = _context()
    monkeypatch.setattr(context.services, "gateway_route_lifecycle", lifecycle)
    intent = SimpleNamespace(
        plan=SimpleNamespace(gateway_model="openrouter/m"), deployment_alias=None
    )
    monkeypatch.setattr(
        team_submission, "_platform_gateway_intent", lambda *_, **__: intent
    )
    seat = {"harness": "codex", "provider_model_id": "m", "gateway": "litellm"}
    run = _body({"seats": {"lead": seat}}).run
    targets, _ = team_submission.plan_lineups(TEAM, run, {})
    with pytest.raises(RunGroupRefused, match=f"seat 'lead': .*{message}"):
        await context.admit(run, targets)


async def test_a_launch_writes_each_slots_priced_pending_job(
    monkeypatch: pytest.MonkeyPatch, listed: Any
) -> None:
    """The whole path from the stored task.toml: every job is one trial of three
    model-backed seats, held as its lane asks, with the judge it was launched with."""
    context = _keyed(monkeypatch)
    scripted = TEAM + b'\n[[metadata.team.members]]\nname = "bot"\ncli = "script"\n'
    prepared = _tasks(monkeypatch, scripted)
    ran: Any = prepared.tasks[0].ran
    ran.digest, ran.task_id = "sha256:" + "b" * 64, UUID(int=0)
    monkeypatch.setattr(team_submission, "require_judge_key", MagicMock())
    context.admission.select.return_value = {CredentialRole.JUDGE: SAVED[JUDGE_KEY]}
    launch = _body(
        GRID,
        n_attempts=2,
        env=JUDGE_ENV,
        judge_credential_id=str(JUDGE_KEY),
        profile_credentials=KEYS,
    ).run
    session: Any = context.session
    written: list[int] = []
    covered = AsyncMock(side_effect=lambda _keys: written.append(len(session.rows)))
    jobs, targets = await team_submission.submit_team_jobs(
        context,
        launch,
        prepared,
        [team_submission.ChildSandbox("gcpbatch", {}, preflight_pending=True)],
        {ran.archive_digest: None},  # type: ignore[dict-item]
        None,
        covered,
    )
    # Every seat's key is refreshed before a row names it, a picked one's too.
    assert written == [0]
    assert set(covered.await_args.args[0]) == {None, LEAD_KEY, WORKER_KEY, SPARE_KEY}
    assert (len(jobs), len(targets)) == (12, 6)
    assert {job.estimated_usd for job in jobs} == {6.0}
    assert {job.wait_reason for job in jobs} == {"sandbox_preflight"}
    assert {job.harbor_job_config["n_attempts"] for job in jobs} == {1}
    assert all(job.credentials[0].credential_id == JUDGE_KEY for job in jobs)
    assert {row.n_seats for row in session.of(JobTeamLineup)} == {4}
    assert len(session.of(JobTeamSeat)) == 48
    # The script seat runs in all 12 jobs and is granted nothing.
    granted = session.of(JobSeatCredential)
    assert len(granted) == 36 and "bot" not in {row.seat_name for row in granted}
    assert all(row.binding["harness"] for row in granted)


async def test_a_judge_on_the_platform_gateway_is_refused(
    monkeypatch: pytest.MonkeyPatch, listed: Any
) -> None:
    """Such a judge rides its run's agent route, which a team job does not have."""
    selector = "openai/cheaperinference/m"
    monkeypatch.setattr(
        team_submission,
        "launch_judge_env",
        lambda *_, **__: {"REWARDKIT_JUDGE": selector},
    )
    context = _keyed(monkeypatch)
    keys = {"lead": KEYS["lead"], "worker-1": KEYS["luna"], "worker-2": KEYS["luna"]}
    with pytest.raises(jobs_service.JobSubmissionRefused, match="gateway"):
        await team_submission.submit_team_jobs(
            context,
            _body({"authored": True}, profile_credentials=keys).run,
            _tasks(monkeypatch, TEAM),
            [team_submission.ChildSandbox("gcpbatch", {})],
            {},
            None,
            AsyncMock(),
        )
    session: Any = context.session
    assert session.rows == []


async def test_a_platform_gateway_seat_counts_as_owner_spend() -> None:
    """A retry of a team on the platform's keys is the owner's to press, while one on
    a self-hosted model is not."""

    async def spends(*models: str) -> bool:
        """Whether a group whose keyless gateway seats run *models* spends them."""
        session: Any = SimpleNamespace(
            execute=AsyncMock(return_value=[]), scalars=AsyncMock(return_value=models)
        )
        return await group_spends_owner_keys(session, uuid4())

    assert await spends("openrouter/m") is True
    assert await spends() is False
    assert await spends("self-hosted/qwen/qwen3.8-27b") is False
    assert await spends("self-hosted/qwen/qwen3.8-27b", "openrouter/m") is True
    assert await spends("openrouter/self-hosted/qwen/qwen3.8-27b") is True


async def test_a_target_read_lists_its_seats_without_keys_or_commands(
    monkeypatch: pytest.MonkeyPatch, grid: Any
) -> None:
    """The read gives each target its digest and seats in order, and nothing of the
    command, prompt or credential behind them."""
    launch, group, jobs = grid
    group.created_at, group.reopened_at = datetime.now(UTC), None
    rows = [
        SimpleNamespace(
            group_id=group.group_id,
            target_ordinal=row.ordinal,
            harness=row.harness,
            model_name=row.model_name,
            harness_version=None,
            lineup_digest=row.lineup_digest,
            job_id=jobs[row.ordinal * 3].job_id,
            harbor_job_config=jobs[row.ordinal * 3].harbor_job_config,
            credential_source=None,
        )
        for row in launch.of(RunGroupTarget)
    ]
    _patch_calc_helpers(monkeypatch)
    results = [_Result(rows), *(_Result([]) for _ in range(6))]
    session = AsyncMock(execute=AsyncMock(side_effect=results))
    session.scalars = AsyncMock(
        side_effect=[launch.of(RunGroupTeamTargetSeat), *([[]] * 6)]
    )
    [read] = await run_groups._calculated_reads(session, (group,), principal=ALICE)
    assert [t.lineup_digest for t in read.targets] == [r.lineup_digest for r in rows]
    assert [seat.seat_name for seat in read.targets[3].seat_summary] == [
        "lead",
        "worker-1",
        "worker-2",
    ]
    text = read.model_dump_json()
    assert "claude --model" not in text and str(LEAD_KEY) not in text


@pytest.fixture
def released(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Serve requests from a deployed image that carries these wheels."""
    from ge_core import runner_code
    from ge_core.config import get_settings

    def release(*names: str, manifest: bool = True) -> None:
        """Lay the wheels out as the image build does and drop what is remembered."""
        wheels = []
        for name in names:
            path = tmp_path / f"{name}-1.0.0-py3-none-any.whl"
            path.write_bytes(name.encode())
            digest = "sha256:" + hashlib.sha256(name.encode()).hexdigest()
            wheels.append(runner_code.CodeWheel(path.name, digest, path))
        if manifest:
            runner_code.write_manifest(wheels, tmp_path)
        monkeypatch.setenv("GE_RUNNER__CODE_WHEELS_DIR", str(tmp_path))
        get_settings.cache_clear()
        runner_code.process_wheels.cache_clear()

    yield release
    monkeypatch.undo()
    get_settings.cache_clear()
    runner_code.process_wheels.cache_clear()


@pytest.mark.parametrize(
    "wheels, enabled",
    [
        (None, False),
        ((), False),
        (("ge_core",), False),
        (("ge_core", "team_harness_docs"), False),
        (("ge_core", "team_harness"), True),
    ],
    ids=["checkout", "unreadable", "public", "another package", "with the team"],
)
async def test_every_lane_runs_teams_once_the_release_has_their_package(
    released: Any, wheels: tuple[str, ...] | None, enabled: bool
) -> None:
    """The wheels in the image are the one switch, for discovery and admission alike."""
    from ge_api.services.run_group_lanes import lane_readiness

    if wheels is not None:
        released(*wheels, manifest=bool(wheels))
    services = MagicMock()
    services.settings.runner.lane_refusal.return_value = "other readiness condition"
    lanes = await lane_readiness(services, MagicMock())
    assert [s.lane.provider for s in lanes if s.lane.supports_team_harness] == (
        ["docker", "gcpbatch"] if enabled else []
    )
    for provider in ("docker", "gcpbatch"):
        assert (team_lane_refusal(provider) is None) == enabled
    # gke has no lane row, whatever the release carries.
    assert team_lane_refusal("gke") is not None


async def test_a_lane_with_teams_admits_the_own_key_price_check(
    monkeypatch: pytest.MonkeyPatch, released: Any
) -> None:
    """A price lookup rechecks the lane against the release that admitted it."""
    released("team_harness")
    services = MagicMock()

    async def prime(*_: Any, before_own_key_read: Any, **__: Any) -> None:
        """Read an own-key price, which asks for the source check first."""
        assert await before_own_key_read()

    monkeypatch.setattr(router, "refresh_missing_picks", AsyncMock())
    monkeypatch.setattr(run_groups, "select_tasks", AsyncMock())
    monkeypatch.setattr(router.ModelAdmission, "prime", prime)
    monkeypatch.setattr(router, "submit_group", AsyncMock(return_value="read"))
    session = MagicMock(scalar=AsyncMock(return_value=False))
    body = _body(GRID, sandbox={"provider": "gcpbatch"})
    arguments: Any = (ALICE, session, services, *([MagicMock()] * 3), body, None, None)
    assert await router.create_run_group(*arguments) == "read"


async def test_a_groups_jobs_are_ordinary_jobs_of_their_own_lineups(
    monkeypatch: pytest.MonkeyPatch, listed: Any
) -> None:
    """Each job keeps its own lineup across repeated rounds of the same task, on the
    sandbox that task's ordinary admission gave it."""
    from ge_core.harbor.continuation import TaskContinuation

    context = _keyed(monkeypatch)
    prepared = _prepared()
    task: Any = prepared.tasks[0].ran
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(return_value={"task.toml": TEAM}),
    )
    monkeypatch.setattr(team_submission, "require_judge_key", MagicMock())
    jobs, targets = await team_submission.submit_team_jobs(
        context,
        _body(GRID, n_attempts=2, profile_credentials=KEYS).run,
        prepared,
        [team_submission.ChildSandbox("gcpbatch", {})],
        {task.archive_digest: TaskContinuation(default=False)},
        None,
        AsyncMock(),
    )
    assert len(targets) == 6 and len(jobs) == 12
    for job in jobs:
        assert not job.sandbox_graded_in_place
        assert job.harbor_job_config["agents"] == [{"name": "team-harness"}]
        assert {"team_execution", "team_operator"}.isdisjoint(job.harbor_job_config)
    stored = context.session.of(JobTeamLineup)
    assert [(row.job_id, row.lineup_digest) for row in stored] == [
        (job.job_id, digest)
        for job, digest in zip(
            jobs, (t.lineup_digest for t in targets for _ in range(2)), strict=True
        )
    ]
    assert len({row.lineup_digest for row in stored}) == 6


async def test_a_group_reads_its_stored_jobs_without_the_database(
    monkeypatch: pytest.MonkeyPatch, listed: Any
) -> None:
    """The group compares its jobs right after their insert, where a field `_team_job`
    never set would be loaded lazily, which an async session refuses."""
    from ge_core.harbor.continuation import TaskContinuation

    prepared = _prepared()
    task: Any = prepared.tasks[0].ran
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(return_value={"task.toml": TEAM}),
    )
    monkeypatch.setattr(team_submission, "require_judge_key", MagicMock())
    jobs, _ = await team_submission.submit_team_jobs(
        _keyed(monkeypatch),
        _body(GRID, profile_credentials=KEYS).run,
        prepared,
        [team_submission.ChildSandbox("gcpbatch", {})],
        {task.archive_digest: TaskContinuation(default=False)},
        None,
        AsyncMock(),
    )
    for job in jobs:
        make_transient_to_detached(job)
        snapshot = execution_snapshot(job, team=True)
        assert (snapshot.gateway, snapshot.model_sampling) == (None, ())


@pytest.mark.parametrize("stage", ["agent", "grader"])
def test_operator_spot_replacement_budget(stage: str) -> None:
    """Partial output remains eligible in a single slot within its retry budget."""
    from datetime import timedelta

    from ge_core.retry_policy import RetryScheduleReason, decide_retry_schedule

    source = JobSubmission(
        job_id=uuid4(),
        failure_reason="spot_preempted",
        failure_stage=stage,
        failure_retryable=True,
        retained_output_ref="cas:retained",
        sandbox_graded_in_place=stage == "agent",
        harbor_job_config={"source_jobs": [{"type": "cas", "action": "regrade"}]}
        if stage == "grader"
        else {"agents": [{"name": "team-harness"}]},
    )
    assert retries._is_grader_regrade(source) == (stage == "grader")
    partial = retries._RetainedTrial(
        source.job_id, 1, 1, "Interrupted", "withheld", True, True
    )
    assert not partial.blocks_retry(source)
    assert partial._replace(executions=2).blocks_retry(source)
    classification = retries._retained_retry_classification(source)
    for budget, expected in [
        (0, RetryScheduleReason.RETRY_COUNT_EXHAUSTED),
        (1, RetryScheduleReason.SCHEDULED),
    ]:
        decision = decide_retry_schedule(
            classification,
            retry_attempt_count=0,
            max_retries=budget,
            cumulative_spend_usd=Decimal(1),
            estimated_next_spend_usd=Decimal(1),
            spend_ceiling_usd=Decimal(2),
            base_delay=timedelta(seconds=1),
            max_delay=timedelta(seconds=2),
            jitter=timedelta(0),
            now=datetime.now(UTC),
        )
        assert decision.reason is expected


PI_PAIR = b"""
[[metadata.team.members]]
name = "blue"
cli = "pi"
model = "openai/old"
reasoning = "low"
command = "pi -m {model} --effort {reasoning} --fixture-flag keep"
prompt = "stay private"

[[metadata.team.members]]
name = "green"
cli = "pi"
model = "openai/old"
reasoning = "low"
command = "pi -m {model} --effort {reasoning} --fixture-flag keep"

[[metadata.team.members]]
name = "watch"
cli = "script"
command = "observe"
"""
GREEN_SWAP = {
    "harness": "codex",
    "provider_model_id": "sol",
    "credential_id": str(WORKER_KEY),
}


@pytest.mark.parametrize(
    "fields,model,effort",
    [
        ({"model": "openai/new"}, "openai/new", "low"),
        ({"reasoning": "high"}, "openai/old", "high"),
        ({"model": "openai/new", "reasoning": "high"}, "openai/new", "high"),
    ],
)
def test_named_override_keeps_command_beside_catalog_swap(
    fields: dict[str, str], model: str, effort: str
) -> None:
    """Blue keeps its Pi command and key while Green installs the selected Codex."""
    pick = {"override": fields, "credential_id": str(SPARE_KEY)}
    run = _body({"seats": {"blue": pick, "green": GREEN_SWAP}}).run
    [target], [team] = team_submission.plan_lineups(PI_PAIR, run, {"codex": "9.9.9"})
    blue, green, watch = team["members"]
    assert blue == {
        "name": "blue",
        "cli": "pi",
        "model": model,
        "reasoning": effort,
        "command": "pi -m {model} --effort {reasoning} --fixture-flag keep",
        "prompt": "stay private",
    }
    assert green == {"name": "green", "cli": "codex", "model": "sol", "reasoning": None}
    assert watch == {"name": "watch", "cli": "script", "command": "observe"}
    assert run.seat_credential_ids == [SPARE_KEY, WORKER_KEY]
    assert [
        (s.credential_id, s.is_override, s.harness_version) for s in target.seats
    ] == [
        (SPARE_KEY, False, None),
        (WORKER_KEY, True, "9.9.9"),
        (None, False, None),
    ]


def test_named_override_hashes_intent_but_compares_effective_fields() -> None:
    """A new key or restating low changes the request without splitting the cohort."""

    def plan(**blue: Any) -> tuple[str, team_submission.TeamTarget]:
        """Return caller identity and the group's planned target for one choice."""
        seats = {"green": GREEN_SWAP, **({"blue": blue} if blue else {})}
        body = _body({"seats": seats})
        [target], _ = team_submission.plan_lineups(PI_PAIR, body.run, {})
        return request_intent_digest(body), target

    omitted, base = plan()
    # Digests of the original catalog selection with and without its key at 9e0604d43.
    assert base.lineup_digest == (
        "sha256:b8f5b85bad5d2c6e1a725b695404ed2f1453e3b51f183fcf7c33e64f7cb3e755"
    )
    assert base.cohort_digest == (
        "sha256:afffa86df06864cb065d7973f818608a26b066d8242b34f9630d7369c1e8d4a6"
    )
    login, original = plan(credential_id=str(SPARE_KEY))
    explicit, low = plan(override={"reasoning": "low"})
    changed, high = plan(override={"reasoning": "high"})
    keyed, funded = plan(override={"reasoning": "high"}, credential_id=str(SPARE_KEY))
    other, model = plan(override={"model": "openai/new"})
    assert len({omitted, login, explicit, changed, keyed, other}) == 6
    assert (
        len({s.lineup_digest for s in (base, original, low, high, funded, model)}) == 6
    )
    assert base.cohort_digest == original.cohort_digest == low.cohort_digest
    assert high.cohort_digest == funded.cohort_digest
    assert len({s.cohort_digest for s in (base, high, model)}) == 3
