"""What the verifier and the task environment receive for the names a task declares.

Fixtures are the `task.toml` shapes recorded from run group b0407d05: the tutorbench
fork (`${AGY_MODEL_EFFORT}` and friends with no default), os_1000_t4 (declares no judge
name at all), and the two Hugging Face tasks (`GA_JUDGE_KEY = "${HF_TOKEN}"`).
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from ge_cli_core.harbor.supervisor import _inject_channels
from ge_core.adapters.local_runner import (
    LocalHarborRunner,
    compose_interpolation_layers,
)
from ge_core.harbor.task_env import (
    JUDGE_FILL_NAMES,
    required_host_vars,
    user_required_vars,
)
from ge_core.models.credential import CredentialKind, CredentialProvider, env_for
from ge_core.models.task_secrets import TASK_SECRET_ENV_NAMES, TASK_SECRETS
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.runner import JobSpec

#: The tutorbench fork: every judge name is a no-default template.
TUTORBENCH = """
[verifier.env]
REWARDKIT_MODEL = "${REWARDKIT_MODEL}"
AGY_MODEL_EFFORT = "${AGY_MODEL_EFFORT}"
AGY_AUTH_JSON = "${AGY_AUTH_JSON}"
CLAUDE_CODE_OAUTH_TOKEN = "${CLAUDE_CODE_OAUTH_TOKEN}"
"""

#: os_1000_t4: judge selection is deliberately not declared, only a defaulted flag.
UNDECLARED = """
[verifier.env]
AGENTWORLDBENCH_GUARD_BYPASS = "${AGENTWORLDBENCH_GUARD_BYPASS:-}"
"""

#: Task 2feff221: the env key differs from the host variable.
HF_VERIFIER = """
[verifier.env]
GA_JUDGE_API = "${MIMO_JUDGE_API:-chat}"
GA_JUDGE_KEY = "${HF_TOKEN}"
"""

#: Synthetic, mirroring the GA_JUDGE_KEY task but in `[environment.env]`.
HF_ENVIRONMENT = """
[environment.env]
HF_READ_TOKEN = "${HF_TOKEN}"
"""

_HF_TOKEN = "hf_" + "Kq3Zr8Tn" * 5
_API_KEY = env_for(
    CredentialProvider.ANTHROPIC,
    CredentialKind.API_KEY,
    "sk-ant-api03-" + "Bd7Qx2m" * 8,
)


def _runner(tmp_path: Path) -> LocalHarborRunner:
    """A local runner whose Harbor binary never launches anything."""
    return LocalHarborRunner(tmp_path / "runs", harbor_bin="true")


def _spec(tmp_path: Path, task_toml: str, **overrides: object) -> JobSpec:
    """A JobSpec whose one task carries this task.toml."""
    task = tmp_path / "task"
    task.mkdir(exist_ok=True)
    (task / "task.toml").write_text(textwrap.dedent(task_toml))
    return JobSpec(
        job_id=uuid4(),
        harbor_job_config={"tasks": [{"path": str(task)}], "agents": [{"name": "nop"}]},
        **overrides,
    )


def _channels(tmp_path: Path, spec: JobSpec):
    """The agent and verifier credential channels the runner builds for *spec*."""
    return _runner(tmp_path)._credential_channels(spec, tmp_path)


def test_selected_judge_selectors_reach_a_verifier_that_does_not_declare_them(
    tmp_path: Path,
) -> None:
    """os_1000_t4 reads REWARDKIT_JUDGE in the container without declaring it."""
    spec = _spec(
        tmp_path,
        UNDECLARED,
        extra_env={"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "haiku"},
        judge_credential=_API_KEY,
    )

    _, verifier = _channels(tmp_path, spec)

    assert verifier.env["REWARDKIT_JUDGE"] == "claude-code"
    assert verifier.env["REWARDKIT_MODEL"] == "haiku"


def test_unselected_judge_names_a_task_requires_are_empty_not_missing(
    tmp_path: Path,
) -> None:
    """Only declared names are emptied; REWARDKIT_JUDGE and undeclared names are not."""
    spec = _spec(
        tmp_path,
        TUTORBENCH,
        extra_env={"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "haiku"},
        judge_credential=_API_KEY,
    )

    _, verifier = _channels(tmp_path, spec)

    assert verifier.blank == {
        "AGY_MODEL_EFFORT",
        "AGY_AUTH_JSON",
        "CLAUDE_CODE_OAUTH_TOKEN",
    }
    assert "OPENAI_API_KEY" not in verifier.env | dict.fromkeys(verifier.blank)
    assert verifier.env["REWARDKIT_MODEL"] == "haiku"

    bare = _spec(tmp_path, TUTORBENCH.replace("REWARDKIT_MODEL", "REWARDKIT_JUDGE"))
    assert "REWARDKIT_JUDGE" not in _channels(tmp_path, bare)[1].blank


@pytest.mark.parametrize(
    "judge",
    [
        "openai/byok/anthropic/claude-haiku-5-5",
        "openrouter/deepseek/deepseek-v4.1-flash-1017",
    ],
)
@pytest.mark.parametrize("task_toml", [TUTORBENCH, UNDECLARED])
def test_an_api_judge_fills_the_model_a_grader_gate_requires(
    tmp_path: Path, judge: str, task_toml: str
) -> None:
    """Graders refused an API judge while REWARDKIT_MODEL reached them empty."""
    spec = _spec(tmp_path, task_toml, extra_env={"REWARDKIT_JUDGE": judge})

    _, verifier = _channels(tmp_path, spec)

    assert verifier.env["REWARDKIT_MODEL"] == judge
    assert "REWARDKIT_MODEL" not in verifier.blank


def test_an_api_judge_fill_reaches_the_gateway_verifier_env(tmp_path: Path) -> None:
    """A saved-key judge's rebuilt gateway env still carries the filled model."""
    judge = "openai/byok/anthropic/claude-haiku-5-5"
    key = "sk-judge-0123456789abcdefghijklmnop"
    spec = _spec(
        tmp_path,
        TUTORBENCH,
        extra_env={"REWARDKIT_JUDGE": judge, "REWARDKIT_JUDGE_EFFORT": "medium"},
        judge_gateway_runtime=GatewayRuntime(key=key, base_url="https://gw.example"),
    )

    _, verifier = _channels(tmp_path, spec)

    assert verifier.env["REWARDKIT_MODEL"] == judge
    judge_url = urlsplit(verifier.env["OPENAI_BASE_URL"])
    assert (judge_url.scheme, judge_url.hostname) == ("https", "gw.example")
    assert verifier.env["OPENAI_API_KEY"] == key


def test_a_selected_model_is_never_replaced_by_the_fill(tmp_path: Path) -> None:
    """The fill only supplies a model the run did not select."""
    spec = _spec(
        tmp_path,
        TUTORBENCH,
        extra_env={
            "REWARDKIT_JUDGE": "openrouter/deepseek/deepseek-v4.1-flash-1017",
            "REWARDKIT_MODEL": "deepseek-v4.1-flash-1017",
        },
    )

    _, verifier = _channels(tmp_path, spec)

    assert verifier.env["REWARDKIT_MODEL"] == "deepseek-v4.1-flash-1017"


def test_a_cli_judge_without_a_model_still_runs_blank(tmp_path: Path) -> None:
    """Only an API judge carries its model in the selector; a CLI judge names none."""
    spec = _spec(tmp_path, TUTORBENCH, extra_env={"REWARDKIT_JUDGE": "claude-code"})

    _, verifier = _channels(tmp_path, spec)

    assert "REWARDKIT_MODEL" not in verifier.env
    assert "REWARDKIT_MODEL" in verifier.blank


def _preflight(config: dict, task_dir: Path) -> None:
    """Harbor's own host-variable check, run against the injected job config."""
    from harbor.cli.jobs import _confirm_host_env_access

    job = SimpleNamespace(
        config=SimpleNamespace(
            agents=[],
            environment=SimpleNamespace(
                env=config.get("environment", {}).get("env", {})
            ),
            verifier=SimpleNamespace(
                env=config.get("verifier", {}).get("env", {}), disable=False
            ),
        ),
        _task_configs=[SimpleNamespace(get_local_path=lambda: task_dir)],
    )
    _confirm_host_env_access(
        job, console=SimpleNamespace(print=lambda *a, **k: None), skip_confirm=True
    )


def test_harbors_own_preflight_passes_with_the_channel_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the fill Harbor exits 1 with 'Missing Environment Variables'."""
    for name in JUDGE_FILL_NAMES:
        monkeypatch.delenv(name, raising=False)
    spec = _spec(tmp_path, TUTORBENCH, extra_env={"REWARDKIT_JUDGE": "claude-code"})
    config: dict = {}
    _inject_channels(config, *_channels(tmp_path, spec))
    _preflight(config, tmp_path / "task")

    with pytest.raises(SystemExit):
        _preflight({}, tmp_path / "task")


def test_a_task_secret_fills_the_task_key_in_the_verifier_only(tmp_path: Path) -> None:
    """GA_JUDGE_KEY gets the token; HF_TOKEN itself is not a verifier key."""
    spec = _spec(tmp_path, HF_VERIFIER, task_secrets={"HF_TOKEN": _HF_TOKEN})

    agent, verifier = _channels(tmp_path, spec)

    assert verifier.env["GA_JUDGE_KEY"] == _HF_TOKEN
    assert "HF_TOKEN" not in verifier.env
    assert _HF_TOKEN not in agent.env.values()
    assert "HF_TOKEN" not in _runner(tmp_path)._child_env(spec)


def test_a_task_secret_declared_in_the_environment_reaches_harbors_host_env(
    tmp_path: Path,
) -> None:
    """Harbor resolves `[environment.env]` from the host env before any override."""
    spec = _spec(tmp_path, HF_ENVIRONMENT, task_secrets={"HF_TOKEN": _HF_TOKEN})

    assert _runner(tmp_path)._child_env(spec)["HF_TOKEN"] == _HF_TOKEN
    assert _HF_TOKEN not in _channels(tmp_path, spec)[1].env.values()


def test_compose_sees_a_declared_task_secret_masked(tmp_path: Path) -> None:
    """Compose's image lookup learns that the secret is set or empty, never its value,
    and nothing of one that only the verifier declares."""
    for toml, secret, expected in (
        (HF_ENVIRONMENT, _HF_TOKEN, "1"),
        (HF_ENVIRONMENT, "", ""),
        (HF_VERIFIER, _HF_TOKEN, None),
    ):
        spec = _spec(tmp_path, toml, task_secrets={"HF_TOKEN": secret})
        child, service = compose_interpolation_layers(spec, base_env={})
        assert child.get("HF_TOKEN") == expected
        assert "HF_TOKEN" not in service


def test_a_secret_no_task_declares_stays_out_of_every_channel(tmp_path: Path) -> None:
    """The fill is only into the section that declares the name."""
    spec = _spec(tmp_path, UNDECLARED, task_secrets={"HF_TOKEN": _HF_TOKEN})

    agent, verifier = _channels(tmp_path, spec)

    assert _HF_TOKEN not in {*agent.env.values(), *verifier.env.values()}
    assert "HF_TOKEN" not in _runner(tmp_path)._child_env(spec)


def test_the_recorded_task_declarations_are_read_with_their_keys() -> None:
    """Both recorded HF shapes, and a defaulted name that requires nothing."""
    assert [(v.section, v.key, v.var) for v in required_host_vars(HF_VERIFIER)] == [
        ("verifier", "GA_JUDGE_KEY", "HF_TOKEN")
    ]
    assert [v.var for v in required_host_vars(HF_ENVIRONMENT)] == ["HF_TOKEN"]
    assert required_host_vars(UNDECLARED) == ()


def test_fill_names_follow_the_registries() -> None:
    """HF_TOKEN is a task secret, never a judge fill."""
    assert "HF_TOKEN" in TASK_SECRET_ENV_NAMES
    assert not TASK_SECRET_ENV_NAMES & JUDGE_FILL_NAMES
    assert "REWARDKIT_JUDGE" not in JUDGE_FILL_NAMES
    assert {"AGY_MODEL_EFFORT", "AGY_AUTH_JSON_PATH", "CODEX_AUTH_JSON_B64"} <= (
        JUDGE_FILL_NAMES
    )
    assert TASK_SECRETS["huggingface"].credential_provider is (
        CredentialProvider.HUGGINGFACE
    )


@pytest.mark.parametrize("toml", [TUTORBENCH, HF_VERIFIER])
def test_the_agent_phase_passes_harbors_preflight_on_the_fills_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml: str
) -> None:
    """The agent phase disables the verifier but Harbor still reads its env section."""
    for name in JUDGE_FILL_NAMES | TASK_SECRET_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    spec = _spec(
        tmp_path,
        toml,
        extra_env={"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "haiku"},
        judge_credential=_API_KEY,
        task_secrets={"HF_TOKEN": _HF_TOKEN},
    )
    spec.harbor_job_config["verifier"] = {"disable": True}
    config = dict(spec.harbor_job_config)

    _inject_channels(config, *_channels(tmp_path, spec))

    _preflight(config, tmp_path / "task")


@pytest.mark.parametrize(
    "section,entry,required",
    [
        ("environment", 'E2B_API_KEY = "${E2B_API_KEY:-}"', ["E2B_API_KEY"]),
        ("environment", 'E2B_API_KEY = "${E2B_API_KEY}"', ["E2B_API_KEY"]),
        ("environment", 'E2B_API_KEY = "live-value"', []),
        ("environment", 'E2B_API_KEY = "${E2B_API_KEY:-fallback}"', []),
        ("environment", 'APEX_MODEL_EXTRA_ARGS = "${APEX_MODEL_EXTRA_ARGS:-}"', []),
        ("environment", 'OPENAI_API_KEY = "${OPENAI_API_KEY:-}"', []),
        ("environment", 'OPENAI_BASE_URL = "${OPENAI_BASE_URL:-}"', []),
        ("verifier", 'REWARDKIT_MODEL = "${REWARDKIT_MODEL}"', []),
        ("verifier", 'AGY_AUTH_JSON = "${AGY_AUTH_JSON}"', []),
        ("verifier", 'GUARD_BYPASS = "${GUARD_BYPASS:-}"', []),
        ("verifier", 'GA_JUDGE_KEY = "${HF_TOKEN}"', ["HF_TOKEN"]),
    ],
)
def test_a_name_is_required_only_when_the_run_leaves_it_to_the_user(
    section, entry, required
):
    """Shapes from the 2026-10-30 catalog sample: a `${VAR:-}` secret runs blank."""
    assert user_required_vars(f"[{section}.env]\n{entry}\n") == required


def test_unused_gateway_base_url_declared_in_verifier_is_blanked_not_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No-default gateway base URLs in [verifier.env] blank cleanly without a judge."""
    for name in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    toml = (
        '[verifier.env]\nOPENAI_BASE_URL = "${OPENAI_BASE_URL}"\n'
        'ANTHROPIC_BASE_URL = "${ANTHROPIC_BASE_URL}"\n'
    )
    gw = GatewayRuntime(key="sk-agent-gw-only", base_url="https://gw.test")
    no_judge = _spec(tmp_path, toml, gateway_runtime=gw).model_copy(
        update={
            "harbor_job_config": {
                "tasks": [{"path": str(tmp_path / "task")}],
                "agents": [
                    {
                        "name": "codex",
                        "model_name": (
                            "openai/openrouter/inclusionai/ling-3.0-flash-fin:free"
                        ),
                    }
                ],
            }
        }
    )
    _, verifier = _channels(tmp_path, no_judge)

    assert verifier.blank == {"OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"}
    assert "OPENAI_BASE_URL" not in verifier.env
    assert "ANTHROPIC_BASE_URL" not in verifier.env
    config = {"agents": [dict(a) for a in no_judge.harbor_job_config["agents"]]}
    _inject_channels(config, *_channels(tmp_path, no_judge))
    _preflight(config, tmp_path / "task")

    with_judge = no_judge.model_copy(
        update={
            "extra_env": {"REWARDKIT_JUDGE": "openai/cheaperinference/gpt-4.1-nano"}
        }
    )
    _, judged = _channels(tmp_path, with_judge)
    assert judged.env["OPENAI_BASE_URL"] == "https://gw.test/v1"
    assert "OPENAI_BASE_URL" not in judged.blank
    assert judged.blank == {"ANTHROPIC_BASE_URL"}
