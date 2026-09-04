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
