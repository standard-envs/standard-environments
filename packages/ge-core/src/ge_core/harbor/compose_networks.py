"""Keep task-authored Compose networks on host-filtered Docker bridges."""

from pathlib import Path

import yaml


def validate_compose_networks(path: Path) -> None:
    if not path.is_file():
        return
    try:
        document = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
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
