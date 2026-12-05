"""Pin for harbor-patches#104, read from the installed Harbor, so a regrade that
stops planning a shared step's verifier phase fails at the pin move."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# Module scope: dirhash takes ~0.3 s to import, so it loads at collection, not in tests.
# Harbor names stay in the test, so a bad pin fails that test, not collection.
from dirhash import dirhash


def _allowlist_task(tmp_path: Path) -> Path:
    """A task with a separate step and a shared step, on an allowlist environment."""
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "task.toml").write_text(
        'multi_step_reward_strategy = "mean"\n'
        "[agent]\ntimeout_sec = 10.0\n"
        "[verifier]\ntimeout_sec = 10.0\n"
        "[verifier.environment]\n"
        "[environment]\n"
        'network_mode = "allowlist"\n'
        'allowed_hosts = ["pypi.org"]\n'
        '\n[[steps]]\nname = "build"\n'
        '[steps.verifier]\nenvironment_mode = "separate"\n'
        '\n[[steps]]\nname = "grade"\n'
        '[steps.verifier]\nenvironment_mode = "shared"\n'
    )
    (task_dir / "environment").mkdir()
    (task_dir / "environment" / "Dockerfile").write_text("FROM ubuntu:24.04\n")
    (task_dir / "tests").mkdir()
    (task_dir / "tests" / "Dockerfile").write_text("FROM ubuntu:24.04\n")
    (task_dir / "tests" / "test.sh").write_text(
        "#!/bin/bash\necho 1 > /logs/verifier/reward.txt\n"
    )
    for step in ("build", "grade"):
        (task_dir / "steps" / step).mkdir(parents=True)
        (task_dir / "steps" / step / "instruction.md").write_text(f"Do {step}.\n")
    return task_dir


def _recorded_source_trial(tmp_path: Path, task_dir: Path) -> Path:
    """The recorded trial of *task_dir* a regrade replays: both steps scored."""
    from harbor.models.agent.context import AgentContext
    from harbor.models.task.id import LocalTaskId
    from harbor.models.trial.config import AgentConfig, TrialConfig
    from harbor.models.trial.config import TaskConfig as TrialTaskConfig
    from harbor.models.trial.paths import TrialPaths
    from harbor.models.trial.result import (
        AgentInfo,
        ModelInfo,
        StepResult,
        TimingInfo,
        TrialResult,
    )
    from harbor.models.verifier.result import VerifierResult

    source_dir = tmp_path / "source-trial"
    paths = TrialPaths(trial_dir=source_dir)
    paths.mkdir()
    step_results = []
    for index, step in enumerate(("build", "grade"), start=1):
        paths.step_agent_dir(step).mkdir(parents=True)
        (paths.step_agent_dir(step) / "agent.log").write_text(f"{step} agent log\n")
        output = paths.step_artifacts_dir(step) / "logs" / "artifacts"
        output.mkdir(parents=True)
        (output / "output.txt").write_text(f"{step} output\n")
        paths.step_artifacts_manifest_path(step).write_text(
            json.dumps(
                [
                    {
                        "source": "/logs/artifacts",
                        "destination": "artifacts/logs/artifacts",
                        "type": "directory",
                        "status": "ok",
                        "service": None,
                    }
                ]
            )
        )
        step_results.append(
            StepResult(
                step_name=step,
                agent_result=AgentContext(n_input_tokens=index),
                agent_execution=TimingInfo(),
                verifier_result=VerifierResult(rewards={"reward": index / 10}),
            )
        )
    source_config = TrialConfig(
        task=TrialTaskConfig(path=task_dir),
        trial_name="source-trial",
        trials_dir=tmp_path,
        agent=AgentConfig(name="oracle"),
    )
    paths.config_path.write_text(source_config.model_dump_json(indent=2))
    paths.result_path.write_text(
        TrialResult(
            task_name=task_dir.name,
            trial_name="source-trial",
            trial_uri=source_dir.resolve().as_uri(),
            task_id=LocalTaskId(path=task_dir),
            task_checksum=dirhash(task_dir, "sha256"),
            config=source_config,
            agent_info=AgentInfo(
                name="claude-code",
                version="9.9",
                model_info=ModelInfo(name="opus", provider="anthropic"),
            ),
            verifier_result=VerifierResult(rewards={"reward": 0.15}),
            step_results=step_results,
        ).model_dump_json(indent=2)
    )
    paths.cleanup_empty_mount_dirs()
    return source_dir


async def test_the_pin_regrades_a_shared_step_under_an_allowlist(
    tmp_path: Path,
) -> None:
    """A regrade plans the verifier phase of each shared step it replays in the agent
    environment, and no agent phase (harbor-patches#104, GE#2361)."""
    import contextlib
    from unittest.mock import AsyncMock, MagicMock, patch

    from harbor.environments.base import ExecResult
    from harbor.models.environment_type import EnvironmentType
    from harbor.models.task.config import NetworkMode
    from harbor.models.trial.config import (
        AgentConfig,
        EnvironmentConfig,
        SourceTrialConfig,
        TrialConfig,
        VerifierConfig,
    )
    from harbor.models.trial.config import TaskConfig as TrialTaskConfig
    from harbor.trial.trial import Trial

    task_dir = _allowlist_task(tmp_path)
    source_dir = _recorded_source_trial(tmp_path, task_dir)
    env = AsyncMock()
    env.default_user = None
    env.capabilities.mounted = True
    env.os.value = "linux"
    env.exec.return_value = ExecResult(stdout="/", stderr="", return_code=0)
    # Docker refuses only a policy it was not built to enforce, so this pins the plan;
    # harbor-patches' test_a_shared_step_regrades_under_an_allowlist runs real Docker.
    env.validate_network_policy_support = MagicMock()
    env.with_default_user = lambda _user: contextlib.nullcontext()
    env.scoped_exec_env = MagicMock(side_effect=lambda _env: contextlib.nullcontext())
    created: list[dict[str, Any]] = []

    def record(**kwargs: Any) -> AsyncMock:
        """Keep each created environment's arguments and return the mock."""
        created.append(kwargs)
        return env

    with patch(
        "harbor.trial.trial.EnvironmentFactory.create_environment_from_config",
        side_effect=record,
    ):
        await Trial.create(
            TrialConfig(
                task=TrialTaskConfig(path=task_dir),
                trial_name="regrade-trial",
                trials_dir=tmp_path / "trials",
                agent=AgentConfig(name="oracle"),
                environment=EnvironmentConfig(
                    type=EnvironmentType.DOCKER, delete=False
                ),
                verifier=VerifierConfig(extra_allowed_hosts=["judge.example"]),
                source_trial=SourceTrialConfig(
                    action="regrade", type="local", path=source_dir
                ),
            )
        )

    agent_environment = created[0]
    baseline = agent_environment["network_policy"]
    assert baseline.network_mode == NetworkMode.ALLOWLIST
    assert baseline.allowed_hosts == ["pypi.org"]
    # Only the shared step's verifier phase, the same one a normal run plans: the
    # separate step and the agent phase a regrade never runs plan nothing.
    assert [
        phase.allowed_hosts for phase in agent_environment["phase_network_policies"]
    ] == [["pypi.org", "judge.example"]]
