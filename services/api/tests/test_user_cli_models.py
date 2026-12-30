"""`user_cli_models`: one owned row per user per CLI, holding each listed version's
models per credential kind and the listings still requested (plan U4, KTD1/KTD2)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import User, UserCliModels
from ge_api.services import credentials
from ge_api.services import user_cli_models as service
from ge_api.services.user_cli_models import (
    ListingClaim,
    ListingGroup,
    _checked,
    _entry,
    asks_for,
    bound_catalog_fields,
    group_entries,
    group_key,
    last_attempt,
    last_listed_with,
    legacy_request_sign_ins,
    listing_groups,
    listing_sign_in,
    record_listing,
    request_covers,
    request_listing,
    unusable_sign_ins,
)
from ge_core.cli_listing import model_to_json
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role
from ge_core.ports.model_gateway import CatalogModel

A = UUID("51d63db1-0000-4000-8000-00000000000a")
B = UUID("692658b7-0000-4000-8000-00000000000b")
#: A user's codex subscriptions and codex API keys are two groups, each with its own
#: list and request on the one codex row.
SUB = CredentialKind.OAUTH_SUBSCRIPTION
KEY = CredentialKind.API_KEY
_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultra"]
#: The first two rows of `codex-debug-models-0.159.2.json` as the sweep stores them
#: (`ge_core.cli_listing.model_to_json` over the codex parser's output).
MODELS = [
    {
        "id": "gpt-6.1-sol",
        "harbor_model_name": "openai/gpt-6.1-sol",
        "display_name": "GPT-6.1-Sol",
        "efforts": _EFFORTS,
        "default_effort": "low",
    },
    {
        "id": "gpt-6-astra",
        "harbor_model_name": "openai/gpt-6-astra",
        "display_name": "GPT-6-Astra",
        "efforts": _EFFORTS,
        "default_effort": "medium",
    },
]


async def _user(session: AsyncSession, user_id: str = "lister") -> str:
    """Insert a contributor and return its id."""
    session.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
    await session.flush()
    return user_id


async def _record(
    session: AsyncSession,
    *,
    user_id: str,
    kind: CredentialKind = SUB,
    sign_in: UUID = A,
    version: str = "0.159.3",
    models: list[dict] | None = None,
    reason: str | None = None,
    claim: ListingClaim | None = None,
) -> None:
    """Record `sign_in`'s listing of the `kind` group as the sweep does: a good list
    names its lister, and a refusal marks the sign-in unusable."""
    await record_listing(
        session,
        group=claim or ListingGroup(user_id=user_id, harness="codex", kind=kind),
        version=version,
        models=MODELS if models is None else models,
        reason=reason,
        reported_version=version,
        listed_with=sign_in if reason is None else None,
        refused=[sign_in] if reason == "credential_unusable" else [],
    )


async def _ask(
    session: AsyncSession,
    *,
    user_id: str,
    kind: CredentialKind = SUB,
    asked: UUID = A,
    harness: str = "codex",
    version: str = "0.159.3",
) -> bool:
    """Ask for a listing of the user's `kind` group through `asked`."""
    return await request_listing(
        session,
        user_id=user_id,
        harness=harness,
        kind=kind,
        version=version,
        asked=asked,
    )


def _asks(row: UserCliModels) -> list[tuple[str, list[str]]]:
    """Each request's group and the sign-ins it was asked through, in queue order."""
    return [(request["kind"], request["asked"]) for request in row.requested]


def test_anthropic_listing_groups_follow_harness_lock_order() -> None:
    """A refresh takes the same ordered group locks as revocation and startup."""
    rows = listing_groups(CredentialProvider.ANTHROPIC, KEY)
    assert [row.harness or row.id for row in rows] == ["anthropic", "claude-code"]


@pytest.mark.parametrize(
    ("provider", "kind", "harnesses"),
    [
        (CredentialProvider.OPENAI, SUB, ["codex"]),
        (CredentialProvider.OPENAI, KEY, ["codex", "openai"]),
        (CredentialProvider.XAI, KEY, []),
        (CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY, []),
    ],
)
def test_a_sign_in_joins_only_the_listing_rows_that_take_its_kind(
    provider: CredentialProvider, kind: CredentialKind, harnesses: list[str]
) -> None:
    """A subscription is not in the direct API row; a kind no row takes is in none."""
    rows = listing_groups(provider, kind)
    assert [row.harness or row.id for row in rows] == harnesses


def _group(
    kind: CredentialKind = SUB,
    sign_in: UUID | None = None,
    harness: str = "codex",
) -> ListingGroup:
    """One made-up user's group, shared by kind unless `sign_in` names its key."""
    return ListingGroup(user_id="lister", harness=harness, kind=kind, sign_in=sign_in)


def _stored(
    *,
    listed_at: str,
    models: list[dict[str, str]] | None = None,
    unusable: list[str] | None = None,
    checked_at: str | None = None,
    listed_with: str | None = None,
) -> dict[str, object]:
    """One listing as `_entry` stores it, stamped by `_checked` when tried again."""
    held = [] if models is None else models
    refused = () if unusable is None else tuple(unusable)
    entry = _entry(
        models=held,
        reason=None if held else "credential_unusable",
        reported_version=None,
        listed_at=datetime.fromisoformat(listed_at),
        listed_with=listed_with,
        unusable=refused,
    )
    if checked_at is None:
        return entry
    return _checked(entry, datetime.fromisoformat(checked_at), "0.1", refused)


_GOOD = [{"id": "made-up"}]
_EARLY = "2026-12-02T12:00:00+00:00"
_LATER = "2026-12-03T12:00:00+00:00"
_NEWEST = "2026-12-04T12:00:00+00:00"


def test_a_shared_cli_lists_without_its_sign_in() -> None:
    """Codex keeps one list per kind, so the sign-in is not part of the group."""
    assert listing_sign_in("codex", A) is None


def test_a_per_key_cli_lists_that_sign_in() -> None:
    """muse-code keeps a list per key, so the group is that sign-in."""
    assert listing_sign_in("muse-code", A) == A


def test_an_unknown_harness_lists_no_sign_in() -> None:
    """A harness with no listing row has nothing to key a list by."""
    assert listing_sign_in("no-such-cli", A) is None


@pytest.mark.parametrize(("sign_in", "key"), [(None, SUB.value), (A, str(A))])
def test_a_groups_key_is_the_kind_or_its_one_sign_in(
    sign_in: UUID | None, key: str
) -> None:
    """A shared list is stored under the kind; a per-key list under that key."""
    assert group_key(SUB, sign_in) == key


def test_bound_fields_follow_the_providers_bindings() -> None:
    """grok-build's two launch options are the fields one listing covers."""
    assert bound_catalog_fields("grok-build") == ("efforts", "context_windows")


def test_an_unknown_harness_binds_no_catalog_field() -> None:
    """A harness with no listing row binds nothing, so no backfill is armed."""
    assert bound_catalog_fields("no-such-cli") == ()


def test_a_kind_keeps_only_versions_that_stored_it() -> None:
    """A credential-id key from an older release is not this kind's list."""
    own = _stored(listed_at=_EARLY, models=_GOOD)
    versions = {
        "0.1": {SUB.value: own},
        "0.2": {KEY.value: _stored(listed_at=_LATER, models=_GOOD)},
        str(A): {str(A): _stored(listed_at=_NEWEST, models=_GOOD)},
    }
    assert group_entries(versions, SUB.value) == {"0.1": own}


def test_the_newest_try_names_the_unusable_sign_ins() -> None:
    """A later check beats a list that was stored more recently."""
    versions = {
        "0.1": {
            SUB.value: _stored(
                listed_at=_EARLY,
                models=_GOOD,
                unusable=[str(A)],
                checked_at=_NEWEST,
            )
        },
        "0.2": {SUB.value: _stored(listed_at=_LATER, unusable=[str(B)])},
    }
    assert unusable_sign_ins(versions, SUB.value) == frozenset({str(A)})


def test_a_group_with_no_entry_has_no_unusable_sign_in() -> None:
    """Nothing tried means no sign-in is refused."""
    assert unusable_sign_ins({}, SUB.value) == frozenset()


async def test_listing_refusal_withdraws_the_viewers_cards_once(monkeypatch) -> None:
    """A newly refused sign-in invalidates cards before the rebuild can start."""
    row = UserCliModels(user_id="lister", harness="codex", versions={}, requested=[])
    session = AsyncMock(spec=AsyncSession)
    monkeypatch.setattr(service, "_locked_row", AsyncMock(return_value=row))
    monkeypatch.setattr(
        service, "database_now", AsyncMock(return_value=datetime.now(UTC))
    )

    await _record(session, user_id="lister", reason="credential_unusable", models=[])
    await _record(session, user_id="lister", reason="credential_unusable", models=[])

    assert unusable_sign_ins(row.versions, SUB.value) == {str(A)}
    assert session.execute.await_count == 1
    (mark,) = session.execute.await_args_list
    statement = mark.args[0]
    assert statement.selected_columns[0].name == "agent_verdict_mark"
    assert list(statement.compile().params.values()) == ["lister"]


def test_the_newest_good_list_names_who_listed_it() -> None:
    """A later failed try does not replace the newest list that has models."""
    versions = {
        "0.1": {SUB.value: _stored(listed_at=_EARLY, models=_GOOD, listed_with=str(A))},
        "0.2": {SUB.value: _stored(listed_at=_LATER, listed_with=str(B))},
    }
    assert last_listed_with(versions, SUB.value) == str(A)


def test_a_group_with_no_good_list_names_no_lister() -> None:
    """A group whose tries all failed was listed by nobody."""
    versions = {"0.1": {SUB.value: _stored(listed_at=_EARLY, listed_with=str(A))}}
    assert last_listed_with(versions, SUB.value) is None


@pytest.mark.parametrize(
    ("checked_at", "tried"),
    [(None, _EARLY), (_NEWEST, _NEWEST)],
)
def test_an_entry_was_tried_at_its_latest_stamp(
    checked_at: str | None, tried: str
) -> None:
    """A kept list was last tried when it was checked, else when it was stored."""
    entry = _stored(listed_at=_EARLY, models=_GOOD, checked_at=checked_at)
    assert last_attempt(entry) == datetime.fromisoformat(tried)


def test_a_request_asks_only_for_its_kind_and_key() -> None:
    """The request names this group's kind and, for a per-key row, its key."""
    request = {"kind": KEY.value, "sign_in": str(A)}
    assert asks_for(request, _group(KEY, A, "muse-code")) is True


def test_a_shared_request_asks_for_the_shared_group() -> None:
    """A kind request with no sign-in asks for that kind's one shared group."""
    request = {"kind": SUB.value}
    group = _group(SUB)
    assert asks_for(request, group) is True
    assert request_covers(request, group) is True


def test_a_request_for_another_key_does_not_ask_for_this_group() -> None:
    """A different key of the same kind is a different group."""
    request = {"kind": KEY.value, "sign_in": str(B)}
    assert asks_for(request, _group(KEY, A, "muse-code")) is False


def test_a_request_covers_the_group_it_asks_for() -> None:
    """Asking for the group covers it even when the ask list is still empty."""
    request = {"kind": KEY.value, "sign_in": str(A), "asked": []}
    assert request_covers(request, _group(KEY, A, "muse-code")) is True


def test_an_old_request_covers_its_key() -> None:
    """A pre-upgrade request names the key and has no kind."""
    request = {"credential_id": str(A)}
    assert request_covers(request, _group(KEY, A, "muse-code")) is True


def test_a_typed_request_does_not_cover_a_different_kind() -> None:
    """A kind on the old credential id keeps it from matching a different group."""
    request = {"credential_id": str(A), "kind": SUB.value, "asked": []}
    assert request_covers(request, _group(KEY, A, "muse-code")) is False


def test_a_kind_request_covers_a_key_it_named() -> None:
    """A kind-wide request covers a key it listed under asked."""
    request = {"kind": KEY.value, "sign_in": str(B), "asked": [str(A)]}
    assert request_covers(request, _group(KEY, A, "muse-code")) is True


def test_an_unsplit_request_covers_every_key_of_its_kind() -> None:
    """A kind request with no key and an empty ask list still covers each key."""
    request = {"kind": KEY.value, "sign_in": None, "asked": []}
    assert request_covers(request, _group(KEY, A, "muse-code")) is True


def test_a_split_request_skips_a_key_it_did_not_name() -> None:
    """A request already pinned to another key does not cover this one."""
    request = {"kind": KEY.value, "sign_in": str(B), "asked": [str(B)]}
    assert request_covers(request, _group(KEY, A, "muse-code")) is False


def test_a_shared_group_is_not_covered_by_another_kinds_request() -> None:
    """A shared group is covered only by a request that asks for it."""
    request = {"kind": KEY.value, "sign_in": None, "asked": []}
    assert request_covers(request, _group(SUB)) is False


def test_legacy_requests_keep_only_the_untyped_sign_ins() -> None:
    """Only a credential id with no kind is a pre-upgrade per-key ask."""
    found = legacy_request_sign_ins(
        [
            {"credential_id": str(A)},
            {"credential_id": str(B), "kind": KEY.value},
            {"kind": SUB.value},
        ]
    )
    assert found == [A]


@pytest.mark.asyncio
async def test_start_pass_relists_public_keys_but_not_tried_direct_keys(monkeypatch):
    """Each OpenRouter key is asked again at startup, except a pending request."""

    models = [
        model_to_json(CatalogModel("vendor/model", "openrouter/vendor/model", "Model"))
    ]
    entry = _stored(listed_at=_EARLY, models=models, listed_with=str(A))
    held = SimpleNamespace(
        versions={"*": {str(A): entry, str(B): {**entry, "listed_with": str(B)}}},
        requested=[
            {
                "kind": KEY.value,
                "sign_in": str(B),
                "asked": [str(B)],
                "version": "*",
                "requested_at": _EARLY,
                "claimed_until": None,
                "attempts": 0,
            }
        ],
    )
    session = SimpleNamespace(
        execute=AsyncMock(return_value=[("lister", A), ("lister", B)])
    )
    monkeypatch.setattr(service, "read_listing", AsyncMock(return_value=held))
    request = AsyncMock()
    monkeypatch.setattr(service, "request_listing", request)

    assert (
        await service.request_unlisted_groups(
            session,
            baked={"openai": "*", "openrouter": "*"},
            started_at=datetime.fromisoformat(_LATER),
        )
        == 1
    )
    assert request.await_args_list == [
        call(
            session,
            user_id="lister",
            harness="openrouter",
            kind=KEY,
            version="*",
            asked=A,
            sign_in=A,
        )
    ]
    # If a CLI probe failed, repeating the same startup event must not requeue a
    # public key whose requested listing has already finished.
    held.versions["*"][str(A)] = {**entry, "listed_at": _NEWEST}
    request.reset_mock()
    assert (
        await service.request_unlisted_groups(
            session,
            baked={"openai": "*", "openrouter": "*"},
            started_at=datetime.fromisoformat(_LATER),
        )
        == 0
    )
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_openrouter_registration_refresh_replacement_and_revoke_are_per_key(
    monkeypatch,
):
    """All key events use the same durable per-key queue and remove only that key."""

    assert [row.id for row in listing_groups(CredentialProvider.OPENROUTER, KEY)] == [
        "openrouter"
    ]
    now = datetime(2026, 12, 7, tzinfo=UTC)
    held = SimpleNamespace(
        harness="openrouter", versions={}, requested=[], updated_at=now
    )
    session = SimpleNamespace(flush=AsyncMock(), scalars=AsyncMock(return_value=[held]))
    monkeypatch.setattr(service, "_locked_row", AsyncMock(return_value=held))
    monkeypatch.setattr(service, "read_listing", AsyncMock(return_value=held))
    monkeypatch.setattr(service, "database_now", AsyncMock(return_value=now))
    credential = SimpleNamespace(
        user_id="lister",
        credential_id=A,
        provider=CredentialProvider.OPENROUTER,
        kind=KEY,
    )
    args = dict(
        user_id="lister",
        credential_id=A,
        provider=CredentialProvider.OPENROUTER,
        kind=KEY,
    )
    await credentials._store_or_request_listings(
        session, credential=credential, listed=None
    )
    assert [request["sign_in"] for request in held.requested] == [str(A)]
    assert await service.request_sign_in_listings(session, **args) == [
        ("openrouter", "*")
    ]
    assert len(held.requested) == 1
    held.versions = {
        "*": {
            str(A): _stored(listed_at=_EARLY, models=_GOOD, listed_with=str(A)),
            str(B): _stored(listed_at=_EARLY, models=_GOOD, listed_with=str(B)),
        }
    }
    monkeypatch.setattr(
        service, "_has_live_sign_in", AsyncMock(side_effect=[True, True, True, False])
    )
    await service.forget_sign_in(session, **args)
    assert held.versions["*"][str(A)]["replacement_pending"] is True
    assert "replacement_pending" not in held.versions["*"][str(B)]
    await credentials._store_or_request_listings(
        session, credential=credential, listed=None
    )
    assert any(request["sign_in"] == str(A) for request in held.requested)
    await service.forget_sign_in(session, **args)
    assert set(held.versions["*"]) == {str(B)}
    assert held.requested == []
