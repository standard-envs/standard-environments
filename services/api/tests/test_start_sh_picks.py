"""A start.sh run takes the harness, model, effort and login picked for its agents."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_harness_route_matrix import registry_view  # noqa: F401
from test_team_jobs import Launch, launch, listed  # noqa: F401
from test_team_run_groups import (
    LEAD_KEY,
    LOGIN,
    PI_PAIR,
    SAVED,
    TASK_ID,
    listing,
    saved,
)

from ge_api.routers import jobs as router
from ge_api.schemas import JobSubmitRequest
from ge_api.services import jobs as jobs_service
from ge_api.services import start_env, team_submission
from ge_api.services.api_proxy import proxy_catalog
from ge_api.services.start_env import agent_login_env
from ge_api.services.team_submission import _launcher_member
from ge_core.cli_listing import model_to_json
from ge_core.harbor.provider_support import provider_for_harness
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition
from ge_core.models.credential import CredentialKind, CredentialProvider

API_KEY, PROXY = CredentialKind.API_KEY, CredentialKind.API_PROXY
PROXY_KEY = UUID(int=71)
#: The proxy of each harness an agent of `LEVELS` runs, and the one model it lists.
BOXES = {
    "codex": (PROXY_KEY, "openai", "gpt-6-luna"),
    "claude-code": (UUID(int=72), "anthropic", "claude-opus-5-6"),
    "antigravity-cli": (UUID(int=73), "antigravity", "gemini-4-neon"),
    "pi": (UUID(int=74), "deepseek", "deepseek-flash"),
}
#: What the codex proxy also lists: a model with fewer levels, one with a level that
#: most CLIs lack, and one with none.
MORE = {"few": ("low", "high"), "odd": ("ultra",), "plain": ()}
FEW = {"provider_model_id": "few", "credential_id": str(PROXY_KEY)}
ODD = {**FEW, "provider_model_id": "odd"}
#: One agent for each way a package gives its effort: the command takes it, the model
#: does not list it, the command takes none (and one is named all the same), nobody
#: named the one it takes (with a command and without), and the model's name holds it.
#: The last one's CLI has levels of its own, whatever its model lists.
LEVELS = b"""
[metadata.team]
name = "levels"

[[metadata.team.members]]
name = "in-command"
cli = "codex"
model = "gpt-6.1-terra"
reasoning = "high"
command = "codex -m {model} -c effort={reasoning}"

[[metadata.team.members]]
name = "unlisted"
cli = "codex"
model = "gpt-6.1-terra"
reasoning = "ultra"
command = "codex -m {model} -c effort={reasoning}"

[[metadata.team.members]]
name = "unnamed"
cli = "claude"
model = "deepseek-flash"
command = "claude --model {model}"

[[metadata.team.members]]
name = "unused"
cli = "claude"
model = "deepseek-flash"
reasoning = "max"
command = "claude --model {model}"

[[metadata.team.members]]
name = "blank"
cli = "codex"
model = "gpt-6.1-terra"
command = "codex -m {model} -c effort={reasoning}"

[[metadata.team.members]]
name = "unset"
cli = "claude"
model = "deepseek-flash"

[[metadata.team.members]]
name = "in-name"
cli = "agy"
model = "gemini-4-hydrogen-high"
reasoning = "high"
command = "agy --model {model}"

[[metadata.team.members]]
name = "own-list"
cli = "pi"
model = "deepseek-pro"
reasoning = "max"
command = "pi --model {model} --thinking {reasoning}"
"""
#: What the names form fills, which no pick touches.
FORM = {"LANE": {"value": "https://shared.example.com"}}


def _body(
    seats: dict[str, Any] | None = None,
    env: dict[str, Any] | None = None,
    args: list[str] | None = None,
    literal_args: bool | None = None,
) -> JobSubmitRequest:
    """One start.sh launch with *seats* picked in the team panel."""
    start_sh: dict[str, Any] = {"env": env or FORM}
    if args is not None:
        start_sh["args"] = args
    if literal_args is not None:
        start_sh["literal_args"] = literal_args
    return JobSubmitRequest.model_validate(
        {
            "task_id": str(TASK_ID),
            "agents": ["team-harness"],
            "sandbox": {"provider": "gcpbatch"},
            "start_sh": start_sh,
            **({"team_lineup": {"seats": seats}} if seats is not None else {}),
        }
    )


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch, launch: Launch) -> Any:  # noqa: F811
    """Submit a launch and return the `start_sh` its job keeps."""
    launch.task.contributor_id = "alice"
    proxy = saved(PROXY_KEY, "openai", PROXY, proxy_url="https://box.example.com")
    monkeypatch.setitem(SAVED, PROXY_KEY, proxy)

    async def read(_session: Any, _source: Any, key: Any, **_: Any) -> Any:
        """The models this proxy lists."""
        return listing(key, {"sol": (), "luna": ("low", "high")})

    monkeypatch.setattr(team_submission, "credential_models_catalog", read)
    monkeypatch.setattr(team_submission.TeamLaunch, "_catalog_options", AsyncMock())
    return _submitting(monkeypatch, launch)


def _submitting(monkeypatch: pytest.MonkeyPatch, launch: Launch) -> Any:  # noqa: F811
    """The call that submits a launch and returns the `start_sh` its job keeps."""
    launch.services.model_gateway = None
    launch.services.settings.meter = None
    monkeypatch.setattr(router, "gateway_when_reachable", lambda *_: None)
    stored = AsyncMock(return_value=LEVELS.decode())
    monkeypatch.setattr(start_env, "stored_task_toml", stored)
    submitted = AsyncMock()
    monkeypatch.setattr(router, "submit_task_job", submitted)

    async def start(body: JobSubmitRequest) -> dict[str, Any]:
        """The value the route hands to the job it writes."""
        await launch.submit(body)
        return submitted.await_args_list[-1].kwargs["start_sh"]

    return start


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch, launch: Launch) -> Any:  # noqa: F811
    """The same for the agents of `LEVELS`, through the real model, option and level
    checks: pick one agent's harness, with its proxy unless *more* says otherwise."""
    launch.task.contributor_id = "alice"
    for key, provider, model in BOXES.values():
        address = "https://box.example.com"
        box = saved(key, provider, PROXY, proxy_url=address, proxy_models=[model])
        monkeypatch.setitem(SAVED, key, box)

    async def read(_session: Any, _source: Any, key: Any, **_: Any) -> Any:
        """The models a proxy lists, whichever way its list is read."""
        return proxy_catalog(key)

    [luna] = proxy_catalog(SAVED[PROXY_KEY]).models
    SAVED[PROXY_KEY].proxy_models = [luna.provider_model_id, *MORE]
    SAVED[PROXY_KEY].proxy_capabilities = {
        name: model_to_json(
            replace(
                luna,
                provider_model_id=name,
                harbor_model_name=f"openai/{name}",
                efforts=efforts,
            )
        )
        for name, efforts in MORE.items()
    }

    monkeypatch.setattr(team_submission, "credential_models_catalog", read)
    monkeypatch.setattr(team_submission, "user_listed_catalog", read)
    files = AsyncMock(return_value={"task.toml": LEVELS})
    monkeypatch.setattr(team_submission, "read_bundle_files", files)
    launch.admission = jobs_service.ModelAdmission()
    prime = SimpleNamespace(prime=AsyncMock(return_value=launch.admission))
    monkeypatch.setattr(router, "ModelAdmission", lambda: prime)
    launch.catalogs = SimpleNamespace(provider_for_harness=provider_for_harness)
    # What Harbor's roster answers; loading it takes seconds.
    loaded = tuple(
        NativeAgentDefinition(
            name, CredentialProvider(provider), (), ModelCatalogState.RUNTIME_DEFAULT
        )
        for name, (_, provider, _) in BOXES.items()
    )
    monkeypatch.setattr(jobs_service, "native_agent_definitions", lambda: loaded)
    start = _submitting(monkeypatch, launch)

    async def pick(agent: str, harness: str, **more: Any) -> dict[str, Any]:
        """The `start_sh` kept when *agent* is put on *harness*."""
        key, _, model = BOXES[harness]
        named = {"credential_id": str(key), "provider_model_id": model, **more}
        return await start(_body({agent: {"harness": harness, **named}}))

    return pick


@pytest.mark.parametrize(
    ("agent", "harness", "model", "key"),
    [
        ("in-command", "codex", "gpt-6-luna", PROXY_KEY),
        ("in-command", "codex", "plain", PROXY_KEY),
        ("own-list", "pi", "deepseek-flash", BOXES["pi"][0]),
        ("unset", "claude-code", "plain", PROXY_KEY),
        ("unnamed", "claude-code", "claude-opus-5-6", BOXES["claude-code"][0]),
        ("unused", "claude-code", "claude-opus-5-6", BOXES["claude-code"][0]),
    ],
    ids=[
        "the package's effort",
        "a model with no levels",
        "the same on a CLI with its own",
        "the same with no effort in the package",
        "a command that takes none",
        "one named that its command does not take",
    ],
)
async def test_an_effort_left_alone_is_the_packages(
    checked: Any, agent: str, harness: str, model: str, key: UUID
) -> None:
    """The login and model are admitted with the effort the agent will run with, or on
    the model alone where none is judged, and only the model changes."""
    named = {"provider_model_id": model, "credential_id": str(key)}
    kept = await checked(agent, harness, **named)
    assert kept["members"] == {agent: {"model": model}}


@pytest.mark.parametrize(
    ("agent", "harness", "more", "refusal"),
    [
        ("unlisted", "codex", {"provider_model_id": "few"}, "is not offered"),
        ("own-list", "pi", FEW, "an explicit effort listed"),
        ("own-list", "pi", ODD, "an explicit effort listed"),
        ("unset", "claude-code", ODD, "needs a reasoning effort"),
        ("own-list", "pi", {"options": {"reasoning_effort": "low"}}, "is not offered"),
        ("own-list", "pi", {"provider_model_id": "claude-x"}, "not allowed"),
        ("unnamed", "pi", {}, "needs a reasoning effort"),
        ("in-name", "antigravity-cli", {}, "needs a reasoning effort"),
        ("unset", "claude-code", {}, "needs a reasoning effort"),
        ("blank", "codex", {}, "needs a reasoning effort"),
        ("unnamed", "codex", {}, "needs a reasoning effort"),
        ("in-command", "codex", {"provider_model_id": "gpt-5"}, "not allowed"),
        ("unnamed", "claude-code", {"provider_model_id": "claude-x"}, "not allowed"),
        ("in-command", "codex", {"provider_model_id": None}, "explicit model"),
        ("unnamed", "claude-code", {"provider_model_id": None}, "explicit model"),
    ],
    ids=[
        "the model lacks the package's effort",
        "the same on a CLI with its own levels",
        "the model has only levels the CLI lacks",
        "the same with no effort in the package to keep",
        "a level picked for a model with none",
        "a model the login lacks, on a CLI with its own levels",
        "another CLI with its own levels",
        "the effort went with the model's name",
        "the agent takes one and has none",
        "its command takes one and has none",
        "another CLI",
        "a model the login lacks",
        "the same with no effort in the package",
        "no model",
        "no model and no effort in the package",
    ],
)
async def test_a_pick_the_agent_could_not_run_is_still_refused(
    checked: Any, agent: str, harness: str, more: dict[str, Any], refusal: str
) -> None:
    """Before a machine starts, and by the agent's name."""
    with pytest.raises(HTTPException) as refused:
        await checked(agent, harness, **more)
    assert refused.value.status_code == 409
    assert f"seat '{agent}'" in refused.value.detail
    assert refusal in refused.value.detail


@pytest.mark.parametrize("model", ["deepseek-pro", "deepseek/deepseek-pro"])
async def test_effort_fallback_keeps_explicit_gateway_agreement(
    checked: Any,
    launch: Launch,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    model: str,
) -> None:
    """A named model and key still need an agreeing route when effort is omitted."""
    key = saved(UUID(int=75), "deepseek", API_KEY)
    monkeypatch.setitem(SAVED, key.credential_id, key)
    catalog = listing(key, {"deepseek-pro": ("low", "high")})
    monkeypatch.setattr(
        team_submission, "credential_models_catalog", AsyncMock(return_value=catalog)
    )
    monkeypatch.setattr(jobs_service, "list_credentials", AsyncMock(return_value=[key]))
    monkeypatch.setattr(
        jobs_service, "credential_requirements_for_agents", lambda _: [None]
    )
    launch.services.gateway_route_lifecycle = object()
    launch.services.settings.cheaperinference_byok_enabled = True
    launch.services.settings.meter = SimpleNamespace(
        runtime_base_url_for=lambda lane: "https://inference.example",
        cloud_unreachable_host=lambda lane: None,
    )
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(
            return_value={
                "task.toml": LEVELS,
                ".env.example": (
                    b"TEAM_SEAT_UNNAMED_URL=\nTEAM_SEAT_UNNAMED_KEY=\n"
                    b"TEAM_SEAT_UNNAMED_AUTH=\n"
                ),
            }
        ),
    )
    with pytest.raises(HTTPException) as refused:
        await checked(
            "unnamed",
            "claude-code",
            provider_model_id=model,
            credential_id=str(key.credential_id),
        )
    assert refused.value.status_code == 409
    assert (
        refused.value.detail
        == "seat 'unnamed': seat gateway and credential route disagree"
    )


async def test_a_pick_reaches_the_launcher_and_the_others_keep_its_own(
    started: Any,
) -> None:
    """One agent takes a login, one a model, effort and proxy, and the third, which
    nobody picked, needs no saved key and gets none."""
    kept = await started(
        _body(
            {
                "lead": {"credential_id": str(LEAD_KEY)},
                "worker-1": {
                    "harness": "codex",
                    "provider_model_id": "luna",
                    "credential_id": str(PROXY_KEY),
                    "options": {"reasoning_effort": "low"},
                },
            }
        )
    )
    lead, box = {"credential": str(LEAD_KEY)}, {"credential": str(PROXY_KEY)}
    assert kept == {
        "args": [],
        "env": FORM
        | {
            "TEAM_SEAT_LEAD_URL": {"value": "https://api.anthropic.com"},
            "TEAM_SEAT_LEAD_KEY": lead | {"part": "key"},
            "TEAM_SEAT_LEAD_AUTH": {"value": "oauth"},
            "TEAM_SEAT_WORKER_1_URL": box | {"part": "address"},
            "TEAM_SEAT_WORKER_1_KEY": box | {"part": "key"},
            "TEAM_SEAT_WORKER_1_AUTH": {"value": "bearer"},
        },
        "members": {"worker-1": {"model": "luna", "reasoning": "low"}},
    }


async def test_a_model_picked_with_no_login_stays_on_the_packages_own(
    started: Any,
) -> None:
    """No key is chosen for it, as an ordinary team launch would."""
    pick = {"harness": "codex", "provider_model_id": "anything"}
    kept = await started(_body({"worker-1": pick}))
    assert kept == {
        "args": [],
        "env": FORM,
        "members": {"worker-1": {"model": "anything"}},
    }


@pytest.mark.parametrize(
    "old, prefix, patch",
    [
        ("deepseek-flash", "", {"in-command": {"model": "deepseek/deepseek-flash"}}),
        ("deepseek/deepseek-flash", "", {}),
        ("deepseek-flash", "deepseek/", {}),
    ],
)
async def test_gateway_credential_only_uses_the_served_model(
    old: str,
    prefix: str,
    patch: dict[str, Any],
    launch: Launch,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gateway's model reaches the command even with a credential-only choice."""
    launch.task.contributor_id = "alice"
    start = _submitting(monkeypatch, launch)
    launch.services.gateway_route_lifecycle = object()
    launch.services.settings.cheaperinference_byok_enabled = True
    launch.services.settings.meter = SimpleNamespace(
        runtime_base_url_for=lambda lane: "https://inference.example",
        cloud_unreachable_host=lambda lane: None,
    )
    fixture = LEVELS.replace(b"gpt-6.1-terra", old.encode(), 1).replace(
        b"-m {model}", f"-m {prefix}{{model}}".encode(), 1
    )
    read = AsyncMock(
        return_value={
            "task.toml": fixture,
            ".env.example": (
                b"TEAM_SEAT_IN_COMMAND_URL=\nTEAM_SEAT_IN_COMMAND_KEY=\n"
                b"TEAM_SEAT_IN_COMMAND_AUTH=\n"
            ),
        }
    )
    monkeypatch.setattr(team_submission, "read_bundle_files", read)
    binding = {
        "route": "byok",
        "model": "deepseek/deepseek-flash",
        "harness": "codex",
        "effort": "high",
    }
    monkeypatch.setattr(
        team_submission, "_login_binding", AsyncMock(return_value=(binding, {}))
    )
    chosen = await start(
        _body(
            {"in-command": {"credential_id": str(PROXY_KEY)}},
            env=FORM | {"TEAM_SEAT_IN_COMMAND_KEY": {"value": "unused"}},
        )
    )
    assert chosen["env"] == FORM
    assert chosen["gateway_seats"] == {
        "in-command": {"credential_id": str(PROXY_KEY), "binding": binding},
    }
    assert chosen.get("members", {}) == patch


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("takes_effort", [False, True])
async def test_a_gateway_binding_records_the_effort_its_command_passes(
    explicit: bool,
    takes_effort: bool,
    launch: Launch,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The served model cannot stand in for a selected level on a kept command."""
    launch.task.contributor_id = "alice"
    start = _submitting(monkeypatch, launch)
    launch.services.gateway_route_lifecycle = object()
    launch.services.settings.cheaperinference_byok_enabled = True
    launch.services.settings.meter = SimpleNamespace(
        runtime_base_url_for=lambda lane: "https://inference.example",
        cloud_unreachable_host=lambda lane: None,
    )
    key = saved(UUID(int=75), "deepseek", API_KEY)
    monkeypatch.setitem(SAVED, key.credential_id, key)
    catalog = listing(key, {"deepseek-v4-pro": ("low", "high", "max")})
    monkeypatch.setattr(
        team_submission, "credential_models_catalog", AsyncMock(return_value=catalog)
    )
    monkeypatch.setattr(jobs_service, "list_credentials", AsyncMock(return_value=[key]))
    monkeypatch.setattr(
        jobs_service, "credential_requirements_for_agents", lambda _: [None]
    )
    model = "deepseek/deepseek-v4-pro"
    monkeypatch.setattr(
        team_submission.TeamLaunch,
        "_gateway_intent",
        AsyncMock(
            return_value=SimpleNamespace(plan=SimpleNamespace(gateway_model=model))
        ),
    )
    monkeypatch.setattr(
        team_submission, "gateway_option_models", AsyncMock(return_value=catalog.models)
    )
    fixture = LEVELS.replace(
        b'model = "deepseek-pro"\nreasoning = "max"',
        b'model = "deepseek-v4-pro-high"\nreasoning = "high"',
    )
    if not takes_effort:
        fixture = fixture.replace(b" --thinking {reasoning}", b"")
    monkeypatch.setattr(
        team_submission,
        "read_bundle_files",
        AsyncMock(
            return_value={
                "task.toml": fixture,
                ".env.example": (
                    b"TEAM_SEAT_OWN_LIST_URL=\nTEAM_SEAT_OWN_LIST_KEY=\n"
                    b"TEAM_SEAT_OWN_LIST_AUTH=\n"
                ),
            }
        ),
    )
    seat: dict[str, Any] = {"credential_id": str(key.credential_id)}
    if explicit:
        seat.update(
            harness="pi",
            provider_model_id=model,
            gateway="litellm",
            options={"reasoning_effort": "low"},
        )
    pick = _body({"own-list": seat})
    if explicit and not takes_effort:
        with pytest.raises(HTTPException) as refused:
            await start(pick)
        assert refused.value.status_code == 409
        assert refused.value.detail == (
            "seat 'own-list': the command cannot pass the selected reasoning effort"
        )
        router.submit_task_job.assert_not_awaited()
        return
    chosen = await start(pick)
    member = {"model": model}
    if explicit:
        member["reasoning"] = "low"
    assert chosen["members"] == {"own-list": member}
    expected = member.get("reasoning", "high") if takes_effort else None
    assert chosen["gateway_seats"]["own-list"]["binding"]["effort"] == expected


@pytest.mark.parametrize("seats", [None, {}])
async def test_nothing_picked_keeps_what_the_form_sent(
    started: Any, seats: dict[str, Any] | None
) -> None:
    """With no `members` the machine never opens the package's task.toml."""
    assert await started(_body(seats)) == {"args": [], "env": FORM}


@pytest.mark.parametrize(
    ("args", "literal_args", "expected_literal"),
    [([], True, True), ([], False, False), ([], None, False)],
    ids=["true-and-empty", "false-and-empty", "old-empty-client"],
)
async def test_literal_args_flag_survives_team_picks_with_roster_overrides(
    started: Any,
    args: list[str],
    literal_args: bool | None,
    expected_literal: bool,
) -> None:
    """Picking agents beside `start_sh.args: []` keeps `literal_args` only when true."""
    pick = {"harness": "codex", "provider_model_id": "anything"}
    kept = await started(
        _body({"worker-1": pick}, args=args, literal_args=literal_args)
    )
    expected: dict[str, Any] = {
        "args": [],
        "env": FORM,
        "members": {"worker-1": {"model": "anything"}},
    }
    if expected_literal:
        expected["literal_args"] = True
    assert kept == expected


async def test_a_login_that_does_not_serve_the_model_is_refused_by_agent(
    started: Any,
) -> None:
    """As in any team launch, before a machine starts."""
    pick = {
        "harness": "codex",
        "provider_model_id": "opus",
        "credential_id": str(PROXY_KEY),
    }
    with pytest.raises(HTTPException, match="seat 'worker-1'") as refused:
        await started(_body({"worker-1": pick}))
    assert refused.value.status_code == 409


@pytest.mark.parametrize(
    ("extra", "named"),
    [
        ({"gateway": "litellm"}, "gateway"),
        ({"compaction": True}, "compaction"),
        ({"options": {"reasoning_effort": "low", "max_turns": 3}}, "max_turns"),
    ],
)
def test_the_request_refuses_what_a_roster_cannot_hold(
    extra: dict[str, Any], named: str
) -> None:
    """Our gateway, compaction and other options would be dropped without a word."""
    with pytest.raises(ValidationError, match=f"sees {named} of agent 'lead'"):
        _body({"lead": {"harness": "codex", "provider_model_id": "sol", **extra}})


CODEX = "codex --model {model} -c 'effort=\"{reasoning}\"'"
#: Grok Build as a package may still name it, by the name Cursor's program has too.
GROK = {
    "cli": "cursor-agent",
    "model": "grok-4.7-high",
    "reasoning": "high",
    "command": "cursor-agent --model {model}",
}


async def test_cursor_picked_for_a_grok_agent_does_not_start_grok(
    started: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both run a `cursor-agent`, so the roster names Cursor by its harness and drops
    the command that was written for Grok."""
    lines = "\n".join(f'{name} = "{value}"' for name, value in GROK.items())
    roster = (
        '[metadata.team]\nname = "crew"\n'
        f'[[metadata.team.members]]\nname = "scout"\n{lines}\n'
    )
    files = AsyncMock(return_value={"task.toml": roster.encode()})
    monkeypatch.setattr(team_submission, "read_bundle_files", files)
    pick = {"harness": "cursor-cli", "provider_model_id": "composer-2"}
    kept = await started(_body({"scout": pick}))
    assert kept["members"] == {
        "scout": {
            "cli": "cursor-cli",
            "model": "composer-2",
            "reasoning": None,
            "command": None,
        }
    }


@pytest.mark.parametrize(
    ("stored", "picked", "expected"),
    [
        (
            {"cli": "codex", "model": "sol", "reasoning": "high", "command": CODEX},
            {"cli": "codex", "model": "luna", "reasoning": None},
            {"cli": "codex", "model": "luna", "reasoning": "high", "command": CODEX},
        ),
        (
            {"cli": "codex", "model": "sol", "reasoning": "high", "command": CODEX},
            {"cli": "claude-code", "model": "opus", "reasoning": "low"},
            {"cli": "claude", "model": "opus", "reasoning": "low"},
        ),
        (
            {"cli": "pi", "model": "one", "command": "pi --model maker/{model}"},
            {"cli": "pi", "model": "maker/two", "reasoning": None},
            {"cli": "pi", "model": "two", "command": "pi --model maker/{model}"},
        ),
        (
            {
                "cli": "agy",
                "model": "gem-high",
                "reasoning": "high",
                "command": "agy --model {model}",
            },
            {"cli": "antigravity-cli", "model": "neon", "reasoning": "low"},
            {
                "cli": "agy",
                "model": "neon-low",
                "reasoning": "low",
                "command": "agy --model {model}",
            },
        ),
        (
            {
                "cli": "agy",
                "model": "gem-high",
                "reasoning": "high",
                "command": "agy --model {model}",
            },
            {"cli": "antigravity-cli", "model": "gem-high", "reasoning": "low"},
            {
                "cli": "agy",
                "model": "gem-low",
                "reasoning": "low",
                "command": "agy --model {model}",
            },
        ),
        (
            {
                "cli": "agy",
                "model": "gem-high",
                "reasoning": "high",
                "command": "agy --model {model}",
            },
            {"cli": "antigravity-cli", "model": "neon", "reasoning": None},
            {"cli": "agy", "model": "neon", "command": "agy --model {model}"},
        ),
        (
            GROK,
            {"cli": "grok-build", "model": "grok-5", "reasoning": "low"},
            {**GROK, "model": "grok-5-low", "reasoning": "low"},
        ),
        (
            {"cli": "codex", "model": "sol", "command": CODEX},
            {"cli": "grok-build", "model": "grok-5", "reasoning": "low"},
            {"cli": "grok", "model": "grok-5", "reasoning": "low"},
        ),
        (
            {"cli": "codex", "model": "sol", "command": CODEX},
            {"cli": "cursor-cli", "model": "composer-2", "reasoning": None},
            {"cli": "cursor-cli", "model": "composer-2"},
        ),
        (
            {**GROK, "model": "composer-2", "reasoning": None},
            {"cli": "cursor-cli", "model": "composer-3", "reasoning": None},
            {"cli": "cursor-agent", "model": "composer-3", "command": GROK["command"]},
        ),
        (
            {"cli": "kimi", "model": "kimi-k3", "command": "kimi -m {model}"},
            {"cli": "kimi-code", "model": "kimi-k4", "reasoning": None},
            {"cli": "kimi", "model": "kimi-k4", "command": "kimi -m {model}"},
        ),
        (
            {"cli": "kimi", "model": "kimi-k3", "command": "kimi -m {model}"},
            {"cli": "kimi-cli", "model": "kimi-k4", "reasoning": None},
            {"cli": "kimi-cli", "model": "kimi-k4"},
        ),
    ],
    ids=[
        "effort left unpicked",
        "another CLI",
        "provider in command",
        "level in name",
        "only the level in name",
        "the level goes with the name",
        "Grok under its older name",
        "a program only one harness runs",
        "a program two harnesses run",
        "Cursor under the name it shares",
        "Kimi Code under the name it shares",
        "the other harness of a shared name",
    ],
)
def test_a_picked_agent_starts_the_way_its_package_starts_it(
    stored: dict[str, Any], picked: dict[str, Any], expected: dict[str, Any]
) -> None:
    """Its own CLI keeps the command written for it; another drops it."""
    changed = _launcher_member(stored, picked, None)
    assert {k: v for k, v in changed.items() if v is not None} == expected


@pytest.mark.parametrize(
    ("cli", "provider", "kind", "address", "sent"),
    [
        ("codex", "openai", API_KEY, "https://api.openai.com", "provider"),
        ("claude", "anthropic", LOGIN, "https://api.anthropic.com", "oauth"),
        (
            "agy",
            "google",
            API_KEY,
            "https://generativelanguage.googleapis.com",
            "provider",
        ),
        ("codex", "openai", PROXY, None, "bearer"),
        # The native key has no address for this launcher to write.
        ("cursor-agent", "cursor", API_KEY, None, "provider"),
    ],
)
def test_a_login_is_written_with_its_address_and_how_it_is_sent(
    cli: str, provider: str, kind: CredentialKind, address: str | None, sent: str
) -> None:
    """The agent's name is upper case, with an underscore for any other sign."""
    key = uuid4()
    env = agent_login_env("agent-1.b", cli, key, CredentialProvider(provider), kind)
    part = {"credential": str(key)}
    assert env == {
        "TEAM_SEAT_AGENT_1_B_URL": {"value": address}
        if address
        else part | {"part": "address"},
        "TEAM_SEAT_AGENT_1_B_KEY": part | {"part": "key"},
        "TEAM_SEAT_AGENT_1_B_AUTH": {"value": sent},
    }


def test_a_gateway_key_cannot_be_materialized_as_a_raw_launcher_login() -> None:
    """A named gateway route must deliver its run key through worker activation."""
    with pytest.raises(ValueError, match="run-scoped login"):
        agent_login_env(
            "lead", "claude", uuid4(), CredentialProvider.OPENROUTER, API_KEY
        )


def test_package_keeps_its_profile_and_script_rules() -> None:
    """Packages accept a profile but cannot target a script or take a named override."""
    package = _body(literal_args=True).model_dump(mode="json")
    plan = {
        "profiles": {"fast": {"source": "blue", "model": "openai/new"}},
        "mixed": [{"blue": "fast"}],
    }
    request = JobSubmitRequest.model_validate({**package, "team_lineup": plan})
    [target], [team] = team_submission.plan_lineups(PI_PAIR, request, {})
    assert target.seats[0].is_override
    assert (
        team["members"][0]["command"]
        == "pi -m {model} --effort {reasoning} --fixture-flag keep"
    )
    scripted = _body({"watch": {"credential_id": str(LEAD_KEY)}})
    with pytest.raises(ValueError, match="unknown or scripted seats"):
        team_submission.plan_lineups(PI_PAIR, scripted, {})
    with pytest.raises(ValidationError, match="start.sh never sees override"):
        _body({"blue": {"override": {"model": "openai/new", "reasoning": "low"}}})
