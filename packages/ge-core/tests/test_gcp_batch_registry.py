"""The runner image is a tag resolved at launch, never a digest pinned in .env."""

from __future__ import annotations

import httpx
import pytest

from ge_core.gcp_batch.registry import (
    ImageResolveError,
    RegistryImageResolver,
    split_reference,
)

REF = "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
DIGEST = "sha256:" + "d" * 64
CONFIG_DIGEST = "sha256:" + "c" * 64
#: A label the runner image bakes (`ge_core.runner_contract`).
LABEL = "ge.harbor.commit"


def _resolver(handler) -> RegistryImageResolver:
    """A resolver whose registry requests all go to *handler*."""

    async def token() -> str:
        """A fixed bearer token for the mocked registry."""
        return "tok"

    return RegistryImageResolver(
        token=token,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def test_a_tag_reference_splits_into_host_path_and_tag() -> None:
    assert split_reference(REF) == (
        "us-east1-docker.pkg.dev",
        "proj/ge/batch-runner",
        "main",
    )
    with pytest.raises(ValueError):
        split_reference("us-east1-docker.pkg.dev/proj/ge/batch-runner")
    with pytest.raises(ValueError):
        split_reference("batch-runner:main")


async def test_the_tag_resolves_to_the_digest_the_registry_reports() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})

    resolved = await _resolver(handler).digest_for(REF)

    assert resolved == f"us-east1-docker.pkg.dev/proj/ge/batch-runner@{DIGEST}"
    assert seen[0].method == "HEAD"
    assert seen[0].url.path == "/v2/proj/ge/batch-runner/manifests/main"
    assert seen[0].headers["authorization"] == "Bearer tok"
    assert "oci.image.index" in seen[0].headers["accept"]


async def test_a_digest_reference_passes_through_untouched() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no registry call for a digest")

    digest_ref = f"us-east1-docker.pkg.dev/proj/ge/batch-runner@{DIGEST}"
    assert await _resolver(handler).digest_for(digest_ref) == digest_ref


async def test_a_moved_tag_resolves_to_its_new_digest_on_the_next_lookup() -> None:
    """The registry owns the tag, so the next lookup returns a newly published digest
    (spec 43, Code rule 13)."""
    moved = "sha256:" + "e" * 64
    published = [DIGEST]
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer with the tag's digest as of this request."""
        nonlocal calls
        calls += 1
        return httpx.Response(200, headers={"Docker-Content-Digest": published[0]})

    resolver = _resolver(handler)
    assert await resolver.digest_for(REF) == f"{REF.rsplit(':', 1)[0]}@{DIGEST}"
    published[0] = moved
    assert await resolver.digest_for(REF) == f"{REF.rsplit(':', 1)[0]}@{moved}"
    assert calls == 2


async def test_a_registry_error_or_missing_digest_is_named() -> None:
    def denied(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    def bare(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    with pytest.raises(ImageResolveError, match="401"):
        await _resolver(denied).digest_for(REF)
    with pytest.raises(ImageResolveError, match="no digest"):
        await _resolver(bare).digest_for(REF)


async def test_a_transport_failure_is_wrapped_as_an_image_resolve_error() -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    with pytest.raises(ImageResolveError, match="registry unreachable"):
        await _resolver(unreachable).digest_for(REF)


def _label_handler(labels: dict[str, str], *, calls: list[httpx.Request] | None = None):
    """A registry serving one single-platform manifest with the given config labels."""

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        path = request.url.path
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})
        if path.endswith(f"/manifests/{DIGEST}"):
            return httpx.Response(
                200, json={"config": {"digest": CONFIG_DIGEST}, "layers": []}
            )
        if path.endswith(f"/blobs/{CONFIG_DIGEST}"):
            return httpx.Response(200, json={"config": {"Labels": labels}})
        raise AssertionError(f"unexpected request: {request.method} {path}")

    return handler


async def test_metadata_for_reads_the_baked_label() -> None:
    handler = _label_handler({LABEL: "abc123", "other": "x"})
    resolved = (await _resolver(handler).metadata_for(REF)).labels.get(LABEL)
    assert resolved == "abc123"


async def test_metadata_for_a_digest_reference_needs_no_head() -> None:
    calls: list[httpx.Request] = []
    handler = _label_handler({LABEL: "abc123"}, calls=calls)
    digest_ref = f"us-east1-docker.pkg.dev/proj/ge/batch-runner@{DIGEST}"
    resolved = (await _resolver(handler).metadata_for(digest_ref)).labels.get(LABEL)
    assert resolved == "abc123"
    assert all(c.method != "HEAD" for c in calls)


async def test_metadata_for_follows_the_blob_redirect() -> None:
    """Artifact Registry answers a config-blob GET with a 302 to a same-host
    download path (observed 2026-09-07); the label must survive the hop."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})
        if path.endswith(f"/manifests/{DIGEST}"):
            return httpx.Response(200, json={"config": {"digest": CONFIG_DIGEST}})
        if path.endswith(f"/blobs/{CONFIG_DIGEST}"):
            return httpx.Response(
                302, headers={"Location": "/artifacts-downloads/ns/proj/blob.json"}
            )
        if path == "/artifacts-downloads/ns/proj/blob.json":
            return httpx.Response(200, json={"config": {"Labels": {LABEL: "abc123"}}})
        raise AssertionError(f"unexpected request: {request.method} {path}")

    assert (await _resolver(handler).metadata_for(REF)).labels.get(LABEL) == "abc123"


async def test_metadata_for_lacks_a_label_the_image_never_baked() -> None:
    handler = _label_handler({"other": "x"})
    assert (await _resolver(handler).metadata_for(REF)).labels.get(LABEL) is None


async def test_metadata_for_selects_the_linux_amd64_platform() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})
        if path.endswith(f"/manifests/{DIGEST}"):
            return httpx.Response(
                200,
                json={
                    "manifests": [
                        {
                            "digest": "sha256:" + "1" * 64,
                            "platform": {"os": "linux", "architecture": "arm64"},
                        },
                        {
                            "digest": "sha256:" + "2" * 64,
                            "platform": {"os": "linux", "architecture": "amd64"},
                        },
                    ]
                },
            )
        if path.endswith(f"/manifests/sha256:{'2' * 64}"):
            return httpx.Response(200, json={"config": {"digest": CONFIG_DIGEST}})
        if path.endswith(f"/blobs/{CONFIG_DIGEST}"):
            return httpx.Response(
                200, json={"config": {"Labels": {LABEL: "amd64-hash"}}}
            )
        raise AssertionError(f"unexpected request: {request.method} {path}")

    assert (await _resolver(handler).metadata_for(REF)).labels.get(
        LABEL
    ) == "amd64-hash"


async def test_metadata_for_raises_on_an_unreadable_registry() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})
        return httpx.Response(500)

    with pytest.raises(ImageResolveError, match="labels unreadable"):
        (await _resolver(broken).metadata_for(REF)).labels.get(LABEL)


async def test_an_unreadable_config_raises_and_the_next_read_recovers() -> None:
    """A transient blob failure must not disable the preflight for that digest."""
    healthy = _label_handler({LABEL: "abc123"})
    failures = {"left": 1}

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/blobs/{CONFIG_DIGEST}") and failures["left"]:
            failures["left"] -= 1
            return httpx.Response(500)
        return healthy(request)

    resolver = _resolver(flaky)
    with pytest.raises(ImageResolveError):
        (await resolver.metadata_for(REF)).labels.get(LABEL)
    assert (await resolver.metadata_for(REF)).labels.get(LABEL) == "abc123"


async def test_metadata_for_reads_the_registry_on_every_call() -> None:
    """`metadata_for` reads the config on every call, so an unreadable one raises."""
    healthy = _label_handler({LABEL: "abc123"})
    readable = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the config until the registry stops answering its blob."""
        if request.url.path.endswith(f"/blobs/{CONFIG_DIGEST}") and not readable[0]:
            return httpx.Response(503)
        return healthy(request)

    resolver = _resolver(handler)
    digest_ref = f"{REF.rsplit(':', 1)[0]}@{DIGEST}"
    assert (await resolver.metadata_for(digest_ref)).labels.get(LABEL) == "abc123"
    readable[0] = False
    with pytest.raises(ImageResolveError, match="labels unreadable"):
        await resolver.metadata_for(digest_ref)


async def test_metadata_for_returns_every_config_label() -> None:
    """233a: `metadata_for` reads the full label dict, not one label."""
    from ge_core.gcp_batch.manifest import BUILT_AT_LABEL, SOURCE_COMMIT_LABEL

    handler = _label_handler(
        {
            LABEL: "abc123",
            SOURCE_COMMIT_LABEL: "deadbeef",
            BUILT_AT_LABEL: "2026-09-09T00:00:00Z",
        }
    )
    labels = (await _resolver(handler).metadata_for(REF)).labels
    assert labels == {
        LABEL: "abc123",
        SOURCE_COMMIT_LABEL: "deadbeef",
        BUILT_AT_LABEL: "2026-09-09T00:00:00Z",
    }


async def test_an_oversized_image_config_is_unreadable_not_buffered() -> None:
    """A mutable tag can be repointed at a huge config; cap what we buffer."""
    from ge_core.gcp_batch.registry import MAX_METADATA_BYTES

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})
        if path.endswith(f"/manifests/{DIGEST}"):
            return httpx.Response(200, json={"config": {"digest": CONFIG_DIGEST}})
        if path.endswith(f"/blobs/{CONFIG_DIGEST}"):
            padding = "x" * (MAX_METADATA_BYTES + 1)
            return httpx.Response(
                200,
                content=('{"config": {"Labels": {"pad": "' + padding + '"}}}').encode(),
                headers={"Content-Type": "application/json"},
            )
        raise AssertionError(f"unexpected request: {request.method} {path}")

    with pytest.raises(ImageResolveError, match="labels unreadable"):
        (await _resolver(handler).metadata_for(REF)).labels.get(LABEL)


async def test_a_token_refresh_failure_reads_as_unreadable_not_a_crash() -> None:
    """Codex (PR 252): the token provider runs inside the guarded read, so a
    refresh error becomes ImageResolveError instead of aborting the submit."""

    async def broken_token() -> str:
        raise RuntimeError("refresh failed")

    digest_ref = f"us-east1-docker.pkg.dev/proj/ge/batch-runner@{DIGEST}"
    resolver = RegistryImageResolver(token=broken_token)
    with pytest.raises(ImageResolveError, match="labels unreadable"):
        (await resolver.metadata_for(digest_ref)).labels.get(LABEL)


async def test_a_token_failure_during_tag_resolution_is_an_image_resolve_error() -> (
    None
):
    """Devin (PR 252): the HEAD path refreshes the token too; its failure must be
    ImageResolveError so the runner falls back to launching the tag."""

    async def broken_token() -> str:
        raise RuntimeError("refresh failed")

    with pytest.raises(ImageResolveError, match="token"):
        await RegistryImageResolver(token=broken_token).digest_for(REF)


async def test_metadata_for_reads_entrypoint_and_labels_from_one_config() -> None:
    """The image states which runner it starts; a GCP launch reads it before running."""
    entrypoint = ["python", "/opt/ge/runner_bootstrap.py", "ge_core.aws_batch.runner"]
    blobs: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve one config holding both the labels and the entrypoint."""
        path = request.url.path
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})
        if path.endswith(f"/manifests/{DIGEST}"):
            return httpx.Response(
                200, json={"config": {"digest": CONFIG_DIGEST}, "layers": []}
            )
        if path.endswith(f"/blobs/{CONFIG_DIGEST}"):
            blobs.append(path)
            config = {"Labels": {LABEL: "abc123"}, "Entrypoint": entrypoint}
            return httpx.Response(200, json={"config": config})
        raise AssertionError(f"unexpected request: {request.method} {path}")

    metadata = await _resolver(handler).metadata_for(REF)
    assert metadata.entrypoint == entrypoint
    assert metadata.labels.get(LABEL) == "abc123"
    assert len(blobs) == 1


async def test_confirm_heads_a_digest_every_time_and_names_a_404_not_found() -> None:
    """Codex PR 616: a pin's existence is read uncached, so a deletion shows at once."""
    from ge_core.gcp_batch.registry import ImageNotFound

    pinned = f"us-east1-docker.pkg.dev/proj/ge/batch-runner@{DIGEST}"
    answers = [200, 404, 503]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status = answers[len(seen) - 1]
        # Artifact Registry names the digest on every 200 manifest HEAD.
        headers = {"Docker-Content-Digest": DIGEST} if status == 200 else {}
        return httpx.Response(status, headers=headers)

    resolver = _resolver(handler)
    await resolver.confirm(pinned)
    with pytest.raises(ImageNotFound):
        await resolver.confirm(pinned)
    with pytest.raises(ImageResolveError) as transient:
        await resolver.confirm(pinned)

    assert not isinstance(transient.value, ImageNotFound)
    assert [(r.method, r.url.path) for r in seen] == [
        ("HEAD", f"/v2/proj/ge/batch-runner/manifests/{DIGEST}")
    ] * 3


async def test_confirm_drops_a_decorative_tag_before_the_digest() -> None:
    """Codex PR 616: `host/path:tag@sha256:...` is a valid pin; the HEAD must name the
    repository path alone or a live pin reads as deleted."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})

    await _resolver(handler).confirm(
        f"us-east1-docker.pkg.dev/proj/ge/batch-runner:main@{DIGEST}"
    )

    assert seen[0].url.path == f"/v2/proj/ge/batch-runner/manifests/{DIGEST}"


async def test_no_worker_token_goes_to_a_registry_outside_artifact_registry() -> None:
    """Codex PR 616 security: the bearer is the worker's cloud-platform token, so a
    pin on any other host is never read with it; the read fails open, not 404."""
    from ge_core.gcp_batch.registry import ImageNotFound

    minted: list[str] = []

    async def token() -> str:
        minted.append("token")
        return "tok"

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"no request may reach {request.url.host}")

    resolver = RegistryImageResolver(
        token=token, http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(ImageResolveError) as refused:
        await resolver.confirm(f"registry.example.com/x/sidecar@{DIGEST}")

    assert not isinstance(refused.value, ImageNotFound)
    assert minted == []


@pytest.mark.parametrize("pinned", [False, True])
async def test_fresh_resolution_checks_missing_manifests_after_a_config_read(
    pinned,
):
    """A fresh availability probe sees a deleted manifest after a config read."""
    from ge_core.gcp_batch.registry import ImageMissingError

    calls: list[httpx.Request] = []
    available = [True]
    original = _label_handler({LABEL: "abc123"}, calls=calls)

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve config once, then report that its manifest was deleted."""
        if not available[0] and request.method == "HEAD":
            calls.append(request)
            return httpx.Response(404)
        return original(request)

    resolver = _resolver(handler)
    digest_ref = await resolver.digest_for(REF)
    assert (await resolver.metadata_for(digest_ref)).labels == {LABEL: "abc123"}
    available[0] = False
    with pytest.raises(ImageMissingError):
        await resolver.fresh_digest_for(digest_ref if pinned else REF)
    assert calls[-1].method == "HEAD"
    assert calls[-1].url.path.endswith(DIGEST if pinned else "main")
    assert (await resolver.metadata_for(digest_ref)).labels == {LABEL: "abc123"}


async def test_every_tag_and_pinned_lookup_heads_the_registry():
    """Fresh and ordinary lookups each read the registry; none answers from memory."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record manifest HEADs without serving config."""
        calls.append(request)
        return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})

    resolver = _resolver(handler)
    digest_ref = await resolver.fresh_digest_for(REF)
    assert await resolver.fresh_digest_for(digest_ref) == digest_ref
    assert await resolver.digest_for(REF) == digest_ref
    assert await resolver.digest_for(REF) == digest_ref
    assert [request.url.path.rsplit("/", 1)[-1] for request in calls] == [
        "main",
        DIGEST,
        "main",
        "main",
    ]
    assert all(request.method == "HEAD" for request in calls)


async def test_fresh_pinned_resolution_rejects_a_different_manifest_digest():
    """A registry response cannot replace the requested immutable digest."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer with a digest other than the requested digest."""
        return httpx.Response(
            200, headers={"Docker-Content-Digest": "sha256:" + "e" * 64}
        )

    resolver = _resolver(handler)
    with pytest.raises(ImageResolveError, match="digest mismatch"):
        await resolver.fresh_digest_for(REF.rsplit(":", 1)[0] + "@" + DIGEST)


def test_missing_manifest_exception_is_public():
    """Callers can import the typed manifest-absence exception publicly."""
    from ge_core.gcp_batch import registry

    assert "ImageMissingError" in registry.__all__


def test_the_metadata_type_is_public():
    """The type `ImageResolver.metadata_for` returns is exported with the protocol."""
    from typing import get_type_hints

    from ge_core.gcp_batch import registry

    returned = get_type_hints(registry.ImageResolver.metadata_for)["return"]
    assert returned.__name__ in registry.__all__


async def test_compressed_layer_bytes_dedups_skips_cached_and_groups_by_region():
    """Per-region AR bytes deduplicate shared layers and exclude cached diff_ids."""
    d1 = "sha256:" + "1" * 64
    d2 = "sha256:" + "2" * 64
    d3 = "sha256:" + "3" * 64
    shared = "sha256:" + "a" * 64
    unique = "sha256:" + "b" * 64
    cached_layer = "sha256:" + "9" * 64
    cfg1 = "sha256:" + "c" * 64
    cfg2 = "sha256:" + "d" * 64
    cfg3 = "sha256:" + "e" * 64
    diff_shared = "sha256:" + "4" * 64
    diff_unique = "sha256:" + "5" * 64
    diff_cached = "sha256:" + "6" * 64

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve manifests and OCI config blobs across us-east1 and us-west1."""
        path = request.url.path
        if path.endswith(f"/manifests/{d1}"):
            return httpx.Response(
                200,
                json={
                    "config": {"digest": cfg1, "size": 100},
                    "layers": [
                        {"digest": cached_layer, "size": 9000},
                        {"digest": shared, "size": 1000},
                    ],
                },
            )
        if path.endswith(f"/manifests/{d2}"):
            return httpx.Response(
                200,
                json={
                    "config": {"digest": cfg2, "size": 200},
                    "layers": [
                        {"digest": shared, "size": 1000},
                        {"digest": unique, "size": 500},
                    ],
                },
            )
        if path.endswith(f"/manifests/{d3}"):
            return httpx.Response(
                200,
                json={
                    "config": {"digest": cfg3, "size": 150},
                    "layers": [{"digest": cached_layer, "size": 9000}],
                },
            )
        if path.endswith(f"/blobs/{cfg1}"):
            return httpx.Response(
                200, json={"rootfs": {"diff_ids": [diff_cached, diff_shared]}}
            )
        if path.endswith(f"/blobs/{cfg2}"):
            return httpx.Response(
                200, json={"rootfs": {"diff_ids": [diff_shared, diff_unique]}}
            )
        if path.endswith(f"/blobs/{cfg3}"):
            return httpx.Response(200, json={"rootfs": {"diff_ids": [diff_cached]}})
        return httpx.Response(404)

    resolver = _resolver(handler)
    refs = [
        f"us-east1-docker.pkg.dev/p/ge/a@{d1}",
        f"us-west1-docker.pkg.dev/p/ge/b@{d2}",
        f"us-west1-docker.pkg.dev/p/ge/c@{d3}",
        "ghcr.io/org/ignored@sha256:" + "f" * 64,
    ]
    # d3 is 100% cached -> 0 bytes (config skipped); d1 skips cached_layer -> 1100;
    # d2 skips shared (already counted in d1) -> cfg2 (200) + unique (500) = 700.
    by_region = await resolver.compressed_layer_bytes_by_region(
        refs, cached_diff_ids={diff_cached}
    )
    assert by_region == {"us-east1": 1100, "us-west1": 700}
    assert (
        await resolver.compressed_layer_bytes_for(refs, cached_diff_ids={diff_cached})
        == 1800
    )
    assert await resolver.compressed_layer_bytes_by_region([]) == {}


def test_registry_region_for_extracts_artifact_registry_region():
    """Parse `<region>-docker.pkg.dev` from host or full image references."""
    from ge_core.gcp_batch.registry import registry_region_for

    assert registry_region_for("us-east1-docker.pkg.dev") == "us-east1"
    assert (
        registry_region_for(None, "us-west1-docker.pkg.dev/p/ge/runner@sha256:abc")
        == "us-west1"
    )
    assert (
        registry_region_for("us-west1-docker.pkg.dev:443/p/ge/runner@sha256:abc")
        == "us-west1"
    )
    assert registry_region_for("us-docker.pkg.dev/p/ge/runner@sha256:abc") == "us"
    assert registry_region_for("ghcr.io/org/app:1", None) is None


async def test_default_https_port_443_ar_ref_meters_and_non_443_refused():
    """Explicit `:443` AR refs normalize to strict HTTPS host; `:8443` stays refused."""
    from ge_core.gcp_batch.registry import registry_region_for

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            200, json={"layers": [{"digest": "sha256:" + "a" * 64, "size": 420}]}
        )

    resolver = _resolver(handler)
    ref_443 = f"us-west1-docker.pkg.dev:443/p/ge/app@{DIGEST}"
    ref_0443 = f"us-west1-docker.pkg.dev:0443/p/ge/app@{DIGEST}"
    ref_00443 = f"us-west1-docker.pkg.dev:00443/p/ge/app@{DIGEST}"
    for canonical_ref in (ref_443, ref_0443, ref_00443):
        seen_urls.clear()
        assert registry_region_for(canonical_ref) == "us-west1"
        assert await resolver.compressed_layer_bytes_by_region([canonical_ref]) == {
            "us-west1": 420
        }
        assert seen_urls == [
            f"https://us-west1-docker.pkg.dev/v2/p/ge/app/manifests/{DIGEST}"
        ]
    assert (
        registry_region_for(f"attacker.example?x=-docker.pkg.dev:443/p/img@{DIGEST}")
        is None
    )
    assert (
        registry_region_for(f"us-west1-docker.pkg.dev:8443/p/ge/app@{DIGEST}") is None
    )
    assert (
        registry_region_for(f"us-west1-docker.pkg.dev:+443/p/ge/app@{DIGEST}") is None
    )
    assert (
        registry_region_for(
            f"us-west1-docker.pkg.dev:\u0664\u0664\u0663/p/ge/app@{DIGEST}"
        )
        is None
    )


async def test_crafted_host_suffix_never_receives_bearer_token():
    """Crafted query/fragment/userinfo/port hosts never pass AR check or get tokens."""
    from ge_core.gcp_batch.registry import MANIFEST_ACCEPT, registry_region_for

    minted: list[str] = []
    sent: list[httpx.Request] = []

    async def token() -> str:
        """Fail if the resolver ever mints a credential for a crafted host."""
        minted.append("tok")
        return "secret-vm-token"

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail if any HTTP request leaves the resolver for a crafted host."""
        sent.append(request)
        return httpx.Response(200)

    resolver = RegistryImageResolver(
        token=token, http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    crafted_refs = [
        f"attacker.example?x=-docker.pkg.dev/p/img@{DIGEST}",
        f"attacker.example#x=-docker.pkg.dev/p/img@{DIGEST}",
        f"user@us-east1-docker.pkg.dev/p/img@{DIGEST}",
        f"us-east1-docker.pkg.dev:8443/p/img@{DIGEST}",
        f"evil.us-east1-docker.pkg.dev/p/img@{DIGEST}",
        f"US-EAST1-docker.pkg.dev/p/img@{DIGEST}",
        f"-us-east1-docker.pkg.dev/p/img@{DIGEST}",
    ]
    for crafted in crafted_refs:
        assert registry_region_for(crafted) is None
        with pytest.raises((ImageResolveError, ValueError)):
            await resolver.confirm(crafted)
        host = crafted.split("/", 1)[0]
        with pytest.raises(ImageResolveError):
            await resolver._bearer(host, "crafted", url=f"https://{host}/v2/p/img")
        assert (
            await resolver._get_json(
                host, "p/img", "manifests", DIGEST, MANIFEST_ACCEPT
            )
            is None
        )
    assert await resolver.compressed_layer_bytes_by_region(crafted_refs) == {}
    # Even if `host` looks valid, a mismatched parsed URL host is refused.
    with pytest.raises(ImageResolveError):
        await resolver._bearer(
            "us-east1-docker.pkg.dev",
            "mismatch",
            url="https://attacker.example/v2/p/img/manifests/latest",
        )
    assert minted == []
    assert sent == []


async def test_compressed_layer_bytes_respects_target_platform():
    """Multi-platform OCI index resolves the requested arm64 vs amd64 child manifest."""
    idx_digest = "sha256:" + "0" * 64
    amd64_digest = "sha256:" + "1" * 64
    arm64_digest = "sha256:" + "2" * 64
    ref = f"us-west1-docker.pkg.dev/p/ge/multi@{idx_digest}"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/manifests/{idx_digest}"):
            return httpx.Response(
                200,
                json={
                    "manifests": [
                        {
                            "digest": amd64_digest,
                            "platform": {"os": "linux", "architecture": "amd64"},
                        },
                        {
                            "digest": arm64_digest,
                            "platform": {
                                "os": "linux",
                                "architecture": "arm64",
                                "variant": "v8",
                            },
                        },
                    ]
                },
            )
        if path.endswith(f"/manifests/{amd64_digest}"):
            return httpx.Response(
                200,
                json={"layers": [{"digest": "sha256:" + "a" * 64, "size": 100}]},
            )
        if path.endswith(f"/manifests/{arm64_digest}"):
            return httpx.Response(
                200,
                json={"layers": [{"digest": "sha256:" + "b" * 64, "size": 900}]},
            )
        return httpx.Response(404)

    resolver = _resolver(handler)
    assert await resolver.compressed_layer_bytes_by_region([ref]) == {"us-west1": 100}
    assert await resolver.compressed_layer_bytes_by_region(
        [ref], platforms={ref: "linux/arm64"}
    ) == {"us-west1": 900}

    # Index listing arm64/v9 before arm64/v8 (or baseline arm64) must not select v9
    # for either `linux/arm64/v8` or `linux/arm64`, while `linux/arm64/v9` selects v9.
    v9_idx = "sha256:" + "3" * 64
    v9_digest = "sha256:" + "4" * 64
    v8_digest = "sha256:" + "5" * 64
    base_idx = "sha256:" + "6" * 64
    v9_ref = f"us-west1-docker.pkg.dev/p/ge/arm-v9-first@{v9_idx}"
    base_ref = f"us-west1-docker.pkg.dev/p/ge/arm-base-second@{base_idx}"

    def v9_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/manifests/{v9_idx}"):
            return httpx.Response(
                200,
                json={
                    "manifests": [
                        {
                            "digest": v9_digest,
                            "platform": {
                                "os": "linux",
                                "architecture": "arm64",
                                "variant": "v9",
                            },
                        },
                        {
                            "digest": v8_digest,
                            "platform": {
                                "os": "linux",
                                "architecture": "arm64",
                                "variant": "v8",
                            },
                        },
                    ]
                },
            )
        if path.endswith(f"/manifests/{base_idx}"):
            return httpx.Response(
                200,
                json={
                    "manifests": [
                        {
                            "digest": v9_digest,
                            "platform": {
                                "os": "linux",
                                "architecture": "arm64",
                                "variant": "v9",
                            },
                        },
                        {
                            "digest": v8_digest,
                            "platform": {"os": "linux", "architecture": "arm64"},
                        },
                    ]
                },
            )
        if path.endswith(f"/manifests/{v9_digest}"):
            return httpx.Response(
                200,
                json={"layers": [{"digest": "sha256:" + "c" * 64, "size": 500}]},
            )
        if path.endswith(f"/manifests/{v8_digest}"):
            return httpx.Response(
                200,
                json={"layers": [{"digest": "sha256:" + "d" * 64, "size": 800}]},
            )
        return httpx.Response(404)

    v9_resolver = _resolver(v9_handler)
    assert await v9_resolver.compressed_layer_bytes_by_region(
        [v9_ref], platforms={v9_ref: "linux/arm64/v8"}
    ) == {"us-west1": 800}
    assert await v9_resolver.compressed_layer_bytes_by_region(
        [v9_ref], platforms={v9_ref: "linux/arm64"}
    ) == {"us-west1": 800}
    assert await v9_resolver.compressed_layer_bytes_by_region(
        [base_ref], platforms={base_ref: "linux/arm64/v8"}
    ) == {"us-west1": 800}
    assert await v9_resolver.compressed_layer_bytes_by_region(
        [base_ref], platforms={base_ref: "linux/arm64"}
    ) == {"us-west1": 800}
    assert await v9_resolver.compressed_layer_bytes_by_region(
        [v9_ref], platforms={v9_ref: "linux/arm64/v9"}
    ) == {"us-west1": 500}

    # Index listing amd64/v3 before amd64/v1 (or baseline amd64) matches amd64/v1
    # for `linux/amd64` and `linux/amd64/v1` while keeping `linux/amd64/v3` distinct.
    amd_idx = "sha256:" + "7" * 64
    v3_digest = "sha256:" + "8" * 64
    v1_digest = "sha256:" + "9" * 64
    amd_ref = f"us-west1-docker.pkg.dev/p/ge/amd-v3-first@{amd_idx}"

    def amd_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/manifests/{amd_idx}"):
            return httpx.Response(
                200,
                json={
                    "manifests": [
                        {
                            "digest": v3_digest,
                            "platform": {
                                "os": "linux",
                                "architecture": "amd64",
                                "variant": "v3",
                            },
                        },
                        {
                            "digest": v1_digest,
                            "platform": {
                                "os": "linux",
                                "architecture": "amd64",
                                "variant": "v1",
                            },
                        },
                    ]
                },
            )
        if path.endswith(f"/manifests/{v3_digest}"):
            return httpx.Response(
                200,
                json={"layers": [{"digest": "sha256:" + "e" * 64, "size": 300}]},
            )
        if path.endswith(f"/manifests/{v1_digest}"):
            return httpx.Response(
                200,
                json={"layers": [{"digest": "sha256:" + "f" * 64, "size": 150}]},
            )
        return httpx.Response(404)

    amd_resolver = _resolver(amd_handler)
    assert await amd_resolver.compressed_layer_bytes_by_region([amd_ref]) == {
        "us-west1": 150
    }
    assert await amd_resolver.compressed_layer_bytes_by_region(
        [amd_ref], platforms={amd_ref: "linux/amd64/v1"}
    ) == {"us-west1": 150}
    assert await amd_resolver.compressed_layer_bytes_by_region(
        [amd_ref], platforms={amd_ref: "linux/amd64/v3"}
    ) == {"us-west1": 300}


async def test_shared_layer_attributes_to_supplying_registry_by_order_and_blobs():
    """Shared blobs across regions attribute to the supplying ref (not lexical east)."""
    west_digest = "sha256:" + "1" * 64
    east_digest = "sha256:" + "2" * 64
    shared_blob = "sha256:" + "a" * 64
    west_blob = "sha256:" + "b" * 64
    east_blob = "sha256:" + "c" * 64
    west_ref = f"us-west1-docker.pkg.dev/p/ge/w@{west_digest}"
    east_ref = f"us-east1-docker.pkg.dev/p/ge/e@{east_digest}"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/manifests/{west_digest}"):
            return httpx.Response(
                200,
                json={
                    "layers": [
                        {"digest": shared_blob, "size": 500_000_000},
                        {"digest": west_blob, "size": 10_000_000},
                    ]
                },
            )
        if path.endswith(f"/manifests/{east_digest}"):
            return httpx.Response(
                200,
                json={
                    "layers": [
                        {"digest": shared_blob, "size": 500_000_000},
                        {"digest": east_blob, "size": 10_000_000},
                    ]
                },
            )
        return httpx.Response(404)

    resolver = _resolver(handler)
    # 1. Ordered [west, east] assigns shared 500 MB to us-west1, not lexical us-east1.
    assert await resolver.compressed_layer_bytes_by_region([west_ref, east_ref]) == {
        "us-west1": 510_000_000,
        "us-east1": 10_000_000,
    }
    # 2. Even if east appears first (concurrent finish), transferred_blobs attributes
    # the shared 500 MB blob strictly to west where BuildKit downloaded it.
    assert await resolver.compressed_layer_bytes_by_region(
        [east_ref, west_ref],
        transferred_blobs={
            west_ref: [shared_blob, west_blob],
            east_ref: [east_blob],
        },
    ) == {
        "us-west1": 510_000_000,
        "us-east1": 10_000_000,
    }

    # 3. Same multi-platform index pulled for BOTH amd64 and arm64 in one builder
    # via `targets=` deduplicates their shared 100 MB layer once (120 MB, not 220 MB).
    idx_digest = "sha256:" + "9" * 64
    amd_m = "sha256:" + "3" * 64
    arm_m = "sha256:" + "4" * 64
    shared_100 = "sha256:" + "5" * 64
    amd_10 = "sha256:" + "6" * 64
    arm_10 = "sha256:" + "7" * 64
    multi_ref = f"us-west1-docker.pkg.dev/p/ge/multi-shared@{idx_digest}"

    def multi_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/manifests/{idx_digest}"):
            return httpx.Response(
                200,
                json={
                    "manifests": [
                        {
                            "digest": amd_m,
                            "platform": {"os": "linux", "architecture": "amd64"},
                        },
                        {
                            "digest": arm_m,
                            "platform": {"os": "linux", "architecture": "arm64"},
                        },
                    ]
                },
            )
        if path.endswith(f"/manifests/{amd_m}"):
            return httpx.Response(
                200,
                json={
                    "layers": [
                        {"digest": shared_100, "size": 100_000_000},
                        {"digest": amd_10, "size": 10_000_000},
                    ]
                },
            )
        if path.endswith(f"/manifests/{arm_m}"):
            return httpx.Response(
                200,
                json={
                    "layers": [
                        {"digest": shared_100, "size": 100_000_000},
                        {"digest": arm_10, "size": 10_000_000},
                    ]
                },
            )
        return httpx.Response(404)

    multi_resolver = _resolver(multi_handler)
    assert await multi_resolver.compressed_layer_bytes_by_region(
        targets=[(multi_ref, "linux/amd64"), (multi_ref, "linux/arm64")],
        transferred_blobs={
            (multi_ref, "linux/amd64"): [shared_100, amd_10],
            (multi_ref, "linux/arm64"): [arm_10],
        },
    ) == {"us-west1": 120_000_000}

    # 4. Canonical platform identity matches linux/amd64 <-> linux/amd64/v1 and
    # linux/arm64 <-> linux/arm64/v8 in transferred_blobs while keeping v3 distinct.
    assert await multi_resolver.compressed_layer_bytes_by_region(
        targets=[(multi_ref, "linux/amd64"), (multi_ref, "linux/arm64")],
        transferred_blobs={
            (multi_ref, "linux/amd64/v1"): [shared_100, amd_10],
            (multi_ref, "linux/arm64/v8"): [arm_10],
        },
    ) == {"us-west1": 120_000_000}
    assert (
        await multi_resolver.compressed_layer_bytes_by_region(
            targets=[(multi_ref, "linux/amd64")],
            transferred_blobs={
                (multi_ref, "linux/amd64/v3"): [shared_100, amd_10],
            },
        )
        == {}
    )

    # 5. `exclude_blobs` + `seen_blobs_out` deduplicate shared blobs across
    # separate host fallback batches.
    host_seen: set[str] = set()
    assert await multi_resolver.compressed_layer_bytes_by_region(
        targets=[(multi_ref, "linux/amd64")],
        seen_blobs_out=host_seen,
    ) == {"us-west1": 110_000_000}
    assert shared_100 in host_seen
    assert await multi_resolver.compressed_layer_bytes_by_region(
        targets=[(multi_ref, "linux/arm64")],
        exclude_blobs=host_seen,
        seen_blobs_out=host_seen,
    ) == {"us-west1": 10_000_000}

    # 6. Failed `_config_diff_ids` lookup with a nonempty `cached_diff_ids`
    # baseline returns `None` (unknown transfer usage) instead of billing
    # already-cached layers as uncached bytes.
    cfg_digest = "sha256:" + "9" * 64
    cached_diff = "sha256:" + "a" * 64
    new_diff = "sha256:" + "b" * 64
    cached_ref = f"us-west1-docker.pkg.dev/p/ge/cached@{amd_m}"
    cfg_status = [200]
    cfg_diffs = [[cached_diff, new_diff]]

    def cache_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/manifests/{amd_m}"):
            return httpx.Response(
                200,
                json={
                    "config": {"digest": cfg_digest, "size": 0},
                    "layers": [
                        {"digest": "sha256:" + "c" * 64, "size": 500_000_000},
                        {"digest": "sha256:" + "d" * 64, "size": 100_000_000},
                    ],
                },
            )
        if path.endswith(f"/blobs/{cfg_digest}"):
            if cfg_status[0] != 200:
                return httpx.Response(cfg_status[0])
            return httpx.Response(
                200, json={"rootfs": {"type": "layers", "diff_ids": cfg_diffs[0]}}
            )
        return httpx.Response(404)

    cache_resolver = _resolver(cache_handler)
    assert await cache_resolver.compressed_layer_bytes_by_region(
        [cached_ref], cached_diff_ids={cached_diff}
    ) == {"us-west1": 100_000_000}
    cfg_status[0] = 500
    assert (
        await cache_resolver.compressed_layer_bytes_by_region(
            [cached_ref], cached_diff_ids={cached_diff}
        )
        is None
    )
    cfg_status[0] = 404
    assert (
        await cache_resolver.compressed_layer_bytes_by_region(
            [cached_ref], cached_diff_ids={cached_diff}
        )
        is None
    )
    cfg_status[0] = 200
    cfg_diffs[0] = [cached_diff]
    assert (
        await cache_resolver.compressed_layer_bytes_by_region(
            [cached_ref], cached_diff_ids={cached_diff}
        )
        is None
    )
