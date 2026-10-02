"""Resolve a declared container image reference to the bytes it names (SPEC 5.3e).

A task bundle names its environment image by tag -- `apex-agents-env:0.2.0` --
and a tag is mutable. The same string can name different bytes next month, which
silently voids the reproducibility that digest-addressed bundles exist to
provide. Every declared reference is therefore resolved to a digest at ingest
time and both are stored: the tag is what the task said, the digest is what it
meant.

**We record identity, never bytes.** The apex agent image is 20.6 GB and its
grader 3.9 GB. Those stay in a container registry; putting them in object
storage would make the blob store mostly about images rather than about task
content, and would buy nothing a registry does not already do better. What we
store instead is small and sufficient: the reference, the digest it resolved to,
where that digest came from, and the build context that can rebuild it.

---

**The part that is not obvious, and the reason this module exists at all.**

The natural implementation is "take `RepoDigests[0]`; if it is empty the image
was never pushed, so fall back to `.Id`". That test does not work on a
containerd image store, which is the default on current Docker.

Verified on Docker 29.6.2, containerd/overlayfs:

    postgres:16            RepoDigests[0] = postgres@sha256:e17e8606...
                           .Id            =          sha256:e17e8606...
    apex-agents-env:0.2.0  RepoDigests[0] = apex-agents-env@sha256:9fbd62f7...
                           .Id            =                 sha256:9fbd62f7...

`postgres:16` was pulled from a registry and `apex-agents-env:0.2.0` was built
locally and never pushed anywhere -- and both report a `RepoDigest`, both equal
to their own `.Id`. The containerd store keys images on the manifest digest, so
the field that used to mean "this came from a registry" no longer does.

**What still discriminates is the reference itself.** A name carrying no
registry component -- `apex-agents-env` rather than `ghcr.io/org/apex-agents-env`
-- has no registry to have been pushed to, so its digest cannot be resolved by
anyone else. That is the signal this module reports, and it is reported as a
finding rather than smoothed over: the honest conclusion about the apex corpus
today is that its images are not portable, and a package export that pretended
otherwise would fail in the recipient's hands rather than in ours.

Unresolvable images are never fatal. An image absent from the local daemon is a
fact about the package, recorded per task, and not a reason to abandon the other
479.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import socket
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import EnvironmentImage
from ge_core.config import get_settings
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.registry_cleanup import REPOSITORY, RUNNER_PACKAGES

ImageCommandRunner = Callable[[Sequence[str], float], Awaitable[tuple[int, str, str]]]

logger = logging.getLogger(__name__)

#: Docker's own default when a reference omits a tag. Stored explicitly rather
#: than left NULL so the rule lives in one place instead of at every read.
DEFAULT_TAG = "latest"

#: Give up rather than hang the import behind an unresponsive daemon.
INSPECT_TIMEOUT_SECONDS = 30.0

#: One inspect call, three fields. `{{if .RepoDigests}}` guards the list --
#: `index` on an empty slice is a template error, not an empty string, and would
#: turn "image has no repo digest" into a resolution failure.
_INSPECT_FORMAT = "{{if .RepoDigests}}{{index .RepoDigests 0}}{{end}}|{{.Id}}|{{.Size}}"


@dataclass(slots=True)
class ResolvedImage:
    """One image reference and whatever we could learn about it."""

    reference: str
    repository: str
    tag: str
    registry_host: str | None
    resolved_digest: str | None = None
    digest_source: ImageDigestSource = ImageDigestSource.UNRESOLVED
    size_bytes: int | None = None
    resolution_error: str | None = None
    resolved_on_host: str | None = None

    @property
    def is_portable(self) -> bool:
        """Whether anyone else could obtain these bytes from this reference.

        Requires both a digest and a registry to pull it from. A local image ID
        satisfies neither, however precise it looks.
        """
        return (
            self.resolved_digest is not None
            and self.digest_source is ImageDigestSource.REGISTRY_DIGEST
        )


class ImageOriginRequired(ValueError):
    """Creating an `environment_images` row needs an origin; reusing one does not."""


class ImageOriginConflict(ValueError):
    """The row records a different origin; raised before anything is written."""

    def __init__(self, recorded: ImageOrigin) -> None:
        super().__init__(recorded.value)
        self.recorded = recorded


class ImagePathReserved(ValueError):
    """A task image named under a package the `ge` cleanup policy deletes by age."""


def cleaned_repository() -> str | None:
    """The one repository the cleanup policy covers: this estate's registry host and
    project with `registry_cleanup.json`'s repository; None when the estate is unset."""
    estate = get_settings().gcpbatch
    if not estate.registry_host or not estate.project:
        # An estate without these names publishes nowhere managed (the resolver needs
        # them too); every deployment sets both, so this is not derived from region.
        return None
    return f"{estate.registry_host}/{estate.project}/{REPOSITORY}"


def refuse_cleaned_package(repository: str) -> None:
    """Raise ImagePathReserved for a package under `cleaned_repository()` that the
    policy's prefixes match; every other registry's and project's names stay free."""
    cleaned = cleaned_repository()
    if cleaned is None or not repository.startswith(f"{cleaned}/"):
        return
    if repository.removeprefix(f"{cleaned}/").startswith(RUNNER_PACKAGES):
        raise ImagePathReserved(
            f"{repository} would share the cleaned {', '.join(RUNNER_PACKAGES)} "
            "packages, whose untagged builds the ge repository deletes by age"
        )


async def _recorded(
    session: AsyncSession, resolved: ResolvedImage
) -> EnvironmentImage | None:
    return await session.scalar(
        sa.select(EnvironmentImage).where(
            EnvironmentImage.reference == resolved.reference,
            EnvironmentImage.resolved_digest == resolved.resolved_digest,
        )
    )


async def record_image(
    session: AsyncSession,
    resolved: ResolvedImage,
    *,
    origin: ImageOrigin | None,
    build_context_component_id: UUID | None = None,
    make_current: bool = False,
    reject_other_origin: bool = False,
) -> EnvironmentImage:
    """The one writer of `environment_images`: insert on first sight of
    (reference, digest), else promote portability and fill blanks, never demote."""
    refuse_cleaned_package(resolved.repository)
    row = await _recorded(session, resolved)
    if row is None:
        if origin is None:
            raise ImageOriginRequired(resolved.reference)
        # Two writers can both see no row (CodeRabbit, PR 485): the insert yields
        # to a concurrent one on the unique key, and the row that won is read back.
        await session.execute(
            pg_insert(EnvironmentImage)
            .values(
                reference=resolved.reference,
                repository=resolved.repository,
                tag=resolved.tag,
                registry_host=resolved.registry_host,
                resolved_digest=resolved.resolved_digest,
                digest_source=resolved.digest_source,
                size_bytes=resolved.size_bytes,
                image_origin=origin,
                build_context_component_id=build_context_component_id,
                resolved_on_host=resolved.resolved_on_host,
                resolution_error=resolved.resolution_error,
            )
            .on_conflict_do_nothing(index_elements=["reference", "resolved_digest"])
        )
        row = await _recorded(session, resolved)
        assert row is not None, "the insert or the concurrent writer left a row"
    if reject_other_origin and origin is not None and row.image_origin is not origin:
        raise ImageOriginConflict(row.image_origin)
    # containerd resolves a local build to the digest the push later reports
    # (484): a verified registry replaces parsed coordinates, a publish always.
    verified = (
        resolved.registry_host is not None
        and resolved.digest_source is ImageDigestSource.REGISTRY_DIGEST
    )
    if verified and (
        make_current or row.digest_source is not ImageDigestSource.REGISTRY_DIGEST
    ):
        row.registry_host = resolved.registry_host
        row.repository = resolved.repository
        row.tag = resolved.tag
        row.digest_source = ImageDigestSource.REGISTRY_DIGEST
    if row.size_bytes is None and resolved.size_bytes is not None:
        row.size_bytes = resolved.size_bytes
    if row.build_context_component_id is None and build_context_component_id:
        row.build_context_component_id = build_context_component_id
    if make_current:
        # `registry_image_map` picks the newest `resolved_at`, so a re-recorded
        # digest must become current again for readiness to converge (179).
        row.resolved_at = datetime.now(UTC)
    await session.flush()
    return row


def parse_reference(reference: str) -> tuple[str, str, str | None]:
    """Split a docker reference into (repository, tag, registry_host).

    Docker's own rule for the registry component, which is not the obvious one:
    the part before the first `/` is a registry **only if** it contains a `.` or
    a `:`, or is exactly `localhost`. Otherwise it is a namespace --
    `library/postgres` has no registry, `ghcr.io/org/img` does. Implementing
    "anything before the first slash is a host" would label every Docker Hub
    namespace a registry and invert the portability answer.
    """
    remainder = reference
    digest_part = ""
    if "@" in remainder:
        remainder, _, digest_part = remainder.partition("@")

    head, slash, rest = remainder.partition("/")
    if slash and ("." in head or ":" in head or head == "localhost"):
        registry_host: str | None = head
        path = rest
    else:
        registry_host = None
        path = remainder

    # Split the tag off the *last* path segment: a registry host may carry a
    # port (`localhost:5000/img`), and splitting on the first colon would take
    # the port for a tag.
    repository, tag = path, DEFAULT_TAG
    last_segment = path.rsplit("/", 1)[-1]
    if ":" in last_segment:
        base, _, candidate = path.rpartition(":")
        if "/" not in candidate:
            repository, tag = base, candidate

    if digest_part:
        # A reference pinned by digest already names its bytes; the tag is
        # decorative at that point.
        tag = tag if tag != DEFAULT_TAG else DEFAULT_TAG

    full_repository = f"{registry_host}/{repository}" if registry_host else repository
    return full_repository, tag, registry_host


async def resolve_image(
    reference: str,
    *,
    runner: ImageCommandRunner | None = None,
) -> ResolvedImage:
    """Inspect one image locally and classify what came back.

    Never raises for a missing image or a missing docker: both are recorded on
    the result. The only thing that should stop an import is a mistake we made,
    not an image someone forgot to build.
    """
    repository, tag, registry_host = parse_reference(reference)
    resolved = ResolvedImage(
        reference=reference,
        repository=repository,
        tag=tag,
        registry_host=registry_host,
        resolved_on_host=socket.gethostname(),
    )

    if shutil.which("docker") is None:
        resolved.resolution_error = "docker is not on PATH"
        return resolved

    argv = [
        "docker",
        "image",
        "inspect",
        reference,
        "--format",
        _INSPECT_FORMAT,
    ]
    if runner is None:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(), timeout=INSPECT_TIMEOUT_SECONDS
            )
        except TimeoutError:
            resolved.resolution_error = (
                f"docker image inspect timed out after {INSPECT_TIMEOUT_SECONDS:.0f}s"
            )
            return resolved
        except OSError as exc:
            resolved.resolution_error = f"could not run docker: {exc}"
            return resolved
        code = process.returncode
        stdout = stdout_bytes.decode(errors="replace")
        stderr = stderr_bytes.decode(errors="replace")
    else:
        code, stdout, stderr = await runner(argv, INSPECT_TIMEOUT_SECONDS)

    if code != 0:
        message = stderr.strip().splitlines()
        resolved.resolution_error = message[-1] if message else f"docker exited {code}"
        return resolved

    repo_digest, _, remainder = stdout.strip().partition("|")
    image_id, _, size = remainder.partition("|")
    resolved.size_bytes = int(size) if size.strip().isdigit() else None

    repo_hash = repo_digest.rpartition("@")[2] if repo_digest else ""
    image_id = image_id.strip()

    if repo_hash and registry_host is not None:
        # A registry in the name and a digest to go with it: pullable.
        resolved.resolved_digest = repo_hash
        resolved.digest_source = ImageDigestSource.REGISTRY_DIGEST
    elif repo_hash and repo_hash != image_id:
        # Classic (graphdriver) store: a RepoDigest that differs from the config
        # ID is a genuine manifest digest, so the image really was pushed.
        resolved.resolved_digest = repo_hash
        resolved.digest_source = ImageDigestSource.REGISTRY_DIGEST
    elif image_id:
        # Either no RepoDigest at all, or one that merely echoes the local
        # content hash on a containerd store. Precise, and meaningless
        # elsewhere -- see the module docstring.
        resolved.resolved_digest = image_id
        resolved.digest_source = ImageDigestSource.LOCAL_IMAGE_ID
    else:
        resolved.resolution_error = "docker returned no digest or image id"

    return resolved


# ---------------------------------------------------------------------------
# origin queries (SPEC 5.3e)
#
# The two questions `image_origin` exists to answer, written down as queries
# rather than left as an invitation to grep. Both were unanswerable before the
# column: the first because nothing tied an image to the corpus that brought
# it, the second because nothing said which images we can rebuild.
# ---------------------------------------------------------------------------


async def images_for_dataset(
    session: AsyncSession, dataset_id: UUID
) -> list[EnvironmentImage]:
    """Every image a corpus brought in -- "what must I ship to run this suite".

    **The attribution FK is the only edge that answers this, not a shortcut
    around a better one.** The obvious route is `tasks -> task_environment_images
    -> environment_images`, and it fails twice: nothing in the schema relates a
    task to the dataset that indexed it, and the apex *grader* is declared by no
    task at all (it is interned via `extra_images`, because separate-verifier
    mode builds it per task from `tests/`). A join through the task links would
    return an answer that is confidently short by exactly the image that grades
    everything.
    """
    return list(
        await session.scalars(
            sa.select(EnvironmentImage)
            .where(EnvironmentImage.imported_from_dataset_id == dataset_id)
            .order_by(EnvironmentImage.reference, EnvironmentImage.resolved_digest)
        )
    )


async def patchable_images(session: AsyncSession) -> list[EnvironmentImage]:
    """The images we can rebuild -- "which are ours to patch when a CVE lands".

    `platform` and `composed`, and they are patchable for different reasons
    worth keeping straight: a platform image is rebuilt from a context under
    `images/` that we maintain, while a composed one is rebuilt from the MCP
    build spec that produced it. Everything absent from this list is
    `imported`, where the response to a CVE is a conversation with whoever
    produced the bytes rather than a build.
    """
    return list(
        await session.scalars(
            sa.select(EnvironmentImage)
            .where(
                EnvironmentImage.image_origin.in_(
                    (ImageOrigin.PLATFORM, ImageOrigin.COMPOSED)
                )
            )
            .order_by(EnvironmentImage.reference)
        )
    )
