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
from test_team_run_groups import LEAD_KEY, LOGIN, SAVED, TASK_ID, listing, saved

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
#: The next one's CLI has levels of its own, whatever its model lists. Then one runs
#: another maker's model, and one has a place for a level its CLI also puts in the name.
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

[[metadata.team.members]]
name = "other-maker"
cli = "codex"
model = "deepseek-flash"
command = "codex -m {model}"

[[metadata.team.members]]
name = "beside-name"
cli = "agy"
model = "gemini-4-hydrogen"
reasoning = "medium"
command = "agy --model {model} --effort {reasoning}"
"""
#: A DeepSeek key as the page picks it for an agent: under the mark an ordinary run
#: needs for our gateway, with the name the key's own list gives the model.
DEEPSEEK_KEY = UUID(int=75)
KEY_PICK = {
    "credential_id": str(DEEPSEEK_KEY),
    "provider_model_id": "deepseek/deepseek-flash",
    "gateway": "litellm",
}
#: What the names form fills, which no pick touches.
FORM = {"LANE": {"value": "https://shared.example.com"}}


def _body(
    seats: dict[str, Any] | None = None, env: dict[str, Any] | None = None
) -> JobSubmitRequest:
    """One start.sh launch with *seats* picked in the team panel."""
    return JobSubmitRequest.model_validate(
        {
            "task_id": str(TASK_ID),
            "agents": ["team-harness"],
            "sandbox": {"provider": "gcpbatch"},
            "start_sh": {"env": env or FORM},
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


@pytest.fixture
def keyed(monkeypatch: pytest.MonkeyPatch, checked: Any, launch: Launch) -> Any:  # noqa: F811
    """The same for picks on a DeepSeek key, with only the gateway's own plan stood in
    for: submit a body and return the `start_sh` its job keeps."""
    key = saved(DEEPSEEK_KEY, "deepseek", API_KEY)
    monkeypatch.setitem(SAVED, DEEPSEEK_KEY, key)
    listed = listing(key, {"deepseek-flash": ("low", "high", "max")})  # noqa: F811
    read: Any = AsyncMock(return_value=listed)
    monkeypatch.setattr(team_submission, "credential_models_catalog", read)
    monkeypatch.setattr(launch.admission, "catalog", read)

    async def planned(_context: Any, seat: Any, *, own_key: bool) -> Any:
        """The plan our gateway makes for a model of the caller's own key."""
        assert own_key
        return SimpleNamespace(plan=SimpleNamespace(gateway_model=seat.model))

    monkeypatch.setattr(team_submission.TeamLaunch, "_gateway_intent", planned)
    return _submitting(monkeypatch, launch)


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


@pytest.mark.parametrize("options", [{}, {"options": {"reasoning_effort": "high"}}])
@pytest.mark.parametrize(
    ("agent", "changed"),
    [
        ("in-name", {}),
        ("blank", {"cli": "agy", "command": None}),
    ],
    ids=["on its own CLI", "moved to it"],
)
async def test_antigravity_runs_a_model_it_names_no_level_of(
    checked: Any, agent: str, changed: dict[str, Any], options: dict[str, Any]
) -> None:
    """The proxy lists levels for it, but no model has one in its name: the site asks
    for none, and one sent all the same is left out."""
    kept = await checked(agent, "antigravity-cli", **FEW, **options)
    effort = {"reasoning": None} if agent == "in-name" else {}
    assert kept["members"] == {agent: {"model": "few", **changed, **effort}}


@pytest.mark.parametrize(
    ("agent", "harness", "more", "refusal"),
    [
        ("unlisted", "codex", {"provider_model_id": "few"}, "is not offered"),
        ("own-list", "pi", FEW, "an explicit effort listed"),
        ("own-list", "pi", ODD, "an explicit effort listed"),
        ("unset", "claude-code", ODD, "needs a reasoning effort"),
        ("beside-name", "antigravity-cli", FEW, "is not offered"),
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
        "the same on a CLI with levels in its names, whose command has a place for one",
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


def _key_env(agent: str, address: str) -> dict[str, Any]:
    """The names of *agent* on the DeepSeek key, sent to *address*."""
    named = {"credential": str(DEEPSEEK_KEY)}
    return FORM | {
        f"TEAM_SEAT_{agent}_URL": {"value": address},
        f"TEAM_SEAT_{agent}_KEY": named | {"part": "key"},
        f"TEAM_SEAT_{agent}_AUTH": {"value": "bearer"},
    }


@pytest.mark.parametrize(
    ("harness", "moved", "address"),
    [
        ("codex", {}, "https://api.deepseek.com"),
        ("pi", {"cli": "pi", "command": None}, "https://api.deepseek.com"),
        ("grok-build", {"cli": "grok", "command": None}, "https://api.deepseek.com"),
        (
            "claude-code",
            {"cli": "claude", "command": None},
            "https://api.deepseek.com/anthropic",
        ),
    ],
)
async def test_another_makers_key_goes_to_the_launcher_with_that_makers_address(
    keyed: Any, harness: str, moved: dict[str, Any], address: str
) -> None:
    """Our gateway stands in no start.sh run: the agent gets the provider's address for
    the API its CLI calls, and the model by the name the provider knows."""
    pick = {**KEY_PICK, "harness": harness, "options": {"reasoning_effort": "high"}}
    kept = await keyed(_body({"blank": pick}))
    assert kept["env"] == _key_env("BLANK", address)
    changed = {"model": "deepseek-flash", "reasoning": "high"}
    assert kept["members"] == {"blank": moved | changed}


async def test_an_effort_left_alone_on_another_makers_key_is_the_packages(
    keyed: Any,
) -> None:
    """As on any other login: the pick is admitted with the effort the agent keeps."""
    kept = await keyed(_body({"own-list": {**KEY_PICK, "harness": "pi"}}))
    assert kept["env"] == _key_env("OWN_LIST", "https://api.deepseek.com")
    assert kept["members"] == {"own-list": {"model": "deepseek-flash"}}


async def test_another_makers_key_goes_to_an_agent_left_as_its_package_has_it(
    keyed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A login picked alone is judged by the seat's own route, not by the maker Harbor
    signs Codex in with."""
    kinds = frozenset({API_KEY})
    monkeypatch.setattr(
        team_submission,
        "credential_requirements_for_agents",
        lambda _agents: [(CredentialProvider.OPENAI, kinds)],
    )
    pick = {"credential_id": str(DEEPSEEK_KEY)}
    kept = await keyed(_body({"other-maker": pick}))
    assert kept == {
        "args": [],
        "env": _key_env("OTHER_MAKER", "https://api.deepseek.com"),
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


@pytest.mark.parametrize("seats", [None, {}])
async def test_nothing_picked_keeps_what_the_form_sent(
    started: Any, seats: dict[str, Any] | None
) -> None:
    """With no `members` the machine never opens the package's task.toml."""
    assert await started(_body(seats)) == {"args": [], "env": FORM}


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
    """The owner's keys on our gateway, compaction and other options would be dropped
    without a word."""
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
#: An Antigravity agent as packages write it, with no place for a level but the name.
AGY = {
    "cli": "agy",
    "model": "gemini-4-hydrogen-high",
    "reasoning": "high",
    "command": "agy --model {model}",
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
                "model": "gemini-4-hydrogen-high",
                "reasoning": "high",
                "command": "agy --model {model}",
            },
            {"cli": "antigravity-cli", "model": "gemini-4-neon", "reasoning": "low"},
            {
                "cli": "agy",
                "model": "gemini-4-neon-low",
                "reasoning": "low",
                "command": "agy --model {model}",
            },
        ),
        (
            {
                "cli": "agy",
                "model": "gemini-4-hydrogen-high",
                "reasoning": "high",
                "command": "agy --model {model}",
            },
            {
                "cli": "antigravity-cli",
                "model": "gemini-4-hydrogen-high",
                "reasoning": "low",
            },
            {
                "cli": "agy",
                "model": "gemini-4-hydrogen-low",
                "reasoning": "low",
                "command": "agy --model {model}",
            },
        ),
        (
            {
                "cli": "agy",
                "model": "gemini-4-hydrogen-high",
                "reasoning": "high",
                "command": "agy --model {model}",
            },
            {"cli": "antigravity-cli", "model": "gemini-4-neon", "reasoning": None},
            {"cli": "agy", "model": "gemini-4-neon", "command": "agy --model {model}"},
        ),
        (
            AGY,
            {"cli": "antigravity-cli", "model": "deepseek-flash", "reasoning": "low"},
            {**AGY, "model": "deepseek-flash", "reasoning": None},
        ),
        (
            AGY,
            {"cli": "antigravity-cli", "model": "claude-opus-5-5", "reasoning": "low"},
            {**AGY, "model": "claude-opus-5-5", "reasoning": None},
        ),
        (
            {**AGY, "command": "agy --model {model} --effort {reasoning}"},
            {"cli": "antigravity-cli", "model": "deepseek-flash", "reasoning": "low"},
            {
                "cli": "agy",
                "model": "deepseek-flash",
                "reasoning": "low",
                "command": "agy --model {model} --effort {reasoning}",
            },
        ),
        (
            {"cli": "codex", "model": "sol", "command": CODEX},
            {"cli": "antigravity-cli", "model": "deepseek-flash", "reasoning": "low"},
            {"cli": "agy", "model": "deepseek-flash"},
        ),
        (
            {"cli": "codex", "model": "sol", "command": CODEX},
            {"cli": "antigravity-cli", "model": "gemini-4-neon", "reasoning": "low"},
            {"cli": "agy", "model": "gemini-4-neon", "reasoning": "low"},
        ),
        (
            GROK,
            {"cli": "grok-build", "model": "deepseek-flash", "reasoning": "low"},
            {**GROK, "model": "deepseek-flash-low", "reasoning": "low"},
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
        "a model Antigravity names no level of",
        "the same of another maker",
        "the same with a place in the command",
        "the same on a CLI it moved to",
        "a level the package adds to the name",
        "Grok, which names one of any model",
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
    assert {k: v for k, v in changed.items() if v is not None} == {
        k: v for k, v in expected.items() if v is not None
    }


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
        # Another maker's key goes to the API its CLI calls, where the maker has it.
        ("claude", "openrouter", API_KEY, "https://openrouter.ai/api", "bearer"),
        ("claude", "deepseek", API_KEY, "https://api.deepseek.com/anthropic", "bearer"),
        ("codex", "deepseek", API_KEY, "https://api.deepseek.com", "bearer"),
        ("pi", "deepseek", API_KEY, "https://api.deepseek.com", "bearer"),
        # None has an address to write, so the worker refuses it by this name.
        ("claude", "openai", API_KEY, None, "bearer"),
        ("agy", "deepseek", API_KEY, None, "bearer"),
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
