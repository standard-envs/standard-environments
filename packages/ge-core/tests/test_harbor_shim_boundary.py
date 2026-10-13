"""R2/R3: the configured Harbor process fail-closes around its copied shim.

The executable below is the external-system boundary used by the runner.  It
uses Harbor's real 0.21 plugin loader in the configured executable's Python
interpreter, then increments an agent counter only after plugin attachment.
It deliberately does not import a prospective ``ge_core`` receipt/shim module.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys
import textwrap
from dataclasses import dataclass
from importlib.metadata import version as metadata_version
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

import ge_core.harbor_plugin_shim as shim
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.harbor.evidence import FilesystemEvidence, inspect_completed_run
from ge_core.harbor.provider_liveness import DOCKER_CLIENT_ENV_NAMES
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus


def _spec() -> JobSpec:
    return JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": "nop"}], "n_attempts": 1},
    )


async def _await_terminal(
    runner: LocalHarborRunner, handle: RunHandle, *, timeout: float = 10.0
) -> RunHandle:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        handle = await runner.status(handle)
        if handle.status in (RunStatus.SUCCEEDED, RunStatus.FAILED):
            return handle
        await asyncio.sleep(0.05)
    raise AssertionError(f"job never finished; last status {handle.status}")


def _write_harbor_boundary(
    path: Path, *, capture_dir: Path, agent_counter: Path, variant: str
) -> Path:
    """Write an executable that preserves Harbor's real plugin-load ordering."""
    path.parent.mkdir(parents=True)
    capture_dir.mkdir()
    path.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(
            f'''\
            import ast
            import asyncio
            import hashlib
            import importlib.metadata
            import json
            import os
            import pathlib
            import stat
            import sys

            import yaml
            from harbor.cli.job_plugins import attach_job_plugin
            from harbor.models.job.config import JobConfig
            from harbor.trial.hooks import TrialEvent

            CAPTURE_DIR = pathlib.Path({str(capture_dir)!r})
            AGENT_COUNTER = pathlib.Path({str(agent_counter)!r})
            VARIANT = {variant!r}


            class BoundaryJob:
                """The documented Harbor hook surface consumed by a job plugin."""

                def __init__(self, config):
                    self.config = config
                    self.hooks = []

                def add_hook(self, event, callback):
                    self.hooks.append((event.value, callback.__name__))
                    return self

                def on_trial_started(self, callback):
                    return self.add_hook(TrialEvent.START, callback)

                def on_environment_started(self, callback):
                    return self.add_hook(TrialEvent.ENVIRONMENT_START, callback)

                def on_agent_started(self, callback):
                    return self.add_hook(TrialEvent.AGENT_START, callback)

                def on_agent_ended(self, callback):
                    return self.add_hook(TrialEvent.AGENT_END, callback)

                def on_verification_started(self, callback):
                    return self.add_hook(TrialEvent.VERIFICATION_START, callback)

                def on_trial_ended(self, callback):
                    return self.add_hook(TrialEvent.END, callback)

                def on_trial_cancelled(self, callback):
                    return self.add_hook(TrialEvent.CANCEL, callback)


            def option_values(args, option):
                return [
                    args[index + 1]
                    for index, value in enumerate(args)
                    if value == option
                ]


            def increment_agent_counter():
                previous = (
                    int(AGENT_COUNTER.read_text()) if AGENT_COUNTER.exists() else 0
                )
                AGENT_COUNTER.write_text(str(previous + 1))


            def copied_module_path(module_name):
                roots = os.environ.get("PYTHONPATH", "").split(os.pathsep)
                roots = [pathlib.Path(value).resolve() for value in roots if value]
                if len(roots) != 1:
                    raise RuntimeError("plugin path is not isolated")
                relative = pathlib.Path(*module_name.split("."))
                candidates = [
                    roots[0] / relative.with_suffix(".py"),
                    roots[0] / relative / "__init__.py",
                ]
                matches = [candidate for candidate in candidates if candidate.is_file()]
                if len(matches) != 1:
                    raise RuntimeError("copied plugin module is not unique")
                return roots[0], matches[0]


            def source_review(source):
                tree = ast.parse(source)
                imports = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imports.update(
                            alias.name.split(".", 1)[0] for alias in node.names
                        )
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        imports.add(node.module.split(".", 1)[0])
                allowed = set(sys.stdlib_module_names) | {{"harbor"}}
                return sorted(imports), sorted(imports - allowed)


            async def main():
                args = sys.argv[1:]
                config_path = pathlib.Path(args[args.index("-c") + 1])
                config = yaml.safe_load(config_path.read_text())
                job_name = str(config["job_name"])
                plugins = option_values(args, "--plugin")
                raw_kwargs = option_values(args, "--plugin-kwarg")
                capture = {{
                    "argv": sys.argv,
                    "env": dict(os.environ),
                    "harbor_version": importlib.metadata.version("harbor"),
                    "interpreter": sys.executable,
                    "job_name": job_name,
                    "status": "plugin_missing",
                    "variant_applied": False,
                }}
                try:
                    if len(plugins) != 1:
                        increment_agent_counter()
                        return 0

                    module_name = plugins[0].split(":", 1)[0]
                    plugin_root, module_path = copied_module_path(module_name)
                    original_source = module_path.read_bytes()
                    imports, disallowed = source_review(original_source.decode())
                    capture.update(
                        {{
                            "plugin": plugins[0],
                            "plugin_root": str(plugin_root),
                            "module_path": str(module_path.resolve()),
                            "source_sha256": hashlib.sha256(
                                original_source
                            ).hexdigest(),
                            "imports": imports,
                            "disallowed_imports": disallowed,
                            "plugin_kwargs": raw_kwargs,
                        }}
                    )

                    if VARIANT == "missing":
                        module_path.unlink()
                        capture["variant_applied"] = True
                    elif VARIANT == "corrupt":
                        module_path.write_bytes(b"\\x00not-python")
                        capture["variant_applied"] = True
                    elif VARIANT == "import_failing":
                        module_path.write_text(
                            "raise ImportError('fixture import failure')\\n"
                        )
                        capture["variant_applied"] = True

                    kwargs = dict(value.split("=", 1) for value in raw_kwargs)
                    state_path = pathlib.Path(kwargs["state_path"])
                    state_files = list(state_path.iterdir())
                    if VARIANT == "unsafe_directory_mode":
                        state_path.chmod(0o755)
                        capture["variant_applied"] = True
                    elif VARIANT == "unsafe_file_mode":
                        state_files[0].chmod(0o644)
                        capture["variant_applied"] = True
                    elif VARIANT == "owner_mismatch":
                        real_uid = os.geteuid()
                        os.geteuid = lambda: real_uid + 1
                        capture["variant_applied"] = True
                    elif VARIANT == "hardlink":
                        os.link(state_files[0], state_path / "linked-state")
                        capture["variant_applied"] = True
                    elif VARIANT == "symlink":
                        (state_path / "linked-state").symlink_to(state_files[0])
                        capture["variant_applied"] = True
                    elif VARIANT == "empty_state":
                        for state_file in state_files:
                            state_file.unlink()
                        capture["variant_applied"] = True
                    elif VARIANT == "missing_nofollow":
                        del os.O_NOFOLLOW
                        capture["variant_applied"] = True
                    elif VARIANT == "missing_directory":
                        del os.O_DIRECTORY
                        capture["variant_applied"] = True

                    job = BoundaryJob(JobConfig.model_validate(config))
                    await attach_job_plugin(job, plugins[0], kwargs=kwargs)
                    capture["hooks"] = [event for event, _ in job.hooks]
                    capture["status"] = "attached"
                    increment_agent_counter()
                    return 0
                except BaseException as exc:
                    capture["status"] = "attach_failed"
                    capture["error_type"] = type(exc).__name__
                    return 23
                finally:
                    destination = CAPTURE_DIR / f"{{job_name}}.json"
                    destination.write_text(json.dumps(capture, sort_keys=True))


            raise SystemExit(asyncio.run(main()))
            '''
        )
    )
    path.chmod(0o755)
    return path


@dataclass(frozen=True)
class BoundaryRun:
    handle: RunHandle
    capture: dict[str, Any]


async def _run_boundary_case(
    runner: LocalHarborRunner, capture_dir: Path
) -> BoundaryRun:
    handle = await _await_terminal(runner, await runner.submit(_spec()))
    capture_path = capture_dir / f"{handle.job_id}.json"
    assert capture_path.is_file(), "configured Harbor executable produced no capture"
    return BoundaryRun(handle=handle, capture=json.loads(capture_path.read_text()))


def _agent_count(path: Path) -> int:
    return int(path.read_text()) if path.exists() else 0


async def test_configured_harbor_loads_one_stable_stdlib_shim_by_state_path_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = tmp_path / uuid4().hex
    captures = runtime / "captures"
    agent_counter = runtime / "agent-count"
    harbor = _write_harbor_boundary(
        runtime / "bin" / "harbor",
        capture_dir=captures,
        agent_counter=agent_counter,
        variant="valid",
    )
    monkeypatch.setenv("GE_R2_R3_HOST_SECRET", "must-not-reach-harbor")
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))
    assert shim._DOCKER_CLIENT_ENV_NAMES == DOCKER_CLIENT_ENV_NAMES  # noqa: SLF001

    control = await _run_boundary_case(runner, captures)

    assert control.capture["status"] == "attached"
    assert control.handle.status is RunStatus.SUCCEEDED
    assert _agent_count(agent_counter) == 1
    assert Path(control.capture["argv"][0]).resolve() == harbor.resolve()
    assert (
        Path(control.capture["interpreter"]).resolve() == Path(sys.executable).resolve()
    )
    assert control.capture["harbor_version"] == metadata_version("harbor")
    assert (
        control.capture["source_sha256"]
        == "d669dc6d61b985e8d779f8d7663fcf7926bd33bdb03564eb8e5d4ab4c046bf09"
    )
    assert control.capture["disallowed_imports"] == []
    assert "ge_core" not in control.capture["imports"]

    capture = control.capture
    assert len(capture["plugin_kwargs"]) == 1
    _, state_value = capture["plugin_kwargs"][0].split("=", 1)
    state_path = Path(state_value)
    assert state_path.is_absolute()
    assert state_path.is_dir() and not state_path.is_symlink()
    state_metadata = state_path.stat()
    assert state_metadata.st_uid == os.geteuid()
    assert stat.S_IMODE(state_metadata.st_mode) == 0o700
    assert not state_path.is_relative_to(control.handle.output_dir)
    assert {"PATH", "PYTHONPATH"} <= set(capture["env"])
    assert set(capture["env"]) <= {
        "PATH",
        "PYTHONPATH",
        "LC_CTYPE",
        "__CF_USER_TEXT_ENCODING",
        *DOCKER_CLIENT_ENV_NAMES,
    }
    assert capture["env"]["PYTHONPATH"] == capture["plugin_root"]
    assert "GE_R2_R3_HOST_SECRET" not in capture["env"]
    selector_surface = json.dumps(
        {
            "argv": capture["argv"],
            "env": capture["env"],
            "plugin_kwargs": capture["plugin_kwargs"],
        }
    ).lower()
    # Whole words only: a checkout path such as `...-default-...` contains "fault".
    assert not any(
        re.search(rf"(?<![a-z]){re.escape(label)}(?![a-z])", selector_surface)
        for label in (
            "missing",
            "corrupt",
            "import_failing",
            "fault",
            "enospc",
            "erofs",
            "read-only",
        )
    )

    state_files = sorted(state_path.iterdir(), key=lambda path: path.name)
    assert [path.name for path in state_files] == ["child-exit.json", "hmac.key"]
    child_exit = json.loads((state_path / "child-exit.json").read_text())
    assert child_exit["platform_job_id"] == str(control.handle.job_id)
    assert child_exit["terminal"] is True
    exposed = json.dumps(
        {"argv": capture["argv"], "env": capture["env"]}, sort_keys=True
    ).encode()
    log = (runner.job_dir(control.handle.job_id) / "harbor.log").read_bytes()
    exposed += b"\n" + log
    exposed += b"\n" + (runner.job_dir(control.handle.job_id) / "job.yaml").read_bytes()
    if control.handle.output_dir.exists():
        for output_entry in control.handle.output_dir.rglob("*"):
            metadata = output_entry.lstat()
            if stat.S_ISREG(metadata.st_mode):
                exposed += b"\n" + output_entry.read_bytes()
    for state_file in state_files:
        metadata = state_file.lstat()
        assert stat.S_ISREG(metadata.st_mode)
        assert metadata.st_uid == os.geteuid()
        assert metadata.st_nlink == 1
        assert stat.S_IMODE(metadata.st_mode) == 0o600
        secret_state = state_file.read_bytes()
        assert secret_state
        assert not any(
            label in secret_state.lower()
            for label in (b"fault", b"enospc", b"erofs", b"read-only")
        )
        assert secret_state not in exposed

    assert inspect_completed_run(
        control.handle.output_dir, expected_platform_job_id=control.handle.job_id
    ) == FilesystemEvidence(
        authority="invalid",
        reason="verifier_isolation_unproven",
        sidecars_allowed=False,
    )


@pytest.mark.parametrize("variant", ["missing", "corrupt", "import_failing"])
async def test_invalid_copied_shim_executes_zero_agents(
    tmp_path: Path, variant: str
) -> None:
    runtime = tmp_path / uuid4().hex
    captures = runtime / "captures"
    agent_counter = runtime / "agent-count"
    harbor = _write_harbor_boundary(
        runtime / "bin" / "harbor",
        capture_dir=captures,
        agent_counter=agent_counter,
        variant=variant,
    )
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))

    run = await _run_boundary_case(runner, captures)

    serialized_boundary = json.dumps(
        {"argv": run.capture["argv"], "env": run.capture["env"]}, sort_keys=True
    )
    assert variant not in serialized_boundary
    assert _agent_count(agent_counter) == 0
    assert run.handle.status is RunStatus.FAILED
    assert run.capture["status"] == "attach_failed"
    assert run.capture["variant_applied"] is True


@pytest.mark.parametrize(
    "variant",
    [
        "unsafe_directory_mode",
        "unsafe_file_mode",
        "owner_mismatch",
        "hardlink",
        "symlink",
        "empty_state",
    ],
)
async def test_invalid_shim_state_executes_zero_agents(
    tmp_path: Path, variant: str
) -> None:
    runtime = tmp_path / uuid4().hex
    captures = runtime / "captures"
    agent_counter = runtime / "agent-count"
    harbor = _write_harbor_boundary(
        runtime / "bin" / "harbor",
        capture_dir=captures,
        agent_counter=agent_counter,
        variant=variant,
    )
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))

    run = await _run_boundary_case(runner, captures)

    assert _agent_count(agent_counter) == 0
    assert run.handle.status is RunStatus.FAILED
    assert run.capture["status"] == "attach_failed"
    assert run.capture["variant_applied"] is True


@pytest.mark.parametrize("variant", ["missing_nofollow", "missing_directory"])
async def test_missing_required_open_flag_executes_zero_agents(
    tmp_path: Path, variant: str
) -> None:
    runtime = tmp_path / uuid4().hex
    captures = runtime / "captures"
    agent_counter = runtime / "agent-count"
    harbor = _write_harbor_boundary(
        runtime / "bin" / "harbor",
        capture_dir=captures,
        agent_counter=agent_counter,
        variant=variant,
    )
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))

    run = await _run_boundary_case(runner, captures)

    assert _agent_count(agent_counter) == 0
    assert run.handle.status is RunStatus.FAILED
    assert run.capture["status"] == "attach_failed"
    assert run.capture["variant_applied"] is True
