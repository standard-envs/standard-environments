"""Uncosted trials take the cost their Harbor adapter computes from stored tokens."""

from __future__ import annotations

import os
import subprocess
import sys
from uuid import UUID

from ge_api.cli import build_parser
from ge_api.db.tables import Trial
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    summarize_trajectories,
    with_measured_trial_cost,
)
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource

COSTED_ID = UUID("0c0c0c0c-1111-4222-8333-444444444444")

# Trial 046fe6f2 (gemini-4-argon, agy 1.4.0, 2026-10-17) as ingestion stored it.
ARGON_TOKENS = (18_376_771, 17_218_461, 44_016)
# Trial 9d06a0b3's eight agent logs (prompt, cached, completion): tokens, no cost.
ARGON_TRAJECTORIES = (
    (4_369_476, 4_162_729, 8_121),
    (2_102_199, 1_951_447, 4_975),
    (1_870_707, 1_749_137, 5_534),
    (1_949_104, 1_820_846, 5_309),
    (2_240_441, 2_100_169, 5_490),
    (2_918_473, 2_682_540, 5_730),
    (2_871_200, 2_717_013, 8_619),
    (55_171, 34_580, 238),
)


def _ingested_summary(cost: float | None) -> dict:
    """The usage summary ingestion stores beside the trial: a measured cost covers
    every agent log, and an unpriced one carries the catalog's no-price note."""
    summary = summarize_trajectories(
        [{}] * len(ARGON_TRAJECTORIES),
        [
            {
                "total_prompt_tokens": prompt,
                "total_cached_tokens": cached,
                "total_completion_tokens": completion,
            }
            for prompt, cached, completion in ARGON_TRAJECTORIES
        ],
    )
    if cost is not None:
        return with_measured_trial_cost(summary, cost)
    return {
        **summary,
        "pricing_basis": (
            "No matching frozen or current advertised catalog price for retained usage"
        ),
    }


def _trial(
    trial_id: UUID,
    model: str,
    *,
    cost: float | None = None,
    tokens: tuple[int, int, int] = ARGON_TOKENS,
) -> Trial:
    """An antigravity-cli trial row shaped like ingestion writes it."""
    n_input, n_cache, n_output = tokens
    return Trial(
        trial_id=trial_id,
        trial_name=f"trial-{trial_id.hex[:6]}",
        task_name="acme/widget",
        agent_name="antigravity-cli",
        model_name=model,
        n_input_tokens=n_input,
        n_cache_tokens=n_cache,
        n_output_tokens=n_output,
        cost_usd=cost,
        cost_measurement_source=(
            CostMeasurementSource.HARBOR_CONTEXT if cost is not None else None
        ),
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={RETAINED_METRICS_KEY: _ingested_summary(cost)},
    )


def test_operator_names_the_agent_and_can_preview() -> None:
    """The CLI takes an agent from the registry, a dry-run flag and a limit."""
    args = build_parser().parse_args(
        ["pricing-backfill", "--agent", "antigravity-cli", "--dry-run", "--limit", "3"]
    )
    assert (args.agent, args.dry_run, args.limit) == ("antigravity-cli", True, 3)


def test_import_applies_litellm_policy_before_litellm_loads() -> None:
    """Importing the backfill sets LiteLLM's no-dotenv, offline-map policy first."""
    probe = (
        "import ge_api.services.harbor_pricing_backfill, os; e = os.environ; "
        "print(e.get('LITELLM_MODE'), e.get('LITELLM_LOCAL_MODEL_COST_MAP'))"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("LITELLM_MODE", "LITELLM_LOCAL_MODEL_COST_MAP")
    }
    out = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.split() == ["PRODUCTION", "true"]
