"""Seed an isolated `ge_test*` database with the dev identities, a benchmark task and a
gateway model list; `mise run dev:db` runs it (runbook: isolated-worktree-dev-stack)."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import sys
from collections.abc import Sequence
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy.dialects.postgresql import insert  # noqa: E402
from sqlalchemy.engine import URL, make_url  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ge_api.db.clock import database_now  # noqa: E402
from ge_api.db.tables import Task, User, UserCapability  # noqa: E402
from ge_api.services.agent_catalog import publish_harness_catalog  # noqa: E402
from ge_api.services.live_changes import notify_platform_model_pages  # noqa: E402
from ge_api.services.platform_catalogs import (  # noqa: E402
    gateway_providers,
    store_gateway_catalog,
    stored_gateway_models,
)
from ge_core.adapters.dev_identity import DEFAULT_FIXTURES  # noqa: E402
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient  # noqa: E402
from ge_core.config import get_settings  # noqa: E402
from ge_core.models.credential import CredentialProvider  # noqa: E402
from ge_core.models.platform_gateway_providers import (  # noqa: E402
    PLATFORM_GATEWAY_PROVIDERS,
)
from ge_core.models.review import ReviewState  # noqa: E402
from ge_core.models.task import TaskProvenance  # noqa: E402
from ge_core.ports.model_gateway import (  # noqa: E402
    CatalogFreshness,
    CatalogModel,
    ModelCatalog,
)

#: The hosts `services/zero/src/launcher.ts` accepts for a local database.
LOOPBACK = {"localhost", "127.0.0.1", "::1", "[::1]"}
#: The one task the launcher lists; a reseed finds it again by this key.
SEED_TASK = {"org": "dev-seed", "name": "hello-world", "version": 1}
#: The fake model id each gateway provider lists; a provider whose reviewed shape
#: refuses it makes the seed fail rather than store a row the app would not take.
SEED_MODEL_ID = "dev-seed-model"


class Refused(Exception):
    """A database these dev scripts will not touch; the message says why."""


def local_test_url(database_url: str) -> URL:
    """*database_url* when it names a loopback `ge_test*` database, refused first with
    the launcher's own words when the launcher would refuse it."""
    url = make_url(database_url)
    # Review note (2026-11-16): a loopback tunnel to a shared ge_test database passes,
    # and stands: this is the spec's refusal (its tests 2 and 5), Database rule 3 bars
    # side proxies, and no shared database carries a `ge_test` name.
    if url.host not in LOOPBACK:
        raise Refused("Non-local databases require the in-process Cloud SQL connector")
    if not (url.database or "").startswith("ge_test"):
        raise Refused("Local Zero requires a ge_test database")
    return url


async def seed_identities(session: AsyncSession) -> None:
    """Write each dev identity as a `users` row with its grants, so what reads `users`
    (Zero's query server among them) knows it; rows already there stay as they are."""
    await session.execute(
        insert(User)
        .values(
            [
                {"user_id": p.user_id, "role": p.role, "display_name": p.display_name}
                for p in DEFAULT_FIXTURES
            ]
        )
        .on_conflict_do_nothing()
    )
    from ge_api.services.account_profile import ensure_account_profile

    for fixture in DEFAULT_FIXTURES:
        await ensure_account_profile(session, fixture.user_id)
    await session.execute(
        insert(UserCapability)
        .values(
            [
                {"user_id": p.user_id, "capability": capability}
                for p in DEFAULT_FIXTURES
                for capability in sorted(p.capabilities)
            ]
        )
        .on_conflict_do_nothing()
    )


async def seed_task(session: AsyncSession) -> None:
    """Write the one accepted benchmark task the launcher lists; a row already there
    stays. No bundle is stored under its digest, so a run has nothing to fetch."""
    digest = "sha256:" + hashlib.sha256(b"dev-seed task").hexdigest()
    await session.execute(
        insert(Task)
        .values(
            **SEED_TASK,
            digest=digest,
            # Review note (2026-11-24): the digest stays set, since a null one makes
            # the launcher drop the task as not admitted (`admitted_by_columns`); the
            # runbook says this stack covers run setup, not a run that fetches a bundle.
            archive_digest=digest,
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            contributor_id=DEFAULT_FIXTURES[0].user_id,
            title="Dev seed task",
        )
        .on_conflict_do_nothing()
    )


def configured_gateway_id() -> str | None:
    """The gateway address the app keys its model rows by, or None when the stack names
    no gateway (both meter settings are needed, as the app's own factory requires)."""
    meter = get_settings().meter
    if not (meter.litellm_base_url and meter.litellm_master_key):
        return None
    return LiteLlmProxyClient(
        base_url=meter.litellm_base_url, master_key=meter.litellm_master_key
    ).base_url


async def seed_gateway_models(session: AsyncSession, gateway_id: str) -> None:
    """List one fake model for each gateway provider with no list under *gateway_id*,
    the picker's row key, and tell open pickers; a sync of that provider replaces it."""
    observed_at = await database_now(session)
    changed = False
    for provider_id in gateway_providers():
        stored = await stored_gateway_models(
            session, provider_id, gateway_id=gateway_id
        )
        # Review note (2026-11-24): the runbook runs `dev:db` before the stack starts,
        # so no sync races this check; one that did would be replaced by the next
        # worker start or admin refresh, the two writers of these lists.
        if stored is not None:
            continue
        alias = PLATFORM_GATEWAY_PROVIDERS[provider_id].model_name(SEED_MODEL_ID)
        model = CatalogModel(
            provider_model_id=alias,
            harbor_model_name=f"openai/{alias}",
            provider=provider_id,
            display_name=alias,
        )
        catalog = ModelCatalog(
            provider=CredentialProvider(provider_id),
            credential_id=None,
            endpoint="platform-gateway",
            freshness=CatalogFreshness.FRESH,
            models=(model,),
            observed_at=observed_at,
            fresh_until=None,
            stale_until=None,
            provider_total=1,
        )
        changed |= await store_gateway_catalog(
            session, gateway_id, provider_id, catalog
        )
    if changed:
        await notify_platform_model_pages(session)


async def _seed(url: URL) -> str | None:
    """Seed *url* in one committed transaction; the gateway id its models are listed
    under, or None when the stack names no gateway."""
    gateway_id = configured_gateway_id()
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine)
    try:
        async with sessions() as session, session.begin():
            await seed_identities(session)
            await seed_task(session)
            if gateway_id is not None:
                await seed_gateway_models(session, gateway_id)
        try:
            await publish_harness_catalog(sessions)
        except Exception as exc:
            print(
                f"dev db: harness catalog unavailable ({type(exc).__name__})",
                flush=True,
            )
    finally:
        await engine.dispose()
    return gateway_id


def main(argv: Sequence[str]) -> int:
    """Seed the database `dev:db` just migrated, after refusing any other kind."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database_url")
    args = parser.parse_args(argv)
    try:
        url = local_test_url(args.database_url)
    except Refused as refusal:
        print(f"dev db: {refusal}", flush=True)
        return 1
    gateway_id = asyncio.run(_seed(url))
    names = ", ".join(p.user_id for p in DEFAULT_FIXTURES)
    print(f"dev db: dev identities present: {names}", flush=True)
    # Review note (2026-11-24): a skipped insert is not misreported here; the digest
    # hashes text only this seed writes and the key's org is dev-seed, so a skip means
    # this row is already there.
    task = f"{SEED_TASK['org']}/{SEED_TASK['name']}"
    print(f"dev db: seed task present: {task}", flush=True)
    if gateway_id is None:
        print(
            "dev db: no gateway models: set GE_METER__LITELLM_BASE_URL and "
            "GE_METER__LITELLM_MASTER_KEY in .env, then run dev:db again",
            flush=True,
        )
    else:
        print(f"dev db: gateway models listed under {gateway_id}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
