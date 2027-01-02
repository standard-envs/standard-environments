"""Agent harness -> live profile: one row per runnable harness (181, 414)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from ge_cli_core.claude_code_projection import IncrementalClaudeCodeProjector
from ge_cli_core.codex_exec_projection import IncrementalCodexExecProjector
from ge_cli_core.codex_projection import (
    COST_TOKEN_FIELDS,
    CostEstimator,
    IncrementalCodexProjector,
    Projection,
    clean_cost,
)
from ge_cli_core.goose_projection import IncrementalGooseProjector
from ge_cli_core.grok_build_projection import GrokUsage, IncrementalGrokBuildProjector
from ge_cli_core.harness_shapes import HARNESS_SHAPES
from ge_cli_core.live_models import LiveTier
from ge_cli_core.universal_projection import COST_USAGE_KEYS, shaped


def _valid_usage_field(key: str, value: Any) -> bool:
    """Reject damaged counters and prices without coercing their JSON types."""
    match key:
        case "tokens_unknown" | "cost_unknown" | "active_incomplete" | "terminal":
            return isinstance(value, bool)
        case "total_tokens" | "sealed_tokens" | "legacy_tokens":
            return value is None or (type(value) is int and value >= 0)
        case "active_cost_usd" | "sealed_cost_usd" | "carried_cost_usd":
            return value is None or clean_cost(value) is not None
        case "model_name" | "active_model_name" | "committed_model_name":
            return value is None or (
                isinstance(value, str) and not re.search(r"[\ud800-\udfff]", value)
            )
        case "session_models":
            return isinstance(value, dict) and all(
                model is not None
                and _valid_usage_field("active_id", session)
                and _valid_usage_field("model_name", model)
                for session, model in value.items()
            )
        case "active_id" | "committed_session" | "replaced_session":
            return value is None or (
                isinstance(value, str)
                and re.fullmatch("[0-9a-f]{64}", value) is not None
            )
        case "active_usage" | "committed_usage" | "replaced_usage" | "summed":
            if value is None:
                return True
            if not isinstance(value, dict) or any(
                type(n) is not int or n < 0 for n in value.values()
            ):
                return False
            if key == "summed":
                return value.keys() == GrokUsage.model_fields.keys()
            if key in ("committed_usage", "replaced_usage"):
                return value.keys() <= COST_USAGE_KEYS
            return value.keys() <= {
                *COST_TOKEN_FIELDS,
                *IncrementalCodexProjector.token_fields,
                *IncrementalClaudeCodeProjector.token_fields,
            }
        case _:
            return False


def valid_usage_state(state: dict[str, Any]) -> bool:
    """Check persisted fields before a projector or a later batch uses them."""
    return "model_name" in state and all(
        _valid_usage_field(key, value) for key, value in state.items()
    )


class IncrementalProjector(Protocol):
    """The shared incremental-tailing contract every registered projector meets."""

    next_step_id: int
    model_name: str | None
    agent_version: str
    agent_extra: dict[str, object]
    total_usage: dict[str, object] | None

    @property
    def has_pending(self) -> bool: ...

    def feed_line(
        self, line: str, *, strict: bool = False
    ) -> list[dict[str, object]]: ...

    def export_state(self) -> dict[str, Any]:
        """Return accounting at the cursor."""

    def restore_state(self, state: dict[str, Any], *, rotated: bool = False) -> None:
        """Resume at the cursor or carry prior totals into a replacement file."""

    def flush_idle(self) -> list[dict[str, Any]]:
        """Emit steps that need no further input."""

    def snapshot(self, steps: list[dict[str, object]]) -> Projection: ...

    def feed(self, lines: list[str], *, finalize: bool = False) -> Projection: ...


class IncrementalProjectorFactory(Protocol):
    """The constructor shape every registered incremental projector class meets."""

    def __call__(
        self,
        *,
        next_step_id: int = 1,
        estimate_cost: CostEstimator | None = None,
    ) -> IncrementalProjector: ...


class LiveSource(StrEnum):
    """Which native file the live tail reads for a harness."""

    AGENT_TXT = "agent-txt"
    SESSIONS_DIR = "sessions-dir"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class HarnessLiveProfile:
    name: str
    tier: LiveTier
    source: LiveSource
    #: The projector for `source`; None for the raw floor.
    projector: IncrementalProjectorFactory | None = None
    #: The projector for `agent/<name>.txt` when `source` is elsewhere (codex:
    #: exec JSONL when no rollout tree is mounted). None means `projector`.
    text_projector: IncrementalProjectorFactory | None = None
    #: The CLI's live log under `agent/`; None means `<name>.txt`.
    log_file: str | None = None
    #: Its other records of the run under `agent/`, as seen in retained trials; a
    #: trailing slash names a tree.
    native_records: tuple[str, ...] = ()

    @property
    def agent_log_name(self) -> str:
        return self.log_file or f"{self.name}.txt"

    @property
    def native_files(self) -> tuple[str, ...]:
        """What a trial's `agent/trajectory.json` carries in ATIF, under `agent/`."""
        log = () if self.source is LiveSource.NONE else (self.agent_log_name,)
        sessions = ("sessions/",) if self.source is LiveSource.SESSIONS_DIR else ()
        return (*log, *sessions, *self.native_records)

    @property
    def agent_txt_projector(self) -> IncrementalProjectorFactory | None:
        if self.source is LiveSource.AGENT_TXT:
            return self.projector
        return self.text_projector


#: Live logs not named after the agent, as seen in retained trials (414).
_LOG_FILES: dict[str, str] = {
    "antigravity-sdk": "antigravity_sdk.txt",
    "cline-cli": "cline.txt",
    "copilot-sdk": "copilot-sdk.jsonl",
    "deepseek-harness": "dsh-events.jsonl",
    "deerflow": "deerflow.jsonl",
    "eve": "eve-events.ndjson",
    "fx": "fx.json",
    "fx-dev": "fx.json",
    "mcode": "mcode.jsonl",
    "muse-code": "muse-code.jsonl",
    "nemo-agent": "nemo-agent-output.txt",
    "openhands-sdk": "openhands_sdk.txt",
    "qwen-coder": "qwen-code.txt",
    "strands": "strands-events.jsonl",
    "zcode": "zcode.jsonl",
}


#: Native records beside the live log, from a clean trial per harness (2026-10-30).
_NATIVE_RECORDS: dict[str, tuple[str, ...]] = {
    "antigravity-cli": (
        "antigravity-cli.trajectory.jsonl",
        "antigravity-conversation.db",
        "antigravity-stream.jsonl",
    ),
    "mini-swe-agent": ("mini-swe-agent.trajectory.json",),
    "opencode": ("opencode/",),
    "opencode-v2": ("opencode-v2/",),
    "openhands": ("completions/", "openhands.trajectory.json", "sessions/"),
    "swe-agent": ("swe-agent-output/",),
    "terminus-2": ("terminus_2.pane",),
    "trae-agent": ("trae-trajectory.json",),
}


def _universal(name: str) -> HarnessLiveProfile:
    """The CLI's live log through the universal projector: its shape row when
    a retained log gave us one, the heuristic lift otherwise."""
    return HarnessLiveProfile(
        name,
        LiveTier.INCREMENTAL,
        LiveSource.AGENT_TXT,
        shaped(HARNESS_SHAPES.get(name), name),
        log_file=_LOG_FILES.get(name),
        native_records=_NATIVE_RECORDS.get(name, ()),
    )


def _none(name: str) -> HarnessLiveProfile:
    """No `agent/<name>.txt` is written (Harbor's own agents, oracle, nop)."""
    return HarnessLiveProfile(
        name,
        LiveTier.RAW,
        LiveSource.NONE,
        native_records=_NATIVE_RECORDS.get(name, ()),
    )


#: Harness name -> live profile. Add a fixture-backed row here, never a
#: second `if agent_name == ...` branch (181, principal intuition 9).
HARNESS_LIVE_PROFILES: dict[str, HarnessLiveProfile] = {
    profile.name: profile
    for profile in (
        HarnessLiveProfile(
            "codex",
            LiveTier.INCREMENTAL,
            LiveSource.SESSIONS_DIR,
            IncrementalCodexProjector,
            text_projector=IncrementalCodexExecProjector,
        ),
        HarnessLiveProfile(
            "goose",
            LiveTier.INCREMENTAL,
            LiveSource.AGENT_TXT,
            IncrementalGooseProjector,
            native_records=("goose/",),
        ),
        HarnessLiveProfile(
            "claude-code",
            LiveTier.INCREMENTAL,
            LiveSource.AGENT_TXT,
            IncrementalClaudeCodeProjector,
            native_records=("sessions/",),
        ),
        HarnessLiveProfile(
            "grok-build",
            LiveTier.INCREMENTAL,
            LiveSource.AGENT_TXT,
            IncrementalGrokBuildProjector,
            native_records=("grok-build-cli.log", "sessions/"),
        ),
        # Every other harness streams through the universal projector; a
        # harness missing here fails `test_every_runnable_harness_has_a_live_profile`.
        *(
            _none(name)
            for name in ("nop", "oracle", "terminus", "terminus-1", "terminus-2")
        ),
        *(
            _universal(name)
            for name in (
                "acp",
                "aider",
                "antigravity-cli",
                "antigravity-sdk",
                "cline-cli",
                "code-puppy",
                "computer-1",
                "copilot-cli",
                "cortex-code",
                "cursor-cli",
                "deerflow",
                "devin",
                "dspy-rlm",
                "eve",
                "fabric",
                "fx",
                "fx-dev",
                "gemini-cli",
                "hermes",
                "junie",
                "kimi-cli",
                "kimi-code",
                "langgraph",
                "mcode",
                "mimo",
                "mini-swe-agent",
                "muse-code",
                "nemo-agent",
                "openclaw",
                "opencode",
                "opencode-v2",
                "kiro-cli",
                "copilot-sdk",
                "deepseek-harness",
                "zcode",
                "openhands",
                "openhands-sdk",
                "pi",
                "qwen-coder",
                "rovodev-cli",
                "strands",
                "swe-agent",
                "trae-agent",
                "vibe",
                # GE custom agents (ge_core.harbor.custom_agents).
                "archipelago-loop",
                "archipelago-loop-truncated-tools",
                "archipelago-react-toolbelt",
                "archipelago-singleshot",
                "archipelago-responses",
                "mcp-atlas-reference",
                "mcp-atlas-lhaw-python",
                "enterpriseops-react",
                "enterpriseops-planner-react",
                "enterpriseops-decomposing-planner",
                "apex-swe-integration",
                "enterprisebench-react",
            )
        ),
    )
}

#: Derived views kept for callers written against the 181 registry.
INCREMENTAL_PROJECTORS: dict[str, IncrementalProjectorFactory] = {
    name: profile.projector
    for name, profile in HARNESS_LIVE_PROFILES.items()
    if profile.projector is not None
}
#: Harnesses whose `agent/<name>.txt` folds into structured steps (181).
SAME_FILE_PROJECTED_AGENTS: frozenset[str] = frozenset(
    name
    for name, profile in HARNESS_LIVE_PROFILES.items()
    if profile.agent_txt_projector is not None
)


def live_profile_for(agent_name: str) -> HarnessLiveProfile | None:
    return HARNESS_LIVE_PROFILES.get(agent_name)


def agent_log_name(agent_name: str) -> str:
    """The file under `agent/` the live tail reads for this harness."""
    profile = live_profile_for(agent_name)
    return profile.agent_log_name if profile is not None else f"{agent_name}.txt"


def incremental_projector_for(
    agent_name: str,
    *,
    next_step_id: int = 1,
    estimate_cost: CostEstimator | None = None,
) -> IncrementalProjector | None:
    """The projector for `agent/<name>.txt`, the file every lane's tail reads."""
    profile = live_profile_for(agent_name)
    factory = profile.agent_txt_projector if profile is not None else None
    if factory is None:
        return None
    return factory(next_step_id=next_step_id, estimate_cost=estimate_cost)
