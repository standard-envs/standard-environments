"""Each harness's reviewed hosts, as plain data: the batch runner image imports this
via `source_network`, and `runner_contract` refuses a code loader in that closure."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

__all__ = ["INSTALLER_HOSTS", "REVIEWED_HOSTS", "SHARED_STORAGE_HOSTS", "HarnessHosts"]

#: Hosts serving every customer's bucket: a reviewed setup list never opens one to a
#: task image build, so only the task's own allowed_hosts may.
SHARED_STORAGE_HOSTS: tuple[str, ...] = ("storage.googleapis.com",)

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
        "muse-code": HarnessHosts(
            # Unpinned by the owner's decision (2026-11-21): Meta's install.sh has no
            # digest. The row stays admitted until the launcher can be pinned; nothing
            # here calls the install pinned. install.sh is fetched from
            # _INSTALL_SCRIPT_URL in muse_code.py.
            setup=("dev.meta.ai",),
            # Native runs speak the Responses API at the pinned default endpoint
            # (muse_code.py resolve_model_connection_config).
            inference=("api.meta.ai",),
        ),
    }
)
