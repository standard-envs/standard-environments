"""An own-key route's retry keeps a fresh quote and re-prices a stale one."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.credentials import UserCredential
from ge_api.db.tables.gateway_routes import JobGatewayRoute
from ge_api.services import jobs
from ge_api.services.run_group_retries import _clone_gateway_route
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.gateway_route import GatewayRouteLifecycle

USER = "user-1"


class _Lifecycle:
    """A gateway deployment that stores each job's key under its job id."""

    gateway_id = "gw-1"

    def secret_ref(self, job_id: UUID) -> str:
        """Where *job_id*'s key is stored."""
        return f"secret/{job_id}"


def _credential() -> UserCredential:
    """A live OpenRouter key, shaped as the settings page saves it."""
    return UserCredential(
        credential_id=uuid4(),
        user_id=USER,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/openrouter-1",
    )


def _route(credential: UserCredential, observed_at: datetime) -> JobGatewayRoute:
    """A failed run's own-key route, frozen with its quote at submission."""
    return JobGatewayRoute(
        gateway_id="gw-1",
        model="openrouter/deepseek/deepseek-v4.1-flash",
        protocol="openai_compatible",
        funding_route="byo_api_key",
        credential_id=credential.credential_id,
        credential_secret_ref=credential.secret_ref,
        provider=credential.provider,
        upstream_model="deepseek/deepseek-v4.1-flash",
        deployment_alias="login-alias",
        input_cost_per_token=1e-7,
        output_cost_per_token=4e-7,
        request_cost=0.0,
        catalog_endpoint="https://openrouter.ai/api/v1/models",
        catalog_observed_at=observed_at,
    )


@pytest.fixture
def credential(monkeypatch: pytest.MonkeyPatch) -> UserCredential:
    """The source's key, as `read_credential` returns it to its owner."""
    row = _credential()

    async def read(_session: Any, *, credential_id: UUID, user_id: str) -> Any:
        """Return the key only to its owner."""
        assert (credential_id, user_id) == (row.credential_id, USER)
        return row

    monkeypatch.setattr(jobs, "read_credential", read)
    return row


@pytest.fixture
def fresh_price(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each price admission and answer with today's OpenRouter quote."""
    asked: list[str] = []

    async def admit(_s: Any, _c: Any, _row: Any, cred: Any, **kw: Any) -> Any:
        """The key's listed price now, as a submission admits it."""
        asked.append(kw["model_id"])
        return jobs.OwnKeyPrice(
            credential_secret_ref=cred.secret_ref,
            input_cost_per_token=2e-7,
            output_cost_per_token=8e-7,
            cache_read_input_token_cost=None,
            cache_creation_input_token_cost=None,
            catalog_endpoint="https://openrouter.ai/api/v1/models",
            catalog_observed_at=datetime.now(UTC),
            model=cast(Any, type("M", (), {"price": None})()),
        )

    monkeypatch.setattr(jobs, "admit_own_key_price", admit)
    return asked


async def test_a_fresh_quote_on_the_same_key_is_kept_without_a_catalog_read(
    credential: UserCredential, fresh_price: list[str]
) -> None:
    """A retry soon after the run reuses its quote; no catalog is needed."""
    route = _route(credential, datetime.now(UTC) - timedelta(hours=1))
    prices = await jobs.own_key_retry_prices(
        cast(AsyncSession, object()), route, None, user_id=USER
    )
    assert fresh_price == []
    assert (prices["input_cost_per_token"], prices["output_cost_per_token"]) == (
        1e-7,
        4e-7,
    )
    assert prices["credential_secret_ref"] == "vault/openrouter-1"


async def test_a_stale_quote_is_priced_again_from_the_key(
    credential: UserCredential, fresh_price: list[str]
) -> None:
    """A quote past its freshness window takes the key's price for the same model."""
    route = _route(credential, datetime.now(UTC) - timedelta(days=2))
    prices = await jobs.own_key_retry_prices(
        cast(AsyncSession, object()), route, cast(Any, object()), user_id=USER
    )
    assert fresh_price == ["deepseek/deepseek-v4.1-flash"]
    assert (prices["input_cost_per_token"], prices["output_cost_per_token"]) == (
        2e-7,
        8e-7,
    )


async def test_a_rotated_key_is_priced_again_even_while_the_quote_is_fresh(
    credential: UserCredential, fresh_price: list[str]
) -> None:
    """A quote admitted for the old secret never carries over to a new one."""
    route = _route(credential, datetime.now(UTC) - timedelta(hours=1))
    credential.secret_ref = "vault/openrouter-2"
    prices = await jobs.own_key_retry_prices(
        cast(AsyncSession, object()), route, cast(Any, object()), user_id=USER
    )
    assert fresh_price == ["deepseek/deepseek-v4.1-flash"]
    assert prices["credential_secret_ref"] == "vault/openrouter-2"


async def test_an_unreadable_model_list_keeps_the_old_quote_instead_of_refusing(
    credential: UserCredential, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key's owner knows its price, so a list that fails to load never blocks."""

    async def unreadable(*_a: Any, **_k: Any) -> Any:
        """The provider's model list times out."""
        raise jobs.OwnKeyCatalogRetryable("OpenRouter could not list models")

    monkeypatch.setattr(jobs, "admit_own_key_price", unreadable)
    route = _route(credential, datetime.now(UTC) - timedelta(days=2))
    credential.secret_ref = "vault/openrouter-2"
    prices = await jobs.own_key_retry_prices(
        cast(AsyncSession, object()), route, cast(Any, object()), user_id=USER
    )
    assert (prices["input_cost_per_token"], prices["credential_secret_ref"]) == (
        1e-7,
        "vault/openrouter-2",
    )


async def test_a_malformed_model_list_keeps_the_old_quote_too(
    credential: UserCredential, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A list that answers with a bad body is as unreadable as one that times out."""

    async def malformed(*_a: Any, **_k: Any) -> Any:
        """The provider answers the list request with a malformed body."""
        raise jobs.OwnKeyCatalogUnreadable("OpenRouter could not list models")

    monkeypatch.setattr(jobs, "admit_own_key_price", malformed)
    route = _route(credential, datetime.now(UTC) - timedelta(days=2))
    prices = await jobs.own_key_retry_prices(
        cast(AsyncSession, object()), route, cast(Any, object()), user_id=USER
    )
    assert prices["output_cost_per_token"] == 4e-7


async def test_a_listed_model_without_rates_keeps_the_source_s_rates(
    credential: UserCredential, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A list that still offers the model but no longer prices it never erases rates."""

    async def unpriced(_s: Any, _c: Any, _row: Any, cred: Any, **_k: Any) -> Any:
        """The key's list names the model with no token rates."""
        return jobs.OwnKeyPrice(
            credential_secret_ref=cred.secret_ref,
            input_cost_per_token=None,
            output_cost_per_token=None,
            cache_read_input_token_cost=None,
            cache_creation_input_token_cost=None,
            catalog_endpoint="https://openrouter.ai/api/v1/models",
            catalog_observed_at=datetime.now(UTC),
            model=cast(Any, type("M", (), {"price": None})()),
        )

    monkeypatch.setattr(jobs, "admit_own_key_price", unpriced)
    route = _route(credential, datetime.now(UTC) - timedelta(days=2))
    prices = await jobs.own_key_retry_prices(
        cast(AsyncSession, object()), route, cast(Any, object()), user_id=USER
    )
    assert (prices["input_cost_per_token"], prices["output_cost_per_token"]) == (
        1e-7,
        4e-7,
    )


async def test_a_failed_listing_is_not_tried_again_for_the_batch_s_next_slot(
    credential: UserCredential, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch's slots share one key, so one timed-out list read is enough."""
    calls: list[int] = []

    async def unreadable(*_a: Any, **_k: Any) -> Any:
        """The provider's model list times out."""
        calls.append(1)
        raise jobs.OwnKeyCatalogRetryable("OpenRouter could not list models")

    monkeypatch.setattr(jobs, "admit_own_key_price", unreadable)
    route = _route(credential, datetime.now(UTC) - timedelta(days=2))
    admission = jobs.ModelAdmission()
    for _slot in range(3):
        prices = await jobs.own_key_retry_prices(
            cast(AsyncSession, object()),
            route,
            cast(Any, object()),
            user_id=USER,
            admission=admission,
        )
        assert prices["input_cost_per_token"] == 1e-7
    assert calls == [1]


async def test_a_revoked_key_is_refused_before_any_price_is_read(
    credential: UserCredential, fresh_price: list[str]
) -> None:
    """A dead key fails every trial, so the retry says so instead of launching."""
    credential.revoked_at = datetime.now(UTC)
    route = _route(credential, datetime.now(UTC) - timedelta(hours=1))
    with pytest.raises(jobs.JobSubmissionRefused, match="not runnable"):
        await jobs.own_key_retry_prices(
            cast(AsyncSession, object()), route, None, user_id=USER
        )
    assert fresh_price == []


async def test_an_own_key_job_retry_builds_its_route_instead_of_refusing(
    credential: UserCredential, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retrying one own-key job keeps its key, model and alias under a new job key."""

    async def no_self_hosted(*_a: Any, **_k: Any) -> None:
        """A hosted model has no self-hosted endpoint to re-admit."""

    monkeypatch.setattr(jobs, "_readmit_self_hosted_route", no_self_hosted)
    source = _route(credential, datetime.now(UTC) - timedelta(hours=1))
    job_id = uuid4()
    route = await jobs._retry_gateway_route(
        cast(AsyncSession, object()),
        source,
        cast(GatewayRouteLifecycle, _Lifecycle()),
        job_id,
        user_id=USER,
        credential_override=False,
        may_spend_owner_keys=False,
    )
    assert route is not None
    assert (route.credential_id, route.model, route.deployment_alias) == (
        credential.credential_id,
        source.model,
        "login-alias",
    )
    assert (route.key_alias, route.credential_secret_ref) == (
        f"ge-job-{job_id}",
        credential.secret_ref,
    )


def test_a_run_group_clone_carries_the_own_key_prices_it_is_given() -> None:
    """A group retry's replacement carries the quote its caller admitted."""
    credential = _credential()
    source = _route(credential, datetime.now(UTC) - timedelta(days=2))
    now = datetime.now(UTC)
    prices = {
        "credential_secret_ref": credential.secret_ref,
        "input_cost_per_token": 2e-7,
        "output_cost_per_token": 8e-7,
        "cache_read_input_token_cost": None,
        "cache_creation_input_token_cost": None,
        "request_cost": None,
        "catalog_endpoint": "https://openrouter.ai/api/v1/models",
        "catalog_observed_at": now,
    }
    route = _clone_gateway_route(
        source,
        cast(GatewayRouteLifecycle, _Lifecycle()),
        uuid4(),
        own_key_prices=prices,
    )
    assert route is not None
    assert (route.credential_id, route.catalog_observed_at) == (
        credential.credential_id,
        now,
    )
    assert route.input_cost_per_token == 2e-7
