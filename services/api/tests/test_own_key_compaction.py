"""An own-key route freezes its listed window and tells each agent to compact."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.credentials import UserCredential
from ge_api.db.tables.gateway_routes import JobGatewayRoute
from ge_api.services import jobs, round_completion, run_groups
from ge_core.harbor.harness_registry import HarnessRegistryRow, HarnessRegistryView
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.model_gateway import CatalogModel

USER = "user-1"
MODEL = "gradiated/Qwen/Qwen3.8-27B"


class _Lifecycle:
    """A gateway deployment named only by its id."""

    gateway_id = "gw-1"


def _registry() -> HarnessRegistryView:
    """The pinned harness rows, served as fresh, smoke-proven routing evidence."""
    return HarnessRegistryView(
        rows=tuple(
            HarnessRegistryRow(
                name=row.harness,
                classification=row.routing_class,
                routing_mechanism=row.routing_mechanism,
                accepted_providers=tuple(sorted(row.accepted_providers)),
                model_name_separator=row.model_name_separator,
                credential_channel=row.key_resolution,
                source_sha256=row.source_sha256 or None,
                gateway_protocol=row.gateway_protocol,
                gateway_blocker=row.gateway_blocker,
                gateway_smoke_proven=True,
                gateway_channel=row.gateway_channel,
            )
            for row in PINNED_HARNESS_PROVIDER_SUPPORT.values()
        ),
        freshness="fresh",
        generated_at=datetime.now(UTC),
    )


@pytest.fixture
def credential(monkeypatch: pytest.MonkeyPatch) -> UserCredential:
    """A live Gradiated key whose listing gives the model a 32,768-token window."""
    row = UserCredential(
        credential_id=uuid4(),
        user_id=USER,
        provider=CredentialProvider.GRADIATED,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/gradiated-1",
    )

    async def read(_session: Any, *, credential_id: UUID, user_id: str) -> Any:
        """Return the key only to its owner."""
        assert (credential_id, user_id) == (row.credential_id, USER)
        return row

    async def admit(_s: Any, _c: Any, _row: Any, cred: Any, **kw: Any) -> Any:
        """The listing as Gradiated's catalog returns it, without rates."""
        return jobs.OwnKeyPrice(
            credential_secret_ref=cred.secret_ref,
            input_cost_per_token=None,
            output_cost_per_token=None,
            cache_read_input_token_cost=None,
            cache_creation_input_token_cost=None,
            catalog_endpoint="https://api.gradiated.com/api/v1/models",
            catalog_observed_at=datetime.now(UTC),
            model=CatalogModel(kw["model_id"], MODEL, "Qwen", context_length=32_768),
        )

    monkeypatch.setattr(jobs, "read_credential", read)
    monkeypatch.setattr(jobs, "admit_own_key_price", admit)
    return row


async def _intent(
    credential: UserCredential,
    compaction: dict[str, bool] | None = None,
    replay: JobGatewayRoute | None = None,
) -> jobs.PlatformGatewayIntent:
    """The route a codex launch on *credential* freezes."""
    intent = await jobs._litellm_byok_intent(
        cast(AsyncSession, object()),
        cast(Any, _Lifecycle()),
        _registry(),
        cast(Any, object()),
        job_id=uuid4(),
        submitted_by=USER,
        credential_id=credential.credential_id,
        targets=(),
        agents=("codex",),
        models=(MODEL,),
        self_hosted={},
        judge_selector=None,
        judge_credential_id=None,
        replay_route=replay,
        compaction=compaction,
    )
    assert intent is not None
    return intent


async def test_an_own_key_route_freezes_the_listed_window_and_compacts(
    credential: UserCredential,
) -> None:
    """Codex on a 32k listing is told to compact; before, it ran with no limit."""
    intent = await _intent(credential)
    assert intent.model_context_length == 32_768
    assert intent.compaction == ("codex",)


async def test_a_card_switched_off_records_no_window_as_before(
    credential: UserCredential,
) -> None:
    """Off sends no setting and records no window, so the run's configuration is the
    one an own-key run had before compaction reached these routes."""
    intent = await _intent(credential, {"codex": False})
    assert intent.model_context_length is None
    assert intent.compaction == ()


async def test_reusing_a_quote_that_did_not_compact_still_compacts_when_asked(
    credential: UserCredential,
) -> None:
    """A quote kept from a run switched off holds no window, so a launch that leaves
    compaction on reads the listing again instead of running off."""
    off = await _intent(credential, {"codex": False})
    replay = JobGatewayRoute(
        model=off.plan.gateway_model,
        gateway_id=_Lifecycle.gateway_id,
        provider=credential.provider,
        credential_id=credential.credential_id,
        credential_secret_ref=credential.secret_ref,
        upstream_model=off.upstream_model,
        deployment_alias=off.deployment_alias,
        protocol=off.plan.protocol.value,
        input_cost_per_token=0.0,
        output_cost_per_token=0.0,
        token_id="token-1",
        model_context_length=None,
    )

    reused = await _intent(credential, replay=replay)
    assert (reused.model_context_length, reused.compaction) == (32_768, ("codex",))
    kept = await _intent(credential, {"codex": False}, replay=replay)
    # The listing quotes no rates, so a rate of 0.0 is the kept quote's own.
    assert (kept.input_cost_per_token, kept.compaction) == (0.0, ())


def _route(*, credential: UUID | None, window: int | None) -> JobGatewayRoute:
    """A frozen route on a user's key (or the owner's), with or without a window."""
    return JobGatewayRoute(
        model=MODEL, credential_id=credential, model_context_length=window
    )


def test_completing_a_windowless_own_key_round_replays_with_compaction_off() -> None:
    """A round run before own-key routes compacted fills as it ran; a hosted round
    and an agent the source froze a setting for say nothing."""
    old = _route(credential=uuid4(), window=None)

    assert round_completion.replay_compaction("codex", old, None) == {"codex": False}
    hosted = _route(credential=None, window=None)
    assert round_completion.replay_compaction("codex", hosted, None) == {}
    assert round_completion.replay_compaction("codex", old, {"codex": {}}) == {}


def test_an_own_key_window_reaches_the_comparison_fingerprint() -> None:
    """Groups whose own-key runs compacted differently do not fingerprint alike; a
    route that froze no window keeps the digest it had."""
    compacted = _route(credential=uuid4(), window=32_768)

    assert run_groups._frozen_build(compacted, ("codex",)) == (
        ("compaction", "codex"),
        ("context_length", 32_768),
    )
    assert run_groups._frozen_build(_route(credential=uuid4(), window=None)) == ()
