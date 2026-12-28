"""A package's team proxy comes from the caller's saved one, so nobody types it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from credential_vault_support import stored_key

from ge_api.services import start_env
from ge_core.models.credential import CredentialKind, CredentialProvider

ANTHROPIC, OPENAI = CredentialProvider.ANTHROPIC, CredentialProvider.OPENAI
DECLARED = {".env.example": b"LANE_PROXY=\nLANE_PROXY_KEY=\nOTHER=\n"}


def _proxy(provider: CredentialProvider, url: str, *, default: bool = False) -> Any:
    """A saved CLI proxy login at *url*."""
    return stored_key(
        provider,
        CredentialKind.API_PROXY,
        secret_ref=f"vault-{provider}",
        proxy_url=url,
        is_default=default,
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
    ("example", "saved", "filled"),
    [
        (b"LANE_PROXY=\n", True, {"LANE_PROXY"}),
        (b"OTHER=\n", True, set()),
        (b"LANE_PROXY=\nLANE_PROXY_KEY=\n", False, set()),
    ],
)
def test_only_declared_names_are_filled_and_only_from_a_proxy(
    example: bytes, saved: bool, filled: set[str]
) -> None:
    """An API key is never sent where a package reads a proxy."""
    rows = [stored_key(secret_ref="vault-key", is_default=True)]
    rows += [_proxy(ANTHROPIC, "https://box")] if saved else []
    env = start_env.team_proxy_env({".env.example": example}, rows)
    assert env.keys() == filled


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
        AsyncMock(), AsyncMock(), SimpleNamespace(archive_digest="sha256:a"), env, "me"
    )
    assert filled == (env if given else env | _login(row))
