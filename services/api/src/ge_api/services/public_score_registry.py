"""Identify reviewed general benchmark leaderboard artifacts."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import MappingProxyType
from urllib.parse import urlsplit

from ge_api.services.public_score_adapters import (
    HarborScoreOptions,
    PublicScoreFieldMap,
    PublicScoreSource,
    RuntimeUnit,
    ScoreUnit,
    resolve_public_score_adapter,
)


@dataclass(frozen=True)
class PublicScoreSourceSpec:
    """Declare one local adapter input and the exact upstream source it represents."""

    benchmark: str
    adapter_id: str
    source_url: str
    source_revision: str
    score_unit: ScoreUnit
    artifact_path_hint: str
    notes: str
    field_map: PublicScoreFieldMap | None = None
    harbor_options: HarborScoreOptions | None = None

    def __post_init__(self) -> None:
        """Validate source provenance, artifact hint and adapter options."""
        source = self.source()
        object.__setattr__(self, "score_unit", source.score_unit)
        hint = PurePosixPath(self.artifact_path_hint)
        if not hint.parts or hint.is_absolute() or ".." in hint.parts:
            raise ValueError("artifact_path_hint must be a relative artifact path")
        resolve_public_score_adapter(self.adapter_id).validate_options(
            self.field_map, self.harbor_options
        )

    def source(self) -> PublicScoreSource:
        """Build the provenance object used by the adapter."""
        return PublicScoreSource(
            benchmark=self.benchmark,
            source_url=self.source_url,
            source_revision=self.source_revision,
            score_unit=self.score_unit,
        )


def build_public_score_registry(
    specs: Iterable[PublicScoreSourceSpec],
) -> Mapping[str, PublicScoreSourceSpec]:
    """Index reviewed sources by unique benchmark ID and verify commit pins."""
    entries: dict[str, PublicScoreSourceSpec] = {}
    for spec in specs:
        if spec.benchmark in entries:
            raise ValueError(f"duplicate public score source for {spec.benchmark}")
        url = urlsplit(spec.source_url)
        if (
            url.scheme != "https"
            or re.fullmatch(r"[0-9a-f]{40}", spec.source_revision) is None
            or spec.source_revision not in url.path.split("/")
        ):
            raise ValueError(
                "registered public score URLs must contain their HTTPS commit pin"
            )
        entries[spec.benchmark] = spec
    return MappingProxyType(dict(sorted(entries.items())))


_HARBOR_REVISION = "9e2aebde419579e58d7183136184b0071faac3a3"
_APPSCI_REVISION = "c3bb5a5c5eb90dfb1e188bee5de93a170144c62c"
_ROBO_SWE_REVISION = "bbc22b944fa353cdd5016d044b23b63d2af6329b"
_HARBOR_TRIAL = (
    "adapters/humanevalfix/harbor_parity/result_harbor_trial1/"
    "python-0__RBHQXpt/result.json"
)
_APPSCI_RESULTS = (
    "scripts/paper_plots/data/results_per_trial_sheet_optimization_enabled_runs.csv"
)
_ROBO_SWE_RESULTS = "results/complete-cycles.csv"

PUBLIC_SCORE_SOURCES = build_public_score_registry(
    (
        PublicScoreSourceSpec(
            benchmark="humanevalfix",
            adapter_id="harbor_parity",
            source_url=(
                "https://huggingface.co/datasets/harborframework/parity-experiments/"
                f"resolve/{_HARBOR_REVISION}/{_HARBOR_TRIAL}"
            ),
            source_revision=_HARBOR_REVISION,
            score_unit=ScoreUnit.BINARY_PASS,
            artifact_path_hint=_HARBOR_TRIAL,
            notes="A single published Harbor trial with agent execution timing.",
        ),
        PublicScoreSourceSpec(
            benchmark="appsci-bench",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://raw.githubusercontent.com/sanjari-orb/appsci-bench/"
                f"{_APPSCI_REVISION}/{_APPSCI_RESULTS}"
            ),
            source_revision=_APPSCI_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_APPSCI_RESULTS,
            notes="Accuracy on valid scored trials. Build time is separate.",
            field_map=PublicScoreFieldMap(
                task_id_col="Task",
                model_col="Model ",
                score_col="Task Accuracy",
                eligibility_col="Valid/Invalid",
                eligible_values=frozenset({"VALID", "VALID*"}),
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="robo-swe",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://huggingface.co/datasets/vharatian/Robo-SWE/"
                f"resolve/{_ROBO_SWE_REVISION}/{_ROBO_SWE_RESULTS}"
            ),
            source_revision=_ROBO_SWE_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=_ROBO_SWE_RESULTS,
            notes="Complete-cycle scores and trial duration by model.",
            field_map=PublicScoreFieldMap(
                task_id_col="instance_id",
                model_col="model",
                score_col="resolved",
                runtime_col="trial_seconds",
                runtime_unit=RuntimeUnit.SECONDS,
            ),
        ),
    )
)


def get_public_score_source(benchmark: str) -> PublicScoreSourceSpec:
    """Return one registered general source by canonical benchmark ID."""
    try:
        return PUBLIC_SCORE_SOURCES[benchmark]
    except KeyError as exc:
        raise ValueError("benchmark has no registered public score source") from exc


def list_public_score_sources() -> tuple[PublicScoreSourceSpec, ...]:
    """Return the registered benchmarks in canonical name order."""
    return tuple(PUBLIC_SCORE_SOURCES.values())
