"""Each harness's reviewed hosts, as plain data: source builds read them through
`source_network` in the API/worker and the Batch runner's per-job ge-core code."""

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
    `installers` serve the install script that a task image may also run in its build,
    or a team's plugin at setup."""

    setup: tuple[str, ...]
    inference: tuple[str, ...]
    installers: tuple[str, ...] = ()
    #: Inference hosts that joined after trials ran without them; such a trial's stored
    #: list is still the one the runner added, so it stays comparable.
    added_inference: tuple[str, ...] = ()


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
            # Harbor 0.28 runs the native bootstrap on every image, Alpine included, as
            # 0.25 did on all others; STA-378 ruled out a digest check before it.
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
            # chatgpt.com/codex/install.sh, then the release that script fetches.
            installers=("chatgpt.com", "releases.openai.com"),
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
            # Sign-in fetches the account picture, and its eligibility check reads
            # www.googleapis.com/oauth2/v2/userinfo, before any model call (2026-11-24).
            inference=(
                "cloudcode-pa.googleapis.com",
                "daily-cloudcode-pa.googleapis.com",
                "oauth2.googleapis.com",
                "www.googleapis.com",
                "accounts.google.com",
                "lh3.googleusercontent.com",
            ),
            added_inference=("www.googleapis.com",),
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
            # Unpinned by the owner's 2026-11-21 decision. No install reads this host;
            # dropping it would change the evaluation identity of runs stored with it.
            setup=("dev.meta.ai",),
            # Native runs speak the Responses API at the pinned default endpoint
            # (muse_code.py resolve_model_connection_config).
            inference=("api.meta.ai",),
        ),
    }
)
