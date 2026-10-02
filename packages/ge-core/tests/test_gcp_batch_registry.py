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


def _resolver(handler, *, clock=None) -> RegistryImageResolver:
    async def token() -> str:
        return "tok"

    return RegistryImageResolver(
        token=token,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        **({"clock": clock} if clock else {}),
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


async def test_resolution_is_cached_for_the_ttl_then_asked_again() -> None:
    calls = 0
    now = [0.0]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})

    resolver = _resolver(handler, clock=lambda: now[0])
    await resolver.digest_for(REF)
    await resolver.digest_for(REF)
    assert calls == 1
    now[0] = 301.0
    await resolver.digest_for(REF)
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


async def test_labels_for_reads_the_baked_label() -> None:
    handler = _label_handler({LABEL: "abc123", "other": "x"})
    resolved = (await _resolver(handler).labels_for(REF)).get(LABEL)
    assert resolved == "abc123"


async def test_labels_for_a_digest_reference_needs_no_head() -> None:
    calls: list[httpx.Request] = []
    handler = _label_handler({LABEL: "abc123"}, calls=calls)
    digest_ref = f"us-east1-docker.pkg.dev/proj/ge/batch-runner@{DIGEST}"
    resolved = (await _resolver(handler).labels_for(digest_ref)).get(LABEL)
    assert resolved == "abc123"
    assert all(c.method != "HEAD" for c in calls)


async def test_labels_for_follows_the_blob_redirect() -> None:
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

    assert (await _resolver(handler).labels_for(REF)).get(LABEL) == "abc123"


async def test_labels_for_lacks_a_label_the_image_never_baked() -> None:
    handler = _label_handler({"other": "x"})
    assert (await _resolver(handler).labels_for(REF)).get(LABEL) is None


async def test_labels_for_selects_the_linux_amd64_platform() -> None:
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

    assert (await _resolver(handler).labels_for(REF)).get(LABEL) == "amd64-hash"


async def test_labels_for_raises_on_an_unreadable_registry() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})
        return httpx.Response(500)

    with pytest.raises(ImageResolveError, match="labels unreadable"):
        (await _resolver(broken).labels_for(REF)).get(LABEL)


async def test_an_unreadable_registry_is_not_cached_as_an_unlabeled_image() -> None:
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
        (await resolver.labels_for(REF)).get(LABEL)
    assert (await resolver.labels_for(REF)).get(LABEL) == "abc123"


async def test_labels_for_is_cached_per_digest() -> None:
    calls: list[httpx.Request] = []
    handler = _label_handler({LABEL: "abc123"}, calls=calls)
    resolver = _resolver(handler)
    (await resolver.labels_for(REF)).get(LABEL)
    (await resolver.labels_for(REF)).get(LABEL)
    manifest_gets = [c for c in calls if c.method == "GET"]
    assert len(manifest_gets) == 2  # one manifest GET + one blob GET, once only


async def test_labels_for_returns_every_config_label() -> None:
    """233a: `labels_for` reads the full dict, not one label."""
    from ge_core.gcp_batch.manifest import BUILT_AT_LABEL, SOURCE_COMMIT_LABEL

    handler = _label_handler(
        {
            LABEL: "abc123",
            SOURCE_COMMIT_LABEL: "deadbeef",
            BUILT_AT_LABEL: "2026-09-09T00:00:00Z",
        }
    )
    labels = await _resolver(handler).labels_for(REF)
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
        (await _resolver(handler).labels_for(REF)).get(LABEL)


async def test_a_token_refresh_failure_reads_as_unreadable_not_a_crash() -> None:
    """Codex (PR 252): the token provider runs inside the guarded read, so a
    refresh error becomes ImageResolveError instead of aborting the submit."""

    async def broken_token() -> str:
        raise RuntimeError("refresh failed")

    digest_ref = f"us-east1-docker.pkg.dev/proj/ge/batch-runner@{DIGEST}"
    resolver = RegistryImageResolver(token=broken_token)
    with pytest.raises(ImageResolveError, match="labels unreadable"):
        (await resolver.labels_for(digest_ref)).get(LABEL)


async def test_a_token_failure_during_tag_resolution_is_an_image_resolve_error() -> (
    None
):
    """Devin (PR 252): the HEAD path refreshes the token too; its failure must be
    ImageResolveError so the runner falls back to launching the tag."""

    async def broken_token() -> str:
        raise RuntimeError("refresh failed")

    with pytest.raises(ImageResolveError, match="token"):
        await RegistryImageResolver(token=broken_token).digest_for(REF)


def test_forget_drops_only_the_named_tag_resolution() -> None:
    from ge_core.gcp_batch.registry import RegistryImageResolver

    async def token() -> str:
        return "t"

    resolver = RegistryImageResolver(token=token)
    resolver._cache["reg.io/p/a:main"] = (1e12, "reg.io/p/a@sha256:" + "1" * 64)
    resolver._cache["reg/p/b:main"] = (1e12, "reg/p/b@sha256:" + "2" * 64)
    resolver.forget("reg.io/p/a:main")
    resolver.forget("reg/p/missing:main")
    assert list(resolver._cache) == ["reg/p/b:main"]


async def test_forget_during_an_in_flight_lookup_is_not_repopulated() -> None:
    """Round 4: a lookup started before forget() must not write the old digest back."""
    import asyncio

    from ge_core.gcp_batch.registry import RegistryImageResolver

    async def token() -> str:
        return "t"

    resolver = RegistryImageResolver(token=token)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_head(host: str, path: str, tag: str) -> str:
        started.set()
        await release.wait()
        return "sha256:" + "0" * 64

    resolver._head = slow_head  # type: ignore[method-assign]
    lookup = asyncio.create_task(resolver.digest_for("reg.io/p/a:main"))
    await started.wait()
    resolver.forget("reg.io/p/a:main")
    release.set()
    assert await lookup == "reg.io/p/a@sha256:" + "0" * 64
    assert "reg.io/p/a:main" not in resolver._cache


async def test_entrypoint_for_reads_the_image_config() -> None:
    """The image states which runner it starts; a GCP launch reads it before running."""
    entrypoint = ["python", "/opt/ge/runner_bootstrap.py", "ge_core.aws_batch.runner"]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST})
        if path.endswith(f"/manifests/{DIGEST}"):
            return httpx.Response(
                200, json={"config": {"digest": CONFIG_DIGEST}, "layers": []}
            )
        if path.endswith(f"/blobs/{CONFIG_DIGEST}"):
            config = {"Labels": {LABEL: "abc123"}, "Entrypoint": entrypoint}
            return httpx.Response(200, json={"config": config})
        raise AssertionError(f"unexpected request: {request.method} {path}")

    resolver = _resolver(handler)
    assert await resolver.entrypoint_for(REF) == entrypoint
    assert (await resolver.labels_for(REF)).get(LABEL) == "abc123"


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
async def test_fresh_resolution_checks_missing_manifests_despite_cached_metadata(
    pinned,
):
    """A fresh availability probe ignores tag and immutable config caches."""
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
    assert await resolver.labels_for(digest_ref) == {LABEL: "abc123"}
    available[0] = False
    with pytest.raises(ImageMissingError):
        await resolver.fresh_digest_for(digest_ref if pinned else REF)
    assert calls[-1].method == "HEAD"
    assert calls[-1].url.path.endswith(DIGEST if pinned else "main")
    assert await resolver.labels_for(digest_ref) == {LABEL: "abc123"}


async def test_fresh_resolution_seeds_cache_but_pinned_checks_stay_uncached():
    """A fresh tag seeds launch cache while fresh digest HEADs remain uncached."""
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
    assert len(calls) == 2
    assert calls[0].url.path.endswith("main")
    assert calls[1].url.path.endswith(DIGEST)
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


async def test_fresh_resolution_replaces_an_existing_cached_tag_for_launch():
    """The ordinary launch lookup uses the digest proven by its fresh gate."""
    digest = [DIGEST]
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Return the tag's current immutable digest."""
        calls.append(request)
        return httpx.Response(200, headers={"Docker-Content-Digest": digest[0]})

    resolver = _resolver(handler)
    old = await resolver.digest_for(REF)
    digest[0] = "sha256:" + "e" * 64
    fresh = await resolver.fresh_digest_for(REF)
    assert fresh != old
    assert await resolver.digest_for(REF) == fresh
    assert len(calls) == 2


async def test_fresh_resolution_fences_an_older_inflight_tag_lookup():
    """An earlier ordinary lookup cannot overwrite the fresh gate's result."""
    import asyncio

    now = [0.0]
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        """Delay the older cache refresh until the fresh probe has completed."""
        nonlocal calls
        calls += 1
        ordinal = calls
        if ordinal == 2:
            started.set()
            await finish.wait()
        digest = "sha256:" + "e" * 64 if ordinal == 3 else DIGEST
        return httpx.Response(200, headers={"Docker-Content-Digest": digest})

    resolver = _resolver(handler, clock=lambda: now[0])
    await resolver.digest_for(REF)
    now[0] = 301.0
    older = asyncio.create_task(resolver.digest_for(REF))
    await started.wait()
    fresh = await resolver.fresh_digest_for(REF)
    finish.set()
    assert await older != fresh
    assert await resolver.digest_for(REF) == fresh
    assert calls == 3


async def test_first_fresh_tag_resolution_seeds_the_launch_cache():
    """A cold fresh probe prevents launch from resolving a repointed tag."""
    digest = [DIGEST]
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Return the tag's current digest for every manifest HEAD."""
        calls.append(request)
        return httpx.Response(200, headers={"Docker-Content-Digest": digest[0]})

    resolver = _resolver(handler)
    fresh = await resolver.fresh_digest_for(REF)
    digest[0] = "sha256:" + "e" * 64
    assert await resolver.digest_for(REF) == fresh
    assert len(calls) == 1


@pytest.mark.parametrize("first_completed", [0, 1])
async def test_each_overlapping_fresh_resolution_seeds_the_launch_cache(
    first_completed,
):
    """Every fresh completion replaces the cache, regardless of HEAD start order."""
    import asyncio

    started = [asyncio.Event(), asyncio.Event()]
    finish = [asyncio.Event(), asyncio.Event()]
    digests = [DIGEST, "sha256:" + "e" * 64]
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        """Hold both tag HEADs until the test chooses their completion order."""
        nonlocal calls
        ordinal = calls
        calls += 1
        started[ordinal].set()
        await finish[ordinal].wait()
        return httpx.Response(200, headers={"Docker-Content-Digest": digests[ordinal]})

    resolver = _resolver(handler)
    lookups = [asyncio.create_task(resolver.fresh_digest_for(REF))]
    await started[0].wait()
    lookups.append(asyncio.create_task(resolver.fresh_digest_for(REF)))
    await started[1].wait()
    for ordinal in (first_completed, 1 - first_completed):
        finish[ordinal].set()
        fresh = await lookups[ordinal]
        assert await resolver.digest_for(REF) == fresh
    assert calls == 2


async def test_forget_fences_a_fresh_resolution_but_not_its_replacement():
    """A forgotten fresh HEAD cannot overwrite a later verified replacement."""
    import asyncio

    started = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        """Let a post-forget probe complete before the forgotten probe."""
        nonlocal calls
        calls += 1
        ordinal = calls
        if ordinal == 1:
            started.set()
            await finish.wait()
        digest = DIGEST if ordinal == 1 else "sha256:" + "e" * 64
        return httpx.Response(200, headers={"Docker-Content-Digest": digest})

    resolver = _resolver(handler)
    forgotten = asyncio.create_task(resolver.fresh_digest_for(REF))
    await started.wait()
    resolver.forget(REF)
    replacement = await resolver.fresh_digest_for(REF)
    finish.set()
    assert await forgotten != replacement
    assert await resolver.digest_for(REF) == replacement
    assert calls == 2


def test_missing_manifest_exception_is_public():
    """Callers can import the typed manifest-absence exception publicly."""
    from ge_core.gcp_batch import registry

    assert "ImageMissingError" in registry.__all__
