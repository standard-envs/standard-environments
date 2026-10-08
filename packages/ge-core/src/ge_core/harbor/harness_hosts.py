"""Hosts each offered harness needs when an on-demand task runs behind an allowlist.

Derived, not hand-listed: installer hosts every Harbor agent may use, hostnames in its
pinned source, its accepted providers' Harbor endpoints, and reviewed release rows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from ge_core.harbor.harness_releases import harness_release

__all__ = [
    "INSTALLER_HOSTS",
    "UNRESOLVED_PROVIDERS",
    "HarnessHosts",
    "harness_hosts",
    "provider_hosts",
]

#: How Harbor's agents install: distro packages, Node (nvm, npm), Python (pip, uv) and
#: GitHub release assets. Shared by every agent, so one new agent needs no new row.
INSTALLER_HOSTS: tuple[str, ...] = (
    "deb.debian.org",
    "debian.map.fastlydns.net",
    "security.debian.org",
    "archive.ubuntu.com",
    "security.ubuntu.com",
    "dl-cdn.alpinelinux.org",
    "raw.githubusercontent.com",
    "github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "nodejs.org",
    "registry.npmjs.org",
    "pypi.org",
    "files.pythonhosted.org",
    "astral.sh",
)
#: Providers with no fixed endpoint in Harbor's table: per-tenant (azure, databricks,
#: ollama) or unrecorded. They reach a model through the platform gateway's host.
UNRESOLVED_PROVIDERS = frozenset(
    {
        "azure",
        "cline",
        "databricks",
        "doubao",
        "minimax-cn",
        "ollama",
        "tetrate",
        "vercel_ai_gateway",
        "zai",
    }
)
_URL_HOST = re.compile(r"https?://([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
#: Placeholder hosts in docstrings and examples, never a real endpoint.
_NOT_ENDPOINTS = frozenset({"example.com", "localhost", "127.0.0.1"})


@dataclass(frozen=True, slots=True)
class HarnessHosts:
    """Hosts a harness reaches from the task container: install, then model calls."""

    setup: tuple[str, ...]
    inference: tuple[str, ...]


def _source_hosts(source: str) -> list[str]:
    """Every hostname a source file names in an http(s) URL, placeholders left out."""
    return [
        host
        for host in (match.lower() for match in _URL_HOST.findall(source))
        if host not in _NOT_ENDPOINTS and not host.endswith(".example.com")
    ]


def provider_hosts(providers: frozenset[str]) -> list[str]:
    """Harbor's own endpoint host for each provider it knows one for."""
    from harbor.agents.model_connection import (
        PROVIDERS,
        ModelConnectionSpec,
        resolve_model_connection,
    )

    hosts: list[str] = []
    for provider in sorted(providers):
        # Harbor's public resolver applies its own aliases (gemini -> google).
        canonical = resolve_model_connection(
            None, ModelConnectionSpec(default_provider=provider), lambda *_: None
        ).provider
        spec = PROVIDERS.get(canonical or provider)
        host = urlparse(spec.base_url).hostname if spec and spec.base_url else None
        if host:
            hosts.append(host)
    return hosts


def harness_hosts(harness: str) -> HarnessHosts | None:
    """The derived hosts for *harness*, or None for a harness GE does not offer."""
    from ge_core.harbor.custom_agents import custom_agent_binding
    from ge_core.harbor.provider_support import (
        PINNED_HARNESS_PROVIDER_SUPPORT,
        _module_source,
    )

    support = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    if support is None:
        return None
    binding = custom_agent_binding(harness)
    module = binding.import_path.partition(":")[0] if binding else support.module
    source = _custom_source(module) if binding else _module_source(module)
    release = harness_release(harness)
    inference = list(
        dict.fromkeys(
            [
                *provider_hosts(support.accepted_providers),
                *(release.inference_hosts if release else ()),
            ]
        )
    )
    # A host the source names is an installer unless it is already a model endpoint:
    # setup and inference stay separate phase policies (test_harness_setup_feedback).
    named = [host for host in _source_hosts(source) if host not in inference]
    setup = [*INSTALLER_HOSTS, *(release.setup_hosts if release else ()), *named]
    return HarnessHosts(setup=tuple(dict.fromkeys(setup)), inference=tuple(inference))


def _custom_source(module: str) -> str:
    """A GE benchmark agent module's source, read without importing it."""
    import importlib.util

    spec = importlib.util.find_spec(module)
    if spec is None or spec.origin is None:
        raise ValueError(f"custom agent module {module!r} has no source")
    with open(spec.origin, encoding="utf-8") as handle:
        return handle.read()
