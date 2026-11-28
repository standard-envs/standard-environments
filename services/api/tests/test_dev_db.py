"""`scripts/dev_db.py`: what `mise run dev:db` seeds a database with."""

from __future__ import annotations

import dataclasses
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from ge_api.db.tables import GatewayPlatformCatalog, Task, User, UserCapability
from ge_api.db.tables.run_list_rows import ViewerKey
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.platform_catalogs import gateway_providers, stored_gateway_models
from ge_api.services.run_visibility import viewer_run_keys
from ge_api.testing import as_user
from ge_core.adapters.dev_identity import DEFAULT_FIXTURES
from ge_core.config import get_settings
from ge_core.harbor import harness_registry
from ge_core.ports.identity import Capability, Role

GATEWAY = "http://127.0.0.1:4000"


def _load_dev_db():
    """The isolated-database script, loaded from its file as the task runs it."""
    path = Path(__file__).parents[3] / "scripts" / "dev_db.py"
    spec = importlib.util.spec_from_file_location("ge_test_dev_db", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def test_every_dev_identity_is_a_user_row_after_seeding(session) -> None:
    """Zero's authorize reads the dev header's identity back from `users`; an unseeded
    database answered it 401 (walk of 2026-11-16). A second seed adds nothing."""
    dev_db = _load_dev_db()

    await dev_db.seed_identities(session)
    await dev_db.seed_identities(session)

    for expected in DEFAULT_FIXTURES:
        found = await DatabasePrincipalRepository.read_principal(
            session, expected.user_id
        )
        assert found is not None, expected.user_id
        assert (found.role, found.capabilities, found.display_name) == (
            expected.role,
            expected.capabilities,
            expected.display_name,
        )


async def test_every_dev_identity_holds_its_viewer_keys_after_seeding(session) -> None:
    """Zero's Runs queries join `viewer_keys`, which migrations backfill before the seed
    adds its users, so the seed stores each dev identity's keys itself."""
    dev_db = _load_dev_db()
    ids = [identity.user_id for identity in DEFAULT_FIXTURES]

    async def stored() -> dict[str, set[str]]:
        """Each dev identity's stored keys."""
        rows = await session.execute(
            sa.select(ViewerKey.viewer, ViewerKey.key).where(ViewerKey.viewer.in_(ids))
        )
        keys: dict[str, set[str]] = {}
        for viewer, key in rows:
            keys.setdefault(viewer, set()).add(key)
        return keys

    assert await stored() == {}
    await dev_db.seed_identities(session)

    keys = await stored()
    for user_id in ids:
        principal = await DatabasePrincipalRepository.read_principal(session, user_id)
        assert {f"user:{user_id}", "audience:signed_in"} <= keys.get(user_id, set())
        assert keys[user_id] == set(await viewer_run_keys(session, principal))


async def test_a_reseed_keeps_an_existing_identitys_edits(session) -> None:
    """Review finding (2026-11-16): a dev user edited after seeding keeps its role,
    name and extra grant on the next seed, while missing identities are added."""
    dev_db = _load_dev_db()
    edited = DEFAULT_FIXTURES[0]
    assert (edited.role, edited.capabilities) == (Role.CONTRIBUTOR, frozenset())
    await session.execute(
        insert(User)
        .values(user_id=edited.user_id, role=Role.LAB, display_name="Edited")
        .on_conflict_do_update(
            index_elements=[User.user_id],
            set_={"role": Role.LAB, "display_name": "Edited"},
        )
    )
    await session.execute(
        insert(UserCapability)
        .values(user_id=edited.user_id, capability=Capability.CAN_REVIEW)
        .on_conflict_do_nothing()
    )

    await dev_db.seed_identities(session)

    found = await DatabasePrincipalRepository.read_principal(session, edited.user_id)
    assert found is not None
    assert (found.role, found.capabilities, found.display_name) == (
        Role.LAB,
        frozenset({Capability.CAN_REVIEW}),
        "Edited",
    )
    for expected in DEFAULT_FIXTURES[1:]:
        added = await DatabasePrincipalRepository.read_principal(
            session, expected.user_id
        )
        assert added is not None, expected.user_id


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (
            "postgresql+asyncpg://ge-dev@/ge",
            "Non-local databases require the in-process Cloud SQL connector",
        ),
        (
            "postgresql+asyncpg://ge:ge@10.20.0.3:5432/ge_test_eq_03",
            "Non-local databases require the in-process Cloud SQL connector",
        ),
        (
            "postgresql+asyncpg://ge:ge@localhost:5432/ge_dev",
            "Local Zero requires a ge_test database",
        ),
    ],
)
def test_a_database_that_is_not_a_loopback_ge_test_one_is_not_seeded(
    capsys: pytest.CaptureFixture[str], url: str, message: str
) -> None:
    """The refusal of `mise run dev:zero` and `dev:zero:drop`, before any connection:
    a connection attempt to these would raise rather than print it."""
    dev_db = _load_dev_db()

    assert dev_db.main([url]) == 1

    assert message in capsys.readouterr().out


@pytest.fixture
def stack_gateway(monkeypatch: pytest.MonkeyPatch):
    """Settings that name a gateway with a trailing slash, as a stack's `.env` would,
    with the settings cache cleared on both sides."""
    get_settings.cache_clear()
    monkeypatch.setenv("GE_METER__LITELLM_BASE_URL", f"{GATEWAY}/")
    monkeypatch.setenv("GE_METER__LITELLM_MASTER_KEY", "sk-master")
    yield
    get_settings.cache_clear()


def test_the_gateway_id_is_the_proxys_own_base_url(stack_gateway) -> None:
    """The picker reads rows under the proxy's base URL, which has no trailing slash."""
    assert _load_dev_db().configured_gateway_id() == GATEWAY


@pytest.mark.parametrize(
    "unset", ["GE_METER__LITELLM_BASE_URL", "GE_METER__LITELLM_MASTER_KEY"]
)
def test_a_stack_missing_either_gateway_setting_has_no_gateway_id(
    stack_gateway, monkeypatch: pytest.MonkeyPatch, unset: str
) -> None:
    """The app builds no proxy without both settings, so no id would ever be read."""
    # Review note (2026-11-24): set empty, not deleted, so `.env` cannot refill it.
    monkeypatch.setenv(unset, "")
    get_settings.cache_clear()

    assert _load_dev_db().configured_gateway_id() is None


@pytest.mark.parametrize(
    ("gateway_id", "expected"),
    [
        (None, ["GE_METER__LITELLM_BASE_URL", "GE_METER__LITELLM_MASTER_KEY"]),
        (GATEWAY, [f"gateway models listed under {GATEWAY}"]),
    ],
)
def test_the_seed_says_whether_gateway_models_were_listed(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    gateway_id: str | None,
    expected: list[str],
) -> None:
    """With no gateway the run names the two settings to add; with one, the id."""
    dev_db = _load_dev_db()

    async def seeded(url) -> str | None:
        """Stand in for the seed, which would need a database of its own."""
        return gateway_id

    monkeypatch.setattr(dev_db, "_seed", seeded)

    code = dev_db.main(["postgresql+asyncpg://ge:ge@localhost:5432/ge_test_dev_x"])

    out = capsys.readouterr().out
    assert code == 0
    assert "seed task present: dev-seed/hello-world" in out
    for text in expected:
        assert text in out


async def test_every_gateway_provider_lists_a_seeded_model_once(session) -> None:
    """The picker reads one stored list per gateway provider; a reseed adds none."""
    dev_db = _load_dev_db()

    await dev_db.seed_gateway_models(session, GATEWAY)
    await dev_db.seed_gateway_models(session, GATEWAY)

    for provider_id in gateway_providers():
        models = await stored_gateway_models(session, provider_id, gateway_id=GATEWAY)
        assert models is not None, provider_id
        assert [m.provider_model_id for m in models] == [
            f"{provider_id}/dev-seed-model"
        ]
    stored = (
        await session.execute(
            sa.select(sa.func.count())
            .select_from(GatewayPlatformCatalog)
            .where(GatewayPlatformCatalog.gateway_id == GATEWAY)
        )
    ).scalar_one()
    assert stored == len(gateway_providers())


async def test_seeding_a_list_tells_open_pickers_once(
    session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding (2026-11-24): a seeded list reaches open model pickers as a synced
    one does, once per run; a reseed that stores nothing tells none."""
    dev_db = _load_dev_db()
    sent: list[str] = []

    async def notify(_session) -> None:
        """Record one notice instead of sending it."""
        sent.append("platform_models")

    monkeypatch.setattr(dev_db, "notify_platform_model_pages", notify)

    await dev_db.seed_gateway_models(session, GATEWAY)
    assert sent == ["platform_models"]

    await dev_db.seed_gateway_models(session, GATEWAY)
    assert sent == ["platform_models"]


async def test_a_seed_run_writes_the_identities_task_and_gateway_lists(
    isolated_engine, stack_gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding (2026-11-24): `_seed` writes the identities and task on any
    stack, and the gateway lists only once the stack names a gateway."""
    dev_db = _load_dev_db()

    async def counts() -> list[int]:
        """Dev identities, seeded tasks and seeded gateway lists now in the database."""
        async with isolated_engine.connect() as connection:
            return [
                (await connection.execute(query)).scalar_one()
                for query in (
                    sa.select(sa.func.count())
                    .select_from(User)
                    .where(User.user_id.in_([p.user_id for p in DEFAULT_FIXTURES])),
                    sa.select(sa.func.count())
                    .select_from(Task)
                    .where(Task.org == "dev-seed"),
                    sa.select(sa.func.count())
                    .select_from(GatewayPlatformCatalog)
                    .where(GatewayPlatformCatalog.gateway_id == GATEWAY),
                )
            ]

    monkeypatch.setenv("GE_METER__LITELLM_MASTER_KEY", "")
    get_settings.cache_clear()
    assert await dev_db._seed(isolated_engine.url) is None
    assert await counts() == [len(DEFAULT_FIXTURES), 1, 0]

    monkeypatch.setenv("GE_METER__LITELLM_MASTER_KEY", "sk-master")
    get_settings.cache_clear()
    assert await dev_db._seed(isolated_engine.url) == GATEWAY
    assert await counts() == [len(DEFAULT_FIXTURES), 1, len(gateway_providers())]


async def test_a_reseed_keeps_a_gateway_list_the_sync_already_stored(session) -> None:
    """Review finding (2026-11-24): `dev:db` run again must not replace a model list the
    gateway sync stored; only providers with no list get the seeded one."""
    from test_agents_roster import _store_gateway_rows

    dev_db = _load_dev_db()
    synced, *others = gateway_providers()
    await _store_gateway_rows(session, f"{synced}/real-model", gateway_id=GATEWAY)

    await dev_db.seed_gateway_models(session, GATEWAY)

    kept = await stored_gateway_models(session, synced, gateway_id=GATEWAY)
    assert kept is not None
    assert [m.provider_model_id for m in kept] == [f"{synced}/real-model"]
    for provider_id in others:
        seeded = await stored_gateway_models(session, provider_id, gateway_id=GATEWAY)
        assert seeded is not None, provider_id


async def test_the_picker_lists_the_seeded_models_only_under_the_proxys_gateway(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """`/agents` lists the seeded models for a proxy at the seeded address, and none
    for a proxy at another one."""
    from test_agents_roster import _goose_gateway_registry

    from ge_api.deps import get_harness_registry
    from ge_api.routers import agents as agents_router
    from ge_core.adapters.litellm_proxy import LiteLlmProxyClient

    observed = datetime.now(UTC)
    monkeypatch.setattr(harness_registry, "_utcnow", lambda: observed)
    monkeypatch.setattr(agents_router, "may_spend_owner_keys", lambda *_: True)
    await _load_dev_db().seed_gateway_models(session, GATEWAY)
    api_app.dependency_overrides[get_harness_registry] = _goose_gateway_registry(
        observed
    )
    choices: dict[str, list[str]] = {}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": []}))
    ) as http:
        for base_url in (f"{GATEWAY}/", "http://127.0.0.1:4001"):
            api_app.state.services = dataclasses.replace(
                api_app.state.services,
                gateway_route_lifecycle=object(),
                litellm_proxy=LiteLlmProxyClient(
                    base_url=base_url, master_key="sk-master", http=http
                ),
            )
            response = await client.get(
                "/agents", headers=as_user(users["contributor"])
            )
            assert response.status_code == 200, response.text
            goose = next(
                row for row in response.json()["items"] if row["name"] == "goose"
            )
            choices[base_url] = goose["model_catalog"]["choices"]

    assert {
        "openai/cheaperinference/dev-seed-model",
        "openai/deepseek/dev-seed-model",
    } <= set(choices[f"{GATEWAY}/"])
    assert not [c for c in choices["http://127.0.0.1:4001"] if "dev-seed" in c]


async def test_the_seeded_task_is_listed_to_every_dev_user_once(
    client: httpx.AsyncClient, session
) -> None:
    """The launcher's corpus query (`provenance=benchmark_reference`) lists the one
    runnable seeded task for a contributor and a lab alike; a second seed adds none."""
    dev_db = _load_dev_db()
    await dev_db.seed_identities(session)
    await dev_db.seed_task(session)
    await dev_db.seed_task(session)

    for user_id in ("dev-contributor", "dev-lab"):
        response = await client.get(
            "/tasks",
            params={"provenance": "benchmark_reference"},
            headers=as_user(user_id),
        )
        assert response.status_code == 200, response.text
        rows = [r for r in response.json()["items"] if r["org"] == "dev-seed"]
        assert len(rows) == 1, user_id
        assert (rows[0]["name"], rows[0]["state"], rows[0]["visibility"]) == (
            "hello-world",
            "accepted",
            "benchmark",
        )
        assert rows[0]["archive_digest"] is not None
