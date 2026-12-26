"""Validate authored Compose before any Docker lane starts its task environment, and
record what the start did beside the trial (`start_report`)."""

import asyncio
import json
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from harbor.constants import MAIN_SERVICE_NAME
from harbor.environments.base import EnvironmentOptions, ExecResult
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import HealthcheckConfig
from harbor.utils.env import is_bool_env_value, is_sensitive_env_key
from harbor.utils.redaction import scrub_file_text

from ge_cli_core.credential_channel import (
    SERVICE_CHANNEL_PATH_ENV,
    read_role_credential_channel,
)
from ge_core.harbor.compose_networks import (
    dedicated_verifier_phases,
    egress_controlled_phases,
    privileged_environment_unlocked,
    validate_compose_networks,
)
from ge_core.harbor.start_report import (
    RECORD_TIMEOUT_SEC,
    collect_hooks,
    compose_containers,
    not_started,
    output_lines,
    report_path,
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
        self._start_report: dict[str, Any] = {}
        super().__init__(*args, **kwargs)

    @classmethod
    def parse_options(
        cls, kwargs: dict[str, Any] | None = None
    ) -> EnvironmentOptions | None:
        """Docker's options from *kwargs*, dropping every key they do not declare, as
        0.25's constructor swallowed it, so no key a job carries refuses its start."""
        options = set(cls.options_model.model_fields) if cls.options_model else set()
        return super().parse_options(
            {name: value for name, value in (kwargs or {}).items() if name in options}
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
        with self._noted_start():
            await asyncio.to_thread(self._validate_task_compose)
            try:
                await super().start(force_build)
            except BaseException:
                # Before the teardown, also when Harbor cancels at its build limit.
                await self._note_containers()
                raise
            await self._note_containers()

    def _masked(self, text: str) -> str:
        """*text* without the judge's credentials, by Harbor's own rule for a log."""
        # Harbor's scrub at the trial's end reads this report as written, where a JSON
        # login is escaped and split over lines, so it no longer matches there.
        secrets = {
            value
            for name, value in self._service_env.items()
            if is_sensitive_env_key(name) and not is_bool_env_value(value)
        }
        ordered = sorted(secrets, key=len, reverse=True)
        return scrub_file_text(Path("output.log"), text, ordered)

    def _reason(self, error: BaseException) -> str:
        """*error*'s message, or its type when it has none."""
        return self._masked(str(error)) or type(error).__name__

    def _output(self, chunks: Iterable[str]) -> list[str]:
        """The whole of a command's output as the report's lines."""
        return output_lines([self._masked("".join(chunks))])

    @contextmanager
    def _noted_start(self) -> Iterator[None]:
        """Hold one whole start, its image builds included, so that one which fails
        with no container noted still leaves its row."""
        try:
            yield
        except BaseException as exc:
            if "containers" not in self._start_report:
                self._note(containers=[not_started(self._reason(exc))])
            raise

    async def run_healthcheck(
        self, healthcheck: HealthcheckConfig | None = None
    ) -> None:
        """Run the start-up step as Harbor does, noting whether it passed and, if not,
        its whole output, which Harbor drops."""
        if healthcheck is None and self.task_env_config.healthcheck is None:
            return
        # Review finding shown invalid: Harbor ends a trial at a failed step's
        # healthcheck (multi_step.py), so a later pass never replaces a failure.
        with self._kept_output() as lines:
            try:
                await super().run_healthcheck(healthcheck)
            except BaseException as exc:
                self._note(
                    startup={
                        "passed": False,
                        "error": self._reason(exc),
                        "log": self._output(lines),
                    }
                )
                raise
        self._note(startup={"passed": True, "error": None, "log": []})

    async def service_exec(
        self, command: str, *, service: str | None = None, **kwargs: Any
    ) -> ExecResult:
        """Run a service command as Harbor does, noting a collect hook's exit."""
        root, _ = task_environment_root(self.environment_dir)
        hook = (service or MAIN_SERVICE_NAME, command)
        if hook not in await asyncio.to_thread(collect_hooks, root / "task.toml"):
            return await super().service_exec(command, service=service, **kwargs)
        entry = {"service": hook[0], "command": command, "exit_code": None}
        with self._kept_output() as lines:
            try:
                result = await super().service_exec(command, service=service, **kwargs)
            except BaseException as exc:
                self._note_collector({**entry, "error": self._reason(exc)}, lines)
                raise
        self._note_collector(
            {**entry, "exit_code": result.return_code, "error": None}, lines
        )
        return result

    @contextmanager
    def _kept_output(self) -> Iterator[list[str]]:
        """Keep the output of the commands run inside, as it streams, so a command
        ended by its time limit still has it."""
        lines: list[str] = []

        async def keep(chunk: str, _stream: str) -> None:
            """Hold one line Harbor read from the command."""
            lines.append(chunk)

        with self.scoped_output_callback(keep):
            yield lines

    def _note_collector(self, entry: dict[str, Any], lines: list[str]) -> None:
        """Add one collect hook's outcome to the report."""
        done = self._start_report.get("collectors", [])
        self._note(collectors=[*done, {**entry, "log": self._output(lines)}])

    async def _note_containers(self) -> None:
        """One `ps` after a start, with the whole log of each service not up."""
        try:
            listed = await self._run_docker_compose_command(
                ["ps", "--all", "--format", "json"],
                check=False,
                timeout_sec=RECORD_TIMEOUT_SEC,
            )
            containers = compose_containers(listed.stdout or "")
            # Review (PR 4737), declined: no shared deadline over these reads, as no
            # measured or experienced hang asks for one (CLAUDE.md Code rule 12).
            for container in containers:
                if container["up"]:
                    continue
                try:
                    logs = await self._run_docker_compose_command(
                        [
                            "logs",
                            "--no-color",
                            "--no-log-prefix",
                            container["service"],
                        ],
                        check=False,
                        timeout_sec=RECORD_TIMEOUT_SEC,
                    )
                except Exception:
                    # A time limit raises despite `check=False`; the row stays.
                    self.logger.warning("could not read a log", exc_info=True)
                    continue
                container["log"] = self._output([logs.stdout or ""])
        except Exception:
            self.logger.warning("could not record the containers", exc_info=True)
            return
        if containers:
            self._note(containers=containers)

    def _note(self, **parts: Any) -> None:
        """Rewrite this environment's report; a failed write never fails the run."""
        trial_dir = self.trial_paths.trial_dir
        self._start_report.update(parts)
        try:
            report_path(trial_dir, self.session_id).write_text(
                json.dumps(self._start_report), encoding="utf-8"
            )
        except OSError:
            self.logger.warning("could not write the start report", exc_info=True)
