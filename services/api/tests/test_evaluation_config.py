from ge_api.db.tables import Trial
from ge_api.services.evaluation_config import evaluation_config


def test_unresolved_configuration_uses_database_null() -> None:
    assert Trial.__table__.c.evaluation_config.type.none_as_null is True


def payload(*, effort: str | None = "high", version: str | None = "1.2.3") -> dict:
    kwargs = {"max_turns": 12}
    if effort is not None:
        kwargs["reasoning_effort"] = effort
    return {
        "agent_info": {
            "name": "claude-code",
            "version": version,
            "model_info": {"provider": "anthropic", "name": "claude-sonnet-5"},
        },
        "config": {
            "agent": {
                "kwargs": {
                    **kwargs,
                    "permission_mode": "dangerously-public-secret",
                }
            }
        },
    }


def test_configuration_is_stable_and_keeps_only_admitted_options() -> None:
    first = evaluation_config(
        payload(),
        judge_env={"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.5"},
    )
    second = evaluation_config(
        payload(),
        judge_env={"REWARDKIT_MODEL": "gpt-5.5", "REWARDKIT_JUDGE": "codex"},
    )

    assert first == second
    assert first is not None
    document, digest = first
    assert document["reasoning_effort"] == "high"
    assert document["agent_options"] == {"max_turns": 12, "reasoning_effort": "high"}
    assert "permission_mode" not in str(document)
    assert digest.startswith("sha256:")


def test_absent_effort_is_the_provider_default() -> None:
    projected = evaluation_config(payload(effort=None))

    assert projected is not None
    assert projected[0]["reasoning_effort"] == "provider_default"


def test_admitted_options_are_canonicalized_or_rejected() -> None:
    spelled = payload()
    spelled["config"]["agent"]["kwargs"]["max_turns"] = "0012"
    projected = evaluation_config(spelled)

    assert projected is not None
    assert projected[0]["agent_options"]["max_turns"] == 12

    nested = payload()
    nested["config"]["agent"]["kwargs"]["max_turns"] = {"not": "scalar"}
    assert evaluation_config(nested) is None

    excessive = payload()
    excessive["config"]["agent"]["kwargs"]["max_turns"] = 10_000_001
    assert evaluation_config(excessive) is None


def test_codex_judge_effort_changes_the_configuration_identity() -> None:
    low = evaluation_config(
        payload(),
        judge_env={
            "REWARDKIT_JUDGE": "codex",
            "REWARDKIT_MODEL": "gpt-5.2",
            "CODEX_MODEL_EFFORT": "low",
        },
    )
    ultra = evaluation_config(
        payload(),
        judge_env={
            "REWARDKIT_JUDGE": "codex",
            "REWARDKIT_MODEL": "gpt-5.2",
            "CODEX_MODEL_EFFORT": "ultra",
        },
    )

    assert low is not None and ultra is not None
    assert low[0]["judge"]["effort"] == "low"
    assert ultra[0]["judge"]["effort"] == "ultra"
    assert low[1] != ultra[1]


def test_harness_version_and_judge_change_compatibility() -> None:
    original = evaluation_config(payload())
    changed_version = evaluation_config(payload(version="1.2.4"))
    changed_judge = evaluation_config(payload(), judge_env={"REWARDKIT_JUDGE": "agy"})

    assert original is not None
    assert changed_version is not None
    assert changed_judge is not None
    assert len({original[1], changed_version[1], changed_judge[1]}) == 3


def test_unapproved_historical_judge_values_are_never_projected() -> None:
    projected = evaluation_config(
        payload(),
        judge_env={
            "REWARDKIT_JUDGE": "secret-token",
            "REWARDKIT_MODEL": "also-secret",
        },
    )

    assert projected is None


def test_non_mapping_historical_payload_is_unresolved() -> None:
    assert evaluation_config([]) is None  # type: ignore[arg-type]


def test_missing_observed_version_is_not_comparable() -> None:
    assert evaluation_config(payload(version=None)) is None


def test_self_hosted_requested_identity_accepts_null_observed_provider() -> None:
    alias = "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"
    trial = payload()
    trial["agent_info"] = {
        "name": "kimi-code",
        "version": "0.43.1",
        "model_info": {"name": alias, "provider": None},
    }
    trial["config"]["agent"]["model_name"] = alias

    projected = evaluation_config(trial)

    assert projected is not None
    assert projected[0]["model_provider"] == "self-hosted"
    assert projected[0]["model_name"] == alias


def test_requested_route_must_match_observed_model_evidence() -> None:
    trial = payload()
    trial["config"]["agent"]["model_name"] = "anthropic/claude-opus-5"

    assert evaluation_config(trial) is None
