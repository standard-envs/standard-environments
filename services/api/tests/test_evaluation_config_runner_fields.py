"""Runner-owned trial config fields keep a run comparable; fixtures are real trial
configs as ingest stored them, secrets already redacted."""

import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest

from ge_api.services.evaluation_config import evaluation_config
from ge_core.harbor.harness_hosts import run_hosts, runner_route_hosts
from ge_core.harbor.host_companions import COMPANIONS
from ge_core.models.credential import CredentialProvider
from ge_core.models.market import CredentialSource

_FIXTURES = Path(__file__).parent / "fixtures" / "evaluation_config"
_CLAUDE_JUDGE = {
    "REWARDKIT_JUDGE": "claude-code",
    "REWARDKIT_MODEL": "claude-haiku-5-5",
}


def _payload(name: str) -> dict:
    """One captured trial's `agent_info` and `config`."""
    return json.loads((_FIXTURES / f"{name}.json").read_text())


def _own_sign_in(payload: dict, provider: CredentialProvider):
    """Evaluate as ingest does for a run on the user's own subscription sign-in."""
    return evaluation_config(
        payload,
        judge_env=_CLAUDE_JUDGE,
        credential_source=CredentialSource.BYO_OAUTH,
        judge_credential_source=CredentialSource.BYO_OAUTH,
        judge_credential_provider=CredentialProvider.ANTHROPIC,
        agent_credential_provider=provider,
    )


@pytest.mark.parametrize(
    ("fixture", "provider"),
    [
        ("claude_code_byo_oauth", CredentialProvider.ANTHROPIC),
        ("antigravity_byo_oauth", CredentialProvider.ANTIGRAVITY),
    ],
)
def test_runner_derived_hosts_and_harbor_stream_keep_a_run_comparable(
    fixture: str, provider: CredentialProvider
) -> None:
    """A real trial's runner hosts and `stream: false` leave its config resolved."""
    assert _own_sign_in(_payload(fixture), provider) is not None


@pytest.mark.parametrize(
    ("fixture", "provider"),
    [
        ("claude_code_byo_oauth", CredentialProvider.ANTHROPIC),
        ("antigravity_byo_oauth", CredentialProvider.ANTIGRAVITY),
    ],
)
def test_a_run_stored_on_harbor_025_and_028_has_one_identity(
    fixture: str, provider: CredentialProvider
) -> None:
    """0.28 writes `schema_version`, `override_error_policy` and `environment.record`
    at their defaults; a 0.25 trial and its 0.28 rewrite compare as one run."""
    from harbor.models.trial.config import TrialConfig

    stored = _payload(fixture)
    rewritten = deepcopy(stored)
    rewritten["config"] = TrialConfig.model_validate(stored["config"]).model_dump(
        mode="json"
    )
    assert {"schema_version", "override_error_policy"} <= rewritten["config"].keys()

    derived = _own_sign_in(stored, provider)
    assert derived is not None
    assert _own_sign_in(rewritten, provider) == derived


@pytest.mark.parametrize(
    ("where", "name", "value"),
    [
        (None, "override_error_policy", {"AgentTimeoutError": {"should_retry": True}}),
        (None, "schema_version", 2),
        ("environment", "record", True),
    ],
)
def test_a_changed_harbor_028_trial_control_leaves_the_run_unresolved(
    where: str | None, name: str, value: object
) -> None:
    """Only 0.28's defaults are ignored: a retry override, another document version or
    a recorded session is a different run."""
    payload = _payload("claude_code_byo_oauth")
    (payload["config"] if where is None else payload["config"][where])[name] = value

    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) is None


@pytest.mark.parametrize(
    ("fixture", "provider"),
    [
        ("claude_code_byo_oauth", CredentialProvider.ANTHROPIC),
        ("antigravity_byo_oauth", CredentialProvider.ANTIGRAVITY),
    ],
)
def test_the_atif_fields_at_their_defaults_keep_one_identity(
    fixture: str, provider: CredentialProvider
) -> None:
    """0.32 writes both ATIF fields on every trial; a 0.28 trial, which has neither,
    and its 0.32 rewrite compare as one run."""
    stored = _payload(fixture)
    rewritten = deepcopy(stored)
    rewritten["config"].update(atif_versions=None, atif_allow_major_conversion=False)

    derived = _own_sign_in(stored, provider)
    assert derived is not None
    assert _own_sign_in(rewritten, provider) == derived


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("atif_versions", ["1"]),
        ("atif_versions", ["2"]),
        ("atif_versions", ["1", "2"]),
        ("atif_allow_major_conversion", True),
    ],
)
def test_a_changed_atif_control_leaves_the_run_unresolved(
    name: str, value: object
) -> None:
    """Only the ATIF defaults are ignored: a requested version or conversion is not."""
    payload = _payload("claude_code_byo_oauth")
    payload["config"][name] = value

    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) is None


def test_runner_hosts_are_not_part_of_the_identity() -> None:
    """The same run with and without the runner-owned fields has one identity."""
    payload = _payload("claude_code_byo_oauth")
    bare = deepcopy(payload)
    bare["config"]["agent"].pop("extra_allowed_hosts")
    bare["config"]["environment"].pop("extra_allowed_hosts")
    bare["config"]["environment"].pop("stream")

    derived = _own_sign_in(payload, CredentialProvider.ANTHROPIC)
    assert derived is not None
    assert derived == _own_sign_in(bare, CredentialProvider.ANTHROPIC)


def test_an_agy_run_before_and_after_its_userinfo_host_has_one_identity() -> None:
    """2026-11-25: agy's row gained www.googleapis.com; trials stored without it and
    new ones with it are the same run, so neither drops out of comparisons."""
    before = _payload("antigravity_byo_oauth")
    after = deepcopy(before)
    hosts = after["config"]["agent"]["extra_allowed_hosts"]
    hosts.insert(hosts.index("oauth2.googleapis.com") + 1, "www.googleapis.com")

    derived = _own_sign_in(before, CredentialProvider.ANTIGRAVITY)
    assert derived is not None
    assert derived == _own_sign_in(after, CredentialProvider.ANTIGRAVITY)


@pytest.mark.parametrize("where", ["agent", "environment"])
def test_a_host_the_runner_would_not_add_leaves_the_run_unresolved(where: str) -> None:
    """A host the runner would not derive is a user change; the run is not compared."""
    payload = _payload("claude_code_byo_oauth")
    payload["config"][where]["extra_allowed_hosts"].append("example.com")

    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) is None


def test_a_streaming_environment_leaves_the_run_unresolved() -> None:
    """Only Harbor's default `stream: false` is ignored."""
    payload = _payload("claude_code_byo_oauth")
    payload["config"]["environment"]["stream"] = True

    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) is None


@pytest.mark.parametrize("mounting", [False, "true", None])
def test_a_changed_live_mount_setting_leaves_the_run_unresolved(mounting) -> None:
    """Only the runner's own `auto_mounting: true` is ignored; an older run has none."""
    from ge_api.services.evaluation_config import _safe_environment

    kwargs = {"stream": False, "requested_docker_stream": False}
    guarded = "ge_core.harbor.guarded_environment:GuardedDockerEnvironment"
    environment = {"type": "docker", "import_path": guarded, "kwargs": kwargs}
    expected = {"type": "docker", "source_build": False}

    assert _safe_environment(environment) == expected
    kwargs["auto_mounting"] = True
    assert _safe_environment(environment) == expected
    kwargs["auto_mounting"] = mounting
    assert _safe_environment(environment) is None


def test_a_routed_agy_run_before_and_after_its_userinfo_host_resolves_alike() -> None:
    """A gateway-routed agy list stored before www.googleapis.com joined resolves to
    the same hosts as one stored after, with the gateway host kept in both."""
    model = "antigravity/gemini-4-argon"
    today = run_hosts("antigravity-cli", model, ("https://gateway.example",))
    assert today is not None
    assert {"www.googleapis.com", "gateway.example"} <= set(today.inference)
    after = list(today.inference)
    before = [host for host in after if host != "www.googleapis.com"]

    assert runner_route_hosts("antigravity-cli", model, before, routed=True) == today
    assert runner_route_hosts("antigravity-cli", model, after, routed=True) == today


def test_a_route_endpoint_host_is_admitted_only_on_a_routed_run() -> None:
    """An endpoint host is expected only when the run went through a gateway."""
    signin = ["claude.ai", "platform.claude.com", "console.anthropic.com"]
    hosts = [*signin, "gateway.example"]
    model = "anthropic/claude-sonnet-5-5"

    assert runner_route_hosts("claude-code", model, hosts, routed=True) is not None
    assert runner_route_hosts("claude-code", model, hosts, routed=False) is None
    assert runner_route_hosts("claude-code", model, signin, routed=False) is None


@pytest.mark.parametrize(
    ("fixture", "provider"),
    [
        ("claude_code_byo_oauth", CredentialProvider.ANTHROPIC),
        ("antigravity_byo_oauth", CredentialProvider.ANTIGRAVITY),
    ],
)
@pytest.mark.parametrize(
    "environment_kwargs",
    [
        {"source_build_images": {}},
        {},
        {"images": {"image:test": "docker.io/library/alpine@sha256:" + "a" * 64}},
    ],
    ids=["source-build", "prebuilt-image", "pinned-image"],
)
def test_a_config_the_runner_and_harbor_write_today_stays_comparable(
    tmp_path: Path,
    fixture: str,
    provider: CredentialProvider,
    environment_kwargs: dict[str, object],
) -> None:
    """Render through `local_runner` and expand with Harbor's own `TrialConfig`, so a
    field either adds later fails here instead of silently emptying leaderboards."""
    from harbor.models.job.config import JobConfig
    from harbor.models.trial.config import TaskConfig, TrialConfig

    from ge_cli_core.harbor.supervisor import _inject_channels
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.ports.runner import JobSpec

    captured = _payload(fixture)
    agent = captured["config"]["agent"]
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "agents": [
                {key: agent[key] for key in ("name", "model_name", "kwargs", "env")}
            ]
        },
        environment_kwargs=environment_kwargs,
    )
    rendered = runner._render_config(spec)
    # Both kinds of task now carry the runner's hosts, and both must stay comparable.
    assert rendered["environment"]["extra_allowed_hosts"]
    # The env the runner's role channels add at launch (each CLI's update switch).
    _inject_channels(rendered, *runner._credential_channels(spec, tmp_path / "job"))
    job = JobConfig.model_validate(rendered)
    trial = TrialConfig(
        task=TaskConfig(path=tmp_path / "task"),
        agent=job.agents[0],
        environment=job.environment,
        verifier=job.verifier,
    )
    config = trial.model_dump(mode="json")
    # Ingest stores env as it scrubbed it; that path is not what this test guards.
    config["agent"]["env"] = {**config["agent"]["env"], **agent["env"]}
    payload = {"agent_info": captured["agent_info"], "config": config}

    assert _own_sign_in(payload, provider) is not None


@pytest.mark.parametrize("runtime", ["guarded", "pinned", "source"])
@pytest.mark.parametrize(
    "stream_controls",
    [
        {"stream": True, "requested_docker_stream": False},
        {"stream": False, "requested_docker_stream": True},
        {"stream": 0, "requested_docker_stream": False},
        {"stream": False, "requested_docker_stream": 0},
        {"stream": False},
        {"requested_docker_stream": False},
        {"stream": False, "requested_docker_stream": False, "unexpected": False},
        {"enable_ssh": True, "requested_docker_stream": False},
        {"enable_ssh": 0, "requested_docker_stream": False},
        {"enable_ssh": False},
        {"stream": False, "enable_ssh": False, "requested_docker_stream": False},
    ],
)
def test_runner_stream_translation_rejects_changed_or_partial_controls(
    tmp_path: Path, runtime: str, stream_controls: dict[str, object]
) -> None:
    """Only the runner's exact non-SSH translation, under Harbor 0.25's `stream` or
    0.28's `enable_ssh`, leaves identity resolved."""
    from ge_api.services.evaluation_config import _safe_environment
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.ports.runner import JobSpec

    images = {"image:test": "docker.io/library/alpine@sha256:" + "a" * 64}
    options = {
        "guarded": {},
        "pinned": {"images": images},
        "source": {"source_build_images": {}},
    }
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    environment = runner._render_config(
        JobSpec(
            job_id=uuid4(), harbor_job_config={}, environment_kwargs=options[runtime]
        )
    )["environment"]
    expected = {"type": "docker", "source_build": runtime == "source"}
    assert _safe_environment(environment) == expected
    stored_by_025 = deepcopy(environment)
    stored_by_025["kwargs"]["stream"] = stored_by_025["kwargs"].pop("enable_ssh")
    assert _safe_environment(stored_by_025) == expected
    legacy = deepcopy(environment)
    for name in ("enable_ssh", "requested_docker_stream"):
        legacy["kwargs"].pop(name)
    assert _safe_environment(legacy) == expected
    changed_stream = {**environment, "stream": True}
    assert _safe_environment(changed_stream) is None
    assert _safe_environment({**environment, "type": "gke"}) is None
    environment["kwargs"] = {**legacy["kwargs"], **stream_controls}

    assert _safe_environment(environment) is None


@pytest.mark.parametrize("import_path", [None, "unsafe.module:Environment", [], {}])
def test_stream_translation_is_admitted_only_for_known_runner_imports(
    import_path: object,
) -> None:
    """Ordinary and unknown environments cannot disguise custom kwargs as defaults."""
    from ge_api.services.evaluation_config import _safe_environment

    assert (
        _safe_environment(
            {
                "type": "docker",
                "import_path": import_path,
                "kwargs": {"stream": False, "requested_docker_stream": False},
            }
        )
        is None
    )


def test_a_routed_run_admits_only_its_one_endpoint_host() -> None:
    """A routed run adds one gateway host; a second unknown host is not the runner's."""
    signin = ["claude.ai", "platform.claude.com", "console.anthropic.com"]
    hosts = [*signin, "gateway.example", "evil.example.org"]

    assert (
        runner_route_hosts(
            "claude-code", "anthropic/claude-sonnet-5-5", hosts, routed=True
        )
        is None
    )


def test_a_routed_custom_harness_on_a_gateway_alias_is_reproduced() -> None:
    """local_runner derives these from the route alone when the model has no vendor."""
    model = "sh-a08ef901-unsloth-nemotron-ud-q4-k-xl"

    derived = runner_route_hosts(
        "enterpriseops-react", model, ["gateway.example"], routed=True
    )

    assert derived is not None and derived.inference == ("gateway.example",)


def test_a_multi_agent_jobs_shared_setup_hosts_keep_each_run_comparable() -> None:
    """`local_runner` gives one environment every agent's setup hosts, so a claude-code
    trial in a job with devin carries devin's installer host too."""
    from ge_core.harbor.harness_hosts import harness_hosts

    payload = _payload("claude_code_byo_oauth")
    setup = payload["config"]["environment"]["extra_allowed_hosts"]
    devin = harness_hosts("devin")
    assert devin is not None
    extra = [host for host in devin.setup if host not in setup]
    assert extra, "devin must need a setup host claude-code does not"
    setup.extend(extra)

    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) is not None


@pytest.mark.parametrize("setup", ["recorded", "before-2026-10-12"])
def test_a_routed_self_hosted_trial_resolves_through_evaluation_config(
    setup: str,
) -> None:
    """Trial 9936ea3f's config, routed through the gateway: its gateway host and setup
    hosts are the runner's, so the run resolves under its endpoint model."""
    payload = _payload("claude_code_self_hosted_route")
    if setup == "before-2026-10-12":
        payload["config"]["environment"]["extra_allowed_hosts"] = []

    model = payload["agent_info"]["model_info"]["name"]
    # The arguments the backfill passed for this trial (read-only run, 2026-10-14).
    document = evaluation_config(
        payload,
        judge_env=_CLAUDE_JUDGE,
        credential_source=CredentialSource.OWNER_KEYS,
        resolved_model_name=model,
        model_quantization="UD-Q4_K_XL",
        model_parameters={
            "temperature": 0.65,
            "top_p": 0.95,
            "reasoning": "on",
            "context_length": 1048576,
        },
        self_hosted_model=model,
        judge_credential_source=CredentialSource.BYO_OAUTH,
        judge_credential_provider=CredentialProvider.ANTHROPIC,
        uses_gateway_route=True,
    )

    assert document is not None
    assert document[0]["model_provider"] == "self-hosted"


def test_each_harness_source_is_read_once_per_process(monkeypatch) -> None:
    """Ingest checks every trial's hosts on the event loop; the harness module is
    pinned code, so its source is parsed once, not per trial."""
    from ge_core.harbor import harness_hosts as hosts_module

    hosts_module._offered_harness_hosts.cache_clear()
    reads: list[str] = []
    original = hosts_module._source_hosts

    def counted(source: str) -> list[str]:
        """Count source parses."""
        reads.append(source)
        return original(source)

    monkeypatch.setattr(hosts_module, "_source_hosts", counted)
    payload = _payload("claude_code_byo_oauth")
    for _ in range(3):
        assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) is not None

    assert len(reads) == 1


def test_unoffered_harness_names_do_not_grow_the_host_memo() -> None:
    """Agent names come from untrusted results; only offered harnesses are memoized."""
    from ge_core.harbor import harness_hosts as hosts_module

    hosts_module.harness_hosts("claude-code")
    before = hosts_module._offered_harness_hosts.cache_info().currsize
    for index in range(50):
        assert hosts_module.harness_hosts(f"made-up-{index}") is None

    assert hosts_module._offered_harness_hosts.cache_info().currsize == before


def test_a_setup_host_that_is_not_text_leaves_the_run_unresolved() -> None:
    """A malformed setup list is a refusal to compare, never an ingest error."""
    payload = _payload("claude_code_byo_oauth")
    payload["config"]["environment"]["extra_allowed_hosts"].append({})

    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) is None


def test_a_routed_regrade_of_an_unrouted_run_judges_the_agent_unrouted() -> None:
    """The agent's channel follows the job it ran in, the grader's the regrade job."""
    payload = _payload("claude_code_byo_oauth")
    regrade = {
        "judge_env": _CLAUDE_JUDGE,
        "credential_source": CredentialSource.BYO_OAUTH,
        "judge_credential_source": CredentialSource.BYO_OAUTH,
        "judge_credential_provider": CredentialProvider.ANTHROPIC,
        "agent_credential_provider": CredentialProvider.ANTHROPIC,
        "uses_gateway_route": True,
    }

    assert evaluation_config(payload, **regrade, agent_uses_gateway_route=False)
    assert evaluation_config(payload, **regrade, agent_uses_gateway_route=True) is None


def test_an_antigravity_run_under_its_earlier_model_prefix_is_comparable() -> None:
    """agy runs launched as `google/<model>` before the `antigravity/` prefix existed
    resolve under the current name, given the arguments the backfill passes."""
    payload = _payload("antigravity_google_prefix")

    document = evaluation_config(
        payload,
        judge_env={},
        credential_source=CredentialSource.BYO_OAUTH,
        resolved_model_name="google/gemini-3.8-flash",
    )

    assert document is not None
    assert (document[0]["model_provider"], document[0]["model_name"]) == (
        "antigravity",
        "gemini-3.8-flash",
    )


def _old_agy(payload: dict, **kwargs: object) -> tuple[dict[str, object], str] | None:
    """The backfill's call for a pre-rename agy trial whose credential row is gone."""
    kwargs.setdefault("judge_env", {})
    return evaluation_config(
        payload,
        credential_source=CredentialSource.BYO_OAUTH,
        resolved_model_name=payload["config"]["agent"]["model_name"],
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("vendor", "model"),
    [
        ("google", "gpt-oss-120b-medium"),
        ("anthropic", "claude-sonnet-4-6"),
        ("openai", "gpt-oss-120b-medium"),
    ],
)
def test_every_vendor_prefix_agy_used_is_the_antigravity_provider(
    vendor: str, model: str
) -> None:
    """agy named each model's vendor before `antigravity/`; one subscription ran all."""
    payload = _payload("antigravity_google_prefix")
    payload["config"]["agent"]["model_name"] = f"{vendor}/{model}"
    payload["agent_info"]["model_info"] = {"name": model, "provider": vendor}

    document = _old_agy(payload)

    assert document is not None
    assert document[0]["model_provider"] == "antigravity"


def test_setup_time_limits_leave_a_run_comparable_and_task_time_does_not() -> None:
    """More time to install or build changes nothing the agent does on the task."""
    base = _payload("antigravity_google_prefix")
    base["agent_setup_timeout_multiplier"] = None
    setup = deepcopy(base)
    setup["config"]["agent_setup_timeout_multiplier"] = 4.0
    setup["config"]["environment_build_timeout_multiplier"] = 2.0
    task = deepcopy(base)
    task["config"]["agent_timeout_multiplier"] = 2.0
    base["config"]["agent_setup_timeout_multiplier"] = None

    plain, longer = _old_agy(base), _old_agy(setup)

    assert plain is not None and longer is not None and plain[1] == longer[1]
    assert _old_agy(task) is None


@pytest.mark.parametrize("stored", ["****", "abcd****xyz", "${AGY_AUTH_JSON}", ""])
def test_a_grader_secret_harbor_masked_is_redacted(stored: str) -> None:
    """Harbor's `redact_sensitive_value` shapes hide a secret, and 0.25 stores the
    blank that 0.24 wrote as `****` as it is; a full value does not."""
    payload = _payload("antigravity_google_prefix")
    payload["config"]["verifier"]["env"]["AGY_AUTH_JSON"] = stored
    leaked = deepcopy(payload)
    leaked["config"]["verifier"]["env"]["AGY_AUTH_JSON"] = (
        '{"refresh_token": "1//0abc"}'
    )

    assert _old_agy(payload) is not None
    assert _old_agy(leaked) is None


def test_a_deleted_binding_still_admits_the_harness_oauth_file() -> None:
    """A masked absolute auth path needs the job's provider; agy has only one."""
    payload = _payload("antigravity_google_prefix")
    payload["config"]["agent"]["env"]["AGY_AUTH_JSON_PATH"] = "/run****ain"

    assert _old_agy(payload, agent_credential_provider=None) is not None
    assert (
        _old_agy(payload, agent_credential_provider=CredentialProvider.OPENAI) is None
    )


def test_a_judge_named_only_in_the_grader_env_is_the_judge_identity() -> None:
    """Runs before the job kept judge rows still record the judge that graded them."""
    payload = _payload("antigravity_google_prefix")
    env = payload["config"]["verifier"]["env"]
    env.update(
        REWARDKIT_JUDGE="agy",
        REWARDKIT_MODEL="gemini-3.7-flash",
        AGY_MODEL_EFFORT="low",
    )
    other = deepcopy(payload)
    other["config"]["verifier"]["env"]["REWARDKIT_MODEL"] = "gemini-3.6-flash-low"

    first, second = _old_agy(payload), _old_agy(other)

    assert first is not None and second is not None
    assert first[0]["judge"] == {
        "backend": "agy",
        "model": "gemini-3.7-flash",
        "effort": "low",
        "credential_source": "byo_oauth",
    }
    assert second[0]["judge"]["model"] == "gemini-3.6-flash-low"


def test_an_unexpanded_auth_path_template_still_refuses_another_provider() -> None:
    """The `${AGY_AUTH_JSON_PATH}` template is admitted only for agy's own provider."""
    payload = _payload("antigravity_google_prefix")

    assert _old_agy(payload) is not None
    assert (
        _old_agy(payload, agent_credential_provider=CredentialProvider.OPENAI) is None
    )


@pytest.mark.parametrize("grader_model", ["", "gemini-3.6-flash-low"])
def test_a_grader_env_that_disagrees_with_the_job_judge_is_unresolved(
    grader_model: str,
) -> None:
    """The job's judge rows say what graded only when the grader env did not differ."""
    payload = _payload("antigravity_google_prefix")
    payload["config"]["verifier"]["env"]["REWARDKIT_MODEL"] = grader_model
    judge = {
        "REWARDKIT_JUDGE": "agy",
        "REWARDKIT_MODEL": "gemini-3.7-flash",
        "AGY_MODEL_EFFORT": "low",
    }
    payload["config"]["verifier"]["env"]["REWARDKIT_JUDGE"] = "agy"
    payload["config"]["verifier"]["env"]["AGY_MODEL_EFFORT"] = "low"

    assert _old_agy(payload, judge_env=judge) is None


def test_a_pre_isolation_gcp_judge_with_no_binding_is_not_inferred() -> None:
    """Before 2026-09-22 a GCP agent could reach judge material, so a missing judge
    binding there stays unproven instead of becoming the judge's one sign-in kind."""
    payload = _payload("antigravity_google_prefix")
    payload["config"]["verifier"]["env"].update(
        REWARDKIT_JUDGE="agy",
        REWARDKIT_MODEL="gemini-3.7-flash",
        AGY_MODEL_EFFORT="low",
    )

    assert _old_agy(payload) is not None
    assert _old_agy(payload, judge_isolation_unproven=True) is None


def test_isolation_is_unproven_only_for_a_gcp_agent_run_before_the_boundary() -> None:
    """The shared predicate behind the credential exposure check and the inference."""
    from datetime import UTC, datetime

    from ge_api.services.evaluation_config import predates_gcp_role_isolation

    before, after = datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC)
    agent = {"agents": [{"name": "antigravity-cli"}]}
    regrade = {"source_jobs": ["j"]}

    assert predates_gcp_role_isolation("gcpbatch", before, agent)
    assert not predates_gcp_role_isolation("gcpbatch", after, agent)
    assert not predates_gcp_role_isolation("docker", before, agent)
    assert not predates_gcp_role_isolation("gcpbatch", before, regrade)


@pytest.mark.parametrize("with_companion", [False, True])
@pytest.mark.parametrize("unrelated", [False, True])
@pytest.mark.parametrize(
    ("installer", "companion"),
    [
        (host, companion)
        for host, companions in COMPANIONS.items()
        for companion in companions
    ],
)
def test_a_setup_list_with_or_without_a_companion_host_is_the_same_run(
    with_companion: bool, unrelated: bool, installer: str, companion: str, monkeypatch
) -> None:
    """Companion changes preserve identity; unrelated setup hosts remain unresolved."""
    from importlib import import_module

    payload = _payload("claude_code_byo_oauth")
    setup = payload["config"]["environment"]["extra_allowed_hosts"]
    if not with_companion and companion in setup:
        pytest.skip("the runner lists this companion itself, so no list lacks it")
    # Supply the offered-parent policy for this registry row; the captured
    # payload does not include a harness offering for every installer.
    if installer not in setup:
        module = import_module("ge_api.services.evaluation_config")
        offered = module.offered_setup_hosts() | {installer}
        monkeypatch.setattr(module, "offered_setup_hosts", lambda: offered)
        setup.append(installer)
    expected = _own_sign_in(payload, CredentialProvider.ANTHROPIC)
    assert expected is not None
    # A companion may be a host the runner needs itself (claude-code's nodejs.org).
    if with_companion and companion not in setup:
        index = setup.index(installer) + 1 if installer in setup else len(setup)
        setup.insert(index, companion)
    if unrelated:
        setup.append("unrelated.example")

    actual = _own_sign_in(payload, CredentialProvider.ANTHROPIC)
    assert actual == (None if unrelated else expected)


@pytest.mark.parametrize(
    "companion",
    [
        "codeload.github.com",
        "release-assets.githubusercontent.com",
        "raw.githubusercontent.com",
    ],
)
def test_a_setup_list_without_a_github_companion_is_the_same_run(companion):
    """The runner lists github.com's hosts itself, and each compares out beside it."""
    payload = _payload("claude_code_byo_oauth")
    setup = payload["config"]["environment"]["extra_allowed_hosts"]
    assert {"github.com", companion} <= set(setup)
    expected = _own_sign_in(payload, CredentialProvider.ANTHROPIC)
    assert expected is not None
    setup.remove(companion)
    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) == expected


def test_a_run_recorded_before_iojs_joined_matches_one_recorded_now():
    """A list stored without iojs.org and the runner's current one give one result."""
    from ge_core.harbor.harness_hosts import harness_hosts

    stored = _payload("claude_code_byo_oauth")
    assert {"iojs.org"}.isdisjoint(
        stored["config"]["environment"]["extra_allowed_hosts"]
    )
    now = deepcopy(stored)
    now["config"]["environment"]["extra_allowed_hosts"] = list(
        harness_hosts("claude-code").setup
    )
    assert {"iojs.org"} <= {*now["config"]["environment"]["extra_allowed_hosts"]}

    expected = _own_sign_in(stored, CredentialProvider.ANTHROPIC)
    assert expected is not None
    assert _own_sign_in(now, CredentialProvider.ANTHROPIC) == expected


def test_a_setup_list_in_another_order_is_the_same_run():
    """A list recorded before a companion row reordered the runner's hosts resolves."""
    payload = _payload("claude_code_byo_oauth")
    setup = payload["config"]["environment"]["extra_allowed_hosts"]
    expected = _own_sign_in(payload, CredentialProvider.ANTHROPIC)
    assert expected is not None
    setup.reverse()
    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) == expected


def test_a_companion_the_runner_needs_itself_still_counts(monkeypatch) -> None:
    """claude-code's own nodejs.org resolves beside its parent deb.nodesource.com."""
    from importlib import import_module

    payload = _payload("claude_code_byo_oauth")
    setup = payload["config"]["environment"]["extra_allowed_hosts"]
    assert {"nodejs.org"} <= set(setup) and "deb.nodesource.com" not in setup
    module = import_module("ge_api.services.evaluation_config")
    offered = module.offered_setup_hosts() | {"deb.nodesource.com"}
    monkeypatch.setattr(module, "offered_setup_hosts", lambda: offered)
    setup.append("deb.nodesource.com")
    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) is not None


@pytest.mark.parametrize(
    ("parent", "companion"),
    [
        ("sh.rustup.rs", "static.rust-lang.org"),
        ("download.pytorch.org", "download-r2.pytorch.org"),
    ],
)
def test_standalone_companion_setup_host_leaves_run_unresolved(parent, companion):
    """An independently declared host is not a runner-owned companion."""
    payload = _payload("claude_code_byo_oauth")
    setup = payload["config"]["environment"]["extra_allowed_hosts"]
    assert parent not in setup and companion not in setup
    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) is not None
    setup.append(companion)
    assert _own_sign_in(payload, CredentialProvider.ANTHROPIC) is None


def test_a_baked_cli_run_with_empty_setup_hosts_keeps_its_evaluation_identity() -> None:
    """Withholding setup hosts for a baked CLI leaves evaluation identity unchanged."""
    with_setup = _payload("claude_code_byo_oauth")
    baked = deepcopy(with_setup)
    baked["config"]["environment"]["extra_allowed_hosts"] = []

    expected = _own_sign_in(with_setup, CredentialProvider.ANTHROPIC)
    assert expected is not None
    assert _own_sign_in(baked, CredentialProvider.ANTHROPIC) == expected
