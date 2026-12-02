"""/judges/models and the agent roster serve ONE catalog (138.A acceptance)."""

from __future__ import annotations

from ge_core.models.model_providers import (
    MODEL_PROVIDERS,
)


def _with_gateway(api_app, *, on: bool, **settings: object) -> None:
    """Turn the deployment's gateway route lifecycle and own-key routing on or off."""
    import dataclasses

    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        gateway_route_lifecycle=object() if on else None,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": on, **settings}
        ),
    )


def test_cheaperinference_judge_route_is_an_approved_selector_shape() -> None:
    """The REWARDKIT_JUDGE value the web picker builds from `judge_route_prefix`
    plus a catalog slug is exactly the shape the job_env CHECK admits."""
    from ge_core.models import job_env

    provider = MODEL_PROVIDERS["cheaperinference"]
    value = f"{provider.judge_route_prefix}/glm-5.3-flash"
    assert value == "openai/cheaperinference/glm-5.3-flash"
    assert job_env.is_approved_job_env_selector("REWARDKIT_JUDGE", value)
    assert job_env.judge_provider_for_selector(value) is provider
    # A self-hosted alias never resolves to cheaperinference, and vice versa:
    # both share the `openai/` outer prefix, so the shapes must stay disjoint.
    assert (
        job_env.judge_provider_for_selector("openai/sh-deadbeef-qwen2.5-coder")
        is MODEL_PROVIDERS["self-hosted"]
    )
    assert not job_env.is_approved_job_env_selector(
        "REWARDKIT_JUDGE", "openai/cheaperinference/sk-leak"
    )
    assert not job_env.is_approved_job_env_selector(
        "REWARDKIT_JUDGE", "cheaperinference/glm-5.3-flash"
    )
