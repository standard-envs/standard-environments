"""Shared public leaderboard configuration and judge serialization."""

from collections.abc import Iterable
from typing import Any

from ge_api.schemas import DatasetLeaderboardConfigurationRead
from ge_api.services.effective_effort import effective_effort
from ge_api.services.evaluation_config import (
    public_evaluation_configuration_digest,
    round_model_parameters,
)
from ge_core.models.load_settings import published_load_settings


def public_judge(judge: dict[str, Any]) -> dict[str, Any]:
    """The judge fields anyone may see."""
    return {
        "backend": judge["backend"],
        "model": judge["model"],
        "effort": judge["effort"],
        "model_quantization": judge.get("model_quantization"),
    }


def _public_judges(judges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The round's judges as anyone may see them: shares that differ only in their
    hidden route are one judge, counts summed, most trials first."""
    counts: dict[tuple[Any, ...], int] = {}
    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    for share in judges:
        judge = public_judge(share["judge"])
        key = tuple(judge.values())
        seen.setdefault(key, judge)
        counts[key] = counts.get(key, 0) + share["trial_count"]
    return sorted(
        ({**seen[key], "trial_count": count} for key, count in counts.items()),
        key=lambda judge: -judge["trial_count"],
    )


def public_configuration(
    document: dict[str, Any], judges: list[dict[str, Any]], *, levels: Iterable[str]
) -> DatasetLeaderboardConfigurationRead:
    """The round's model identity, its digest over those fields, and its judges; the
    effort to show comes from `levels` its run group ran at, outside the digest."""
    public_document: dict[str, Any] = {
        "model_provider": document["model_provider"],
        "model_name": document["model_name"],
        "model_quantization": document.get("model_quantization"),
        "harness": document["harness"],
        "harness_version": document["harness_version"],
        "reasoning_effort": document["reasoning_effort"],
        "agent_options": document["agent_options"],
    }
    if parameters := round_model_parameters(document):
        # Only when present, so a hosted configuration's public digest does not move.
        public_document["model_parameters"] = parameters
    if document.get("model_load_settings"):
        # The same rule: a run that set neither keeps its public digest. Arguments
        # are published as a fingerprint, never as their text.
        public_document["model_load_settings"] = published_load_settings(
            document["model_load_settings"]
        )
    if document.get("api_proxy"):
        # Keeps a proxied round apart from a direct one of the same model.
        public_document["api_proxy"] = document["api_proxy"]
    return DatasetLeaderboardConfigurationRead.model_validate(
        {
            "digest": public_evaluation_configuration_digest(public_document),
            **public_document,
            "effective_reasoning_effort": effective_effort(
                document["reasoning_effort"], levels
            ),
            "judges": _public_judges(judges),
        }
    )
