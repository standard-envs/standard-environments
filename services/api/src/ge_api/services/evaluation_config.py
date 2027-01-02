"""Stable, public-safe configuration identity for one evaluated trial."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePath
from typing import Any, NamedTuple
from uuid import UUID

from ge_cli_core.models.job_env import (
    JOB_ENV_SELECTOR_NAMES,
    api_judge_model_fill,
    effort_selector,
    judge_provider_for_selector,
    safe_job_env_selectors,
    with_default_judge_effort,
)
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    JudgeSelector,
    litellm_byok_provider_for_model,
)
from ge_cli_core.models.model_shapes import (
    is_own_key_judge_route,
    is_self_hosted_alias,
    is_self_hosted_judge_route,
    is_self_hosted_model,
)
from ge_cli_core.models.platform_gateway_providers import (
    gateway_provider_for_model,
    is_platform_gateway_model,
)
from ge_cli_core.team import TEAM_HARNESS, team_digest
from ge_core.bundle import materialised_skill_parts
from ge_core.harbor.compaction import CompactionSetting
from ge_core.harbor.continuation import (
    TASK_CONTINUATION_KEY,
    admit_continuation_kwargs,
    split_continuation_kwargs,
)
from ge_core.harbor.harness_hosts import (
    offered_installers,
    offered_setup_hosts,
    runner_route_hosts,
)
from ge_core.harbor.harness_releases import (
    UNKNOWN_VERSION,
    bare_version,
    harness_release,
    pinned_version,
)
from ge_core.harbor.host_companions import without_companions
from ge_core.harbor.image_sources import ImageSourceError
from ge_core.harbor.launch_options import (
    admit_launch_options,
    provider_row_for_harness,
    user_facing_launch_options,
)
from ge_core.harbor.provider_support import (
    gateway_channel_for,
    harness_is_credentialless,
    recorded_gateway_channels,
)
from ge_core.harbor.source_approval import image_digest
from ge_core.harbor.team_contract import (
    PLAIN_TEAM_CLASS,
    TEAM_SEATS_ENV,
    TEAM_SEATS_FILE,
)
from ge_core.harbor.team_evidence import is_team_trial_payload
from ge_core.live.watcher import _is_import_path
from ge_core.models.credential import (
    AGENT_CREDENTIAL_FILES,
    PROVIDER_CREDENTIAL_ENV_NAMES,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.load_settings import LOAD_SETTINGS
from ge_core.models.market import CredentialSource
from ge_core.models.sampling import REASONING
from ge_core.pinned_clis import UPDATE_OFF, VERIFIER_RUNNER_ENV
from ge_core.ports.gateway_route import (
    GatewayChannel,
    GatewayProtocol,
    gateway_protocol_definition,
)

#: Paths into a trial's stored document that are not the setup; a round's identity
#: leaves them out. A new row ships with a migration calling `round_identity_rekey.py`.
ROUND_EXCLUDED_PATHS: tuple[tuple[str, ...], ...] = (
    ("judge",),  # how the trial was graded
    ("credential_source",),  # how it was paid for
    ("agent_options", "continue_until_budget"),  # the task's own task.toml setting
    ("environment", "source_build"),  # how the lane got the task's image
    ("model_parameters", "context_length"),  # the model's window
    ("model_parameters", "compact_at"),  # when the agent compacts
)
#: Keys the stored document leaves out when empty; an identity that empties one drops
#: it too, so a run that froze only a window matches a run that froze none.
ROUND_OPTIONAL_KEYS: tuple[str, ...] = ("model_parameters",)
#: The `agent_options` label naming the skill overlay a run injected, by digest.
SKILL_OVERLAY_OPTION = "skill_overlay"
PROVIDER_DEFAULT = "provider_default"
RETAINED_REASONING_EFFORTS_KEY = "_ge_reasoning_efforts"
TASK_DEFAULT = "task_default"
PUBLIC_REASONING_EFFORTS = frozenset(
    effort for provider in MODEL_PROVIDERS.values() for effort in provider.effort_values
)
JUDGE_ENV_NAMES = JOB_ENV_SELECTOR_NAMES
# First full UTC day after the metadata and Compose host-control guards reached main.
GCP_ROLE_ISOLATION_ENFORCED_AT = datetime(2026, 9, 22, tzinfo=UTC)
_AGENT_CONTROL_DEFAULTS: dict[str, object] = {
    "import_path": None,
    "n_concurrent": None,
    "concurrency_group": None,
    "skills": [],
    "override_timeout_sec": None,
    "override_setup_timeout_sec": None,
    "max_timeout_sec": None,
    "resume_trajectory": False,
    "load_trajectory": None,
    "extra_allowed_hosts": [],
    "mcp_servers": [],
    # Harbor 0.25 records these four on every agent; the runner sets none of them.
    "model_api_format": None,
    "model_api_key_name": None,
    "base_url": None,
    "skip_model_parsing": False,
}
_TOP_LEVEL_CONTROL_DEFAULTS: dict[str, object] = {
    "install_only": False,
    "timeout_multiplier": 1.0,
    "agent_timeout_multiplier": None,
    "verifier_timeout_multiplier": None,
    "agent_setup_timeout_multiplier": None,
    "environment_build_timeout_multiplier": None,
    "artifacts": [],
    "extra_instruction_paths": [],
    "extra_instructions": [],
    "user_agent": None,
    # Harbor 0.28 records these two on every trial; the runner sets neither.
    "schema_version": 1,
    "override_error_policy": {},
    # Harbor 0.32 records these two on every trial; the runner sets neither.
    "atif_versions": None,
    "atif_allow_major_conversion": False,
}
#: Time limits on getting ready (agent install, image build): they leave the task alone.
_PREPARATION_TIME_CONTROLS = frozenset(
    {"agent_setup_timeout_multiplier", "environment_build_timeout_multiplier"}
)
_ENVIRONMENT_CONTROL_DEFAULTS: dict[str, object] = {
    "type": "docker",
    "import_path": None,
    "force_build": False,
    "delete": True,
    "cpu_enforcement_policy": "auto",
    "memory_enforcement_policy": "auto",
    "override_cpus": None,
    "override_memory_mb": None,
    "override_storage_mb": None,
    "override_gpus": None,
    "override_tpu": None,
    "mounts": None,
    "extra_docker_compose": [],
    "kwargs": {},
    "extra_allowed_hosts": [],
    "stream": False,
    "record": False,
}
_SOURCE_BUILD_IMPORT = "ge_core.harbor.source_environment:SourceDockerEnvironment"
_PINNED_IMPORT = "ge_core.harbor.pinned_environment:PinnedDockerEnvironment"
_GUARDED_IMPORT = "ge_core.harbor.guarded_environment:GuardedDockerEnvironment"
_DOCKER_IMPORTS = frozenset({_SOURCE_BUILD_IMPORT, _PINNED_IMPORT, _GUARDED_IMPORT})


class TeamScoring(NamedTuple):
    """Server evidence from a platform launch and its current grading job."""

    package_source: CredentialSource | None
    selectors: dict[str, str]
    public_models: dict[str, str]

    def covers(self, seats: Mapping[str, Mapping[str, object]]) -> bool:
        """Require one exact model grant per non-scripted seat and no extra keys."""
        models = {
            name: seat.get("model")
            for name, seat in seats.items()
            if not seat.get("is_scripted")
        }
        return bool(models) and models == self.public_models


class TeamClasses(NamedTuple):
    """The Harbor classes one team trial may name; None is an ordinary task's own."""

    agent: str
    environment: str | None = None
    verifier: str | None = None


# Review (PR 4320): ADR-0063 team-harness uses team_harness.harbor with no kwargs;
# legacy Bespoke team-agent (GeTeamEnvironment/multi_agent_harness) stays separate.
#: A hosted trial's own are on its job row (`team_operator_classes`).
_LOCAL_TEAM_CLASSES = TeamClasses(
    "team_harness.harbor:TeamAgent", "team_harness.harbor:TeamEnvironment"
)
#: A team the ordinary runner starts, in the task's own environment.
_PLAIN_TEAM_CLASSES = TeamClasses(PLAIN_TEAM_CLASS)
#: What a team's own classes record; a plain team shares the type, so one lineup is
#: one setup whichever classes ran it.
_TEAM_ENVIRONMENT: dict[str, object] = {"type": "team", "source_build": False}
#: The runner's Docker SSH request: `stream` in Harbor 0.25, `enable_ssh` in 0.28.
_DOCKER_STREAM_KWARGS = (
    {"stream": False, "requested_docker_stream": False},
    {"enable_ssh": False, "requested_docker_stream": False},
)
_DOCKER_STREAM_NAMES = frozenset(
    name for shape in _DOCKER_STREAM_KWARGS for name in shape
)
#: The runner asks Harbor 0.25 to mount logs live, as every earlier run had them.
_DOCKER_MOUNT_KWARG = "auto_mounting"
_SOURCE_BUILD_KWARGS = {
    "source_build_state",
    "source_build_images",
    "source_build_registry_hosts",
    "source_build_gcp_registry_host",
    "source_build_registry_token_path",
}
_VERIFIER_CONTROL_DEFAULTS: dict[str, object] = {
    "override_timeout_sec": None,
    "max_timeout_sec": None,
    "disable": False,
}
_CONFIG_METADATA_KEYS = {
    "agent",
    "environment",
    "verifier",
    "task",
    "trial_name",
    "trials_dir",
    "job_id",
    "source_trial",
    *_TOP_LEVEL_CONTROL_DEFAULTS,
}
_REDACTED_VALUE = re.compile(r"\[redacted:[a-z0-9-]+\]")
_MISSING = object()
_PUBLIC_CONFIGURATION_DIGEST_DOMAIN = b"ge.public-evaluation-configuration.v1\0"
#: Shown beside a configuration, not part of its identity: a level moves as runs land.
_DISPLAY_ONLY_FIELDS = frozenset({"effective_reasoning_effort"})
#: How a proxied run's provider starts (`api-proxy-agent-openai`).
API_PROXY_PROVIDER = "api-proxy"
#: How records stored before 2026-12-21 named a proxied model (`proxy-agent/<model>`).
LEGACY_PROXY_NAME_PREFIX = "proxy-"


class UnrecordedReason(StrEnum):
    """Which check left a trial with no leaderboard record, stored as a fixed label."""

    CREDENTIAL_SOURCE_UNKNOWN = "credential_source_unknown"
    JUDGE_EXPOSED_TO_AGENT = "judge_exposed_to_agent"
    NO_MODEL_INFO = "no_model_info"
    CLI_VERSION_MISSING = "cli_version_missing"
    MODEL_IDENTITY_UNPROVEN = "model_identity_unproven"
    AGENT_OPTION_NOT_ACCEPTED = "agent_option_not_accepted"
    JUDGE_SETTING_NOT_ALLOWED = "judge_setting_not_allowed"
    JUDGE_SELF_HOSTED = "judge_self_hosted"
    JUDGE_MODEL_UNNAMED = "judge_model_unnamed"
    JUDGE_CREDENTIAL_SOURCE_UNKNOWN = "judge_credential_source_unknown"
    REGRADE_SOURCE_UNPROVEN = "regrade_source_unproven"
    RECORD_UNREADABLE = "record_unreadable"


#: The sentence a page shows for each label; the web shows this text, never its own.
UNRECORDED_REASON_TEXT: dict[str, str] = {
    UnrecordedReason.CREDENTIAL_SOURCE_UNKNOWN: (
        "How the run was paid for was not recorded."
    ),
    UnrecordedReason.JUDGE_EXPOSED_TO_AGENT: (
        "The agent could reach the judge's credential or model."
    ),
    UnrecordedReason.NO_MODEL_INFO: "Harbor recorded no model information.",
    UnrecordedReason.CLI_VERSION_MISSING: "The CLI or its version was not recorded.",
    UnrecordedReason.MODEL_IDENTITY_UNPROVEN: (
        "The model the run used could not be proven."
    ),
    UnrecordedReason.AGENT_OPTION_NOT_ACCEPTED: (
        "The run used an agent option the leaderboard does not accept."
    ),
    UnrecordedReason.JUDGE_SETTING_NOT_ALLOWED: (
        "The judge used a setting outside the allowed list."
    ),
    UnrecordedReason.JUDGE_SELF_HOSTED: "A self-hosted judge cannot be recorded.",
    UnrecordedReason.JUDGE_MODEL_UNNAMED: (
        "The judge's model was left to its CLI and never named."
    ),
    UnrecordedReason.JUDGE_CREDENTIAL_SOURCE_UNKNOWN: (
        "How the judge was paid for was not recorded."
    ),
    UnrecordedReason.REGRADE_SOURCE_UNPROVEN: (
        "This regrade's source run could not be proven."
    ),
    UnrecordedReason.RECORD_UNREADABLE: "The run's record could not be read.",
}
#: What a page says for trials with no record and no known stored label; it reads
#: the same beside a count of one trial or many.
NO_STORED_REASON_TEXT = "No reason was stored."


def public_evaluation_configuration_digest(document: Mapping[str, object]) -> str:
    """Domain-separated identity over one response's public configuration fields."""
    encoded = json.dumps(
        {
            field: value
            for field, value in document.items()
            if field not in _DISPLAY_ONLY_FIELDS
        },
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    digest = hashlib.sha256(_PUBLIC_CONFIGURATION_DIGEST_DOMAIN + encoded).hexdigest()
    return f"sha256:{digest}"


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def configuration_credential_source(
    own: CredentialSource, source_agent: CredentialSource | None
) -> CredentialSource:
    """The credential source a trial's configuration is proven under: a regrade's
    source agent job's, where its agent ran, else (none recorded) the trial's own."""
    if source_agent is None or source_agent is CredentialSource.UNKNOWN:
        return own
    return source_agent


def predates_gcp_role_isolation(
    environment: str, submitted_at: datetime, harbor_job_config: Mapping[str, object]
) -> bool:
    """Whether a GCP run with an agent phase predates the agent-container isolation
    boundary, so its agent could have reached judge material."""
    source_jobs = harbor_job_config.get("source_jobs")
    grading_only = (
        isinstance(source_jobs, list)
        and bool(source_jobs)
        and not harbor_job_config.get("agents")
    )
    return (
        environment == "gcpbatch"
        and submitted_at < GCP_ROLE_ISOLATION_ENFORCED_AT
        and not grading_only
    )


def judge_credential_exposed_to_agent(
    environment: str,
    submitted_at: datetime,
    harbor_job_config: Mapping[str, object],
    *,
    has_distinct_judge_credential: bool,
) -> bool:
    """Whether a distinct judge credential sat in a run before GCP role isolation."""
    return has_distinct_judge_credential and predates_gcp_role_isolation(
        environment, submitted_at, harbor_job_config
    )


def judge_model_exposed_to_agent(
    harbor_job_config: Mapping[str, object],
    *,
    model: str | None,
    judge_model: str | None,
) -> bool:
    """Whether a fresh agent phase shares a gateway key with another judge model."""
    if judge_model is None or judge_model == model:
        return False
    source_jobs = harbor_job_config.get("source_jobs")
    grading_only = (
        isinstance(source_jobs, list)
        and bool(source_jobs)
        and not harbor_job_config.get("agents")
    )
    return not grading_only


def judge_model_unnamed(env: Mapping[str, str]) -> bool:
    """Whether a CLI judge left its model to the CLI, which no record can name."""
    provider = judge_provider_for_selector(env.get("REWARDKIT_JUDGE", TASK_DEFAULT))
    return (
        provider is not None
        and provider.judge_selector is JudgeSelector.CLI_NAME
        and env.get("REWARDKIT_MODEL", TASK_DEFAULT) == TASK_DEFAULT
    )


def judge_identity(env: Mapping[str, str]) -> dict[str, str]:
    """The judge these selectors name, as a trial records it: backend, model and
    reasoning level, each at its default when no selector sets it."""
    backend = env.get("REWARDKIT_JUDGE", TASK_DEFAULT)
    provider = judge_provider_for_selector(backend)
    effort_env = provider.judge_effort_env if provider is not None else None
    return {
        "backend": backend,
        "model": env.get("REWARDKIT_MODEL", TASK_DEFAULT),
        "effort": env.get(effort_env, PROVIDER_DEFAULT)
        if effort_env is not None
        else PROVIDER_DEFAULT,
    }


def judge_model_identity(backend: object, model: object) -> object:
    """A judge's model as `<provider>/<slug>`: a CLI's model, or what a routed or
    saved-key selector names after its route prefix; else its backend and model."""
    provider = (
        judge_provider_for_selector(backend) if isinstance(backend, str) else None
    )
    named = (
        model if isinstance(model, str) and model not in ("", TASK_DEFAULT) else None
    )
    slug: str | None = named
    if provider is not None and provider.judge_selector is JudgeSelector.PROVIDER_ROUTE:
        route = provider.own_key_judge_prefix
        if not (route and str(backend).startswith(f"{route}/")):
            route = provider.judge_route_prefix
        slug = (named or str(backend)).removeprefix(f"{route}/")
    if provider is None or not slug:
        # An unknown route or a CLI naming no model never reads as the task default.
        return ("unresolved", backend, model)
    # Agy and OpenRouter keep their own prefix: their slugs spell a vendor's model
    # differently (tier suffix, dotted versions), so they never match its direct route.
    prefix = provider.harbor_model_prefix
    return f"{prefix}/{slug.removeprefix(f'{prefix}/')}"


def _judge_key(judge: Mapping[str, object]) -> tuple[object, object]:
    """A recorded judge as campaigns compare it: its model and level, where a record
    with no level reads as the level a judge naming none runs at now."""
    backend, model, effort = (
        judge.get(name) for name in ("backend", "model", "effort")
    )
    selector = effort_selector(backend) if isinstance(backend, str) else None
    # Review finding shown invalid: no judge record lacks `effort`; all 9,029 trials
    # on production with a judge record carry a string there (read 2026-11-12).
    if effort == PROVIDER_DEFAULT and selector is not None and isinstance(model, str):
        # Runs before 2026-11-10 named no judge level; every launch since fills one.
        named = {"REWARDKIT_JUDGE": str(backend), "REWARDKIT_MODEL": model}
        effort = (with_default_judge_effort(named) or {}).get(selector, effort)
    return judge_model_identity(backend, model), effort


def same_judge(env: Mapping[str, str], recorded: object) -> bool:
    """Whether a trial's `recorded` judge is the one `env` selects: the same model at
    the same level, by whichever route."""
    return isinstance(recorded, Mapping) and _judge_key(recorded) == _judge_key(
        judge_identity(env)
    )


def same_judge_selectors(left: Mapping[str, str], right: Mapping[str, str]) -> bool:
    """Whether two sets of selectors name one judge at one reasoning level."""
    return _judge_key(judge_identity(left)) == _judge_key(judge_identity(right))


def is_round_model(model: str | None, model_name: str) -> bool:
    """Whether a launch model id such as `openai/gpt-6.1-sol` names the round's."""
    return model is not None and (
        model == model_name or model.endswith(f"/{model_name}")
    )


def campaign_judge_refusal(env: Mapping[str, str]) -> str | None:
    """Why a campaign cannot count this judge's grades: a self-hosted judge, or a CLI
    judge with no named model, leaves its trials with no evaluation record."""
    if is_self_hosted_judge_route(env.get("REWARDKIT_JUDGE", "")):
        return "a campaign cannot use a self-hosted judge"
    if judge_model_unnamed(env):
        return "a campaign needs a named judge model"
    return None


def _uses_only_defaults(value: object, defaults: Mapping[str, object]) -> bool:
    if not isinstance(value, Mapping):
        return False
    if any(not isinstance(name, str) or name not in defaults for name in value):
        return False
    return all(
        name not in value
        or (type(value[name]) is type(default) and value[name] == default)
        for name, default in defaults.items()
    )


#: `harbor.utils.env.redact_sensitive_value`: `****`, or 4 + `****` + 3 characters.
_HARBOR_MASKED_VALUE = re.compile(r"\*{4}|.{4}\*{4}.{3}", re.S)


def _safe_secret_value(name: str, value: str) -> bool:
    """A retained secret Harbor or we redacted, its unexpanded `${NAME}` template, or a
    blank, which Harbor 0.25 stores as it is and 0.24 masked like a secret."""
    # A review asked to accept a blank for task fills only. Under 0.24 a blank was
    # stored as `****` and passed here for every caller, so this keeps what was
    # accepted; a run whose key really was blank reached no model and has no score.
    return (
        value == ""
        or value == f"${{{name}}}"
        or _REDACTED_VALUE.fullmatch(value) is not None
        or _HARBOR_MASKED_VALUE.fullmatch(value) is not None
    )


#: Harbor before 0.24 (#2925) also treated a `..._TOKENS` name as sensitive, so runs
#: recorded then store aider's compaction variable as `****`.
_PRE_024_SENSITIVE_NAME = re.compile(r"KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH", re.I)


def _is_harbor_redaction_of(name: str, expected: str, stored: str) -> bool:
    """Whether `stored` is Harbor's redaction of `expected` under a sensitive name, by
    0.24's rule or the older one that recorded runs used."""
    from harbor.utils.env import is_sensitive_env_key, redact_sensitive_value

    sensitive = is_sensitive_env_key(name) or bool(_PRE_024_SENSITIVE_NAME.search(name))
    return sensitive and stored == redact_sensitive_value(expected)


def _is_canonical_uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _is_harbor_redacted_absolute_path(value: str) -> bool:
    """Match Harbor's four-prefix, four-star, three-suffix redaction."""
    return len(value) == 11 and value.startswith("/") and value[4:8] == "****"


def _safe_runner_oauth_path(
    harness: str,
    name: str,
    value: str,
    credential_source: CredentialSource,
    agent_credential_provider: CredentialProvider | None,
) -> bool:
    """Recognize a runner-owned credential file without retaining its path."""
    credential_file = next(
        (
            row
            for row in AGENT_CREDENTIAL_FILES
            if row.harness == harness and row.path_env == name
        ),
        None,
    )
    if credential_file is None or credential_source is not CredentialSource.BYO_OAUTH:
        return False
    provider = provider_row_for_harness(harness)
    # A harness signs in to one subscription provider; a deleted binding still means it.
    own_provider = (
        provider is not None
        and (agent_credential_provider or provider.credential_provider)
        is provider.credential_provider
    )
    # Harbor's unexpanded `${NAME}` template names the file and holds no path.
    if own_provider and (
        value == f"${{{name}}}" or _is_harbor_redacted_absolute_path(value)
    ):
        return True
    return _is_job_secret(value, credential_file.filename)


def _is_job_secret(value: str, filename: str) -> bool:
    """Whether *value* is the runner's path for *filename* in a job's secrets folder."""
    path = PurePath(value)
    if not path.is_absolute() or ".." in path.parts or len(value) > 2048:
        return False
    if path.name != filename or path.parent.name != "secrets":
        return False
    return _is_canonical_uuid(path.parent.parent.name)


def _channel_base_url(
    channel: GatewayChannel, value: Mapping[object, object]
) -> str | None:
    endpoint = value.get(channel.base_url_env)
    if not isinstance(endpoint, str) or not endpoint.strip() or len(endpoint) > 2048:
        return None
    suffix = channel.base_url_suffix
    if suffix:
        if not endpoint.endswith(suffix):
            return None
        base_url = endpoint[: -len(suffix)]
        if not base_url:
            return None
    else:
        base_url = endpoint
    return base_url


#: Env names the runner adds to agents and verifiers so no CLI replaces itself; they
#: never change what a trial measures, so any of them may appear in a retained env.
_UPDATE_SWITCH_NAMES = frozenset(name for env in UPDATE_OFF.values() for name in env)


# An unknown key here, empty or masked, can only be a runner fill: the retained
# `verifier.env` is Harbor's host-side trial-config copy of the job-level env,
# which only `_credential_channels` writes. An empty unused judge selector never
# gets here: `_grader_judge_env` passes it as `own_env` (unset in both).
def _is_task_fill(name: str, value: str) -> bool:
    """An entry the runner fills under a task's own key (`task_env.verifier_fills`): a
    saved secret or an unused judge name, empty or redacted; never a judge selector."""
    return name not in JUDGE_ENV_NAMES and _safe_secret_value(name, value)


def _safe_retained_env(
    value: object,
    *,
    harness: str,
    credential_source: CredentialSource,
    agent_credential_provider: CredentialProvider | None = None,
    channel: GatewayChannel | None = None,
    allow_runner_oauth_path: bool = False,
    own_env: Mapping[str, str] | None = None,
    task_fills: bool = False,
) -> bool:
    """Whether a retained env holds only what the route, update switches and `own_env`
    put there, plus a verifier's (`task_fills`) task fills and `VERIFIER_RUNNER_ENV`."""
    if not isinstance(value, Mapping):
        return False
    own_env = own_env or {}
    # A verifier also carries the runner's own names (`VERIFIER_RUNNER_ENV`); an agent
    # never does.
    runner_names = _UPDATE_SWITCH_NAMES | (VERIFIER_RUNNER_ENV if task_fills else set())
    base_url = _channel_base_url(channel, value) if channel is not None else None
    expected_channel_env: Mapping[str, str] = {}
    if channel is not None and base_url is not None:
        expected_channel_env = channel.runtime_env(key="unused", base_url=base_url)
        names = set(value) - runner_names
        expected = set(expected_channel_env) | {channel.api_key_env} | set(own_env)
        if not expected <= names or any(
            not isinstance(name, str)
            or not isinstance(value[name], str)
            or not (task_fills and _is_task_fill(name, value[name]))
            for name in names - expected
        ):
            return False
    for name, item in value.items():
        if not isinstance(name, str) or not isinstance(item, str):
            return False
        # Review (Codex, PR 1184) asked to check the value too. Not needed: the runner's
        # channels overwrite any earlier value with the table's, so a stored switch only
        # holds that value, and none of 5,508 earlier trial configs carry these names.
        if name in runner_names:
            continue
        if name in own_env:
            if item != own_env[name] and not _is_harbor_redaction_of(
                name, own_env[name], item
            ):
                return False
            continue
        if name in PROVIDER_CREDENTIAL_ENV_NAMES or (
            channel is not None and name == channel.api_key_env
        ):
            if not _safe_secret_value(name, item):
                return False
            continue
        if allow_runner_oauth_path and _safe_runner_oauth_path(
            harness,
            name,
            item,
            credential_source,
            agent_credential_provider,
        ):
            continue
        if (task_fills and _is_task_fill(name, item)) and (
            channel is None
            or (name != channel.base_url_env and name not in channel.extra_env)
        ):
            continue
        if channel is None or base_url is None:
            return False
        if name == channel.base_url_env:
            continue
        if name not in channel.extra_env or item != expected_channel_env.get(name):
            return False
    return True


def _pinned_kwargs(kwargs: object) -> bool:
    """Exactly the runner's shape: `frozen_images`, each alias to a pinned digest."""
    if type(kwargs) is not dict or set(kwargs) != {"frozen_images"}:
        return False
    frozen = kwargs["frozen_images"]
    if type(frozen) is not dict or not frozen:
        return False
    for alias, reference in frozen.items():
        if not isinstance(alias, str) or not isinstance(reference, str):
            return False
        try:
            image_digest(reference)
        except ImageSourceError:
            return False
    return True


def _safe_environment(
    value: object, *, team: TeamClasses | None = None, package: bool = False
) -> dict[str, object] | None:
    """Project default or runner-owned Docker/Team environment controls."""
    if not isinstance(value, Mapping):
        return None
    environment = value
    if any(not isinstance(name, str) for name in environment):
        return None
    import_path = environment.get("import_path")
    if team is not None and team.environment and import_path == team.environment:
        skip = {"type", "import_path", "kwargs"}
        if package:
            skip.add("delete")
        env_def = {
            n: d for n, d in _ENVIRONMENT_CONTROL_DEFAULTS.items() if n not in skip
        }
        env_ctl = {n: v for n, v in environment.items() if n not in skip}
        if (
            environment.get("type") not in (None, "docker", "team")
            or not _uses_only_defaults(env_ctl, env_def)
            or type(environment.get("kwargs", {})) is not dict
        ):
            return None
        kwargs = environment.get("kwargs", {})
        if package:
            delete = environment.get("delete", _ENVIRONMENT_CONTROL_DEFAULTS["delete"])
            keep = kwargs.get("keep_containers", False)
            if (
                type(delete) is not bool
                or type(keep) is not bool
                or kwargs.keys() - {"keep_containers"}
            ):
                return None
            return {
                **_TEAM_ENVIRONMENT,
                "package_class": team.environment,
                "delete": delete,
                "keep_containers": keep,
            }
        return None if kwargs else dict(_TEAM_ENVIRONMENT)
    source_build = import_path == _SOURCE_BUILD_IMPORT
    pinned = import_path == _PINNED_IMPORT
    if import_path is not None and (
        not isinstance(import_path, str) or import_path not in _DOCKER_IMPORTS
    ):
        return None
    environment_type = environment.get("type", "docker")
    if (
        not isinstance(environment_type, str)
        or not environment_type.strip()
        or len(environment_type) > 128
    ):
        return None
    defaults = {
        name: default
        for name, default in _ENVIRONMENT_CONTROL_DEFAULTS.items()
        if name not in {"type", "import_path", "kwargs"}
    }
    controls = {
        name: item
        for name, item in environment.items()
        if name not in {"type", "import_path", "kwargs"}
    }
    if not _uses_only_defaults(controls, defaults):
        return None
    kwargs = environment.get("kwargs", {})
    if import_path is not None:
        if environment_type != "docker" or not isinstance(kwargs, Mapping):
            return None
        if _DOCKER_STREAM_NAMES & kwargs.keys():
            stream_controls = {
                name: kwargs[name] for name in _DOCKER_STREAM_NAMES if name in kwargs
            }
            if not any(
                stream_controls.keys() == shape.keys()
                and _uses_only_defaults(stream_controls, shape)
                for shape in _DOCKER_STREAM_KWARGS
            ):
                return None
            kwargs = {
                name: item
                for name, item in kwargs.items()
                if name not in _DOCKER_STREAM_NAMES
            }
        if _DOCKER_MOUNT_KWARG in kwargs:
            if kwargs[_DOCKER_MOUNT_KWARG] is not True:
                return None
            kwargs = {
                name: item
                for name, item in kwargs.items()
                if name != _DOCKER_MOUNT_KWARG
            }
    if pinned:
        # The pins are the digests the job froze at submit, so the identity is Docker's.
        if environment_type != "docker" or not _pinned_kwargs(kwargs):
            return None
        return {"type": environment_type, "source_build": False}
    if not source_build:
        if type(kwargs) is not dict or kwargs:
            return None
        return {"type": environment_type, "source_build": False}
    if not isinstance(kwargs, Mapping) or set(kwargs) != _SOURCE_BUILD_KWARGS:
        return None
    state = kwargs.get("source_build_state")
    images = kwargs.get("source_build_images")
    registry_hosts = kwargs.get("source_build_registry_hosts")
    gcp_host = kwargs.get("source_build_gcp_registry_host")
    token_path = kwargs.get("source_build_registry_token_path")
    if (
        not isinstance(state, str)
        or not state.strip()
        or not PurePath(state).is_absolute()
        or PurePath(state).parent.name != ".image-builds"
        or not _is_canonical_uuid(PurePath(state).name)
        or not isinstance(images, Mapping)
        or any(
            not isinstance(name, str) or not isinstance(image, str)
            for name, image in images.items()
        )
        or not isinstance(registry_hosts, list)
        or any(not isinstance(host, str) or not host for host in registry_hosts)
        or (gcp_host is not None and (not isinstance(gcp_host, str) or not gcp_host))
        or (
            token_path is not None
            and (
                not isinstance(token_path, str)
                or not token_path
                or not PurePath(token_path).is_absolute()
            )
        )
    ):
        return None
    return {"type": environment_type, "source_build": True}


def _gateway_model(channel: GatewayChannel, requested_model: object) -> str | None:
    if not isinstance(requested_model, str) or not requested_model:
        return None
    prefix = channel.harbor_model_prefix
    if prefix is None:
        return requested_model
    expected_prefix = f"{prefix}/"
    return (
        requested_model.removeprefix(expected_prefix)
        if requested_model.startswith(expected_prefix)
        else None
    )


def _stored_gateway_model(channel: GatewayChannel, requested: object) -> str | None:
    """The gateway model a stored agent entry ran on: ingest stores self-hosted and
    own-key runs under their own name, any other still carries the channel's prefix."""
    if isinstance(requested, str) and is_self_hosted_model(requested):
        return requested
    gateway_model = _gateway_model(channel, requested)
    route = (channel.harbor_model_prefix or "").partition("/")[0]
    if (
        gateway_model is None
        and isinstance(requested, str)
        and not (route and requested.startswith(f"{route}/"))
        and litellm_byok_provider_for_model(requested) is not None
    ):
        return requested
    return gateway_model


def _recorded_channel(harness: str, agent: object) -> GatewayChannel:
    """The channel a stored agent entry was launched under: the first earlier one
    whose model prefix and fixed kwargs it carries, else today's. Fails closed."""
    *earlier, current = recorded_gateway_channels(harness)
    if not isinstance(agent, Mapping):
        return current
    kwargs = agent.get("kwargs")
    held = kwargs if isinstance(kwargs, Mapping) else {}
    for channel in earlier:
        named = _stored_gateway_model(channel, agent.get("model_name")) is not None
        if named and all(name in held for name in channel.agent_kwargs):
            return channel
    return current


def _expected_compaction(
    frozen: object,
    channel: GatewayChannel | None,
    agent: Mapping[str, Any],
    context_length: int | None,
) -> tuple[dict[str, str], dict[str, Any]] | None:
    """The compaction env and kwargs this entry must hold: the setting its job froze
    for it, filled; empty when the job froze none for it; None when unreadable."""
    if not isinstance(frozen, Mapping) or channel is None or context_length is None:
        return {}, {}
    try:
        setting = CompactionSetting.from_mapping(frozen)
    except (TypeError, ValueError):
        return None
    env = agent.get("env")
    base_url = _channel_base_url(channel, env) if isinstance(env, Mapping) else None
    gateway_model = _stored_gateway_model(channel, agent.get("model_name"))
    if base_url is None or gateway_model is None:
        return None
    return setting.filled(
        context_length,
        base_url=channel.endpoint(base_url),
        gateway_model=gateway_model,
    )


def _without_fixed_gateway_kwargs(
    channel: GatewayChannel,
    agent: Mapping[str, Any],
    kwargs: Mapping[object, object],
) -> dict[str, object] | None:
    if not channel.agent_kwargs:
        if any(not isinstance(name, str) for name in kwargs):
            return None
        return {name: value for name, value in kwargs.items() if isinstance(name, str)}
    env = agent.get("env")
    if not isinstance(env, Mapping):
        return None
    base_url = _channel_base_url(channel, env)
    gateway_model = _stored_gateway_model(channel, agent.get("model_name"))
    if base_url is None or gateway_model is None:
        return None
    expected = channel.agent_kwargs_for(base_url=base_url, gateway_model=gateway_model)
    if any(kwargs.get(name, _MISSING) != value for name, value in expected.items()):
        return None
    return {
        name: value
        for name, value in kwargs.items()
        if isinstance(name, str) and name not in expected
    }


def _compaction_context_length(
    parameters: Mapping[str, float | int | str | list[str]] | None,
) -> int | None:
    """The context length a route told its agents to compact against, or None."""
    length = (parameters or {}).get("context_length")
    applied = "compact_at" in (parameters or {})
    return length if applied and isinstance(length, int) else None


def _without_runner_hosts(
    harness: str, config: Mapping[str, Any], *, routed: bool
) -> Mapping[str, Any]:
    """The config without the allowlists `local_runner` derives for this agent; a host
    it would not add stays, so the default checks leave the run unresolved."""
    agent = config.get("agent")
    environment = config.get("environment")
    if not isinstance(agent, Mapping) or not isinstance(environment, Mapping):
        return config
    hosts = agent.get("extra_allowed_hosts")
    setup = environment.get("extra_allowed_hosts", [])
    if (
        type(hosts) is not list
        or not hosts
        or any(type(host) is not str for host in hosts)
    ):
        return config
    derived = runner_route_hosts(
        harness, _text(agent.get("model_name")), hosts, routed=routed
    )
    # An empty list predates recorded setup hosts; a job's agents share one environment.
    # Companions compare out, but one the runner needs itself must be in the list.
    if derived is None or not (
        setup in ([], list(derived.setup))
        or (
            type(setup) is list
            and all(type(host) is str for host in setup)
            and set(without_companions(derived.setup)) <= set(setup)
            and set(without_companions(setup))
            <= set(without_companions(offered_setup_hosts()))
        )
    ):
        return config
    return {
        **config,
        "agent": {k: v for k, v in agent.items() if k != "extra_allowed_hosts"},
        "environment": {
            k: v for k, v in environment.items() if k != "extra_allowed_hosts"
        },
    }


def _is_plain_team(config: Mapping[str, Any]) -> bool:
    """Whether the ordinary runner started this trial's whole team with one class."""
    agent = config.get("agent")
    return (
        isinstance(agent, Mapping)
        and agent.get("import_path") == _PLAIN_TEAM_CLASSES.agent
    )


def _package_classes(config: Mapping[str, Any]) -> TeamClasses | None:
    """Read Harbor's CLI name or explicit import path without loading package code."""
    agent = config.get("agent")
    environment = config.get("environment", {})
    if not isinstance(agent, Mapping) or not isinstance(environment, Mapping):
        return None
    path = agent.get("import_path")
    if path is None:
        path = agent.get("name")
    if not isinstance(path, str) or not _is_import_path(path):
        return None
    env = environment.get("import_path")
    if env is None or (isinstance(env, str) and env in _DOCKER_IMPORTS):
        return TeamClasses(path)
    if not isinstance(env, str) or not _is_import_path(env):
        return None
    return TeamClasses(path, env)


def _without_team_launch(config: Mapping[str, Any]) -> Mapping[str, Any]:
    """The config without what `local_runner` gives a plain team: its seats file and its
    agents' hosts. A setup host no harness has stays, leaving the run unresolved."""
    agent = config["agent"]
    environment = config.get("environment")
    env = agent.get("env")
    if not isinstance(environment, Mapping) or not isinstance(env, Mapping):
        return config
    seats_file = env.get(TEAM_SEATS_ENV)
    # The model hosts are read as the seats' own uncompared: only the runner writes
    # them, over whatever the job named.
    hosts = agent.get("extra_allowed_hosts", [])
    setup = environment.get("extra_allowed_hosts", [])
    # Review finding shown invalid (PR 4594: compare with this lineup's hosts): the rule
    # is `_without_runner_hosts`'s for one agent, and no launch lets a user name a host.
    if (
        not isinstance(seats_file, str)
        or not _is_job_secret(seats_file, TEAM_SEATS_FILE)
        or any(
            type(names) is not list or any(type(host) is not str for host in names)
            for names in (hosts, setup)
        )
        or not set(without_companions(setup))
        <= {*without_companions(offered_setup_hosts()), *offered_installers()}
    ):
        return config
    return {
        **config,
        "agent": {
            **{k: v for k, v in agent.items() if k != "extra_allowed_hosts"},
            "env": {k: v for k, v in env.items() if k != TEAM_SEATS_ENV},
        },
        "environment": {
            k: v for k, v in environment.items() if k != "extra_allowed_hosts"
        },
    }


def _safe_options(
    harness: str,
    config: Mapping[str, Any],
    credential_source: CredentialSource,
    uses_gateway_route: bool,
    harness_version: str,
    agent_credential_provider: CredentialProvider | None,
    compaction_context_length: int | None = None,
    compaction_settings: Mapping[str, Any] | None = None,
    *,
    agent_routed: bool,
    judge_env: Mapping[str, str] | None = None,
    judge_proxy: bool = False,
    team: TeamClasses | None = None,
    package: bool = False,
) -> tuple[dict[str, object], dict[str, object], bool] | None:
    """A stored trial config's admitted options, its environment identity and whether
    its agent was told to compact against the route's context length; None if unsafe."""
    if any(
        not isinstance(name, str) or name not in _CONFIG_METADATA_KEYS
        for name in config
    ):
        return None
    for name, default in _TOP_LEVEL_CONTROL_DEFAULTS.items():
        if name in _PREPARATION_TIME_CONTROLS:
            continue  # time to install or build, never time on the task
        if name in config and (
            type(config[name]) is not type(default) or config[name] != default
        ):
            return None
    plain_team = team is _PLAIN_TEAM_CLASSES
    config = (
        _without_team_launch(config)
        if plain_team
        else _without_runner_hosts(harness, config, routed=agent_routed)
    )
    environment_identity = _safe_environment(
        config.get("environment", {}), team=team, package=package
    )
    if environment_identity is None:
        return None
    if plain_team:
        # Review finding shown invalid (PR 4594: built and pulled images share a
        # digest): they do for every run (`ROUND_EXCLUDED_PATHS`). The type names a
        # team, so one lineup is one setup whichever classes ran it (ADR-0095).
        environment_identity["type"] = _TEAM_ENVIRONMENT["type"]
    agent_channel: GatewayChannel | None = None
    verifier_channel: GatewayChannel | None = None
    # A regrade's agent ran under its source job's route, its grader under its own.
    try:
        if agent_routed:
            agent_channel = _recorded_channel(harness, config.get("agent"))
        # A judge on a saved key reaches the gateway under its own key, route or not.
        judge = judge_provider_for_selector((judge_env or {}).get("REWARDKIT_JUDGE"))
        if judge_proxy and judge and judge.harness:
            verifier_channel = gateway_channel_for(judge.harness)
        elif uses_gateway_route or is_own_key_judge_route(
            (judge_env or {}).get("REWARDKIT_JUDGE", "")
        ):
            verifier_channel = gateway_protocol_definition(
                GatewayProtocol.OPENAI_COMPATIBLE
            )
    except (KeyError, ValueError):
        return None
    if "verifier" in config:
        verifier = config["verifier"]
        if not isinstance(verifier, Mapping):
            return None
        verifier_controls = {
            name: value for name, value in verifier.items() if name != "env"
        }
        if team is not None and verifier_controls.get("import_path") == team.verifier:
            verifier_controls.pop("import_path", None)
        hosts = verifier_controls.get("extra_allowed_hosts")
        # The runner adds the one gateway host a gateway judge calls. Read as that
        # host uncompared: only the runner writes it; no task or request can set it.
        if verifier_channel is not None and type(hosts) is list and len(hosts) == 1:
            del verifier_controls["extra_allowed_hosts"]
        if not _uses_only_defaults(verifier_controls, _VERIFIER_CONTROL_DEFAULTS) or (
            "env" in verifier
            and not _safe_retained_env(
                verifier["env"],
                harness=harness,
                credential_source=credential_source,
                channel=verifier_channel,
                own_env=judge_env,
                task_fills=True,
            )
        ):
            return None
    # Review 761: not refused when the job froze a compaction setting. Harbor's
    # `TrialConfig.agent` has a default factory, so every result it writes carries
    # an agent entry; a payload without one never came from a run a launch started.
    if "agent" not in config:
        return {}, environment_identity, False
    agent = config["agent"]
    if not isinstance(agent, Mapping):
        return None
    allowed_agent_keys = {
        "name",
        "model_name",
        "env",
        "kwargs",
        *_AGENT_CONTROL_DEFAULTS,
    }
    if any(
        not isinstance(name, str) or name not in allowed_agent_keys for name in agent
    ):
        return None
    agent_name = agent.get("name")
    if agent_name is not None and (
        not isinstance(agent_name, str)
        or (
            agent_name != harness
            and not (package and team and agent_name == team.agent)
        )
        or len(agent_name) > 128
    ):
        return None
    requested_model = agent.get("model_name")
    if requested_model is not None and (
        not isinstance(requested_model, str)
        or not requested_model.strip()
        or len(requested_model) > 256
    ):
        return None
    for name, default in _AGENT_CONTROL_DEFAULTS.items():
        # `_skill_overlay` turns skills into identity; a team permits its own agent.
        if name in agent and name != "skills":
            value = agent[name]
            if team is not None and name == "import_path" and value == team.agent:
                continue
            if type(value) is not type(default) or value != default:
                return None
    compaction = _expected_compaction(
        (compaction_settings or {}).get(harness),
        agent_channel,
        agent,
        compaction_context_length,
    )
    if compaction is None:
        return None
    compaction_env, compaction_kwargs = compaction
    # The switch is per agent: the route states it for the job, the entry for itself.
    compacted = bool(compaction_env or compaction_kwargs)
    env = agent.get("env")
    kwargs = agent.get("kwargs", {})
    if not isinstance(kwargs, Mapping):
        return None
    if env is not None and not _safe_retained_env(
        env,
        harness=harness,
        credential_source=credential_source,
        agent_credential_provider=agent_credential_provider,
        channel=agent_channel,
        allow_runner_oauth_path=True,
        own_env=compaction_env,
    ):
        return None
    if harness == TEAM_HARNESS or package:
        if requested_model is not None or type(kwargs) is not dict or bool(kwargs):
            return None
        if package and team is not None:
            return (
                {"launcher": "package", "package_class": team.agent},
                environment_identity,
                False,
            )
        return {}, environment_identity, False
    if "kwargs" not in agent and not compaction_kwargs:
        return {}, environment_identity, compacted
    try:
        candidate_kwargs = (
            _without_fixed_gateway_kwargs(agent_channel, agent, kwargs)
            if agent_channel is not None
            else dict(kwargs)
        )
        if candidate_kwargs is None:
            return None
        # The agent's own compaction kwargs are the route's, checked and set aside.
        for name, value in compaction_kwargs.items():
            if candidate_kwargs.pop(name, _MISSING) != value:
                return None
        release = harness_release(harness)
        if release is not None and release.version_kwarg in candidate_kwargs:
            # A pin is identity only when Harbor echoed it as agent_info.version.
            pinned = pinned_version(harness, candidate_kwargs)
            for name in release.pin_kwargs:
                candidate_kwargs.pop(name, None)
            if pinned is None or pinned != harness_version:
                return None
        candidate_kwargs, continuation = split_continuation_kwargs(
            harness, candidate_kwargs
        )
        # `sampling_<field>` kwargs need no handling here: only a ported agent on a
        # self-hosted model carries them, and that trial is already unresolved by its
        # `import_path` above; the route's frozen sampling is `model_parameters`.
        admitted = {option.name for option in user_facing_launch_options(harness)}
        if any(name not in admitted for name in candidate_kwargs):
            return None
        validated: dict[str, object] = dict(
            admit_launch_options(harness, candidate_kwargs)
        )
        if continuation:
            # One GE label, not the agent's kwargs: continuation runs are one class.
            admit_continuation_kwargs(harness, continuation)
            validated[TASK_CONTINUATION_KEY] = True
        return validated, environment_identity, compacted
    except (ImportError, ValueError):
        return None


def _provider_model_name(
    provider_name: str,
    resolved_model_name: str | None,
    fallback: str,
) -> str | None:
    """Return a model name only when an explicit provider prefix agrees."""
    if resolved_model_name is None:
        model_name = fallback.removeprefix(f"{provider_name}/")
    else:
        candidate_provider, separator, model_name = resolved_model_name.partition("/")
        if separator and candidate_provider != provider_name:
            return None
        if not separator:
            model_name = resolved_model_name
    if provider_name == "anthropic" and not model_name.startswith("claude-"):
        return None
    return model_name


def _self_hosted_identity(self_hosted_model: str | None) -> tuple[str, str] | None:
    """A trial stored under a gateway alias is named by its endpoint model, when the
    caller found one; the alias itself is never an identity."""
    if self_hosted_model is None or not is_self_hosted_model(self_hosted_model):
        return None
    provider, _, name = self_hosted_model.partition("/")
    return provider, name


def _native_identity(
    harness: str,
    requested: str,
    observed_provider: str | None,
    observed_name: str | None,
    resolved_model_name: str | None,
) -> tuple[str, str] | None:
    """A run on the harness's own provider (no gateway): that provider row's model."""
    provider = provider_row_for_harness(harness)
    if provider is None:
        return None
    # Harbor 0.25 records a name LiteLLM cannot place whole, beside its adapter's
    # default provider. Review finding shown invalid: the split form's provider is
    # Harbor's split of this same requested name, so neither form says who served
    # the run, and a routed run never reaches this function.
    whole = observed_name == requested
    # A run launched under an earlier prefix is the same provider's model.
    prefix = next(
        (
            name
            for name in (provider.harbor_model_prefix, *provider.earlier_prefixes)
            if requested.startswith(f"{name}/") and (whole or observed_provider == name)
        ),
        None,
    )
    if prefix is None:
        return None
    model_name = requested.removeprefix(f"{prefix}/")
    if not provider.admits_model(model_name) or not (
        whole or observed_name == model_name
    ):
        return None
    resolved = _provider_model_name(prefix, resolved_model_name, model_name)
    if resolved is None:
        return None
    return provider.harbor_model_prefix, resolved


def _model_identity(
    harness: str,
    config: Mapping[str, Any],
    model_info: Mapping[str, Any],
    resolved_model_name: str | None,
    self_hosted_model: str | None = None,
    routed: bool = False,
) -> tuple[str, str] | None:
    """Return the requested route identity after validating observed evidence."""
    observed_name = _text(model_info.get("name"))
    observed_provider = _text(model_info.get("provider"))
    agent = config.get("agent")
    requested = _text(agent.get("model_name")) if isinstance(agent, Mapping) else None
    if requested is None:
        if observed_name is None or observed_provider is None:
            return None
        model_name = _provider_model_name(
            observed_provider, resolved_model_name, observed_name
        )
        if model_name is None:
            return None
        if is_self_hosted_alias(model_name):
            return _self_hosted_identity(self_hosted_model)
        if (
            resolved_model_name is None
            and observed_provider == "anthropic"
            and not model_name.startswith("claude-")
        ):
            return None
        return observed_provider, model_name
    if resolved_model_name is not None and resolved_model_name == observed_name:
        provider_name, separator, model_name = resolved_model_name.partition("/")
        if separator and observed_provider == provider_name:
            stable_name = _provider_model_name(
                provider_name, resolved_model_name, model_name
            )
            return (provider_name, stable_name) if stable_name is not None else None

    native = (harness, requested, observed_provider, observed_name, resolved_model_name)
    # A historical vendor prefix can also name today's gateway protocol.
    if (
        not routed
        and (provider := provider_row_for_harness(harness)) is not None
        and requested.partition("/")[0] in provider.earlier_prefixes
    ):
        return _native_identity(*native)
    try:
        channel = _recorded_channel(harness, agent)
    except ValueError:
        return _native_identity(*native)
    gateway_model = requested
    prefix = channel.harbor_model_prefix
    if prefix is not None:
        expected_prefix = f"{prefix}/"
        if not requested.startswith(expected_prefix):
            # A run off the gateway names its own provider (grok-build's `xai/`).
            return None if routed else _native_identity(*native)
        gateway_model = requested.removeprefix(expected_prefix)
    provider_name, separator, requested_model = gateway_model.partition("/")
    if (
        resolved_model_name is None
        and separator
        and provider_name == "anthropic"
        and not requested_model.startswith("claude-")
    ):
        return None
    if observed_name != channel.reported_model(gateway_model) or model_info.get(
        "provider"
    ) not in channel.reported_providers(gateway_model):
        return None

    if is_self_hosted_alias(gateway_model):
        return _self_hosted_identity(self_hosted_model)
    if is_platform_gateway_model(gateway_model):
        gateway_provider = gateway_provider_for_model(gateway_model)
        model_name = _provider_model_name(
            gateway_provider.id,
            resolved_model_name,
            gateway_model.partition("/")[2],
        )
        return (gateway_provider.id, model_name) if model_name is not None else None
    provider_name, separator, model_name = gateway_model.partition("/")
    if separator:
        resolved = _provider_model_name(provider_name, resolved_model_name, model_name)
        return (provider_name, resolved) if resolved is not None else None
    provider_name = observed_provider or channel.harbor_provider
    resolved = _provider_model_name(provider_name, resolved_model_name, gateway_model)
    return (provider_name, resolved) if resolved is not None else None


def _skill_overlay(skills: object) -> str | None:
    """The one overlay digest a trial's injected skills came from, "" for none; None
    for anything a platform launch does not inject (a source string, a bare path)."""
    if skills is None or skills == []:
        return ""
    if not isinstance(skills, list):
        return None
    digests = set()
    for entry in skills:
        parts = materialised_skill_parts(entry) if isinstance(entry, str) else None
        if parts is None:
            return None
        digests.add(parts[0])
    return digests.pop() if len(digests) == 1 else None


def _recorded_judge_env(config: Mapping[str, Any]) -> dict[str, str]:
    """The judge selectors a trial's grader env carries; empty ones (unset) and the
    model the runner filled for an API judge are left out, as no job named them."""
    verifier = config.get("verifier")
    env = verifier.get("env") if isinstance(verifier, Mapping) else None
    if not isinstance(env, Mapping):
        return {}
    recorded = {
        name: value
        for name, value in env.items()
        if name in JUDGE_ENV_NAMES and isinstance(value, str) and value
    }
    fill = api_judge_model_fill(recorded.get("REWARDKIT_JUDGE"), None)
    if fill is not None and recorded.get("REWARDKIT_MODEL") == fill:
        del recorded["REWARDKIT_MODEL"]
    return recorded


def _grader_judge_env(
    config: Mapping[str, Any], judge_env: Mapping[str, str]
) -> dict[str, str]:
    """Grader env judge selectors that agree with the judge identity, are unset in both,
    or are the model the runner fills for an API judge whose job named none."""
    verifier = config.get("verifier")
    env = verifier.get("env") if isinstance(verifier, Mapping) else None
    if not isinstance(env, Mapping):
        return {}
    fill = api_judge_model_fill(
        judge_env.get("REWARDKIT_JUDGE"), judge_env.get("REWARDKIT_MODEL")
    )
    # An empty selector beside a job row naming a value means the grader lacked it.
    return {
        name: value
        for name, value in env.items()
        if name in JUDGE_ENV_NAMES
        and (
            judge_env.get(name, "") == value
            or (name == "REWARDKIT_MODEL" and fill is not None and value == fill)
        )
    }


def configuration_columns(
    evaluated: tuple[dict[str, object], str] | UnrecordedReason,
) -> dict[str, object]:
    """The three `trials` columns one evaluation writes: the record and its digest, or
    the label of the check that stopped it."""
    if isinstance(evaluated, UnrecordedReason):
        return {
            "evaluation_config": None,
            "evaluation_config_digest": None,
            "evaluation_config_unrecorded": evaluated.value,
        }
    return {
        "evaluation_config": evaluated[0],
        "evaluation_config_digest": evaluated[1],
        "evaluation_config_unrecorded": None,
    }


def _record_only[**P](
    evaluate: Callable[P, tuple[dict[str, object], str] | UnrecordedReason],
) -> Callable[P, tuple[dict[str, object], str] | None]:
    """*evaluate* for a caller that needs only the record, keeping *evaluate*'s
    signature; it returns None where *evaluate* names a reason."""

    def record(
        *args: P.args, **kwargs: P.kwargs
    ) -> tuple[dict[str, object], str] | None:
        """The record *evaluate* returns, else None."""
        evaluated = evaluate(*args, **kwargs)
        return None if isinstance(evaluated, UnrecordedReason) else evaluated

    return record


def _safe_team_text(value: object, *, max_len: int = 256) -> str | None:
    """Return stripped, bounded non-empty text free of redaction markers."""
    cleaned = value.strip() if isinstance(value, str) else ""
    if not cleaned or len(cleaned) > max_len or _REDACTED_VALUE.search(cleaned):
        return None
    return cleaned


def _safe_team_values(raw: object) -> dict[str, object] | None:
    """One seat's named settings in name order, empty when it has none; None when a
    name or value is not public-safe."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        return None
    values: dict[str, object] = {}
    for k, v in sorted(raw.items()):
        if not isinstance(k, str) or not k.strip() or len(k) > 128:
            return None
        val: object | None = (
            _safe_team_text(v)
            if isinstance(v, str)
            else v
            if isinstance(v, bool | int | float)
            else None
        )
        if val is None:
            return None
        values[k] = val
    return values


def _normalize_team_seats(raw: object) -> dict[str, dict[str, object]] | None:
    """Normalize a trusted team seat map into deterministic public-safe records."""
    if not isinstance(raw, Mapping) or not raw:
        return None
    seats: dict[str, dict[str, object]] = {}
    for raw_name in sorted(raw):
        seat_name = _safe_team_text(raw_name, max_len=128)
        entry = raw[raw_name]
        if seat_name is None or seat_name in seats or not isinstance(entry, Mapping):
            return None
        cli = _safe_team_text(entry.get("cli"), max_len=128)
        if cli is None:
            return None
        scripted = entry.get("is_scripted") is True or cli == "script"
        raw_m, raw_v = entry.get("model"), entry.get("harness_version")
        raw_r = next(
            (
                entry[k]
                for k in ("reasoning", "effort", "reasoning_effort")
                if entry.get(k) is not None
            ),
            None,
        )
        model = _safe_team_text(raw_m) if raw_m is not None else None
        reasoning = _safe_team_text(raw_r, max_len=128) if raw_r is not None else None
        ver = _safe_team_text(raw_v, max_len=64) if raw_v is not None else None
        if (
            (raw_m is not None and model is None)
            or (raw_r is not None and reasoning is None)
            or (raw_v is not None and ver is None)
        ):
            return None
        raw_q = entry.get("model_quantization")
        quantization = _safe_team_text(raw_q) if raw_q is not None else None
        settings = {
            name: _safe_team_values(entry.get(name))
            for name in ("options", "model_parameters", "model_load_settings")
        }
        if (raw_q is not None and quantization is None) or None in settings.values():
            return None
        seats[seat_name] = {
            "cli": cli,
            **({"model": model} if model is not None else {}),
            **({"reasoning": reasoning} if reasoning is not None else {}),
            **({"harness_version": ver} if ver is not None else {}),
            **({"is_scripted": True} if scripted else {}),
            **({"model_quantization": quantization} if quantization else {}),
            # Absent when empty, so a seat without one keeps its digest.
            **{name: values for name, values in settings.items() if values},
        }
    return seats


def team_lineup(
    seats: object,
) -> tuple[dict[str, dict[str, object]], str] | None:
    """Normalize a lineup and name it independently of ranking eligibility."""
    doc = _normalize_team_seats(seats)
    return (doc, team_digest(doc)) if doc is not None else None


def evaluate_configuration(
    trial_payload: Mapping[str, Any],
    *,
    judge_env: Mapping[str, str] | None = None,
    credential_source: CredentialSource = CredentialSource.UNKNOWN,
    resolved_model_name: str | None = None,
    model_quantization: str | None = None,
    judge_model_quantization: str | None = None,
    model_parameters: Mapping[str, float | int | str | list[str]] | None = None,
    compaction_settings: Mapping[str, Any] | None = None,
    self_hosted_model: str | None = None,
    judge_credential_source: CredentialSource | None = None,
    judge_credential_provider: CredentialProvider | None = None,
    agent_credential_provider: CredentialProvider | None = None,
    uses_gateway_route: bool = False,
    judge_credential_exposed: bool = False,
    judge_model_exposed: bool = False,
    agent_uses_gateway_route: bool | None = None,
    agent_proxy: bool = False,
    judge_proxy: bool = False,
    judge_isolation_unproven: bool = False,
    team_seats: Mapping[str, Mapping[str, Any]] | None = None,
    team_operator: TeamClasses | None = None,
    team_scoring: TeamScoring | None = None,
) -> tuple[dict[str, object], str] | UnrecordedReason:
    """Return comparable configuration identity, else the check that stopped it. A
    routed run passes what its job froze; a regrade names its agent job's route."""
    if not isinstance(trial_payload, Mapping):
        return UnrecordedReason.RECORD_UNREADABLE
    is_team = team_seats is not None or is_team_trial_payload(trial_payload)
    launch = team_scoring if is_team else None
    exposed = judge_credential_exposed or judge_model_exposed
    if launch is None:
        if credential_source is CredentialSource.UNKNOWN:
            return UnrecordedReason.CREDENTIAL_SOURCE_UNKNOWN
        if exposed:
            return UnrecordedReason.JUDGE_EXPOSED_TO_AGENT
    package = launch is not None and launch.package_source is not None
    if launch is not None and launch.package_source is not None:
        credential_source = launch.package_source
        judge_env = launch.selectors | dict(judge_env or {})
    agent_info = trial_payload.get("agent_info")
    if not isinstance(agent_info, Mapping):
        return UnrecordedReason.NO_MODEL_INFO
    harness = _text(agent_info.get("name"))
    harness_version = _text(agent_info.get("version"))
    # Review finding shown invalid: re-ingesting a trial stored with captured text moves
    # it to its bare version's round on purpose, the identity every new ingest uses;
    # replay refuses the old round, so nothing launches into a split one.
    if harness_version is not None:
        harness_version = bare_version(harness_version)
    hosted = harness == TEAM_HARNESS
    model_info = agent_info.get("model_info")
    if not is_team and not isinstance(model_info, Mapping):
        return UnrecordedReason.NO_MODEL_INFO
    if harness is None or harness_version is None or harness_version == UNKNOWN_VERSION:
        return UnrecordedReason.CLI_VERSION_MISSING

    config = trial_payload.get("config")
    config = config if isinstance(config, Mapping) else {}
    recorded_judge = _recorded_judge_env(config)
    if not any(name in JUDGE_ENV_NAMES for name in judge_env or {}):
        # Runs before the job kept its judge rows name the judge in the grader's env.
        judge_env = {**(judge_env or {}), **recorded_judge}
    agent_routed = (
        False
        if hosted or package
        else agent_proxy
        or (
            uses_gateway_route
            if agent_uses_gateway_route is None
            else agent_uses_gateway_route
        )
    )
    identity: tuple[str, str] | None
    team_seat_doc: dict[str, dict[str, object]] | None = None
    if is_team:
        if not isinstance(team_seats, Mapping) or not team_seats:
            return UnrecordedReason.NO_MODEL_INFO
        lineup = team_lineup(team_seats)
        if lineup is None:
            return UnrecordedReason.MODEL_IDENTITY_UNPROVEN
        team_seat_doc, lineup_digest = lineup
        identity = (TEAM_HARNESS, lineup_digest)
    else:
        assert isinstance(model_info, Mapping)
        identity = _model_identity(
            harness,
            config,
            model_info,
            resolved_model_name,
            self_hosted_model,
            routed=agent_routed,
        )
    if identity is None:
        return UnrecordedReason.MODEL_IDENTITY_UNPROVEN
    model_provider, model_name = identity
    if agent_proxy or judge_proxy:
        roles = "+".join(
            role
            for role, used in (("agent", agent_proxy), ("judge", judge_proxy))
            if used
        )
        # The model keeps its own name; the provider keeps each role's pool apart.
        model_provider = f"{API_PROXY_PROVIDER}-{roles}-{model_provider}"
    # A job that froze an operator ran on that operator's classes alone.
    team_classes = team_operator or (
        _PLAIN_TEAM_CLASSES if _is_plain_team(config) else _LOCAL_TEAM_CLASSES
    )
    if package:
        classes = _package_classes(config)
        if classes is None:
            return UnrecordedReason.AGENT_OPTION_NOT_ACCEPTED
        team_classes = classes
    safe_options = _safe_options(
        harness,
        config,
        credential_source,
        uses_gateway_route,
        harness_version,
        agent_credential_provider,
        # `compact_at` is on a route's parameters only when it applied compaction.
        None if hosted else _compaction_context_length(model_parameters),
        None if hosted else compaction_settings,
        agent_routed=agent_routed,
        judge_env=_grader_judge_env(config, judge_env or {}),
        judge_proxy=judge_proxy,
        team=team_classes if hosted or package else None,
        package=package,
    )
    if safe_options is None:
        return UnrecordedReason.AGENT_OPTION_NOT_ACCEPTED
    options, environment_identity, compacted = safe_options
    agent = config.get("agent")
    overlay = _skill_overlay(agent.get("skills") if isinstance(agent, Mapping) else [])
    if overlay is None:
        return UnrecordedReason.AGENT_OPTION_NOT_ACCEPTED
    if overlay:
        options = {**options, SKILL_OVERLAY_OPTION: overlay}
    if is_team and team_seat_doc is not None:
        options = {**options, "lineup_digest": model_name, "seats": team_seat_doc}
        if not hosted:
            options["outer_harness"] = harness
        model_quantization = None
        model_parameters = None
    provider = provider_row_for_harness(harness)
    effort_key = (
        provider.effort_agent_kwarg if provider is not None else None
    ) or "reasoning_effort"
    # A self-hosted route's frozen reasoning is the run's effort, stated once there;
    # it leaves the frozen values first, so they stay numbers whichever effort wins.
    frozen = dict(model_parameters or {})
    if not compacted:
        # The route states it for the job; the record states it per agent.
        frozen.pop("compact_at", None)
    frozen_reasoning = _text(frozen.pop(REASONING, None))
    # The load settings that define a round move out too, into a key of their own.
    load_settings = {
        setting.name: frozen.pop(setting.name)
        for setting in LOAD_SETTINGS
        if setting.configuration and setting.name in frozen
    }
    effort = (
        PROVIDER_DEFAULT
        if is_team
        else _text(options.get(effort_key)) or frozen_reasoning or PROVIDER_DEFAULT
    )
    requested_env = {
        name: value
        for name, value in (judge_env or {}).items()
        if name in JUDGE_ENV_NAMES
    }
    env = safe_job_env_selectors(requested_env)
    if requested_env.keys() - env.keys():
        return UnrecordedReason.JUDGE_SETTING_NOT_ALLOWED
    judge_backend = env.get("REWARDKIT_JUDGE", TASK_DEFAULT)
    judge_model = env.get("REWARDKIT_MODEL", TASK_DEFAULT)
    if is_self_hosted_judge_route(judge_backend):
        return UnrecordedReason.JUDGE_SELF_HOSTED
    judge_provider = judge_provider_for_selector(judge_backend)
    if (
        judge_provider is not None
        and judge_provider.judge_via_platform_gateway
        and not uses_gateway_route
    ):
        return UnrecordedReason.JUDGE_SETTING_NOT_ALLOWED
    if judge_model_unnamed(env):
        return UnrecordedReason.JUDGE_MODEL_UNNAMED
    if (
        judge_provider is not None
        and judge_provider.id == "claude-code"
        and (judge_model == TASK_DEFAULT or not judge_model.startswith("claude-"))
    ):
        return UnrecordedReason.JUDGE_SETTING_NOT_ALLOWED
    direct_judge = (
        judge_provider is not None
        and bool(judge_provider.credential_kinds)
        and not judge_provider.judge_via_platform_gateway
    )
    if (
        direct_judge
        and not judge_isolation_unproven
        and judge_provider is not None
        and judge_credential_source in (None, CredentialSource.UNKNOWN)
        and judge_provider.credential_kinds == (CredentialKind.OAUTH_SUBSCRIPTION,)
    ):
        # Its one sign-in kind is what it ran on, though the job's binding is gone.
        judge_credential_source = CredentialSource.BYO_OAUTH
        judge_credential_provider = judge_provider.credential_provider
    judge_unknown = (
        (judge_provider is None and judge_credential_source is CredentialSource.UNKNOWN)
        or (
            judge_backend == TASK_DEFAULT
            and judge_credential_source not in (None, CredentialSource.UNKNOWN)
            and judge_credential_provider is None
        )
        or (
            direct_judge and judge_credential_source in (None, CredentialSource.UNKNOWN)
        )
    )
    if judge_unknown:
        if launch is None:
            return UnrecordedReason.JUDGE_CREDENTIAL_SOURCE_UNKNOWN
        judge_credential_source = CredentialSource.UNKNOWN
    model_quantization = _text(model_quantization)
    judge_model_quantization = _text(judge_model_quantization)
    judge: dict[str, object] = {**judge_identity(env)}
    if team_seat_doc is not None:
        judge["team_public"] = (
            launch is not None
            and not package
            and not exposed
            and not judge_isolation_unproven
            and not judge_unknown
            and launch.covers(team_seat_doc)
        )
    if (
        judge_credential_source is not None
        and judge_credential_source is not CredentialSource.UNKNOWN
        and (direct_judge or judge_provider is None)
    ):
        judge["credential_source"] = judge_credential_source.value
    if judge_backend == TASK_DEFAULT and judge_credential_source not in (
        None,
        CredentialSource.UNKNOWN,
    ):
        if judge_credential_provider is None:  # guarded above
            return UnrecordedReason.JUDGE_CREDENTIAL_SOURCE_UNKNOWN
        judge["credential_provider"] = judge_credential_provider.value
    if judge_model_quantization is not None:
        judge["model_quantization"] = judge_model_quantization
    document: dict[str, object] = {
        "model_provider": model_provider,
        "model_name": model_name,
        "harness": harness,
        "harness_version": harness_version,
        "credential_source": credential_source.value,
        "reasoning_effort": effort,
        "agent_options": options,
        "environment": environment_identity,
        "judge": judge,
    }
    if model_quantization is not None:
        document["model_quantization"] = model_quantization
    if frozen:
        # Absent when none was frozen, so a hosted run's digest does not move.
        document["model_parameters"] = dict(sorted(frozen.items()))
    if load_settings:
        # Absent when neither was set, so a run without them keeps its digest.
        document["model_load_settings"] = load_settings
    digest = round_identity_digest(document)
    if digest is None:
        return UnrecordedReason.RECORD_UNREADABLE
    return document, digest


#: `evaluate_configuration`'s record, else None, keeping its typed keywords.
evaluation_config = _record_only(evaluate_configuration)


def _without(value: object, path: tuple[str, ...]) -> object:
    """`value` without the key at `path`, as Postgres `#-` leaves it: a missing key or
    a parent that is no object changes nothing."""
    if not isinstance(value, Mapping) or path[0] not in value:
        return value
    if len(path) == 1:
        return {key: item for key, item in value.items() if key != path[0]}
    return {**value, path[0]: _without(value[path[0]], path[1:])}


def round_identity_document(document: Mapping[str, object]) -> object:
    """The document without `ROUND_EXCLUDED_PATHS`: what every trial of one round
    shares, and what `round_identity_sql` in `dataset_leaderboard.py` groups rows on."""
    identity: object = document
    for path in ROUND_EXCLUDED_PATHS:
        identity = _without(identity, path)
    for key in ROUND_OPTIONAL_KEYS:
        if isinstance(identity, Mapping) and identity.get(key) == {}:
            identity = _without(identity, (key,))
    return identity


def round_model_parameters(document: Mapping[str, object]) -> dict[str, Any] | None:
    """The frozen model values a round shows: its document's without the excluded
    window and compaction point; None when none is left."""
    identity = round_identity_document(document)
    values = identity.get("model_parameters") if isinstance(identity, Mapping) else None
    return dict(values) if isinstance(values, Mapping) and values else None


def round_identity_digest(document: Mapping[str, object]) -> str | None:
    """The `sha256:` digest a round is keyed on: the document without what is recorded
    on it but is not the setup (`ROUND_EXCLUDED_PATHS`)."""
    identity = round_identity_document(document)
    try:
        encoded = json.dumps(
            identity,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
    except (TypeError, ValueError):
        return None
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def reasoning_effort_kwarg(harness: str) -> str:
    """The registry's effort key, or Harbor's default key for other harnesses."""
    provider = provider_row_for_harness(harness)
    return (
        provider.effort_agent_kwarg if provider is not None else None
    ) or "reasoning_effort"


def public_reasoning_effort(*, harness: object, kwargs: object) -> str | None:
    """Return one public-safe effort without claiming comparable identity."""
    harness = _text(harness)
    if harness is None:
        return None
    if kwargs is None:
        return PROVIDER_DEFAULT
    if not isinstance(kwargs, Mapping):
        return None
    effort_key = reasoning_effort_kwarg(harness)
    effort = kwargs.get(effort_key)
    if effort is None:
        return PROVIDER_DEFAULT
    return explicit_reasoning_effort(harness=harness, value=effort)


def explicit_reasoning_effort(*, harness: object, value: object) -> str | None:
    """Validate recorded effort with the same registry vocabulary as launch metadata."""
    harness = _text(harness)
    if harness is None or not isinstance(value, str):
        return None
    return value if value in accepted_reasoning_efforts(harness) else None


def accepted_reasoning_efforts(harness: str) -> set[str]:
    """The public levels plus the choices declared by this harness."""
    effort_key = reasoning_effort_kwarg(harness)
    accepted_efforts = set(PUBLIC_REASONING_EFFORTS)
    try:
        launch_option = next(
            (
                option
                for option in user_facing_launch_options(harness)
                if option.name == effort_key
            ),
            None,
        )
    except (ImportError, ValueError):
        launch_option = None
    if launch_option is not None:
        accepted_efforts.update(launch_option.choices)
    return accepted_efforts


def has_own_effort(harness: object) -> bool:
    """Whether a harness runs at one effort of its own: a team's agents each have
    theirs, and a control run calls no model."""
    return harness != TEAM_HARNESS and not (
        isinstance(harness, str) and harness_is_credentialless(harness)
    )


def retained_reasoning_effort(trial_payload: Mapping[str, Any]) -> str | None:
    """Extract one public-safe effort from a retained Harbor trial payload."""
    agent_info = trial_payload.get("agent_info")
    if not isinstance(agent_info, Mapping) or not has_own_effort(
        agent_info.get("name")
    ):
        return None
    config = trial_payload.get("config")
    agent = config.get("agent") if isinstance(config, Mapping) else None
    kwargs = agent.get("kwargs") if isinstance(agent, Mapping) else None
    return public_reasoning_effort(harness=agent_info.get("name"), kwargs=kwargs)


def launch_options(run: Mapping[str, Any]) -> dict[str, Any]:
    """The agent options a launch body names."""
    return dict(run.get("agent_options") or {})


def same_options(
    harness: str, options: Mapping[str, Any], overlay: str, recorded: Mapping[str, Any]
) -> bool:
    """Whether a launch's `options` and `overlay` are the setup `recorded` names; a
    trial's continuation is its task's own setting, so it is not compared."""
    # Review 1444: compaction is not compared; production (2026-11-03) has no model
    # and CLI version scored both with and without `compact_at`, and a false match
    # only waits for the running completion to end, never pays twice.
    names = {option.name for option in user_facing_launch_options(harness)}
    return overlay == (recorded.get(SKILL_OVERLAY_OPTION) or "") and {
        key: value for key, value in options.items() if key in names
    } == {key: value for key, value in recorded.items() if key in names}
