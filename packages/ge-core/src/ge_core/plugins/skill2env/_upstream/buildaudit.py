# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# GE modification: reject terminal reward errors and preserve multiarch base selection.
# GE modification: retain validated mirrors and cap registry dependencies.

"""Host-owned base-image checks and Harbor Oracle/NOP acceptance."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any, Protocol

from harbor.job import Job
from harbor.models.job.config import DatasetConfig, JobConfig
from harbor.models.trial.config import AgentConfig, EnvironmentConfig

from ge_core.harbor.reward_errors import collect_reward_errors
from ge_core.layer_manifest import EXECUTABLE_MODE, REGULAR_MODE

from .task_config import validate_harbor_task_toml
from .validation import reward_max, reward_passes

_FROM = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?\s*$",
    re.IGNORECASE,
)
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
MAX_BASE_IMAGES = 16
APPROVED_REGISTRIES = {
    "docker.io",
    "ghcr.io",
    "mcr.microsoft.com",
    "public.ecr.aws",
    "quay.io",
}


class BuildAuditError(RuntimeError):
    """Raised when a candidate violates a deterministic host policy."""


class RegistryResolutionError(RuntimeError):
    """Raised after transient image resolution retries are exhausted."""


@dataclass
class BuildAuditReport:
    """Host acceptance outcome with exact task, image and Harbor reward evidence."""

    status: str
    reason_code: str | None = None
    errors: list[str] = field(default_factory=list)
    task_digest: str | None = None
    harbor_version: str | None = None
    base_image_digests: dict[str, str] = field(default_factory=dict)
    oracle_reward: dict[str, float | int] | None = None
    nop_reward: dict[str, float | int] | None = None

    @property
    def ok(self) -> bool:
        """Authorize publication only for the accepted audit status."""
        return self.status == "accepted"

    def to_dict(self) -> dict[str, Any]:
        """Serialize image pinning and Harbor acceptance evidence for private
        storage."""
        return asdict(self)


class TaskAuditor(Protocol):
    """Host boundary that admits task bytes using build and grading evidence."""

    def audit(self, task_dir: Path, *, audit_dir: Path) -> BuildAuditReport:
        """Audit candidate task bytes and persist evidence outside the public task
        tree."""
        ...


class TrialRunner(Protocol):
    """Harbor execution boundary used for Oracle and NOP acceptance trials."""

    def run(
        self, task_dir: Path, *, agent: str, jobs_dir: Path
    ) -> dict[str, float | int]:
        """Execute one Harbor agent and return its numeric reward dimensions."""
        ...


def external_base_images(dockerfile: str) -> list[str]:
    """Return static external FROM references, excluding scratch and prior stages."""
    from ge_core.harbor.image_sources import (
        ImageSourceError,
        _leading_flags,
        dockerfile_dependencies,
        dockerfile_frontend,
    )
    from ge_core.harbor.image_sources import (
        _dockerfile_instructions as source_instructions,
    )

    try:
        for instruction in source_instructions(dockerfile):
            parts = instruction.split(None, 1)
            command, body = parts[0], parts[1] if len(parts) > 1 else ""
            if command.upper() == "ONBUILD":
                nested = body.split(None, 1)
                command, body = nested[0], nested[1] if len(nested) > 1 else ""
            if command.upper() == "ADD":
                _check_add_sources(command + " " + body)
            if command.upper() == "RUN":
                for flag in _leading_flags(body):
                    if flag.startswith("--network") and flag != "--network=none":
                        raise BuildAuditError("RUN network overrides must be none")
                    if flag.startswith("--security") and flag != "--security=sandbox":
                        raise BuildAuditError(
                            "RUN security entitlements are not supported"
                        )
        if dockerfile_frontend(dockerfile) is not None:
            raise BuildAuditError("external Dockerfile frontends are not supported")
    except ImageSourceError as exc:
        raise BuildAuditError(str(exc)) from exc
    aliases: set[str] = set()
    bases: list[str] = []
    seen: set[str] = set()
    for line in _dockerfile_instructions(dockerfile):
        if not re.match(r"^\s*FROM\b", line, re.IGNORECASE):
            continue
        match = _FROM.match(line)
        if match is None:
            raise BuildAuditError(f"unsupported FROM instruction: {line.strip()}")
        reference, alias = match.group(1), match.group(2)
        if "$" in reference:
            raise BuildAuditError(f"non-static FROM cannot be audited: {line.strip()}")
        key = reference.casefold()
        if key != "scratch" and key not in aliases and reference not in seen:
            bases.append(reference)
            seen.add(reference)
        if alias:
            aliases.add(alias.casefold())
    try:
        dependencies = dockerfile_dependencies(dockerfile, {})
    except (ImageSourceError, ValueError) as exc:
        raise BuildAuditError(str(exc)) from exc
    for reference in dependencies:
        if reference not in seen:
            raise BuildAuditError(
                f"external image reference outside FROM is not supported: {reference}"
            )
    return bases


def _check_add_sources(instruction: str) -> None:
    """Refuse remote or expanded ADD sources; preserve flags and destinations."""
    from ge_core.harbor.image_sources import _raw_words

    parts = instruction.split(None, 1)
    words = list(_raw_words(parts[1] if len(parts) > 1 else ""))
    while words and words[0].startswith("--"):
        words.pop(0)
    try:
        operands = (
            json.loads(" ".join(words))
            if words and words[0].startswith("[")
            else shlex.split(" ".join(words))
        )
    except (ValueError, TypeError) as exc:
        raise BuildAuditError("unsupported ADD operands") from exc
    if (
        not isinstance(operands, list)
        or len(operands) < 2
        or any(not isinstance(word, str) for word in operands)
    ):
        raise BuildAuditError("ADD requires source and destination operands")
    if any(
        "$" in source or re.search(r"(?:https?://|git://|git@)", source)
        for source in operands[:-1]
    ):
        raise BuildAuditError(
            "remote or variable-expanded ADD sources are not supported"
        )


def _dockerfile_instructions(dockerfile: str) -> list[str]:
    """Return the same logical instructions used by digest rewriting."""
    return [text for text, _, _ in _dockerfile_instruction_spans(dockerfile)]


def _dockerfile_instruction_spans(dockerfile: str) -> list[tuple[str, int, int]]:
    """Locate logical instructions without treating heredoc file bodies as code."""
    from ge_core.harbor.image_sources import (
        _DIRECTIVE,
        _HEREDOC_WORD,
        _json_form,
        _raw_words,
    )

    instructions: list[tuple[str, int, int]] = []
    lines = iter(enumerate(dockerfile.lstrip("\ufeff").splitlines()))
    escape = "\\"
    directives = True
    seen_directives: set[str] = set()
    for start, raw_line in lines:
        line = raw_line.lstrip()
        directive = _DIRECTIVE.fullmatch(line) if directives else None
        if directive:
            key, value = directive[1].lower(), directive[2]
            if key in seen_directives:
                raise BuildAuditError(f"duplicate Dockerfile {key} directive")
            seen_directives.add(key)
            if key == "escape":
                escape = value
                if escape not in ("\\", "`"):
                    raise BuildAuditError("invalid Dockerfile escape directive")
            continue
        directives = False
        if not line or line.startswith("#"):
            continue
        end = start
        while line.rstrip().endswith(escape) and not line.rstrip().endswith(escape * 2):
            line = line.rstrip()[:-1]
            for consumed, continuation in lines:
                end = consumed
                if continuation.strip() and not continuation.lstrip().startswith("#"):
                    line += continuation
                    break
            else:
                raise BuildAuditError("unterminated Dockerfile continuation")
        instructions.append((line, start, end))
        parts = line.split(None, 1)
        command, body = parts[0].upper(), parts[1] if len(parts) > 1 else ""
        if command == "ONBUILD":
            nested = body.split(None, 1)
            if not nested:
                raise BuildAuditError("ONBUILD requires an instruction")
            command, body = nested[0].upper(), nested[1] if len(nested) > 1 else ""
        words = list(_raw_words(body))
        operands = list(words)
        while operands and operands[0].startswith("--"):
            operands.pop(0)
        if command in ("RUN", "COPY", "ADD") and not _json_form(operands):
            for word in words:
                match = _HEREDOC_WORD.fullmatch(word)
                if not match:
                    continue
                names = shlex.split(match[2])
                if len(names) != 1:
                    continue
                for _, content in lines:
                    if (content.lstrip("\t") if match[1] else content) == names[0]:
                        break
                else:
                    raise BuildAuditError("unterminated Dockerfile heredoc")
    return instructions


class HarborTrialRunner:
    """Execute one local task with a built-in Harbor agent."""

    def run(
        self,
        task_dir: Path,
        *,
        agent: str,
        jobs_dir: Path,
    ) -> dict[str, float | int]:
        """Return one complete Harbor grade, rejecting terminal verifier errors."""

        async def execute() -> dict[str, float | int]:
            """Read the result and its root or step error evidence from the job."""
            config = JobConfig(
                job_name=agent,
                jobs_dir=jobs_dir,
                n_attempts=1,
                n_concurrent_trials=1,
                quiet=True,
                agents=[AgentConfig(name=agent)],
                datasets=[
                    DatasetConfig(
                        path=task_dir.parent,
                        task_names=[task_dir.name],
                    )
                ],
                environment=EnvironmentConfig(
                    force_build=True,
                    delete=True,
                    kwargs={"extra_docker_compose": [overlay]},
                ),
            )
            job = await Job.create(config)
            result = await job.run()
            if len(result.trial_results) != 1:
                raise BuildAuditError(
                    f"Harbor {agent} produced {len(result.trial_results)} trials"
                )
            trial = result.trial_results[0]
            if trial.exception_info is not None:
                raise BuildAuditError(
                    f"Harbor {agent} failed: {trial.exception_info.exception_type}: "
                    f"{trial.exception_info.exception_message}"
                )
            if trial.verifier_result is None or trial.verifier_result.rewards is None:
                raise BuildAuditError(f"Harbor {agent} produced no verifier reward")
            reward_errors = collect_reward_errors(job.job_dir / trial.trial_name)
            if reward_errors:
                raise BuildAuditError(
                    f"Harbor {agent} produced terminal reward errors: "
                    + ", ".join(sorted(reward_errors))
                )
            return trial.verifier_result.rewards

        jobs_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="offline-build-", dir=jobs_dir
        ) as temporary:
            overlay = Path(temporary) / "compose.json"
            overlay.write_text(
                json.dumps({"services": {"main": {"build": {"network": "none"}}}})
            )
            return asyncio.run(execute())


class BuildAuditor:
    """Resolve public bases, then require Oracle pass and NOP fail in Harbor."""

    def __init__(
        self,
        *,
        trial_runner: TrialRunner | None = None,
        registry_attempts: int = 5,
        registry_timeout_sec: float = 120.0,
        retry_backoff_sec: float = 5.0,
        retry_max_backoff_sec: float = 120.0,
        nop_reward_threshold: float = 0.0,
    ):
        """Configure registry retries and the maximum accepted NOP dimension."""
        self.trial_runner = trial_runner or HarborTrialRunner()
        self.registry_attempts = registry_attempts
        self.registry_timeout_sec = registry_timeout_sec
        self.retry_backoff_sec = retry_backoff_sec
        self.retry_max_backoff_sec = retry_max_backoff_sec
        # Graded verifiers must not hand the pristine state free partial credit:
        # no NOP reward dimension may exceed this threshold.
        self.nop_reward_threshold = nop_reward_threshold
        # A batch shares one auditor across its workers. Cache only successfully
        # resolved immutable digests so repeated candidates do not exhaust the
        # registry while still requiring an initial authoritative resolution.
        self._base_image_cache: dict[str, str] = {}
        self._base_image_cache_lock = Lock()
        self._base_image_key_locks: dict[str, Lock] = {}

    def audit(self, task_dir: Path, *, audit_dir: Path) -> BuildAuditReport:
        """Pin solver and grader bases before requiring valid Oracle and NOP grades."""
        task_dir = task_dir.resolve()
        audit_dir.mkdir(parents=True, exist_ok=True)
        report = BuildAuditReport(
            status="rejected",
            task_digest=task_digest(task_dir),
            harbor_version=importlib.metadata.version("harbor"),
        )
        try:
            for role in ("environment", "tests"):
                for name in (
                    "docker-compose.yaml",
                    "docker-compose.yml",
                    "compose.yaml",
                    "compose.yml",
                ):
                    recipe = task_dir / role / name
                    if recipe.exists() or recipe.is_symlink():
                        raise BuildAuditError(
                            "task-authored Compose recipes are not supported"
                        )
            dockerfiles = [
                task_dir / role / "Dockerfile" for role in ("environment", "tests")
            ]
            bases = []
            for dockerfile in dockerfiles:
                role_bases = external_base_images(
                    dockerfile.read_text(encoding="utf-8")
                )
                self._check_base_policy(role_bases)
                bases.extend(role_bases)
            bases = list(dict.fromkeys(bases))
        except (BuildAuditError, OSError, UnicodeDecodeError) as exc:
            report.reason_code = "base_image_policy"
            report.errors.append(str(exc))
            return report

        try:
            report.base_image_digests = self._resolve_bases(bases)
        except BuildAuditError as exc:
            report.reason_code = "base_image_policy"
            report.errors.append(str(exc))
            return report
        except RegistryResolutionError as exc:
            report.status = "infra_failed"
            report.reason_code = "registry_unavailable"
            report.errors.append(str(exc))
            return report

        try:
            for dockerfile in dockerfiles:
                pin_dockerfile_digests(dockerfile, report.base_image_digests)
            record_task_base_image_pins(
                task_dir / "task.toml", report.base_image_digests
            )
            report.task_digest = task_digest(task_dir)
        except (
            BuildAuditError,
            OSError,
            UnicodeDecodeError,
            ValueError,
            TypeError,
        ) as exc:
            report.reason_code = "base_image_policy"
            report.errors.append(str(exc))
            return report

        try:
            report.oracle_reward = self.trial_runner.run(
                task_dir,
                agent="oracle",
                jobs_dir=audit_dir / "harbor",
            )
            if not reward_passes(report.oracle_reward):
                raise BuildAuditError("Harbor Oracle reward did not pass")
        except (BuildAuditError, OSError, RuntimeError, ValueError) as exc:
            report.reason_code = "oracle_failed"
            report.errors.append(str(exc))
            return report

        try:
            report.nop_reward = self.trial_runner.run(
                task_dir,
                agent="nop",
                jobs_dir=audit_dir / "harbor",
            )
            nop_max = reward_max(report.nop_reward)
            if nop_max > self.nop_reward_threshold:
                raise BuildAuditError(
                    f"Harbor NOP earned reward on pristine state "
                    f"(max {nop_max:g} > threshold {self.nop_reward_threshold:g})"
                )
        except (BuildAuditError, OSError, RuntimeError, ValueError) as exc:
            report.reason_code = "nop_failed"
            report.errors.append(str(exc))
            return report

        report.status = "accepted"
        report.reason_code = None
        return report

    @staticmethod
    def _check_base_policy(bases: Sequence[str]) -> None:
        """Refuse unapproved registries and generated task images before resolution."""
        if not bases:
            raise BuildAuditError("Dockerfile must use at least one public base image")
        for reference in bases:
            registry = _registry_for(reference)
            if registry not in APPROVED_REGISTRIES:
                raise BuildAuditError(
                    f"base image registry is not approved: {reference}"
                )
            lowered = reference.casefold()
            if "skill2env" in lowered or any(
                part.startswith("task_") for part in lowered.split("/")
            ):
                raise BuildAuditError(
                    f"local/generated base image is forbidden: {reference}"
                )

    def _resolve_bases(self, bases: Sequence[str]) -> dict[str, str]:
        """Resolve each key once without holding the shared lock across registry I/O."""
        if len(set(bases)) > MAX_BASE_IMAGES:
            raise BuildAuditError("candidate exceeds image dependency limit")
        resolved: dict[str, str] = {}
        for base in bases:
            cache_key = base
            with self._base_image_cache_lock:
                key_lock = self._base_image_key_locks.setdefault(cache_key, Lock())
            with key_lock:
                with self._base_image_cache_lock:
                    digest = self._base_image_cache.get(cache_key)
                if digest is None:
                    digest = self._resolve_base(base)
                    with self._base_image_cache_lock:
                        self._base_image_cache[cache_key] = digest
            resolved[base] = digest
        return resolved

    def _resolve_base(self, base: str) -> str:
        """Resolve tags or verify pinned OCI manifest bytes through Buildx."""
        last_error = "no output"
        pinned = base.rsplit("@", 1)[1] if "@" in base else None
        if pinned is not None and _DIGEST.fullmatch(pinned) is None:
            raise BuildAuditError("unsupported immutable base image pin")
        for attempt in range(1, self.registry_attempts + 1):
            try:
                with _anonymous_docker_environment() as env:
                    result = _docker(
                        ["buildx", "imagetools", "inspect", "--raw", base],
                        timeout=self.registry_timeout_sec,
                        env=env,
                    )
                    digest = (
                        _verified_pinned_digest(result.stdout or "", pinned)
                        if pinned
                        else _manifest_digest(result.stdout or "")
                    )
                    if result.returncode == 0 and digest is not None:
                        reference = base if pinned else f"{base}@{digest}"
                        configs = _docker(
                            [
                                "buildx",
                                "imagetools",
                                "inspect",
                                "--format",
                                "{{json .Image}}",
                                reference,
                            ],
                            timeout=self.registry_timeout_sec,
                            env=env,
                        )
                        if configs.returncode:
                            raise RegistryResolutionError(_tail(configs))
                        _check_inherited_build_triggers(configs.stdout or "")
                        return digest
                    if pinned and result.returncode == 0:
                        raise BuildAuditError(
                            "registry manifest bytes differ from the immutable pin"
                        )
                    last_error = _tail(result)
            except RegistryResolutionError as exc:
                last_error = str(exc)
            if attempt < self.registry_attempts:
                # Exponential backoff: Docker Hub's unauthenticated pull
                # limit needs far longer pauses than a linear ramp gives.
                time.sleep(
                    min(
                        self.retry_backoff_sec * (2 ** (attempt - 1)),
                        self.retry_max_backoff_sec,
                    )
                )
        raise RegistryResolutionError(
            f"registry resolution failed after "
            f"{self.registry_attempts} attempts for {base}: {last_error}"
        )


def _check_inherited_build_triggers(value: str) -> None:
    """Refuse inherited build instructions in every config of the pinned image."""
    try:
        images = json.loads(value)
    except json.JSONDecodeError as exc:
        raise RegistryResolutionError("base image configs are not JSON") from exc
    if not isinstance(images, dict) or not images:
        raise RegistryResolutionError("base image configs are unavailable")
    configs = [images] if "config" in images else list(images.values())
    for image in configs:
        if not isinstance(image, dict) or not isinstance(image.get("config"), dict):
            raise RegistryResolutionError("base image config has an invalid shape")
        if image["config"].get("OnBuild"):
            raise BuildAuditError("base image ONBUILD instructions are not supported")


def _verified_pinned_digest(value: str, expected: str) -> str | None:
    """Require registry manifest bytes to hash to the requested immutable pin."""
    if _DIGEST.fullmatch(expected) is None:
        return None
    digest = _manifest_digest(value)
    return digest if digest == expected else None


def _manifest_digest(value: str) -> str | None:
    """Hash raw schema-two manifest or index bytes without choosing a platform."""
    try:
        manifest = json.loads(value)
    except json.JSONDecodeError:
        return None
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 2:
        return None
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def pin_dockerfile_digests(path: Path, digests: dict[str, str]) -> None:
    """Rewrite external FROM references to include resolved content digests."""
    lines = path.read_text(encoding="utf-8").splitlines()
    aliases: set[str] = set()
    for line, start, end in _dockerfile_instruction_spans("\n".join(lines)):
        match = _FROM.match(line)
        if match is None:
            continue
        reference, alias = match.group(1), match.group(2)
        key = reference.casefold()
        if (
            key != "scratch"
            and key not in aliases
            and reference in digests
            and "@sha256:" not in reference
        ):
            image_start, image_end = match.span(1)
            # line is the joined logical instruction, not the first physical line.
            # Rewrite it before clearing consumed continuations to keep valid syntax.
            lines[start] = (
                line[:image_start]
                + f"{reference}@{digests[reference]}"
                + line[image_end:]
            )
            for index in range(start + 1, end + 1):
                lines[index] = ""
        if alias:
            aliases.add(alias.casefold())
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def record_task_base_image_pins(path: Path, digests: dict[str, str]) -> None:
    """Bind inspected, pinned dependencies to the retained GE source-build policy."""
    from ge_core.harbor.image_sources import inspect_image_sources
    from ge_core.harbor.source_approval import (
        approved_source_images,
        image_digest,
        normalized_image,
    )

    if not path.is_file():
        return
    config = validate_harbor_task_toml(path.read_text(encoding="utf-8"))
    metadata = dict(config.metadata or {})
    metadata["base_image_pins"] = dict(digests)
    sources = inspect_image_sources(path.parent)
    if sources is None:
        raise BuildAuditError("generated tasks require GE on_demand image policy")
    existing = (
        approved_source_images(path.parent, sources)
        if "source_images" in metadata["ge"]
        else {}
    )
    approvals = {}
    for reference in {*sources.base_images, *sources.external_images}:
        name, separator, digest = normalized_image(reference).partition("@")
        if not separator:
            digest = digests.get(reference, "")
            if not digest:
                raise BuildAuditError("generated task dependency has no audited digest")
        if name.rfind(":") > name.rfind("/"):
            name = name.rsplit(":", 1)[0]
        target = existing.get(reference, name + "@" + digest)
        if image_digest(target) != digest.removeprefix("sha256:"):
            raise BuildAuditError("source image differs from its audited approval")
        approvals[reference] = target
    metadata["ge"] = {**metadata["ge"], "source_images": approvals}
    updated = config.model_copy(update={"metadata": metadata})
    text = updated.model_dump_toml().rstrip() + "\n"
    validate_harbor_task_toml(text)
    path.write_text(text, encoding="utf-8")


def task_digest(task_dir: Path) -> str:
    """Hash a task tree deterministically, including paths and symlink targets."""
    digest = hashlib.sha256()
    root = task_dir.resolve()
    for path in sorted(
        root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()
    ):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            digest.update(f"L\0{relative}\0{os.readlink(path)}\0".encode())
        elif path.is_file():
            mode = EXECUTABLE_MODE if path.stat().st_mode & 0o111 else REGULAR_MODE
            digest.update(f"F\0{relative}\0{mode:o}\0".encode())
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
            digest.update(b"\0")
        elif path.is_dir():
            digest.update(f"D\0{relative}\0".encode())
    return digest.hexdigest()


@contextmanager
def _anonymous_docker_environment():
    """Isolate registry authentication while retaining trusted Buildx discovery."""
    operator = Path(os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker")))
    extra_dirs = []
    try:
        configured = json.loads((operator / "config.json").read_text())
        extra_dirs = configured.get("cliPluginsExtraDirs", [])
    except (OSError, ValueError, AttributeError):
        pass
    if not isinstance(extra_dirs, list):
        extra_dirs = []
    with tempfile.TemporaryDirectory(prefix="skill2env-public-registry-") as temporary:
        root = Path(temporary)
        plugin_dir = root / "cli-plugins"
        plugin_dir.mkdir()
        candidates = [Path(item) for item in extra_dirs if isinstance(item, str)]
        candidates.append(operator / "cli-plugins")
        for directory in candidates:
            plugin = directory / "docker-buildx"
            if plugin.is_file() and os.access(plugin, os.X_OK):
                (plugin_dir / "docker-buildx").symlink_to(plugin.resolve())
                break
        (root / "config.json").write_text("{}\n")
        env = dict(os.environ)
        for name in (
            "DOCKER_AUTH_CONFIG",
            "DOCKER_CONTEXT",
            "DOCKER_HOST",
            "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH",
        ):
            env.pop(name, None)
        env["DOCKER_CONFIG"] = str(root)
        yield env


def _registry_for(reference: str) -> str:
    """Infer the registry authority from an image reference or Docker Hub shorthand."""
    without_digest = reference.split("@", 1)[0]
    if "/" not in without_digest:
        return "docker.io"
    first = without_digest.split("/", 1)[0]
    if "." in first or ":" in first or first == "localhost":
        return first.casefold()
    return "docker.io"


def _docker(
    args: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a bounded Docker command and classify launch or timeout failures."""
    try:
        return subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise RegistryResolutionError(
            f"docker {args[0]} timed out after {timeout:g}s"
        ) from exc
    except OSError as exc:
        raise RegistryResolutionError(f"docker {args[0]} failed: {exc}") from exc


def _tail(result: subprocess.CompletedProcess[str], limit: int = 4000) -> str:
    """Return a bounded combined Docker diagnostic or its empty-output exit status."""
    value = ((result.stdout or "") + (result.stderr or "")).strip()
    return value[-limit:] or f"docker exited {result.returncode} without output"
