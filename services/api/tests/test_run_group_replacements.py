"""What a run-group replacement spends and copies: its slot's budget share, a paid
judge's spend, the kept compaction and its cloned model and gateway routes."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from regrade_decisions_support import (
    GRADING_CONFIG,
    failed_batch_run,
)

from ge_api.db.tables import (
    JobGatewayRoute,
    JobModelRoute,
    JobModelTarget,
)
from ge_api.services.run_group_retries import (
    RunGroupRefused,
    _clone_gateway_route,
    _clone_model_route,
    _estimated_slot_spend,
    _judge_above_share,
    _keep_compaction_of,
    _paid_judge_spend,
    _slot_spend_or_zero,
)
from ge_core.models.credential import CredentialProvider
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import GatewayRouteLifecycle


@pytest.mark.parametrize(
    ("fields", "spend"),
    [
        (
            {
                "estimated_usd": 6.0,
                "harbor_job_config": {
                    "agents": [{"name": "a"}, {"name": "b"}],
                    "n_attempts": 3,
                },
            },
            Decimal(1),
        ),
        (
            {
                "model_route": JobModelRoute(total_estimated_usd=Decimal(4)),
                "harbor_job_config": {"agents": [{"name": "a"}], "n_attempts": 2},
            },
            Decimal(2),
        ),
        ({"estimated_usd": 2.5, "harbor_job_config": GRADING_CONFIG}, Decimal("2.5")),
        ({}, Decimal(0)),
    ],
)
def test_a_replacement_estimates_one_slots_share_of_its_sources_budget(
    fields: dict[str, Any], spend: Decimal
) -> None:
    """The source budgeted every agent's every attempt, so one slot gets its share;
    a grading replacement is already one slot, and no estimate is zero."""
    assert _estimated_slot_spend(failed_batch_run(**fields)) == spend


def test_a_slots_estimate_is_kept_as_the_stored_float_and_zero_without_a_share() -> (
    None
):
    """The sum must equal exactly what replacements store (a float);
    a source with no agents to divide by refuses, and its slot counts zero."""
    third = failed_batch_run(
        estimated_usd=1.0,
        harbor_job_config={"agents": [{"name": "a"}], "n_attempts": 3},
    )
    no_agents = failed_batch_run(
        estimated_usd=1.0, harbor_job_config={"agents": [], "n_attempts": 1}
    )

    assert _slot_spend_or_zero(third) == Decimal("0.3333333333333333")
    with pytest.raises(RunGroupRefused, match="no frozen spend denominator"):
        _estimated_slot_spend(no_agents)
    assert _slot_spend_or_zero(no_agents) == Decimal(0)


#: Judge selectors as `job_env` stores them: one the platform pays per token, one on
#: the caller's own endpoint and one on the caller's own key.
_PAID_JUDGE = "openai/cheaperinference/glm-5.3-flash"
_SELF_HOSTED_JUDGE = "openai/sh-a08ef901-judge-model"
_OWN_KEY_JUDGE = "openai/byok/google/gemini-3.1-pro"
_HARNESS = CostMeasurementSource.HARBOR_CONTEXT
_GATEWAY = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT


@pytest.mark.parametrize(
    ("judge", "selector", "judge_key", "cost_source", "spend"),
    [
        (0.2, _PAID_JUDGE, True, None, Decimal("1.0")),
        (0.2, _PAID_JUDGE, False, _HARNESS, Decimal("1.0")),
        (0.2, _PAID_JUDGE, False, _GATEWAY, Decimal("0.2")),
        (0.2, _PAID_JUDGE, False, None, Decimal("0.2")),
        (1.5, _PAID_JUDGE, True, None, Decimal("1.5")),
        (None, _PAID_JUDGE, False, None, Decimal(0)),
        (1.5, _SELF_HOSTED_JUDGE, True, None, Decimal(0)),
        (1.5, _OWN_KEY_JUDGE, True, _HARNESS, Decimal(0)),
    ],
)
def test_a_paid_judge_spends_at_least_its_share_unless_the_gateway_metered_it(
    judge: float | None,
    selector: str,
    judge_key: bool,
    cost_source: CostMeasurementSource | None,
    spend: Decimal,
) -> None:
    """A platform-paid judge on its own key or beside a harness cost spends at least
    its 1.0 share; a gateway-metered cost already holds it, and an unpaid one is 0."""
    assert _paid_judge_spend(judge, 1.0, selector, judge_key, cost_source) == spend


@pytest.mark.parametrize(
    ("judge", "share", "selector", "judge_key", "above"),
    [
        (3.0, 1.0, _PAID_JUDGE, True, Decimal(2)),
        (3.0, None, _PAID_JUDGE, True, Decimal(1)),
        (0.5, 1.0, _PAID_JUDGE, True, Decimal(0)),
        (3.0, 1.0, _PAID_JUDGE, False, Decimal(0)),
        (None, 1.0, _PAID_JUDGE, True, Decimal(0)),
        (3.0, 1.0, _SELF_HOSTED_JUDGE, True, Decimal(0)),
    ],
)
def test_an_unmeasured_jobs_paid_judge_counts_only_what_it_read_past_its_share(
    judge: float | None,
    share: float | None,
    selector: str,
    judge_key: bool,
    above: Decimal,
) -> None:
    """Over a 2.0 estimate, a paid judge on its own key counts what it read past its
    share, or past the whole estimate when no share was stored, and never below 0."""
    assert _judge_above_share(judge, share, 2.0, selector, judge_key) == above


@pytest.mark.parametrize(
    ("frozen", "agent", "kept", "left"),
    [
        (
            {"codex": True, "claude": False},
            {"name": "claude"},
            True,
            {"gateway_compaction": {"claude": False}},
        ),
        ({"codex": True}, {"name": "gemini"}, False, {}),
        ({"codex": True}, "codex", False, {}),
        (True, {"name": "codex"}, False, {}),
    ],
    ids=["narrowed", "no-entry", "agent-not-a-record", "map-not-a-map"],
)
def test_a_kept_agent_keeps_only_its_own_frozen_compaction(
    frozen: object, agent: object, kept: bool, left: dict[str, Any]
) -> None:
    """A retry of one agent narrows the frozen compaction map to that agent, and
    drops the key when it has no entry or the map is not one."""
    config: dict[str, Any] = {"gateway_compaction": frozen}

    assert _keep_compaction_of(config, agent) is kept
    assert config == left


def test_a_cloned_model_route_runs_its_slots_target_alone_on_the_slot_estimate() -> (
    None
):
    """The clone keeps only the slot's target, as ordinal 0, prices the slot's
    estimate (zero without one) and takes an override credential when given."""
    targets = [
        JobModelTarget(ordinal=0, harness_name="codex", provider_model_id="model-0"),
        JobModelTarget(ordinal=1, harness_name="codex", provider_model_id="model-1"),
    ]
    route = JobModelRoute(
        route_id=uuid4(),
        credential_id=uuid4(),
        total_estimated_usd=Decimal(9),
        targets=targets,
    )
    override = uuid4()

    clone = _clone_model_route(route, 1, Decimal("1.5"))
    unestimated = _clone_model_route(route, 0, None, override)

    assert clone is not None and unestimated is not None
    assert [(t.ordinal, t.provider_model_id) for t in clone.targets] == [(0, "model-1")]
    assert (clone.total_estimated_usd, clone.credential_id) == (
        Decimal("1.5"),
        route.credential_id,
    )
    assert (unestimated.total_estimated_usd, unestimated.credential_id) == (
        Decimal(0),
        override,
    )
    assert _clone_model_route(None, 0, None) is None
    with pytest.raises(RunGroupRefused, match="no frozen model target"):
        _clone_model_route(route, 2, None)


class _Lifecycle:
    """A gateway deployment that stores each job's key under its job id."""

    def __init__(self, gateway_id: str = "gw-1") -> None:
        """A deployment serving *gateway_id*."""
        self.gateway_id = gateway_id

    def secret_ref(self, job_id: UUID) -> str:
        """Where *job_id*'s key is stored."""
        return f"secret/{job_id}"


def _lifecycle(gateway_id: str = "gw-1") -> GatewayRouteLifecycle:
    """The deployment double, typed as the port a clone reads its two members from."""
    return cast(GatewayRouteLifecycle, _Lifecycle(gateway_id))


@pytest.mark.parametrize(
    ("lifecycle", "fields", "refusal"),
    [
        (None, {}, "gateway route is unavailable"),
        (_lifecycle("gw-retired"), {}, "gateway route is unavailable"),
        (
            _lifecycle(),
            {"credential_id": uuid4(), "provider": CredentialProvider.OPENROUTER},
            "OpenRouter BYOK retries require a fresh model admission",
        ),
    ],
)
def test_a_gateway_route_clones_only_onto_its_own_gateway_and_never_for_byok(
    lifecycle: GatewayRouteLifecycle | None, fields: dict[str, Any], refusal: str
) -> None:
    """A replacement needs the gateway its source ran on, and a caller's own key needs
    a fresh admission, so the clone refuses both instead of running elsewhere."""
    route = JobGatewayRoute(gateway_id="gw-1", model="m", **fields)

    with pytest.raises(RunGroupRefused, match=refusal):
        _clone_gateway_route(route, lifecycle, uuid4())


def test_a_replacements_gateway_route_has_its_own_key_and_the_kept_compaction() -> None:
    """The clone gets a key named for the replacement job, and the compaction of the
    agent it keeps when the caller narrowed it, else the source's."""
    route = JobGatewayRoute(gateway_id="gw-1", model="m", compaction=True)
    job = uuid4()

    clone = _clone_gateway_route(route, _lifecycle(), job, compaction=False)
    kept = _clone_gateway_route(route, _lifecycle(), job)

    assert clone is not None and kept is not None
    assert (clone.key_alias, clone.secret_ref) == (f"ge-job-{job}", f"secret/{job}")
    assert (clone.compaction, kept.compaction) == (False, True)
    assert _clone_gateway_route(None, None, job) is None
