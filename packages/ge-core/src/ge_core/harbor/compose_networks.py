"""Keep task-authored Compose off host networks, namespaces, and bind mounts."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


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


_HOST_NAMESPACE = re.compile(r"^(?:host|(?:container|service):.+)$")


def _host_namespace(value: Any) -> bool:
    return isinstance(value, str) and bool(_HOST_NAMESPACE.fullmatch(value))


# Keys that hand a service host-level control over the VM. One row per key, not
# an if-chain: add a row here for the next one instead of a new special case.
_HOST_CONTROL_KEYS: tuple[tuple[str, Callable[[Any], bool]], ...] = (
    ("privileged", lambda v: v is True),
    ("cap_add", lambda v: isinstance(v, list) and len(v) > 0),
    ("security_opt", lambda v: isinstance(v, list) and len(v) > 0),
    ("devices", lambda v: isinstance(v, list) and len(v) > 0),
    ("userns_mode", lambda v: v is not None),
    ("pid", _host_namespace),
    ("ipc", _host_namespace),
)

# Harbor substitutes this to the task's own environment directory before
# `docker compose` runs, so a source under it can never reach outside the task.
_CONTEXT_DIR = re.compile(r"^\$\{CONTEXT_DIR(?::?-[^}]*)?\}")


def _bind_source(entry: Any) -> str | None:
    """Return a volumes entry's host-side source, or None if it isn't a bind mount."""
    source: str | None
    if isinstance(entry, str):
        source, sep, _target = entry.partition(":")
        if not sep:
            return None  # single-path short syntax names an anonymous volume
    elif isinstance(entry, dict):
        kind = entry.get("type") or ("bind" if "bind" in entry else "volume")
        source = entry.get("source")
        if kind != "bind" or not isinstance(source, str):
            return None
    else:
        return None
    # No path separator and no leading dot/tilde: a named volume reference.
    return source if "/" in source or source.startswith((".", "~")) else None


def _escapes_task_directory(source: str, directory: Path) -> bool:
    match = _CONTEXT_DIR.match(source)
    relative = source[match.end() :] if match else source
    if "$" in relative:
        return True  # an unresolved substitution we cannot prove stays inside
    if match is None and (relative.startswith("/") or relative.startswith("~")):
        return True  # an absolute host path or the host user's home directory
    candidate = (directory / relative.lstrip("/")).resolve()
    return not candidate.is_relative_to(directory.resolve())


def validate_compose_networks(path: Path) -> dict[str, Any] | None:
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
    directory = path.parent
    for name, service in services.items():
        if not isinstance(service, dict) or "extends" in service:
            raise ValueError("task Compose networks cannot resolve extended services")
        if "network_mode" in service:
            raise ValueError("task Compose network_mode bypasses managed bridges")
        for key, unsafe in _HOST_CONTROL_KEYS:
            if unsafe(service.get(key)):
                raise ValueError(
                    f"task Compose {key} on service {name!r} bypasses "
                    "container isolation"
                )
        for entry in service.get("volumes") or []:
            source = _bind_source(entry)
            if source is not None and _escapes_task_directory(source, directory):
                raise ValueError(
                    f"task Compose bind mount on service {name!r} escapes its task "
                    f"directory: {source!r}"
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
