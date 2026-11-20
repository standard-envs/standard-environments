"""Hosts each offered harness needs when an on-demand task runs behind an allowlist.

Setup is derived (shared installers, hostnames in the pinned source, reviewed rows);
model calls reach only the run's admitted route plus a reviewed row's sign-in hosts.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType
from urllib.parse import urlparse

from ge_core.harbor.host_companions import with_companions

__all__ = [
    "INSTALLER_HOSTS",
    "UNRESOLVED_PROVIDERS",
    "HarnessHosts",
    "REVIEWED_HOSTS",
    "harness_hosts",
    "provider_hosts",
    "run_hosts",
    "offered_setup_hosts",
    "runner_route_hosts",
]

#: How Harbor's agents install: distro packages, Node (nvm, npm), Python (pip, uv) and
#: GitHub release assets. Shared by every agent, so one new agent needs no new row.
INSTALLER_HOSTS: tuple[str, ...] = (
    "deb.debian.org",
    "debian.map.fastlydns.net",
    "security.debian.org",
    "archive.ubuntu.com",
    "security.ubuntu.com",
    "ports.ubuntu.com",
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
        "meta",
        "minimax-cn",
        "ollama",
        "tetrate",
        "vercel_ai_gateway",
        "zai",
    }
)
_URL_HOST = re.compile(r"https?://([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
#: A string that downloads an installer: piped to a shell, or a path naming one.
_INSTALL_COMMAND = re.compile(
    r"\|\s*(ba)?sh\b|/install(\.sh|-[a-z]+\.sh)?\b|/setup\.sh\b"
)
#: Placeholder hosts in docstrings and examples, never a real endpoint.
_NOT_ENDPOINTS = frozenset({"example.com", "localhost", "127.0.0.1"})


@dataclass(frozen=True, slots=True)
class HarnessHosts:
    """Hosts a harness reaches from the task container: install, then model calls;
    `installers` serve the install script a task image may also run in its own build."""

    setup: tuple[str, ...]
    inference: tuple[str, ...]
    installers: tuple[str, ...] = ()


_NODE_SETUP_HOSTS = (
    "deb.debian.org",
    "debian.map.fastlydns.net",
    "security.debian.org",
    "raw.githubusercontent.com",
    "github.com",
    "nodejs.org",
    "registry.npmjs.org",
)
#: Hosts reviewed for a vendor CLI, release feed or not: setup adds to what its source
#: names, and inference is its sign-in hosts, opened beside the run's route.
REVIEWED_HOSTS: Mapping[str, HarnessHosts] = MappingProxyType(
    {
        "claude-code": HarnessHosts(
            # Harbor uses the native bootstrap on Debian and npm on Alpine.
            setup=(*_NODE_SETUP_HOSTS, "downloads.claude.ai"),
            installers=("claude.ai",),
            inference=(
                "api.anthropic.com",
                "claude.ai",
                "platform.claude.com",
                "console.anthropic.com",
            ),
        ),
        "codex": HarnessHosts(
            setup=_NODE_SETUP_HOSTS,
            inference=("chatgpt.com", "auth.openai.com", "api.openai.com"),
        ),
        "antigravity-cli": HarnessHosts(
            # Its installer reads a manifest from this updater, then the release bucket.
            setup=(
                "antigravity.google",
                "antigravity-cli-auto-updater-974169037036.us-central1.run.app",
                "storage.googleapis.com",
            ),
            installers=("antigravity.google",),
            # Sign-in fetches the account picture before any model call.
            inference=(
                "cloudcode-pa.googleapis.com",
                "daily-cloudcode-pa.googleapis.com",
                "oauth2.googleapis.com",
                "accounts.google.com",
                "lh3.googleusercontent.com",
            ),
        ),
        "gemini-cli": HarnessHosts(
            setup=_NODE_SETUP_HOSTS,
            inference=(
                "cloudcode-pa.googleapis.com",
                "oauth2.googleapis.com",
                "accounts.google.com",
                "generativelanguage.googleapis.com",
            ),
        ),
        "cursor-cli": HarnessHosts(
            # `curl https://cursor.com/install` then downloads the package here
            # (installer 2026.11.13-eacade1).
            setup=("downloads.cursor.com",),
            installers=("cursor.com",),
            # Review (2026-11-17), shown invalid: only this host was
            # measured. `agent models` that day reached api2.cursor.sh. A host
            # that call did not open is not added here.
            inference=("api2.cursor.sh",),
        ),
        "grok-build": HarnessHosts(
            # x.ai/cli serves the pinned `grok` binary; install.sh falls back to this
            # bucket when x.ai is unreachable.
            setup=("storage.googleapis.com",),
            # A signed-in run calls the chat proxy; auth.x.ai issued its session. Like
            # chatgpt.com for codex and cloudcode-pa for agy, it stays open on a routed
            # run: run_hosts closes only Harbor's provider endpoints, and a routed run
            # holds no xAI session for the proxy to serve.
            inference=("cli-chat-proxy.grok.com", "auth.x.ai"),
        ),
    }
)


def _source_hosts(source: str) -> list[str]:
    """Hosts the agent's installer fetches: URLs in its install methods, in constants
    named for installing, or in an install command string; never docs or API URLs."""
    tree = ast.parse(source)
    found: list[str] = []

    def take(node: ast.AST) -> None:
        """Collect URL hosts from every string literal under *node*."""
        for child in ast.walk(node):
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                found.extend(_URL_HOST.findall(child.value))

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "install" or node.name.startswith("_install"):
                take(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any("INSTALL" in ast.unparse(t).upper() for t in targets):
                take(node)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _INSTALL_COMMAND.search(node.value)
        ):
            found.extend(_URL_HOST.findall(node.value))
    return [
        host
        for host in (match.lower() for match in found)
        if host not in _NOT_ENDPOINTS and not host.endswith(".example.com")
    ]


def provider_hosts(providers: frozenset[str]) -> list[str]:
    """Harbor's own endpoint host for each provider it knows one for."""
    from harbor.agents.agent_auth_resolution import (
        PROVIDERS,
        ModelConnectionSpec,
        resolve_model_connection,
    )

    hosts: list[str] = []
    for provider in sorted(providers):
        # Harbor's public resolver applies its own aliases (google -> gemini).
        canonical = resolve_model_connection(
            None, ModelConnectionSpec(default_provider=provider), lambda *_: None
        ).provider
        spec = PROVIDERS.get(canonical or provider)
        host = urlparse(spec.base_url).hostname if spec and spec.base_url else None
        if host:
            hosts.append(host)
    return hosts


def harness_hosts(harness: str) -> HarnessHosts | None:
    """*harness*'s setup and sign-in hosts; None if GE does not offer it. Names come
    from untrusted results, so only offered harnesses reach the memo."""
    from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT

    if harness not in PINNED_HARNESS_PROVIDER_SUPPORT:
        return None
    return _offered_harness_hosts(harness)


@cache
def _offered_harness_hosts(harness: str) -> HarnessHosts:
    """An offered harness's hosts, memoized as it parses pinned source; a host naming
    a provider endpoint never reaches setup."""
    from harbor.agents.agent_auth_resolution import PROVIDERS

    from ge_core.harbor.custom_agent_loader import custom_agent_binding
    from ge_core.harbor.provider_support import (
        PINNED_HARNESS_PROVIDER_SUPPORT,
        _module_source,
    )

    support = PINNED_HARNESS_PROVIDER_SUPPORT[harness]
    binding = custom_agent_binding(harness)
    module = binding.import_path.partition(":")[0] if binding else support.module
    source = _custom_source(module) if binding else _module_source(module)
    reviewed = REVIEWED_HOSTS.get(harness)
    inference = tuple(dict.fromkeys(reviewed.inference if reviewed else ()))
    endpoints = {*provider_hosts(frozenset(PROVIDERS)), *inference}
    named = [host for host in _source_hosts(source) if host not in endpoints]
    setup = [*INSTALLER_HOSTS, *(reviewed.setup if reviewed else ()), *named]
    return HarnessHosts(setup=with_companions(setup), inference=inference)


@cache
def offered_setup_hosts() -> frozenset[str]:
    """Every offered harness's setup hosts: what `local_runner` may give one environment
    shared by several agents. Derived from pinned code, so it is a process constant."""
    from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT

    rows = [harness_hosts(harness) for harness in PINNED_HARNESS_PROVIDER_SUPPORT]
    return frozenset(host for row in rows if row is not None for host in row.setup)


def run_hosts(
    harness: str, model_name: str | None, endpoints: tuple[str, ...] = ()
) -> HarnessHosts | None:
    """One agent's hosts on one run: *endpoints* (gateway or route URLs), else the
    endpoint of a provider the harness accepts. None when no model host is known."""
    from harbor.agents.agent_auth_resolution import PROVIDERS

    from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT

    hosts = harness_hosts(harness)
    if hosts is None:
        return None
    route = [host for url in endpoints if (host := urlparse(url).hostname)]
    provider = model_name.split("/", 1)[0] if model_name and "/" in model_name else None
    accepted = provider_hosts(
        PINNED_HARNESS_PROVIDER_SUPPORT[harness].accepted_providers
    )
    if not route and provider is not None:
        # Compared by endpoint so Harbor's aliases (gemini, google) match each other.
        route = [h for h in provider_hosts(frozenset([provider])) if h in accepted]
    if route and endpoints:
        # The run chose this endpoint: a vendor API on the release row stays closed.
        api = set(provider_hosts(frozenset(PROVIDERS)))
        signin = [host for host in hosts.inference if host not in api]
    else:
        signin = list(hosts.inference)
    inference = tuple(dict.fromkeys([*signin, *route]))
    if not inference:
        return None
    setup = tuple(host for host in hosts.setup if host not in inference)
    return HarnessHosts(setup=setup, inference=inference)


def runner_route_hosts(
    harness: str, model_name: str | None, hosts: list[str], *, routed: bool
) -> HarnessHosts | None:
    """The `run_hosts` result whose model hosts are exactly *hosts*, or None when the
    runner would not have added them; a routed run adds its one endpoint's host."""
    row = harness_hosts(harness)
    if row is None:
        return None
    if not routed:
        plain = run_hosts(harness, model_name)
        return plain if plain is not None and plain.inference == tuple(hosts) else None
    # The endpoint is read from the list it checks: Harbor's own process writes the
    # trial config outside the agent's container, so a run cannot swap that host.
    endpoints = [host for host in hosts if host not in row.inference]
    if len(endpoints) != 1:
        return None
    derived = run_hosts(harness, model_name, (f"https://{endpoints[0]}",))
    return (
        derived if derived is not None and derived.inference == tuple(hosts) else None
    )


def _custom_source(module: str) -> str:
    """A GE benchmark agent module's source, read without importing it."""
    import importlib.util

    spec = importlib.util.find_spec(module)
    if spec is None or spec.origin is None:
        raise ValueError(f"custom agent module {module!r} has no source")
    with open(spec.origin, encoding="utf-8") as handle:
        return handle.read()
