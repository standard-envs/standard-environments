"""A finished job ends, revokes and meters each hosted seat's key beside its judge's,
once each, and leaves a refused revoke for the next try."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from judge_gateway_stubs import KeyMinter, _job, _route, _service
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm.evaluator import _EvaluatorCompiler
from sqlalchemy.sql import visitors

import ge_worker.service as worker_service
from ge_api.db.tables import JobTeamSeat, PluginRunGatewayRoute
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.team_environment import TEAM_AGENT_NAME
from ge_core.ports.gateway_route import GatewayRoute, GatewayUsage, ProviderUsage
from ge_core.run_plugins import JUDGE_ROLE, role_route_id

EARLIER = datetime(2026, 12, 22, 9, tzinfo=UTC)
ROLES = (JUDGE_ROLE, "seat/a", "seat/b", "seat/judge")


class Gateway(KeyMinter):
    """A gateway that refuses the revokes of *stuck* roles and logs spend by role."""

    def __init__(self) -> None:
        """Start with nothing stuck and nothing spent."""
        super().__init__()
        self.stuck: set[UUID] = set()
        self.logs: dict[UUID, GatewayUsage | None] = {}

    async def release(self, route: GatewayRoute) -> None:
        """Record *route*'s revoke, refusing a stuck one."""
        await super().release(route)
        if route.job_id in self.stuck:
            raise OSError("proxy unavailable")

    async def usage(self, route: GatewayRoute) -> GatewayUsage | None:
        """The spend logged on *route*'s key; an unlogged key's read fails."""
        if route.job_id not in self.logs:
            raise OSError("spend log unavailable")
        return self.logs[route.job_id]


class Settled:
    """One team job's stored role routes behind a session that applies each statement's
    own filter to them."""

    def __init__(self, *roles: str, seats: tuple[str, ...] = ()) -> None:
        """Store a minted route per role and a plugin run's beside them."""
        self.gateway = Gateway()
        self.job: Any = _job(_route(self.gateway, uuid4()))
        self.job.gateway_route = None
        self.job.harbor_job_config = {"agents": [{"name": TEAM_HARNESS}]}
        self.routes = [self.route(self.job.job_id, role) for role in roles]
        self.plugin = self.route(uuid4(), "seat")
        #: Each model seat's name; a scripted seat has none here, as the read asks.
        self.seats = seats
        self.session: Any = SimpleNamespace(
            execute=self.execute,
            scalars=self.scalars,
            scalar=self.scalar,
            get=self.get,
            flush=AsyncMock(),
            commit=AsyncMock(),
            sync_session=SimpleNamespace(info={}),
        )
        self.service = _service(self.gateway)
        self.service._owned_session = self.owned

    def route(self, run_id: UUID, role: str) -> PluginRunGatewayRoute:
        """A route whose key the worker minted and saved."""
        route_id = role_route_id(run_id, role)
        return PluginRunGatewayRoute(
            run_id=run_id,
            role=role,
            route_id=route_id,
            gateway_id=self.gateway.gateway_id,
            key_alias=f"ge-job-{route_id}",
            secret_ref=self.gateway.secret_ref(route_id),
            token_id=f"token-{route_id}",
            minted_at=EARLIER,
        )

    def named(self, role: str) -> PluginRunGatewayRoute:
        """The job's route of one role."""
        return next(route for route in self.routes if route.role == role)

    @asynccontextmanager
    async def owned(self, _job_id: UUID, _run_id: str) -> AsyncIterator[Any]:
        """The step's fenced session."""
        yield self.session

    def matching(self, where: Any) -> list[PluginRunGatewayRoute]:
        """The stored routes *where* keeps."""
        keeps = _EvaluatorCompiler(PluginRunGatewayRoute).process(where)
        return [route for route in (*self.routes, self.plugin) if keeps(route) is True]

    async def execute(self, statement: Any) -> None:
        """Apply an UPDATE to the rows its locking subquery selects."""
        assert isinstance(statement, sa.Update)
        [locked] = [
            part
            for part in visitors.iterate(statement.whereclause)
            if isinstance(part, sa.Select)
        ]
        values = statement.compile(dialect=postgresql.dialect()).params
        for route in self.matching(locked.whereclause):
            route.ended_at = values["ended_at"]

    async def scalars(self, statement: Any) -> list[Any]:
        """Read model seat names, or the routes the statement keeps, by role."""
        [column] = statement.column_descriptions
        if column["entity"] is JobTeamSeat:
            return list(self.seats)
        return sorted(self.matching(statement.whereclause), key=lambda row: row.role)

    async def scalar(self, statement: Any) -> bool:
        """Whether any stored route passes the EXISTS."""
        [inner] = [
            part
            for part in visitors.iterate(statement)
            if isinstance(part, sa.Select) and part.whereclause is not None
        ]
        return bool(self.matching(inner.whereclause))

    async def get(self, kind: type, key: Any, **_: Any) -> Any:
        """The job, or its judge's route."""
        if kind is PluginRunGatewayRoute:
            return next((r for r in self.routes if (r.run_id, r.role) == key), None)
        return self.job

    async def release_step(self) -> None:
        """Run the workflow's release step as this job's current owner."""
        self.job.workflow_run_id = "run"
        await self.service.release_gateway(self.job.job_id, "run")


def _usage(requests: int, spend: float, **served: tuple[int, int | None]) -> Any:
    """One key's log: *served* gives each provider's calls and cached tokens."""
    return GatewayUsage(
        requests=requests,
        prompt_tokens=10 * requests,
        completion_tokens=requests,
        spend_usd=spend,
        failed_requests=1,
        providers=tuple(
            ProviderUsage("deepseek/deepseek-flash", name, calls, 10 * calls, cached, 0)
            for name, (calls, cached) in served.items()
        ),
    )


async def test_settling_ends_and_revokes_each_role_once() -> None:
    """The judge and every seat go together; a second delivery revokes nothing again,
    and a plugin run's key stays live."""
    settled = Settled(*ROLES)

    await settled.release_step()

    revoked = [route.job_id for route in settled.gateway.released]
    assert sorted(revoked) == sorted(route.route_id for route in settled.routes)
    assert all(route.ended_at and route.released_at for route in settled.routes)
    moments = {route.role: route.ended_at for route in settled.routes}
    await settled.release_step()
    assert len(settled.gateway.released) == len(ROLES)
    assert {route.role: route.ended_at for route in settled.routes} == moments
    assert settled.plugin.ended_at is settled.plugin.released_at is None


@pytest.mark.parametrize("sweep", [False, True], ids=["finish", "sweep"])
async def test_ending_locks_a_jobs_rows_in_run_and_role_order(sweep: bool) -> None:
    """Seat activation locks by role, so an end in any other order could deadlock."""
    settled = Settled()
    settled.service._services.settings.deployment = "prod"
    session = SimpleNamespace(execute=AsyncMock())
    if sweep:
        await settled.service._end_finished_jobs_role_routes(session)
    else:
        await settled.service._end_job_role_routes(session, settled.job.job_id)
    reads = set()
    for [update] in (call.args for call in session.execute.await_args_list):
        locked = next(
            part
            for part in visitors.iterate(update.whereclause)
            if isinstance(part, sa.Select)
        )
        assert [column.key for column in locked._order_by_clauses] == ["run_id", "role"]
        # The subquery reads its own rows: correlated to the UPDATE, it would lock none.
        [read] = re.findall(
            r"FROM (.+) \nWHERE .*ORDER BY .* FOR UPDATE OF plugin_run_gateway_routes",
            str(update.compile(dialect=postgresql.dialect())),
        )
        reads.add(frozenset(read.split(", ")))
    routes = "plugin_run_gateway_routes"
    assert reads == (
        {frozenset({routes, "job_submissions"}), frozenset({routes, "refinement_jobs"})}
        if sweep
        else {frozenset({routes})}
    )


async def test_a_refused_revoke_keeps_only_its_own_role_for_the_next_try(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One seat the gateway will not revoke stops no other; the step names it, raises,
    and its retry asks for that key alone."""
    settled = Settled(*ROLES)
    stuck = settled.named("seat/a")
    settled.gateway.stuck.add(stuck.route_id)
    named: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        worker_service, "escalate_stuck_release", lambda *args: named.append(args)
    )

    with pytest.raises(RuntimeError, match="still not revoked"):
        await settled.release_step()

    assert named == [(f"roles of job {settled.job.job_id}", ["seat/a"])]
    assert stuck.ended_at is not None and stuck.released_at is None
    assert all(r.released_at for r in settled.routes if r is not stuck)
    settled.gateway.stuck.clear()
    settled.gateway.released.clear()
    await settled.release_step()
    assert [route.job_id for route in settled.gateway.released] == [stuck.route_id]
    assert stuck.released_at is not None


async def test_a_key_minted_before_a_lost_commit_is_revoked_by_its_alias() -> None:
    """A cancel or a dead worker can leave a key no row records; its alias finds it."""
    settled = Settled("seat/a")
    route = settled.named("seat/a")
    route.token_id = route.minted_at = None
    await settled.release_step()
    [released] = settled.gateway.released
    assert released.token_id is None
    assert released.key_alias == f"ge-job-{route.route_id}"


async def test_without_a_gateway_only_minted_roles_are_live(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A worker with no gateway reports the keys it cannot revoke, and no other."""
    settled = Settled("seat/a", "seat/b")
    settled.named("seat/b").minted_at = None
    settled.service._services.gateway_route_lifecycle = None
    with caplog.at_level(logging.WARNING):
        live = await settled.service._revoke_job_role_routes(
            settled.session, settled.job.job_id
        )
    assert live == ["seat/a"]
    assert "seat/a of" in caplog.text


@pytest.mark.parametrize(
    "roles, asks", [(("seat/a",), True), ((JUDGE_ROLE,), True), ((), False)]
)
async def test_a_job_with_any_role_route_asks_for_cleanup(
    monkeypatch: pytest.MonkeyPatch, roles: tuple[str, ...], asks: bool
) -> None:
    """A seat's leftover login entry is cleaned as a judge's is; a job with no route
    starts no pass."""
    settled = Settled(*roles)
    requests: list[Any] = []
    monkeypatch.setattr(worker_service, "request_gateway_cleanup", requests.append)
    await settled.service._ask_for_job_routes(settled.session, settled.job)
    assert bool(requests) is asks


async def test_a_metered_teams_usage_is_the_sum_of_its_seats() -> None:
    """The agent's reading adds every seat and one row per provider; the judge's own
    key stays apart, and reading twice adds nothing."""
    settled = Settled(*ROLES[:3], seats=("a", "b"))
    settled.job.credential_for.return_value = uuid4()
    logs = {
        "seat/a": _usage(3, 0.25, novita=(2, 5), azure=(1, 1)),
        "seat/b": _usage(2, 0.5, novita=(2, None)),
        JUDGE_ROLE: _usage(7, 9.0),
    }
    settled.gateway.logs = {settled.named(r).route_id: log for r, log in logs.items()}

    agent, judge = await settled.service._terminal_usage(settled.session, settled.job)

    assert judge == logs[JUDGE_ROLE]
    assert agent == GatewayUsage(
        requests=5,
        prompt_tokens=50,
        completion_tokens=5,
        spend_usd=0.75,
        failed_requests=2,
        providers=(
            ProviderUsage("deepseek/deepseek-flash", "novita", 4, 40, None, 0),
            ProviderUsage("deepseek/deepseek-flash", "azure", 1, 10, 1, 0),
        ),
    )
    again = await settled.service._terminal_usage(settled.session, settled.job)
    assert again == (agent, judge)


@pytest.mark.parametrize("gap", ["other transport", "unread", "no log", "unminted"])
async def test_a_team_the_gateway_only_part_meters_has_no_agent_usage(gap: str) -> None:
    """Some seats' calls would read as the whole team's cost, so the total is unknown;
    the judge's reading still stands."""
    settled = Settled(*ROLES[:3], seats=("a", "b"))
    settled.job.credential_for.return_value = uuid4()
    settled.gateway.logs = {r.route_id: _usage(1, 0.5) for r in settled.routes}
    if gap == "other transport":
        settled.seats = ("a", "b", "signed-in")
    elif gap == "unread":
        del settled.gateway.logs[settled.named("seat/b").route_id]
    elif gap == "no log":
        settled.gateway.logs[settled.named("seat/b").route_id] = None
    else:
        settled.named("seat/b").token_id = None
    agent, judge = await settled.service._terminal_usage(settled.session, settled.job)
    assert agent is None
    assert judge is not None and judge.spend_usd == 0.5


async def test_a_bespoke_team_job_reads_no_seat_keys() -> None:
    """Only a hosted lineup's seats hold keys, never a Bespoke `team-agent` job's."""
    settled = Settled("seat/a", seats=("a",))
    settled.job.harbor_job_config = {"agents": [{"name": TEAM_AGENT_NAME}]}
    settled.gateway.logs = {settled.named("seat/a").route_id: _usage(1, 0.5)}

    agent, _ = await settled.service._terminal_usage(settled.session, settled.job)

    assert agent is None


async def test_launcher_grants_do_not_establish_whole_agent_usage() -> None:
    """Selected launcher keys can cover a subset of the calls the package starts."""
    settled = Settled(*ROLES[:3])
    settled.job.harbor_job_config["start_sh"] = {
        "args": [],
        "env": {},
        "gateway_seats": {
            name: {
                "credential_id": str(uuid4()),
                "binding": {
                    "route": "byok",
                    "provider": "deepseek",
                    "kind": "api_key",
                    "model": "deepseek/deepseek-v4-pro",
                    "harness": "pi",
                    "protocol": "chat_completions",
                },
            }
            for name in ("a", "b")
        },
    }
    settled.job.credential_for.return_value = uuid4()
    judge_spend = _usage(1, 0.4)
    settled.gateway.logs = {
        settled.named("seat/a").route_id: _usage(2, 0.25),
        settled.named("seat/b").route_id: _usage(3, 0.5),
        settled.named(JUDGE_ROLE).route_id: judge_spend,
    }
    settled.session.scalars = AsyncMock(wraps=settled.session.scalars)
    assert await settled.service._terminal_usage(settled.session, settled.job) == (
        None,
        judge_spend,
    )
    settled.session.scalars.assert_not_awaited()


async def test_a_team_regrade_has_no_agent_usage() -> None:
    """A regrade copies no seats, so it has no key of its own to total."""
    settled = Settled()
    assert await settled.service._terminal_usage(settled.session, settled.job) == (
        None,
        None,
    )


async def test_a_self_hosted_team_is_still_metered_on_its_shared_key() -> None:
    """A team with one job key reads that key and looks for no seat routes."""
    settled = Settled()
    settled.job.harbor_job_config = {"agents": [{"name": TEAM_AGENT_NAME}]}
    settled.job.gateway_route = _route(
        settled.gateway, settled.job.job_id, judge_key=False
    )
    settled.gateway.logs = {settled.job.job_id: _usage(4, 1.5)}
    settled.session.scalars = AsyncMock(side_effect=AssertionError("read seats"))
    agent, _ = await settled.service._terminal_usage(settled.session, settled.job)
    assert agent == _usage(4, 1.5)
