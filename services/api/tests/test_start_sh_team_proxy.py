"""A package's team proxy comes from the caller's saved one, so nobody types it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from credential_vault_support import stored_key

from ge_api.services import start_env
from ge_core.models.credential import CredentialKind, CredentialProvider

ANTHROPIC, OPENAI = CredentialProvider.ANTHROPIC, CredentialProvider.OPENAI
DECLARED = {".env.example": b"LANE_PROXY=\nLANE_PROXY_KEY=\nOTHER=\n"}


def _proxy(
    provider: CredentialProvider,
    url: str,
    *,
    default: bool = False,
    private: bool = True,
) -> Any:
    """A saved CLI proxy login at *url*, on a private network unless told otherwise."""
    return stored_key(
        provider,
        CredentialKind.API_PROXY,
        secret_ref=f"vault-{provider}",
        proxy_url=url,
        is_default=default,
        tailnet_id=uuid4() if private else None,
    )


def _login(key: Any) -> dict[str, Any]:
    """Both names, each taking its half of *key*."""
    saved = {"credential": str(key.credential_id)}
    return {
        "LANE_PROXY": saved | {"part": "address"},
        "LANE_PROXY_KEY": saved | {"part": "key"},
    }


def test_the_default_proxy_is_used_and_the_newest_without_one() -> None:
    """One is always taken, since no form asks which; the list is newest first."""
    newest, older = _proxy(OPENAI, "https://new"), _proxy(ANTHROPIC, "https://old")
    assert start_env.team_proxy_env(DECLARED, [newest, older]) == _login(newest)
    older.is_default = True
    assert start_env.team_proxy_env(DECLARED, [newest, older]) == _login(older)


@pytest.mark.parametrize(
    "example",
    [
        b"LANE_PROXY=\n",
        b"OTHER=\n",
        b"# LANE_PROXY=\n# LANE_PROXY_KEY=\n",
        b"LANE_PROXY=\n# LANE_PROXY_KEY=\n",
    ],
)
def test_a_package_that_does_not_ask_for_a_proxy_gets_none(example: bytes) -> None:
    """Both names need a live line: a commented one is the author's own option."""
    row = _proxy(ANTHROPIC, "https://box")
    assert start_env.team_proxy_env({".env.example": example}, [row]) == {}


def test_a_public_proxy_is_sent_only_when_an_agent_was_given_it() -> None:
    """It goes out as its own key, as an API key does, so it is never sent unasked."""
    public = _proxy(ANTHROPIC, "https://box", default=True, private=False)
    key = stored_key(secret_ref="vault-key", is_default=True)
    rows = [public, key]
    assert start_env.team_proxy_env(DECLARED, rows) == {}
    assert start_env.team_proxy_env(DECLARED, rows, [key.credential_id]) == {}
    picked = start_env.team_proxy_env(DECLARED, rows, [public.credential_id])
    assert picked == _login(public)


def test_the_proxy_picked_for_an_agent_comes_before_the_default() -> None:
    """The launch's own choice says which proxy the team is on."""
    default = _proxy(ANTHROPIC, "https://box", default=True)
    other = _proxy(OPENAI, "https://other")
    env = start_env.team_proxy_env(DECLARED, [default, other], [other.credential_id])
    assert env == _login(other)


@pytest.mark.parametrize("given", [{}, {"LANE_PROXY": {"value": "https://mine"}}])
async def test_a_launch_fills_only_what_it_was_not_given(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, Any]
) -> None:
    """A proxy named in the launch is the one used, with nothing mixed into it."""
    row = _proxy(ANTHROPIC, "https://box")
    monkeypatch.setattr(start_env, "list_credentials", AsyncMock(return_value=[row]))
    monkeypatch.setattr(
        start_env, "read_bundle_files", AsyncMock(return_value=DECLARED)
    )
    env = given | {"OTHER": {"value": "x"}}
    filled = await start_env.with_team_proxy(
        AsyncMock(),
        AsyncMock(),
        SimpleNamespace(archive_digest="sha256:a"),
        env,
        "me",
        [],
    )
    assert filled == (env if given else env | _login(row))
