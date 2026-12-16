"""Offline image probe that withholds agent install hosts when the CLI is baked in."""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import inspect
import json
import re
import subprocess
import textwrap
import tomllib
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from harbor.agents.factory import AgentFactory
from harbor.agents.installed.base import BaseInstalledAgent
from harbor.environments.definition import (
    COMPOSE_FILE_NAME,
    should_upload_environment_dir,
    should_use_prebuilt_docker_image,
)
from harbor.environments.docker.docker_unix import UnixOps
from harbor.models.agent.name import AgentName
from harbor.models.task.config import NetworkMode, TaskConfig, TaskOS
from harbor.models.trial.config import AgentConfig

from ge_core.harbor.compose_networks import parse_bounded_compose
from ge_core.harbor.harness_releases import harness_release
from ge_core.harbor.image_sources import dockerfile_instructions
from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.harbor.team_environment import is_team_job_config

__all__ = [
    "PROBE_TIMEOUT_SECONDS",
    "BakedCliProbeResult",
    "probe_job_baked_clis",
    "supports_baked_cli_skip",
]

#: One-shot deadline for each offline `docker run` CLI version probe (no retry).
PROBE_TIMEOUT_SECONDS = 30
_NO_STDBUF_EXIT = 125
_PROBE_NAME_PREFIX = "ge-baked-cli-probe-"
_UNSAFE_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "NVM_DIR",
        "BASH_ENV",
        "ENV",
        "NODE_OPTIONS",
        "NODE_PATH",
        "SHELL",
        "CDPATH",
        "IFS",
    }
)
_UNSAFE_ENV_PREFIXES = ("LD_", "BASH_FUNC_")
_SAFE_COMPOSE_TOP_LEVEL_KEYS = frozenset(
    {"services", "volumes", "networks", "name", "version"}
)
_SAFE_COMPOSE_MAIN_KEYS = frozenset(
    {
        "container_name",
        "cpus",
        "depends_on",
        "deploy",
        "environment",
        "expose",
        "extra_hosts",
        "hostname",
        "image",
        "init",
        "labels",
        "logging",
        "mem_limit",
        "mem_reservation",
        "network_mode",
        "networks",
        "pids_limit",
        "ports",
        "restart",
        "shm_size",
        "stdin_open",
        "stop_grace_period",
        "stop_signal",
        "tty",
        "user",
    }
)
_PREBUILT_IMAGE_VAR = "${PREBUILT_IMAGE_NAME}"
_MAIN_IMAGE_VAR = "${MAIN_IMAGE_NAME}"
_FROM_RE = re.compile(
    r"^FROM\s+(?P<ref>[^-\s]\S*)(?:\s+AS\s+\S+)?\s*$",
    re.IGNORECASE,
)
_DOCKERFILE_DIRECTIVE_RE = re.compile(r"^#\s*(syntax|escape|check)\s*=", re.IGNORECASE)
_KNOWN_HARBOR_AGENTS = frozenset(AgentName.values())

ProbeRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True)
class BakedCliProbeResult:
    """Outcome of probing whether a job's restricted task images carry its CLIs."""

    omit_setup_hosts: bool
    probed_images: int
    reason: str


def _is_coreutils_ensure(stmt: ast.stmt) -> bool:
    """True when *stmt* only calls `ensure_system_dependencies(..., ('coreutils',))`."""
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Await):
        return False
    call = stmt.value.value
    if (
        not isinstance(call, ast.Call)
        or not isinstance(call.func, ast.Attribute)
        or call.func.attr != "ensure_system_dependencies"
        or not isinstance(call.func.value, ast.Name)
        or call.func.value.id != "self"
    ):
        return False
    if len(call.args) < 2:
        return False
    deps = call.args[1]
    if not isinstance(deps, (ast.Tuple, ast.List)):
        return False
    return [
        elt.value
        for elt in deps.elts
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
    ] == ["coreutils"] and len(deps.elts) == 1


def _is_logger_call(stmt: ast.stmt) -> bool:
    """Return True when *stmt* is a plain `self.logger.<level>(...)` call."""
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
        return False
    func = stmt.value.func
    return (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "logger"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "self"
    )


def _is_version_skip_guard(stmt: ast.stmt) -> bool:
    """True when *stmt* returns early on `is_requested_version_installed(...)`."""
    if not isinstance(stmt, ast.If) or stmt.orelse:
        return False
    if not isinstance(stmt.test, ast.Await):
        return False
    call = stmt.test.value
    if (
        not isinstance(call, ast.Call)
        or not isinstance(call.func, ast.Attribute)
        or call.func.attr != "is_requested_version_installed"
        or not isinstance(call.func.value, ast.Name)
        or call.func.value.id != "self"
    ):
        return False
    return bool(stmt.body) and isinstance(stmt.body[-1], ast.Return)


def _install_has_leading_skip_guard(cls: type[BaseInstalledAgent]) -> bool:
    """Inspect *cls.install* AST for an early return when the CLI is already present."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(cls.install)))
    except (OSError, TypeError, SyntaxError):
        return False
    if not tree.body or not isinstance(tree.body[0], ast.AsyncFunctionDef):
        return False
    body = list(tree.body[0].body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    for stmt in body:
        if _is_version_skip_guard(stmt):
            return True
        if _is_coreutils_ensure(stmt) or _is_logger_call(stmt):
            continue
        return False
    return False


def supports_baked_cli_skip(harness: str) -> bool:
    """Whether pinned Harbor's *harness* skips `install()` when the CLI is baked in."""
    if harness not in _KNOWN_HARBOR_AGENTS:
        return False
    return _registered_supports_baked_cli_skip(harness)


@cache
def _registered_supports_baked_cli_skip(harness: str) -> bool:
    """Memoized pinned-Harbor class fact for *harness* (no application data cached)."""
    import_path = AgentFactory._AGENT_MAP.get(AgentName(harness), "")
    module_name = import_path.partition(":")[0]
    if module_name:
        spec = importlib.util.find_spec(module_name)
        if spec is not None and spec.origin is not None:
            try:
                source = Path(spec.origin).read_text(encoding="utf-8")
            except OSError:
                source = ""
            if (
                not module_name.startswith("harbor.agents.installed.")
                and "BaseInstalledAgent" not in source
                and "harbor.agents.installed" not in source
            ):
                return False
            if (
                "def install" in source
                and "super().install" not in source
                and "is_requested_version_installed" not in source
            ):
                return False
    try:
        cls = AgentFactory.get_agent_class_from_config(AgentConfig(name=harness))
    except (ImportError, ValueError):
        return False
    if not issubclass(cls, BaseInstalledAgent):
        return False
    if cls.setup is not BaseInstalledAgent.setup:
        return False
    if cls.get_version_command is BaseInstalledAgent.get_version_command:
        return False
    return _install_has_leading_skip_guard(cls)


def _agent_version_check(
    harness: str,
    version: str | None,
    *,
    logs_dir: Path,
) -> tuple[str, Callable[[str], str]] | None:
    """Return Harbor's `(version_cmd, parse_version)` for *harness*, or None."""
    try:
        cls = AgentFactory.get_agent_class_from_config(AgentConfig(name=harness))
        if not issubclass(cls, BaseInstalledAgent):
            return None
        kwargs: dict[str, Any] = {"logs_dir": logs_dir, "model_name": None}
        if version is not None:
            kwargs["version"] = version
        agent = cls(**kwargs)
        version_cmd = agent.get_version_command()
    except Exception:
        return None
    if not version_cmd:
        return None
    return version_cmd, agent.parse_version


def _requested_version(agent: Mapping[str, Any]) -> str | None:
    """Extract the pinned CLI version kwarg from an admitted agent entry."""
    name = agent.get("name")
    kwargs = agent.get("kwargs")
    if not isinstance(name, str) or not isinstance(kwargs, Mapping):
        return None
    release = harness_release(name)
    key = release.version_kwarg if release is not None else "version"
    value = kwargs.get(key)
    return value if isinstance(value, str) and value else None


def _resolve_alias(image: str | None, frozen_aliases: Mapping[str, str]) -> str | None:
    """Map *image* through *frozen_aliases* when a pinned digest exists."""
    if not image:
        return None
    return frozen_aliases.get(image, image)


def _has_syntax_directive(text: str) -> bool:
    """True when *text* starts with a BuildKit `# syntax=` parser directive."""
    for line in text.lstrip("\ufeff").splitlines():
        stripped = line.lstrip()
        match = _DOCKERFILE_DIRECTIVE_RE.match(stripped)
        if match is None:
            return False
        if match.group(1).lower() == "syntax":
            return True
    return False


def _literal_single_from_image(
    dockerfile: Path, frozen_aliases: Mapping[str, str]
) -> str | None:
    """Return the image ref iff *dockerfile* is solely a plain `FROM <ref>` line."""
    try:
        text = dockerfile.read_text(encoding="utf-8")
        if _has_syntax_directive(text):
            return None
        instructions = list(dockerfile_instructions(text))
    except (OSError, UnicodeError, ValueError):
        return None
    if len(instructions) != 1:
        return None
    match = _FROM_RE.match(instructions[0].strip())
    if match is None:
        return None
    ref = match.group("ref")
    if ref.lower() == "scratch" or "$" in ref:
        return None
    return _resolve_alias(ref, frozen_aliases)


def _image_has_no_onbuild(image: str, *, run: ProbeRunner) -> bool:
    """True iff local `docker image inspect` confirms *image* has no ONBUILD."""
    cmd = ["docker", "image", "inspect", "--format", "{{json .Config.OnBuild}}", image]
    try:
        result = run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
            env=docker_client_environment(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    try:
        triggers = json.loads(result.stdout.strip())
    except ValueError:
        return False
    return triggers is None or (isinstance(triggers, list) and not triggers)


def _is_unsafe_env_key(key: str) -> bool:
    """True when *key* can alter Bash startup, binary lookup, or dynamic loading."""
    return key in _UNSAFE_ENV_KEYS or key.startswith(_UNSAFE_ENV_PREFIXES)


def _env_mapping_sets_unsafe_key(raw_env: Any) -> bool:
    """True when a mapping-shaped env config is malformed or sets an unsafe key."""
    if raw_env is None:
        return False
    if not isinstance(raw_env, Mapping):
        return True
    for key in raw_env:
        if not isinstance(key, str):
            return True
        name = key.strip()
        if not name or "$" in name or _is_unsafe_env_key(name):
            return True
    return False


def _compose_env_sets_unsafe_key(raw_env: Any) -> bool:
    """True if Compose `environment` alters shell startup, PATH, HOME, or loaders."""
    if raw_env is None:
        return False
    if isinstance(raw_env, Mapping):
        return _env_mapping_sets_unsafe_key(raw_env)
    if isinstance(raw_env, list):
        for entry in raw_env:
            if not isinstance(entry, str):
                return True
            key = entry.partition("=")[0].strip()
            if not key or "$" in key or _is_unsafe_env_key(key):
                return True
        return False
    return True


def _normalize_user(user: str | int | None) -> str | None:
    """Normalize a non-empty Harbor user value to a string, or None."""
    if user is None or isinstance(user, bool):
        return None
    text = str(user).strip()
    return text or None


def _apply_compose_overrides(
    env_dir: Path,
    image: str | None,
    frozen_aliases: Mapping[str, str],
    *,
    allow_image_override: bool,
    inherited_image_var: str | None,
) -> tuple[bool, str | None, str | None]:
    """Check `docker-compose.yaml` against an allowlist; return `(ok, image, user)`."""
    compose_path = env_dir / COMPOSE_FILE_NAME
    if not compose_path.is_file():
        return True, image, None
    if (env_dir / ".env").exists():
        return False, None, None
    try:
        _tagged, doc = parse_bounded_compose(
            compose_path.read_text(encoding="utf-8"), name=str(compose_path)
        )
    except (OSError, UnicodeError, ValueError):
        return False, None, None
    if not set(doc).issubset(_SAFE_COMPOSE_TOP_LEVEL_KEYS):
        return False, None, None
    if "services" not in doc:
        return True, image, None
    services = doc["services"]
    if not isinstance(services, Mapping):
        return False, None, None
    if "main" not in services:
        return True, image, None
    main = services["main"]
    if not isinstance(main, Mapping):
        return False, None, None
    if not set(main).issubset(_SAFE_COMPOSE_MAIN_KEYS):
        return False, None, None
    if "environment" in main and _compose_env_sets_unsafe_key(main["environment"]):
        return False, None, None
    if "image" in main:
        raw_image = main["image"]
        if not isinstance(raw_image, str):
            return False, None, None
        if inherited_image_var is None or raw_image != inherited_image_var:
            if not allow_image_override or "$" in raw_image or not raw_image.strip():
                return False, None, None
            image = _resolve_alias(raw_image.strip(), frozen_aliases)
    compose_user: str | None = None
    if "user" in main:
        raw_user = main["user"]
        if isinstance(raw_user, bool) or not isinstance(raw_user, (str, int)):
            return False, None, None
        text = str(raw_user).strip()
        if not text or "$" in text:
            return False, None, None
        compose_user = text
    return True, image, compose_user


def _task_probe_targets(
    config: Mapping[str, Any],
    *,
    frozen_aliases: Mapping[str, str],
) -> tuple[list[tuple[str, str | None]] | None, set[str], str]:
    """Resolve `(image, user)` pairs and Dockerfile parents for restricted tasks."""
    if config.get("datasets"):
        return None, set(), "dataset tasks are not local paths"
    tasks = config.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return None, set(), "no local tasks in job config"
    env_cfg = config.get("environment")
    if not isinstance(env_cfg, Mapping):
        env_cfg = {}
    force_build = bool(env_cfg.get("force_build", False))
    if env_cfg.get("mounts"):
        return None, set(), "environment mounts configured"
    if env_cfg.get("extra_docker_compose"):
        return None, set(), "extra docker compose paths configured"
    env_kwargs = env_cfg.get("kwargs")
    if isinstance(env_kwargs, Mapping) and env_kwargs.get("extra_docker_compose_paths"):
        return None, set(), "extra docker compose paths configured"
    if _env_mapping_sets_unsafe_key(env_cfg.get("env")):
        return (
            None,
            set(),
            "job environment overrides shell startup, PATH, HOME, or loader",
        )

    targets: list[tuple[str, str | None]] = []
    dockerfile_images: set[str] = set()
    restricted_count = 0
    for entry in tasks:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("path"), str):
            return None, set(), "task entry has no local path"
        task_dir = Path(entry["path"])
        task_toml = task_dir / "task.toml"
        if not task_toml.is_file():
            return None, set(), f"missing task.toml under {task_dir}"
        try:
            raw = tomllib.loads(task_toml.read_text(encoding="utf-8"))
            task_cfg = TaskConfig.model_validate(raw)
        except (OSError, UnicodeError, ValueError):
            return None, set(), f"unreadable task.toml under {task_dir}"
        if task_cfg.environment.network_mode == NetworkMode.PUBLIC:
            continue
        restricted_count += 1
        if task_cfg.environment.os != TaskOS.LINUX:
            return None, set(), "non-Linux task environment"
        if _env_mapping_sets_unsafe_key(task_cfg.environment.env):
            return (
                None,
                set(),
                "task environment overrides shell startup, PATH, HOME, or loader",
            )
        env_dir = task_dir / "environment"
        from_dockerfile = False
        if should_use_prebuilt_docker_image(
            env_dir,
            docker_image=task_cfg.environment.docker_image,
            force_build=force_build,
        ):
            if should_upload_environment_dir(
                env_dir, docker_image=task_cfg.environment.docker_image
            ):
                return (
                    None,
                    set(),
                    f"prebuilt task uploads environment directory for {task_dir.name}",
                )
            image = _resolve_alias(task_cfg.environment.docker_image, frozen_aliases)
            allow_image_override = True
            inherited_image_var: str | None = _PREBUILT_IMAGE_VAR
        elif (env_dir / "Dockerfile").is_file():
            image = _literal_single_from_image(env_dir / "Dockerfile", frozen_aliases)
            if image is None:
                return None, set(), f"non-literal Dockerfile build for {task_dir.name}"
            allow_image_override = False
            inherited_image_var = _MAIN_IMAGE_VAR
            from_dockerfile = True
        else:
            return (
                None,
                set(),
                f"no prebuilt image or Dockerfile for {task_dir.name}",
            )
        compose_ok, image, compose_user = _apply_compose_overrides(
            env_dir,
            image,
            frozen_aliases,
            allow_image_override=allow_image_override,
            inherited_image_var=inherited_image_var,
        )
        if not compose_ok or not image:
            return None, set(), f"unresolvable image for {task_dir.name}"
        if from_dockerfile:
            dockerfile_images.add(image)
        base_user = _normalize_user(task_cfg.agent.user) or compose_user
        users: list[str | None] = [base_user]
        for step in task_cfg.steps or ():
            step_user = _normalize_user(step.agent.user) or base_user
            if step_user not in users:
                users.append(step_user)
        for user in users:
            targets.append((image, user))
    if restricted_count == 0:
        return None, set(), "all tasks use public network mode"
    return list(dict.fromkeys(targets)), dockerfile_images, "ok"


def _force_remove_container(container_name: str, *, run: ProbeRunner) -> None:
    """Best-effort kill and removal of a timed-out or interrupted probe container."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        run(
            ["docker", "rm", "--force", container_name],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
            env=docker_client_environment(),
        )


def _probe_single(
    *,
    image: str,
    user: str | None,
    version_cmd: str,
    parse_version: Callable[[str], str],
    requested_version: str | None,
    run: ProbeRunner,
) -> bool:
    """Run one offline `--pull=never --network=none` check for stdbuf and the CLI."""
    wrapped = (
        f"command -v stdbuf >/dev/null 2>&1 || exit {_NO_STDBUF_EXIT}; {version_cmd}"
    )
    shell_args = UnixOps.exec_shell_args(wrapped)
    container_name = f"{_PROBE_NAME_PREFIX}{uuid.uuid4().hex}"
    cmd = [
        "docker",
        "run",
        "--rm",
        "--name",
        container_name,
        "--pull=never",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
    ]
    if user is not None:
        cmd.extend(["--user", user])
    cmd.extend(["--entrypoint", shell_args[0], image, *shell_args[1:]])
    completed = False
    try:
        result = run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
            env=docker_client_environment(),
        )
        completed = True
    except FileNotFoundError:
        completed = True
        return False
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        if not completed:
            _force_remove_container(container_name, run=run)
    if result.returncode != 0 or not result.stdout:
        return False
    try:
        installed = parse_version(result.stdout)
    except Exception:
        return False
    if not installed:
        return False
    return requested_version is None or installed == requested_version


def probe_job_baked_clis(
    rendered_config: Mapping[str, Any],
    *,
    frozen_aliases: Mapping[str, str],
    source_image_builds: bool,
    logs_dir: Path,
    run: ProbeRunner | None = None,
) -> BakedCliProbeResult:
    """Whether setup hosts can be withheld because every active CLI is baked in."""
    if source_image_builds:
        return BakedCliProbeResult(False, 0, "source image builds run inside Harbor")
    if is_team_job_config(rendered_config):
        return BakedCliProbeResult(False, 0, "team-agent job")
    if rendered_config.get("user_agent"):
        return BakedCliProbeResult(False, 0, "user_agent configured")

    agents = rendered_config.get("agents")
    if not isinstance(agents, list) or not agents:
        return BakedCliProbeResult(False, 0, "no agents configured")
    active_agents = [
        agent
        for agent in agents
        if isinstance(agent, Mapping)
        and isinstance(agent.get("name"), str)
        and agent["name"] not in {"oracle", "nop"}
    ]
    if not active_agents:
        return BakedCliProbeResult(False, 0, "no installable agents")

    checks: list[tuple[str, str | None, str, Callable[[str], str]]] = []
    for agent in active_agents:
        harness = str(agent["name"])
        if _env_mapping_sets_unsafe_key(agent.get("env")):
            return BakedCliProbeResult(
                False,
                0,
                f"agent {harness} overrides shell startup, PATH, HOME, or loader",
            )
        if not supports_baked_cli_skip(harness):
            return BakedCliProbeResult(
                False, 0, f"harness {harness} has no baked-CLI skip check"
            )
        version = _requested_version(agent)
        spec = _agent_version_check(harness, version, logs_dir=logs_dir)
        if spec is None:
            return BakedCliProbeResult(
                False, 0, f"harness {harness} provides no version command"
            )
        checks.append((harness, version, spec[0], spec[1]))

    targets, dockerfile_images, target_reason = _task_probe_targets(
        rendered_config, frozen_aliases=frozen_aliases
    )
    if targets is None:
        return BakedCliProbeResult(False, 0, target_reason)

    exec_run = subprocess.run if run is None else run
    for image in sorted(dockerfile_images):
        if not _image_has_no_onbuild(image, run=exec_run):
            return BakedCliProbeResult(
                False,
                0,
                f"Dockerfile parent {image} has ONBUILD triggers or failed inspect",
            )

    probed_images: set[str] = set()
    cache_results: dict[tuple[str, str | None, str, str | None], bool] = {}
    for image, user in targets:
        probed_images.add(image)
        for harness, version, version_cmd, parse_version in checks:
            key = (image, user, harness, version)
            passed = cache_results.get(key)
            if passed is None:
                passed = _probe_single(
                    image=image,
                    user=user,
                    version_cmd=version_cmd,
                    parse_version=parse_version,
                    requested_version=version,
                    run=exec_run,
                )
                cache_results[key] = passed
            if not passed:
                return BakedCliProbeResult(
                    False,
                    len(probed_images),
                    f"{harness} not proven baked in {image}",
                )

    harnesses = ", ".join(sorted({harness for harness, _, _, _ in checks}))
    return BakedCliProbeResult(
        True,
        len(probed_images),
        f"{len(probed_images)} image(s) carry {harnesses}",
    )
