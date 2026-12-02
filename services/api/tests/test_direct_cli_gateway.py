# ruff: noqa: F811  (task is an imported fixture, named as a test argument)
"""1610: an installed CLI on an OpenRouter key takes the own-key gateway route."""

from __future__ import annotations

from typing import cast
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_jobs_api import (
    _RecordingGatewayRouteLifecycle,
)

from ge_api.db.tables import (
    JobGatewayRoute,
    JobModelRoute,
    UserCredential,
)
from ge_api.services.jobs import _own_key_gateway_model
from ge_api.services.sandbox import gateway_when_reachable
from ge_core.config import MeterSettings
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    ModelTarget,
)

MODEL = "openai/gpt-4.1"


async def _routes(
    session, response
) -> tuple[JobGatewayRoute | None, JobModelRoute | None]:
    """The gateway route and the direct route a submitted job stored."""
    job_id = UUID(response.json()["job_id"])
    return (
        await session.get(JobGatewayRoute, job_id),
        await session.scalar(
            sa.select(JobModelRoute).where(JobModelRoute.job_id == job_id)
        ),
    )


def test_a_gateway_a_vm_cannot_dial_is_not_taken_unasked() -> None:
    """An order that did not ask for the gateway stays direct where unreachable."""
    lifecycle = _RecordingGatewayRouteLifecycle()
    loopback = MeterSettings(litellm_runtime_base_url="http://127.0.0.1:4000")
    public = MeterSettings(litellm_runtime_base_url="http://34.1.2.3")

    assert gateway_when_reachable(lifecycle, loopback, "gcpbatch") is None
    assert gateway_when_reachable(lifecycle, public, "gcpbatch") is lifecycle


def test_local_docker_dials_the_gateway_at_its_own_host_address() -> None:
    """host.docker.internal is how a local container reaches the gateway."""
    lifecycle = _RecordingGatewayRouteLifecycle()
    docker_only = MeterSettings(
        litellm_runtime_base_url="http://host.docker.internal:4000"
    )

    assert gateway_when_reachable(lifecycle, docker_only, "docker") is lifecycle
    assert gateway_when_reachable(lifecycle, docker_only, "gcpbatch") is None


@pytest.mark.parametrize("environment", ["gcpbatch", "gke"])
def test_every_cloud_lane_needs_a_gateway_address_it_can_dial(environment) -> None:
    """The worker refuses any non-Docker lane on a Docker-only address."""
    lifecycle = _RecordingGatewayRouteLifecycle()
    loopback = MeterSettings(litellm_runtime_base_url="http://127.0.0.1:4000")

    assert gateway_when_reachable(lifecycle, loopback, environment) is None
    assert gateway_when_reachable(lifecycle, loopback, "docker") is lifecycle


class _AnyPlan:
    """A registry whose every plan exists, so only the option rule is under test."""

    def platform_litellm_plan(self, harnesses, model):
        """Accept any harnesses and model."""
        return object()


def test_every_harness_of_the_order_must_carry_the_named_option() -> None:
    """goose carries reasoning_effort on OpenRouter and cline-cli does not."""
    credential = UserCredential(
        user_id="dev-contributor", provider=CredentialProvider.OPENROUTER
    )

    def model_for(*harnesses: str, options=None):
        """The gateway model chosen for these harnesses and launch options, if any."""
        return _own_key_gateway_model(
            [ModelTarget(harness, MODEL) for harness in harnesses],
            credential,
            _AnyPlan(),
            submitted_by="dev-contributor",
            agent_options=options,
        )

    effort = {"reasoning_effort": "high"}
    assert model_for("goose", options=effort) is not None
    assert model_for("goose", "cline-cli", options=effort) is None
    assert model_for("goose", "cline-cli") is not None


def test_an_order_naming_a_model_effort_is_not_taken() -> None:
    """The route's stored plan keeps no model_effort, so such an order runs direct."""
    credential = UserCredential(
        user_id="dev-contributor", provider=CredentialProvider.OPENROUTER
    )

    def model_for(model_effort: str | None) -> str | None:
        """The gateway model chosen for a goose order naming this model effort."""
        return _own_key_gateway_model(
            [ModelTarget("goose", MODEL)],
            credential,
            cast(HarnessRegistryView, _AnyPlan()),
            submitted_by="dev-contributor",
            model_effort=model_effort,
            agent_options={"reasoning_effort": "high"},
        )

    assert model_for(None) is not None
    assert model_for("high") is None
