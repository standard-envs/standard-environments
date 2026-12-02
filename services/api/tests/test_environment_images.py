"""Image reference parsing and resolution (SPEC 5.3e).

Two halves. Reference parsing is pure and always runs: it decides whether a
reference names a registry, which is what the portability answer rests on.
Resolution shells out to docker and skips when there is no daemon, because a
test that silently passes without exercising docker is worse than one that says
it was skipped.

The parsing rules look fussier than they are, and each case here is one that
would invert an answer if implemented the obvious way.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError

from ge_api.db.tables import Dataset, EnvironmentImage, TaskEnvironmentImage
from ge_api.services.images import (
    ImageOriginRequired,
    ResolvedImage,
    images_for_dataset,
    parse_reference,
    patchable_images,
    record_image,
    resolve_image,
)
from ge_api.services.ingest import ImageCache
from ge_core.models.catalog import ImageDigestSource, ImageOrigin


@pytest.mark.parametrize(
    ("reference", "repository", "tag", "registry_host"),
    [
        # The apex case: no registry component at all, so nobody else can pull
        # it however precise its digest looks.
        ("apex-agents-env:0.2.0", "apex-agents-env", "0.2.0", None),
        # A bare Docker Hub name is *not* a registry-qualified reference. The
        # naive "everything before the first slash is a host" rule would call
        # `library` a registry and invert this.
        ("library/postgres", "library/postgres", "latest", None),
        ("postgres:16", "postgres", "16", None),
        # A dot in the first component makes it a host.
        ("ghcr.io/acme/env:1.0", "ghcr.io/acme/env", "1.0", "ghcr.io"),
        # A colon makes it a host too -- and the port must not be mistaken for
        # a tag, which is what splitting on the *first* colon would do.
        ("localhost:5000/img", "localhost:5000/img", "latest", "localhost:5000"),
        ("localhost:5000/img:2.1", "localhost:5000/img", "2.1", "localhost:5000"),
        # `localhost` is a host by name even without a dot or port.
        ("localhost/img", "localhost/img", "latest", "localhost"),
        # Missing tag defaults the way docker itself defaults.
        ("apex-agents-env", "apex-agents-env", "latest", None),
    ],
)
def test_parse_reference(
    reference: str, repository: str, tag: str, registry_host: str | None
) -> None:
    assert parse_reference(reference) == (repository, tag, registry_host)


def test_portability_requires_both_a_digest_and_a_registry() -> None:
    """A local image ID is not a weaker digest -- it is a different claim."""
    local = ResolvedImage(
        reference="apex-agents-env:0.2.0",
        repository="apex-agents-env",
        tag="0.2.0",
        registry_host=None,
        resolved_digest="sha256:" + "9" * 64,
        digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
    )
    pushed = ResolvedImage(
        reference="ghcr.io/acme/env:1.0",
        repository="ghcr.io/acme/env",
        tag="1.0",
        registry_host="ghcr.io",
        resolved_digest="sha256:" + "9" * 64,
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
    )
    assert local.is_portable is False
    assert pushed.is_portable is True


async def test_a_missing_image_resolves_to_an_error_not_an_exception() -> None:
    """SPEC 5.3e: report, do not fail.

    Runs without docker too -- "docker is not on PATH" is itself a resolution
    error and must be recorded the same way a missing image is.
    """
    resolved = await resolve_image("ge-definitely-not-a-real-image:0.0.0")

    assert resolved.resolved_digest is None
    assert resolved.digest_source is ImageDigestSource.UNRESOLVED
    assert resolved.resolution_error
    assert resolved.is_portable is False


@pytest.mark.docker
async def test_an_unpushed_local_build_is_not_reported_as_portable() -> None:
    """The finding that shaped this module, pinned against real docker.

    On a containerd image store `docker image inspect` reports the *same*
    sha256 in `RepoDigests[0]` and `.Id` for pulled and locally-built images
    alike, so "has a RepoDigest" cannot mean "was pushed". If this ever starts
    classifying an unqualified local build as a registry digest, the portability
    warning has stopped working and packages will claim reproducibility they do
    not have.

    Uses whatever image is present rather than requiring a specific one: the
    property under test is about the *reference shape*, not about apex.
    """
    resolved = await resolve_image("apex-agents-env:0.2.0")
    if resolved.resolution_error:
        pytest.skip("apex-agents-env:0.2.0 is not built on this machine")

    assert resolved.registry_host is None
    assert resolved.digest_source is ImageDigestSource.LOCAL_IMAGE_ID
    assert resolved.is_portable is False
    assert resolved.resolved_digest is not None
    assert resolved.resolved_digest.startswith("sha256:")
    assert resolved.resolved_on_host


# --------------------------------------------------------------------------
# the five-verb contract (SPEC 5.3f, D16)
#
# The behavioural half lives in `test_image_contract.py`. What belongs here is
# the part that is about *this table*: an image row cannot claim certification
# it does not have. Kept in the schema rather than in the service, so the rule
# survives a backfill, a psql session, and a writer who never read
# `image_contract.py`.
# --------------------------------------------------------------------------






# --------------------------------------------------------------------------
# image origin: lineage, not capability (SPEC 5.3e, ticket 017)
#
# 012 records whether an image *can* run a task. These record whose image it is
# -- an orthogonal axis, and both are needed: an imported image can be
# certified and still be unpatchable by us.
# --------------------------------------------------------------------------


@asynccontextmanager
async def rejects(session, *, match: str | None = None):
    """Assert the enclosed writes are refused by the database.

    A savepoint rather than a bare try/except: in Postgres a failed statement
    aborts the transaction, and without rolling back every subsequent query in
    the test fails with "current transaction is aborted".
    """
    savepoint = await session.begin_nested()
    try:
        yield
        await session.flush()
    except (IntegrityError, DBAPIError) as exc:
        if match is not None:
            assert match in str(exc).lower(), f"expected {match!r} in: {exc}"
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError("expected the database to reject this write")


async def _corpus(session, name: str = "apex-agents/apex-agents") -> Dataset:
    dataset = Dataset(
        name=name,
        org=name.partition("/")[0],
        version="1.0.0",
        content_hash="sha256:" + "a" * 64,
        task_count=480,
    )
    session.add(dataset)
    await session.flush()
    return dataset
















def _registry_resolution(digest: str) -> ResolvedImage:
    return ResolvedImage(
        reference="ds-env:1",
        repository="us-east1-docker.pkg.dev/p/ge/ds-env",
        tag="1",
        registry_host="us-east1-docker.pkg.dev",
        resolved_digest=digest,
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
    )


def _local_resolution(digest: str) -> ResolvedImage:
    # What `resolve_image` returns on a containerd host: the manifest digest,
    # marked local because the reference names no registry.
    return ResolvedImage(
        reference="ds-env:1",
        repository="ds-env",
        tag="1",
        registry_host=None,
        resolved_digest=digest,
        digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
        size_bytes=1234,
    )














