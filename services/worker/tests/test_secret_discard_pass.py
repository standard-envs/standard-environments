"""The cleanup pass deletes the secrets no row names, and only a worker outside a local
environment checks the whole vault."""

from __future__ import annotations

import functools
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from test_plugin_run_activities import FakeGateway, _route_row

from ge_api.db.tables import UserCredential
from ge_api.services import gateway_activation
from ge_api.services.api_proxy import SystemResolver
from ge_api.services.credentials import CredentialForbidden
from ge_api.services.gateway_cleanup import DISCARD_KEY
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.gateway_cleanup import (
    VAULT,
    CleanupRequest,
    CleanupResult,
    CleanupVersion,
)
from ge_core.run_plugins import JUDGE_ROLE, role_route_id
from ge_worker import main as worker_main
from ge_worker import plugin_runs
from ge_worker import service as worker_service
from ge_worker.service import JobService

A, B = "file:a", "file:b"
GATEWAY = FakeGateway()


def _secret(ref: str) -> CleanupVersion:
    """The target a commit that gave *ref* up hands over."""
    return CleanupVersion("secret", ref)


class Deployment:
    """A vault and the rows naming its secrets, logging each step that touches them."""

    def __init__(self, held: list[str]) -> None:
        """Hold these secrets, which no row names yet."""
        self.held = list(held)
        self.named: list[str] = []
        self.running: list[UUID] = []
        self.refuses: set[str] = set()
        self.log: list[str] = []

    async def put(self, secret: str) -> str:
        """Unused: part of the vault's port."""
        raise NotImplementedError

    get = put_at = reference_for = put

    async def iter_refs(self) -> AsyncIterator[str]:
        """List the vault."""
        self.log.append("list")
        if "list" in self.refuses:
            raise OSError("vault down")
        for ref in self.held:
            yield ref

    async def delete(self, ref: str) -> None:
        """Delete one secret."""
        if ref in self.refuses:
            raise OSError("vault down")
        self.log.append(f"delete {ref}")

    @asynccontextmanager
    async def session(self) -> AsyncIterator[Any]:
        """One transaction, which holds the registry lock from its lock to its end."""
        locked = False

        async def lock(*_: object) -> None:
            """Take the registry lock."""
            nonlocal locked
            locked = True
            self.log.append("lock")

        yield SimpleNamespace(
            execute=lock,
            scalars=self._scalars,
            commit=AsyncMock(),
            rollback=AsyncMock(),
        )
        if locked:
            self.log.append("unlock")

    async def _scalars(self, statement: sa.Select[Any]) -> list[Any]:
        """Answer the read of one column."""
        (column,) = statement.selected_columns
        return {
            "user_credentials.secret_ref": self.named,
            "job_submissions.job_id": self.running,
        }.get(f"{column.table.name}.{column.key}", [])

    async def clean(
        self, *due: CleanupVersion, held: tuple[CleanupVersion, ...] = ()
    ) -> CleanupResult:
        """Run the worker's cleanup pass, with no key, entry or context to clean."""
        service: Any = SimpleNamespace(
            deployment="test",
            _sessionmaker=self.session,
            _services=SimpleNamespace(
                secrets=self, settings=None, gateway_route_lifecycle=GATEWAY
            ),
            _release_job_routes=AsyncMock(return_value=0),
            _release_plugin_routes=AsyncMock(return_value=0),
        )
        service._delete_orphaned_secrets = functools.partial(
            JobService._delete_orphaned_secrets, service
        )
        return await JobService.run_gateway_cleanup(
            service, CleanupRequest(held=list(held), due=list(due), include_new=False)
        )


@pytest.fixture(autouse=True)
def _nothing_else_to_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    """No login entry and no log context is left over."""
    for step in ("sweep_stale_login_models", "purge_revoked_job_log_contexts"):
        monkeypatch.setattr(worker_service, step, AsyncMock(return_value=0))


async def test_the_lock_covers_only_the_check() -> None:
    """The vault is listed before it and emptied after it, so no backlog of deletes
    blocks a launch."""
    deployment = Deployment([A, B])

    result = await deployment.clean(VAULT)

    assert deployment.log == ["list", "lock", "unlock", f"delete {A}", f"delete {B}"]
    assert result.refused == result.retained == []


async def test_a_pass_given_no_secret_takes_no_lock() -> None:
    """An ordinary ask neither lists the vault nor blocks a launch."""
    deployment = Deployment([A])

    await deployment.clean()

    assert deployment.log == []


async def test_only_the_secrets_handed_over_are_deleted() -> None:
    """Without the vault's own target, the rest of it is not read."""
    deployment = Deployment([A, B])

    result = await deployment.clean(_secret(A))

    assert deployment.log == ["lock", "unlock", f"delete {A}"]
    assert result == CleanupResult(completed=1)


@pytest.mark.parametrize("due", [_secret(A), VAULT])
async def test_a_secret_a_row_names_stays(due: CleanupVersion) -> None:
    """Its target is finished with, not kept for another try."""
    deployment = Deployment([A])
    deployment.named = [A]

    result = await deployment.clean(due)

    assert f"delete {A}" not in deployment.log
    assert result.refused == result.retained == []


@pytest.mark.parametrize("whole_vault", [False, True])
async def test_a_key_a_launch_has_not_committed_stays(whole_vault: bool) -> None:
    """Either way a secret reaches the pass, a running job's judge key is kept."""
    job_id = uuid4()
    key = GATEWAY.secret_ref(role_route_id(job_id, JUDGE_ROLE))
    deployment = Deployment([key])
    deployment.running = [job_id]

    await deployment.clean(VAULT if whole_vault else _secret(key))

    assert f"delete {key}" not in deployment.log
    assert "lock" in deployment.log


async def test_a_refused_delete_is_tried_again_and_stops_no_other() -> None:
    """Only the refused secret's target is refused."""
    deployment = Deployment([A, B])
    deployment.refuses = {A}

    result = await deployment.clean(_secret(A), _secret(B))

    assert f"delete {B}" in deployment.log
    assert result == CleanupResult(refused=[_secret(A)], completed=1)


async def test_a_refused_delete_has_the_vault_checked_again() -> None:
    """No row or message names a leftover secret, so only another listing finds it."""
    deployment = Deployment([A, B])
    deployment.refuses = {A}

    result = await deployment.clean(VAULT)

    assert f"delete {B}" in deployment.log
    assert result.refused == [VAULT]


async def test_a_vault_that_cannot_be_listed_refuses_only_itself() -> None:
    """The secret a commit handed over is still deleted."""
    deployment = Deployment([A])
    deployment.refuses = {"list"}

    result = await deployment.clean(VAULT, _secret(A))

    assert f"delete {A}" in deployment.log
    assert result.refused == [VAULT]


async def test_a_refused_secret_waits_for_its_own_deadline() -> None:
    """A pass started for another reason leaves it, and the workflow keeps it."""
    deployment = Deployment([A])

    result = await deployment.clean(held=(_secret(A),))

    assert deployment.log == []
    assert result.retained == [_secret(A)]


@pytest.mark.parametrize(
    ("queues", "local", "asked"),
    [
        ({"control", "host"}, False, (VAULT,)),
        ({"control", "host"}, True, ()),
        ({"scores"}, False, ()),
    ],
)
def test_only_a_control_worker_outside_local_checks_the_vault_at_start(
    monkeypatch: pytest.MonkeyPatch,
    queues: set[str],
    local: bool,
    asked: tuple[CleanupVersion, ...],
) -> None:
    """A local worker's database may not name a shared vault's secrets."""
    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(is_local_environment=local),
    )

    assert worker_main._start_cleanup_targets(queues) == asked


@pytest.mark.parametrize("moved", [True, False])
async def test_a_route_moved_to_a_new_gateway_gives_up_its_old_key(
    monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """The commit that records the new key hands the old one over."""
    credential = UserCredential(
        credential_id=uuid4(),
        user_id="owner",
        secret_ref="file:login",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
    )
    route = _route_row(uuid4(), credential, GATEWAY)
    if moved:
        route.gateway_id, route.secret_ref = "gateway-before", "file:before"
    session = AsyncMock(spec=AsyncSession)
    session.sync_session = Session()
    session.get.return_value = credential
    for step in ("ensure_login_model", "resolve_gateway_api_key"):
        monkeypatch.setattr(gateway_activation, step, AsyncMock())
    deps: Any = SimpleNamespace(
        gateway=FakeGateway(), byok_enabled=True, store=None, catalogs=None
    )

    await plugin_runs.activate_gateway(deps, session, route, payer="owner")

    given_up = session.sync_session.info.get(DISCARD_KEY, [])
    assert given_up == (["file:before"] if moved else [])


async def test_proxy_cli_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plugin receives the route and key, even with no gateway."""
    gateway = FakeGateway()
    credential = UserCredential(
        credential_id=uuid4(),
        user_id="owner",
        secret_ref="file:proxy",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_PROXY,
        proxy_url="https://proxy.example/cli",
        proxy_models=["gpt-6-luna"],
    )
    route = _route_row(uuid4(), credential, gateway)
    route.catalog_endpoint = "https://proxy.example/cli/v1/models"
    route.input_cost_per_token = route.output_cost_per_token = None
    session = AsyncMock(spec=AsyncSession)
    session.get.side_effect = [credential, None]
    session.scalar.return_value = credential
    monkeypatch.setattr(SystemResolver, "resolve", AsyncMock(return_value=("1.1.1.1",)))
    store = AsyncMock()
    store.get.return_value = "vault-key"
    monkeypatch.setattr(
        "ge_core.config.get_settings",
        lambda: SimpleNamespace(meter=SimpleNamespace(gateway_hook_token="test-token")),
    )
    deps: Any = SimpleNamespace(
        gateway=gateway,
        byok_enabled=True,
        store=store,
        catalogs=None,
        sessions=AsyncMock(),
    )
    session.get.side_effect = [None]
    checked = plugin_runs._CheckedRole(
        "reviewer",
        SimpleNamespace(model="gpt-6-luna", picked_model=None),
        plugin_runs.pinned_cli("codex").run,
        credential,
    )
    role = await plugin_runs._activate_role(
        deps, session, SimpleNamespace(analysis_id=uuid4()), checked
    )
    _, key = await plugin_runs._role_secret(deps, role, str(uuid4()))
    assert role.base_url == "https://proxy.example/cli"
    assert key == "vault-key"
    assert not gateway.prepared and not gateway.registered
    session.get.side_effect = [credential]
    with pytest.raises(CredentialForbidden):
        await plugin_runs.activate_gateway(deps, session, route, payer="different-user")
    store.get.assert_awaited_once_with("file:proxy")


@pytest.mark.parametrize(
    ("kind", "checks", "token"),
    [
        (CredentialKind.API_PROXY, False, None),
        (CredentialKind.API_PROXY, True, None),
        (CredentialKind.API_PROXY, False, "issued"),
        (CredentialKind.API_KEY, False, None),
    ],
)
async def test_queued_proxy_launch_restores_the_original_model(
    kind: CredentialKind, checks: bool, token: str | None
) -> None:
    """Release old proxy keys before converting a queued launch to a CLI binding."""
    from ge_api.db.tables import JobGatewayRoute, JobSubmission
    from ge_core.models.credential import CredentialRole

    credential = UserCredential(
        credential_id=uuid4(), user_id="owner", kind=kind, secret_ref="vault/ref"
    )
    route = JobGatewayRoute(
        credential_id=credential.credential_id,
        credential_secret_ref="vault/ref",
        model="openai/gpt-6-luna",
        deployment_alias="own-key-alias",
        job_id=uuid4(),
        key_alias="legacy-agent",
        token_id=token,
        secret_ref="file:legacy-key",
        gateway_id="original",
        judge_secret_ref="file:legacy-judge",
        release_attempts=0,
    )
    job = JobSubmission(
        job_id=route.job_id,
        submitted_by="owner",
        gateway_route=route,
        harbor_job_config={
            "agents": [
                {
                    "name": "codex",
                    "model_name": "openai/own-key-alias",
                    "kwargs": {"reasoning_effort": "high"},
                }
            ],
            "gateway_channel": {"protocol": "openai_compatible"},
        },
    )
    session = AsyncMock(spec=AsyncSession)
    if checks:
        job.harbor_job_config.update(agents=[{"name": "nop"}, {"name": "oracle"}])
        job.harbor_job_config[worker_service.CHECKS_CONFIG_KEY] = {
            "agent": "codex",
            "model": "openai/openai/gpt-6-luna",
            "kwargs": {},
        }
    session.get.return_value = credential
    service: Any = object.__new__(JobService)
    gateway = AsyncMock()
    service._services = SimpleNamespace(gateway_route_lifecycle=gateway)
    service._settings = SimpleNamespace(gateway_release_escalation_attempts=3)
    if kind is CredentialKind.API_PROXY:
        gateway.release.side_effect = OSError("offline")
        assert not await worker_service._bind_queued_proxy(
            session, job, service._release_queued_proxy
        )
        session.delete.assert_not_awaited()
        assert job.gateway_route is route
        assert not job.credentials
        assert "gateway_channel" in job.harbor_job_config
        gateway.release.reset_mock(side_effect=True)
    assert await worker_service._bind_queued_proxy(
        session, job, service._release_queued_proxy
    )
    if kind is CredentialKind.API_KEY:
        gateway.release.assert_not_awaited()
        assert job.gateway_route is route
        session.delete.assert_not_awaited()
        return
    assert [call.args[0].key_alias for call in gateway.release.await_args_list] == [
        "legacy-agent",
        f"ge-job-{role_route_id(job.job_id, JUDGE_ROLE)}",
    ]
    session.delete.assert_awaited_once_with(route)
    assert job.gateway_route is None
    assert [(row.role, row.credential_id) for row in job.credentials] == [
        (CredentialRole.AGENT, credential.credential_id)
    ]
    if checks:
        assert (
            job.harbor_job_config[worker_service.CHECKS_CONFIG_KEY]["model"]
            == "openai/gpt-6-luna"
        )
        assert job.harbor_job_config["agents"] == [{"name": "nop"}, {"name": "oracle"}]
        return
    assert job.harbor_job_config == {
        "agents": [
            {
                "name": "codex",
                "model_name": "openai/gpt-6-luna",
                "kwargs": {"reasoning_effort": "high"},
            }
        ]
    }


@pytest.mark.parametrize("model", [None, "openai/gpt-6-luna"])
async def test_private_proxy_judge_uses_only_the_rubric_model(monkeypatch, model):
    """A task without a named judge receives no key. A rubric selects the native CLI."""
    from ge_api.services.api_proxy import ProxyUse
    from ge_core.models.credential import CredentialRole
    from ge_worker import judge_inspection

    service = SimpleNamespace(_services=SimpleNamespace(storage=object()))
    row = UserCredential(
        kind=CredentialKind.API_PROXY,
        provider=CredentialProvider.OPENAI,
        proxy_models=["gpt-6-luna", "gpt-5"],
        credential_id=uuid4(),
    )
    db = AsyncMock()
    db.get.return_value = row
    bindings = {CredentialRole.JUDGE: row.credential_id}
    job = SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="active",
        env=[],
        harbor_job_config={"tasks": [{"path": "bundle"}]},
    )
    files = (
        {"tests/rubric.toml": f'[judge]\njudge = "{model}"\n[[criterion]]\n'.encode()}
        if model
        else {}
    )
    monkeypatch.setattr(judge_inspection, "_read", AsyncMock(return_value=files))
    env = await JobService._resolve_judge_selectors(service, db, job, bindings)
    if model is None:
        assert not bindings
        assert not env
    else:
        assert env["REWARDKIT_JUDGE"] == "codex"
        assert env["REWARDKIT_MODEL"] == "gpt-6-luna"
        assert ProxyUse.job(job, CredentialRole.JUDGE, env).models == ("gpt-6-luna",)


@pytest.mark.parametrize(
    ("owner", "ref"), [("other", "original"), ("owner", "rotated")]
)
async def test_queued_proxy_keeps_a_mismatched_route(owner: str, ref: str) -> None:
    """Neither another owner nor a new vault version can replace the queued binding."""
    from ge_api.db.tables import JobGatewayRoute, JobSubmission

    credential = UserCredential(
        credential_id=uuid4(),
        user_id=owner,
        secret_ref=ref,
        kind=CredentialKind.API_PROXY,
    )
    route = JobGatewayRoute(
        job_id=uuid4(),
        credential_id=credential.credential_id,
        credential_secret_ref="original",
    )
    job = JobSubmission(
        job_id=route.job_id,
        submitted_by="owner",
        gateway_route=route,
        harbor_job_config={"agents": [{"name": "codex"}]},
    )
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = credential
    release = AsyncMock()
    await worker_service._bind_queued_proxy(session, job, release)
    release.assert_not_awaited()
    session.delete.assert_not_awaited()
    assert job.gateway_route is route
    assert not job.credentials
    assert job.harbor_job_config == {"agents": [{"name": "codex"}]}


@pytest.mark.parametrize(
    ("provider", "model", "cli"),
    [
        (CredentialProvider.OPENAI, "gpt-5", "codex"),
        (CredentialProvider.ANTHROPIC, "claude-haiku-5-5", "claude-code"),
    ],
)
@pytest.mark.parametrize("kind", [CredentialKind.API_PROXY, CredentialKind.API_KEY])
async def test_queued_judge_route_with_a_native_agent(provider, model, cli, kind):
    """An old judge alone can name an own-key route even without an agent route."""
    from ge_api.db.tables import JobEnv, JobSubmission
    from ge_core.models.credential import CredentialRole

    credential = UserCredential(
        credential_id=uuid4(),
        user_id="owner",
        provider=provider,
        kind=kind,
        proxy_models=[model],
    )
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = credential
    selector = f"openai/byok/{provider.value}/{model}"
    job = JobSubmission(
        job_id=uuid4(),
        submitted_by="owner",
        harbor_job_config={},
        env=[
            JobEnv(name="REWARDKIT_JUDGE", value=selector),
            JobEnv(name="REWARDKIT_JUDGE_EFFORT", value="medium"),
        ],
    )
    bindings = {CredentialRole.JUDGE: credential.credential_id}
    service = SimpleNamespace(_services=SimpleNamespace(storage=object()))
    await JobService._resolve_judge_selectors(service, session, job, bindings)
    assert bindings == {CredentialRole.JUDGE: credential.credential_id}
    env = {row.name: row.value for row in job.env}
    if kind is CredentialKind.API_KEY:
        assert env["REWARDKIT_JUDGE"] == selector
    else:
        assert env["REWARDKIT_JUDGE"] == cli
        assert env["REWARDKIT_MODEL"] == model
        assert "REWARDKIT_JUDGE_EFFORT" not in env
