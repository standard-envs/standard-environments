"""Validate authored Compose before any Docker lane starts its task environment."""

import asyncio
import inspect
import os
from pathlib import Path
from typing import Any, Literal

from harbor.environments.base import EnvironmentOptions
from harbor.environments.docker.docker import DockerEnvironment

from ge_core.credential_channel import (
    SERVICE_CHANNEL_PATH_ENV,
    read_role_credential_channel,
)
from ge_core.harbor.compose_networks import (
    dedicated_verifier_phases,
    egress_controlled_phases,
    privileged_environment_unlocked,
    validate_compose_networks,
)

#: Set by a Batch VM's runner when the VM holds less than its task declares: the
#: trial containers' CPU and memory (MiB) limits, never above Harbor's own.
CONTAINER_CPUS_ENV = "GE_BATCH_CONTAINER_CPUS"
CONTAINER_MEMORY_ENV = "GE_BATCH_CONTAINER_MEMORY_MB"


def _lowered(value: int | None, name: str) -> int | None:
    """*value*, or the VM's limit in *name* when lower; no limit stays none."""
    raw = os.environ.get(name, "")
    limit = int(raw) if raw.isdigit() else 0
    return min(value, limit) if value is not None and limit > 0 else value


def task_environment_root(environment_dir: Path) -> tuple[Path, str]:
    """The task root and relative directory of the environment Harbor instantiates."""
    root = environment_dir.parent
    if environment_dir.parent.parent.name == "steps":
        root = environment_dir.parent.parent.parent
    return root, environment_dir.relative_to(root).as_posix()


def service_channel_env() -> dict[str, str]:
    """The run's service channel, from the owner-only file the supervisor names."""
    path = os.environ.get(SERVICE_CHANNEL_PATH_ENV)
    return dict(read_role_credential_channel(Path(path)).env) if path else {}


class GuardedDockerEnvironment(DockerEnvironment):
    """Apply one authored-Compose guard across plain, pinned and source-built Docker."""

    def __init__(
        self,
        *args: Any,
        enable_ssh: bool = False,
        requested_docker_stream: bool | None = None,
        **kwargs: Any,
    ) -> None:
        """Restore Docker's SSH request after the pinned factory's import check."""
        kwargs["enable_ssh"] = (
            enable_ssh if requested_docker_stream is None else requested_docker_stream
        )
        self._service_env = service_channel_env()
        super().__init__(*args, **kwargs)

    @classmethod
    def parse_options(
        cls, kwargs: dict[str, Any] | None = None
    ) -> EnvironmentOptions | None:
        """Docker's options check without the constructor arguments GE's classes declare
        (`enable_ssh`, `frozen_images`); Harbor's own names and options stay checked."""
        options = set(cls.options_model.model_fields) if cls.options_model else set()
        named = {
            parameter.name
            for klass in cls.__mro__
            if "__init__" in vars(klass) and klass.__module__.startswith("ge_core.")
            for parameter in inspect.signature(
                vars(klass)["__init__"]
            ).parameters.values()
            if parameter.kind
            in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY)
        } - options
        return super().parse_options(
            {name: value for name, value in (kwargs or {}).items() if name not in named}
        )

    def _resource_value(self, resource: Literal["cpu", "memory"]) -> int | None:
        """Harbor's CPU or memory value, lowered to what this VM holds; Harbor's Compose
        variables and its resources override both read it."""
        name = CONTAINER_CPUS_ENV if resource == "cpu" else CONTAINER_MEMORY_ENV
        return _lowered(super()._resource_value(resource), name)

    def _compose_env_vars(self, include_os_env: bool = True) -> dict[str, str]:
        """Harbor's Compose variables plus the judge names a task's file may use; a
        command Harbor runs in `main` takes `_persistent_env`, which lacks them."""
        # Review (PR 1303): Compose substitutes `${NAME}` anywhere in the file, also
        # `command` and `build.args`. Nothing refuses that (decided 2026-10-30): the
        # same task author's verifier already receives these values.
        return {**super()._compose_env_vars(include_os_env), **self._service_env}

    def _validate_task_compose(self) -> None:
        """Validate authored files using Harbor's resolved verifier definition."""
        root, role = task_environment_root(self.environment_dir)
        dedicated = role in dedicated_verifier_phases(root)
        # The task's declared policy as well as this runtime's: a host without the
        # firewall's kernel support must not make a restricted network count as public.
        privileged = privileged_environment_unlocked(
            root,
            role,
            egress_controlled=self._enable_egress_control
            or role in egress_controlled_phases(root),
        )
        loaded = {
            self._environment_docker_compose_path,
            *self.extra_docker_compose_paths,
        }
        for path in [
            self.environment_dir / "docker-compose.yaml",
            self.environment_dir / "docker-compose.yml",
            *self.extra_docker_compose_paths,
        ]:
            validate_compose_networks(
                path,
                egress_controlled=self._enable_egress_control and path in loaded,
                dedicated_verifier=dedicated,
                privileged_environment=privileged
                and path == self.environment_dir / "docker-compose.yaml",
            )

    async def start(self, force_build: bool) -> None:
        """Check task files before Harbor adds its trusted generated overlays."""
        await asyncio.to_thread(self._validate_task_compose)
        await super().start(force_build)
