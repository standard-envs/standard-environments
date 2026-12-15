"""The runner image is a tag resolved at launch, never a digest pinned in .env."""

from __future__ import annotations

import asyncio
import hashlib
import json

import httpx
import pytest

from ge_core.gcp_batch import registry as registry_module
from ge_core.gcp_batch.registry import (
    ImageResolveError,
    ObservedLayerBytes,
    PullEvidence,
    RegistryImageResolver,
    registry_region_for,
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


# -- observed layer bytes (STA-984) --------------------------------------------

HOST = "us-east1-docker.pkg.dev"
EU_HOST = "europe-west1-docker.pkg.dev"
INDEX_TYPE = "application/vnd.oci.image.index.v1+json"
MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"
LAYER_TYPE = "application/vnd.oci.image.layer.v1.tar+gzip"
AMD64: dict[str, object] = {"os": "linux", "architecture": "amd64"}


def _blob(fill: str) -> str:
    """A full sha256 digest whose hex is *fill* repeated to 64 characters."""
    return "sha256:" + (fill * 64)[:64]


def _layer(digest: str, size: object) -> dict[str, object]:
    """One manifest layer descriptor."""
    return {"mediaType": LAYER_TYPE, "digest": digest, "size": size}


def _config_blob(config: dict[str, object]) -> tuple[str, int]:
    """Serve *config* as a config blob from every `_Registry`; its digest and size."""
    body = json.dumps(config, sort_keys=True).encode()
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    CONFIG_BLOBS[digest] = body
    return digest, len(body)


CONFIG_TYPE = "application/vnd.oci.image.config.v1+json"
CONFIG_BLOBS: dict[str, bytes] = {}
IMAGE_CONFIG = _config_blob({**AMD64, "config": {}})[0]


def _image(
    *layers: object, config: dict[str, object] | None = None
) -> dict[str, object]:
    """A platform manifest with *layers* and a served config blob, linux/amd64
    unless *config* is given."""
    digest, size = _config_blob(config or {**AMD64, "config": {}})
    return {
        "schemaVersion": 2,
        "mediaType": MANIFEST_TYPE,
        "config": {"mediaType": CONFIG_TYPE, "digest": digest, "size": size},
        "layers": list(layers),
    }


def _index(*entries: tuple[dict[str, object], str]) -> dict[str, object]:
    """An image index listing each `(platform, manifest digest)` entry."""
    return {
        "schemaVersion": 2,
        "mediaType": INDEX_TYPE,
        "manifests": [
            {"mediaType": MANIFEST_TYPE, "digest": digest, "size": 1, "platform": p}
            for p, digest in entries
        ],
    }


class _Registry:
    """Serves manifests by `(host, repository, digest)`, and `_image` config blobs,
    and records each request."""

    def __init__(self) -> None:
        """Start with no manifests and no requests."""
        self.bodies: dict[tuple[str, str, str], bytes] = {}
        self.failures: dict[str, httpx.Response | BaseException] = {}
        self.requests: list[httpx.Request] = []

    def add(self, host: str, repository: str, document: dict[str, object]) -> str:
        """Store *document* and return the digest of its exact bytes."""
        body = json.dumps(document, sort_keys=True).encode()
        return self.add_body(host, repository, body)

    def add_body(self, host: str, repository: str, body: bytes) -> str:
        """Store *body* as served and return the digest of its exact bytes."""
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        self.bodies[(host, repository, digest)] = body
        return digest

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Answer a manifest or blob GET from the stored bodies."""
        self.requests.append(request)
        place, _, digest = request.url.path.removeprefix("/v2/").rpartition("/")
        repository, _, kind = place.rpartition("/")
        failure = self.failures.get(digest)
        if isinstance(failure, BaseException):
            raise failure
        if failure is not None:
            return failure
        body = self.bodies.get((request.url.host, repository, digest))
        if body is None and kind == "blobs":
            body = CONFIG_BLOBS.get(digest)
        return (
            httpx.Response(404) if body is None else httpx.Response(200, content=body)
        )


def _pull(
    reference: str,
    layers: set[str],
    *,
    digest: str | None = None,
    platform: str = "linux/amd64",
) -> PullEvidence:
    """Evidence that one pull of *reference* reported *layers* fetched."""
    return PullEvidence(reference, platform, digest, frozenset(layers))


def _offline_resolver(minted: list[str] | None = None) -> RegistryImageResolver:
    """A resolver that fails the test on any registry request."""

    async def token() -> str:
        """Record a minted token."""
        if minted is not None:
            minted.append("tok")
        return "tok"

    def handler(request: httpx.Request) -> httpx.Response:
        """No request may leave the resolver."""
        raise AssertionError(f"unexpected registry request {request.url}")

    return RegistryImageResolver(
        token=token, http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


async def test_unknown_evidence_returns_none_without_a_registry_request() -> None:
    """Evidence None stays unknown: no token is minted and no registry is read."""
    minted: list[str] = []
    assert await _offline_resolver(minted).observed_layer_bytes(None) is None
    assert minted == []


async def test_a_pull_that_reported_no_layers_is_a_verified_zero_offline() -> None:
    """A cached pull (STA-998 example 1) bills nothing, whatever the NIC saw."""
    cached = _pull(f"{HOST}/proj/ge/app:1", set(), digest=_blob("9"))
    for evidence in ([], [cached]):
        result = await _offline_resolver().observed_layer_bytes(evidence)
        assert result == ObservedLayerBytes(by_region={}, withheld=frozenset())


async def test_short_ids_resolve_in_the_pinned_index_for_the_exact_platform() -> None:
    """Docker short IDs bill through the pinned index's amd64 manifest in two GETs."""
    registry = _Registry()
    amd64 = registry.add(
        HOST,
        "proj/ge/app",
        _image(
            _layer(_blob("a"), 1_000), _layer(_blob("b"), 2_000), _layer(_blob("d"), 9)
        ),
    )
    arm64 = registry.add(HOST, "proj/ge/app", _image(_layer(_blob("e"), 4_000)))
    attestation = registry.add(HOST, "proj/ge/app", _image())
    index = registry.add(
        HOST,
        "proj/ge/app",
        _index(
            ({"os": "linux", "architecture": "arm64"}, arm64),
            (AMD64, amd64),
            ({"os": "unknown", "architecture": "unknown"}, attestation),
        ),
    )
    pull = _pull(f"{HOST}/proj/ge/app:1", {"a" * 12, "b" * 12}, digest=index)

    result = await _resolver(registry.handler).observed_layer_bytes([pull])

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 3_000}, withheld=frozenset()
    )
    assert [r.url.path for r in registry.requests] == [
        f"/v2/proj/ge/app/manifests/{index}",
        f"/v2/proj/ge/app/manifests/{amd64}",
    ]
    assert all(r.method == "GET" for r in registry.requests)
    assert registry.requests[0].headers["authorization"] == "Bearer tok"


async def test_a_layer_shared_or_repeated_across_one_stores_pulls_bills_once() -> None:
    """A digest reported by several pulls or twice in one manifest bills once."""
    registry = _Registry()
    app = registry.add(
        HOST,
        "proj/ge/app",
        _image(_layer(_blob("a"), 1_000), _layer(_blob("b"), 2_000)),
    )
    tool = registry.add(
        HOST,
        "proj/ge/tool",
        _image(
            _layer(_blob("a"), 1_000),
            _layer(_blob("f"), 5_000),
            _layer(_blob("f"), 5_000),
        ),
    )
    evidence = [
        _pull(f"{HOST}/proj/ge/app@{app}", {_blob("a"), _blob("b")}),
        _pull(
            f"{HOST}/proj/ge/tool:2", {_blob("a"), "a" * 12, _blob("f")}, digest=tool
        ),
        _pull(f"{HOST}/proj/ge/app@{app}", {_blob("a")}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 8_000}, withheld=frozenset()
    )
    assert [r.url.path for r in registry.requests] == [
        f"/v2/proj/ge/app/manifests/{app}",
        f"/v2/proj/ge/app/blobs/{IMAGE_CONFIG}",
        f"/v2/proj/ge/tool/manifests/{tool}",
        f"/v2/proj/ge/tool/blobs/{IMAGE_CONFIG}",
    ]


async def test_a_pull_without_a_pinned_manifest_is_withheld_without_requests() -> None:
    """A tag may have moved since the pull, so it is never read at billing time."""
    printed = _blob("1")
    evidence = [
        _pull(f"{HOST}/proj/ge/app:1", {"a" * 12}),
        _pull(f"{HOST}/proj/ge/app@{_blob('2')}", {"b" * 12}, digest=printed),
        _pull(f"{HOST}/proj/ge/app:1", {"d" * 12}, digest="sha256:" + "A" * 64),
        _pull(f"{HOST}/proj/ge/app:1", {"e" * 12}, digest="sha256:abc"),
    ]

    result = await _offline_resolver().observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={}, withheld=frozenset({"a" * 12, "b" * 12, "d" * 12, "e" * 12})
    )


async def test_a_manifest_whose_bytes_do_not_match_its_digest_is_withheld() -> None:
    """An image or index whose bytes do not hash to its pinned digest bills nothing."""
    registry = _Registry()
    image = registry.add(HOST, "proj/ge/app", _image(_layer(_blob("a"), 1_000)))
    tampered_image = registry.add(HOST, "proj/ge/app", _image(_layer(_blob("b"), 50)))
    index = registry.add(HOST, "proj/ge/app", _index((AMD64, tampered_image)))
    tampered_index = registry.add(HOST, "proj/ge/app", _index((AMD64, image)))
    for key in [k for k in registry.bodies if k[2] in (tampered_image, tampered_index)]:
        registry.bodies[key] = registry.bodies[key].replace(b'"size"', b'"size" ')
    evidence = [
        _pull(f"{HOST}/proj/ge/app@{index}", {"b" * 12}),
        _pull(f"{HOST}/proj/ge/app@{tampered_index}", {"a" * 12}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={}, withheld=frozenset({"a" * 12, "b" * 12})
    )


@pytest.mark.parametrize(
    "bad",
    [
        "ab" * 6,
        "9" * 12,
        "E" * 12,
        "e" * 6,
        "sha256:" + "e" * 12,
        IMAGE_CONFIG[7:19],
        IMAGE_CONFIG,
    ],
)
async def test_an_ambiguous_config_unmatched_or_malformed_id_withholds_its_pull(
    bad: str,
) -> None:
    """One ID matching two layers, the config, nothing or no valid form withholds
    every ID its pull reported, and a separate pull keeps its bytes."""
    registry = _Registry()
    twin_a, twin_b = "sha256:" + "ab" * 6 + "0" * 52, "sha256:" + "ab" * 6 + "1" * 52
    image = registry.add(
        HOST,
        "proj/ge/app",
        _image(
            _layer(twin_a, 10),
            _layer(twin_b, 20),
            _layer(_blob("e"), 30),
            _layer("sha256:" + IMAGE_CONFIG[7:19] + "1" * 52, 40),
        ),
    )
    tool = registry.add(HOST, "proj/ge/tool", _image(_layer(_blob("f"), 7)))
    evidence = [
        _pull(f"{HOST}/proj/ge/app@{image}", {bad, "e" * 12}),
        _pull(f"{HOST}/proj/ge/tool@{tool}", {"f" * 12}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 7}, withheld=frozenset({bad, "e" * 12})
    )


GOOD_A = _layer(_blob("a"), 100)
MALFORMED_IMAGES: dict[str, dict[str, object]] = {
    "short digest": _image(_layer("sha256:" + "a" * 12, 100)),
    "other algorithm": _image(_layer("other:" + "a" * 64, 100)),
    "colliding short digest": _image(GOOD_A, _layer("sha256:" + "a" * 12, 100)),
    "uppercase digest": _image(GOOD_A, _layer("sha256:" + "B" * 64, 1)),
    "list digest": _image(GOOD_A, {"mediaType": LAYER_TYPE, "digest": [], "size": 1}),
    "no digest": _image(GOOD_A, {"mediaType": LAYER_TYPE, "size": 5}),
    "not a descriptor": _image(GOOD_A, "not-a-descriptor"),
    "float size": _image(GOOD_A, _layer(_blob("b"), 1.0)),
    "bool size": _image(GOOD_A, _layer(_blob("b"), True)),
    "negative size": _image(GOOD_A, _layer(_blob("b"), -1)),
    "string size": _image(GOOD_A, _layer(_blob("b"), "7")),
    "two sizes": _image(GOOD_A, _layer(_blob("a"), 101)),
    "layers not a list": {**_image(), "layers": GOOD_A},
    "config short digest": {**_image(GOOD_A), "config": _layer("sha256:abc", 700)},
    "no config": {"schemaVersion": 2, "mediaType": MANIFEST_TYPE, "layers": [GOOD_A]},
}


@pytest.mark.parametrize("via_index", [False, True])
@pytest.mark.parametrize("case", MALFORMED_IMAGES)
async def test_a_malformed_image_manifest_withholds_its_whole_pull(
    case: str, via_index: bool
) -> None:
    """A hash-correct manifest with any malformed descriptor, pulled directly or via
    an index, bills nothing for its pull, and a separate pull keeps its bytes."""
    registry = _Registry()
    image = registry.add(HOST, "proj/ge/app", MALFORMED_IMAGES[case])
    if via_index:
        image = registry.add(HOST, "proj/ge/app", _index((AMD64, image)))
    tool = registry.add(HOST, "proj/ge/tool", _image(_layer(_blob("f"), 7)))
    evidence = [
        _pull(f"{HOST}/proj/ge/app@{image}", {"a" * 12}),
        _pull(f"{HOST}/proj/ge/tool@{tool}", {"f" * 12}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 7}, withheld=frozenset({"a" * 12})
    )


@pytest.mark.parametrize("app_first", [True, False])
async def test_conflicting_sizes_for_one_blob_are_withheld_in_either_order(
    app_first: bool,
) -> None:
    """A blob given two sizes, by pulls in either order or one manifest, is withheld."""
    registry = _Registry()
    app = registry.add(
        HOST,
        "proj/ge/app",
        _image(_layer(_blob("a"), 1_000), _layer(_blob("b"), 2_000)),
    )
    tool = registry.add(HOST, "proj/ge/tool", _image(_layer(_blob("a"), 1_001)))
    twice = registry.add(
        HOST, "proj/ge/twice", _image(_layer(_blob("d"), 3), _layer(_blob("d"), 4))
    )
    pulls = [
        _pull(f"{HOST}/proj/ge/app@{app}", {"a" * 12, "b" * 12}),
        _pull(f"{HOST}/proj/ge/tool@{tool}", {_blob("a")}),
    ]
    evidence = [*(pulls if app_first else pulls[::-1])]
    evidence.append(_pull(f"{HOST}/proj/ge/twice@{twice}", {"d" * 12}))

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 2_000},
        withheld=frozenset({"a" * 12, _blob("a"), "d" * 12}),
    )


@pytest.mark.parametrize(
    ("entries", "platform", "billed"),
    [
        ([(AMD64, "m"), ({**AMD64, "variant": "v3"}, "n")], "linux/amd64", False),
        ([({**AMD64, "variant": "v3"}, "n")], "linux/amd64", False),
        ([({**AMD64, "variant": "v1"}, "m")], "linux/amd64", True),
        ([({"os": "linux", "architecture": "x86_64"}, "m")], "linux/amd64", True),
        ([({"os": "linux", "architecture": "arm64"}, "m")], "linux/arm64/v8", True),
        ([({"os": "linux", "architecture": "arm64"}, "m")], "linux/aarch64", True),
        (
            [
                ({"os": "linux", "architecture": "arm64"}, "m"),
                ({"os": "linux", "architecture": "arm64", "variant": "v8"}, "n"),
            ],
            "linux/arm64",
            False,
        ),
        ([(AMD64, "m"), (AMD64, "m")], "linux/amd64", True),
        ([(AMD64, "m")], "linux/s390x", False),
        ([(AMD64, "m")], "linux", False),
        ([(AMD64, "m")], "", False),
        ([(AMD64, "m")], "linux/amd64/", False),
        ([(AMD64, "m")], "linux//v1", False),
        ([(AMD64, "m")], "/amd64", False),
        ([({**AMD64, "variant": ""}, "m")], "linux/amd64", False),
        ([({**AMD64, "variant": "v1"}, "m")], "linux/amd64/v1", True),
    ],
)
async def test_only_one_exact_platform_entry_selects_the_pulled_manifest(
    entries: list[tuple[dict[str, object], str]], platform: str, billed: bool
) -> None:
    """An index bills only through its one entry for the exact platform."""
    registry = _Registry()
    images = {
        "m": registry.add(HOST, "proj/ge/app", _image(_layer(_blob("a"), 100))),
        "n": registry.add(
            HOST, "proj/ge/app", _image(_layer(_blob("a"), 100), _layer(_blob("b"), 1))
        ),
    }
    index = registry.add(
        HOST, "proj/ge/app", _index(*[(p, images[name]) for p, name in entries])
    )

    result = await _resolver(registry.handler).observed_layer_bytes(
        [_pull(f"{HOST}/proj/ge/app@{index}", {"a" * 12}, platform=platform)]
    )

    assert result == (
        ObservedLayerBytes(by_region={"us-east1": 100}, withheld=frozenset())
        if billed
        else ObservedLayerBytes(by_region={}, withheld=frozenset({"a" * 12}))
    )


MALFORMED_ENTRIES: dict[str, dict[str, object]] = {
    "list digest, same platform": {"digest": [], "platform": AMD64},
    "short digest, same platform": {"digest": "sha256:abc", "platform": AMD64},
    "blank variant": {"digest": _blob("9"), "platform": {**AMD64, "variant": ""}},
    "blank architecture": {
        "digest": _blob("9"),
        "platform": {**AMD64, "architecture": " "},
    },
    "no platform": {"digest": _blob("9")},
    "no size": {"digest": _blob("9"), "platform": AMD64, "size": None},
    "list digest, other platform": {
        "digest": [],
        "platform": {"os": "linux", "architecture": "arm64"},
    },
}


@pytest.mark.parametrize("case", MALFORMED_ENTRIES)
async def test_a_malformed_index_entry_withholds_its_pull_without_raising(
    case: str,
) -> None:
    """An index with one malformed entry beside the good amd64 entry withholds its
    pull rather than guessing or raising, and a separate pull keeps its bytes."""
    registry = _Registry()
    image = registry.add(HOST, "proj/ge/app", _image(_layer(_blob("a"), 100)))
    index = _index((AMD64, image))
    entries = index["manifests"]
    assert isinstance(entries, list)
    entries.append({"mediaType": MANIFEST_TYPE, "size": 1, **MALFORMED_ENTRIES[case]})
    pinned = registry.add(HOST, "proj/ge/app", index)
    tool = registry.add(HOST, "proj/ge/tool", _image(_layer(_blob("f"), 7)))
    evidence = [
        _pull(f"{HOST}/proj/ge/app@{pinned}", {"a" * 12}),
        _pull(f"{HOST}/proj/ge/tool@{tool}", {"f" * 12}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 7}, withheld=frozenset({"a" * 12})
    )


@pytest.mark.parametrize(
    "case", ["not json", "json array", "empty object", "nested index", "bad digest"]
)
async def test_a_malformed_body_or_reference_withholds_only_its_pull(case: str) -> None:
    """A hash-correct body that is no image manifest, or a reference with no full
    digest, withholds its own pull while the other pull keeps its bytes."""
    registry = _Registry()
    app = registry.add(HOST, "proj/ge/app", _image(_layer(_blob("a"), 1_000)))
    inner = registry.add(HOST, "proj/ge/tool", _index((AMD64, app)))
    references = {
        "not json": registry.add_body(HOST, "proj/ge/tool", b"not json"),
        "json array": registry.add_body(HOST, "proj/ge/tool", b"[]"),
        "empty object": registry.add_body(HOST, "proj/ge/tool", b"{}"),
        "nested index": registry.add(HOST, "proj/ge/tool", _index((AMD64, inner))),
        "bad digest": "sha256:abc",
    }
    evidence = [
        _pull(f"{HOST}/proj/ge/app@{app}", {"a" * 12}),
        _pull(f"{HOST}/proj/ge/tool@{references[case]}", {"f" * 12}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 1_000}, withheld=frozenset({"f" * 12})
    )


@pytest.mark.parametrize("case", ["newline path", "nul path", "child request"])
async def test_an_unbuildable_manifest_request_withholds_only_its_pull(
    case: str,
) -> None:
    """A manifest request httpx cannot build (`InvalidURL`), for the index or the
    child, withholds that pull while the good pull before it keeps its bytes."""
    registry = _Registry()
    good = registry.add(HOST, "proj/ge/good", _image(_layer(_blob("f"), 7)))
    child = registry.add(HOST, "proj/ge/tool", _image(_layer(_blob("a"), 100)))
    index = registry.add(HOST, "proj/ge/tool", _index((AMD64, child)))
    registry.failures[child] = httpx.InvalidURL("unbuildable child request")
    references = {
        "newline path": f"{HOST}/proj/ge/a\nb@{good}",
        "nul path": f"{HOST}/proj/ge/a\x00b@{good}",
        "child request": f"{HOST}/proj/ge/tool@{index}",
    }
    evidence = [
        _pull(f"{HOST}/proj/ge/good@{good}", {"f" * 12}),
        _pull(references[case], {"a" * 12}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 7}, withheld=frozenset({"a" * 12})
    )


DEEP_JSON = b"[" * 100_000 + b"]" * 100_000


@pytest.mark.parametrize("nested", ["index", "child"])
async def test_a_manifest_nested_too_deep_to_decode_withholds_only_its_pull(
    nested: str,
) -> None:
    """A hash-correct body nested deeper than `json` decodes (`RecursionError`), as
    the index or the child, withholds that pull; the good pull keeps its bytes."""
    registry = _Registry()
    good = registry.add(HOST, "proj/ge/good", _image(_layer(_blob("f"), 7)))
    deep = registry.add_body(HOST, "proj/ge/tool", DEEP_JSON)
    if nested == "child":
        deep = registry.add(HOST, "proj/ge/tool", _index((AMD64, deep)))
    evidence = [
        _pull(f"{HOST}/proj/ge/good@{good}", {"f" * 12}),
        _pull(f"{HOST}/proj/ge/tool@{deep}", {"a" * 12}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 7}, withheld=frozenset({"a" * 12})
    )


@pytest.mark.parametrize("error", [asyncio.CancelledError, LookupError])
@pytest.mark.parametrize("read", ["manifest", "config"])
@pytest.mark.parametrize("side", ["transport", "decoder"])
async def test_cancellation_and_unexpected_manifest_errors_still_propagate(
    side: str, read: str, error: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the expected read and decode failures mean unavailable: cancellation and
    programming errors from the transport or decoder, manifest or config, propagate."""
    registry = _Registry()
    good = registry.add(HOST, "proj/ge/good", _image(_layer(_blob("f"), 7)))
    config = {**AMD64, "config": {"Env": ["TOOL=1"]}}
    bad = registry.add(
        HOST, "proj/ge/tool", _image(_layer(_blob("a"), 100), config=config)
    )
    failing = bad if read == "manifest" else _config_blob(config)[0]
    failing_body = (
        registry.bodies.get((HOST, "proj/ge/tool", failing)) or (CONFIG_BLOBS[failing])
    )
    decode = registry_module._json_object

    def decoder(body: bytes | None) -> dict[str, object] | None:
        """Decode as the resolver does, except that the second pull's body raises."""
        if body == failing_body:
            raise error()
        return decode(body)

    if side == "transport":
        registry.failures[failing] = error()
    else:
        monkeypatch.setattr(registry_module, "_json_object", decoder)
    evidence = [
        _pull(f"{HOST}/proj/ge/good@{good}", {"f" * 12}),
        _pull(f"{HOST}/proj/ge/tool@{bad}", {"a" * 12}),
    ]

    with pytest.raises(error):
        await _resolver(registry.handler).observed_layer_bytes(evidence)


@pytest.mark.parametrize("conflict", [True, False])
@pytest.mark.parametrize("rejected_id", ["a" * 12, _blob("a")])
@pytest.mark.parametrize("rejected_first", [True, False])
async def test_a_rejected_pulls_size_still_withholds_a_blob_it_conflicts_on(
    rejected_first: bool, rejected_id: str, conflict: bool
) -> None:
    """A pull withheld for an unmatched ID still gives its matched layers' sizes, so
    one it disagrees on is withheld; agreeing and independent blobs keep their bytes."""
    registry = _Registry()
    app = registry.add(
        HOST,
        "proj/ge/app",
        _image(_layer(_blob("a"), 1_000), _layer(_blob("b"), 2_000)),
    )
    tool = registry.add(
        HOST,
        "proj/ge/tool",
        _image(
            _layer(_blob("a"), 1_001 if conflict else 1_000), _layer(_blob("e"), 50)
        ),
    )
    base = registry.add(EU_HOST, "proj/ge/base", _image(_layer(_blob("f"), 7)))
    good = _pull(f"{HOST}/proj/ge/app@{app}", {"a" * 12, _blob("a"), "b" * 12})
    rejected = _pull(f"{HOST}/proj/ge/tool@{tool}", {rejected_id, "9" * 12, "e" * 12})
    pulls = [rejected, good] if rejected_first else [good, rejected]
    evidence = [*pulls, _pull(f"{EU_HOST}/proj/ge/base@{base}", {"f" * 12})]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    withheld = {rejected_id, "9" * 12, "e" * 12}
    assert result == ObservedLayerBytes(
        by_region={"us-east1": 2_000 if conflict else 3_000, "europe-west1": 7},
        withheld=frozenset(withheld | ({"a" * 12, _blob("a")} if conflict else set())),
    )


DIRECT_CONFIGS: dict[str, tuple[dict[str, object], str, bool]] = {
    "amd64": (AMD64, "linux/amd64", True),
    "amd64 v1": ({**AMD64, "variant": "v1"}, "linux/amd64/v1", True),
    "x86_64 alias": ({"os": "linux", "architecture": "x86_64"}, "linux/amd64", True),
    "arm64 default": ({"os": "linux", "architecture": "arm64"}, "linux/arm64/v8", True),
    "other architecture": (AMD64, "linux/arm64", False),
    "other os": ({"os": "windows", "architecture": "amd64"}, "linux/amd64", False),
    "other variant": ({**AMD64, "variant": "v3"}, "linux/amd64", False),
    "blank variant": ({**AMD64, "variant": ""}, "linux/amd64", False),
    "no architecture": ({"os": "linux"}, "linux/amd64", False),
    "no platform": ({}, "linux/amd64", False),
}


@pytest.mark.parametrize("case", DIRECT_CONFIGS)
async def test_a_direct_manifest_bills_only_for_the_platform_its_config_names(
    case: str,
) -> None:
    """A pinned image manifest with no index bills only when its hash-checked config
    names the requested platform, and a separate pull keeps its bytes."""
    platform_fields, platform, billed = DIRECT_CONFIGS[case]
    registry = _Registry()
    app = registry.add(
        HOST,
        "proj/ge/app",
        _image(_layer(_blob("a"), 100), config={**platform_fields, "config": {}}),
    )
    tool = registry.add(HOST, "proj/ge/tool", _image(_layer(_blob("f"), 7)))
    evidence = [
        _pull(f"{HOST}/proj/ge/app@{app}", {"a" * 12}, platform=platform),
        _pull(f"{HOST}/proj/ge/tool@{tool}", {"f" * 12}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 107 if billed else 7},
        withheld=frozenset() if billed else frozenset({"a" * 12}),
    )


@pytest.mark.parametrize(
    "case",
    [
        "500",
        "404",
        "connect error",
        "invalid url",
        "altered",
        "not json",
        "json array",
        "too deep",
    ],
)
async def test_an_unread_altered_or_undecodable_direct_config_withholds_its_pull(
    case: str,
) -> None:
    """A direct manifest whose config blob fails, does not hash to its digest, or
    decodes to no object withholds its pull; the good pull before it keeps its bytes."""
    registry = _Registry()
    good = registry.add(HOST, "proj/ge/good", _image(_layer(_blob("f"), 7)))
    bodies = {"not json": b"not json", "json array": b"[]", "too deep": DEEP_JSON}
    body = bodies.get(case, json.dumps({**AMD64, "config": {}}).encode())
    config = registry.add_body(HOST, "proj/ge/app", body)
    failures: dict[str, httpx.Response | BaseException] = {
        "500": httpx.Response(500),
        "404": httpx.Response(404),
        "connect error": httpx.ConnectError("boom"),
        "invalid url": httpx.InvalidURL("unbuildable config request"),
    }
    if case in failures:
        registry.failures[config] = failures[case]
    if case == "altered":
        registry.bodies[(HOST, "proj/ge/app", config)] = body + b" "
    image = _image(_layer(_blob("a"), 100))
    descriptor = {"mediaType": CONFIG_TYPE, "digest": config, "size": len(body)}
    app = registry.add(HOST, "proj/ge/app", {**image, "config": descriptor})
    evidence = [
        _pull(f"{HOST}/proj/ge/good@{good}", {"f" * 12}),
        _pull(f"{HOST}/proj/ge/app@{app}", {"a" * 12}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 7}, withheld=frozenset({"a" * 12})
    )


@pytest.mark.parametrize("rival", ["docker.io", "localhost", "europe", "unread"])
async def test_a_blob_another_supplier_also_reported_is_withheld(rival: str) -> None:
    """Another region, a non-AR host or an unread pull also claims blob `a`."""
    registry = _Registry()
    app = registry.add(
        HOST,
        "proj/ge/app",
        _image(_layer(_blob("a"), 1_000), _layer(_blob("b"), 2_000)),
    )
    base = registry.add(
        EU_HOST,
        "proj/ge/base",
        _image(_layer(_blob("a"), 1_000), _layer(_blob("f"), 7)),
    )
    registry.failures[_blob("9")] = httpx.Response(500)
    rivals = {
        "docker.io": _pull("docker.io/library/base:1", {"a" * 12}),
        "localhost": _pull(f"localhost:5000/base@{_blob('7')}", {_blob("a")}),
        "europe": _pull(f"{EU_HOST}/proj/ge/base@{base}", {_blob("a"), "f" * 12}),
        "unread": _pull(f"{EU_HOST}/proj/ge/base@{_blob('9')}", {"a" * 12}),
    }
    evidence = [_pull(f"{HOST}/proj/ge/app@{app}", {"a" * 12, "b" * 12}), rivals[rival]]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    expected = {"us-east1": 2_000, **({"europe-west1": 7} if rival == "europe" else {})}
    assert result is not None
    assert result.by_region == expected
    assert {"a" * 12} <= result.withheld
    assert result.withheld <= {"a" * 12, _blob("a")}


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(500),
        httpx.Response(404),
        httpx.ConnectError("boom"),
        httpx.Response(200, content=b"not json"),
    ],
)
async def test_an_unread_manifest_withholds_only_its_own_pull(
    failure: httpx.Response | Exception,
) -> None:
    """A failed, missing or non-JSON manifest withholds only its own pull."""
    registry = _Registry()
    app = registry.add(
        HOST,
        "proj/ge/app",
        _image(_layer(_blob("a"), 1_000), _layer(_blob("b"), 2_000)),
    )
    registry.failures[_blob("9")] = failure
    evidence = [
        _pull(f"{HOST}/proj/ge/app@{app}", {"a" * 12}),
        _pull(f"{HOST}/proj/ge/tool@{_blob('9')}", {"b" * 12, "f" * 12}),
    ]

    result = await _resolver(registry.handler).observed_layer_bytes(evidence)

    assert result == ObservedLayerBytes(
        by_region={"us-east1": 1_000}, withheld=frozenset({"b" * 12, "f" * 12})
    )


async def test_a_token_failure_withholds_the_pull_without_raising() -> None:
    """A failed token mint withholds the pull and sends no request."""

    async def token() -> str:
        """The metadata server is unreachable."""
        raise OSError("metadata server unreachable")

    def handler(request: httpx.Request) -> httpx.Response:
        """No request may be sent without a token."""
        raise AssertionError("request sent without a token")

    resolver = RegistryImageResolver(
        token=token, http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    pull = _pull(f"{HOST}/proj/ge/app@{_blob('9')}", {"a" * 12})

    assert await resolver.observed_layer_bytes([pull]) == ObservedLayerBytes(
        by_region={}, withheld=frozenset({"a" * 12})
    )


CRAFTED_HOSTS = [
    "attacker.example?x=-docker.pkg.dev",
    "attacker.example#x=-docker.pkg.dev",
    "user@us-east1-docker.pkg.dev",
    "us-east1-docker.pkg.dev:443",
    "us-east1-docker.pkg.dev:8443",
    "evil.us-east1-docker.pkg.dev",
    "US-EAST1-docker.pkg.dev",
    "-us-east1-docker.pkg.dev",
]


@pytest.mark.parametrize("host", CRAFTED_HOSTS)
async def test_a_crafted_or_ported_host_gets_no_token_and_its_layers_are_withheld(
    host: str,
) -> None:
    """A host other than exactly `<location>-docker.pkg.dev` never gets the token."""
    minted: list[str] = []
    resolver = _offline_resolver(minted)
    reference = f"{host}/p/img@{_blob('9')}"

    assert registry_region_for(reference) is None
    with pytest.raises((ImageResolveError, ValueError)):
        await resolver.confirm(reference)
    assert await resolver.observed_layer_bytes(
        [_pull(reference, {"a" * 12})]
    ) == ObservedLayerBytes(by_region={}, withheld=frozenset({"a" * 12}))
    assert minted == []


async def test_a_non_artifact_registry_pull_is_neither_billed_nor_withheld() -> None:
    """A Docker Hub pull carries no AR transfer: no bytes and no withheld IDs."""
    pull = _pull("docker.io/library/base@" + _blob("7"), {"a" * 12, _blob("b")})
    assert await _offline_resolver().observed_layer_bytes([pull]) == ObservedLayerBytes(
        by_region={}, withheld=frozenset()
    )


@pytest.mark.parametrize(
    ("references", "region"),
    [
        ((f"{HOST}/proj/ge/app:1",), "us-east1"),
        (("us-docker.pkg.dev/proj/ge/app@" + _blob("a"),), "us"),
        ((None, "", "docker.io/library/base:1", f"{EU_HOST}"), "europe-west1"),
        (("us-east1-docker.pkg.dev:443/proj/app:1",), None),
        ((f" {HOST}/proj/app:1",), None),
        ((), None),
    ],
)
def test_registry_region_for_names_the_first_strict_artifact_registry_location(
    references: tuple[str | None, ...], region: str | None
) -> None:
    """The first reference or host on a strict AR host names the region; else None."""
    assert registry_region_for(*references) == region
