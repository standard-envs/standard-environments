"""An unreadable list is asked for again after its window; a dead sign-in is not."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from test_user_listed_catalogs import CODEX, _codex_key, _release, _requests

from ge_api.services.model_catalogs import FAILED_LIST_RETRY, user_listed_catalog
from ge_api.services.user_cli_models import read_listing, record_listing
from ge_core.ports.model_gateway import CatalogUnavailableReason


@pytest.fixture
def secret_store(tmp_path):
    """A file vault under the test's own temp dir."""
    from ge_core.adapters.local_secrets import LocalFileSecretStore

    return LocalFileSecretStore(tmp_path / "vault")


async def _age_listing(
    session: AsyncSession, user_id: str, harness: str, *, age: timedelta
) -> None:
    """Move every stored entry's listed_at back by `age` from the database clock."""
    from ge_api.db.clock import database_now

    row = await read_listing(session, user_id=user_id, harness=harness)
    assert row is not None
    aged = (await database_now(session) - age).isoformat()
    row.versions = {
        version: {
            cred: {**entry, "listed_at": aged} for cred, entry in sign_ins.items()
        }
        for version, sign_ins in row.versions.items()
    }
    await session.flush()


async def test_an_unreadable_list_past_the_retry_window_is_asked_for_again(
    session, secret_store, users
) -> None:
    """An unreadable list older than the 30s window is listed again."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=1)
    await record_listing(
        session,
        user_id=users["contributor"],
        harness="codex",
        credential_id=credential.credential_id,
        version="0.159.3",
        models=[],
        reason="invalid_response",
        reported_version=None,
    )
    await _age_listing(
        session,
        users["contributor"],
        "codex",
        age=FAILED_LIST_RETRY + timedelta(seconds=1),
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    assert catalog.reason is CatalogUnavailableReason.LISTING
    stored = await read_listing(session, user_id=users["contributor"], harness="codex")
    assert stored is not None and stored.requested


async def test_an_unreadable_list_inside_the_retry_window_stays(
    session, secret_store, users
) -> None:
    """An unreadable list younger than the 30s window keeps its reason."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=1)
    await record_listing(
        session,
        user_id=users["contributor"],
        harness="codex",
        credential_id=credential.credential_id,
        version="0.159.3",
        models=[],
        reason="invalid_response",
        reported_version=None,
    )
    await _age_listing(
        session,
        users["contributor"],
        "codex",
        age=FAILED_LIST_RETRY - timedelta(seconds=1),
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    assert catalog.reason == "invalid_response"
    assert await _requests(session, users["contributor"], "codex") == []


async def test_an_old_unusable_credential_is_not_asked_again(
    session, secret_store, users
) -> None:
    """A dead sign-in stays visible; listing it again would hide the reason."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=1)
    await record_listing(
        session,
        user_id=users["contributor"],
        harness="codex",
        credential_id=credential.credential_id,
        version="0.159.3",
        models=[],
        reason="credential_unusable",
        reported_version=None,
    )
    await _age_listing(
        session,
        users["contributor"],
        "codex",
        age=FAILED_LIST_RETRY + timedelta(seconds=1),
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    assert catalog.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    stored = await read_listing(session, user_id=users["contributor"], harness="codex")
    assert stored is not None and stored.requested == []
