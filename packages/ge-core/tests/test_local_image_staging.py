"""The Docker lane stages frozen images by digest; a bare tag never hits Docker Hub."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ge_core.harbor.local_image_staging import (
    LocalImageUnavailable,
    frozen_images,
    stage_local_images,
)

REPO = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
DIGEST = "sha256:20abd174133d1b3cbd3378e594e9e26a51b405670337d53bf55fa03a352144e6"
REMOTE = f"{REPO}/apex-agents-env@{DIGEST}"
LOCAL = "apex-agents-env:0.2.0"
# `docker image inspect <ref> --format '{{.Os}}/{{.Architecture}} {{json
# .RepoDigests}}'` as the daemon prints it.
PRESENT = f'linux/amd64 ["{REPO}/apex-agents-env@{DIGEST}"]\n'


class _Docker:
    def __init__(
        self,
        *,
        present: str | None,
        fail_pull: bool = False,
        hang_on: str | None = None,
        missing_binary: bool = False,
        pulled: str | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self._present = present
        self._pulled = pulled
        self._fail_pull = fail_pull
        self._hang_on = hang_on
        self._missing_binary = missing_binary

    def __call__(
        self, argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        verb = argv[1] if argv[1] != "--config" else argv[3]
        if self._missing_binary:
            raise FileNotFoundError(2, "No such file or directory", "docker")
        if verb == self._hang_on:
            raise subprocess.TimeoutExpired(argv, float(kwargs.get("timeout", 0)))
        if verb == "image":
            if self._present is None:
                return subprocess.CompletedProcess(argv, 1, "", "Error: No such image")
            return subprocess.CompletedProcess(argv, 0, self._present, "")
        if verb == "pull" and self._fail_pull:
            return subprocess.CompletedProcess(
                argv, 1, "", "denied: registry unreachable"
            )
        if verb == "pull" and self._pulled is not None:
            self._present = self._pulled
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture(autouse=True)
def amd64_daemon(monkeypatch):
    """These Docker command fixtures describe an AMD64 daemon."""
    monkeypatch.setattr(
        "ge_core.harbor.local_image_staging.host_platform", lambda: "linux/amd64"
    )


def test_a_present_image_at_the_frozen_digest_is_left_alone() -> None:
    docker = _Docker(present=PRESENT)
    assert stage_local_images({LOCAL: REMOTE}, run=docker) == []
    assert [c[1] for c in docker.calls] == ["image"]


def test_a_missing_image_is_pulled_by_registry_digest_and_tagged_locally() -> None:
    docker = _Docker(present=None)
    assert stage_local_images({LOCAL: REMOTE}, run=docker) == [LOCAL]
    assert docker.calls[1] == [
        "docker",
        "pull",
        "--quiet",
        "--platform",
        "linux/amd64",
        REMOTE,
    ]
    assert docker.calls[2] == ["docker", "tag", REMOTE, LOCAL]
    # A central pull is trusted as it is: no extra verification inspect.
    assert len(docker.calls) == 3
    # The bare tag is never pulled: that is the Docker Hub fallback this prevents.
    assert not any(c[1] == "pull" and c[-1] == LOCAL for c in docker.calls)


def test_a_stale_local_image_is_replaced_by_the_frozen_digest() -> None:
    stale = f'linux/amd64 ["{REPO}/apex-agents-env@sha256:{"9" * 64}"]\n'
    docker = _Docker(present=stale)
    assert stage_local_images({LOCAL: REMOTE}, run=docker) == [LOCAL]
    assert docker.calls[1][1] == "pull"


def test_a_matching_digest_under_another_repository_is_pulled_again() -> None:
    """The pinned environment starts `repository@digest`, so that exact reference
    must be in the daemon; the same digest recorded elsewhere does not resolve."""
    docker = _Docker(present=f'linux/amd64 ["elsewhere/apex-agents-env@{DIGEST}"]\n')
    assert stage_local_images({LOCAL: REMOTE}, run=docker) == [LOCAL]
    assert docker.calls[1][1] == "pull"


def test_docker_hub_familiar_names_still_count_as_present() -> None:
    """Docker records a docker.io pull without the host; that is the same reference."""
    digest = "sha256:" + "fd" * 32
    docker = _Docker(present=f'linux/amd64 ["oven/bun@{digest}"]\n')
    hub = f"docker.io/oven/bun@{digest}"
    assert (
        stage_local_images({"oven/bun:1": hub}, run=docker, repository="docker.io/oven")
        == []
    )


def test_a_matching_digest_on_the_wrong_platform_is_pulled_again() -> None:
    """CodeRabbit (PR 345): the arm64 variant of the same manifest list is not
    the runner image; only `linux/amd64` short-circuits the pull."""
    docker = _Docker(present=f'linux/arm64 ["{REPO}/apex-agents-env@{DIGEST}"]\n')
    assert stage_local_images({LOCAL: REMOTE}, run=docker) == [LOCAL]
    assert docker.calls[1][1:5] == ["pull", "--quiet", "--platform", "linux/amd64"]


def test_a_stalled_pull_is_an_image_failure_not_a_transport_error() -> None:
    docker = _Docker(present=None, hang_on="pull")
    with pytest.raises(LocalImageUnavailable, match="docker pull timed out"):
        stage_local_images({LOCAL: REMOTE}, run=docker)


def test_a_missing_docker_binary_is_an_image_failure() -> None:
    docker = _Docker(present=None, missing_binary=True)
    with pytest.raises(LocalImageUnavailable, match="docker image could not run"):
        stage_local_images({LOCAL: REMOTE}, run=docker)


def test_an_unpinned_tag_is_refused_before_any_docker_call() -> None:
    """A tag is mutable, so no registry is asked for it at all."""
    docker = _Docker(present=None)
    with pytest.raises(LocalImageUnavailable, match="is not digest-pinned"):
        stage_local_images(
            {LOCAL: "docker.io/library/apex-agents-env:0.2.0"}, run=docker
        )
    assert docker.calls == []


PUBLIC_DIGEST = "sha256:" + "fd" * 32
PUBLIC = f"docker.io/oven/bun@{PUBLIC_DIGEST}"
PUBLIC_LOCAL = "oven/bun:1.2.15-debian"


def test_a_pinned_public_image_is_pulled_by_digest_and_verified() -> None:
    """Docker records a docker.io pull under its familiar name; that still matches."""
    docker = _Docker(present=None, pulled=f'linux/amd64 ["oven/bun@{PUBLIC_DIGEST}"]\n')
    assert stage_local_images({PUBLIC_LOCAL: PUBLIC}, run=docker) == [PUBLIC_LOCAL]
    assert docker.calls[1] == [
        "docker",
        "pull",
        "--quiet",
        "--platform",
        "linux/amd64",
        PUBLIC,
    ]
    assert docker.calls[2] == ["docker", "tag", PUBLIC, PUBLIC_LOCAL]
    assert docker.calls[3][1:3] == ["image", "inspect"]
    assert docker.calls[3][3] == PUBLIC_LOCAL


def test_a_pinned_public_image_whose_pull_lands_another_digest_is_refused() -> None:
    """The local name must end up on the approved digest, not any other."""
    other = f'linux/amd64 ["oven/bun@sha256:{"0" * 64}"]\n'
    docker = _Docker(present=None, pulled=other)
    with pytest.raises(LocalImageUnavailable, match="does not carry"):
        stage_local_images({PUBLIC_LOCAL: PUBLIC}, run=docker)


def test_a_pinned_public_image_pulled_without_a_repo_digest_is_refused() -> None:
    """No RepoDigest is no proof of identity, so staging fails closed."""
    docker = _Docker(present=None, pulled="linux/amd64 []\n")
    with pytest.raises(LocalImageUnavailable, match="does not carry"):
        stage_local_images({PUBLIC_LOCAL: PUBLIC}, run=docker)


def test_a_pinned_public_image_pulled_for_another_platform_is_refused() -> None:
    """The runner platform is part of what staging verifies."""
    docker = _Docker(present=None, pulled=f'linux/arm64 ["oven/bun@{PUBLIC_DIGEST}"]\n')
    with pytest.raises(LocalImageUnavailable, match="does not carry"):
        stage_local_images({PUBLIC_LOCAL: PUBLIC}, run=docker)


def test_a_public_pull_never_uses_the_worker_registry_login(tmp_path: Path) -> None:
    """Only central pulls get the worker's token; a pinned ref elsewhere on
    that host must not borrow it."""
    token = tmp_path / "token"
    token.write_text("ya29.secret\n")
    same_host = "us-east1-docker.pkg.dev/other-project/private/env@" + PUBLIC_DIGEST
    docker = _Docker(
        present=None,
        pulled=f'linux/amd64 ["{same_host}"]\n',
    )
    stage_local_images(
        {PUBLIC_LOCAL: same_host},
        run=docker,
        registry_host="us-east1-docker.pkg.dev",
        registry_token_path=str(token),
    )
    assert not any(c[1] == "--config" for c in docker.calls)


def test_a_same_digest_from_another_repository_is_refused() -> None:
    """The digest alone is not the approval: the repository must match too."""
    docker = _Docker(present=None, pulled=f'linux/amd64 ["evil/bun@{PUBLIC_DIGEST}"]\n')
    with pytest.raises(LocalImageUnavailable, match="does not carry"):
        stage_local_images({PUBLIC_LOCAL: PUBLIC}, run=docker)


#: A DeepSWE 1.1 fork's `docker_image`: a tag beside its digest.
TAGGED = (
    "public.ecr.aws/d3j8x8q7/swe-bench-202605:kh7398skqnxqwg9hbmdj7ncmk1822aa0-v1.1"
    "@sha256:43ce618452b29610b682ea77e384dcb8c57308957a7eb65734a47d76a7ff47dc"
)


def test_a_tagged_digest_reference_is_pulled_and_matched_by_its_digest() -> None:
    """Docker 29 records a `repo:tag@digest` pull as `repo@digest` (probe 2026-10-28),
    so the digest decides the match and the tag is ignored."""
    recorded = (
        "public.ecr.aws/d3j8x8q7/swe-bench-202605"
        "@sha256:43ce618452b29610b682ea77e384dcb8c57308957a7eb65734a47d76a7ff47dc"
    )
    docker = _Docker(present=None, pulled=f'linux/amd64 ["{recorded}"]\n')
    assert stage_local_images({TAGGED: TAGGED}, run=docker) == [TAGGED]
    assert [c[1] for c in docker.calls] == ["image", "pull", "image"]


def test_a_digest_reference_staged_as_itself_is_pulled_and_never_retagged() -> None:
    """`docker tag` refuses a digest target; a pinned `docker_image` is not tagged."""
    docker = _Docker(present=None, pulled=f'linux/amd64 ["oven/bun@{PUBLIC_DIGEST}"]\n')
    assert stage_local_images({PUBLIC: PUBLIC}, run=docker) == [PUBLIC]
    assert [c[1] for c in docker.calls] == ["image", "pull", "image"]


def test_a_digest_local_name_over_another_registry_ref_is_never_retagged() -> None:
    """A task image named `name:tag@digest` (10807b35, mcp-atlas-env) cannot be a tag
    target: the pulled registry reference is its name and the verify reads it."""
    local = f"mcp-atlas-env:0.2.0@{DIGEST}"
    remote = f"{REPO}/mcp-atlas-env@{DIGEST}"
    docker = _Docker(present=None, pulled=f'linux/amd64 ["{remote}"]\n')
    assert stage_local_images({local: remote}, run=docker) == [local]
    assert [c[1] for c in docker.calls] == ["image", "pull"]
    assert remote in docker.calls[0]  # present-check reads the registry reference


@pytest.mark.parametrize(
    "alias",
    [f"apex-agents-env@{DIGEST}", f"apex-agents-env:1@{DIGEST}", f"org/image@{DIGEST}"],
)
def test_a_digest_alias_uses_the_frozen_reference_without_retagging(alias: str) -> None:
    """A digest alias cannot be created by docker tag; Harbor pins it to remote."""
    docker = _Docker(present=None, pulled=PRESENT)
    assert stage_local_images({alias: REMOTE}, run=docker) == [alias]
    assert [c[1] for c in docker.calls] == ["image", "pull"]
    assert docker.calls[0][3] == REMOTE


@pytest.mark.parametrize("tag", ["", ":1"])
def test_digest_alias_rejects_a_remote_with_no_digest(tag: str) -> None:
    """A digest-bearing Docker Hub alias still needs a digest to resolve to."""
    alias = f"org/image{tag}@sha256:{'f' * 64}"
    docker = _Docker(present=None)
    with pytest.raises(LocalImageUnavailable, match="digest"):
        stage_local_images(
            {LOCAL: REMOTE, alias: f"{REPO}/apex-agents-env:latest"}, run=docker
        )
    assert docker.calls == []


def test_digest_alias_may_name_another_digest_of_its_image() -> None:
    """freecad: the task pins a multi-arch index, its row the amd64 manifest inside."""
    index = f"condaforge/miniforge3@sha256:{'f' * 64}"
    assert frozen_images({"images": {index: REMOTE}}) == {index: REMOTE}


def test_matching_namespace_digest_alias_and_bare_image_id_remain_supported() -> None:
    """Manifest digest aliases agree; bare image IDs are a different kind of digest."""
    alias = f"org/image:1@{DIGEST}"
    image_id = "sha256:" + "f" * 64
    assert frozen_images({"images": {alias: REMOTE, image_id: REMOTE}}) == {
        alias: REMOTE,
        image_id: REMOTE,
    }


@pytest.mark.parametrize("tag", ["", ":1"])
@pytest.mark.parametrize("platform", ["linux/amd64", "linux/arm64"])
def test_digest_alias_cache_hit_checks_remote_and_host_platform(
    tag: str, platform: str
) -> None:
    """Only the remote name is present; a foreign platform still needs a pull."""
    alias = f"apex-agents-env{tag}@{DIGEST}"

    class RemoteOnlyDocker(_Docker):
        """The untaggable task alias is absent from the daemon."""

        def __call__(
            self, argv: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            """Return image data only for the mapped registry reference."""
            if argv[1:3] == ["image", "inspect"] and argv[3] != REMOTE:
                self.calls.append(list(argv))
                return subprocess.CompletedProcess(argv, 1, "", "no such image")
            return super().__call__(argv, **kwargs)

    docker = RemoteOnlyDocker(
        present=f'{platform} ["{REPO}/apex-agents-env@{DIGEST}"]\n',
        pulled=PRESENT,
    )
    result = stage_local_images({alias: REMOTE}, run=docker)
    assert docker.calls[0][1:4] == ["image", "inspect", REMOTE]
    if platform == "linux/amd64":
        assert result == []
        assert [call[1] for call in docker.calls] == ["image"]
    else:
        assert result == [alias]
        assert [call[1] for call in docker.calls] == ["image", "pull"]
        assert docker.calls[1][-1] == REMOTE


@pytest.mark.parametrize(
    ("recorded", "accepted"),
    [
        (f"oven/bun@{PUBLIC_DIGEST}", True),
        (f"oven/bun@sha256:{'0' * 64}", False),
        (f"evil/bun@{PUBLIC_DIGEST}", False),
    ],
)
@pytest.mark.parametrize("tag", ["", ":1"])
def test_a_noncentral_digest_alias_verifies_the_pulled_reference(
    recorded: str, accepted: bool, tag: str
) -> None:
    """Verify the exact remote RepoDigest even when the task alias cannot be tagged."""
    alias = f"task-alias{tag}@{PUBLIC_DIGEST}"
    docker = _Docker(present=None, pulled=f'linux/amd64 ["{recorded}"]\n')
    if accepted:
        assert stage_local_images({alias: PUBLIC}, run=docker) == [alias]
    else:
        with pytest.raises(LocalImageUnavailable, match="does not carry"):
            stage_local_images({alias: PUBLIC}, run=docker)
    assert [call[1] for call in docker.calls] == ["image", "pull", "image"]
    assert docker.calls[0][3] == PUBLIC
    assert docker.calls[1][-1] == PUBLIC
    assert docker.calls[2][3] == PUBLIC


def test_a_failed_pull_names_the_registry_reference_and_never_tries_the_bare_tag() -> (
    None
):
    docker = _Docker(present=None, fail_pull=True)
    with pytest.raises(LocalImageUnavailable, match=f"pull of {REMOTE}"):
        stage_local_images({LOCAL: REMOTE}, run=docker)
    assert [c for c in docker.calls if c[1] == "pull"] == [
        ["docker", "pull", "--quiet", "--platform", "linux/amd64", REMOTE]
    ]


def test_a_worker_token_logs_in_through_a_private_docker_config(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("ya29.secret\n")
    docker = _Docker(present=None)
    stage_local_images(
        {LOCAL: REMOTE},
        run=docker,
        registry_host="us-east1-docker.pkg.dev",
        registry_token_path=str(token),
    )
    # Inspection is local and needs no login; the login comes once a pull is due.
    assert docker.calls[0][1:3] == ["image", "inspect"]
    login = docker.calls[1]
    assert login[1] == "--config" and login[3:] == [
        "login",
        "--username",
        "oauth2accesstoken",
        "--password-stdin",
        "us-east1-docker.pkg.dev",
    ]
    assert all(c[1] == "--config" for c in docker.calls[1:])


def test_a_present_image_never_triggers_a_registry_login(tmp_path: Path) -> None:
    """Codex (PR 345): an expired token must not fail a job whose images are
    already staged."""
    token = tmp_path / "token"
    token.write_text("expired\n")
    docker = _Docker(present=PRESENT)
    assert (
        stage_local_images(
            {LOCAL: REMOTE},
            run=docker,
            registry_host="us-east1-docker.pkg.dev",
            registry_token_path=str(token),
        )
        == []
    )
    assert [c[1] for c in docker.calls] == ["image"]


def test_frozen_images_reads_the_submit_time_mapping() -> None:
    assert frozen_images({"images": {LOCAL: REMOTE}}) == {LOCAL: REMOTE}
    assert frozen_images({}) == {}
    assert frozen_images({"images": None}) == {}


def test_configured_repository_is_trusted_for_central_pulls(tmp_path: Path) -> None:
    """Use the registry token and central pull path for the configured repository."""
    repository = "us-central1-docker.pkg.dev/other-proj-123/ge"
    remote = f"{repository}/task@{DIGEST}"
    token = tmp_path / "token"
    token.write_text("fixture-token")
    docker = _Docker(present=None)

    assert stage_local_images(
        {"task:1": remote},
        repository=repository,
        registry_host="us-central1-docker.pkg.dev",
        registry_token_path=str(token),
        run=docker,
    ) == ["task:1"]
    assert docker.calls[1][1] == "--config"
    assert docker.calls[1][3] == "login"
    assert docker.calls[2][1:3] == docker.calls[1][1:3]
    assert docker.calls[2][-1] == remote
