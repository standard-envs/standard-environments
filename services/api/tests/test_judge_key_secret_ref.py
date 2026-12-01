"""STA-101 (TM-26): a route naming a gateway judge stores a judge-only key apart from
the agent's, on a fresh run and on every replacement. Mocked, no database."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID, uuid4

from ge_api.db.tables import JobGatewayRoute
from ge_api.services.credentials import _SECRET_REFERENCE_COLUMNS
from ge_api.services.jobs import judge_key_secret_ref
from ge_api.services.run_group_retries import _clone_gateway_route
from ge_core.run_plugins import JUDGE_ROLE, role_route_id


def _lifecycle() -> SimpleNamespace:
    """The gateway fields a route builder reads: its id and secret paths."""
    return SimpleNamespace(
        gateway_id="https://gateway.test",
        secret_ref=lambda job_id: f"vault:gateway:{job_id}",
    )


def _source(judge_model: str | None) -> JobGatewayRoute:
    """A platform route as a finished run left it."""
    job_id = uuid4()
    return JobGatewayRoute(
        job_id=job_id,
        gateway_id="https://gateway.test",
        key_alias=f"ge-job-{job_id}",
        model="openrouter/openai/gpt-4.1",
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

    ref = judge_key_secret_ref(lifecycle, job_id, "sh-1a2b3c4d-gemma")

    assert ref == f"vault:gateway:{role_route_id(job_id, JUDGE_ROLE)}"
    assert ref != lifecycle.secret_ref(job_id)
    assert judge_key_secret_ref(lifecycle, job_id, None) is None


def test_a_run_group_replacement_keeps_its_judge_on_a_key_of_its_own() -> None:
    """A retried child's route names its own judge key, as a fresh run's does."""
    lifecycle = _lifecycle()
    replacement = uuid4()

    judged = _clone_gateway_route(_source("sh-1a2b3c4d-gemma"), lifecycle, replacement)
    plain = _clone_gateway_route(_source(None), lifecycle, replacement)

    assert judged is not None and plain is not None
    judge_id: UUID = role_route_id(replacement, JUDGE_ROLE)
    assert judged.judge_secret_ref == f"vault:gateway:{judge_id}"
    assert judged.judge_token_id is None
    assert plain.judge_secret_ref is None


def test_the_orphan_sweep_keeps_a_live_judge_key() -> None:
    """The judge key's stored secret is one the secret sweep counts as owned."""
    assert JobGatewayRoute.judge_secret_ref in _SECRET_REFERENCE_COLUMNS
