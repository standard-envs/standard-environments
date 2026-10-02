"""Keep task-authored Compose off host networks, namespaces, and bind mounts."""

import re
from dataclasses import dataclass
from typing import Any

import yaml

from ge_core.task_tree import TaskPath


@dataclass(frozen=True, eq=False)
class _ComposeTag:
    value: Any
    reset: bool


class _ComposeLoader(yaml.SafeLoader):
    pass


def _compose_tag(loader: yaml.SafeLoader, node: yaml.Node) -> _ComposeTag:
    if isinstance(node, yaml.MappingNode):
        value = loader.construct_mapping(node, deep=True)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        assert isinstance(node, yaml.ScalarNode)
        tag = loader.resolve(yaml.ScalarNode, node.value, (node.style is None, False))
        value = loader.construct_object(yaml.ScalarNode(tag, node.value), deep=True)
    return _ComposeTag(value, reset=node.tag == "!reset")


for _tag in ("!reset", "!override"):
    _ComposeLoader.add_constructor(_tag, _compose_tag)


def _plain(value: Any, *, apply_resets: bool) -> Any:
    active: set[int] = set()
    memo: dict[tuple[int, bool], Any] = {}

    def visit(item: Any, resets: bool) -> Any:
        if not isinstance(item, (_ComposeTag, dict, list)):
            return item
        identity, key = id(item), (id(item), resets)
        if identity in active or len(active) >= 128:
            raise ValueError("task Compose aliases must be acyclic and bounded")
        if key in memo:
            return memo[key]
        active.add(identity)
        try:
            result: Any
            if isinstance(item, _ComposeTag):
                result = None if resets and item.reset else visit(item.value, resets)
            elif isinstance(item, dict):
                result = {}
                for name, child in item.items():
                    plain_name = visit(name, False)
                    if isinstance(plain_name, (dict, list)):
                        raise ValueError("task Compose keys must be scalar")
                    if not (resets and isinstance(child, _ComposeTag) and child.reset):
                        result[plain_name] = visit(child, resets)
            else:
                result = [visit(child, resets) for child in item]
        finally:
            active.remove(identity)
        memo[key] = result
        return result

    return visit(value, apply_resets)


# 456: what a task may set, from a census of every admitted task's Compose file.
# A key that is no row here is refused, so a new host-control option is closed.
_TOP_LEVEL_KEYS = frozenset({"services", "volumes", "networks", "name", "version"})
_SERVICE_KEYS = frozenset(
    {
        "build", "command", "container_name", "cpus", "depends_on", "deploy",
        "entrypoint",
        "env_file", "environment", "expose", "healthcheck", "hostname", "image",
        "init", "labels", "mem_limit", "mem_reservation", "networks", "pids_limit",
        "platform", "ports", "pull_policy", "restart",
        "shm_size", "stdin_open", "stop_grace_period", "stop_signal", "tmpfs", "tty",
        "user", "volumes", "working_dir",
    }
)  # fmt: skip
_BUILD_KEYS = frozenset({"context", "dockerfile", "args", "target"})
_RESOURCE_KEYS = frozenset({"cpus", "memory", "pids"})

_VARIABLE_OR_COLON = re.compile(r"\$\{[^{}]*\}|:")
#: Log and artifact folders the platform mounts by variable; a whole source only.
_PLATFORM_PATHS = re.compile(
    r"^\$\{HOST_(?:AGENT_LOGS|VERIFIER_LOGS|ARTIFACTS)_PATH\}$"
)
# Harbor substitutes this to the task's own environment directory before
# `docker compose` runs, so a source under it can never reach outside the task.
_CONTEXT_DIR = re.compile(r"^\$\{CONTEXT_DIR(?::?-[^}]*)?\}(?=/|$)")


def _bind_source(entry: Any) -> str | None:
    """Return a volumes entry's host-side source, or None if it isn't a bind mount."""
    source: str | None
    if isinstance(entry, str):
        # The first colon outside `${...}`: real sources read `${CONTEXT_DIR:-.}/data`.
        spans = _VARIABLE_OR_COLON.finditer(entry)
        split = next((span for span in spans if span.group() == ":"), None)
        if split is None:
            return None  # single-path short syntax names an anonymous volume
        source = entry[: split.start()]
    elif isinstance(entry, dict):
        # `type` is the task's word, so the source decides, as in the short syntax.
        source = entry.get("source")
        if not isinstance(source, str):
            return None
    else:
        return None
    # No separator, variable, dot or tilde: a named volume reference.
    named = "/" not in source and "$" not in source
    return None if named and not source.startswith((".", "~")) else source


def _escapes_task_directory(source: str, directory: TaskPath) -> bool:
    """Whether a Compose bind source reaches outside *directory*."""
    if _PLATFORM_PATHS.fullmatch(source):
        return False
    match = _CONTEXT_DIR.match(source)
    relative = source[match.end() :] if match else source
    if "$" in relative:
        return True  # an unresolved substitution we cannot prove stays inside
    if match is None and (relative.startswith("/") or relative.startswith("~")):
        return True  # an absolute host path or the host user's home directory
    candidate = (directory / relative.lstrip("/")).resolve()
    return not candidate.is_relative_to(directory.resolve())


def _refuse(what: str) -> ValueError:
    return ValueError(f"task Compose {what}")


def _listed(value: Any) -> list[Any]:
    """A Compose field that takes one item or a list of them, as a list."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _paths_in(service: dict[str, Any]) -> list[tuple[str, str]]:
    """Every host-side path a service names outside `volumes`: env files and builds."""
    found: list[tuple[str, str]] = []
    for item in _listed(service.get("env_file")):
        value = item.get("path") if isinstance(item, dict) else item
        found.append(("env_file", str(value)))
    build = service.get("build")
    if isinstance(build, str):
        found.append(("build", build))
    elif isinstance(build, dict):
        context = str(build.get("context", "."))
        found.append(("build", context))
        # Compose reads a Dockerfile relative to its context, or at an absolute path.
        dockerfile = str(build.get("dockerfile", ""))
        rooted = dockerfile.startswith(("/", "~", "$"))
        found.append(("build", dockerfile if rooted else f"{context}/{dockerfile}"))
    return found


def _check_service_shape(name: str, service: dict[str, Any]) -> None:
    for key in service:
        if key not in _SERVICE_KEYS and not str(key).startswith("x-"):
            raise _refuse(f"key {key!r} on service {name!r} is not permitted")
    build = service.get("build")
    if isinstance(build, dict) and not set(build) <= _BUILD_KEYS:
        raise _refuse(f"build on service {name!r} may set only {sorted(_BUILD_KEYS)}")
    deploy = service.get("deploy")
    if deploy is None:
        return
    resources = deploy.get("resources") if isinstance(deploy, dict) else None
    sized = isinstance(resources, dict) and all(
        isinstance(block, dict) and set(block) <= _RESOURCE_KEYS
        for block in resources.values()
    )
    if not isinstance(deploy, dict) or set(deploy) != {"resources"} or not sized:
        raise _refuse(f"deploy on service {name!r} may only size cpus, memory and pids")


def validate_compose_networks(path: TaskPath) -> dict[str, Any] | None:
    """The Compose file at *path* parsed, after refusing networks and host access."""
    if not path.is_file():
        return None
    try:
        tagged = yaml.load(path.read_text(), Loader=_ComposeLoader)
        document = _plain(tagged, apply_resets=False)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError(f"invalid task Compose YAML: {path.name}") from exc
    if not isinstance(document, dict) or "include" in document:
        raise ValueError("task Compose networks require a self-contained service map")
    services = document.get("services", {})
    networks = document.get("networks") or {}
    if not isinstance(services, dict) or not isinstance(networks, dict):
        raise ValueError("task Compose services and networks must be maps")
    # Empty definitions create ordinary br-* bridges covered by host metadata rules.
    if any(config not in (None, {}) for config in networks.values()):
        raise ValueError("task Compose networks must use default managed bridges")
    for key in document:
        if key not in _TOP_LEVEL_KEYS and not str(key).startswith("x-"):
            raise _refuse(f"top-level key {key!r} is not permitted")
    # A named volume's options can bind a host path, so only empty ones are allowed.
    volumes = document.get("volumes") or {}
    if not isinstance(volumes, dict) or any(
        v not in (None, {}) for v in volumes.values()
    ):
        raise _refuse("named volumes must be declared without options")
    directory = path.parent
    # Compose reads `.env` beside the file, which could define a platform path variable.
    if (directory / ".env").exists():
        raise _refuse("directory may not ship a .env file")
    for name, service in services.items():
        if not isinstance(service, dict) or "extends" in service:
            raise ValueError("task Compose networks cannot resolve extended services")
        if "network_mode" in service:
            raise ValueError("task Compose network_mode bypasses managed bridges")
        _check_service_shape(name, service)
        entries = _listed(service.get("volumes"))
        mounts = [("bind mount", _bind_source(entry)) for entry in entries]
        for kind, source in [*mounts, *_paths_in(service)]:
            if source is not None and _escapes_task_directory(source, directory):
                raise _refuse(
                    f"{kind} on service {name!r} escapes its task directory: {source!r}"
                )
        attached = service.get("networks")
        if attached is None:
            continue
        if isinstance(attached, list) and all(isinstance(n, str) for n in attached):
            continue
        if isinstance(attached, dict) and all(
            isinstance(n, str) and options in (None, {})
            for n, options in attached.items()
        ):
            continue
        raise ValueError("task Compose network attachments must use default options")

    resolved = _plain(tagged, apply_resets=True)
    if not isinstance(resolved, dict):
        raise ValueError("task Compose must retain a document map")
    return resolved
