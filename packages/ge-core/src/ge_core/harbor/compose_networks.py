"""Keep task-authored Compose networks on host-filtered Docker bridges."""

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
    for service in services.values():
        if not isinstance(service, dict) or "extends" in service:
            raise ValueError("task Compose networks cannot resolve extended services")
        if "network_mode" in service:
            raise ValueError("task Compose network_mode bypasses managed bridges")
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
