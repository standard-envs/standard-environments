"""One hosted attempt's seat keys, kept across worker retries and apart from grading."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4, uuid5

import pytest
from judge_gateway_stubs import KeyMinter, _service
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSeatCredential,
    JobSubmission,
    PluginRunGatewayRoute,
    UserCredential,
)
from ge_api.services.credentials import CredentialForbidden, CredentialUnusable
from ge_api.services.gateway_cleanup import CLEANUP_KEY
from ge_cli_core.models.model_shapes import login_deployment_alias
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import DEFAULT_ROLE, JUDGE_ROLE, role_route_id
from ge_worker import plugin_runs, store


class Attempt:
    """A stored attempt with two seats on one key and a third on another."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Use real route and credential rows with a mocked session and vault."""
        self.gateway = KeyMinter()
        self.job = JobSubmission(
            job_id=uuid4(),
            submitted_by="alice",
            workflow_run_id="owner",
            environment="docker",
            status=RunStatus.PENDING,
            harbor_job_config={"agents": [{"name": "team-harness"}]},
        )
        self.keys = [
            UserCredential(
                credential_id=UUID(int=i),
                provider=CredentialProvider.DEEPSEEK,
                kind=CredentialKind.API_KEY,
                user_id="alice",
                label=f"account-{i}",
                secret_ref=f"vault/account-{i}",
            )
            for i in (1, 2)
        ]
        self.grants: list[JobSeatCredential] = []
        self.routes: list[PluginRunGatewayRoute] = []
        for name, key in zip(
            ("a", "b", "c"), (self.keys[0], self.keys[0], self.keys[1]), strict=True
        ):
            self.add(name, key)
        self.session = AsyncMock(spec=AsyncSession)
        self.session.sync_session = MagicMock(info={})
        self.session.__aenter__.return_value = self.session
        self.session.get.side_effect = self.get
        self.session.scalars.side_effect = self.rows
        self.session.scalar.side_effect = self.credential
        self.session.execute.return_value = MagicMock(rowcount=1)
        self.service = _service(self.gateway)
        self.service._sessionmaker = MagicMock(return_value=self.session)
        self.service._services.settings.cheaperinference_byok_enabled = True
        self.service._services.secrets = AsyncMock()
        self.service._services.secrets.get.return_value = "provider-material"
        self.service._model_catalogs = None
        self.register = AsyncMock()
        monkeypatch.setattr(plugin_runs, "ensure_login_model", self.register)

    def add(self, name: str, key: UserCredential) -> None:
        """Store a Pi binding and the corresponding unminted gateway intent."""
        model = "deepseek/deepseek-flash"
        role = f"seat/{name}"
        route_id = uuid5(self.job.job_id, role)
        self.grants.append(
            JobSeatCredential(
                job_id=self.job.job_id,
                seat_name=name,
                credential_id=key.credential_id,
                binding={
                    "provider": "deepseek",
                    "kind": "api_key",
                    "route": "byok",
                    "protocol": "chat_completions",
                    "harness": "pi",
                    "version": "1.10.0",
                    "model": model,
                    "effort": None,
                },
            )
        )
        self.routes.append(
            PluginRunGatewayRoute(
                run_id=self.job.job_id,
                role=role,
                route_id=route_id,
                gateway_id=self.gateway.gateway_id,
                key_alias=f"ge-job-{route_id}",
                model=model,
                cli_model=f"ge-seat-{route_id}",
                protocol="openai_compatible",
                secret_ref=self.gateway.secret_ref(route_id),
                credential_id=key.credential_id,
                credential_secret_ref=key.secret_ref,
                provider=key.provider,
                upstream_model=model,
                deployment_alias=login_deployment_alias(key.credential_id, model),
                input_cost_per_token=key.credential_id.int * 1e-6,
                output_cost_per_token=4e-6,
                request_cost_known=True,
                catalog_observed_at=datetime.now(UTC),
            )
        )

    def get(self, kind: type, key: UUID, **_: Any) -> Any:
        """Look up the submitted job or one of the two stored keys."""
        if kind is JobSubmission:
            assert key == self.job.job_id
            return self.job
        assert kind is UserCredential
        return next(row for row in self.keys if row.credential_id == key)

    def credential(self, statement: Any) -> UserCredential:
        """The credential locked for ownership and health verification."""
        return self.get(UserCredential, statement.whereclause.right.value)

    def rows(self, statement: Any) -> list[Any]:
        """Read seat grants and the requested subset of this job's role rows."""
        kind = statement.column_descriptions[0]["entity"]
        if kind is JobSeatCredential:
            return self.grants
        assert kind is PluginRunGatewayRoute
        filters = {
            clause.left.name: clause.right.value
            for clause in statement.whereclause.get_children()
        }
        return [
            row
            for row in self.routes
            if row.run_id == filters["run_id"] and row.role in filters["role"]
        ]

    async def activate(self) -> Any:
        """Ask the worker to activate the frozen seats for the current workflow."""
        return await self.service.team_gateway_runtimes(self.job.job_id, "owner")


async def test_seats_mint_once_and_adopt_their_own_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grant the exact seat alias, price and payer even when a login is shared."""
    attempt = Attempt(monkeypatch)
    first = await attempt.activate()
    assert set(first) == {"a", "b", "c"}
    assert await attempt.activate() == first
    assert len(attempt.gateway.prepared) == attempt.register.await_count == 3
    for name, request, rate in zip(
        "abc", attempt.gateway.prepared, (1, 1, 2), strict=True
    ):
        route_id = uuid5(attempt.job.job_id, f"seat/{name}")
        alias, runtime = first[name]
        assert request.job_id == route_id
        assert request.user_id == "alice"
        assert request.model == alias == f"ge-seat-{route_id}"
        assert request.deployment_alias == login_deployment_alias(
            UUID(int=rate), "deepseek/deepseek-flash"
        )
        assert runtime.key == f"sk-{route_id}"
        assert runtime.model_pricing == {"input": rate, "output": 4}
    assert attempt.gateway.released == []


async def test_reserved_names_stay_in_the_seat_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A seat named judge, default or graph cannot replace its namesake's key."""
    attempt = Attempt(monkeypatch)
    names = (DEFAULT_ROLE, JUDGE_ROLE, "graph")
    for name in names:
        attempt.add(name, attempt.keys[1])
    runtimes = await attempt.activate()
    for name in names:
        job_id = attempt.job.job_id
        seat_id = uuid5(job_id, f"seat/{name}")
        assert runtimes[name][1].key == f"sk-{seat_id}"
        assert seat_id != role_route_id(job_id, name)
        assert seat_id != role_route_id(uuid4(), f"seat/{name}")


@pytest.mark.parametrize("failure", ["mint", "runtime", "commit"])
async def test_failure_releases_new_keys_but_keeps_an_adopted_seat_and_judge(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Neither a partial launch nor a failed commit may take down another role."""
    attempt = Attempt(monkeypatch)
    a, b, c = attempt.routes
    a.token_id, a.minted_at = "existing", datetime.now(UTC)
    judge = uuid5(attempt.job.job_id, "judge")
    attempt.routes.append(
        PluginRunGatewayRoute(
            run_id=attempt.job.job_id,
            role="judge",
            route_id=judge,
            gateway_id=attempt.gateway.gateway_id,
            key_alias=f"ge-job-{judge}",
            model=a.model,
            cli_model="byok/deepseek/deepseek-flash",
            protocol=a.protocol,
            secret_ref=attempt.gateway.secret_ref(judge),
            credential_id=a.credential_id,
            credential_secret_ref=a.credential_secret_ref,
            provider=a.provider,
            upstream_model=a.upstream_model,
            deployment_alias=a.deployment_alias,
            catalog_observed_at=a.catalog_observed_at,
            request_cost_known=True,
            token_id="judge-token",
            minted_at=datetime.now(UTC),
        )
    )
    if failure in ("runtime", "commit"):
        attempt.gateway.failed_releases = 1
    if failure == "commit":
        attempt.session.commit.side_effect = OSError("commit")
    else:
        method = "prepare" if failure == "mint" else "runtime"
        original = getattr(attempt.gateway, method)

        async def fail_last(request: Any) -> Any:
            """Fail the last seat after its predecessor has minted."""
            if request.job_id == c.route_id:
                raise OSError(failure)
            return await original(request)

        monkeypatch.setattr(attempt.gateway, method, fail_last)
    with pytest.raises(OSError, match=failure):
        await attempt.activate()
    released = [route.job_id for route in attempt.gateway.released]
    assert sorted(released) == sorted(
        [b.route_id] if failure == "mint" else [b.route_id, c.route_id]
    )
    assert judge not in released
    assert a.token_id == "existing"


@pytest.mark.parametrize(
    "failure", ["mint", "runtime", "commit", "replacement", "mixed"]
)
async def test_failed_revoke_survives_rollback(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Retry failed revokes through cleanup without ending a newer or adopted key."""
    attempt = Attempt(monkeypatch)
    adopted, first, last = attempt.routes
    adopted.token_id, adopted.minted_at = "adopted", datetime.now(UTC)
    attempt.gateway.failed_releases = 1 if failure == "mixed" else 2
    session = attempt.session
    committed: list[set[str]] = []

    def rollback() -> None:
        """Revert uncommitted token fields and allow a replacement to win the lock."""
        for route in (first, last):
            route.token_id = route.minted_at = route.ended_at = None
        if failure == "replacement":
            first.token_id, first.minted_at = "replacement", datetime.now(UTC)

    def commit() -> None:
        """Snapshot the cleanup transaction after a failed activation."""
        if failure == "commit" and not session.rollback.await_count:
            raise OSError("commit")
        committed.append({r.role for r in attempt.routes if r.ended_at is not None})

    session.rollback.side_effect = rollback
    session.commit.side_effect = commit
    if failure != "commit":
        method = "runtime" if failure in ("runtime", "mixed") else "prepare"
        original = getattr(attempt.gateway, method)

        async def fail_last(request: Any) -> Any:
            """Break the final seat before or after minting its key."""
            if request.job_id == last.route_id:
                raise OSError(failure)
            return await original(request)

        monkeypatch.setattr(attempt.gateway, method, fail_last)
    with pytest.raises(OSError, match=failure):
        await attempt.activate()
    session.rollback.assert_awaited_once()
    assert adopted.token_id == "adopted" and adopted.ended_at is None
    if failure == "replacement":
        assert first.token_id == "replacement" and first.ended_at is None
        assert not session.sync_session.info.get(CLEANUP_KEY)
        return
    pending = [first] if failure in ("mint", "mixed") else [first, last]
    assert committed == [{route.role for route in pending}]
    assert session.sync_session.info[CLEANUP_KEY] is True
    if failure == "mint":
        assert not await attempt.service._revoke_plugin_route(attempt.gateway, first)
        assert first.ended_at is not None and first.released_at is None
    for route in pending:
        assert route.token_id is None
        assert route.released_at is None
        assert await attempt.service._revoke_plugin_route(attempt.gateway, route)
        assert attempt.gateway.released[-1].key_alias == f"ge-job-{route.route_id}"
        assert route.released_at is not None


async def test_unminted_seat_frozen_on_another_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale gateway binding does not imply that a key is live."""
    attempt = Attempt(monkeypatch)
    attempt.routes[0].gateway_id = "https://before.test"
    with pytest.raises(
        plugin_runs.PluginRunUnavailable, match="frozen on another gateway"
    ):
        await attempt.activate()
    assert attempt.gateway.prepared == []


@pytest.mark.parametrize(
    "problem, error",
    [
        ("stale", store.StaleRun),
        ("disabled", plugin_runs.PluginRunUnavailable),
        ("owner", CredentialForbidden),
        ("revision", CredentialUnusable),
        ("ended", plugin_runs.PluginRunUnavailable),
        ("missing", plugin_runs.PluginRunUnavailable),
        ("expired", plugin_runs.PluginRunUnavailable),
        ("alias", plugin_runs.PluginRunUnavailable),
        ("protocol", plugin_runs.PluginRunUnavailable),
        ("credential", plugin_runs.PluginRunUnavailable),
    ],
)
async def test_unusable_seat_does_not_mint(
    monkeypatch: pytest.MonkeyPatch, problem: str, error: type[Exception]
) -> None:
    """Reject stale ownership and stale routes before disclosing a key."""
    attempt = Attempt(monkeypatch)
    route = attempt.routes[0]
    if problem == "stale":
        attempt.job.workflow_run_id = "new"
    elif problem == "disabled":
        attempt.service._services.settings.cheaperinference_byok_enabled = False
    elif problem == "owner":
        attempt.keys[0].user_id = "other"
    elif problem == "revision":
        attempt.keys[0].secret_ref = "vault/replacement"
    elif problem == "ended":
        route.ended_at = datetime.now(UTC)
    elif problem == "expired":
        route.token_id = "old"
        route.minted_at = datetime.now(UTC) - timedelta(days=30)
    elif problem == "alias":
        route.cli_model = attempt.routes[1].cli_model
    elif problem == "protocol":
        route.protocol = "anthropic_compatible"
    elif problem == "credential":
        route.credential_id = attempt.keys[1].credential_id
    else:
        attempt.routes.clear()
    with pytest.raises(error):
        await attempt.activate()
    assert attempt.gateway.prepared == []


async def test_no_gateway_for_proxy_or_legacy_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job with no BYOK bindings needs no route manager."""
    attempt = Attempt(monkeypatch)
    attempt.service._services.gateway_route_lifecycle = None
    attempt.routes.clear()
    for seat in attempt.grants:
        seat.binding = None
    attempt.grants[0].binding = {
        "provider": "deepseek",
        "kind": "api_proxy",
        "route": "proxy",
        "protocol": "chat_completions",
        "harness": "pi",
        "version": "1.10.0",
        "model": "deepseek-flash",
        "effort": None,
    }
    assert await attempt.activate() == {}
    attempt.service._services.secrets.get.assert_not_awaited()
