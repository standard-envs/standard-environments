"""Readers of `user_cli_models` (plan U7): a sign-in's group list at one version, as
the `ModelCatalog` every launcher and admission path reads; no read asks to list."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import HarnessReleaseRow
from ge_api.services.credentials import register_credential
from ge_api.services.model_catalogs import ListingVersionRefused, user_listed_catalog
from ge_api.services.user_cli_models import (
    LISTING_TIMED_OUT,
    claim_listings,
    read_listing,
    request_listing,
    request_sign_in_listings,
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


async def _codex_key(session, secret_store, users, index: int = 0):
    """Register one of the contributor's OpenAI API keys; every one joins the same
    codex group."""
    return await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        secret="sk-proj-" + ("Q4mZ7pL" if index == 0 else f"Q{index:02d}mZ7p") * 7,
        salt="listing-readers",
        label="codex_key" if index == 0 else f"codex_key_{index}",
    )


async def _asks(
    session: AsyncSession, user_id: str, harness: str
) -> list[tuple[str, list[str], str]]:
    """Each listing request queued for this user's `harness`: its group, the sign-ins
    it was asked through, and the version it lists."""
    row = await read_listing(session, user_id=user_id, harness=harness)
    requested = [] if row is None else row.requested
    return [(r["kind"], r["asked"], r["version"]) for r in requested]


async def _refresh(session: AsyncSession, credential) -> None:
    """Ask as Settings' Refresh models does: queue each of its groups through it."""
    await request_sign_in_listings(
        session,
        user_id=credential.user_id,
        credential_id=credential.credential_id,
        provider=credential.provider,
        kind=credential.kind,
    )


async def _age_entries(
    session: AsyncSession, user_id: str, harness: str, *, age: timedelta
) -> None:
    """Move every stored entry of `harness` back by `age`."""
    row = await read_listing(session, user_id=user_id, harness=harness)
    assert row is not None
    aged = (datetime.now(UTC) - age).isoformat()
    row.versions = {
        version: {kind: {**entry, "listed_at": aged} for kind, entry in groups.items()}
        for version, groups in row.versions.items()
    }
    await session.flush()


def test_the_three_cli_rows_read_user_listed_catalogs() -> None:
    """The three cli rows read user listed catalogs."""
    for provider_id in ("codex", "claude-code", "agy"):
        assert MODEL_PROVIDERS[provider_id].catalog_source is CatalogSource.USER_LISTED


async def test_a_group_with_no_list_reads_listing_and_a_read_asks_for_none(
    session, secret_store, users
) -> None:
    """AE1: registering the key queued its group's listing, so every read says
    `listing` and none asks again (2026-11-17)."""
    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)
    queued = await _asks(session, users["contributor"], "codex")

    first = await user_listed_catalog(session, CODEX, credential, version="0.157.1")
    second = await user_listed_catalog(session, CODEX, credential, version="0.157.1")

    for catalog in (first, second):
        assert catalog.freshness is CatalogFreshness.UNAVAILABLE
        assert catalog.reason is CatalogUnavailableReason.LISTING
        assert catalog.models == ()
        assert catalog.credential_id == credential.credential_id
    assert queued == [("api_key", [str(credential.credential_id)], "0.157.1")]
    assert await _asks(session, users["contributor"], "codex") == queued


async def test_a_past_version_with_no_list_reads_the_newest_list(
    session, secret_store, users
) -> None:
    """Plan revision 2026-10-02: the VM lists only its baked CLI, so a past pick reads
    the group's newest list, labelled with the version it was listed at."""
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
    assert await _asks(session, users["contributor"], "codex") == []


async def test_a_past_version_reads_a_failed_newest_list_by_its_reason(
    session, secret_store, users
) -> None:
    """With no good list anywhere, the newest failure says why rather than waiting."""
    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)
    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.159.3",
        slugs=[],
        reason="provider_unavailable",
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.157.1")

    assert catalog.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    assert await _asks(session, users["contributor"], "codex") == []


async def test_a_stale_failure_at_the_pick_reads_the_newer_good_list(
    session, secret_store, users
) -> None:
    """Review L4 #1: a timed-out listing at the pick never hides a later good list."""
    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)
    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.157.1",
        slugs=[],
        reason=LISTING_TIMED_OUT,
    )
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.157.1")

    assert catalog.freshness is CatalogFreshness.FRESH
    assert catalog.endpoint == "codex 0.159.3"
    assert [m.provider_model_id for m in catalog.models] == ["gpt-6.1-sol"]


@pytest.mark.parametrize("reason", [None, "invalid_response", "credential_unusable"])
async def test_no_read_asks_for_a_listing_however_old_the_list(
    session, secret_store, users, reason: str | None
) -> None:
    """2026-11-17 (Dave: "so it doesn't do it every time"): a list, good or failed, is
    listed again on Refresh, a new sign-in or a new CLI, never because it aged."""
    credential = await _codex_key(session, secret_store, users)
    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.159.3",
        slugs=[] if reason else ["gpt-6.1-sol"],
        reason=reason,
    )
    await _age_entries(session, users["contributor"], "codex", age=timedelta(days=30))

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    listed = CatalogFreshness.FRESH if reason is None else CatalogFreshness.UNAVAILABLE
    assert (catalog.freshness, catalog.reason) == (listed, reason)
    assert await _asks(session, users["contributor"], "codex") == []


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
    """Every attempt at the listing registration queued expired: the launch says so
    instead of asking to retry."""
    from ge_api.services.jobs import JobSubmissionRefused, _listed_for_admission

    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)
    for _ in range(6):
        await claim_listings(session, lease=timedelta(seconds=-1), limit=10)

    with pytest.raises(JobSubmissionRefused, match=r"\(listing_timed_out\)"):
        await _listed_for_admission(session, CODEX, credential, version="0.157.1")


@pytest.mark.parametrize("version", ["9.9.9", "../x", "0.157.1-alpha.1", ""])
async def test_a_version_the_catalog_does_not_hold_is_refused_unrequested(
    session, secret_store, users, version: str
) -> None:
    """A version the catalog does not hold is refused unrequested."""
    await _release(session, "codex", "0.157.1", age=5)
    credential = await _codex_key(session, secret_store, users)
    queued = await _asks(session, users["contributor"], "codex")

    with pytest.raises(ListingVersionRefused):
        await user_listed_catalog(session, CODEX, credential, version=version)

    assert await _asks(session, users["contributor"], "codex") == queued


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
    assert await _asks(session, users["contributor"], "codex") == []


async def test_a_new_release_with_no_list_reads_the_older_one(
    session, secret_store, users
) -> None:
    """A pick of a release with no list reads the newest one; the main VM's start
    pass, never the read, lists the release its CLI moved to."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=20)
    await _release(session, "codex", "0.161.0", age=15)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.161.0")

    assert catalog.listed_release == "0.159.3"
    assert await _asks(session, users["contributor"], "codex") == []


async def test_a_pick_with_its_own_list_reads_it_over_a_newer_one(
    session, secret_store, users
) -> None:
    """Review (2026-10-07): a past pick keeps reading the list taken at its release
    once a newer list for the group exists."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=20)
    await _release(session, "codex", "0.161.0", age=15)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await seed_cli_listing(
        session, credential, harness="codex", version="0.161.0", slugs=["gpt-6-astra"]
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    assert catalog.listed_release == "0.159.3"
    assert [m.provider_model_id for m in catalog.models] == ["gpt-6.1-sol"]


async def test_a_failed_relisting_keeps_serving_the_good_list(
    session, secret_store, users
) -> None:
    """Review (2026-10-07): a relisting that fails keeps the last good list readable
    instead of replacing it with its failure."""
    credential = await _codex_key(session, secret_store, users)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.159.3",
        slugs=[],
        reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE.value,
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    assert [m.harbor_model_name for m in catalog.models] == ["openai/gpt-6.1-sol"]
    assert await _asks(session, users["contributor"], "codex") == []


async def _new_release_queued(session, secret_store, users):
    """A good 0.159.3 list, and a listing of 0.161.0 queued as the start pass queues
    one once the main VM's CLI moved to that release."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=20)
    await _release(session, "codex", "0.161.0", age=15)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await request_listing(
        session,
        user_id=users["contributor"],
        harness="codex",
        kind=CredentialKind.API_KEY,
        version="0.161.0",
    )
    return credential


async def test_a_failed_listing_of_a_new_release_keeps_the_good_list(
    session, secret_store, users
) -> None:
    """Review (Gitar, Codex; PR 776): the failure lands under the new release, where
    no list stood, and must not hide the group's good list from the older one."""
    credential = await _new_release_queued(session, secret_store, users)
    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.161.0",
        slugs=[],
        reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE.value,
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.161.0")

    assert [m.harbor_model_name for m in catalog.models] == ["openai/gpt-6.1-sol"]
    assert await _asks(session, users["contributor"], "codex") == []


async def test_a_timed_out_listing_of_a_new_release_keeps_the_good_list(
    session, secret_store, users
) -> None:
    """Review (Gitar, PR 776): a listing whose leases all expire stamps the kept list,
    so the next read still serves it."""
    credential = await _new_release_queued(session, secret_store, users)
    for _ in range(6):
        await claim_listings(session, lease=timedelta(seconds=-1), limit=10)

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.161.0")

    assert [m.harbor_model_name for m in catalog.models] == ["openai/gpt-6.1-sol"]
    assert await _asks(session, users["contributor"], "codex") == []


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
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=[], reason=reason
    )

    catalog = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert catalog.reason == reason


async def test_a_failed_list_being_listed_again_reads_listing(
    session, secret_store, users
) -> None:
    """After Refresh the launcher waits on the list: a failure the main VM is listing
    again reads `listing` until the new entry lands."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=1)
    await seed_cli_listing(
        session,
        credential,
        harness="codex",
        version="0.159.3",
        slugs=[],
        reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE.value,
    )
    failed = await user_listed_catalog(session, CODEX, credential, version="0.159.3")

    await _refresh(session, credential)

    listing = await user_listed_catalog(session, CODEX, credential, version="0.159.3")
    assert failed.reason is CatalogUnavailableReason.PROVIDER_UNAVAILABLE
    assert listing.reason is CatalogUnavailableReason.LISTING


async def test_a_refused_key_reads_its_refusal_while_its_group_list_serves_the_other(
    session, secret_store, users
) -> None:
    """2026-11-17 (orchestrator): a refused sign-in reads `credential_unusable` on its
    own card, and `listing` while Refresh checks it, as the group's list serves."""
    await _release(session, "codex", "0.159.3", age=1)
    good = await _codex_key(session, secret_store, users)
    dead = await _codex_key(session, secret_store, users, index=1)
    await seed_cli_listing(
        session, good, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await seed_cli_listing(
        session,
        dead,
        harness="codex",
        version="0.159.3",
        slugs=[],
        reason="credential_unusable",
    )
    refused = await user_listed_catalog(session, CODEX, dead, version="0.159.3")
    served = await user_listed_catalog(session, CODEX, good, version="0.159.3")

    await _refresh(session, dead)

    checking = await user_listed_catalog(session, CODEX, dead, version="0.159.3")
    still = await user_listed_catalog(session, CODEX, good, version="0.159.3")
    assert refused.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert checking.reason is CatalogUnavailableReason.LISTING
    for catalog in (served, still):
        assert [m.provider_model_id for m in catalog.models] == ["gpt-6.1-sol"]


async def test_a_key_its_groups_refusal_never_named_reads_listing(
    session, secret_store, users
) -> None:
    """A migrated refusal applies only to the sign-in it names."""
    await _release(session, "codex", "0.159.3", age=1)
    refused = await _codex_key(session, secret_store, users)
    untried = await _codex_key(session, secret_store, users, index=1)
    await seed_cli_listing(
        session,
        refused,
        harness="codex",
        version="0.159.3",
        slugs=[],
        reason="credential_unusable",
    )

    own = await user_listed_catalog(session, CODEX, refused, version="0.159.3")
    other = await user_listed_catalog(session, CODEX, untried, version="0.159.3")

    assert own.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert other.reason is CatalogUnavailableReason.LISTING
    assert await _asks(session, users["contributor"], "codex") == []


# Review finding declined (PR 2342): this module's length is no defect. No repo rule
# limits a test module's lines, and this case uses the module's own helpers beside the
# cases it extends; a split is its own refactor, not part of a behaviour fix.
async def test_a_pending_legacy_refresh_marks_only_its_owning_group_as_listing(
    session, secret_store, users
) -> None:
    """A pre-upgrade request keyed by `credential_id` keeps its group in `listing`
    before the first claim, leaving other groups alone."""
    import copy
    import json
    from uuid import uuid4

    from ge_api.db.tables import UserCredential
    from ge_api.services.jobs import JobSubmissionRefused, _listed_for_admission

    await _release(session, "codex", "0.159.3", age=1)
    refused = await _codex_key(session, secret_store, users)
    sibling = await _codex_key(session, secret_store, users, index=1)
    other_group = UserCredential(
        credential_id=uuid4(),
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex_sub",
        secret_ref="file:codex_sub",
        fingerprint="codex_sub",
        hint="rt-…",
        is_default=False,
        created_at=datetime.now(UTC),
    )
    session.add(other_group)
    await session.flush()
    await seed_cli_listing(
        session,
        refused,
        harness="codex",
        version="0.159.3",
        slugs=[],
        reason="credential_unusable",
    )
    row = await read_listing(session, user_id=users["contributor"], harness="codex")
    assert row is not None
    unrelated = [
        {
            "credential_id": str(other_group.credential_id),
            "version": "0.159.3",
            "requested_at": "2026-11-18T12:00:00+00:00",
            "claimed_until": None,
            "attempts": 0,
        }
    ]
    row.requested = unrelated
    await session.flush()

    control = await user_listed_catalog(session, CODEX, refused, version="0.159.3")
    with pytest.raises(JobSubmissionRefused, match=r"\(credential_unusable\)"):
        await _listed_for_admission(session, CODEX, refused, version="0.159.3")
    assert control.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE

    # A pending legacy refresh for the owning group (here through a sibling key) marks
    # the refused sign-in's read and admission `listing` without mutating `requested`.
    for asked_id in (refused.credential_id, sibling.credential_id):
        pending = [
            *unrelated,
            {
                "credential_id": str(asked_id),
                "version": "0.159.3",
                "requested_at": "2026-11-18T12:01:00+00:00",
                "claimed_until": None,
                "attempts": 0,
            },
        ]
        row.requested = copy.deepcopy(pending)
        await session.flush()

        catalog = await user_listed_catalog(session, CODEX, refused, version="0.159.3")
        with pytest.raises(
            JobSubmissionRefused, match="are being listed on the main VM"
        ):
            await _listed_for_admission(session, CODEX, refused, version="0.159.3")
        reloaded = await read_listing(
            session, user_id=users["contributor"], harness="codex"
        )
        assert catalog.reason is CatalogUnavailableReason.LISTING
        assert json.loads(json.dumps(reloaded.requested)) == pending


async def test_with_no_release_cataloged_the_list_is_unsupported(
    session, secret_store, users
) -> None:
    """With no release cataloged the list is unsupported."""
    credential = await _codex_key(session, secret_store, users)

    catalog = await user_listed_catalog(session, CODEX, credential, version=None)

    assert catalog.reason is CatalogUnavailableReason.LISTING_UNSUPPORTED
    assert await _asks(session, users["contributor"], "codex") == []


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
    assert await _asks(session, users["contributor"], "claude-code") == []
    assert [m.provider_model_id for m in listed.models] == ["claude-sonnet-5-5"]


def test_no_catalog_service_holds_a_source_for_a_user_listed_row() -> None:
    """No API or laptop process can run a vendor CLI for a list: the three rows
    have no adapter, so a stray `service.catalog()` answers unavailable."""
    from ge_core.adapters.model_catalogs import build_model_catalog_service

    service = build_model_catalog_service(object(), secret_store=object())

    for provider_id in ("codex", "claude-code", "agy"):
        assert provider_id not in service._sources


@pytest.mark.parametrize(
    ("provider", "kind", "lists"),
    [
        (CredentialProvider.OPENAI, CredentialKind.API_KEY, True),
        (CredentialProvider.ANTIGRAVITY, CredentialKind.OAUTH_SUBSCRIPTION, True),
        (CredentialProvider.DEEPSEEK, CredentialKind.API_KEY, True),
        (CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY, False),
        (CredentialProvider.OPENROUTER, CredentialKind.API_KEY, False),
    ],
)
def test_settings_offers_refresh_models_only_on_a_key_a_cli_lists_with(
    provider: CredentialProvider, kind: CredentialKind, lists: bool
) -> None:
    """Settings shows Refresh models from this flag; a key no row lists models with,
    like an admin key or an OpenRouter key, has no per-key list."""
    from uuid import uuid4

    from ge_api.db.tables import UserCredential
    from ge_api.routers.settings import _read

    credential = UserCredential(
        credential_id=uuid4(),
        user_id="reader",
        provider=provider,
        kind=kind,
        label="key",
        secret_ref="file:0",
        fingerprint="0",
        hint="sk-…",
        is_default=False,
        created_at=datetime.now(UTC),
    )

    assert _read(credential).lists_models is lists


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


async def test_three_keys_queue_one_listing_and_a_card_read_asks_for_none(
    client, session, users
) -> None:
    """2026-11-17 (Dave: "I can have four OpenAI keys. I don't need to query it four
    times"): three keys queue one listing of their group, and reads add none (#1784)."""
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
    assert await _asks(session, users["contributor"], "codex") == [
        ("api_key", ids, "0.159.3")
    ]


async def test_the_per_agent_read_of_an_unlisted_pick_asks_for_nothing(
    client, session, users
) -> None:
    """AE1 at the route: a picked version with no list reads `listing`; the one
    request is registration's, at the newest release, which the main VM lists."""
    await _release(session, "codex", "0.159.3", age=1)
    await _release(session, "codex", "0.157.1", age=9)
    key = await _codex_key_via_api(client, users)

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
    assert await _asks(session, users["contributor"], "codex") == [
        ("api_key", [key], "0.159.3")
    ]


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
    queued = await _asks(session, users["contributor"], "codex")

    response = await client.get(
        "/agents",
        params={"agent": "codex", "version": version},
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text
    assert await _asks(session, users["contributor"], "codex") == queued


async def test_a_version_without_an_agent_is_refused(client, users) -> None:
    """A version without an agent is refused."""
    response = await client.get(
        "/agents",
        params={"version": "0.159.3"},
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422, response.text


async def test_refresh_lists_again_only_the_group_its_sign_in_belongs_to(
    client, session, users
) -> None:
    """Refresh queues the key's group, asked through it; the same provider's
    subscription group keeps its list unqueued."""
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
    for version in ("0.157.1", "0.159.3"):  # 0.159.3 cataloged last, so newest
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
    # One listing of the baked CLI lists the group again for every version it holds.
    assert response.json()["requested"] == [
        {"harness": "codex", "version": "0.159.3"},
        {"harness": "openai", "version": "*"},
    ]
    assert await _asks(session, users["contributor"], "codex") == [
        ("api_key", [mine], "0.159.3")
    ]


async def test_refresh_names_the_release_its_group_last_listed_at(
    client, session, users
) -> None:
    """The launcher card waits on the release its list came from, so Refresh names
    the group's newest list, as main named the sign-in's, not a newer release."""
    await _release(session, "codex", "0.159.3", age=20)
    await _release(session, "codex", "0.161.0", age=1)
    mine = await _codex_key_via_api(client, users)
    await seed_cli_listing(
        session, mine, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )

    response = await client.post(
        f"/settings/credentials/{mine}/models/refresh",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.json()["requested"] == [
        {"harness": "codex", "version": "0.159.3"},
        {"harness": "openai", "version": "*"},
    ]
    assert await _asks(session, users["contributor"], "codex") == [
        ("api_key", [mine], "0.159.3")
    ]


async def test_refresh_of_an_unknown_sign_in_is_not_found(client, users) -> None:
    """A credential id nobody registered is a 404, never an empty refresh."""
    response = await client.post(
        "/settings/credentials/00000000-0000-4000-8000-000000000000/models/refresh",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 404, response.text


async def test_31_refreshes_in_a_minute_queue_one_request(client, session, users):
    """41: no window refuses a refresh; the stored queue keeps one waiting request per
    group however often it is clicked. Red before: the 31st in a minute was a 429."""
    mine = await _codex_key_via_api(client, users)
    await _release(session, "codex", "0.159.3", age=1)
    path = f"/settings/credentials/{mine}/models/refresh"
    headers = as_user(users["contributor"])

    statuses = [
        (await client.post(path, headers=headers)).status_code for _ in range(31)
    ]

    assert statuses == [200] * 31
    assert await _asks(session, users["contributor"], "codex") == [
        ("api_key", [mine], "0.159.3")
    ]


async def test_refresh_of_a_sign_in_with_no_list_queues_its_group(
    client, session, users
) -> None:
    """A key added before any codex release was cataloged has no list and no request;
    its Refresh queues its group, asked through it."""
    mine = await _codex_key_via_api(client, users)
    await _release(session, "codex", "0.159.3", age=1)
    before = await _asks(session, users["contributor"], "codex")

    response = await client.post(
        f"/settings/credentials/{mine}/models/refresh",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "requested": [
            {"harness": "codex", "version": "0.159.3"},
            {"harness": "openai", "version": "*"},
        ]
    }
    assert before == []
    assert await _asks(session, users["contributor"], "codex") == [
        ("api_key", [mine], "0.159.3")
    ]


async def test_refresh_of_a_revoked_sign_in_asks_for_nothing(
    client, session, users
) -> None:
    """A revoked key belongs to no group any more, so its Refresh queues nothing."""
    await _release(session, "codex", "0.159.3", age=1)
    mine = await _codex_key_via_api(client, users)
    headers = as_user(users["contributor"])
    assert await _asks(session, users["contributor"], "openai") == [
        ("api_key", [mine], "*")
    ]
    revoked = await client.delete(f"/settings/credentials/{mine}", headers=headers)
    assert revoked.status_code == 200, revoked.text

    response = await client.post(
        f"/settings/credentials/{mine}/models/refresh", headers=headers
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"requested": []}
    assert await _asks(session, users["contributor"], "codex") == []
    assert await _asks(session, users["contributor"], "openai") == []


async def test_refresh_of_another_users_sign_in_is_refused(client, users) -> None:
    """Refresh of another users sign in is refused."""
    mine = await _codex_key_via_api(client, users)

    response = await client.post(
        f"/settings/credentials/{mine}/models/refresh",
        headers=as_user(users["admin"]),
    )

    assert response.status_code == 403, response.text


async def test_adding_an_api_key_queues_its_unversioned_group_and_stores_its_list(
    session, secret_store, users
) -> None:
    """An API key joins its direct API row's `*` group alongside any CLI group,
    and a list recorded for that group is stored at version `*`."""
    from ge_api.services.user_cli_models import listing_groups

    assert [
        row.id
        for row in listing_groups(CredentialProvider.OPENAI, CredentialKind.API_KEY)
    ] == ["codex", "openai"]
    assert listing_groups(CredentialProvider.OPENROUTER, CredentialKind.API_KEY) == ()
    credential = await _codex_key(session, secret_store, users)

    assert await _asks(session, users["contributor"], "openai") == [
        ("api_key", [str(credential.credential_id)], "*")
    ]
    await seed_cli_listing(
        session, credential, harness="openai", version="*", slugs=["gpt-5.4"]
    )
    stored = await user_listed_catalog(
        session, MODEL_PROVIDERS["openai"], credential, version=None
    )
    assert stored.freshness is CatalogFreshness.FRESH
    assert [m.provider_model_id for m in stored.models] == ["gpt-5.4"]
    assert stored.listed_release is None


async def test_registering_or_replacing_a_gateway_key_stores_its_validated_list_once(
    client, api_app, session, users, monkeypatch
) -> None:
    """A gateway-only key's registration check stores its group's list at `*` and
    queues no request, so the sweep never lists the key a second time."""
    import dataclasses
    import json
    from decimal import Decimal
    from pathlib import Path
    from uuid import UUID

    import httpx

    from ge_api.db.tables import UserCredential
    from ge_api.services.credentials import validate_credential_material

    body = (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
    ).read_bytes()
    ci_body = json.dumps(
        {
            "pricing_version": "2026-11-19",
            "pricing_checked_at": datetime.now(UTC).isoformat(),
            "data": [
                {
                    "id": "claude-sonnet-5-5",
                    "provider": "Anthropic",
                    "type": "text",
                    "endpoint": "/v1/chat/completions",
                    "context_length": 200_000,
                    "capabilities": {"streaming": True},
                    "pricing": {
                        "currency": "USD",
                        "input_per_million": "3.00",
                        "output_per_million": "15.00",
                    },
                }
            ],
        }
    ).encode()
    calls: list[str] = []
    transport = httpx.MockTransport(
        lambda req: (
            calls.append(str(req.url))
            or httpx.Response(
                200,
                content=ci_body if "cheaperinference" in str(req.url) else body,
            )
        )
    )

    async def validate_with_mock_http(provider, kind, secret, store):
        """Run the real `validate_credential_material` over the mocked HTTP client."""
        async with httpx.AsyncClient(transport=transport) as http:
            return await validate_credential_material(
                provider, kind, secret, store, http=http
            )

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", validate_with_mock_http
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
    )
    headers = as_user(users["contributor"])

    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "deepseek",
            "kind": "api_key",
            "label": "deepseek_once",
            "secret": "sk-deepseek-" + "F1rstK3y" * 5,
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    credential_id = UUID(created.json()["credential_id"])
    assert len(calls) == 1
    assert await _asks(session, users["contributor"], "deepseek") == []
    credential = await session.get(UserCredential, credential_id)
    assert credential is not None
    stored = await user_listed_catalog(
        session, MODEL_PROVIDERS["deepseek"], credential, version=None
    )
    assert [m.provider_model_id for m in stored.models] == [
        "deepseek-flash",
        "deepseek-v4-pro",
    ]
    assert stored.models[0].price is not None
    assert stored.models[0].price.input_usd_per_token == Decimal("0.30") / 1_000_000

    await request_listing(
        session,
        user_id=users["contributor"],
        harness="deepseek",
        kind=CredentialKind.API_KEY,
        version="*",
        asked=credential_id,
    )
    await session.commit()
    replaced = await client.patch(
        f"/settings/credentials/{credential_id}",
        json={"secret": "sk-deepseek-" + "S3condKy" * 5},
        headers=headers,
    )
    assert replaced.status_code == 200, replaced.text
    assert len(calls) == 2
    assert await _asks(session, users["contributor"], "deepseek") == []

    ci_secret = "sk-ci-" + "Ch3ap3rK" * 5
    conflict = await client.post(
        "/settings/credentials",
        json={
            "provider": "cheaperinference",
            "kind": "api_key",
            "label": "deepseek_once",
            "secret": ci_secret,
        },
        headers=headers,
    )
    assert conflict.status_code == 409, conflict.text
    retried = await client.post(
        "/settings/credentials",
        json={
            "provider": "cheaperinference",
            "kind": "api_key",
            "label": "ci_once",
            "secret": ci_secret,
        },
        headers=headers,
    )
    assert retried.status_code == 201, retried.text
    assert await _asks(session, users["contributor"], "cheaperinference") == []
    ci_cred = await session.get(UserCredential, UUID(retried.json()["credential_id"]))
    assert ci_cred is not None
    ci_stored = await user_listed_catalog(
        session, MODEL_PROVIDERS["cheaperinference"], ci_cred, version=None
    )
    assert [m.provider_model_id for m in ci_stored.models] == ["claude-sonnet-5-5"]
    assert ci_stored.models[0].vendor == "Anthropic"
    assert ci_stored.models[0].price is not None
    assert ci_stored.models[0].price.input_usd_per_token == Decimal("3.00") / 1_000_000


async def _agy_sign_in(session, secret_store, users):
    """Register the contributor's Antigravity sign-in."""
    import json

    token = {
        "access_token": "placeholder-not-a-real-access-token",
        "refresh_token": "placeholder-not-a-real-refresh-token",
        "scope": "https://www.googleapis.com/auth/cloud-platform openid",
        "token_type": "Bearer",
    }
    return await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTIGRAVITY,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=json.dumps(token),
        salt="listing-readers",
        label="agy_1",
    )


async def test_a_pinned_agy_release_reads_the_current_list_beside_its_own(
    session, secret_store, users
) -> None:
    """2026-11-28: a round pinned to agy 1.5.5 ran Carbon, which 1.5.5's stored list
    lacks; agy's account sets its models, so roster and admission add the current."""
    from ge_api.services.jobs import _listed_for_admission

    agy = MODEL_PROVIDERS["agy"]
    credential = await _agy_sign_in(session, secret_store, users)
    await _release(session, "antigravity-cli", "1.5.5", age=17)
    await _release(session, "antigravity-cli", "1.5.19", age=1)
    await seed_cli_listing(
        session,
        credential,
        harness="antigravity-cli",
        version="1.5.5",
        slugs=[("gemini-4-argon", ["medium", "high"])],
    )
    await seed_cli_listing(
        session,
        credential,
        harness="antigravity-cli",
        version="1.5.19",
        slugs=[
            ("gemini-4-carbon", ["low", "medium", "high"]),
            ("gemini-4-argon", ["low", "medium", "high"]),
        ],
    )

    roster = await user_listed_catalog(session, agy, credential, version="1.5.5")
    admitted = await _listed_for_admission(session, agy, credential, version="1.5.5")

    for catalog in (roster, admitted):
        assert catalog.listed_release == "1.5.5"
        assert {m.harbor_model_name: m.efforts for m in catalog.models} == {
            "antigravity/gemini-4-argon": ("medium", "high", "low"),
            "antigravity/gemini-4-carbon": ("low", "medium", "high"),
        }


@pytest.mark.parametrize("reason", ["invalid_response", LISTING_TIMED_OUT])
async def test_a_failed_agy_relist_keeps_the_current_list_a_pinned_read_adds(
    session, secret_store, users, reason: str
) -> None:
    """A failed relist of agy's current release hides none of its listed models from a
    pinned read: the roster and admission still add them."""
    from ge_api.services.jobs import _listed_for_admission

    agy = MODEL_PROVIDERS["agy"]
    credential = await _agy_sign_in(session, secret_store, users)
    await _release(session, "antigravity-cli", "1.5.5", age=17)
    await _release(session, "antigravity-cli", "1.5.19", age=1)
    await seed_cli_listing(
        session,
        credential,
        harness="antigravity-cli",
        version="1.5.5",
        slugs=[("gemini-4-argon", ["medium", "high"])],
    )
    await seed_cli_listing(
        session,
        credential,
        harness="antigravity-cli",
        version="1.5.19",
        slugs=[("gemini-4-carbon", ["low", "high"])],
    )
    await seed_cli_listing(
        session,
        credential,
        harness="antigravity-cli",
        version="1.5.19",
        slugs=[],
        reason=reason,
    )

    roster = await user_listed_catalog(session, agy, credential, version="1.5.5")
    admitted = await _listed_for_admission(session, agy, credential, version="1.5.5")

    for catalog in (roster, admitted):
        assert (catalog.freshness, catalog.listed_release) == (
            CatalogFreshness.FRESH,
            "1.5.5",
        )
        assert {m.harbor_model_name: m.efforts for m in catalog.models} == {
            "antigravity/gemini-4-argon": ("medium", "high"),
            "antigravity/gemini-4-carbon": ("low", "high"),
        }


async def test_a_release_pinned_cli_admits_only_its_pinned_list(
    session, secret_store, users
) -> None:
    """Codex lists per release, so a pinned past release admits none of a newer list."""
    from ge_api.services.jobs import _listed_for_admission

    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=20)
    await _release(session, "codex", "0.161.0", age=15)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await seed_cli_listing(
        session, credential, harness="codex", version="0.161.0", slugs=["gpt-6-astra"]
    )

    catalog = await _listed_for_admission(session, CODEX, credential, version="0.159.3")

    assert [m.provider_model_id for m in catalog.models] == ["gpt-6.1-sol"]
