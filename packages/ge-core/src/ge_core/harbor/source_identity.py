"""Canonical source identity for direct Harbor agent bindings."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from importlib import resources
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from ge_cli_core.harbor.pin import (
    PinUnreadable,
    harbor_pin,
    installed_harbor_commit,
    pinned_harbor_version,
)

if TYPE_CHECKING:
    from harbor.agents.base import BaseAgent
    from harbor.models.agent.context import AgentContext

    from ge_core.harbor.custom_agents import CustomAgentBinding

SOURCE_COMMAND = "ge registry refresh-harnesses"
# Review finding shown invalid: editing this tuple needs no schema_version bump.
# The hashes move anyway, and current_harness_registry treats a row whose
# source_sha256 differs as stale, so the API rebuilds the snapshot on next read.
_COMMON_SOURCE_PATHS = (
    "harbor/source_identity.py",
    "harbor/custom_agent_loader.py",
    "harbor/import_environment.py",
    "harbor/pin.py",
    "benchmark_agents/model.py",
    "benchmark_agents/port_keys.py",
    "benchmark_agents/artifacts.py",
    "scrubber.py",
    "linear_shapes.py",
    "sensitive-key-policy.json",
)
_DECLARATION_SOURCE_PATH = "harbor/custom_agents.py"
_INVALID_SOURCE_PATH = "custom agent source path is invalid"
_DIRECT_PORT_SOURCE_KEY = "direct_port_source"
_DIRECT_PORT_SOURCE_ERROR = "Direct port source verification failed"


class DirectPortSourceError(RuntimeError):
    """A direct agent's source could not be captured or reverified."""


@dataclass(frozen=True)
class DirectPortSourceCapture:
    agent_class: type[BaseAgent]
    harness_source_sha256: str
    harbor_source_pairs: tuple[tuple[str, str | None], ...]


def _current_harbor_source_pairs() -> tuple[tuple[str, str | None], ...]:
    pin = harbor_pin()
    source = current_harbor_source()
    if pin.kind == "git" and (
        source["installed_harbor_commit"] is None
        or source["installed_harbor_commit"] != pin.commit
    ):
        raise ValueError(_DIRECT_PORT_SOURCE_ERROR)
    if pin.kind == "version" and (
        source["harbor_version"] is None or source["harbor_version"] != pin.version
    ):
        raise ValueError(_DIRECT_PORT_SOURCE_ERROR)
    return tuple(sorted(source.items()))


def current_harbor_source() -> dict[str, str | None]:
    return {
        "command": SOURCE_COMMAND,
        "harbor_pin": harbor_pin().identity,
        "harbor_version": pinned_harbor_version(),
        "installed_harbor_commit": installed_harbor_commit(),
    }


def _resolved_source_path(roots: tuple[Path, ...], declared: str) -> Path:
    """The file `declared` names under the first root holding it; ge-cli-core keeps each
    moved file's package-relative path, so the closure's keys and hashes do not move."""
    if not isinstance(declared, str) or not declared or "\\" in declared:
        raise ValueError(_INVALID_SOURCE_PATH)
    relative = PurePosixPath(declared)
    if (
        relative.is_absolute()
        or relative.as_posix() != declared
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise ValueError(_INVALID_SOURCE_PATH)
    for root in roots:
        try:
            resolved = root.joinpath(*relative.parts).resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError(_INVALID_SOURCE_PATH)
        return resolved
    raise ValueError(_INVALID_SOURCE_PATH)


def package_roots(source_root: Path | None = None) -> tuple[Path, ...]:
    """Our package roots in lookup order: ge_core's, or `source_root` in its place, then
    ge-cli-core's; every reader of first-party files by path takes them from here."""
    return (
        source_root.resolve()
        if source_root is not None
        else Path(__file__).resolve().parents[1],
        Path(str(resources.files("ge_cli_core"))).resolve(),
    )


def custom_agent_source_files(paths: list[str]) -> dict[str, bytes]:
    """Read closure files from the roots their hash reads, for the adapter viewer."""
    roots = package_roots()
    return {path: _resolved_source_path(roots, path).read_bytes() for path in paths}


def custom_agent_source_paths(binding: CustomAgentBinding) -> tuple[str, ...]:
    """Return the canonical behavior closure, keeping direct entrypoints first."""
    declared_paths = binding.direct_source_paths
    if _DECLARATION_SOURCE_PATH in declared_paths or len(set(declared_paths)) != len(
        declared_paths
    ):
        raise ValueError(_INVALID_SOURCE_PATH)
    return tuple(dict.fromkeys((*declared_paths, *_COMMON_SOURCE_PATHS)))


def custom_agent_source_sha256(
    binding: CustomAgentBinding, *, source_root: Path | None = None
) -> str:
    """Hash the explicit package-owned behavior closure for one binding."""
    roots = package_roots(source_root)
    source_paths = sorted(custom_agent_source_paths(binding))
    files = {
        relative: hashlib.sha256(
            _resolved_source_path(roots, relative).read_bytes()
        ).hexdigest()
        for relative in source_paths
    }
    declaration = {
        "schema_version": 4,
        "name": binding.name,
        "import_path": binding.import_path,
        "upstream_revision": binding.upstream_revision,
        "model_api_operation": binding.model_api_operation,
        "gateway_protocol": binding.gateway_protocol.value,
        "gateway_channel": binding.gateway_channel.as_mapping(),
        "admission_blocker": binding.admission_blocker,
        "routing_symbol": binding.routing_symbol,
        "run_sampling_fields": list(binding.run_sampling_fields),
        "files": files,
    }
    payload = json.dumps(declaration, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _replace_direct_port_source(
    context: AgentContext,
    capture: DirectPortSourceCapture | None,
    *,
    finalized: bool = False,
) -> None:
    metadata = dict(context.metadata or {})
    metadata.pop(_DIRECT_PORT_SOURCE_KEY, None)
    if capture is not None:
        metadata[_DIRECT_PORT_SOURCE_KEY] = {
            "schema_version": 1,
            "harness_source_sha256": capture.harness_source_sha256,
            "harbor_source": dict(capture.harbor_source_pairs),
            "finalized": finalized,
        }
    context.metadata = metadata


def begin_direct_port_source(
    agent_class: type[BaseAgent], context: AgentContext
) -> DirectPortSourceCapture | None:
    """Capture fresh source facts before a registered direct agent acts."""
    from ge_core.harbor.custom_agent_loader import (
        custom_agent_binding,
        load_custom_agent_class,
    )

    _replace_direct_port_source(context, None)
    try:
        binding = custom_agent_binding(agent_class.name())
        if binding is None:
            return None
        if load_custom_agent_class(binding) is not agent_class:
            raise ValueError(_DIRECT_PORT_SOURCE_ERROR)
        capture = DirectPortSourceCapture(
            agent_class=agent_class,
            harness_source_sha256=custom_agent_source_sha256(binding),
            harbor_source_pairs=_current_harbor_source_pairs(),
        )
    except (OSError, ValueError, PinUnreadable):
        raise DirectPortSourceError(_DIRECT_PORT_SOURCE_ERROR) from None
    _replace_direct_port_source(context, capture)
    return capture


def finish_direct_port_source(
    capture: DirectPortSourceCapture | None,
    context: AgentContext,
    *,
    primary_error: BaseException | None = None,
) -> None:
    """Recheck captured source facts after a direct agent has finished."""
    from ge_core.harbor.custom_agent_loader import (
        custom_agent_binding,
        load_custom_agent_class,
    )

    _replace_direct_port_source(context, capture)
    if capture is None:
        return

    try:
        binding = custom_agent_binding(capture.agent_class.name())
        if (
            binding is None
            or load_custom_agent_class(binding) is not capture.agent_class
        ):
            raise ValueError(_DIRECT_PORT_SOURCE_ERROR)
        if custom_agent_source_sha256(binding) != capture.harness_source_sha256:
            raise ValueError(_DIRECT_PORT_SOURCE_ERROR)
        if _current_harbor_source_pairs() != capture.harbor_source_pairs:
            raise ValueError(_DIRECT_PORT_SOURCE_ERROR)
    except (OSError, ValueError, PinUnreadable):
        if primary_error is not None:
            primary_error.add_note(_DIRECT_PORT_SOURCE_ERROR)
            return
        raise DirectPortSourceError(_DIRECT_PORT_SOURCE_ERROR) from None

    if primary_error is None:
        _replace_direct_port_source(context, capture, finalized=True)


__all__ = [
    "DirectPortSourceCapture",
    "DirectPortSourceError",
    "SOURCE_COMMAND",
    "begin_direct_port_source",
    "current_harbor_source",
    "custom_agent_source_files",
    "custom_agent_source_paths",
    "custom_agent_source_sha256",
    "finish_direct_port_source",
    "package_roots",
]
