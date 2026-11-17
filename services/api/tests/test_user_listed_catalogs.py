"""Readers of `user_cli_models` (plan U7): one sign-in's list at one version, as
the `ModelCatalog` every launcher and admission path already reads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import HarnessReleaseRow
from ge_api.services.credentials import register_credential
from ge_api.services.model_catalogs import (
    FAILED_LIST_RETRY,
    RELIST_AFTER,
    ListingVersionRefused,
    user_listed_catalog,
)
from ge_api.services.user_cli_models import (
    LISTING_TIMED_OUT,
    claim_listings,
    read_listing,
    record_listing,
)
from ge_api.testing import as_user, seed_cli_listing
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import MODEL_PROVIDERS, CatalogSource
from ge_core.ports.model_gateway import CatalogFreshness, CatalogUnavailableReason

CODEX = MODEL_PROVIDERS["codex"]
CLAUDE = MODEL_PROVIDERS["claude-code"]


@pytest.fixture
def secret_store(tmp_path):
    """A file vault under the test's own temp dir."""
    from ge_core.adapters.local_secrets import LocalFileSecretStore

    return LocalFileSecretStore(tmp_path / "vault")


async def _release(
    session: AsyncSession, harness: str, version: str, *, age: int
) -> None:
    """Catalog `harness` `version`, published `age` days ago."""
    published = datetime.now(UTC) - timedelta(days=age)
    session.add(
        HarnessReleaseRow(
            harness=harness,
            version=version,
            published_at=published,
            source="npm",
            first_seen_at=published,
            last_seen_at=published,
        )
    )
    await session.flush()


async def _codex_key(session, secret_store, users):
    """Register the contributor's OpenAI API key, the codex sign-in under test."""
    return await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        secret="sk-proj-" + "Q4mZ7pL" * 7,
        salt="listing-readers",
        label="codex_key",
    )


async def _requests(session: AsyncSession, user_id: str, harness: str) -> list:
    """The listing requests queued for this user's `harness`."""
    row = await read_listing(session, user_id=user_id, harness=harness)
    return [] if row is None else list(row.requested)


def test_the_three_cli_rows_read_user_listed_catalogs() -> None:
    """The three cli rows read user listed catalogs."""
    for provider_id in ("codex", "claude-code", "agy"):
        assert MODEL_PROVIDERS[provider_id].catalog_source is CatalogSource.USER_LISTED


async def test_a_version_with_no_entry_is_requested_once_and_reads_listing(
    session, secret_store, users
) -> None:
    """AE1: the first read asks the main VM to list; a second read waits."""
    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)

    first = await user_listed_catalog(session, CODEX, credential, version="0.157.1")
    second = await user_listed_catalog(session, CODEX, credential, version="0.157.1")

    for catalog in (first, second):
        assert catalog.freshness is CatalogFreshness.UNAVAILABLE
        assert catalog.reason is CatalogUnavailableReason.LISTING
        assert catalog.models == ()
        assert catalog.credential_id == credential.credential_id
    pending = await _requests(session, users["contributor"], "codex")
    assert [(r["credential_id"], r["version"]) for r in pending] == [
        (str(credential.credential_id), "0.157.1")
    ]


async def test_a_past_version_with_no_list_reads_the_newest_list(
    session, secret_store, users
) -> None:
    """Plan revision 2026-10-02: the VM lists only its baked CLI, so a past pick reads
    the sign-in's newest list, labelled with the version it was listed at."""
    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)
    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.159.3",
        slugs=[("gpt-6.1-sol", ["low", "high"])],
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.157.1")

    assert catalog.freshness is CatalogFreshness.FRESH
    assert [m.provider_model_id for m in catalog.models] == ["gpt-6.1-sol"]
    assert catalog.endpoint == "codex 0.159.3"
    assert await _requests(session, users["contributor"], "codex") == []


async def test_a_past_version_reads_a_failed_newest_list_by_its_reason(
    session, secret_store, users
) -> None:
    """With no good list anywhere, the newest failure says why rather than waiting."""
    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)
    await record_listing(
        session,
        user_id=credential.user_id,
        harness="codex",
        credential_id=credential.credential_id,
        version="0.159.3",
        models=[],
        reason="credential_unusable",
        reported_version="0.159.3",
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.157.1")

    assert catalog.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert await _requests(session, users["contributor"], "codex") == []


async def test_a_stale_failure_at_the_pick_reads_the_newer_good_list(
    session, secret_store, users
) -> None:
    """Review L4 #1: a timed-out listing at the pick never hides a later good list."""
    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)
    await record_listing(
        session,
        user_id=credential.user_id,
        harness="codex",
        credential_id=credential.credential_id,
        version="0.157.1",
        models=[],
        reason=LISTING_TIMED_OUT,
        reported_version=None,
    )
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.157.1")

    assert catalog.freshness is CatalogFreshness.FRESH
    assert catalog.endpoint == "codex 0.159.3"
    assert [m.provider_model_id for m in catalog.models] == ["gpt-6.1-sol"]


async def test_a_repeat_read_while_queued_opens_no_second_transaction(
    session, secret_store, users, monkeypatch
) -> None:
    """Review L4 #2: only the first read of an unlisted sign-in writes a request."""
    from ge_api.services import model_catalogs

    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)
    real = model_catalogs._request_listing_now
    calls: list[str] = []

    async def counting(*args, **kwargs):
        """Counts each own-transaction request before making it."""
        calls.append(kwargs["version"])
        await real(*args, **kwargs)

    monkeypatch.setattr(model_catalogs, "_request_listing_now", counting)

    for _ in range(3):
        catalog = await user_listed_catalog(
            session, CODEX, credential, version="0.157.1"
        )
        assert catalog.reason is CatalogUnavailableReason.LISTING

    assert calls == ["0.157.1"]


async def test_admission_refuses_an_uncataloged_pick_as_a_submission_error(
    session, secret_store, users
) -> None:
    """A pick the release catalog never held is a refusal, never a 500."""
    from ge_api.services.jobs import JobSubmissionRefused, _listed_for_admission

    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)

    with pytest.raises(JobSubmissionRefused, match="no release '9.9.9'"):
        await _listed_for_admission(session, CODEX, credential, version="9.9.9")


async def test_admission_calls_an_unlisted_api_key_a_credential(
    session, secret_store, users
) -> None:
    """An API key with no list yet is asked to retry by its label, not as a sign-in."""
    from ge_api.services.jobs import JobSubmissionRefused, _listed_for_admission

    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)

    with pytest.raises(
        JobSubmissionRefused,
        match=r"codex 0\.157\.1 models for credential 'codex_key' are being listed",
    ):
        await _listed_for_admission(session, CODEX, credential, version="0.157.1")


async def test_admission_names_a_timed_out_listing(
    session, secret_store, users
) -> None:
    """Every attempt expired: the launch says so instead of asking to retry."""
    from ge_api.services.jobs import JobSubmissionRefused, _listed_for_admission

    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)
    await record_listing(
        session,
        user_id=credential.user_id,
        harness="codex",
        credential_id=credential.credential_id,
        version="0.157.1",
        models=[],
        reason=LISTING_TIMED_OUT,
        reported_version=None,
    )

    with pytest.raises(JobSubmissionRefused, match=r"\(listing_timed_out\)"):
        await _listed_for_admission(session, CODEX, credential, version="0.157.1")


@pytest.mark.parametrize("version", ["9.9.9", "../x", "0.157.1-alpha.1", ""])
async def test_a_version_the_catalog_does_not_hold_is_refused_unrequested(
    session, secret_store, users, version: str
) -> None:
    """A version the catalog does not hold is refused unrequested."""
    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)

    with pytest.raises(ListingVersionRefused):
        await user_listed_catalog(session, CODEX, credential, version=version)

    assert await _requests(session, users["contributor"], "codex") == []


async def test_a_listed_entry_is_read_with_no_listing_requested(
    session, secret_store, users
) -> None:
    """A listed entry is read with no listing requested."""
    credential = await _codex_key(session, secret_store, users)
    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.159.3",
        slugs=[("gpt-6.1-sol", ["low", "high"])],
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    assert catalog.freshness is CatalogFreshness.FRESH
    assert [m.harbor_model_name for m in catalog.models] == ["openai/gpt-6.1-sol"]
    assert catalog.models[0].efforts == ("low", "high")
    assert catalog.observed_at is not None
    assert await _requests(session, users["contributor"], "codex") == []


async def _age_entries(session: AsyncSession, user_id: str, harness: str) -> None:
    """Move every stored entry of `harness` back past the relisting age."""
    row = await read_listing(session, user_id=user_id, harness=harness)
    assert row is not None
    aged = (datetime.now(UTC) - RELIST_AFTER - timedelta(minutes=1)).isoformat()
    row.versions = {
        version: {
            cred: {**entry, "listed_at": aged} for cred, entry in sign_ins.items()
        }
        for version, sign_ins in row.versions.items()
    }
    await session.flush()


async def test_an_aged_list_is_read_and_relisted_once(
    session, secret_store, users
) -> None:
    """2026-10-07: a Claude list from Oct 3 never refreshed, so Haiku 5.5 never showed;
    an aged list is still read, and the main VM is asked for a fresh one."""
    credential = await _codex_key(session, secret_store, users)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await _age_entries(session, users["contributor"], "codex")

    first = await user_listed_catalog(session, CODEX, credential, version="0.159.3")
    second = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    for catalog in (first, second):
        assert catalog.freshness is CatalogFreshness.FRESH
        assert [m.harbor_model_name for m in catalog.models] == ["openai/gpt-6.1-sol"]
    requested = await _requests(session, users["contributor"], "codex")
    assert [(r["credential_id"], r["version"]) for r in requested] == [
        (str(credential.credential_id), "0.159.3")
    ]


async def test_a_new_release_relists_an_aged_older_list(
    session, secret_store, users
) -> None:
    """A pick of a release with no list reads the newest one, and asks for its own."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=20)
    await _release(session, "codex", "0.161.0", age=15)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await _age_entries(session, users["contributor"], "codex")

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.161.0")

    assert catalog.listed_release == "0.159.3"
    requested = await _requests(session, users["contributor"], "codex")
    assert [r["version"] for r in requested] == ["0.161.0"]


async def test_an_aged_pick_with_a_newer_list_asks_nothing(
    session, secret_store, users
) -> None:
    """Review (2026-10-07): the relist lands under the baked release, so a past pick's
    own aged list is fresh enough once any newer list for the sign-in exists."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=20)
    await _release(session, "codex", "0.161.0", age=15)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await _age_entries(session, users["contributor"], "codex")
    await seed_cli_listing(
        session, credential, harness="codex", version="0.161.0", slugs=["gpt-6.1-sol"]
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    assert catalog.listed_release == "0.159.3"
    assert await _requests(session, users["contributor"], "codex") == []


async def test_a_failed_relist_waits_out_the_age_again(
    session, secret_store, users
) -> None:
    """Review (2026-10-07): a failed relist keeps the last good list; its attempt time,
    not the old list's, decides when to ask again."""
    credential = await _codex_key(session, secret_store, users)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await _age_entries(session, users["contributor"], "codex")
    await user_listed_catalog(session, CODEX, credential, version="0.159.3")
    await record_listing(
        session,
        user_id=users["contributor"],
        harness="codex",
        credential_id=credential.credential_id,
        version="0.159.3",
        models=[],
        reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE.value,
        reported_version=None,
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    assert [m.harbor_model_name for m in catalog.models] == ["openai/gpt-6.1-sol"]
    assert await _requests(session, users["contributor"], "codex") == []


async def _fail_new_release_relist(session, secret_store, users):
    """An aged list read at a new release, whose relist is queued under that release."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=20)
    await _release(session, "codex", "0.161.0", age=15)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await _age_entries(session, users["contributor"], "codex")
    await user_listed_catalog(session, CODEX, credential, version="0.161.0")
    return credential


async def test_a_failed_relist_at_a_new_release_keeps_the_good_list(
    session, secret_store, users
) -> None:
    """Review (Gitar, Codex; PR 776): the failure lands under the new release, where
    no list stood, and must not hide the sign-in's good list from the older one."""
    credential = await _fail_new_release_relist(session, secret_store, users)
    await record_listing(
        session,
        user_id=users["contributor"],
        harness="codex",
        credential_id=credential.credential_id,
        version="0.161.0",
        models=[],
        reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE.value,
        reported_version=None,
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.161.0")

    assert [m.harbor_model_name for m in catalog.models] == ["openai/gpt-6.1-sol"]
    assert await _requests(session, users["contributor"], "codex") == []


async def test_a_timed_out_relist_keeps_the_list_and_waits(
    session, secret_store, users
) -> None:
    """Review (Gitar, PR 776): a relist whose leases all expire stamps the kept list,
    so the next read neither hides it nor asks again at once."""
    credential = await _fail_new_release_relist(session, secret_store, users)
    for _ in range(3):
        await claim_listings(session, lease=timedelta(seconds=-1), limit=10)

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.161.0")

    assert [m.harbor_model_name for m in catalog.models] == ["openai/gpt-6.1-sol"]
    assert await _requests(session, users["contributor"], "codex") == []


async def test_no_version_reads_the_newest_live_release(
    session, secret_store, users
) -> None:
    """No version reads the newest live release."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.157.1", age=9)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version=None)

    assert catalog.endpoint == "codex 0.159.3"
    assert catalog.freshness is CatalogFreshness.FRESH


@pytest.mark.parametrize(
    "reason",
    # Every value a writer records: the sweep's reasons, and claim_listings' timeout.
    ["credential_unusable", LISTING_TIMED_OUT],
)
async def test_a_failed_listing_reads_unavailable_with_its_reason(
    session, secret_store, users, reason: str
) -> None:
    """A failed listing reads unavailable with its reason."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=1)
    await record_listing(
        session,
        user_id=users["contributor"],
        harness="codex",
        credential_id=credential.credential_id,
        version="0.159.3",
        models=[],
        reason=reason,
        reported_version=None,
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason == reason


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
    assert stored.requested == []


async def test_a_failed_entry_being_relisted_reads_listing(
    session, secret_store, users
) -> None:
    """After Refresh the launcher polls: a failure the main VM is retrying is
    `listing`, while a listed entry keeps serving its models until replaced."""
    from ge_api.services.user_cli_models import request_relisting

    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=1)
    await _release(session, "codex", "0.157.1", age=9)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.157.1", slugs=["gpt-6.1-sol"]
    )
    # The failure is the newest entry, so it is what a 0.159.3 read falls back to.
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
    await request_relisting(
        session, user_id=users["contributor"], credential_id=credential.credential_id
    )

    failed = await user_listed_catalog(session, CODEX, credential, version="0.159.3")
    listed = await user_listed_catalog(session, CODEX, credential, version="0.157.1")

    assert failed.reason is CatalogUnavailableReason.LISTING
    assert [m.provider_model_id for m in listed.models] == ["gpt-6.1-sol"]


async def test_with_no_release_cataloged_the_list_is_unsupported(
    session, secret_store, users
) -> None:
    """With no release cataloged the list is unsupported."""
    credential = await _codex_key(session, secret_store, users)

    catalog = await user_listed_catalog(session, CODEX, credential, version=None)

    assert catalog.reason is CatalogUnavailableReason.LISTING_UNSUPPORTED
    assert await _requests(session, users["contributor"], "codex") == []


async def test_claude_reads_its_one_unversioned_entry(
    session, secret_store, users
) -> None:
    """Claude reads its one unversioned entry."""
    credential = await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
        salt="listing-readers",
        label="claude_sub",
    )

    pending = await user_listed_catalog(session, CLAUDE, credential, version="2.1.280")
    await seed_cli_listing(
        session,
        credential,
        harness="claude-code",
        version="*",
        slugs=["claude-sonnet-5-5"],
    )
    listed = await user_listed_catalog(session, CLAUDE, credential, version=None)

    assert pending.reason is CatalogUnavailableReason.LISTING
    assert [
        r["version"]
        for r in await _requests(session, users["contributor"], "claude-code")
    ] == []
    assert [m.provider_model_id for m in listed.models] == ["claude-sonnet-5-5"]


async def test_a_request_survives_the_callers_rollback(
    isolated_engine, secret_store
) -> None:
    """Admission refuses (and rolls back) after asking for a listing; the ask stays."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_core.models.user import Role

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        setup.add(User(user_id="refused", role=Role.CONTRIBUTOR))
        await setup.flush()
        await _release(setup, "codex", "0.157.1", age=5)
        credential = await _codex_key(setup, secret_store, {"contributor": "refused"})

    async with sessions() as session:
        await session.begin()
        await user_listed_catalog(session, CODEX, credential, version="0.157.1")
        await session.rollback()

    async with sessions() as check:
        pending = await _requests(check, "refused", "codex")
    assert len(pending) == 1


def test_no_catalog_service_holds_a_source_for_a_user_listed_row() -> None:
    """No API or laptop process can run a vendor CLI for a list: the three rows
    have no adapter, so a stray `service.catalog()` answers unavailable."""
    from ge_core.adapters.model_catalogs import build_model_catalog_service

    service = build_model_catalog_service(object(), secret_store=object())

    for provider_id in ("codex", "claude-code", "agy"):
        assert provider_id not in service._sources


async def _codex_key_via_api(client, users, index: int = 0) -> str:
    """Register the contributor's OpenAI key through the API; returns its id."""
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "picker_key" if index == 0 else f"picker_key_{index}",
            "secret": "sk-proj-"
            + ("P1ck3rK" if index == 0 else f"P{index:02d}ck3r") * 7,
        },
        headers=as_user(users["contributor"]),
    )
    assert created.status_code == 201, created.text
    return created.json()["credential_id"]


async def test_a_card_read_lists_only_the_sign_in_it_names(
    client, session, users
) -> None:
    """Issue 1784: a read lists the preferred sign-in and the ones it names, never
    every saved one, so many keys never queue one main-VM listing each."""
    await _release(session, "codex", "0.159.3", age=1)
    ids = [await _codex_key_via_api(client, users, index) for index in range(1, 4)]
    headers = as_user(users["contributor"])

    unnamed = await client.get("/agents", params={"agent": "codex"}, headers=headers)
    named = await client.get(
        "/agents", params={"agent": "codex", "credential": ids[1]}, headers=headers
    )

    assert unnamed.status_code == 200, unnamed.text
    offered = unnamed.json()["items"][0]["credential_choices"]
    assert {choice["credential_id"] for choice in offered} == set(ids)
    assert all(choice["model_catalog"]["choices"] == [] for choice in offered)
    assert all("reason" not in choice["model_catalog"] for choice in offered)
    assert named.status_code == 200, named.text
    catalogs = {
        choice["credential_id"]: choice["model_catalog"]
        for choice in named.json()["items"][0]["credential_choices"]
    }
    assert catalogs[ids[1]]["reason"] == "listing"
    assert "reason" not in catalogs[ids[0]]
    assert "reason" not in catalogs[ids[2]]
    pending = await _requests(session, users["contributor"], "codex")
    assert [request["credential_id"] for request in pending] == [ids[1]]


async def test_the_per_agent_read_lists_at_the_picked_version(
    client, session, users
) -> None:
    """AE1 at the route: a picked version with no list yet reads `listing` and
    asks once; the version the card picked is the one asked for."""
    await _release(session, "codex", "0.159.3", age=1)
    await _release(session, "codex", "0.157.1", age=9)
    await _codex_key_via_api(client, users)

    reads = [
        await client.get(
            "/agents",
            params={"agent": "codex", "version": "0.157.1"},
            headers=as_user(users["contributor"]),
        )
        for _ in range(2)
    ]

    for read in reads:
        assert read.status_code == 200, read.text
        codex = read.json()["items"][0]
        assert codex["model_catalog"]["reason"] == "listing"
    pending = await _requests(session, users["contributor"], "codex")
    assert [r["version"] for r in pending] == ["0.157.1"]


async def test_a_stored_list_is_marked_user_listed_on_the_roster(
    client, session, users
) -> None:
    """The launcher offers Refresh from this flag, never from harness names."""
    await _release(session, "codex", "0.159.3", age=1)
    key = await _codex_key_via_api(client, users)
    await seed_cli_listing(
        session, key, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )

    read = await client.get(
        "/agents",
        params={"agent": "codex", "version": "0.159.3"},
        headers=as_user(users["contributor"]),
    )
    goose = await client.get(
        "/agents", params={"agent": "goose"}, headers=as_user(users["contributor"])
    )

    assert read.status_code == 200, read.text
    assert read.json()["items"][0]["model_catalog"]["user_listed"] is True
    assert read.json()["items"][0]["model_catalog"]["listed_release"] == "0.159.3"
    assert goose.status_code == 200, goose.text
    # The roster omits unset fields, so absent is false.
    assert "user_listed" not in goose.json()["items"][0]["model_catalog"]
    assert "listed_release" not in goose.json()["items"][0]["model_catalog"]


async def test_a_past_pick_names_the_release_its_list_came_from(
    client, session, users
) -> None:
    """The card says which release it shows when the pick has no list of its own."""
    await _release(session, "codex", "0.157.1", age=9)
    key = await _codex_key_via_api(client, users)
    await seed_cli_listing(
        session, key, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )

    read = await client.get(
        "/agents",
        params={"agent": "codex", "version": "0.157.1"},
        headers=as_user(users["contributor"]),
    )

    assert read.status_code == 200, read.text
    catalog = read.json()["items"][0]["model_catalog"]
    assert catalog["freshness"] == "fresh"
    assert catalog["listed_release"] == "0.159.3"


async def test_claudes_unversioned_list_names_no_release(
    client, session, users
) -> None:
    """Claude's one list is not per release, so the card names none."""
    response = await client.post(
        "/settings/credentials",
        json={
            "provider": "anthropic",
            "kind": "api_key",
            "label": "claude_key",
            "secret": "sk-ant-api03-" + "Q4mZ7pL" * 12,
        },
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 201, response.text
    await seed_cli_listing(
        session,
        response.json()["credential_id"],
        harness="claude-code",
        version="*",
        slugs=["claude-sonnet-5-5"],
    )

    read = await client.get(
        "/agents",
        params={"agent": "claude-code"},
        headers=as_user(users["contributor"]),
    )

    assert read.status_code == 200, read.text
    catalog = read.json()["items"][0]["model_catalog"]
    assert catalog["freshness"] == "fresh"
    assert "listed_release" not in catalog


@pytest.mark.parametrize("keys", [1, 2])
@pytest.mark.parametrize("version", ["9.9.9", "../x"])
async def test_the_per_agent_read_refuses_an_uncataloged_version(
    client, session, users, version: str, keys: int
) -> None:
    """The per agent read refuses an uncataloged version, also when several keys and
    no default leave the read deriving no list (#1784)."""
    await _release(session, "codex", "0.159.3", age=1)
    for index in range(keys):
        await _codex_key_via_api(client, users, index)

    response = await client.get(
        "/agents",
        params={"agent": "codex", "version": version},
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text
    assert await _requests(session, users["contributor"], "codex") == []


async def test_a_version_without_an_agent_is_refused(client, users) -> None:
    """A version without an agent is refused."""
    response = await client.get(
        "/agents",
        params={"version": "0.159.3"},
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text


async def test_refresh_re_requests_that_sign_ins_lists_only(
    client, session, users
) -> None:
    """Refresh re requests that sign ins lists only."""
    mine = await _codex_key_via_api(client, users)
    other = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "oauth_subscription",
            "label": "other_sign_in",
            "secret": '{"tokens": {"access_token": "a.b.c", "refresh_token": "rt_x"}}',
        },
        headers=as_user(users["contributor"]),
    )
    assert other.status_code == 201, other.text
    for version in ("0.157.1", "0.159.3"):  # 0.159.3 listed last, so newest
        await seed_cli_listing(
            session, mine, harness="codex", version=version, slugs=["gpt-6.1-sol"]
        )
    await seed_cli_listing(
        session,
        other.json()["credential_id"],
        harness="codex",
        version="0.159.3",
        slugs=["gpt-6.1-sol"],
    )

    response = await client.post(
        f"/settings/credentials/{mine}/models/refresh",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    # One listing of the baked CLI re-lists every version this sign-in holds.
    assert response.json()["requested"] == [{"harness": "codex", "version": "0.159.3"}]
    pending = await _requests(session, users["contributor"], "codex")
    assert [(r["credential_id"], r["version"]) for r in pending] == [(mine, "0.159.3")]


async def test_refresh_of_an_unknown_sign_in_is_not_found(client, users) -> None:
    """A credential id nobody registered is a 404, never an empty refresh."""
    response = await client.post(
        "/settings/credentials/00000000-0000-4000-8000-000000000000/models/refresh",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 404, response.text


async def test_refresh_shares_the_principal_listing_window(client, users, monkeypatch):
    """Repeated refreshes cannot bypass the existing per-principal admission window."""
    from collections import OrderedDict

    from ge_api.routers import settings as settings_router

    monkeypatch.setattr(settings_router, "_LISTING_RECENT", OrderedDict())
    monkeypatch.setattr(settings_router, "_LISTING_WINDOW_LIMIT", 1)
    mine = await _codex_key_via_api(client, users)
    path = f"/settings/credentials/{mine}/models/refresh"
    headers = as_user(users["contributor"])
    assert (await client.post(path, headers=headers)).status_code == 200
    response = await client.post(path, headers=headers)
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0


async def test_refresh_of_a_sign_in_with_no_list_queues_nothing(
    client, session, users
) -> None:
    """With no stored list, the read already queued its listing; refresh adds none."""
    mine = await _codex_key_via_api(client, users)

    response = await client.post(
        f"/settings/credentials/{mine}/models/refresh",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"requested": []}
    assert await _requests(session, users["contributor"], "codex") == []


async def test_refresh_of_another_users_sign_in_is_refused(client, users) -> None:
    """Refresh of another users sign in is refused."""
    mine = await _codex_key_via_api(client, users)

    response = await client.post(
        f"/settings/credentials/{mine}/models/refresh",
        headers=as_user(users["admin"]),
    )

    assert response.status_code == 403, response.text
