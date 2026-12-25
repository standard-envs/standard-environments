"""The saved logins a start.sh run names, resolved for the person who started it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from credential_vault_support import NOW, Vault, stored_key

from ge_api.services import signed_tokens
from ge_api.services.api_proxy import ProxyUse, proxy_signing_key
from ge_api.services.credentials import (
    TaskSecretMissing,
    live_secrets,
    resolve_start_env,
)
from ge_api.services.job_logs import scrubber_for_materials
from ge_cli_core.scrubber import scrub
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.start_env import start_env_text

ANTHROPIC = CredentialProvider.ANTHROPIC
OPENAI = CredentialProvider.OPENAI
ADMIN = CredentialKind.ADMIN_KEY
API_KEY = CredentialKind.API_KEY
OAUTH = CredentialKind.OAUTH_SUBSCRIPTION
PROXY = CredentialKind.API_PROXY
RUN = ProxyUse("start_sh", str(uuid4()), (), "run-1")


@pytest.fixture
def store(tmp_path: Path) -> LocalFileSecretStore:
    """The local vault backend, empty."""
    return LocalFileSecretStore(tmp_path / "vault")


async def _saved(
    store: LocalFileSecretStore,
    provider: CredentialProvider,
    kind: CredentialKind,
    secret: str,
    **values: Any,
) -> Any:
    """A saved login whose secret is in the vault."""
    return stored_key(provider, kind, secret_ref=await store.put(secret), **values)


def _pick(row: Any, part: str = "key") -> dict[str, str]:
    """The entry a request carries for one saved login."""
    return {"credential": str(row.credential_id), "part": part}


@pytest.mark.anyio
async def test_each_picked_login_fills_its_name(store: LocalFileSecretStore) -> None:
    """A key, a sign-in token and both parts of a proxy login fill their names; a plain
    value is not a secret, and every login used is stamped and returned."""
    key = await _saved(store, OPENAI, API_KEY, "made-up-openai-key")
    token = await _saved(store, ANTHROPIC, OAUTH, "made-up-claude-token")
    proxy = await _saved(
        store, OPENAI, PROXY, "made-up-proxy-key", proxy_url="https://proxy.test/v1"
    )
    vault = Vault(key, token, proxy)

    values, used = await resolve_start_env(
        vault.session,
        store,
        user_id="owner",
        env={
            "OPENAI": _pick(key),
            "CLAUDE": _pick(token),
            "PROXY": _pick(proxy, "address"),
            "PROXY_KEY": _pick(proxy),
            "JUDGE": {"value": "claude-code"},
        },
        use=RUN,
    )

    assert values == {
        "OPENAI": "made-up-openai-key",
        "CLAUDE": "made-up-claude-token",
        "PROXY": "https://proxy.test/v1",
        "PROXY_KEY": "made-up-proxy-key",
    }
    assert used == {row.credential_id for row in (key, token, proxy)}
    assert all(vault.stored[used_id]["last_used_at"] for used_id in used)


@pytest.mark.anyio
async def test_a_private_proxy_gives_our_address_and_a_key_for_this_run(
    store: LocalFileSecretStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine cannot reach a private network, so it gets the API's address and a
    key signed for this job with no model named, never the proxy's own key."""
    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://app.test")
    proxy = await _saved(
        store,
        OPENAI,
        PROXY,
        "made-up-proxy-key",
        proxy_url="https://box.tail.ts.net/v1",
        tailnet_id=uuid4(),
    )

    values, _ = await resolve_start_env(
        Vault(proxy).session,
        store,
        user_id="owner",
        env={"PROXY": _pick(proxy, "address"), "PROXY_KEY": _pick(proxy)},
        use=RUN,
    )

    assert values["PROXY"] == f"https://app.test/api/cli-proxy/{proxy.credential_id}"
    claims = signed_tokens.verified(
        values["PROXY_KEY"],
        proxy_signing_key(proxy, "made-up-proxy-key"),
        "cli-proxy",
        ["sub", "jti"],
    )
    assert json.loads(claims["sub"]) == {
        "kind": "start_sh",
        "subject": RUN.subject,
        "models": [],
        "generation": "run-1",
    }
    # No vault holds this key, so its shape alone must mask it in a stored log.
    assert scrub(f"PROXY_KEY={values['PROXY_KEY']}") == "PROXY_KEY=[redacted:oauth-jwt]"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "kind", "part", "values", "refusal"),
    [
        (OPENAI, API_KEY, "key", {"user_id": "stranger"}, "^KEY: .* is not yours"),
        (OPENAI, API_KEY, "key", {"revoked_at": NOW}, "^KEY: .* was revoked"),
        (OPENAI, OAUTH, "key", {}, "^KEY: .* is a sign-in file"),
        (OPENAI, ADMIN, "key", {}, "^KEY: .* is an admin key"),
        (OPENAI, API_KEY, "address", {}, "^KEY: .* has no address"),
    ],
    ids=["someone-else", "revoked", "sign-in-file", "admin-key", "no-address"],
)
async def test_a_login_the_run_cannot_use_is_named(
    store: LocalFileSecretStore,
    provider: CredentialProvider,
    kind: CredentialKind,
    part: str,
    values: dict[str, Any],
    refusal: str,
) -> None:
    """Someone else's login, a revoked one, a sign-in file, an admin key and a missing
    address stop the launch by the name they were picked for, the row unstamped."""
    row = await _saved(store, provider, kind, "made-up-secret-value", **values)
    vault = Vault(row)

    with pytest.raises(TaskSecretMissing, match=refusal) as refused:
        await resolve_start_env(
            vault.session,
            store,
            user_id="owner",
            env={"KEY": _pick(row, part)},
            use=RUN,
        )

    assert "made-up-secret-value" not in str(refused.value)
    assert vault.stored[row.credential_id]["last_used_at"] is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stored",
    ["made-up-old-key\n", " made-up-old-key\r\n", "made-up\n-old-key"],
    ids=["trailing", "both-ends", "inside-a-token"],
)
async def test_a_key_saved_before_pastes_were_cleaned_fills_its_name_clean(
    store: LocalFileSecretStore, stored: str
) -> None:
    """Such a key reaches `.env` as a save would keep it today, and the log maskers hide
    that text, not only the stored one."""
    row = await _saved(store, OPENAI, API_KEY, stored)
    session = Vault(row).session

    values, _ = await resolve_start_env(
        session, store, user_id="owner", env={"KEY": _pick(row)}, use=RUN
    )
    scrub, _ = scrubber_for_materials(
        await live_secrets(session, store, user_id="owner")
    )

    assert values == {"KEY": "made-up-old-key"}
    assert "made-up-old-key" not in scrub("the script printed made-up-old-key here")


@pytest.mark.anyio
async def test_a_printed_env_line_is_masked_whatever_the_login_holds(
    store: LocalFileSecretStore,
) -> None:
    """`.env` escapes such a login for a shell, and a launcher can print that line."""
    row = await _saved(store, OPENAI, API_KEY, "made-up's-$old-`key`")
    session = Vault(row).session

    values, _ = await resolve_start_env(
        session, store, user_id="owner", env={"KEY": _pick(row)}, use=RUN
    )
    scrub, _ = scrubber_for_materials(
        await live_secrets(session, store, user_id="owner")
    )
    line = start_env_text({"KEY": _pick(row)}, values)

    assert "made-up" in line
    assert "made-up" not in scrub(f"+ cat .env\n{line}")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stored", ["made-up-key", "made-$up-`key`", '{"made-up": "old $key"}', "made-up's"]
)
async def test_a_login_env_holds_as_it_is_adds_no_masker_text(
    store: LocalFileSecretStore, stored: str
) -> None:
    """The maskers' list, and so its fingerprint, moves for no one else."""
    row = await _saved(store, OPENAI, API_KEY, stored)

    known = await live_secrets(Vault(row).session, store, user_id="owner")

    assert known == [stored]


@pytest.mark.anyio
@pytest.mark.parametrize("stored", ['{"made-up":\n"old-key"}\n', "made-up\0old-key"])
async def test_a_login_no_env_line_can_hold_is_refused_by_name(
    store: LocalFileSecretStore, stored: str
) -> None:
    """A save keeps a break inside a JSON secret, which would split its `.env` line,
    and a NUL, which a shell drops."""
    row = await _saved(store, OPENAI, API_KEY, stored)

    with pytest.raises(TaskSecretMissing, match="^KEY: .* holds a line break or a NUL"):
        await resolve_start_env(
            Vault(row).session, store, user_id="owner", env={"KEY": _pick(row)}, use=RUN
        )
