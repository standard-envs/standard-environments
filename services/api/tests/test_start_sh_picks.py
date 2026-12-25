"""A start.sh run takes the harness, model, effort and login picked for its agents."""

from __future__ import annotations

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
from ge_api.services import team_submission
from ge_api.services.start_env import agent_login_env
from ge_api.services.team_submission import _launcher_member
from ge_core.models.credential import CredentialKind, CredentialProvider

API_KEY, PROXY = CredentialKind.API_KEY, CredentialKind.API_PROXY
PROXY_KEY = UUID(int=71)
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
    launch.services.model_gateway = None
    launch.services.settings.meter = None
    monkeypatch.setattr(router, "gateway_when_reachable", lambda *_: None)
    submitted = AsyncMock()
    monkeypatch.setattr(router, "submit_task_job", submitted)

    async def start(body: JobSubmitRequest) -> dict[str, Any]:
        """The value the route hands to the job it writes."""
        await launch.submit(body)
        return submitted.await_args_list[-1].kwargs["start_sh"]

    return start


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
    """Our gateway, compaction and other options would be dropped without a word."""
    with pytest.raises(ValidationError, match=f"sees {named} of agent 'lead'"):
        _body({"lead": {"harness": "codex", "provider_model_id": "sol", **extra}})


CODEX = "codex --model {model} -c 'effort=\"{reasoning}\"'"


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
    ],
    ids=[
        "effort left unpicked",
        "another CLI",
        "provider in command",
        "level in name",
        "only the level in name",
        "the level goes with the name",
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
        # Neither has an address to write, so the worker refuses it by this name.
        ("claude", "openrouter", API_KEY, None, "provider"),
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
