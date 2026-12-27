"""One hosted attempt's seat keys, kept across worker retries and apart from grading."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4, uuid5

import pytest
from judge_gateway_stubs import KeyMinter, _service
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.evaluator import _EvaluatorCompiler

from ge_api.db.tables import (
    HarnessReleaseRow,
    JobCredential,
    JobEnv,
    JobSeatCredential,
    JobSubmission,
    JobTeamLineup,
    JobTeamSeat,
    PluginRunGatewayRoute,
    UserCredential,
)
from ge_api.schemas import RunGroupLaunchRequest
from ge_api.services import gateway_activation, signed_tokens, team_submission
from ge_api.services.api_proxy import proxy_signing_key
from ge_api.services.credentials import CredentialForbidden, CredentialUnusable
from ge_api.services.gateway_cleanup import CLEANUP_KEY
from ge_cli_core.models.model_shapes import login_deployment_alias
from ge_cli_core.scrubber import Scrubber, scrub_materials
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.gcp_batch.manifest import BatchPhase, SecretPayload
from ge_core.harbor.team_contract import TEAM_SEATS_FILE
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.models.market import CredentialSource, is_delivery_eligible
from ge_core.ports.model_gateway import ModelPrice
from ge_core.ports.runner import RunStatus, TeamExecutionDescriptor
from ge_core.run_plugins import DEFAULT_ROLE, JUDGE_ROLE, role_route_id
from ge_core.runner_images import RunnerPreparationFailed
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
        monkeypatch.setattr(gateway_activation, "ensure_login_model", self.register)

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
                cli_model=model,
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

    def owner_paid(self, name: str, model: str, **binding: Any) -> None:
        """Store a Pi seat the platform's gateway serves with no saved key, as a launch
        writes it."""
        provider = CredentialProvider(model.partition("/")[0].replace("-", "_"))
        role = f"seat/{name}"
        entry = binding.get("self_hosted", {}).get("entry", model)
        route_id = uuid5(self.job.job_id, role)
        self.grants.append(
            JobSeatCredential(
                job_id=self.job.job_id,
                seat_name=name,
                credential_id=None,
                binding={
                    "provider": provider.value,
                    "kind": None,
                    "route": "byok",
                    "protocol": "chat_completions",
                    "harness": "pi",
                    "version": "1.10.0",
                    "model": model,
                    "effort": None,
                    **binding,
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
                cli_model=model,
                protocol="openai_compatible",
                secret_ref=self.gateway.secret_ref(route_id),
                provider=provider,
                upstream_model=model,
                deployment_alias=entry,
                request_cost_known=False,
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
    """Grant the seat's real model, price and payer even when a login is shared."""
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
        assert request.model == alias == "deepseek/deepseek-flash"
        assert request.deployment_alias == login_deployment_alias(
            UUID(int=rate), "deepseek/deepseek-flash"
        )
        assert runtime.key == f"sk-{route_id}"
        assert runtime.model_pricing == {"input": rate, "output": 4}
    assert attempt.gateway.released == []


async def test_a_job_launched_for_the_hub_keeps_its_made_up_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored route that froze the name the hub translates still gets its key."""
    attempt = Attempt(monkeypatch)
    _only_owner_paid(attempt)
    names = [f"ge-seat-{route.route_id}" for route in attempt.routes]
    for route, name in zip(attempt.routes, names, strict=True):
        route.cli_model = name
    first = await attempt.activate()
    assert [name for name, _ in first.values()] == names
    assert [
        (request.model, request.deployment_alias)
        for request in attempt.gateway.prepared
    ] == list(zip(names, (OWNER_MODEL, DEEPSEEK_MODEL), strict=True))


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
        route.cli_model = f"ge-seat-{attempt.routes[1].route_id}"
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


async def test_pause_allows_fresh_mint_after_old_keys_expire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pause resets active seats and leaves a judge and ended route alone."""
    attempt = Attempt(monkeypatch)
    await attempt.activate()
    held = attempt.routes.pop()
    held.ended_at = datetime.now(UTC)
    attempt.grants.pop()
    judge = PluginRunGatewayRoute(
        run_id=attempt.job.job_id, role=JUDGE_ROLE, token_id="judge-token"
    )
    for row in attempt.routes:
        row.minted_at = datetime.now(UTC) - timedelta(days=20)

    def matching(statement: Any) -> list[PluginRunGatewayRoute]:
        """Apply the hand-back's actual seat predicate to this attempt's routes."""
        keep = _EvaluatorCompiler(PluginRunGatewayRoute).process(statement.whereclause)
        return [row for row in [*attempt.routes, held, judge] if keep(row) is True]

    monkeypatch.setattr(store, "held_by_a_paused_group", AsyncMock(return_value=True))
    monkeypatch.setattr(store, "defer_unstarted_launch", AsyncMock())
    attempt.session.scalars.side_effect = matching
    assert await attempt.service._stopped_before_launch(attempt.session, attempt.job)
    assert held.token_id and judge.token_id == "judge-token"
    assert all(row.token_id is None and row.minted_at is None for row in attempt.routes)
    attempt.session.scalars.side_effect = attempt.rows
    assert set(await attempt.activate()) == {"a", "b"}
    assert len(attempt.gateway.prepared) == 5


OWNER_MODEL = "openrouter/inclusionai/ling-3.0-flash"
#: A Codex sign-in's binding, where it differs from a gateway key's.
LOGIN = {
    "provider": "openai",
    "kind": "oauth_subscription",
    "route": "login",
    "protocol": "responses",
    "harness": "codex",
    "version": "0.178.0",
    "model": "gpt-6-luna",
}
DEEPSEEK_MODEL = "deepseek/deepseek-v4-flash"


def _only_owner_paid(attempt: Attempt) -> None:
    """Leave *attempt* two seats on two providers' models, neither on a saved key."""
    attempt.grants.clear()
    attempt.routes.clear()
    attempt.owner_paid("open", OWNER_MODEL)
    attempt.owner_paid("deep", DEEPSEEK_MODEL)
    now = datetime.now(UTC)
    listed = [
        SimpleNamespace(
            provider_model_id=model.partition("/")[2],
            harbor_model_name=model,
            price=ModelPrice(Decimal(cost) / 10**6, Decimal(cost + 2) / 10**6, now),
        )
        for model, cost in ((OWNER_MODEL, 3), (DEEPSEEK_MODEL, 1))
    ]
    attempt.service._model_catalogs = SimpleNamespace(
        catalog=AsyncMock(return_value=SimpleNamespace(models=listed))
    )


async def test_an_owner_paid_seat_mints_on_the_gateways_own_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No saved key is read or registered, so its switch being off stops nothing, and
    each key names the entry an ordinary run's names at today's price."""
    attempt = Attempt(monkeypatch)
    _only_owner_paid(attempt)
    attempt.service._services.settings.cheaperinference_byok_enabled = False
    first = await attempt.activate()
    assert await attempt.activate() == first
    assert [
        (request.job_id, request.user_id, request.model, request.deployment_alias)
        for request in attempt.gateway.prepared
    ] == [
        # The platform's entry already has the model's name, so the key names no other.
        (uuid5(attempt.job.job_id, "seat/open"), "alice", OWNER_MODEL, None),
        (uuid5(attempt.job.job_id, "seat/deep"), "alice", DEEPSEEK_MODEL, None),
    ]
    assert {name: runtime.model_pricing for name, (_, runtime) in first.items()} == {
        "open": {"input": 3, "output": 5},
        "deep": {"input": 1, "output": 3},
    }
    attempt.register.assert_not_awaited()
    attempt.service._services.secrets.get.assert_not_awaited()


SELF_HOSTED_MODEL = "self-hosted/unsloth/Qwen2.5-7B"
#: What a launch froze of that model, in the binding.
SELF_HOSTED = {
    "entry": "sh-0a1b2c3d-qwen2.5-7b",
    "quantization": "Q8_0",
    "context_length": 32768,
    "sampling": {"temperature": 0.5, "top_k": 20},
    "load_settings": {},
}


async def test_a_self_hosted_seat_mints_on_its_endpoints_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI asks for the model's own name and the key names the entry serving it, as
    on an ordinary run; its tokens cost nothing."""
    attempt = Attempt(monkeypatch)
    attempt.grants.clear()
    attempt.routes.clear()
    attempt.owner_paid("local", SELF_HOSTED_MODEL, self_hosted=SELF_HOSTED)
    [(alias, runtime)] = (await attempt.activate()).values()
    [request] = attempt.gateway.prepared
    assert (request.model, request.deployment_alias) == (
        SELF_HOSTED_MODEL,
        "sh-0a1b2c3d-qwen2.5-7b",
    )
    assert alias == SELF_HOSTED_MODEL
    assert runtime.model_pricing == {"input": 0, "output": 0}


@pytest.mark.parametrize(
    "harness, sent",
    [
        ("apex-swe-integration", {"sampling_temperature": 0.5}),
        ("pi", {}),
    ],
    ids=["sends its own", "leaves it to the gateway"],
)
async def test_a_harness_that_sends_its_own_sampling_gets_the_self_hosted_models(
    monkeypatch: pytest.MonkeyPatch, harness: str, sent: dict[str, float]
) -> None:
    """The gateway cannot replace a value a request carries, so such an agent is handed
    the model's, as an ordinary run's is; no other agent gets an option."""
    attempt = Attempt(monkeypatch)
    row = JobTeamSeat(cli=harness, options={}, harness_version=None)
    session: Any = SimpleNamespace(get=AsyncMock(return_value=row))
    seat = JobSeatCredential(
        job_id=attempt.job.job_id,
        seat_name="local",
        binding={
            "kind": None,
            "harness": harness,
            "model": SELF_HOSTED_MODEL,
            "effort": None,
            "self_hosted": SELF_HOSTED,
        },
    )
    run = await attempt.service._seat_run(
        session, seat, SELF_HOSTED_MODEL, "https://gateway.test"
    )
    options = {k: v for k, v in run.kwargs.items() if k.startswith("sampling_")}
    assert options == sent


@pytest.mark.parametrize(
    "column, value",
    [
        ("credential_id", UUID(int=1)),
        ("model", "openrouter/other"),
        ("upstream_model", "openrouter/other"),
        ("deployment_alias", "openrouter/other"),
        ("provider", CredentialProvider.DEEPSEEK),
        ("protocol", "anthropic_compatible"),
        ("cli_model", "ge-seat-other"),
    ],
)
async def test_an_owner_paid_route_that_is_not_its_seats_does_not_mint(
    monkeypatch: pytest.MonkeyPatch, column: str, value: Any
) -> None:
    """The seat's frozen binding decides what the owner's keys are spent on."""
    attempt = Attempt(monkeypatch)
    _only_owner_paid(attempt)
    setattr(attempt.routes[0], column, value)
    with pytest.raises(plugin_runs.PluginRunUnavailable):
        await attempt.activate()
    assert attempt.gateway.prepared == []


async def test_a_saved_keys_seat_never_mints_on_the_owners_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A binding frozen on a user's key stops the seat when its row names no key, even
    beside a route that otherwise fits the owner's."""
    attempt = Attempt(monkeypatch)
    _only_owner_paid(attempt)
    attempt.grants[0].binding = {**(attempt.grants[0].binding or {}), "kind": "api_key"}
    with pytest.raises(plugin_runs.PluginRunUnavailable):
        await attempt.activate()
    assert attempt.gateway.prepared == []


async def test_a_failed_launch_releases_an_owner_paid_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key minted before a later seat fails is revoked, as a saved key's is."""
    attempt = Attempt(monkeypatch)
    _only_owner_paid(attempt)
    attempt.routes[1].model = "deepseek/other"
    with pytest.raises(plugin_runs.PluginRunUnavailable):
        await attempt.activate()
    first = uuid5(attempt.job.job_id, "seat/open")
    assert [route.job_id for route in attempt.gateway.released] == [first]


class Launch(Attempt):
    """Capture a typed team launch at the worker's runner boundary."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Leave credential resolution and activation real and isolate external I/O."""
        super().__init__(monkeypatch)
        #: The saved keys the sign-in refresh asked for.
        self.looked_up: set[UUID] = set()
        #: What the release catalog recorded for a picked version.
        self.artifact: dict[str, Any] | None = None
        self.job.kind = "harbor_run"
        self.job.attempts = 2
        self.job.status = RunStatus.RUNNING
        self.job.harbor_job_config["n_attempts"] = 1
        self.seats = [
            JobTeamSeat(
                job_id=self.job.job_id,
                seat_name=grant.seat_name,
                cli="pi",
                model="deepseek-flash",
                options={},
                is_scripted=False,
                is_override=False,
            )
            for grant in self.grants
        ]
        self.seats.append(
            JobTeamSeat(
                job_id=self.job.job_id,
                seat_name="script",
                cli="script",
                is_scripted=True,
            )
        )
        self.lineup = JobTeamLineup(
            job_id=self.job.job_id,
            lineup_digest="sha256:" + "b" * 64,
            source_task_digest="sha256:" + "a" * 64,
            n_seats=len(self.seats),
            effective_team={
                "members": [
                    {"name": seat.seat_name, "cli": seat.cli, "model": seat.model}
                    for seat in self.seats
                ]
            },
        )
        self.runner = SimpleNamespace(
            submit=AsyncMock(side_effect=store.StaleRun("submitted"))
        )
        service = self.service
        service._services.settings.bundle_root = None
        service._services.storage = None
        service._runner_for = lambda _job: self.runner
        service._placement_observer = lambda _job, _runner: None
        service._sessionmaker = MagicMock(
            side_effect=AssertionError("nested transaction")
        )
        service._nack = AsyncMock()
        self.fail = AsyncMock()
        monkeypatch.setattr(store, "fail_unstarted_launch", self.fail)
        results: dict[str, Any] = {
            "_stopped_before_launch": False,
            "_owner_suspended": False,
            "_prepare_pledge_quote": None,
            "_bound_bundle_cache": None,
            "_capture_log_redaction_context": None,
            "_task_secret_names": set(),
            "_task_secrets": ({}, ()),
            "_prepared_launch_runner": self.runner,
        }
        for method, result in results.items():
            setattr(service, method, AsyncMock(return_value=result))
        monkeypatch.setattr("ge_worker.service.prepare_task_job", AsyncMock())
        monkeypatch.setattr("ge_worker.service.prepare_grading_retry", AsyncMock())

    def get(self, kind: type, key: UUID, **kwargs: Any) -> Any:
        """Read frozen lineup metadata without reaching any live database."""
        if kind is JobTeamLineup:
            return self.lineup if key == self.lineup.job_id else None
        if kind is JobTeamSeat:
            return next(s for s in self.seats if (s.job_id, s.seat_name) == key)
        return super().get(kind, key, **kwargs)

    def rows(self, statement: Any) -> list[Any]:
        """Match the stored roster and login set, delegating route reads."""
        kind = statement.column_descriptions[0]["entity"]
        if kind is JobTeamSeat:
            return self.seats
        if kind is UserCredential:
            self.looked_up = set(
                next(iter(statement.whereclause.get_children())).right.value
            )
            return [key for key in self.keys if key.credential_id in self.looked_up]
        return super().rows(statement)

    def credential(self, statement: Any) -> Any:
        """Serve the claim read as well as credential lookups."""
        entity = statement.column_descriptions[0]["entity"]
        if entity is JobSubmission:
            return self.job
        if entity is HarnessReleaseRow:
            return self.artifact
        return super().credential(statement)

    def seat(self, i: int, name: str, binding: dict[str, Any], **row: Any) -> None:
        """Add one seat on its own saved key, as a launch stores it."""
        key = UserCredential(
            credential_id=UUID(int=i),
            provider=CredentialProvider(binding["provider"]),
            kind=CredentialKind(binding["kind"]),
            user_id="alice",
            label=name,
            secret_ref=f"vault/seat-material-{i}-abcdef0123",
            expires_at=datetime.now(UTC) + timedelta(days=3),
        )
        if binding["route"] == "proxy":
            key.proxy_url = "https://proxy.example.org"
            key.proxy_models = [binding["model"]]
        self.keys.append(key)
        self.seats.append(
            JobTeamSeat(
                seat_name=name,
                job_id=self.job.job_id,
                cli=binding["harness"],
                model=binding["model"],
                reasoning=binding["effort"],
                is_scripted=False,
                is_override=False,
                **{"options": {}, **row},
            )
        )
        self.grants.append(
            JobSeatCredential(
                job_id=self.job.job_id,
                seat_name=name,
                credential_id=key.credential_id,
                binding=binding,
            )
        )
        self.lineup.n_seats = len(self.seats)

    async def launch(self, *, approved: bool = True) -> None:
        """Run the worker through submission without a live runner."""
        descriptor = TeamExecutionDescriptor(
            schema_version=1,
            harness="team-harness",
            contract_id=uuid4(),
            task_digest=self.lineup.source_task_digest,
            package_fingerprint="c" * 64,
            lineup_digest=self.lineup.lineup_digest,
            contract_digest="sha256:" + "d" * 64,
            seat_count=self.lineup.n_seats,
        )
        await self.service.claim_and_launch(
            self.session,
            claimed_job=self.job,
            run_id="owner",
            team_execution=descriptor if approved else None,
        )


async def test_launch_delivers_minted_seats_without_a_shared_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner receives one private grant per model seat and none for a script."""
    attempt = Launch(monkeypatch)
    sources = []

    def record_source() -> None:
        """Observe the stored source at the seat activation commit."""
        if attempt.gateway.prepared:
            sources.append(attempt.job.credential_source)

    attempt.session.commit.side_effect = record_source
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch()
    spec = attempt.runner.submit.await_args.args[0]
    assert spec.team_roles is not None
    assert spec.team_roles.contract_digest == "sha256:" + "d" * 64
    assert set(spec.team_roles.seats) == {"a", "b", "c"}
    for route in attempt.routes:
        seat = spec.team_roles.seats[route.role.removeprefix("seat/")]
        assert seat.gateway_runtime.key == f"sk-{route.route_id}"
    wire = json.loads(SecretPayload.for_phase(spec, BatchPhase.AGENT).model_dump_json())
    for name, rate in (("a", 1), ("b", 1), ("c", 2)):
        assert wire["team_roles"]["seats"][name].get("binding") == {
            "protocol": "chat_completions",
            "allowed_model": "deepseek-flash",
            "served_model": "deepseek/deepseek-flash",
            "channel_kind": "byok",
            "upstream_base": "https://gateway.test",
            "auth_mode": "bearer",
            "model_pricing": {"input": rate, "output": 4},
        }
    assert spec.extra_env == {}
    assert spec.gateway_runtime is spec.credential is None
    assert not attempt.gateway.released
    assert sources == [CredentialSource.BYO_API_KEY]
    assert spec.credential_source is CredentialSource.BYO_API_KEY
    attempt.service._run_redaction_secrets = AsyncMock(return_value=[])
    source, _, _ = await attempt.service._credential_provenance(
        attempt.session, attempt.job
    )
    assert source is CredentialSource.BYO_API_KEY
    assert is_delivery_eligible(source)


def _seat_rows(attempt: Launch, *names: str) -> None:
    """Give the named owner-paid grants their roster rows and members."""
    bindings = {grant.seat_name: grant.binding or {} for grant in attempt.grants}
    attempt.seats = [seat for seat in attempt.seats if seat.seat_name in bindings]
    attempt.seats += [
        JobTeamSeat(
            job_id=attempt.job.job_id,
            seat_name=name,
            cli="pi",
            model=bindings[name]["model"],
            gateway="litellm",
            options={},
            is_scripted=False,
        )
        for name in names
    ]
    attempt.lineup.n_seats = len(attempt.seats)
    attempt.lineup.effective_team["members"] = [
        {"name": seat.seat_name, "cli": seat.cli, "model": seat.model}
        for seat in attempt.seats
    ]


@pytest.mark.parametrize(
    "user, source",
    [
        (None, CredentialSource.OWNER_KEYS),
        ("key", CredentialSource.BYO_API_KEY),
        ("login", CredentialSource.BYO_OAUTH),
    ],
    ids=["owner only", "with a key", "with a sign-in"],
)
async def test_a_launch_delivers_owner_paid_seats_and_names_who_pays(
    monkeypatch: pytest.MonkeyPatch, user: str | None, source: CredentialSource
) -> None:
    """The job is the owner's only when they pay for every model seat. A user's seat
    beside them is looked up for refresh and hidden from the log, and only it is."""
    attempt = Launch(monkeypatch)
    user_seats, user_routes = attempt.grants[:1], attempt.routes[:1]
    _only_owner_paid(attempt)
    if user == "key":
        attempt.grants += user_seats
        attempt.routes += user_routes
    _seat_rows(attempt, "open", "deep")
    if user == "login":
        binding = {**(user_seats[0].binding or {}), **LOGIN}
        attempt.seat(1, "a", binding)
        attempt.keys = attempt.keys[-1:]
        members = attempt.lineup.effective_team["members"]
        members.append({"name": "a", "cli": "codex", "model": LOGIN["model"]})
    refresh = AsyncMock(return_value={})
    monkeypatch.setattr("ge_worker.service.refresh_due_sign_ins", refresh)
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch()
    spec = attempt.runner.submit.await_args.args[0]
    seats = spec.team_roles.seats
    assert set(seats) == {"open", "deep"} | ({"a"} if user else set())
    for name, model in (("open", OWNER_MODEL), ("deep", DEEPSEEK_MODEL)):
        seat = seats[name]
        assert seat.credential is None
        assert (
            seat.gateway_runtime.key
            == f"sk-{uuid5(attempt.job.job_id, 'seat/' + name)}"
        )
        assert seat.binding.allowed_model == model.partition("/")[2]
    assert spec.credential_source is attempt.job.credential_source is source
    injected = attempt.service._capture_log_redaction_context.await_args.args[-1]
    assert injected == attempt.looked_up == ({UUID(int=1)} if user else set())
    refreshed = [call.args[2] for call in refresh.await_args_list]
    assert refreshed == ([{UUID(int=1): "alice"}] if user == "login" else [])


async def test_launcher_delivers_each_gateway_seats_private_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Launcher jobs use their frozen grants without a hosted roster or raw API key."""
    attempt = Launch(monkeypatch)
    attempt.job.environment = "gcpbatch"
    attempt.job.harbor_job_config["start_sh"] = {
        "gateway_seats": {
            seat.seat_name: {
                "credential_id": str(seat.credential_id),
                "binding": seat.binding,
            }
            for seat in attempt.grants[:2]
        }
    }
    meter = attempt.service._services.settings.meter
    meter.runtime_base_url_for = lambda lane: "https://inference.example"
    meter.cloud_unreachable_host = lambda lane: None
    monkeypatch.setattr("ge_worker.service.wake_gateway_at_launch", lambda origin: None)
    attempt.service._task_secrets.return_value = ({"OTHER_LOGIN": "stand-in"}, ())
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch(approved=False)
    spec = attempt.runner.submit.await_args.args[0]
    assert spec.team_execution is spec.team_roles is None
    assert spec.task_secrets == {
        "OTHER_LOGIN": "stand-in",
        "TEAM_SEAT_A_KEY": f"sk-{attempt.routes[0].route_id}",
        "TEAM_SEAT_A_URL": "https://inference.example",
        "TEAM_SEAT_A_AUTH": "bearer",
        "TEAM_SEAT_B_KEY": f"sk-{attempt.routes[1].route_id}",
        "TEAM_SEAT_B_URL": "https://inference.example",
        "TEAM_SEAT_B_AUTH": "bearer",
    }
    assert "sk-" not in json.dumps(spec.harbor_job_config)
    assert [req.model for req in attempt.gateway.prepared] == [
        "deepseek/deepseek-flash"
    ] * 2


async def test_openai_gateway_seat_keeps_client_model_and_lane_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unpriced OpenAI-compatible grant still needs the exact client wire."""
    attempt = Launch(monkeypatch)
    attempt.keys[1].provider = CredentialProvider.OPENAI
    seat, grant, route = attempt.seats[2], attempt.grants[2], attempt.routes[2]
    seat.cli, seat.model = "pi", "gpt-6-luna"
    attempt.lineup.effective_team["members"][2].update(cli=seat.cli, model=seat.model)
    assert grant.binding
    grant.binding.update(
        provider="openai",
        harness="pi",
        version="1.10.0",
        model="openai/gpt-6-luna",
        protocol="chat_completions",
    )
    route.provider = CredentialProvider.OPENAI
    route.model = route.cli_model = route.upstream_model = "openai/gpt-6-luna"
    route.deployment_alias = login_deployment_alias(grant.credential_id, route.model)
    route.input_cost_per_token = route.output_cost_per_token = None
    attempt.service._services.settings.meter.runtime_base_url_for = lambda _: (
        "https://lane.test/"
    )
    monkeypatch.setattr("ge_worker.service.wake_gateway_at_launch", lambda origin: None)
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch()
    spec = attempt.runner.submit.await_args.args[0]
    wire = json.loads(spec.team_roles.model_dump_json())
    assert wire["seats"]["c"].get("binding") == {
        "protocol": "chat_completions",
        "allowed_model": "gpt-6-luna",
        "served_model": "openai/gpt-6-luna",
        "channel_kind": "byok",
        "upstream_base": "https://lane.test",
        "auth_mode": "bearer",
        "model_pricing": None,
    }


async def test_insecure_seat_runtime_rolls_back_new_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not publish HTTP or strand a new grant after a binding error."""
    attempt = Launch(monkeypatch)
    attempt.service._services.settings.meter.runtime_base_url_for = lambda _: (
        "http://lane.test"
    )
    attempt.runner.submit.side_effect = RuntimeError("unexpected submit")
    await attempt.launch()
    assert not attempt.runner.submit.called
    assert {row.job_id for row in attempt.gateway.released} == {
        row.route_id for row in attempt.routes
    }


async def test_pre_submit_cancellation_releases_only_new_seats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation during the last mint leaves an adopted seat alone."""
    import asyncio

    attempt = Launch(monkeypatch)
    adopted = attempt.routes[0]
    adopted.token_id = f"token-{adopted.route_id}"
    adopted.minted_at = datetime.now(UTC)
    runtime = attempt.gateway.runtime

    async def cancel_last(route: Any) -> Any:
        """Cancel while fetching the newly minted seat key."""
        if route.job_id == attempt.routes[-1].route_id:
            raise asyncio.CancelledError()
        return await runtime(route)

    monkeypatch.setattr(attempt.gateway, "runtime", cancel_last)
    with pytest.raises(asyncio.CancelledError):
        await attempt.launch()
    assert {r.job_id for r in attempt.gateway.released} == {
        row.route_id for row in attempt.routes[1:]
    }
    assert adopted.token_id
    assert not attempt.runner.submit.called


def _add_proxy_judge(
    attempt: Launch, monkeypatch: pytest.MonkeyPatch
) -> UserCredential:
    """Supply a separately selected judge on a saved private proxy."""
    monkeypatch.setenv("GE_WORKER_TASK_QA_API_URL", "https://api.example.org")
    judge = UserCredential(
        credential_id=UUID(int=8),
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_PROXY,
        user_id="alice",
        label="judge",
        secret_ref="vault/judge-material-abcdef0123",
        tailnet_id=uuid4(),
        proxy_url="https://inference.example.org",
        proxy_models=["gpt-6-luna"],
    )
    attempt.keys.append(judge)
    attempt.job.credentials = [
        JobCredential(role=CredentialRole.JUDGE, credential_id=judge.credential_id)
    ]
    attempt.job.env = [
        JobEnv(name="REWARDKIT_JUDGE", value="codex"),
        JobEnv(name="REWARDKIT_MODEL", value="openai/gpt-6-luna"),
    ]
    attempt.service._services.secrets.get.side_effect = lambda ref: f"synthetic-{ref}"
    return judge


def _claims(key: UserCredential, material: Any) -> dict[str, Any]:
    """Verify the grant using the synthetic proxy key, as the relay does."""
    signing = proxy_signing_key(key, f"synthetic-{key.secret_ref}")
    token = material.env[material.proxy_key_env]
    data = signed_tokens.verified(token, signing, "cli-proxy", ["sub", "jti"])
    return json.loads(data["sub"])


@pytest.mark.parametrize(
    "local, operator",
    [(True, False), (False, False), (False, True)],
    ids=["local", "batch", "batch with an operator record"],
)
async def test_team_regrade_delivers_only_the_mediated_judge(
    monkeypatch: pytest.MonkeyPatch, local: bool, operator: bool
) -> None:
    """A Batch regrade drops agents, and a local one can still name team-harness.
    Only a source with an operator's record needs that operator to grade it."""
    from ge_core.config import GcpBatchSettings

    attempt = Launch(monkeypatch)
    judge = _add_proxy_judge(attempt, monkeypatch)
    attempt.job.source_agent_job_id = attempt.lineup.job_id
    attempt.job.job_id = uuid4()
    attempt.job.retry_of_trial_id = uuid4()
    attempt.job.harbor_job_config["source_jobs"] = [
        {"action": "regrade", "type": "local" if local else "cas", "path": None}
    ]
    if not local:
        del attempt.job.harbor_job_config["agents"]
        attempt.job.environment = "gcpbatch"
    if operator:
        revision = str(uuid4())
        attempt.job.harbor_job_config["team_execution"] = {"contract_id": revision}
        attempt.service._require_job_compose = AsyncMock()
        attempt.service._services.settings.gcpbatch = GcpBatchSettings(
            team_operator=dict(
                contract_id=revision,
                image="registry.example/operator@sha256:" + "d" * 64,
                agent="example:Agent",
                environment="example:Environment",
                verifier="example:Verifier",
            )
        )
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch(approved=local)
    spec = attempt.runner.submit.await_args.args[0]
    assert spec.team_roles is spec.team_execution is None
    assert attempt.job.credential_source is CredentialSource.BYO_API_KEY
    assert spec.credential is spec.gateway_runtime is spec.litellm_key is None
    assert spec.team_regrade is operator
    assert not attempt.gateway.prepared
    payload = SecretPayload.for_phase(spec, BatchPhase.GRADER)
    assert "team_roles" not in payload.model_dump()
    assert payload.judge_credential is not None
    assert payload.judge_credential.proxy_key_env is not None
    claims = _claims(judge, payload.judge_credential)
    assert claims["kind"] == "team"
    assert claims["role"] == "judge" and claims["seat"] is None
    assert claims["subject"] == str(attempt.job.job_id)
    assert claims["models"] == ["gpt-6-luna"] and claims["protocol"] == "responses"
    materials = set(scrub_materials(payload))
    assert (
        payload.judge_credential.env[payload.judge_credential.proxy_key_env]
        in materials
    )
    assert materials.issubset(payload.judge_credential.env.values())
    assert "synthetic-" not in str(scrub_materials(payload))
    # As with any ordinary job, a plain team's private channels are its spec's own.
    assert ("judge_credential" in set(spec.model_dump())) is not operator
    assert "team_regrade" not in set(spec.model_dump())


async def test_shared_refresh_and_independent_mixed_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the worker, vault mapping, proxy signer and phase codec together."""
    attempt = Launch(monkeypatch)
    judge = _add_proxy_judge(attempt, monkeypatch)
    refresh = AsyncMock(return_value={})
    monkeypatch.setattr("ge_worker.service.refresh_due_sign_ins", refresh)
    for i, name, kind, mode in (
        (4, "lead", CredentialKind.OAUTH_SUBSCRIPTION, "login"),
        (4, "delayed", CredentialKind.OAUTH_SUBSCRIPTION, "login"),
        (5, "native", CredentialKind.API_KEY, "native"),
        (6, "proxy", CredentialKind.API_PROXY, "proxy"),
        (7, "google", CredentialKind.API_KEY, "gemini"),
        (9, "claude", CredentialKind.API_KEY, "native"),
        (10, "claude-proxy", CredentialKind.API_PROXY, "proxy"),
    ):
        google = name == "google"
        provider = CredentialProvider.GOOGLE if google else CredentialProvider.OPENAI
        model, harness, version, protocol = (
            "gpt-6-luna",
            "codex",
            "0.178.0",
            "responses",
        )
        if google:
            model, harness, version, protocol = (
                "gemini-3.8-flash",
                "antigravity-cli",
                "1.4.2",
                "gemini",
            )
        elif name.startswith("claude"):
            provider = CredentialProvider.ANTHROPIC
            model, harness, version, protocol = (
                "claude-opus-5",
                "claude-code",
                "2.1.348",
                "messages",
            )
        key = UserCredential(
            credential_id=UUID(int=i),
            provider=provider,
            kind=kind,
            user_id="alice",
            label=name,
            secret_ref=f"vault/seat-material-{i}-abcdef0123",
            expires_at=datetime.now(UTC) + timedelta(days=3),
        )
        if mode == "proxy":
            key.proxy_url = "https://proxy.example.org"
            key.proxy_models = [model]
        if name != "delayed":
            attempt.keys.append(key)
        attempt.seats.append(
            JobTeamSeat(
                seat_name=name,
                job_id=attempt.job.job_id,
                cli="agy" if google else harness,
                model=f"gemini-api://{model}" if google else model,
                options={},
                is_scripted=False,
            )
        )
        attempt.grants.append(
            JobSeatCredential(
                job_id=attempt.job.job_id,
                seat_name=name,
                credential_id=key.credential_id,
                binding={
                    "provider": provider.value,
                    "kind": kind.value,
                    "route": mode,
                    "protocol": protocol,
                    "harness": harness,
                    "version": version,
                    "model": model,
                    "effort": None,
                },
            )
        )
    attempt.lineup.n_seats = len(attempt.seats)
    attempt.lineup.effective_team["members"] = [
        {"name": seat.seat_name, "cli": seat.cli, "model": seat.model}
        for seat in attempt.seats
    ]
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch()
    spec = attempt.runner.submit.await_args.args[0]
    assert attempt.job.credential_source is CredentialSource.BYO_OAUTH
    assert spec.credential_source is CredentialSource.BYO_OAUTH
    assert refresh.await_count == 1
    assert refresh.await_args is not None
    assert refresh.await_args.args[2] == {UUID(int=4): "alice"}
    assert spec.extra_env == {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "openai/gpt-6-luna",
    }
    payload = SecretPayload.for_phase(spec, BatchPhase.AGENT)
    assert payload.team_roles is not None
    seats = payload.team_roles.seats
    assert set(seats) == {
        "a",
        "b",
        "c",
        "lead",
        "delayed",
        "native",
        "proxy",
        "google",
        "claude",
        "claude-proxy",
    }
    wire = json.loads(payload.model_dump_json())["team_roles"]["seats"]
    assert "binding" not in wire["lead"] and "binding" not in wire["delayed"]
    for name, protocol, model, root, auth in (
        ("native", "responses", "gpt-6-luna", "https://api.openai.com", "bearer"),
        (
            "google",
            "gemini",
            "gemini-3.8-flash",
            "https://generativelanguage.googleapis.com",
            "provider",
        ),
        (
            "claude",
            "messages",
            "claude-opus-5",
            "https://api.anthropic.com",
            "provider",
        ),
        (
            "proxy",
            "responses",
            "gpt-6-luna",
            f"https://api.example.org/api/cli-proxy/{UUID(int=6)}",
            "bearer",
        ),
        (
            "claude-proxy",
            "messages",
            "claude-opus-5",
            f"https://api.example.org/api/cli-proxy/{UUID(int=10)}",
            "bearer",
        ),
    ):
        assert wire[name].get("binding") == {
            "protocol": protocol,
            "allowed_model": model,
            "served_model": model,
            "channel_kind": "proxy" if "proxy" in name else "direct",
            "upstream_base": root,
            "auth_mode": auth,
            "model_pricing": None,
        }
    assert (
        "team_roles"
        not in SecretPayload.for_phase(spec, BatchPhase.GRADER).model_dump()
    )
    assert "upstream_base" not in spec.model_dump_json()
    for name, var, i in (
        ("lead", "CODEX_AUTH_JSON", 4),
        ("delayed", "CODEX_AUTH_JSON", 4),
        ("native", "OPENAI_API_KEY", 5),
        ("google", "GEMINI_API_KEY", 7),
        ("claude", "ANTHROPIC_API_KEY", 9),
    ):
        material = seats[name].credential
        assert material is not None
        assert material.env[var] == f"synthetic-vault/seat-material-{i}-abcdef0123"
    proxy = attempt.get(UserCredential, UUID(int=6))
    seat_claims = _claims(proxy, seats["proxy"].credential)
    assert seat_claims["kind"] == "team" and seat_claims["seat"] == "proxy"
    assert seat_claims["role"] == "agent" and seat_claims["generation"] == "owner"
    assert _claims(judge, payload.judge_credential)["role"] == "judge"
    scrub = Scrubber(scrub_materials(payload))
    scrubbed = scrub(payload.model_dump_json())
    assert "synthetic-" not in scrubbed
    for name in ("proxy", "claude-proxy"):
        credential = wire[name]["credential"]
        assert credential["env"][credential["proxy_key_env"]] not in scrubbed
    assert wire["a"]["gateway_runtime"]["key"] not in scrubbed
    assert "synthetic-" not in spec.model_dump_json()


def _binding(
    harness: str, provider: str, kind: str, route: str, protocol: str, model: str
) -> dict[str, Any]:
    """The frozen binding of a seat with no effort."""
    return {
        "harness": harness,
        "provider": provider,
        "kind": kind,
        "route": route,
        "protocol": protocol,
        "version": None,
        "model": model,
        "effort": None,
    }


async def _launched_runs(attempt: Launch) -> dict[str, dict[str, Any]]:
    """Launch, then read each seat's agent entry off the secret the VM gets."""
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch()
    spec = attempt.runner.submit.await_args.args[0]
    payload = SecretPayload.for_phase(spec, BatchPhase.AGENT)
    wire = json.loads(payload.model_dump_json())["team_roles"]["seats"]
    return {name: seat["run"] for name, seat in wire.items()}


async def test_each_seat_carries_an_ordinary_runs_agent_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every way to pay names Harbor's model, the picked release and options, and the
    variables a hub seat reads its key and address from, with neither one in it."""
    attempt = Launch(monkeypatch)
    _add_proxy_judge(attempt, monkeypatch)
    refresh = AsyncMock(return_value={})
    monkeypatch.setattr("ge_worker.service.refresh_due_sign_ins", refresh)
    codex = ("codex", "openai")
    login = _binding(*codex, "oauth_subscription", "login", "responses", "gpt-6-luna")
    attempt.seat(
        4,
        "login",
        {**login, "version": "0.178.0", "effort": "high"},
        harness_version="0.178.0",
        options={"reasoning_effort": "high", "web_search": "live"},
    )
    proxy = _binding(*codex, "api_proxy", "proxy", "responses", "gpt-6-luna")
    # A seat on the task's own command: its page names no release, so neither does this.
    attempt.seat(5, "proxy", {**proxy, "version": "0.178.0"})
    google = ("antigravity-cli", "google", "api_key", "gemini", "gemini")
    attempt.seat(6, "gemini", _binding(*google, "gemini-3.8-flash"))
    cursor = ("cursor-cli", "cursor", "api_key", "native", "cursor")
    attempt.seat(7, "cursor", _binding(*cursor, "grok-4.7"))
    claude = ("claude-code", "anthropic", "api_key", "native", "messages")
    attempt.seat(9, "native", _binding(*claude, "claude-opus-5"))
    agy = ("antigravity-cli", "antigravity", "api_proxy", "proxy", "openai")
    attempt.seat(10, "agy", _binding(*agy, "gemini-4-neon-high"))
    runs = await _launched_runs(attempt)
    assert set(runs) == {
        *("a", "b", "c", "login", "proxy", "gemini", "cursor", "native", "agy")
    }
    for run in runs.values():
        assert "registry.npmjs.org" in run.pop("setup_hosts")
    openai = {"OPENAI_API_KEY": "{key}", "OPENAI_BASE_URL": "{base_url}/v1"}
    assert runs["login"] == {
        "name": "codex",
        "model_name": "openai/gpt-6-luna",
        "kwargs": {
            "reasoning_effort": "high",
            "web_search": "live",
            "version": "0.178.0",
        },
        "env": {},
        "extra_allowed_hosts": ["chatgpt.com", "auth.openai.com", "api.openai.com"],
    }
    assert runs["proxy"] == {
        "name": "codex",
        "model_name": "openai/gpt-6-luna",
        "kwargs": {},
        "env": openai,
        # The proxy's own host is missing: the hub calls it, and the seat does not.
        "extra_allowed_hosts": ["chatgpt.com", "auth.openai.com"],
    }
    assert runs["a"] == {
        "name": "pi",
        "model_name": "openai/deepseek-flash",
        "kwargs": {"model_api": "openai-completions"},
        "env": openai,
        "extra_allowed_hosts": [],
    }
    assert (runs["gemini"]["model_name"], runs["gemini"]["env"]) == (
        "google/gemini-3.8-flash",
        {
            "GEMINI_API_KEY": "{key}",
            "GOOGLE_GEMINI_BASE_URL": "{base_url}",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        },
    )
    hosts = runs["gemini"]["extra_allowed_hosts"]
    assert "generativelanguage.googleapis.com" not in hosts
    # agy calls it `gemini-4-neon`; the run is stored under the name that was picked.
    assert runs["agy"]["model_name"] == "openai/gemini-4-neon-high"
    assert runs["agy"]["env"]["AGY_LLM_GATEWAY_URL"] == "{base_url}/v1"
    assert (runs["cursor"]["model_name"], runs["cursor"]["env"]) == (
        "cursor/grok-4.7",
        {},
    )
    assert runs["cursor"]["extra_allowed_hosts"] == ["api2.cursor.sh"]
    assert (runs["native"]["model_name"], runs["native"]["env"]) == (
        "claude-opus-5",
        {
            "ANTHROPIC_API_KEY": "{key}",
            "ANTHROPIC_BASE_URL": "{base_url}",
            "DISABLE_AUTOUPDATER": "1",
        },
    )


@pytest.mark.parametrize("recorded", [True, False])
async def test_a_picked_antigravity_release_brings_its_digests(
    monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    """Harbor's installer checks its download by them. With none recorded the picked
    version still goes, so that installer stops the seat and installs no other."""
    attempt = Launch(monkeypatch)
    digest = "sha256:" + "a" * 64
    if recorded:
        attempt.artifact = {"platform_digests": {"linux_x64": digest}}
    google = ("antigravity-cli", "google", "api_key", "gemini", "gemini")
    attempt.seat(
        6,
        "gemini",
        {**_binding(*google, "gemini-3.8-flash"), "version": "1.5.27"},
        harness_version="1.5.27",
    )
    runs = await _launched_runs(attempt)
    pinned = {"version_digests": f"linux_x64={digest}"} if recorded else {}
    assert runs["gemini"]["kwargs"] == {"version": "1.5.27", **pinned}


async def test_a_native_key_runs_with_or_without_an_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenRouter's key goes to its own address. Cursor has none and Junie takes none,
    so each of those CLIs holds its key."""
    attempt = Launch(monkeypatch)
    for i, seat_name, name, harness, protocol, model in (
        (4, "cursor", "cursor", "cursor-cli", "cursor", "grok-4.7"),
        (5, "routed", "openrouter", "archipelago-loop", "chat_completions", "z-ai/m"),
        (6, "junie", "openrouter", "junie", "chat_completions", "z-ai/m"),
    ):
        key = UserCredential(
            credential_id=UUID(int=i),
            provider=CredentialProvider(name),
            kind=CredentialKind.API_KEY,
            user_id="alice",
            label=name,
            secret_ref=f"vault/seat-material-{i}-abcdef0123",
        )
        attempt.keys.append(key)
        attempt.seats.append(
            JobTeamSeat(
                seat_name=seat_name,
                job_id=attempt.job.job_id,
                cli=harness,
                model=model,
                options={},
                is_scripted=False,
            )
        )
        attempt.grants.append(
            JobSeatCredential(
                job_id=attempt.job.job_id,
                seat_name=seat_name,
                credential_id=key.credential_id,
                binding={
                    "provider": name,
                    "kind": "api_key",
                    "route": "direct" if harness == "junie" else "native",
                    "protocol": protocol,
                    "harness": harness,
                    "version": None,
                    "model": model,
                    "effort": None,
                },
            )
        )
    attempt.lineup.n_seats = len(attempt.seats)
    attempt.lineup.effective_team["members"] = [
        {"name": seat.seat_name, "cli": seat.cli, "model": seat.model}
        for seat in attempt.seats
    ]
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch()
    spec = attempt.runner.submit.await_args.args[0]
    seats = SecretPayload.for_phase(spec, BatchPhase.AGENT).team_roles.seats
    cursor, routed, junie = (seats[name] for name in ("cursor", "routed", "junie"))
    assert cursor.binding is None
    assert cursor.credential.env["CURSOR_API_KEY"] == "provider-material"
    assert routed.binding.upstream_base == "https://openrouter.ai/api"
    assert routed.binding.allowed_model == "z-ai/m"
    assert junie.binding is None
    assert junie.credential.env["OPENROUTER_API_KEY"] == "provider-material"
    assert junie.run.model_name == "openrouter/z-ai/m"


@pytest.mark.parametrize("approved", [True, False], ids=["hub", "plain"])
@pytest.mark.parametrize("change", ["missing", "script", "binding", "route", "count"])
async def test_reject_incomplete_or_changed_seat_before_mint(
    monkeypatch: pytest.MonkeyPatch, change: str, approved: bool
) -> None:
    """Missing or invalid grants cannot fall through to ambient auth."""
    attempt = Launch(monkeypatch)
    if change == "missing":
        attempt.grants.pop()
    elif change == "script":
        attempt.grants[0].seat_name = "script"
    elif change == "binding":
        attempt.grants[0].binding = None
    elif change == "count":
        attempt.lineup.n_seats += 1
    else:
        binding = attempt.grants[0].binding
        assert binding is not None
        binding["route"] = "native"
    await attempt.launch(approved=approved)
    assert not attempt.runner.submit.called and not attempt.gateway.prepared
    assert attempt.service._nack.called or attempt.fail.called


@pytest.mark.parametrize("stored", ["nothing", "an operator record"])
async def test_a_team_without_its_stored_launch_runs_no_agent(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """The harness name alone starts nothing, and a job frozen for an operator is
    never run as an ordinary task when its record no longer matches."""
    attempt = Launch(monkeypatch)
    if stored == "nothing":
        attempt.lineup.job_id = uuid4()
    else:
        attempt.job.harbor_job_config["team_execution"] = {"harness": "team-harness"}
    await attempt.launch(approved=False)
    assert not attempt.gateway.prepared and not attempt.runner.submit.called
    assert attempt.service._nack.await_args.kwargs["failure_retryable"] is False


async def test_a_team_with_no_operator_record_launches_as_an_ordinary_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner gets the stored roster and each agent's own key. A gateway agent
    asks for the whole name its key serves, on the task's own command or picked."""
    attempt = Launch(monkeypatch)
    team = attempt.lineup.effective_team
    team["members"][0]["command"] = team["members"][1]["command"] = "pi {model}"
    # Swapped to another profile of the task, whose command it then runs.
    attempt.seats[1].is_override = True
    # Swapped to a catalog model, which drops the task's command.
    attempt.seats[2].is_override = True
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch(approved=False)
    spec = attempt.runner.submit.await_args.args[0]
    roles = spec.plain_team
    assert spec.team_execution is spec.team_contract is roles.contract_digest is None
    assert [(m["name"], m["model"]) for m in roles.roster["members"]] == [
        ("a", "deepseek/deepseek-flash"),
        ("b", "deepseek/deepseek-flash"),
        ("c", "deepseek-flash"),
        ("script", None),
    ]
    assert team["members"][0]["model"] == "deepseek-flash"
    assert {name: seat.picked for name, seat in roles.seats.items()} == {
        "a": False,
        "b": False,
        "c": True,
    }
    for route in attempt.routes:
        seat = roles.seats[route.role.removeprefix("seat/")]
        assert seat.binding is None
        assert seat.gateway_runtime.key == f"sk-{route.route_id}"
        # Pi drops the first part, so the gateway hears the name its key serves.
        assert seat.run.model_name == "openai/deepseek/deepseek-flash"
        assert route.cli_model == "deepseek/deepseek-flash"
    assert attempt.job.credential_source is CredentialSource.BYO_API_KEY


async def test_each_seats_plugins_reach_the_file_its_team_installs_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Swapped and default seats keep their plugins; the team keeps their sources."""
    task = b"""
[[metadata.team.plugins]]
name = "probe"
source = "team/plugins/probe"
[[metadata.team.plugins]]
name = "notes"
source = "team/plugins/notes"
[[metadata.team.members]]
name = "a"
cli = "pi"
model = "deepseek-flash"
plugins = ["probe"]
[[metadata.team.members]]
name = "b"
cli = "pi"
model = "deepseek-flash"
plugins = ["notes"]
[[metadata.team.members]]
name = "c"
cli = "pi"
model = "deepseek-flash"
[[metadata.team.members]]
name = "script"
cli = "script"
command = "true"
"""
    run = RunGroupLaunchRequest.model_validate(
        {
            "team_lineup": {
                "seats": {"a": {"harness": "pi", "provider_model_id": "swapped"}}
            },
            "sandbox": {"provider": "docker"},
        }
    )
    targets, teams = team_submission.plan_lineups(task, run, {})
    _, [stored] = team_submission._freeze_seats(targets, teams)  # noqa: SLF001
    attempt = Launch(monkeypatch)
    attempt.lineup.effective_team = stored
    attempt.seats[0].is_override = True
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch(approved=False)
    roles = attempt.runner.submit.await_args.args[0].plain_team
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    runner._write_team_seats(roles, tmp_path)  # noqa: SLF001
    team = json.loads((tmp_path / "secrets" / TEAM_SEATS_FILE).read_text())["team"]
    assert team.get("plugins") == [
        {"name": "probe", "source": "team/plugins/probe"},
        {"name": "notes", "source": "team/plugins/notes"},
    ]
    assert [(m["name"], m.get("plugins")) for m in team["members"]] == [
        ("a", ["probe"]),
        ("b", ["notes"]),
        ("c", None),
        ("script", None),
    ]
    assert team["members"][0]["model"] == "swapped"


async def test_a_launch_from_start_sh_reaches_the_runner_without_a_lineup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its team lives in the package, so the worker looks for no seat and no key."""
    attempt = Launch(monkeypatch)
    attempt.grants.clear()
    attempt.routes.clear()
    attempt.seats.clear()
    attempt.lineup.job_id = uuid4()
    attempt.job.harbor_job_config["start_sh"] = {"args": ["--preflight"]}
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch(approved=False)
    attempt.service._nack.assert_not_awaited()
    spec = attempt.runner.submit.await_args.args[0]
    assert spec.harbor_job_config["start_sh"] == {"args": ["--preflight"]}
    assert spec.plain_team is spec.team_roles is spec.team_execution is None
    assert spec.credential is spec.judge_credential is None


async def test_a_team_of_scripts_launches_with_no_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A team with no model still tells the runner who is on it."""
    attempt = Launch(monkeypatch)
    attempt.grants.clear()
    attempt.routes.clear()
    attempt.seats = attempt.seats[-1:]
    members = attempt.lineup.effective_team["members"]
    attempt.lineup.effective_team["members"] = members[-1:]
    attempt.lineup.n_seats = 1
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch(approved=False)
    roles = attempt.runner.submit.await_args.args[0].plain_team
    assert roles.seats == {}
    assert [member["name"] for member in roles.roster["members"]] == ["script"]


async def test_an_ordinary_teams_raw_keys_go_straight_to_their_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no hub to relay them, only a CLI proxy and our gateway set an address."""
    attempt = Launch(monkeypatch)
    _add_proxy_judge(attempt, monkeypatch)
    claude = ("claude-code", "anthropic", "api_key", "native", "messages")
    attempt.seat(4, "native", _binding(*claude, "claude-opus-5"))
    google = ("antigravity-cli", "google", "api_key", "gemini", "gemini")
    attempt.seat(5, "gemini", _binding(*google, "gemini-3.8-flash"))
    codex = ("codex", "openai", "api_proxy", "proxy", "responses")
    attempt.seat(6, "proxy", _binding(*codex, "gpt-6-luna"))
    attempt.lineup.effective_team["members"] += [
        {"name": seat.seat_name, "cli": seat.cli, "model": seat.model}
        for seat in attempt.seats[4:]
    ]
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch(approved=False)
    seats = attempt.runner.submit.await_args.args[0].plain_team.seats
    native, gemini, proxy = (seats[name] for name in ("native", "gemini", "proxy"))
    assert native.binding is gemini.binding is proxy.binding is None
    for seat, key, model, host in (
        (
            native,
            "ANTHROPIC_API_KEY",
            "anthropic/claude-opus-5",
            "api.anthropic.com",
        ),
        (
            gemini,
            "GEMINI_API_KEY",
            "google/gemini-3.8-flash",
            "generativelanguage.googleapis.com",
        ),
    ):
        assert seat.credential.env[key].startswith("synthetic-")
        assert seat.credential.proxy_url is None
        assert "{key}" not in str(seat.run) and "{base_url}" not in str(seat.run)
        assert seat.run.model_name == model
        assert host in seat.run.extra_allowed_hosts
    assert proxy.run.env == {
        "OPENAI_API_KEY": "{key}",
        "OPENAI_BASE_URL": "{base_url}/v1",
    }
    assert proxy.credential.proxy_url


@pytest.mark.parametrize("revoked", [True, False])
async def test_registry_check_precedes_seat_row_locks(
    monkeypatch: pytest.MonkeyPatch, revoked: bool
) -> None:
    """Editing takes the registry before a credential row, so launch must too."""
    attempt = Launch(monkeypatch)
    del attempt.service._capture_log_redaction_context
    events: list[str] = []
    rows = attempt.rows
    credential = attempt.credential

    def reads(statement: Any) -> list[Any]:
        """Return IDs visible under the registry lock."""
        if statement.column_descriptions[0]["name"] == "credential_id":
            events.append("check")
            requested = set(statement.whereclause.clauses[0].right.value)
            assert requested == {UUID(int=1), UUID(int=2)}
            return [UUID(int=1)] if revoked else list(requested)
        return rows(statement)

    def locked(statement: Any) -> Any:
        """Mark the first locked credential read."""
        if statement.column_descriptions[0]["entity"] is UserCredential:
            events.append("lock")
        return credential(statement)

    attempt.session.scalars.side_effect = reads
    attempt.session.scalar.side_effect = locked
    if revoked:
        await attempt.launch()
        assert events == ["check"]
        assert not attempt.gateway.prepared and not attempt.runner.submit.called
    else:
        with pytest.raises(store.StaleRun, match="submitted"):
            await attempt.launch()
        assert events[0] == "check" and "lock" in events
        assert attempt.job.log_redaction_by_pattern is True


async def test_seat_only_preview_and_ingest_use_vault_and_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both consumers scrub opaque seat keys without a single agent binding."""
    attempt = Launch(monkeypatch)
    nested = "nested-seat-material-7ac214"
    virtual = "opaque-seat-material-2ac749"
    monkeypatch.setattr("ge_worker.service.current_secrets", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "ge_worker.service.live_secrets",
        AsyncMock(return_value=[json.dumps({"access_token": nested})]),
    )
    attempt.session.execute.return_value.all.return_value = [
        (attempt.routes[0].secret_ref,)
    ]
    attempt.service._services.secrets.get.return_value = virtual
    attempt.service._captured_redaction_materials = AsyncMock(return_value=[])
    preview = await attempt.service._live_preview_scrubber(attempt.session, attempt.job)
    _, ingest, owner = await attempt.service._credential_provenance(
        attempt.session, attempt.job
    )
    assert owner is None
    for scrub in (preview, ingest):
        assert nested not in scrub(nested)
        assert virtual not in scrub(virtual)


@pytest.mark.parametrize("failure", ["vault", "submit", "preparation"])
async def test_no_team_marker_in_launch_diagnostics(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """Neither nack, preparation failure nor log should retain private values."""
    attempt = Launch(monkeypatch)
    _add_proxy_judge(attempt, monkeypatch)
    marker = "opaque-vault-material-4927ce"
    if failure == "vault":
        attempt.service._services.secrets.get.side_effect = OSError(marker)
    else:
        marker = f"sk-{attempt.routes[0].route_id}"
        error = RuntimeError if failure == "submit" else RunnerPreparationFailed
        attempt.runner.submit.side_effect = error(f"launch failed with {marker}")
    await attempt.launch()
    handler = attempt.fail if failure == "preparation" else attempt.service._nack
    assert handler.await_args is not None
    assert marker not in handler.await_args.kwargs["error"]
    assert marker not in caplog.text
    assert bool(attempt.runner.submit.called) == (failure != "vault")


@pytest.mark.parametrize("missing", ["selector", "credential"])
async def test_team_judge_keeps_the_admitted_pair(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """A missing half of the team judge cannot turn into a rubric default."""
    attempt = Launch(monkeypatch)
    _add_proxy_judge(attempt, monkeypatch)
    lookup = AsyncMock(return_value={})
    monkeypatch.setattr("ge_worker.service.task_default_judge_for", lookup)
    if missing == "selector":
        attempt.job.env = []
    else:
        attempt.job.credentials = []
    attempt.runner.submit.side_effect = RuntimeError("unexpected launch")
    await attempt.launch()
    assert not lookup.called
    assert not attempt.gateway.prepared and not attempt.runner.submit.called
    assert attempt.service._nack.called or attempt.fail.called


@pytest.mark.parametrize("changed", [True, False])
async def test_installed_slot_recovers_roster(
    monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    """Verify the stored roster before minting grants on an unassisted claim."""
    from ge_cli_core.team import Experiment
    from ge_core.config import GcpBatchSettings
    from ge_core.harbor.team_contract import team_execution_contracts

    attempt = Launch(monkeypatch)
    revision = uuid4()
    attempt.service._require_job_compose = AsyncMock()
    attempt.service._services.settings.meter.cloud_unreachable_host = lambda _: None
    attempt.job.environment = "gcpbatch"
    attempt.job.harbor_job_config["tasks"] = [
        {"path": "cas:" + attempt.lineup.source_task_digest}
    ]
    attempt.service._services.settings.gcpbatch = GcpBatchSettings(
        team_operator=dict(
            contract_id=str(revision),
            image="registry.example/operator@sha256:" + "d" * 64,
            agent="example:Agent",
            environment="example:Environment",
            verifier="example:Verifier",
        )
    )
    [contract] = team_execution_contracts(
        attempt.lineup.effective_team,
        Experiment(),
        contract_id=revision,
        task_digest=attempt.lineup.source_task_digest,
        package_fingerprint="c" * 64,
    )
    attempt.lineup.lineup_digest = contract.lineup_digest
    attempt.job.harbor_job_config["team_execution"] = contract.descriptor().model_dump(
        mode="json"
    )
    if changed:
        attempt.lineup.effective_team["members"][0]["prompt"] = "changed"
        await attempt.launch(approved=False)
        assert not attempt.gateway.prepared
        attempt.runner.submit.assert_not_awaited()
        return
    with pytest.raises(store.StaleRun, match="submitted"):
        await attempt.launch(approved=False)
    spec = attempt.runner.submit.await_args.args[0]
    assert spec.team_contract == contract.canonical_bytes()
    assert set(spec.team_roles.seats) == {"a", "b", "c"}


@pytest.mark.parametrize("lane", ["gcpbatch", "docker"])
async def test_unavailable_installed_regrade_does_not_activate_judge(
    monkeypatch: pytest.MonkeyPatch, lane: str
) -> None:
    """A hosted source cannot use an uninstalled judge runtime on a replacement."""
    attempt = Launch(monkeypatch)
    _add_proxy_judge(attempt, monkeypatch)
    attempt.job.source_agent_job_id = attempt.lineup.job_id
    attempt.job.job_id = uuid4()
    attempt.job.environment = lane
    attempt.job.harbor_job_config = {
        "team_execution": {"contract_id": str(uuid4())},
        "source_jobs": [{"action": "regrade", "type": "cas", "path": "cas:retained"}],
    }
    await attempt.launch(approved=False)
    attempt.runner.submit.assert_not_awaited()
    attempt.service._services.secrets.get.assert_not_awaited()
