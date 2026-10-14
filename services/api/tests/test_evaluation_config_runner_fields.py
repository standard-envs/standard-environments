"""Runner-owned trial config fields keep a run comparable; fixtures are real trial
configs as ingest stored them, secrets already redacted."""

import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest

from ge_api.services.evaluation_config import evaluation_config
from ge_core.harbor.harness_hosts import runner_route_hosts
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
def test_a_config_the_runner_and_harbor_write_today_stays_comparable(
    tmp_path: Path, fixture: str, provider: CredentialProvider
) -> None:
    """Render through `local_runner` and expand with Harbor's own `TrialConfig`, so a
    field either adds later fails here instead of silently emptying leaderboards."""
    from harbor.models.job.config import JobConfig
    from harbor.models.trial.config import TaskConfig, TrialConfig

    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.ports.runner import JobSpec

    captured = _payload(fixture)
    agent = captured["config"]["agent"]
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    rendered = runner._render_config(
        JobSpec(
            job_id=uuid4(),
            harbor_job_config={
                "agents": [
                    {key: agent[key] for key in ("name", "model_name", "kwargs", "env")}
                ]
            },
            environment_kwargs={"source_build_images": {}},
        )
    )
    job = JobConfig.model_validate(rendered)
    trial = TrialConfig(
        task=TaskConfig(path=tmp_path / "task"),
        agent=job.agents[0],
        environment=job.environment,
        verifier=job.verifier,
    )
    config = trial.model_dump(mode="json")
    # Ingest stores env as it scrubbed it; that path is not what this test guards.
    config["agent"]["env"] = agent["env"]
    payload = {"agent_info": captured["agent_info"], "config": config}

    assert _own_sign_in(payload, provider) is not None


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
        credential_source=CredentialSource.PLATFORM,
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
