"""infra/main-vm/compose.yaml: what each container on the main VM is given."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "infra" / "main-vm" / "compose.yaml"


def _services() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text())["services"]


def _provisioned_namespace() -> str:
    """The namespace provision.sh creates on the hosted server."""
    text = (ROOT / "infra" / "temporal" / "provision.sh").read_text()
    match = re.search(r'^NAMESPACE="\$\{NAMESPACE:-([^}]+)\}"', text, re.MULTILINE)
    assert match, "provision.sh no longer names a default namespace"
    return match.group(1)


def test_temporal_clients_use_the_provisioned_namespace_and_their_own_pair() -> None:
    services = _services()
    for name, pair in (("api", "main-api"), ("worker", "main-worker")):
        environment = services[name]["environment"]
        assert environment["GE_TEMPORAL__NAMESPACE"] == _provisioned_namespace()
        assert environment["GE_TEMPORAL__TLS_SERVER_NAME"] == "ge-temporal"
        assert (
            f"/etc/ge/temporal/{pair}:/etc/ge/temporal:ro" in services[name]["volumes"]
        )


def test_the_vm_runs_no_temporal_server_orchestrator_or_caddy() -> None:
    assert set(_services()) == {
        "cloud-sql-proxy",
        "api",
        "worker",
        "identity-sync",
        "web",
    }


def test_every_container_logs_to_cloud_logging_by_service() -> None:
    for name, service in _services().items():
        assert service["logging"] == {
            "driver": "gcplogs",
            "options": {"labels": "com.docker.compose.service"},
        }, name
