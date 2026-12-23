"""Reviewed companion hosts in build and agent setup allowlists."""

import json
from types import MappingProxyType

import pytest

from ge_core.harbor import source_network
from ge_core.harbor.harness_hosts import INSTALLER_HOSTS, HarnessHosts
from ge_core.harbor.host_companions import (
    BUILD_PLATFORM_HOSTS,
    COMPANIONS,
    with_companions,
    with_platform_hosts,
    without_companions,
)
from ge_core.harbor.source_network import (
    BuildNetwork,
    build_network_policy,
    read_build_network_policy,
)


def test_companions_follow_their_host_once():
    """A companion sits right after its host and is not repeated."""
    hosts = with_companions(
        ["pypi.org", "astral.sh", "releases.astral.sh", "example.com"]
    )
    assert hosts == ("pypi.org", "astral.sh", "releases.astral.sh", "example.com")


def test_rustup_installer_carries_its_distribution_host():
    """The Rust installer fetches its binary and toolchain from the static host."""
    assert with_companions(["sh.rustup.rs"]) == (
        "sh.rustup.rs",
        "static.rust-lang.org",
        "index.crates.io",
        "static.crates.io",
    )
    assert "static.rust-lang.org" not in with_companions(["github.com"])


def test_rustup_carries_the_cargo_registry_hosts():
    """Job 83ae9856: `cargo build` got 403 on index.crates.io after a rustup install."""
    hosts = with_companions(["sh.rustup.rs", "github.com"])
    assert {"index.crates.io", "static.crates.io"} <= set(hosts)
    assert "index.crates.io" not in with_companions(["github.com"])


def test_go_download_carries_the_module_proxy_hosts():
    """Job 37f0ec2b: `go build` after a go.dev install got 403 on proxy.golang.org."""
    assert with_companions(["go.dev"]) == (
        "go.dev",
        "proxy.golang.org",
        "sum.golang.org",
    )
    assert "proxy.golang.org" not in with_companions(["github.com"])


# test_only_attached_companions_are_removed covers without_companions for these rows.
def test_playwright_azureedge_carries_microsoft_download_host():
    """Job 552a20aa: `playwright install` got 403 on the host azureedge 307s to."""
    assert with_companions(["playwright.azureedge.net"]) == (
        "playwright.azureedge.net",
        "playwright.download.prss.microsoft.com",
    )
    assert "playwright.download.prss.microsoft.com" not in with_companions(
        ["github.com"]
    )


def test_playwright_dev_cdn_carries_microsoft_download_host():
    """Job 552a20aa: FFmpeg from cdn.playwright.dev 307s to Microsoft's host."""
    assert with_companions(["cdn.playwright.dev"]) == (
        "cdn.playwright.dev",
        "playwright.download.prss.microsoft.com",
    )


@pytest.mark.parametrize("parent", ["cdn.playwright.dev", "go.dev", "proxy.golang.org"])
def test_cloud_storage_redirects_are_left_to_the_task(parent):
    """These hosts redirect to storage.googleapis.com, which serves every bucket, so
    only a task's own allowed_hosts may grant it (jobs d25e6d04, 37f0ec2b)."""
    assert "storage.googleapis.com" not in with_platform_hosts([parent])
    listed = [parent, "storage.googleapis.com"]
    assert {"storage.googleapis.com"} <= set(with_platform_hosts(listed))
    assert without_companions(listed) == listed


def test_nodesource_carries_the_node_header_host():
    """Job 422cf04d: node-gyp's header tarball on nodejs.org was 403."""
    assert with_companions(["deb.nodesource.com"]) == (
        "deb.nodesource.com",
        "nodejs.org",
    )
    assert "nodejs.org" not in with_companions(["github.com"])


def test_nodejs_carries_the_io_js_index_host():
    """`nvm install` reads iojs.org's version list beside nodejs.org's (2026-12-23)."""
    assert with_companions(["nodejs.org"]) == ("nodejs.org", "iojs.org")
    assert "iojs.org" not in with_companions(["github.com"])
    # NodeSource's row stops at nodejs.org: a build naming no Node host gets no iojs.org
    assert "iojs.org" not in with_platform_hosts(["pypi.org"])


def test_pytorch_index_carries_its_wheel_host():
    """The PyTorch CPU index names wheels on its own distribution host."""
    assert with_companions(["download.pytorch.org"]) == (
        "download.pytorch.org",
        "download-r2.pytorch.org",
    )
    assert "download-r2.pytorch.org" not in with_companions(["github.com"])


def test_alpine_package_cdn_follows_the_legacy_host():
    """Alpine 3.25 uses the new CDN without granting the old host in reverse."""
    assert with_companions(["dl-cdn.alpinelinux.org"]) == (
        "dl-cdn.alpinelinux.org",
        "cdn.alpinelinux.org",
    )
    assert with_companions(["cdn.alpinelinux.org"]) == ("cdn.alpinelinux.org",)
    assert without_companions(["dl-cdn.alpinelinux.org", "cdn.alpinelinux.org"]) == [
        "dl-cdn.alpinelinux.org"
    ]
    assert without_companions(["cdn.alpinelinux.org"]) == ["cdn.alpinelinux.org"]


def test_gradle_services_carries_its_release_redirect_hosts():
    """Gradle distributions redirect through GitHub to its release assets."""
    assert with_companions(["services.gradle.org"]) == (
        "services.gradle.org",
        "github.com",
        "release-assets.githubusercontent.com",
    )
    assert with_companions(
        ["release-assets.githubusercontent.com", "services.gradle.org"]
    ) == (
        "release-assets.githubusercontent.com",
        "services.gradle.org",
        "github.com",
    )


def test_gradle_downloads_carries_its_release_redirect_hosts():
    """Gradle downloads also redirect through GitHub to its release assets."""
    assert with_companions(["downloads.gradle.org"]) == (
        "downloads.gradle.org",
        "github.com",
        "release-assets.githubusercontent.com",
    )


def test_github_carries_its_release_archive_and_raw_hosts():
    """Archives, releases and `/raw/` links leave github.com for these hosts."""
    assert with_companions(["github.com"]) == (
        "github.com",
        "codeload.github.com",
        "release-assets.githubusercontent.com",
        "raw.githubusercontent.com",
    )
    assert "codeload.github.com" not in with_companions(["pypi.org"])


def test_github_row_adds_no_host_to_an_agent_setup_list():
    """Every harness lists github.com, so its row may only name installer hosts it
    already carries; a new one would widen every agent's runtime allowlist."""
    assert set(COMPANIONS["github.com"]) <= set(INSTALLER_HOSTS)


def test_huggingface_carries_its_cdn_hosts():
    """An Xet download asks cas-server, then the caller's cloud CDN, for the bytes."""
    assert with_companions(["huggingface.co"]) == (
        "huggingface.co",
        "cas-server.xethub.hf.co",
        "us.aws.cdn.hf.co",
        "us.gcp.cdn.hf.co",
    )
    assert "us.gcp.cdn.hf.co" not in with_companions(["github.com"])


async def _answer_inspections(*args, **kwargs):
    """Answer the inspections BuildNetwork.start makes."""
    if args[:2] == ("image", "inspect"):
        return "sha256:" + "a" * 64
    if args[0] == "inspect":
        return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
    return ""


def _approved(tmp_path, hosts):
    """A task.toml build allowlist naming *hosts*, read back as its policy."""
    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text(
        '[metadata.ge.build_network]\nmode = "allowlist"\n'
        f"allowed_hosts = {json.dumps(hosts)}\n"
    )
    return read_build_network_policy(root)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parent",
    [
        "github.com",
        "huggingface.co",
        "go.dev",
        "services.gradle.org",
        "downloads.gradle.org",
        "dl-cdn.alpinelinux.org",
        "nodejs.org",
    ],
)
async def test_download_host_companions_reach_both_build_and_run_proxies(
    tmp_path, parent
):
    """A task listing a download host reaches its companions in RUN too."""
    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text(
        '[metadata.ge.build_network]\nmode = "allowlist"\n'
        f'allowed_hosts = ["{parent}"]\n'
    )
    policy = read_build_network_policy(root)
    network = BuildNetwork("fixture", tmp_path, policy, policy, platform_hosts=True)
    await network.start(_answer_inspections)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    assert {b["name"] for b in proxy["bypasses"]} == {"build-approved", "run-approved"}
    for bypass in proxy["bypasses"]:
        assert bypass["matchers"] == list(
            dict.fromkeys(
                [parent, *COMPANIONS[parent], *with_companions(BUILD_PLATFORM_HOSTS)]
            )
        )
    assert policy.allowed_hosts == (parent,)


@pytest.mark.parametrize(
    ("parent", "companion"),
    [
        (parent, companion)
        for parent, values in COMPANIONS.items()
        for companion in values
    ],
)
def test_only_attached_companions_are_removed(parent, companion):
    """A standalone host survives; a parent and its companion compare as the parent."""
    assert without_companions(iter([companion, "example.com", companion])) == [
        companion,
        "example.com",
        companion,
    ]
    assert without_companions(iter([companion, "example.com", parent])) == [
        "example.com",
        parent,
    ]


@pytest.mark.parametrize(
    ("hosts", "expected"),
    [
        (with_companions(["services.gradle.org"]), ["services.gradle.org"]),
        (
            with_companions(["services.gradle.org", "github.com"]),
            ["services.gradle.org", "github.com"],
        ),
        (
            ["services.gradle.org", "github.com", "codeload.github.com"],
            ["services.gradle.org", "codeload.github.com"],
        ),
        (with_companions(["github.com"]), ["github.com"]),
        (
            ["codeload.github.com", "example.com", "github.com", "services.gradle.org"],
            ["codeload.github.com", "example.com", "services.gradle.org"],
        ),
        (
            with_companions(["deb.nodesource.com", "nodejs.org"]),
            ["deb.nodesource.com", "nodejs.org"],
        ),
    ],
)
def test_normalization_keeps_nested_companion_access(hosts, expected):
    """Removing an implicit parent must not remove its independent hosts."""
    normalized = without_companions(hosts)
    assert normalized == expected
    assert set(hosts) <= set(with_companions(normalized))


def test_partial_nested_row_does_not_add_other_hosts():
    """An incomplete GitHub row keeps codeload without adding raw."""
    hosts = ["services.gradle.org", "github.com", "codeload.github.com"]
    assert "raw.githubusercontent.com" not in with_companions(without_companions(hosts))


@pytest.mark.parametrize("host", sorted(COMPANIONS))
def test_every_companion_is_a_valid_exact_build_host(host):
    """Rows obey the build allowlist's own hostname rule, so none can widen it."""
    policy = build_network_policy(
        {"mode": "allowlist", "allowed_hosts": [host, *COMPANIONS[host]]}
    )
    assert set(COMPANIONS[host]) <= set(policy.allowed_hosts)


def test_a_platform_build_host_in_a_setup_list_is_kept():
    """Build-only hosts never join setup lists, so an explicit one is the user's own."""
    assert without_companions(["dl.google.com", "example.com"]) == [
        "dl.google.com",
        "example.com",
    ]


def test_a_platform_host_brings_its_companions() -> None:
    """Codex, PR 1298: a build reaches NodeSource without listing it, so node-gyp's
    `nodejs.org` must follow from the platform list too."""
    assert {"nodejs.org"} <= set(with_platform_hosts(["github.com"]))


def test_every_source_build_reaches_the_hub_and_its_download_hosts() -> None:
    """Job ec82b840: debug-trl-grpo's build loads a tokenizer from the Hub, which its
    task's own list omits, so the platform list must carry the Hub and its CDN hosts."""
    hosts = with_platform_hosts(["pypi.org"])
    assert {"huggingface.co", "cas-server.xethub.hf.co", "us.gcp.cdn.hf.co"} <= set(
        hosts
    )


def test_every_source_build_reaches_pypi_and_its_file_host() -> None:
    """Job 66a7de08: a `uv tool install` from GitHub fetched setuptools from PyPI,
    which the task's own list omits, so the platform list must carry PyPI's hosts."""
    assert {"pypi.org", "files.pythonhosted.org"} <= set(
        with_platform_hosts(["github.com"])
    )


#: Each reviewed installer host and the one download host it adds to a task image build.
_INSTALLER_DOWNLOADS = [
    (
        "antigravity.google",
        "antigravity-cli-auto-updater-974169037036.us-central1.run.app",
    ),
    ("claude.ai", "downloads.claude.ai"),
    ("cursor.com", "downloads.cursor.com"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("installer", "download"), _INSTALLER_DOWNLOADS)
async def test_an_agent_installer_reaches_its_download_host_in_builds_only(
    tmp_path, installer, download
):
    """Job 08cdb18a: a task image's agy install was refused its manifest host. Builds
    reach each installer's one download host and no other setup host of its row."""
    policy = _approved(tmp_path, [installer])
    network = BuildNetwork("fixture", tmp_path, policy, policy, platform_hosts=True)
    await network.start(_answer_inspections)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    for bypass in proxy["bypasses"]:
        # The whole list, as `nodejs.org` is a shared installer host the platform list
        # carries anyway: any other shared, GCS or vendor host that leaks fails here.
        assert bypass["matchers"] == list(with_platform_hosts([installer, download]))
    assert with_companions([installer]) == (installer,)


@pytest.mark.asyncio
@pytest.mark.parametrize(("installer", "download"), _INSTALLER_DOWNLOADS)
async def test_an_installer_download_stays_out_of_other_build_networks(
    tmp_path, installer, download
):
    """Skill2Env generation builds without `platform_hosts`, so a creator's policy that
    names an installer host gets no download host from it."""
    policy = _approved(tmp_path, [installer])
    network = BuildNetwork("fixture", tmp_path, policy, policy)
    await network.start(_answer_inspections)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    for bypass in proxy["bypasses"]:
        assert download not in bypass["matchers"]


@pytest.mark.asyncio
async def test_a_registry_row_alone_gives_a_new_installer_its_download(
    tmp_path, monkeypatch
):
    """A CLI whose `REVIEWED_HOSTS` row names its installer needs no build-network edit;
    its shared and GCS setup hosts stay out."""
    row = HarnessHosts(
        setup=("dl.example-cli.dev", "registry.npmjs.org", "storage.googleapis.com"),
        inference=(),
        installers=("example-cli.dev",),
    )
    monkeypatch.setattr(
        source_network, "REVIEWED_HOSTS", MappingProxyType({"example-cli": row})
    )
    policy = _approved(tmp_path, ["example-cli.dev"])
    network = BuildNetwork("fixture", tmp_path, policy, policy, platform_hosts=True)
    await network.start(_answer_inspections)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    for bypass in proxy["bypasses"]:
        assert "dl.example-cli.dev" in bypass["matchers"]
        assert "storage.googleapis.com" not in bypass["matchers"]
        assert "registry.npmjs.org" not in bypass["matchers"]


@pytest.mark.asyncio
async def test_a_shared_storage_host_in_a_setup_list_stays_the_tasks(
    tmp_path, monkeypatch
):
    """Builds skip any `SHARED_STORAGE_HOSTS` entry a setup list names, so a new
    bucket host is one registry line, not an edit to the build network."""
    row = HarnessHosts(
        setup=("dl.example-cli.dev", "blob.example-storage.net"),
        inference=(),
        installers=("example-cli.dev",),
    )
    monkeypatch.setattr(
        source_network, "REVIEWED_HOSTS", MappingProxyType({"example-cli": row})
    )
    monkeypatch.setattr(
        source_network, "SHARED_STORAGE_HOSTS", ("blob.example-storage.net",)
    )
    policy = _approved(tmp_path, ["example-cli.dev"])
    network = BuildNetwork("fixture", tmp_path, policy, policy, platform_hosts=True)
    await network.start(_answer_inspections)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    for bypass in proxy["bypasses"]:
        assert "dl.example-cli.dev" in bypass["matchers"]
        assert "blob.example-storage.net" not in bypass["matchers"]


def test_a_kali_build_reaches_the_package_host_and_the_mirrors_it_redirects_to():
    """Job 89c847d2: cybench lists archive.kali.org, but apt reads http.kali.org, which
    sends each file to a mirror, and the RUN proxy refused it with a 403."""
    hosts = set(with_platform_hosts(["archive.kali.org"]))
    assert {
        "http.kali.org",
        "kali.download",
        "mirror.us.cdn-perfprod.com",
        "us.mirror.ionos.com",
        "kali.mirror.rafal.ca",
        "kali.darklab.sh",
        "mirrors.ocf.berkeley.edu",
    } <= hosts
