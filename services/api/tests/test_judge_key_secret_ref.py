"""STA-101 (TM-26): a route naming a gateway judge stores a judge-only key apart from
the agent's, on a fresh run and on every replacement. Mocked, no database."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import JobGatewayRoute
from ge_api.services import jobs as job_service
from ge_api.services.credentials import _SECRET_REFERENCE_COLUMNS
from ge_api.services.jobs import PlatformGatewayIntent, judge_key_secret_ref
from ge_api.services.run_group_retries import _clone_gateway_route
from ge_core.run_plugins import JUDGE_ROLE, role_route_id


def _lifecycle() -> SimpleNamespace:
    """The gateway fields a route builder reads: its id and secret paths."""
    return SimpleNamespace(
        gateway_id="https://gateway.test",
        secret_ref=lambda job_id: f"vault:gateway:{job_id}",
    )


AGENT_MODEL = "openrouter/openai/gpt-4.1"
JUDGE_MODEL = "sh-1a2b3c4d-gemma"


def _source(judge_model: str | None, model: str = AGENT_MODEL) -> JobGatewayRoute:
    """A platform route as a finished run left it."""
    job_id = uuid4()
    return JobGatewayRoute(
        job_id=job_id,
        gateway_id="https://gateway.test",
        key_alias=f"ge-job-{job_id}",
        model=model,
        judge_model=judge_model,
        protocol="openai_compatible",
        token_id="token",
        secret_ref=f"vault:gateway:{job_id}",
        funding_route="platform",
    )


def test_a_gateway_judge_gets_its_own_secret_path_apart_from_the_agents() -> None:
    """The judge key is stored under the job's judge role, never the agent's path."""
    lifecycle = _lifecycle()
    job_id = uuid4()

    ref = judge_key_secret_ref(lifecycle, job_id, AGENT_MODEL, JUDGE_MODEL)

    assert ref == f"vault:gateway:{role_route_id(job_id, JUDGE_ROLE)}"
    assert ref != lifecycle.secret_ref(job_id)
    assert judge_key_secret_ref(lifecycle, job_id, AGENT_MODEL, None) is None


def test_a_route_whose_judge_is_its_model_gets_no_second_key() -> None:
    """A regrade route's one key already names only the judge, so a second is never
    stored for it, as `_agent_key_extra_models` adds nothing for that shape."""
    lifecycle = _lifecycle()

    clone = _clone_gateway_route(_source(JUDGE_MODEL, JUDGE_MODEL), lifecycle, uuid4())
    assert clone is not None and clone.judge_secret_ref is None
    assert judge_key_secret_ref(lifecycle, uuid4(), JUDGE_MODEL, JUDGE_MODEL) is None


def test_a_run_group_replacement_keeps_its_judge_on_a_key_of_its_own() -> None:
    """A retried child's route names its own judge key, as a fresh run's does."""
    lifecycle = _lifecycle()
    replacement = uuid4()

    judged = _clone_gateway_route(_source(JUDGE_MODEL), lifecycle, replacement)
    plain = _clone_gateway_route(_source(None), lifecycle, replacement)

    assert judged is not None and plain is not None
    judge_id: UUID = role_route_id(replacement, JUDGE_ROLE)
    assert judged.judge_secret_ref == f"vault:gateway:{judge_id}"
    assert judged.judge_token_id is None
    assert plain.judge_secret_ref is None


def test_the_orphan_sweep_keeps_a_live_judge_key() -> None:
    """The judge key's stored secret is one the secret sweep counts as owned."""
    assert JobGatewayRoute.judge_secret_ref in _SECRET_REFERENCE_COLUMNS


def _intent(judge_model: str | None) -> PlatformGatewayIntent:
    """A fresh run's platform route intent, with only the fields its row reads."""
    plan = SimpleNamespace(
        gateway_model=AGENT_MODEL, protocol=SimpleNamespace(value="openai_compatible")
    )
    return PlatformGatewayIntent(
        lifecycle=_lifecycle(),
        plan=plan,  # type: ignore[arg-type]
        judge_model=judge_model,
    )


def test_a_fresh_run_stores_its_judge_key_apart_from_the_agents() -> None:
    """Submission's route row names the judge-only key's secret path, so the agent
    key the worker mints from it lists no judge."""
    job_id = uuid4()

    judged = _intent(JUDGE_MODEL).route_row(job_id=job_id)
    plain = _intent(None).route_row(job_id=job_id)

    judge_id: UUID = role_route_id(job_id, JUDGE_ROLE)
    assert judged.judge_secret_ref == f"vault:gateway:{judge_id}"
    assert judged.secret_ref == f"vault:gateway:{job_id}"
    assert plain.judge_secret_ref is None


@pytest.mark.parametrize(("agent_only", "judged"), [(False, True), (True, False)])
async def test_a_run_retry_keeps_its_judge_on_a_key_of_its_own(
    monkeypatch: pytest.MonkeyPatch, agent_only: bool, judged: bool
) -> None:
    """A retried run's route names its own judge key, and an agent-only retry,
    which drops the judge, names none."""
    monkeypatch.setattr(job_service, "_readmit_self_hosted_route", AsyncMock())
    replacement = uuid4()

    route = await job_service._retry_gateway_route(
        None,  # type: ignore[arg-type]
        _source(JUDGE_MODEL),
        _lifecycle(),
        replacement,
        user_id="owner",
        credential_override=False,
        may_spend_owner_keys=True,
        agent_only=agent_only,
    )

    assert route is not None
    judge_id = role_route_id(replacement, JUDGE_ROLE)
    assert route.judge_secret_ref == (f"vault:gateway:{judge_id}" if judged else None)
    assert route.judge_token_id is None
