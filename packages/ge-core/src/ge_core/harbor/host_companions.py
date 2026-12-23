"""Reviewed hosts that build and agent setup allowlists carry together."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType

__all__ = [
    "BUILD_PLATFORM_HOSTS",
    "COMPANIONS",
    "with_companions",
    "with_platform_hosts",
    "without_companions",
]

_KALI_MIRRORS = (
    "kali.download",
    "mirror.us.cdn-perfprod.com",
    "us.mirror.ionos.com",
    "kali.mirror.rafal.ca",
    "kali.darklab.sh",
    "mirrors.ocf.berkeley.edu",
)
#: Observed first-party redirects, downloads and replacements for default package
#: hosts. Each row names exact hosts an installer reaches.
COMPANIONS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "astral.sh": ("releases.astral.sh",),
        # Tasks list archive.kali.org; apt reads http.kali.org, which redirects to
        # these mirrors from the nine gcpbatch regions (2026-12-20, job 89c847d2).
        "archive.kali.org": ("http.kali.org", *_KALI_MIRRORS),
        "http.kali.org": _KALI_MIRRORS,
        # Alpine 3.25 switched its default package repository to this host.
        "dl-cdn.alpinelinux.org": ("cdn.alpinelinux.org",),
        "download.pytorch.org": ("download-r2.pytorch.org",),
        # Gradle 8.7 distributions redirect through GitHub to its release assets.
        "services.gradle.org": ("github.com", "release-assets.githubusercontent.com"),
        "downloads.gradle.org": ("github.com", "release-assets.githubusercontent.com"),
        # Archive, release and `/raw/` redirects seen with curl -sIL, all files that
        # github.com itself serves.
        "github.com": (
            "codeload.github.com",
            "release-assets.githubusercontent.com",
            "raw.githubusercontent.com",
        ),
        # hf_hub_download with hf_xet reached cas-server and us.aws; us.gcp by A/B (job
        # 22e7f745 on GCP Batch); no client reached transfer, cdn-lfs or eu hosts.
        "huggingface.co": (
            "cas-server.xethub.hf.co",
            "us.aws.cdn.hf.co",
            "us.gcp.cdn.hf.co",
        ),
        # cargo's registry: 105 x CONNECT 403 on index.crates.io in job 83ae9856.
        "sh.rustup.rs": ("static.rust-lang.org", "index.crates.io", "static.crates.io"),
        # Playwright 1.49 browsers 307 to Microsoft's host: 403 in job 552a20aa.
        "playwright.azureedge.net": ("playwright.download.prss.microsoft.com",),
        # Every newer Playwright install fetches FFmpeg there first (job 552a20aa); its
        # Chrome for Testing zips go to GCS, which a task lists itself.
        "cdn.playwright.dev": ("playwright.download.prss.microsoft.com",),
        # Go's module proxy: 403 in job 37f0ec2b. Its zips 302 to GCS, which serves
        # every bucket, so a task that needs GCS lists storage.googleapis.com itself.
        "go.dev": ("proxy.golang.org", "sum.golang.org"),
        # node-gyp headers when a native module has no prebuilt: 403 in job 422cf04d.
        "deb.nodesource.com": ("nodejs.org",),
        # `nvm install` also reads iojs.org; behind an allowlist without it that read
        # hung, and one install took 352 s of Harbor's 360 s setup limit (2026-12-23).
        "nodejs.org": ("iojs.org",),
        # Registry token and layer hosts: a ghcr.io base was 403 in job fe298acf. Some
        # route by caller, so rows hold what all nine gcpbatch regions and Macs got.
        "ghcr.io": ("pkg-containers.githubusercontent.com",),
        "quay.io": ("cdn01.quay.io",),
        "public.ecr.aws": (
            "d2glxqk2uabbnd.cloudfront.net",
            "d5l0dvt14r5h8.cloudfront.net",
        ),
        "nvcr.io": ("layers.nvcr.io",),
        "mcr.microsoft.com": (
            "eastus.data.mcr.microsoft.com",
            "centralus.data.mcr.microsoft.com",
            "westcentralus.data.mcr.microsoft.com",
            "westus.data.mcr.microsoft.com",
            "westus2.data.mcr.microsoft.com",
        ),
        "registry.k8s.io": (
            "us-east1-docker.pkg.dev",
            "us-east4-docker.pkg.dev",
            "us-east5-docker.pkg.dev",
            "us-central1-docker.pkg.dev",
            "us-south1-docker.pkg.dev",
            "us-west1-docker.pkg.dev",
            "us-west2-docker.pkg.dev",
            "cdn.registry.k8s.io",
        ),
        "registry.gitlab.com": (
            "gitlab.com",
            "storage.googleapis.com",
            "cdn.registry.gitlab-static.net",
        ),
    }
)
#: Source builds reach these whatever the task lists; agent setup gains none. Jobs
#: a41886a8, ec82b840 (403s), 8fbe2428 (ECONNRESET), 66a7de08 (PyPI, 2026-12-19).
#: Review note: requiring hash-locked wheels or a task-listed PyPI would be a new build
#: refusal (CLAUDE.md Code rule 14); package bytes a RUN step fetches were never bound
#: by image approval from any allowed host; PyPI is open to every build on purpose.
BUILD_PLATFORM_HOSTS: tuple[str, ...] = (
    "dl.google.com",
    "deb.nodesource.com",
    "node-precompiled-binaries.grpc.io",
    "huggingface.co",
    "pypi.org",
    "files.pythonhosted.org",
)


def with_companions(hosts: Iterable[str]) -> tuple[str, ...]:
    """*hosts* in order, each followed by its companions, without duplicates."""
    out: dict[str, None] = {}
    for host in hosts:
        out[host] = None
        out.update(dict.fromkeys(COMPANIONS.get(host, ())))
    return tuple(out)


def with_platform_hosts(hosts: Iterable[str]) -> tuple[str, ...]:
    """*hosts*, then the hosts every source build may reach, all with companions."""
    return with_companions([*hosts, *BUILD_PLATFORM_HOSTS])


def without_companions(hosts: Iterable[str]) -> list[str]:
    """Strip companions covered by kept parents, retaining enough hosts for
    re-expansion to cover every host literally present in the input."""
    ordered = list(hosts)
    present = set(ordered)
    parents = [host for host in dict.fromkeys(ordered) if host in COMPANIONS]
    nested = {c for parent in parents for c in COMPANIONS[parent]}
    kept = {parent for parent in parents if parent not in nested}
    for parent in parents:
        if parent in kept or not set(COMPANIONS[parent]) <= present:
            continue
        covered = kept | {c for root in kept for c in COMPANIONS[root]}
        if set(COMPANIONS[parent]) - covered:
            kept.add(parent)
    added = {c for parent in kept for c in COMPANIONS[parent]}
    return [host for host in ordered if host in kept or host not in added]
