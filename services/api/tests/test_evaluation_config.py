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


def test_harness_version_and_judge_change_compatibility() -> None:
    original = evaluation_config(payload())
    changed_version = evaluation_config(payload(version="1.2.4"))
    changed_judge = evaluation_config(
        payload(), judge_env={"REWARDKIT_JUDGE": "agy"}
    )

    assert original is not None
    assert changed_version is not None
    assert changed_judge is not None
    assert len({original[1], changed_version[1], changed_judge[1]}) == 3


def test_missing_observed_version_is_not_comparable() -> None:
    assert evaluation_config(payload(version=None)) is None
