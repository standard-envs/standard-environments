"""Environment factory behavior and isolated Harbor executable loading."""

import json
import os
import subprocess
import sys
import sysconfig
import textwrap
from pathlib import Path

import pytest
from test_local_runner import _spec

import ge_core.adapters.local_runner as local_runner_module
from ge_core.adapters.local_runner import LocalHarborRunner


@pytest.mark.parametrize(
    "name", ["override_cpus", "network_policy", "stream", "project_id", "unknown_key"]
)
@pytest.mark.parametrize("runtime", ["plain", "pinned", "source"])
def test_docker_options_check_drops_keys_it_does_not_declare(name, runtime):
    """Harbor 0.25's constructor swallowed any key it did not name, so a stored config
    carrying one still starts on 0.28; a declared option still reaches `options`."""
    from harbor.environments.factory import EnvironmentFactory
    from harbor.models.trial.config import EnvironmentConfig

    import_path = {
        "plain": "ge_core.harbor.guarded_environment:GuardedDockerEnvironment",
        "pinned": local_runner_module._PINNED_ENVIRONMENT,
        "source": "ge_core.harbor.source_environment:SourceDockerEnvironment",
    }[runtime]
    kwargs = {name: None, "keep_containers": True}
    config = EnvironmentConfig(import_path=import_path, kwargs=kwargs)
    EnvironmentFactory.validate_options(config)
    environment = EnvironmentFactory.get_environment_class(None, import_path)
    options = environment.parse_options(kwargs)
    assert options is not None and options.model_dump() == {
        "auto_mounting": False,
        "keep_containers": True,
    }


@pytest.mark.parametrize("runtime", ["plain", "pinned", "source"])
@pytest.mark.parametrize("request_field", ["stream", "record"])
@pytest.mark.parametrize("requested_stream", [False, True])
@pytest.mark.parametrize("role", ["environment", "tests"])
@pytest.mark.parametrize("compose_at_creation", [False, True])
def test_docker_factory_preserves_requested_stream_and_compose_policy(
    tmp_path, runtime, request_field, requested_stream, role, compose_at_creation
):
    """The real Harbor factory passes the job start options check, keeps the SSH access
    a job requests (`stream` or `record`) and the resolved privileges."""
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
                    request_field: requested_stream,
                    "kwargs": {
                        "enable_ssh": not requested_stream,
                        "requested_docker_stream": not requested_stream,
                    },
                },
            },
        )
    )
    assert config["environment"][request_field] is requested_stream
    parsed = JobConfig.model_validate(config)
    EnvironmentFactory.validate_options(parsed.environment)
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
        with pytest.raises(ValueError, match="does not support SSH access"):
            EnvironmentFactory.create_environment_from_config(
                parsed.environment, **constructor
            )
        return
    env = EnvironmentFactory.create_environment_from_config(
        parsed.environment, **constructor
    )
    assert type(env) is classes[runtime]
    assert env.ssh_enabled is requested_stream
    # The runner's live log mounts: `auto_mounting` is an option and a constructor name.
    assert env.auto_mounting is True
    compose.write_text(compose_text)
    if role == "environment":
        with pytest.raises(ValueError, match="privileged"):
            env._validate_task_compose()
    else:
        env._validate_task_compose()


def test_harbor_plugin_root_alone_imports_ge_core_harbor(tmp_path):
    """Harbor's isolated interpreter sees only the plugin root, so it carries every
    package `ge_core.harbor` imports beyond the standard library."""
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="true")
    job_dir = runner.job_dir(_spec().job_id)
    job_dir.mkdir(parents=True)
    plugin_root, _ = runner._prepare_harbor_plugin(job_dir)
    completed = subprocess.run(
        [sys.executable, "-S", "-P", "-c", "import ge_core.harbor"],
        env={"PYTHONPATH": str(plugin_root)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("runtime", ["plain", "pinned", "source"])
def test_configured_isolated_harbor_loads_owned_adapter_without_site_ge_core(
    tmp_path, runtime
):
    """A private package bridge preserves the isolated Harbor binary and libraries."""
    interpreter = os.environ.get("GE_TEST_HARBOR_PYTHON")
    # Review 4405110872: CI's test jobs are dispatch-only, outside PR/main checks.
    # Recorded selected verification supplies this Harbor-only interpreter (Git 9).
    if not interpreter:
        pytest.skip("Set GE_TEST_HARBOR_PYTHON to a Harbor-only environment's Python")
    assert Path(interpreter).is_file()

    configured = tmp_path / "isolated-harbor"
    configured.write_text(
        f"#!{interpreter}\n"
        + textwrap.dedent(
            f"""\
            import json
            import os
            import pathlib
            import sys
            from importlib.metadata import distribution, distributions
            from packaging.requirements import Requirement
            from packaging.utils import canonicalize_name

            import harbor
            from harbor.environments.factory import EnvironmentFactory
            from harbor.models.trial.config import EnvironmentConfig
            from harbor.models.task.config import (
                EnvironmentConfig as TaskEnvironmentConfig,
            )
            from harbor.models.trial.paths import TrialPaths

            pending = [("harbor", frozenset())]
            seen = set()
            while pending:
                name, extras = pending.pop()
                key = (canonicalize_name(name), extras)
                if key in seen:
                    continue
                seen.add(key)
                for requirement in distribution(name).requires or []:
                    dependency = Requirement(requirement)
                    if dependency.marker and not any(
                        dependency.marker.evaluate({{"extra": extra}})
                        for extra in (extras or {{""}})
                    ):
                        continue
                    pending.append((dependency.name, frozenset(dependency.extras)))
            installed = {{
                canonicalize_name(item.metadata["Name"])
                for item in distributions()
            }}
            expected = {{name for name, _ in seen}}
            assert installed == expected, installed - expected
            assert "ge-core" not in installed
            assert {sysconfig.get_paths()["purelib"]!r} not in sys.path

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
                "prefix": sys.prefix,
                "dependencies": sorted(installed),
                "adapter": type(env).__module__,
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
    assert Path(report["interpreter"]) == Path(interpreter)
    assert Path(report["harbor"]).is_relative_to(report["prefix"])
    assert (
        report["adapter"]
        == {
            "plain": "ge_core.harbor.guarded_environment",
            "pinned": "ge_core.harbor.pinned_environment",
            "source": "ge_core.harbor.source_environment",
        }[runtime]
    )
    assert report["pythonpath"] == str(plugin_root)
    assert report["outcomes"] == {"environment": "refused", "tests": "admitted"}
    bridge = plugin_root / "ge_core"
    assert bridge.is_symlink()
    assert bridge.resolve() == Path(local_runner_module.__file__).resolve().parents[1]
