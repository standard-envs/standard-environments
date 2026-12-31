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
    ScoreScale,
    ScoreUnit,
    resolve_public_score_adapter,
)
from ge_api.services.tau_task_ids import tau_task_id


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
        root_glob = (
            self.artifact_path_hint == "."
            and self.field_map is not None
            and self.field_map.file_glob is not None
        )
        if (
            (not hint.parts and not root_glob)
            or hint.is_absolute()
            or ".." in hint.parts
        ):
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
_AUTOMATIONBENCH_REVISION = "4dcfa213b64b1f73a83f25a89aac238cbe431614"
_BEYOND_PLAIN_MCP_REVISION = "a86e26293ecd98129e6b70757f0b802db5f27729"
_DEEPSEARCHQA_REVISION = "1a01f157ada5b267cdaa50e134ac936b3ebb13de"
_ROBO_SWE_REVISION = "bbc22b944fa353cdd5016d044b23b63d2af6329b"
_HARBOR_TRIAL = (
    "adapters/humanevalfix/harbor_parity/result_harbor_trial1/"
    "python-0__RBHQXpt/result.json"
)
_FINANCE_TRIAL = "adapters/financeagent/harbor_parity/trial1"
_RESEARCH_CODE_JOBS = "adapters/research-code-bench/harbor_parity"
_SIMPLEQA_TRIAL = (
    "adapters/simpleqa/harbor_parity/simpleqa-parity-claude-opus4-6-trial1"
)
_APPSCI_RESULTS = (
    "scripts/paper_plots/data/results_per_trial_sheet_optimization_enabled_runs.csv"
)
_AUTOMATIONBENCH_RESULTS = "data/tasks_all.csv"
_BEYOND_PLAIN_MCP_RESULTS = "traces/confirmatory"
_DEEPSEARCHQA_RESULTS = "results.jsonl"
_DEEPSEARCHQA_TASKS = {f"deepsearchqa-{i}": f"dsqa-{i:03d}" for i in range(900)}
_ROBO_SWE_RESULTS = "results/complete-cycles.csv"
_CAD_REVISION = "c95d9ebedd5a3ce0c36513cb41768cdc63ef1369"
_DISTDEBUG_REVISION = "7f33ae27797ceb40e0017c71afd32ee7af702e85"
_LONGTAIL_SWE_REVISION = "dfd6075c56b7841b9c254cc70a57e39c1df0076c"
_OTEL_REVISION = "e2c2b1e7e8e8652db00577155494d7404852a625"
_ROBOCODE_REVISION = "7dec3d08af944eed88f8529d030a5e531a21f5b2"
_WEBARENA_PRO_REVISION = "fe1c9f27ca6bd5e44dda6c74593a04df0fbf43e0"
_WHATWORKED_REVISION = "ddb68ea0f59965d2270b0334ed1fb1b4de56dd8c"
_WILDBENCH_REVISION = "d6b8dcaf377d173d031980f97c16e1a82618c03d"
_TAU_REVISION = "07264f1d253a618fc20966670eddc44246212916"
_BIGCODEBENCH_HARD_RESULTS = (
    "adapters/bigcodebench_hard/results_collection/"
    "result_harbor_trial1_2025-12-24__14-21-58.json"
)
_CAD_RESULTS = "data/primary_population.jsonl"
_DISTDEBUG_RESULTS = "data/attempts.parquet"
_LONGTAIL_SWE_RESULTS = "data"
_OTEL_RESULTS = "benchmark-results/otel/results.json"
_ROBOCODE_RESULTS = "data/runs"
_APPSCI_L3_TASKS = {
    "Airline|L3": "airline_rebooking-l3",
    "Banking|L3": "banking_support-l3",
    "CRM Insights|L3": "crm_insights-l3",
    "Compliance|L3": "compliance_review-l3",
    "Customer-Call Insights|L3": "customer_call_insights-l3",
    "O2C|L3": "order_to_cash-l3",
    "Slides|L3": "slides_generator-l3",
}
_ROBOCODE_VARIABLE_ENVS = (
    "clutteredretrieval2d",
    "clutteredstorage2d",
    "constrainedcupboard3d",
    "dynamicshelf3d",
    "dynamo3d",
    "dynobstruction2d",
    "dynpushpullhook2d",
    "dynscooppour2d",
    "motion2d",
    "obstruction2d",
    "obstruction3d",
    "packing3d",
    "pr2blocked",
    "pr2packed",
    "rovers",
    "scooppour3d",
    "sortclutteredblocks3d",
    "stickbutton2d",
    "sweepsimple3d",
    "table3d",
    "tossing3d",
    "transport3d",
)
_WEBARENA_PRO_RESULTS = "metadata/selected.jsonl"
_WHATWORKED_RESULTS = "results/agent_results.json"
_WILDBENCH_RESULTS = "eval_results/v2.0625/score.v2/eval=gpt-4o-2024-05-13"
_SIMPLEQA_TASKS = MappingProxyType(
    {f"simpleqa-{number}": f"simpleqa-{number:04d}" for number in range(50)}
)
_TAU_URL = (
    "https://huggingface.co/datasets/AgentSuite/"
    f"tau2-bench-trajectories/tree/{_TAU_REVISION}"
)
_TAU_FIELD_MAP = PublicScoreFieldMap(
    task_id_col="meta.task_id",
    task_id_from_col="task_name",
    task_id_from_sep="|",
    task_id_slug=tau_task_id,
    model_col="model_path",
    score_col="eval_result.score",
    runtime_col="meta.duration_seconds",
    runtime_unit=RuntimeUnit.SECONDS,
    skip_missing_task_id=True,
    file_glob="*.jsonl",
)
_FINANCE_TASKS = MappingProxyType(
    {f"financeagent-{number}": str(number) for number in range(50)}
)
# Eligibility uses strings, so select the eight-measurement budget by job ID.
_WHATWORKED_JOBS = frozenset(
    job
    for task in ("astronaut", "co2", "concrete", "scifact", "spambase", "wine")
    for job in (
        f"{task}_code_b8_r0",
        f"{task}_code_b8_r1",
        f"main_{task}_b8_r1",
        f"main_{task}_b8_r2",
    )
) | frozenset(
    {
        "astronaut_code_b8_r0_sched1",
        "co2_code_b8_r0_sched1",
        "scifact_code_b8_r0_sched1",
    }
)
_BIGCODEBENCH_HARD_TASKS = {
    "bigcodebench_1003__mhTpGxY": "bigcodebench_1003",
    "bigcodebench_1004__MD2W9dr": "bigcodebench_1004",
    "bigcodebench_1006__JJUcoD2": "bigcodebench_1006",
    "bigcodebench_1008__rS7Lpur": "bigcodebench_1008",
    "bigcodebench_100__JnApxso": "bigcodebench_100",
    "bigcodebench_1012__Avry2ps": "bigcodebench_1012",
    "bigcodebench_1013__cHbohWM": "bigcodebench_1013",
    "bigcodebench_1015__fcGPFeV": "bigcodebench_1015",
    "bigcodebench_1019__HSNLZ6S": "bigcodebench_1019",
    "bigcodebench_1020__Tnw9Svz": "bigcodebench_1020",
    "bigcodebench_1022__LsEv2cD": "bigcodebench_1022",
    "bigcodebench_1039__uV79qck": "bigcodebench_1039",
    "bigcodebench_1040__vTa8YoF": "bigcodebench_1040",
    "bigcodebench_1042__UMkQD6P": "bigcodebench_1042",
    "bigcodebench_1053__mijxB24": "bigcodebench_1053",
    "bigcodebench_1057__rLxoHho": "bigcodebench_1057",
    "bigcodebench_1077__v4cfA4K": "bigcodebench_1077",
    "bigcodebench_1085__Jr2a9Gv": "bigcodebench_1085",
    "bigcodebench_108__xoWWuLZ": "bigcodebench_108",
    "bigcodebench_1124__LiEhtkN": "bigcodebench_1124",
    "bigcodebench_1129__uxYyr44": "bigcodebench_1129",
    "bigcodebench_1137__AnY5hDY": "bigcodebench_1137",
    "bigcodebench_120__5Aq65Nu": "bigcodebench_120",
    "bigcodebench_123__kpAbcKC": "bigcodebench_123",
    "bigcodebench_124__Nyjyd8D": "bigcodebench_124",
    "bigcodebench_129__sVFPec5": "bigcodebench_129",
    "bigcodebench_139__hUU3D2r": "bigcodebench_139",
    "bigcodebench_13__Qq3dWse": "bigcodebench_13",
    "bigcodebench_147__mFYUQCd": "bigcodebench_147",
    "bigcodebench_15__XBrrBtB": "bigcodebench_15",
    "bigcodebench_161__vDctiZs": "bigcodebench_161",
    "bigcodebench_162__aTC4fMA": "bigcodebench_162",
    "bigcodebench_177__6y6kDmz": "bigcodebench_177",
    "bigcodebench_17__ofVf932": "bigcodebench_17",
    "bigcodebench_184__RCgB7xY": "bigcodebench_184",
    "bigcodebench_187__pMyLVsn": "bigcodebench_187",
    "bigcodebench_199__ZzrhSHv": "bigcodebench_199",
    "bigcodebench_19__JNPnm3w": "bigcodebench_19",
    "bigcodebench_208__GCaBPVE": "bigcodebench_208",
    "bigcodebench_211__QWf3yFN": "bigcodebench_211",
    "bigcodebench_214__gEQFjZp": "bigcodebench_214",
    "bigcodebench_227__vpFFaHo": "bigcodebench_227",
    "bigcodebench_239__Jt4tczu": "bigcodebench_239",
    "bigcodebench_241__g9Ss6uM": "bigcodebench_241",
    "bigcodebench_267__BZAfWJF": "bigcodebench_267",
    "bigcodebench_273__fN5vUjV": "bigcodebench_273",
    "bigcodebench_274__8gvUVtt": "bigcodebench_274",
    "bigcodebench_287__YfD3mPa": "bigcodebench_287",
    "bigcodebench_302__dYoWA5g": "bigcodebench_302",
    "bigcodebench_308__ffNzWHP": "bigcodebench_308",
    "bigcodebench_310__5TeMPc5": "bigcodebench_310",
    "bigcodebench_313__NbUAo3S": "bigcodebench_313",
    "bigcodebench_324__ho7CtLs": "bigcodebench_324",
    "bigcodebench_326__ZfnrxTr": "bigcodebench_326",
    "bigcodebench_341__rx9fUtp": "bigcodebench_341",
    "bigcodebench_346__AswqCg2": "bigcodebench_346",
    "bigcodebench_34__fNbionP": "bigcodebench_34",
    "bigcodebench_360__4shw4G3": "bigcodebench_360",
    "bigcodebench_367__EotEtRo": "bigcodebench_367",
    "bigcodebench_368__Rw9VYqW": "bigcodebench_368",
    "bigcodebench_374__623eara": "bigcodebench_374",
    "bigcodebench_37__f2tppiG": "bigcodebench_37",
    "bigcodebench_399__x52dwqq": "bigcodebench_399",
    "bigcodebench_401__TWNQ83y": "bigcodebench_401",
    "bigcodebench_409__Bx9aHJa": "bigcodebench_409",
    "bigcodebench_417__PtkBTKe": "bigcodebench_417",
    "bigcodebench_418__7eKDgge": "bigcodebench_418",
    "bigcodebench_424__SzWQWFe": "bigcodebench_424",
    "bigcodebench_443__5SUnMWZ": "bigcodebench_443",
    "bigcodebench_445__berAGhZ": "bigcodebench_445",
    "bigcodebench_454__Yop6Vyx": "bigcodebench_454",
    "bigcodebench_458__ZDqqnFr": "bigcodebench_458",
    "bigcodebench_461__UJkcbvL": "bigcodebench_461",
    "bigcodebench_477__kACvc7n": "bigcodebench_477",
    "bigcodebench_486__99JYTTi": "bigcodebench_486",
    "bigcodebench_492__wZdgbwo": "bigcodebench_492",
    "bigcodebench_501__E47Ye3D": "bigcodebench_501",
    "bigcodebench_502__zjdz4ts": "bigcodebench_502",
    "bigcodebench_503__td9mUXe": "bigcodebench_503",
    "bigcodebench_509__vgXq3Lb": "bigcodebench_509",
    "bigcodebench_511__DM3fbkb": "bigcodebench_511",
    "bigcodebench_513__agRiAzm": "bigcodebench_513",
    "bigcodebench_526__EXMrP5R": "bigcodebench_526",
    "bigcodebench_528__qDKuguU": "bigcodebench_528",
    "bigcodebench_530__7kSzkft": "bigcodebench_530",
    "bigcodebench_532__v2baCGV": "bigcodebench_532",
    "bigcodebench_553__LEkm8aj": "bigcodebench_553",
    "bigcodebench_560__i2xtEkk": "bigcodebench_560",
    "bigcodebench_567__KiAjCBa": "bigcodebench_567",
    "bigcodebench_574__S35v6uH": "bigcodebench_574",
    "bigcodebench_579__hbmp9uN": "bigcodebench_579",
    "bigcodebench_582__BtYvLW9": "bigcodebench_582",
    "bigcodebench_583__9g2jp5e": "bigcodebench_583",
    "bigcodebench_587__DobN976": "bigcodebench_587",
    "bigcodebench_592__73utN8V": "bigcodebench_592",
    "bigcodebench_594__qTa4NDF": "bigcodebench_594",
    "bigcodebench_618__9S6mL9Y": "bigcodebench_618",
    "bigcodebench_636__QEMAVjY": "bigcodebench_636",
    "bigcodebench_637__bmP7voF": "bigcodebench_637",
    "bigcodebench_654__VUzoJUZ": "bigcodebench_654",
    "bigcodebench_655__ZK42Eiu": "bigcodebench_655",
    "bigcodebench_657__ESR8zne": "bigcodebench_657",
    "bigcodebench_678__KuCT7iT": "bigcodebench_678",
    "bigcodebench_720__KqsnGtt": "bigcodebench_720",
    "bigcodebench_723__kBJEnRb": "bigcodebench_723",
    "bigcodebench_752__FocrqUh": "bigcodebench_752",
    "bigcodebench_760__CW7DpF5": "bigcodebench_760",
    "bigcodebench_763__ddnaRsU": "bigcodebench_763",
    "bigcodebench_765__w3cZqoh": "bigcodebench_765",
    "bigcodebench_771__ESd4Fky": "bigcodebench_771",
    "bigcodebench_777__6sMo5Ft": "bigcodebench_777",
    "bigcodebench_785__vwp7Bov": "bigcodebench_785",
    "bigcodebench_800__fJDtmHs": "bigcodebench_800",
    "bigcodebench_826__CVotQeq": "bigcodebench_826",
    "bigcodebench_82__FXDMsuT": "bigcodebench_82",
    "bigcodebench_845__wugJS4d": "bigcodebench_845",
    "bigcodebench_854__LvmJE7x": "bigcodebench_854",
    "bigcodebench_857__XVnidmU": "bigcodebench_857",
    "bigcodebench_865__BycTz7p": "bigcodebench_865",
    "bigcodebench_870__p6huAFr": "bigcodebench_870",
    "bigcodebench_879__WmDWLkk": "bigcodebench_879",
    "bigcodebench_897__TwJZxCG": "bigcodebench_897",
    "bigcodebench_89__yr2GH59": "bigcodebench_89",
    "bigcodebench_906__54yCTao": "bigcodebench_906",
    "bigcodebench_914__4JB22WB": "bigcodebench_914",
    "bigcodebench_915__QbiQgjz": "bigcodebench_915",
    "bigcodebench_916__y8vZzb8": "bigcodebench_916",
    "bigcodebench_917__vNVScEE": "bigcodebench_917",
    "bigcodebench_928__tgrQpzo": "bigcodebench_928",
    "bigcodebench_92__wntMNC4": "bigcodebench_92",
    "bigcodebench_93__25K47LD": "bigcodebench_93",
    "bigcodebench_942__y42x6U8": "bigcodebench_942",
    "bigcodebench_945__YoWiZdD": "bigcodebench_945",
    "bigcodebench_952__hzHTxTE": "bigcodebench_952",
    "bigcodebench_955__Pq3sy83": "bigcodebench_955",
    "bigcodebench_963__m7JKPno": "bigcodebench_963",
    "bigcodebench_964__R6JJR4E": "bigcodebench_964",
    "bigcodebench_969__SECuetp": "bigcodebench_969",
    "bigcodebench_971__MPCvk2E": "bigcodebench_971",
    "bigcodebench_985__zxptSPi": "bigcodebench_985",
    "bigcodebench_988__JF7KMH3": "bigcodebench_988",
    "bigcodebench_990__Jy2y9Cd": "bigcodebench_990",
    "bigcodebench_998__NFreqer": "bigcodebench_998",
    "bigcodebench_999__5VhSaxF": "bigcodebench_999",
    "bigcodebench_99__kPNZwSk": "bigcodebench_99",
}


def _seeded_task_id(joined: str) -> str | None:
    """Distinguish trials of the same task in different seeded worlds."""
    task_id, separator, seed = joined.rpartition("|")
    return f"test-s{seed}-{task_id}" if separator else None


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
                task_id_from_col="User",
                task_id_from_sep="|",
                task_id_map=_APPSCI_L3_TASKS,
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="automationbench",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://raw.githubusercontent.com/Hert4/automationbench-opera-gemma4/"
                f"{_AUTOMATIONBENCH_REVISION}/{_AUTOMATIONBENCH_RESULTS}"
            ),
            source_revision=_AUTOMATIONBENCH_REVISION,
            score_unit=ScoreUnit.BINARY_PASS,
            artifact_path_hint=_AUTOMATIONBENCH_RESULTS,
            notes=(
                "600 tasks x 4 model keys (base, gemma, opera, opsi); strict binary "
                "passed outcomes with model_time_s and slugified lowercase IDs."
            ),
            field_map=PublicScoreFieldMap(
                task_id_col="task_name",
                model_col="model",
                score_col="passed",
                runtime_col="model_time_s",
                runtime_unit=RuntimeUnit.SECONDS,
                task_id_slugify=True,
                task_id_lowercase=True,
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="beyond-plain-mcp",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://github.com/abhishek085/mcp-decision-layer/tree/"
                f"{_BEYOND_PLAIN_MCP_REVISION}/{_BEYOND_PLAIN_MCP_RESULTS}"
            ),
            source_revision=_BEYOND_PLAIN_MCP_REVISION,
            score_unit=ScoreUnit.BINARY_PASS,
            artifact_path_hint=_BEYOND_PLAIN_MCP_RESULTS,
            notes="Config C confirmatory trials with summed step durations.",
            field_map=PublicScoreFieldMap(
                file_glob=("test_*_core.jsonl", "ext2_*_s345.jsonl"),
                task_id_col="task_id",
                task_id_from_col="world_seed",
                task_id_from_sep="|",
                task_id_slug=_seeded_task_id,
                model_col="sut",
                score_col="metrics.success",
                eligibility_col="config",
                eligible_values=frozenset({"C"}),
                extra_eligibility=(("split", frozenset({"confirmatory"})),),
                runtime_col="steps[].ms",
                runtime_unit=RuntimeUnit.MILLISECONDS,
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="bigcodebench-hard",
            adapter_id="harbor_parity",
            source_url=(
                "https://huggingface.co/datasets/harborframework/parity-experiments/"
                f"resolve/{_HARBOR_REVISION}/{_BIGCODEBENCH_HARD_RESULTS}"
            ),
            source_revision=_HARBOR_REVISION,
            score_unit=ScoreUnit.BINARY_PASS,
            artifact_path_hint=_BIGCODEBENCH_HARD_RESULTS,
            notes=(
                "Single-model Harbor summary; model from config.yaml "
                "and explicit 145-trial alias map. No agent timing."
            ),
            harbor_options=HarborScoreOptions(
                model_by_evaluation={
                    "codex__bigcodebench_hard_complete": "openai/gpt-5-mini-2025-08-07"
                },
                task_by_trial=_BIGCODEBENCH_HARD_TASKS,
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="cad-silent-failure-bench",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://raw.githubusercontent.com/rodriguescarson/"
                "cad-silent-failure-bench/"
                f"{_CAD_REVISION}/{_CAD_RESULTS}"
            ),
            source_revision=_CAD_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=_CAD_RESULTS,
            notes=(
                "tool_use condition matching cad-measure feedback; "
                "passed outcomes, task id folded to lowercase, no runtime."
            ),
            field_map=PublicScoreFieldMap(
                task_id_col="task_id",
                model_col="model",
                score_col="passed",
                eligibility_col="condition",
                eligible_values=frozenset({"tool_use"}),
                task_id_lowercase=True,
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="deepsearchqa",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://huggingface.co/datasets/youdotcom/"
                "minimax-m3-deepsearchqa-skill-eval/"
                f"resolve/{_DEEPSEARCHQA_REVISION}/{_DEEPSEARCHQA_RESULTS}"
            ),
            source_revision=_DEEPSEARCHQA_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_DEEPSEARCHQA_RESULTS,
            notes=(
                "Single model minimax/minimax-m3 on completed, gradable rows "
                "(888/900 tasks); durationMs in ms."
            ),
            field_map=PublicScoreFieldMap(
                task_id_col="taskId",
                model_col="model",
                score_col="score",
                runtime_col="durationMs",
                runtime_unit=RuntimeUnit.MILLISECONDS,
                eligibility_col="status",
                eligible_values=frozenset({"completed"}),
                extra_eligibility=(("gradable", frozenset({True})),),
                task_id_map=_DEEPSEARCHQA_TASKS,
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="distdebug-bench",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://huggingface.co/datasets/OrderLab/distdebug-bench-traces/"
                f"resolve/{_DISTDEBUG_REVISION}/{_DISTDEBUG_RESULTS}"
            ),
            source_revision=_DISTDEBUG_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_DISTDEBUG_RESULTS,
            notes=(
                "Primary block_coverage metric grouped by harness config "
                "with measured duration_seconds."
            ),
            field_map=PublicScoreFieldMap(
                task_id_col="bug",
                model_col="config",
                score_col="block_coverage",
                runtime_col="duration_seconds",
                runtime_unit=RuntimeUnit.SECONDS,
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="longtail-swe",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://huggingface.co/datasets/nebius/Longtail-SWE-trajectories/"
                f"tree/{_LONGTAIL_SWE_REVISION}/{_LONGTAIL_SWE_RESULTS}"
            ),
            source_revision=_LONGTAIL_SWE_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=_LONGTAIL_SWE_RESULTS,
            notes=(
                "11 parquet files via agent_config_id; saved v1 resolved outcomes "
                "(v1.2 regrades on website; 192/6666 statement mismatches)."
            ),
            field_map=PublicScoreFieldMap(
                task_id_col="instance_id",
                model_col="agent_config_id",
                score_col="resolved",
                file_glob="*.parquet",
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="otel-bench",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://raw.githubusercontent.com/QuesmaOrg/otel-bench/"
                f"{_OTEL_REVISION}/{_OTEL_RESULTS}"
            ),
            source_revision=_OTEL_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=_OTEL_RESULTS,
            notes="Multi-model Reward outcomes with Duration in nanoseconds.",
            field_map=PublicScoreFieldMap(
                task_id_col="TaskName",
                model_col="ModelName",
                score_col="Reward",
                runtime_col="Duration",
                runtime_unit=RuntimeUnit.NANOSECONDS,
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
        PublicScoreSourceSpec(
            benchmark="robocode",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://huggingface.co/datasets/prpl-group/agentic-gentamp-runs/"
                f"tree/{_ROBOCODE_REVISION}/{_ROBOCODE_RESULTS}"
            ),
            source_revision=_ROBOCODE_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_ROBOCODE_RESULTS,
            notes=(
                "Strict black-box AgenticGenPlan runs with gen_wall_time_s; "
                "22 variable-count envs append _generalized in canonical IDs."
            ),
            field_map=PublicScoreFieldMap(
                task_id_col="environment",
                model_col="method_id",
                score_col="solve_rate",
                runtime_col="gen_wall_time_s",
                runtime_unit=RuntimeUnit.SECONDS,
                eligibility_col="method_id",
                eligible_values=frozenset({"astra", "opus5", "opus55", "sol"}),
                file_glob="*.parquet",
                task_id_map={
                    env: f"{env}_generalized" for env in _ROBOCODE_VARIABLE_ENVS
                },
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="webarena-pro",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://huggingface.co/datasets/WebArena-Pro/"
                "traces_codex_gpt-6.2_astra_high/"
                f"resolve/{_WEBARENA_PRO_REVISION}/{_WEBARENA_PRO_RESULTS}"
            ),
            source_revision=_WEBARENA_PRO_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_WEBARENA_PRO_RESULTS,
            notes=(
                "Single-model test split; task_id prefixed with test- "
                "to match source_task_id. All 300 rows selected=true."
            ),
            field_map=PublicScoreFieldMap(
                task_id_col="task_id",
                model_col="model",
                score_col="reward",
                task_id_prefix="test-",
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="whatworkedbench",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://raw.githubusercontent.com/EthanNing/WhatWorkedBench/"
                f"{_WHATWORKED_REVISION}/{_WHATWORKED_RESULTS}"
            ),
            source_revision=_WHATWORKED_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_WHATWORKED_RESULTS,
            notes="Effect recovery over eight-measurement runs on six workflows.",
            field_map=PublicScoreFieldMap(
                task_id_col="instance",
                model_col="model",
                score_col="score.effect_recovery",
                eligibility_col="job_id",
                eligible_values=_WHATWORKED_JOBS,
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="wildbench",
            adapter_id="hf_github_per_task",
            source_url=(
                "https://github.com/allenai/WildBench/tree/"
                f"{_WILDBENCH_REVISION}/{_WILDBENCH_RESULTS}"
            ),
            source_revision=_WILDBENCH_REVISION,
            score_unit=ScoreUnit.NORMALIZED_0_1,
            artifact_path_hint=_WILDBENCH_RESULTS,
            notes="WB-Score (1–10) by session, judged by GPT-4o 2024-05-13.",
            field_map=PublicScoreFieldMap(
                task_id_col="session_id",
                model_col="model_test",
                score_col="score",
                score_scale=ScoreScale(1.0, 10.0),
                file_glob="*.json",
            ),
        ),
        PublicScoreSourceSpec(
            benchmark="tau2-bench-v2",
            adapter_id="hf_github_per_task",
            source_url=_TAU_URL,
            source_revision=_TAU_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=".",
            notes=(
                "20 of 30 files carry meta.task_id and cover 278 of 375 tasks. "
                "The other 10 are skipped. Banking tasks are absent."
            ),
            field_map=_TAU_FIELD_MAP,
        ),
        PublicScoreSourceSpec(
            benchmark="tau3-bench",
            adapter_id="hf_github_per_task",
            source_url=_TAU_URL,
            source_revision=_TAU_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=".",
            notes=(
                "Reuses tau2-bench-v2 observations for matching task IDs. "
                "The publications have distinct task UUIDs and digests."
            ),
            field_map=_TAU_FIELD_MAP,
        ),
        PublicScoreSourceSpec(
            benchmark="vals-ai/finance-agent-benchmark",
            adapter_id="harbor_parity",
            source_url=(
                "https://huggingface.co/datasets/harborframework/"
                f"parity-experiments/tree/{_HARBOR_REVISION}/{_FINANCE_TRIAL}"
            ),
            source_revision=_HARBOR_REVISION,
            score_unit=ScoreUnit.BINARY_PASS,
            artifact_path_hint=_FINANCE_TRIAL,
            notes=(
                "50/50 trial1 tasks for openai/gpt-5.2-2025-12-11 with "
                "agent_execution timing. Maps financeagent-N to N."
            ),
            harbor_options=HarborScoreOptions(task_by_trial=_FINANCE_TASKS),
        ),
        PublicScoreSourceSpec(
            benchmark="PatrickHua/ResearchCodeBench",
            adapter_id="harbor_parity",
            source_url=(
                "https://huggingface.co/datasets/harborframework/"
                f"parity-experiments/tree/{_HARBOR_REVISION}/{_RESEARCH_CODE_JOBS}"
            ),
            source_revision=_HARBOR_REVISION,
            score_unit=ScoreUnit.PASS_RATE,
            artifact_path_hint=_RESEARCH_CODE_JOBS,
            notes=(
                "Six jobs cover 191 of 212 tasks with agent timing. Repeated "
                "trials are averaged per task and model."
            ),
            harbor_options=HarborScoreOptions(nested_jobs=True),
        ),
        PublicScoreSourceSpec(
            benchmark="openai/simpleqa",
            adapter_id="harbor_parity",
            source_url=(
                "https://huggingface.co/datasets/harborframework/"
                f"parity-experiments/tree/{_HARBOR_REVISION}/{_SIMPLEQA_TRIAL}"
            ),
            source_revision=_HARBOR_REVISION,
            score_unit=ScoreUnit.BINARY_PASS,
            artifact_path_hint=_SIMPLEQA_TRIAL,
            notes=(
                "50 of 4326 tasks (simpleqa-0..49 -> simpleqa-0000..0049) "
                "for claude-opus-4-6 with agent_execution timing."
            ),
            harbor_options=HarborScoreOptions(task_by_trial=_SIMPLEQA_TASKS),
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
