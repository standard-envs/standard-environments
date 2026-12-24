"""Operator commands that only use the model gateway run without a sign-in provider."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ge_api import cli
from ge_core.adapters.factory import build_secret_store
from ge_core.config import IdentityBackend, IdentitySettings, MeterSettings, Settings

GATEWAY = "https://gateway.test"


@pytest.fixture
def oidc_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Settings:
    """OIDC sign-in, a LiteLLM gateway and a file vault, with no database."""
    settings = Settings(
        data_dir=tmp_path,
        identity=IdentitySettings(backend=IdentityBackend.OIDC),
        meter=MeterSettings(litellm_base_url=GATEWAY, litellm_master_key="master"),
    )
    user = SimpleNamespace(is_active=True)

    @asynccontextmanager
    async def scope() -> AsyncIterator[SimpleNamespace]:
        """A session that finds an active user."""
        yield SimpleNamespace(get=AsyncMock(return_value=user))

    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "session_scope", scope)
    return settings


async def test_an_issued_key_is_set_up_on_the_gateway(
    monkeypatch: pytest.MonkeyPatch, capsys, oidc_settings: Settings
) -> None:
    """The key is printed and granted, with no warning that it cannot call models."""
    keys = Mock(issue=AsyncMock(return_value="ge-sk-abc123.secret"))
    grant = AsyncMock(return_value=True)
    monkeypatch.setattr(
        cli.DatabasePrincipalRepository, "_principal", AsyncMock(return_value=Mock())
    )
    monkeypatch.setattr(cli, "_api_key_repository", lambda: keys)
    monkeypatch.setattr(cli, "grant_se_key", grant)
    args = cli.build_parser().parse_args(["users", "api-key", "issue", "u1"])

    assert await cli._run_users_api_key_issue(args) == 0

    assert capsys.readouterr() == ("ge-sk-abc123.secret\n", "")
    [granted] = grant.await_args_list
    assert granted.args[1].gateway_id == GATEWAY
    assert granted.kwargs["prefix"] == "abc123"


@pytest.mark.parametrize(("flags", "kept"), [(["--dry-run"], True), ([], False)])
async def test_gc_sweeps_the_vault_with_the_gateway_a_worker_would_use(
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    oidc_settings: Settings,
    flags: list[str],
    kept: bool,
) -> None:
    """The sweep lists the orphan, and deletes it only outside a dry run."""
    vault = build_secret_store(oidc_settings)
    ref = await vault.put("orphan")
    orphaned = AsyncMock(return_value=[ref])
    monkeypatch.setattr(cli, "orphaned_secrets", orphaned)
    args = cli.build_parser().parse_args(["credentials", "gc", *flags])

    assert await cli._run_credentials_gc(args) == 0

    assert orphaned.await_args_list[0].args[2].gateway_id == GATEWAY
    assert ref in capsys.readouterr().out
    assert ([held async for held in vault.iter_refs()] == [ref]) is kept
