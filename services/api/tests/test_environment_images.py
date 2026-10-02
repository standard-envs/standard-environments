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

import shutil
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

requires_docker = pytest.mark.skipif(
    shutil.which("docker") is None, reason="docker is not installed"
)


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


@requires_docker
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


async def test_an_image_with_a_failed_contract_check_is_not_certified(session) -> None:
    """`contract_ok = false` is recordable, and is not certification.

    Both halves matter, and they pull in opposite directions. Refusing to
    record a failure would throw away the finding -- and the finding here is
    real: `apex-agents-env:0.2.0`'s `collect` exits 0 having written nothing
    when it cannot reach its declared path. Recording it as certified would be
    the bug that certification exists to prevent.
    """
    image = EnvironmentImage(
        reference="ge-broken:0.1.0",
        repository="ge-broken",
        tag="0.1.0",
        image_origin=ImageOrigin.PLATFORM,
        contract_version="1",
        contract_checked_at=datetime.now(UTC),
        contract_ok=False,
    )
    session.add(image)
    await session.flush()

    assert image.contract_ok is False

    # And no update can promote it without a check to point at.
    savepoint = await session.begin_nested()
    try:
        image.contract_ok = True
        image.contract_checked_at = None
        image.contract_version = None
        await session.flush()
    except (IntegrityError, DBAPIError) as exc:
        assert "certified_has_a_check_behind_it" in str(exc).lower()
        await savepoint.rollback()
    else:
        await savepoint.rollback()
        raise AssertionError("the database allowed a certified row with no check")


async def test_an_image_nobody_has_checked_is_neither_certified_nor_failed(
    session,
) -> None:
    """NULL is a third answer, and flattening it would be a claim we never made.

    Every row the corpus ingest wrote is NULL here. Certification starts
    containers and ingest resolves 480 references, so folding one into the
    other would mean either a very slow import or an invented result.
    """
    image = EnvironmentImage(
        reference="ge-unseen:0.1.0",
        repository="ge-unseen",
        tag="0.1.0",
        image_origin=ImageOrigin.IMPORTED,
    )
    session.add(image)
    await session.flush()

    assert image.contract_ok is None
    assert image.contract_checked_at is None
    assert image.contract_version is None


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


async def test_an_image_cannot_be_recorded_without_saying_where_it_came_from(
    session,
) -> None:
    """No default, in Python or in the database -- the ticket's central rule.

    A defaulted origin would read back as a recorded fact and be a guess, and
    the guess becomes load-bearing the first time somebody filters "ours to
    patch" and hands the result to a security review. Contrast `digest_source`
    on the same table, which *does* default: `unresolved` is the honest answer
    for a row nobody resolved, so there the default is the fact rather than a
    stand-in for one.
    """
    async with rejects(session, match="image_origin"):
        session.add(
            EnvironmentImage(
                reference="ge-nameless:0.1.0",
                repository="ge-nameless",
                tag="0.1.0",
            )
        )


async def test_an_imported_image_can_be_traced_to_the_corpus_that_brought_it(
    session,
) -> None:
    """ "Which images must I ship to run this suite" is a join, not a grep."""
    corpus = await _corpus(session)
    session.add_all(
        [
            EnvironmentImage(
                reference="apex-agents-env:0.2.0",
                repository="apex-agents-env",
                tag="0.2.0",
                image_origin=ImageOrigin.IMPORTED,
                imported_from_dataset_id=corpus.dataset_id,
            ),
            EnvironmentImage(
                reference="apex-agents-grader:0.2.0",
                repository="apex-agents-grader",
                tag="0.2.0",
                image_origin=ImageOrigin.IMPORTED,
                imported_from_dataset_id=corpus.dataset_id,
            ),
            # A different corpus's image, to prove the query is scoped and not
            # just "every imported row in the table".
            EnvironmentImage(
                reference="other-env:1.0",
                repository="other-env",
                tag="1.0",
                image_origin=ImageOrigin.IMPORTED,
                imported_from_dataset_id=(
                    await _corpus(session, "other/other")
                ).dataset_id,
            ),
        ]
    )
    await session.flush()

    found = await images_for_dataset(session, corpus.dataset_id)

    assert [image.reference for image in found] == [
        "apex-agents-env:0.2.0",
        "apex-agents-grader:0.2.0",
    ]


async def test_the_grader_is_reachable_only_through_the_corpus_attribution(
    session,
) -> None:
    """The reason this FK matters more than it looks.

    `apex-agents-grader:0.2.0` is interned via `extra_images` and **no task
    declares it** -- separate-verifier mode builds the grader per task from the
    bundle's own `tests/`, so it never appears in a `task.toml` and never gets a
    `task_environment_images` row. The obvious query for "what does this suite
    need" therefore returns an answer that is confidently short by exactly the
    image that grades everything. This asserts the gap is closed, and it is the
    corpus FK that closes it.
    """
    corpus = await _corpus(session)
    grader = EnvironmentImage(
        reference="apex-agents-grader:0.2.0",
        repository="apex-agents-grader",
        tag="0.2.0",
        image_origin=ImageOrigin.IMPORTED,
        imported_from_dataset_id=corpus.dataset_id,
    )
    session.add(grader)
    await session.flush()

    linked = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TaskEnvironmentImage)
        .where(TaskEnvironmentImage.image_id == grader.image_id)
    )
    assert linked == 0, "the premise of this test is that nothing links to it"

    assert [
        image.reference
        for image in await images_for_dataset(session, corpus.dataset_id)
    ] == ["apex-agents-grader:0.2.0"]


async def test_a_composed_image_is_not_required_to_have_a_corpus(session) -> None:
    """No corpus brought it -- 018 builds it from an MCP selection on demand.

    The same holds for `platform`, and for an `imported` upstream base like
    `python:3.12-slim` that arrived from Docker Hub rather than with a
    conversion. NULL here is a legal, meaningful answer, which is why the FK is
    nullable while the origin is not.
    """
    session.add_all(
        [
            EnvironmentImage(
                reference="ge-composed-abc123:1",
                repository="ge-composed-abc123",
                tag="1",
                image_origin=ImageOrigin.COMPOSED,
            ),
            EnvironmentImage(
                reference="ge-minimal:0.1.0",
                repository="ge-minimal",
                tag="0.1.0",
                image_origin=ImageOrigin.PLATFORM,
            ),
            EnvironmentImage(
                reference="python:3.12-slim",
                repository="python",
                tag="3.12-slim",
                image_origin=ImageOrigin.IMPORTED,
            ),
        ]
    )
    await session.flush()

    composed = await session.scalar(
        sa.select(EnvironmentImage).where(
            EnvironmentImage.reference == "ge-composed-abc123:1"
        )
    )
    assert composed.image_origin is ImageOrigin.COMPOSED
    assert composed.imported_from_dataset_id is None


async def test_only_an_imported_image_may_carry_a_corpus(session) -> None:
    """A dataset on a platform or composed row is not a richer record, it is a
    false one -- neither can have been introduced by a corpus manifest."""
    corpus = await _corpus(session)

    for origin in (ImageOrigin.PLATFORM, ImageOrigin.COMPOSED):
        async with rejects(session, match="only_imported_images_have_a_corpus"):
            session.add(
                EnvironmentImage(
                    reference=f"ge-wrong-{origin.value}:0.1.0",
                    repository=f"ge-wrong-{origin.value}",
                    tag="0.1.0",
                    image_origin=origin,
                    imported_from_dataset_id=corpus.dataset_id,
                )
            )


async def test_patchable_images_are_the_ones_we_can_rebuild(session) -> None:
    """ "Which images are ours to patch when a CVE lands" -- the other question
    the origin column exists to answer, and the one with a deadline."""
    session.add_all(
        [
            EnvironmentImage(
                reference="ge-minimal:0.1.0",
                repository="ge-minimal",
                tag="0.1.0",
                image_origin=ImageOrigin.PLATFORM,
            ),
            EnvironmentImage(
                reference="ge-composed-abc123:1",
                repository="ge-composed-abc123",
                tag="1",
                image_origin=ImageOrigin.COMPOSED,
            ),
            EnvironmentImage(
                reference="apex-agents-env:0.2.0",
                repository="apex-agents-env",
                tag="0.2.0",
                image_origin=ImageOrigin.IMPORTED,
            ),
        ]
    )
    await session.flush()

    ours = {image.reference for image in await patchable_images(session)}

    assert ours == {"ge-minimal:0.1.0", "ge-composed-abc123:1"}
    assert "apex-agents-env:0.2.0" not in ours, (
        "an imported image is not ours to rebuild, however certified it is"
    )


async def test_origin_and_certification_are_independent_axes(session) -> None:
    """012 records capability, 017 records lineage, and neither implies the
    other. The case that makes this concrete is apex: certified or not, we
    cannot patch it -- and `ge-minimal` is ours to patch whether or not anyone
    has run a contract check against it yet.
    """
    image = EnvironmentImage(
        reference="apex-agents-env:0.2.0",
        repository="apex-agents-env",
        tag="0.2.0",
        image_origin=ImageOrigin.IMPORTED,
        contract_version="1",
        contract_checked_at=datetime.now(UTC),
        contract_ok=True,
    )
    session.add(image)
    await session.flush()

    assert image.contract_ok is True
    assert image.image_origin is ImageOrigin.IMPORTED
    assert image not in await patchable_images(session)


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


async def test_record_image_promotes_portability_and_never_demotes_it(session) -> None:
    digest = "sha256:" + "e" * 64
    row = await record_image(
        session, _local_resolution(digest), origin=ImageOrigin.IMPORTED
    )
    assert row.registry_host is None

    promoted = await record_image(session, _registry_resolution(digest), origin=None)
    assert promoted.image_id == row.image_id
    assert promoted.registry_host == "us-east1-docker.pkg.dev"
    assert promoted.repository == "us-east1-docker.pkg.dev/p/ge/ds-env"
    assert promoted.digest_source is ImageDigestSource.REGISTRY_DIGEST
    assert promoted.size_bytes == 1234, "a blank is filled, a value is kept"

    again = await record_image(
        session, _local_resolution(digest), origin=ImageOrigin.IMPORTED
    )
    assert again.image_id == row.image_id
    assert again.registry_host == "us-east1-docker.pkg.dev"
    assert again.digest_source is ImageDigestSource.REGISTRY_DIGEST


async def test_two_writers_recording_one_new_image_at_once_share_the_row(
    isolated_engine,
) -> None:
    # CodeRabbit on PR 485: ingest and a publish can both see no row and the
    # second flush then failed on the unique key instead of reusing the row.
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    digest = "sha256:" + "a" * 64
    factory = async_sessionmaker(bind=isolated_engine, expire_on_commit=False)
    async with factory() as first, factory() as second:
        winner = await record_image(
            first, _local_resolution(digest), origin=ImageOrigin.IMPORTED
        )
        # The second writer blocks on the first's uncommitted key until it commits.
        late = asyncio.create_task(
            record_image(
                second, _registry_resolution(digest), origin=ImageOrigin.PLATFORM
            )
        )
        await asyncio.sleep(0.3)
        await first.commit()
        row = await late
        assert row.image_id == winner.image_id
        assert row.image_origin is ImageOrigin.IMPORTED, "the first writer's row"
        assert row.registry_host == "us-east1-docker.pkg.dev", "and it is promoted"
        await second.commit()
        async with factory() as check:
            count = await check.scalar(
                sa.select(sa.func.count())
                .select_from(EnvironmentImage)
                .where(EnvironmentImage.resolved_digest == digest)
            )
        assert count == 1


async def test_record_image_needs_an_origin_only_to_create_a_row(session) -> None:
    digest = "sha256:" + "f" * 64
    with pytest.raises(ImageOriginRequired):
        await record_image(session, _local_resolution(digest), origin=None)
    await record_image(session, _local_resolution(digest), origin=ImageOrigin.PLATFORM)
    row = await record_image(session, _local_resolution(digest), origin=None)
    assert row.image_origin is ImageOrigin.PLATFORM


async def test_a_contract_check_with_the_wrong_origin_leaves_the_row_untouched(
    session,
) -> None:
    from ge_api.services.image_contract import (
        ContractCheckError,
        ContractReport,
        record_contract_check,
    )

    digest = "sha256:" + "b" * 64
    row = await record_image(
        session, _local_resolution(digest), origin=ImageOrigin.PLATFORM
    )
    report = ContractReport(reference="ds-env:1", resolved=_registry_resolution(digest))

    with pytest.raises(ContractCheckError, match="Lineage"):
        await record_contract_check(session, report, origin=ImageOrigin.IMPORTED)

    await session.refresh(row)
    assert row.digest_source is ImageDigestSource.LOCAL_IMAGE_ID
    assert row.registry_host is None
    assert row.image_origin is ImageOrigin.PLATFORM


async def test_ingest_reuses_a_registry_backed_row_without_demoting_it(
    session, monkeypatch
) -> None:
    import ge_api.services.ingest as ingest

    digest = "sha256:" + "a" * 64
    await record_image(
        session, _registry_resolution(digest), origin=ImageOrigin.PLATFORM
    )

    async def resolve(reference: str) -> ResolvedImage:
        return _local_resolution(digest)

    monkeypatch.setattr(ingest, "resolve_image", resolve)
    cache = ImageCache(session, origin=ImageOrigin.IMPORTED)
    row = await cache.intern("ds-env:1")

    assert row is not None
    assert row.digest_source is ImageDigestSource.REGISTRY_DIGEST
    assert row.registry_host == "us-east1-docker.pkg.dev"
    assert row.image_origin is ImageOrigin.PLATFORM, "the row keeps its lineage"


async def test_ingest_attributes_its_images_to_the_corpus_after_the_fact(
    session,
) -> None:
    """The ordering constraint that made this a post-pass rather than a field.

    `ingest_dataset` interns images *before* the task loop (so every task links
    to a row that already exists) and upserts the dataset *after* it (so
    `task_count` and `content_hash` describe what actually landed). The dataset
    therefore has no id at intern time, and the attribution has to be a second
    pass over the rows the cache holds.

    Runs without docker: an unresolvable reference still writes a row, which is
    SPEC 5.3e's "record, never fail" and exactly what makes this testable
    offline.
    """
    corpus = await _corpus(session)
    cache = ImageCache(session, origin=ImageOrigin.IMPORTED)

    await cache.intern("ge-not-a-real-image-017:0.0.0")
    await cache.intern("ge-not-a-real-grader-017:0.0.0")
    row = await session.scalar(
        sa.select(EnvironmentImage).where(
            EnvironmentImage.reference == "ge-not-a-real-image-017:0.0.0"
        )
    )
    assert row.image_origin is ImageOrigin.IMPORTED
    assert row.imported_from_dataset_id is None, "no corpus id exists yet"

    assert await cache.attribute_to_dataset(corpus.dataset_id) == 2

    assert {
        image.reference
        for image in await images_for_dataset(session, corpus.dataset_id)
    } == {"ge-not-a-real-image-017:0.0.0", "ge-not-a-real-grader-017:0.0.0"}

    # A second corpus naming the same image does not get to claim it: this FK
    # records the manifest version that *introduced* the image.
    later = await _corpus(session, "later/later")
    assert await cache.attribute_to_dataset(later.dataset_id) == 0


async def test_certifying_an_image_under_a_cleaned_package_is_a_refusal(
    session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex PR 616: a reserved path reached `record_contract_check` as a raw
    `ImagePathReserved`, so the CLI printed a traceback instead of `not recorded`."""
    from dataclasses import replace

    from ge_api.services.image_contract import (
        ContractCheckError,
        ContractReport,
        record_contract_check,
    )
    from ge_core.config import get_settings

    monkeypatch.setenv("GE_GCPBATCH__REGISTRY_HOST", "us-east1-docker.pkg.dev")
    monkeypatch.setenv("GE_GCPBATCH__PROJECT", "p")
    get_settings.cache_clear()
    resolved = replace(
        _registry_resolution("sha256:" + "c" * 64),
        reference="batch-runner-env:1",
        repository="us-east1-docker.pkg.dev/p/ge/batch-runner-env",
    )
    report = ContractReport(reference="batch-runner-env:1", resolved=resolved)

    try:
        with pytest.raises(ContractCheckError, match="cleaned"):
            await record_contract_check(session, report, origin=ImageOrigin.IMPORTED)
    finally:
        get_settings.cache_clear()
