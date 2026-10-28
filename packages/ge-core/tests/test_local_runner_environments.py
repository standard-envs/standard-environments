"""Environment factory behavior and isolated Harbor executable loading."""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from test_local_runner import _spec

import ge_core.adapters.local_runner as local_runner_module
from ge_core.adapters.local_runner import LocalHarborRunner


@pytest.mark.parametrize("runtime", ["plain", "pinned", "source"])
@pytest.mark.parametrize("requested_stream", [False, True])
@pytest.mark.parametrize("role", ["environment", "tests"])
@pytest.mark.parametrize("compose_at_creation", [False, True])
def test_docker_factory_preserves_requested_stream_and_compose_policy(
    tmp_path, runtime, requested_stream, role, compose_at_creation
):
    """The real Harbor factory preserves canonical streaming and resolved privileges."""
    from harbor.environments.factory import EnvironmentFactory
    from harbor.models.job.config import JobConfig
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    from ge_core.harbor.guarded_environment import GuardedDockerEnvironment
    from ge_core.harbor.pinned_environment import PinnedDockerEnvironment
    from ge_core.harbor.source_environment import SourceDockerEnvironment

    images = {"image:test": "docker.io/library/alpine@sha256:" + "a" * 64}
    options = {
        "plain": {},
        "pinned": {"images": images},
        "source": {"source_build_images": images},
    }
    classes = {
        "plain": GuardedDockerEnvironment,
        "pinned": PinnedDockerEnvironment,
        "source": SourceDockerEnvironment,
    }
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    config = runner._render_config(
        _spec(
            environment_kwargs=options[runtime],
            harbor_job_config={
                "agents": [{"name": "nop"}],
                "environment": {
                    "stream": requested_stream,
                    "kwargs": {
                        "stream": not requested_stream,
                        "requested_docker_stream": not requested_stream,
                    },
                },
            },
        )
    )
    assert config["environment"]["stream"] is requested_stream
    parsed = JobConfig.model_validate(config)
    root = tmp_path / "task"
    directory = root / role
    directory.mkdir(parents=True)
    (root / "task.toml").write_text('[verifier]\nenvironment_mode="separate"\n')
    (directory / "Dockerfile").write_text("FROM alpine:3\n")
    compose = directory / "docker-compose.yaml"
    compose_text = "services:\n  main:\n    image: image:test\n    privileged: true\n"
    if compose_at_creation:
        compose.write_text(compose_text)
    constructor = {
        "environment_dir": directory,
        "environment_name": "stream-policy",
        "session_id": "stream-policy",
        "trial_paths": TrialPaths(tmp_path / "trial"),
        "task_env_config": EnvironmentConfig(docker_image="image:test"),
    }
    if requested_stream and compose_at_creation:
        with pytest.raises(ValueError, match="does not support stream mode"):
            EnvironmentFactory.create_environment_from_config(
                parsed.environment, **constructor
            )
        return
    env = EnvironmentFactory.create_environment_from_config(
        parsed.environment, **constructor
    )
    assert type(env) is classes[runtime]
    assert env.stream_enabled is requested_stream
    compose.write_text(compose_text)
    if role == "environment":
        with pytest.raises(ValueError, match="privileged"):
            env._validate_task_compose()
    else:
        env._validate_task_compose()


@pytest.mark.parametrize("runtime", ["plain", "pinned", "source"])
def test_configured_isolated_harbor_loads_owned_adapter_without_site_ge_core(
    tmp_path, runtime
):
    """A private package bridge preserves the isolated Harbor binary and libraries."""
    import harbor

    configured = tmp_path / "isolated-harbor"
    configured.write_text(
        f"#!{sys.executable} -S\n"
        + textwrap.dedent(
            f"""\
            import json
            import os
            import pathlib
            import sys

            sys.path.append({str(Path(harbor.__file__).resolve().parent.parent)!r})
            import harbor
            from harbor.environments.factory import EnvironmentFactory
            from harbor.models.trial.config import EnvironmentConfig
            from harbor.models.task.config import (
                EnvironmentConfig as TaskEnvironmentConfig,
            )
            from harbor.models.trial.paths import TrialPaths

            config = json.loads(pathlib.Path(sys.argv[1]).read_text())
            root = pathlib.Path(sys.argv[2])
            outcomes = {{}}
            for phase in ("environment", "tests"):
                env = EnvironmentFactory.create_environment_from_config(
                    EnvironmentConfig.model_validate(config["environment"]),
                    environment_dir=root / phase,
                    environment_name="isolated",
                    session_id="isolated",
                    trial_paths=TrialPaths(root / "trial"),
                    task_env_config=TaskEnvironmentConfig(docker_image="image:test"),
                )
                try:
                    env._validate_task_compose()
                except ValueError as exc:
                    assert phase == "environment" and "privileged" in str(exc)
                    outcomes[phase] = "refused"
                else:
                    outcomes[phase] = "admitted"
            print(json.dumps({{
                "binary": sys.argv[0],
                "interpreter": sys.executable,
                "harbor": harbor.__file__,
                "pythonpath": os.environ["PYTHONPATH"],
                "outcomes": outcomes,
            }}))
            """
        )
    )
    configured.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(configured))
    images = {"image:test": "docker.io/library/alpine@sha256:" + "a" * 64}
    options = {
        "plain": {},
        "pinned": {"images": images},
        "source": {"source_build_images": images},
    }
    spec = _spec(
        environment_kwargs=options[runtime],
        harbor_job_config={"agents": [{"name": "nop"}]},
    )
    job_dir = runner.job_dir(spec.job_id)
    job_dir.mkdir(parents=True)
    plugin_root, _ = runner._prepare_harbor_plugin(job_dir)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(runner._render_config(spec)))
    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text('[verifier]\nenvironment_mode="separate"\n')
    for phase in ("environment", "tests"):
        (root / phase).mkdir()
        (root / phase / "docker-compose.yaml").write_text(
            "services:\n  main:\n    image: image:test\n    privileged: true\n"
        )
    executable, _ = runner._runtime()
    completed = subprocess.run(
        [executable, str(config_path), str(root)],
        env=runner._child_env(spec, job_dir, plugin_root=plugin_root),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert Path(report["binary"]).resolve() == configured.resolve()
    assert Path(report["interpreter"]).resolve() == Path(sys.executable).resolve()
    assert Path(report["harbor"]).resolve() == Path(harbor.__file__).resolve()
    assert report["pythonpath"] == str(plugin_root)
    assert report["outcomes"] == {"environment": "refused", "tests": "admitted"}
    bridge = plugin_root / "ge_core"
    assert bridge.is_symlink()
    assert bridge.resolve() == Path(local_runner_module.__file__).resolve().parents[1]
