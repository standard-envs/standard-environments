"""Corpus ingest: a Harbor dataset and a Harbor job output, into the index.

Two entry points, one for each half of SPEC 8.6's first benchmark suite.

`ingest_dataset` walks a Harbor dataset directory -- a `dataset.toml` manifest
plus one directory per task -- and indexes every task as SPEC 7.1 **category C**:
bundle bytes to object storage under the content digest, one thin Postgres row
per version. `ingest_job` reads a Harbor job output directory and indexes the
`JobResult` and every `TrialResult` as **category A**: the validated document
verbatim in `harbor_payload`, promoted columns beside it, and
`verifier_result.rewards` flattened into `trial_rewards` so a score is a query.

**This module is mostly orchestration.** Almost nothing here is a new
capability, and that is the point:

* bundles are parsed, hashed, stored, and indexed by `services.bundles`, whose
  digest is pinned against one Harbor itself wrote
  (`test_digest_matches_harbors_own`);
* jobs and trials are written by `services.results`, which already upserts on
  Harbor's own ids, transcribes token and cost totals from
  `TrialResult.compute_token_cost_totals()`, namespaces multi-step rewards, and
  records cost attribution.

What is genuinely added is the three things neither of those can know about: the
manifest walk with its digest verification, the `job_submissions` row that a job
run outside our queue never had, and an operator-facing account of what happened
to each entry. A second implementation of any of the rest would be a second
answer to a question that must have one.

---

**Digest verification is the correctness proof, not a sanity check.**

Every task in a Harbor `dataset.toml` carries the digest Harbor computed for it.
We recompute it from the bytes on disk and compare. That comparison is the only
evidence that our reimplementation of Harbor's packager agrees with Harbor
across real content rather than across the one fixture the unit test uses -- and
if it does not agree, `trials.task_digest` never resolves to `tasks.digest` and
content addressing buys nothing at all.

So a mismatch is never papered over. The task is not ingested (storing bytes
under a digest we cannot corroborate is how a bad digest becomes permanent), and
a run that accumulates more than a handful of mismatches raises
`DigestMismatchError` with a concrete example instead of grinding through 480
tasks producing a wrong index. A systematic disagreement is a finding about our
digest implementation, which matters far beyond this one import.

---

**Memory is a real constraint here, not a theoretical one.**

The apex-agents corpus reports 11 GB on disk, but that number is a trap: the
conversion **hardlinks** shared world files across tasks, so `du` counts each
shared recording once while the logical content is **168 GB**. Tar expands
hardlinks, so archiving each task separately writes roughly fifteen times what
the directory appears to hold. Its largest single task is 2.0 GB on its own.
Both
hashing and archiving therefore stream: `ge_core.file_digest.sha256_file` reads in
chunks and `LocalFileStorage.put_dir` packs straight to a temp file. Nothing in this
module ever holds a task in memory.

---

**Idempotent and resumable, in that order.**

Re-running is the normal case, not the exception: an ingest measured in tens of
minutes and over a hundred gigabytes gets interrupted. Every insert is guarded
by a lookup on the natural key -- the
content digest for a task, Harbor's own id for a job or a trial -- so a second
run skips what the first one finished rather than duplicating or erroring.

The skip is checked *before* the expensive step. A task already indexed under
its digest costs one indexed SELECT on the second run, not a re-pack and re-hash
of two gigabytes, which is the difference between a resumable ingest and one
that merely does not corrupt anything.

---

**Environment images: identity in, bytes out (SPEC 5.3e).**

A bundle names the image it runs in (`docker_image = "apex-agents-env:0.2.0"`)
and does not contain it -- one 20.6 GB image is shared by all 480 tasks, which
vary by staging their own `environment/` directory at container start. So a
package of task directories alone cannot be run by whoever receives it.

Three things close that, and the third is a deliberate refusal:

1. **The declared tag is resolved to a digest.** Tags are mutable. This is not
   hypothetical here -- `apex-agents-env:0.2.0` was rebuilt during this work and
   named different bytes 78 minutes apart, so a package pinned to the tag would
   have silently changed what it meant.
2. **The build context is stored** -- `environment/`, 40 MB -- so an image can
   be rebuilt from source rather than only pulled. That matters more than usual
   for this corpus, whose images were never pushed anywhere to be pulled from.
3. **The image bytes are never ingested into object storage.** 20.6 GB plus
   3.9 GB per version would make the blob store mostly about images rather than
   about task content, and would buy nothing a container registry does not
   already do better. We record identity and provenance; the bytes stay in the
   registry.

An image that cannot be resolved is recorded as unresolved and the import
continues. A declared image missing from this machine is a fact about the
package, not a reason to abandon the other 479 tasks.

---

**The package is what makes the bundles runnable (ticket 006 amendment).**

480 bundles are a catalogue. `_ingest_package` stores the three things that turn
them back into something a recipient can build and run: `environment/`, `world/`,
and every regular file at the package root -- `build.sh` and its siblings, whose
bytes were previously not stored at all, only checked for existence.

Two facts about `world/` are worth stating here because both are easy to get
backwards, and one of them was:

* **It is not 11 GB of missing content.** `du` deduplicates hardlinks only
  within a single invocation, so measuring `tasks/` and `world/` separately
  counts the shared inodes twice; `du -shc tasks world` reports 11 GB total, and
  an inode census finds **0 of `world/`'s 5,896 inodes absent from `tasks/`**.
  The generator hardlinks each task's `environment/` out of a world tree, so the
  layer store already holds every byte. Storing `world/` costs manifest entries,
  not gigabytes.
* **It is not how a task gets its world at run time.** Every `task.toml` sets
  `docker_image` and ships no Dockerfile in `environment/`, which is exactly what
  makes Harbor upload the bundle's own `environment/` into the container; the
  `apex-stage` healthcheck then moves it to `/filesystem` and `/.apps_data`
  before the agent may start. `world/` feeds the *other* path -- `apex-import`
  fetching `worlds/<id>.zip` over `APEX_SOURCE_URL` -- and the regeneration of
  the corpus from upstream.

D15 still stands: `world/` gets no table and no entity. It is content addressed
by a manifest, exactly as a bundle is.

---

**Provenance is set at import, not afterwards.**

These tasks are the benchmark suite (SPEC 8.6). They are marked
`TaskProvenance.BENCHMARK_REFERENCE` on the way in, and the database refuses to
let a task in that state reach a listing or a free sample. See
`LISTING_PROVENANCE_TRIGGER`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
import tomllib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from math import ceil
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import text_array
from ge_api.db.tables import (
    Dataset,
    EnvironmentImage,
    Job,
    JobSubmission,
    RegistryComponent,
    Task,
    TaskEnvironmentImage,
    Trial,
)
from ge_api.services.bundles import (
    BundleError,
    TaskIdentityInAuthoring,
    TaskOrgRefused,
    harbor_content_digest,
    identity_versions,
    ingest_bundle,
    lock_task_identities,
    parse_bundle,
)
from ge_api.services.fork_run_returns import revalidate_returns
from ge_api.services.images import ResolvedImage, record_image, resolve_image
from ge_api.services.orgs import lock_orgs
from ge_api.services.results import (
    _checks_agent_lock,
    _read_trial_results,
    ingest_job_result,
)
from ge_cli_core.harbor.seat_scores import team_rewards
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.config import get_settings
from ge_core.models.catalog import ComponentKind, ImageOrigin
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: Harbor's dataset manifest, at the root of a dataset directory.
DATASET_MANIFEST = "dataset.toml"
#: Harbor writes this at both job and trial level; the two documents differ.
RESULT_JSON = "result.json"
#: The trial's own lock file, and the *only* place the durable task digest
#: appears -- `TrialResult.task_id` is a `LocalTaskId` (a path) for a local run
#: and `TrialResult.task_checksum` is the deprecated dirhash, so neither joins
#: to `tasks.digest`. Used here to recognise a trial directory; the digest
#: itself is read by `results.read_trial_results`, which merges it in as
#: `_lock_task_digest`.
LOCK_JSON = "lock.json"
CONFIG_JSON = "config.json"
#: Rewardkit's output inside a trial, used only as a fallback when the trial
#: has graded but Harbor has not yet written its `result.json`.
VERIFIER_REWARD = Path("verifier") / "reward.json"

#: How many digest mismatches to tolerate before concluding the disagreement is
#: systematic and aborting. One or two could be a corrupted checkout; a steady
#: trickle means our packer and Harbor's have diverged, and continuing would
#: write hundreds of rows nothing can resolve.
MISMATCH_ABORT_COUNT = 3
#: ...or this share of a large enough sample, whichever trips first. The count
#: alone would let a 480-task run with 2 bad tasks look identical to one where
#: every second task disagrees.
MISMATCH_ABORT_RATE = 0.10
MISMATCH_ABORT_MIN_SAMPLE = 10

#: The dataset-root directory that builds the environment images (SPEC 5.3e).
#: Small -- 40 MB against a 20.6 GB image -- so the *source* is stored and the
#: output is not.
BUILD_CONTEXT_DIR = "environment"
BUILD_SCRIPT = "build.sh"
#: The corpus's world source: 33 shared app-state trees under `worlds/` and 141
#: per-task overlays under `task_files/`. Stored layered (SPEC 12), which is
#: what makes storing it nearly free -- see `_ingest_package`.
WORLD_DIR = "world"
#: Part names, used as the `RegistryComponent.name` suffix and in the report.
#: Not a taxonomy, just stable labels for three rows that share a kind.
PART_ENVIRONMENT = "environment"
PART_WORLD = "world"
PART_SCRIPTS = "scripts"

#: Log a progress line every N tasks. Frequent enough to show life on a run
#: measured in tens of minutes, rare enough not to become the output.
PROGRESS_EVERY = 25


class IngestError(RuntimeError):
    """The input is not the shape this ingest reads."""


class DigestMismatchError(IngestError):
    """Computed digests disagree with the manifest, systematically.

    Raised rather than logged because continuing would write hundreds of rows
    keyed to digests that do not describe the bytes on disk.

    **It deliberately does not name a cause**, because there are three and they
    are not distinguishable from the mismatch alone. An earlier version of this
    message asserted "our packer has diverged from Harbor's" and was wrong the
    first time it fired -- the corpus had been edited underneath a manifest that
    was not regenerated. Asserting the most alarming hypothesis as fact sent the
    investigation in the wrong direction, which is worse than saying less.

    The three, and how to tell them apart:

    1. **The manifest is stale** -- the task directories changed after
       `dataset.toml` was written. Check by diffing a task against a bundle
       already stored under its recorded digest; if the stored snapshot still
       recomputes to the manifest value, our packer is fine and the tree moved.
       **Note that file mtimes are not evidence here**: observed in practice,
       the rewrite preserved mtimes, so the changed files looked older than the
       ingest that had already read them.
    2. **A Harbor version difference** -- the manifest was produced by a
       different Harbor than the one whose algorithm we implement. The version
       is reported beside the match rate for exactly this reason.
    3. **Our packer is wrong** -- the case worth stopping the world over, and
       the one to conclude only after ruling out the other two.
    """


# ---------------------------------------------------------------------------
# dataset ingest (SPEC 7.1 category C)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TaskOutcome:
    """What happened to one task, in enough detail to explain a run.

    `status` is deliberately a closed vocabulary rather than a bool: "skipped
    because already indexed" and "skipped because its digest was wrong" are the
    same non-event from the database's point of view and completely different
    news to a human.
    """

    name: str
    manifest_digest: str | None = None
    computed_digest: str | None = None
    #: "ingested" | "already_indexed" | "digest_mismatch" | "missing"
    #: | "unparseable" | "identity_conflict" | "verified" (dry run) | "failed"
    status: str = "failed"
    size_bytes: int = 0
    detail: str | None = None
    #: Image references this task declared, and whether each resolved. Kept per
    #: task so an unresolvable image is attributable rather than a global count.
    images: list[str] = field(default_factory=list)
    unresolved_images: list[str] = field(default_factory=list)
    #: True when `computed_digest` was *copied from the manifest* rather than
    #: derived from the bytes (ticket 004). Without this flag `digest_checked`
    #: would report every trusted task as verified -- a report claiming 480
    #: checks when 24 ran is worse than no report at all.
    digest_trusted: bool = False
    #: The already-indexed task this run linked images to (never in a dry run), whose
    #: run returns are revalidated once those links are committed.
    repaired_task_id: UUID | None = None

    @property
    def digest_checked(self) -> bool:
        if self.digest_trusted:
            return False
        return self.manifest_digest is not None and self.computed_digest is not None

    @property
    def digest_matches(self) -> bool:
        return self.digest_checked and self.manifest_digest == self.computed_digest


@dataclass(slots=True)
class StoredPart:
    """One non-task part of the package: the source a bundle is not enough without.

    `bytes_stored` means different things per part and `layered` says which, on
    purpose. For an archived part it is the archive's size; for a layered part
    it is bytes *newly* stored, so a world whose content already arrived inside
    the 480 bundles reports near zero. One number covering both without saying
    which would be a true number telling a lie.
    """

    name: str
    digest: str
    bytes_stored: int
    file_count: int
    layered: bool
    component_id: UUID | None = None


@dataclass(slots=True)
class DatasetIngestReport:
    dataset_name: str
    dataset_version: str | None = None
    manifest_task_count: int = 0
    attempted: int = 0
    outcomes: list[TaskOutcome] = field(default_factory=list)
    dataset_id: UUID | None = None
    content_hash: str | None = None
    bytes_stored: int = 0
    elapsed_seconds: float = 0.0
    dry_run: bool = False
    #: One entry per distinct image reference the corpus declares (SPEC 5.3e).
    images: dict[str, ResolvedImage] = field(default_factory=dict)
    #: How many image rows this run attributed to the corpus that brought them
    #: (SPEC 5.3e). Zero on a re-run, because an existing attribution names the
    #: manifest version that *introduced* the image and is never overwritten.
    images_attributed: int = 0
    #: The build context component, when the dataset root carried one. Kept as
    #: its own field beside `parts` because `EnvironmentImage` rows point at it
    #: specifically -- an image is built from the context, not from the world.
    build_context_component_id: UUID | None = None
    build_context_digest: str | None = None
    build_context_bytes: int = 0
    #: Every non-task part of the package, build context included. What makes
    #: the difference between a corpus that is catalogued and one that can be
    #: rebuilt and run.
    parts: list[StoredPart] = field(default_factory=list)
    #: Harbor's version, read from the manifest's own provenance. Reported
    #: beside the digest match rate because a mismatch has two possible causes
    #: -- our packer is wrong, or the manifest was written by a different
    #: Harbor than the one we pin -- and the version is what separates them.
    harbor_version: str | None = None
    #: Whether every task's bytes were rehashed, or only a sample (ticket 004).
    #: Reported so a summary can never imply more verification than happened.
    verify_all: bool = False
    sampled: int = 0

    def _count(self, status: str) -> int:
        return sum(1 for o in self.outcomes if o.status == status)

    @property
    def repaired_task_ids(self) -> list[UUID]:
        """Already-indexed tasks whose images this run checked with images enabled,
        even when nothing was linked; the commit's owner runs `revalidate_returns`."""
        return [o.repaired_task_id for o in self.outcomes if o.repaired_task_id]

    @property
    def unportable_images(self) -> list[ResolvedImage]:
        """Images no recipient of this package could obtain (SPEC 5.3e)."""
        return [r for r in self.images.values() if not r.is_portable]

    @property
    def ingested(self) -> int:
        return self._count("ingested") + self._count("ingested_drifted")

    @property
    def ingested_drifted(self) -> int:
        """Indexed under our computed digest because the manifest was stale."""
        return self._count("ingested_drifted")

    @property
    def already_indexed(self) -> int:
        return self._count("already_indexed")

    @property
    def verified_only(self) -> int:
        return self._count("verified")

    @property
    def failed(self) -> int:
        return sum(
            1
            for o in self.outcomes
            if o.status
            in {
                "failed",
                "missing",
                "unparseable",
                "digest_mismatch",
                "identity_conflict",
            }
        )

    @property
    def digest_checked(self) -> int:
        return sum(1 for o in self.outcomes if o.digest_checked)

    @property
    def digest_matched(self) -> int:
        return sum(1 for o in self.outcomes if o.digest_matches)

    @property
    def digest_match_rate(self) -> float | None:
        """The headline number. `None` when nothing was comparable."""
        checked = self.digest_checked
        return self.digest_matched / checked if checked else None

    @property
    def mismatches(self) -> list[TaskOutcome]:
        return [o for o in self.outcomes if o.status == "digest_mismatch"]


@dataclass(slots=True)
class ManifestEntry:
    """One `[[tasks]]` row of a `dataset.toml`."""

    qualified_name: str
    digest: str | None

    @property
    def dir_name(self) -> str:
        """The directory Harbor stores this task in -- the name past the org.

        Harbor writes `org/name` in the manifest and lays the directory out as
        `name`, so the two are not interchangeable and joining on the wrong one
        finds nothing.
        """
        _, _, short = self.qualified_name.partition("/")
        return short or self.qualified_name


def read_dataset_manifest(root: Path) -> tuple[dict[str, Any], list[ManifestEntry]]:
    """Parse `dataset.toml` into its `[dataset]` block and `[[tasks]]` rows."""
    manifest_path = Path(root) / DATASET_MANIFEST
    if not manifest_path.is_file():
        raise IngestError(f"no {DATASET_MANIFEST} at {root}")
    try:
        raw = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise IngestError(f"{manifest_path} is not valid TOML: {exc}") from exc

    dataset = raw.get("dataset") or {}
    entries = [
        ManifestEntry(
            qualified_name=str(item.get("name", "")),
            digest=item.get("digest") if isinstance(item.get("digest"), str) else None,
        )
        for item in raw.get("tasks", [])
        if isinstance(item, dict) and item.get("name")
    ]
    return dataset, entries


def dataset_content_hash(entries: Iterable[ManifestEntry]) -> str:
    """A reproducible hash over the manifest's task digests.

    Harbor has its own `compute_content_hash()`, and this is *not* it: `harbor`
    is an optional extra that is not installed here (the same reason
    `bundles.collect_hashed_files` reimplements the packager), so importing
    theirs is not available. Ours is defined over exactly the same inputs --
    sorted `name\\0digest` pairs -- so it has the property that matters: same
    tasks at same versions, same hash, and any change to either produces a
    different one.

    Flagged rather than hidden because `datasets.content_hash` documents itself
    as Harbor's. When `harbor` becomes a real dependency this should be replaced
    by their function and the stored hashes recomputed.
    """
    import hashlib

    outer = hashlib.sha256()
    for entry in sorted(entries, key=lambda e: e.qualified_name):
        outer.update(f"{entry.qualified_name}\0{entry.digest or ''}\n".encode())
    return f"sha256:{outer.hexdigest()}"


#: Spot-check sizing (SPEC 5.3d, ticket 004). The manifest is the authority for
#: an imported corpus; recomputing every digest means reading ~168 GB of logical
#: content to re-derive numbers Harbor already wrote. A sample is what keeps
#: determinism requirements off the import path without trusting blindly.
_SAMPLE_FLOOR = 10
_SAMPLE_FRACTION = 0.05


def select_digest_sample(count: int, *, seed: int = 0) -> frozenset[int]:
    """Indices to recompute: `max(10, 5%)`, chosen deterministically.

    Seeded so a re-run checks the *same* tasks. An unseeded sample would make a
    passing import unreproducible -- and worse, would make a flaky mismatch look
    like a flaky packer, which is the exact confusion ticket 001 exists to end.
    """
    if count <= 0:
        return frozenset()
    size = min(count, max(_SAMPLE_FLOOR, ceil(count * _SAMPLE_FRACTION)))
    return frozenset(Random(seed).sample(range(count), size))


async def ingest_dataset(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    root: Path,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    provenance: TaskProvenance = TaskProvenance.BENCHMARK_REFERENCE,
    commit_every: int | None = None,
    record_images: bool = True,
    extra_images: Sequence[str] = (),
    allow_digest_drift: bool = False,
    verify_all: bool = False,
    sample_seed: int = 0,
    layered: bool = True,
    on_progress: Callable[[DatasetIngestReport], None] | None = None,
) -> DatasetIngestReport:
    """Index every task in a Harbor dataset directory.

    `dry_run` verifies digests and reports what would happen without writing a
    row or a byte -- which is how you find out whether the corpus agrees with us
    before committing a hundred gigabytes to storage.

    **`commit_every` is what makes resumability real, and it is not optional in
    practice.** Without it the whole import is one transaction: the blobs land
    in object storage as they are written, but a crash at task 400 rolls back
    every row, so the next run re-packs and re-hashes all 400 -- the expensive
    half -- to rediscover work whose bytes were already on disk. Committing in
    batches turns "resume" from a claim into a property, at the cost of an
    import that can be interrupted midway and observed partially complete.

    It defaults to `None` because the caller owns the session and a service that
    commits someone else's transaction by surprise is worse than a slow restart.
    The CLI passes a value; a request handler would not.
    """
    # A dry run writes nothing, so it commits nothing whatever commit_every says.
    commit_every = None if dry_run else commit_every
    root = Path(root)
    started = time.monotonic()
    dataset, entries = read_dataset_manifest(root)
    if allow_digest_drift:
        logger.warning(
            "digest drift allowed: tasks whose content disagrees with the "
            "manifest will be indexed under the digest we computed. Use only "
            "when the manifest is known to be stale."
        )

    report = DatasetIngestReport(
        dataset_name=str(dataset.get("name") or root.name),
        dataset_version=(
            str(dataset["version"]) if isinstance(dataset.get("version"), str) else None
        ),
        manifest_task_count=len(entries),
        dry_run=dry_run,
    )
    report.harbor_version = detect_harbor_version(root)
    selected = entries[:limit] if limit is not None else entries
    report.attempted = len(selected)
    # Which entries get their bytes rehashed. `verify_all` restores the old
    # behaviour for when full verification is actually wanted.
    sample = (
        frozenset(range(len(selected)))
        if verify_all
        else select_digest_sample(len(selected), seed=sample_seed)
    )
    report.verify_all = verify_all
    report.sampled = len(sample)
    # Each batch locks its identities in (org, name) order, then its orgs by name, as
    # harbor_dataset_publish does, so it deadlocks no sorted caller or bundle upload.
    # Keyed on manifest names, which Harbor writes from each task.toml; a hand-edited
    # name only takes its own lock out of order, and no data is corrupted.
    batch = commit_every or len(selected)

    # Review finding shown invalid: a batch holds its org locks through
    # image repairs too, for at most one batch of row writes. Locking orgs only before a
    # batch's first new task would put its image-row inserts ahead of the org lock, so
    # two imports of one org could deadlock on one image row.
    async def lock_batch(start: int) -> None:
        """Lock the identities, then the orgs, then the member rows its new versions'
        writes lock (`lock_task_writes`), of the batch that begins at *start*."""
        from ge_api.services.canonical_task_counts import lock_task_writes

        chunk = selected[start : start + batch]
        names = [e.qualified_name.partition("/") for e in chunk]
        await lock_task_identities(session, ((org, name) for org, _, name in names))
        await lock_orgs(session, (org for org, _, _ in names))
        # A version indexed under a digest it is not rehashed for returns unwritten.
        digests = text_array(e.digest for e in chunk if e.digest)
        indexed = set(
            await session.scalars(
                sa.select(Task.digest).where(Task.digest == sa.any_(digests))
            )
        )
        written = [
            (org, name)
            for at, (entry, (org, _, name)) in enumerate(
                zip(chunk, names, strict=True), start
            )
            if entry.digest not in indexed or at in sample
        ]
        await lock_task_writes(
            session,
            tasks=await session.scalars(identity_versions(written)) if written else (),
            families=written,
        )

    # The build context uploads before any lock, because the upload writes no row and
    # a same-org publish would otherwise wait on it. Its row is written after the lock.
    context = (
        await _store_build_context(storage, root)
        if record_images and not dry_run
        else None
    )
    if not dry_run and selected:
        await lock_batch(0)

    # The build context first, so every image row can point at the source that
    # produces it rather than being backfilled afterwards.
    images: ImageCache | None = None
    if record_images:
        component = await _ingest_build_context(
            session, principal, root, dataset, context, report
        )
        images = ImageCache(
            session,
            # A corpus ingest brings images it did not build and cannot rebuild
            # -- re-running the conversion is the only path back to those bytes
            # (SPEC 5.3e). Stated rather than inferred: `registry_host IS NULL`
            # would have classified `ge-minimal` as imported too.
            origin=ImageOrigin.IMPORTED,
            build_context_component_id=(
                component.component_id if component is not None else None
            ),
            enabled=not dry_run,
        )
        for reference in extra_images:
            # Images the dataset builds but no task declares -- the grader here,
            # which separate-verifier mode builds per task from `tests/` and so
            # never names in a `task.toml`. Passed in rather than scraped out of
            # `build.sh`, because parsing a shell script for tags is a guess
            # that breaks the first time someone reformats it.
            await images.intern(reference)

    logger.info(
        "ingesting dataset %s: %d of %d tasks%s",
        report.dataset_name,
        len(selected),
        len(entries),
        " (dry run)" if dry_run else "",
    )

    try:
        for index, entry in enumerate(selected, start=1):
            if not dry_run and index > 1 and (index - 1) % batch == 0:
                await lock_batch(index - 1)
            outcome = await _ingest_one_task(
                session,
                storage,
                principal,
                root,
                entry,
                dry_run=dry_run,
                provenance=provenance,
                images=images,
                allow_digest_drift=allow_digest_drift,
                verify_digest=(index - 1) in sample,
                layered=layered,
            )
            report.outcomes.append(outcome)
            report.bytes_stored += outcome.size_bytes
            # Checked before the commit, so a batch containing a mismatch is never
            # made durable -- the abort must leave the index short, not wrong.
            _abort_on_systematic_mismatch(report)

            if commit_every and index % commit_every == 0:
                await session.commit()

            if index % PROGRESS_EVERY == 0 or index == len(selected):
                report.elapsed_seconds = time.monotonic() - started
                logger.info(
                    "  %d/%d  ingested=%d existing=%d failed=%d "
                    "digests %d/%d  %.1f GB  %.0fs",
                    index,
                    len(selected),
                    report.ingested,
                    report.already_indexed,
                    report.failed,
                    report.digest_matched,
                    report.digest_checked,
                    report.bytes_stored / 1e9,
                    report.elapsed_seconds,
                )
                if on_progress is not None:
                    on_progress(report)

        if images is not None:
            report.images = dict(images.resolutions)

        # After the loop on purpose, so the world's reported bytes are what it adds to
        # a store already holding the bundles (see `_ingest_package_sources`).
        if not dry_run:
            await _ingest_package_sources(
                session, storage, principal, root, dataset, report
            )

        if not dry_run and report.attempted:
            dataset_row = await _upsert_dataset(session, dataset, entries, report)
            report.dataset_id = dataset_row.dataset_id
            report.content_hash = dataset_row.content_hash
            if images is not None:
                # The corpus has an id only now. No task declares the grader, so this FK
                # is the only edge that reaches it.
                report.images_attributed = await images.attribute_to_dataset(
                    dataset_row.dataset_id
                )

        # Only a run that commits its own batches revalidates, once after its last
        # commit; a caller that owns the commit gets `report.repaired_task_ids`.
        ids = report.repaired_task_ids
        if commit_every and ids:
            await _revalidate_repaired(session, ids, failed=False)
    except Exception:
        # A run that commits its own batches drops the one it was building, then
        # revalidates what its committed batches linked.
        if commit_every:
            await _revalidate_repaired(session, report.repaired_task_ids, failed=True)
        raise

    report.elapsed_seconds = time.monotonic() - started
    return report


async def _revalidate_repaired(
    session: AsyncSession, repaired: list[UUID], *, failed: bool
) -> None:
    """Settle the transaction (roll back when *failed*), then revalidate the run returns
    of any *repaired* tasks, so no committed link leaves a stale return behind."""
    await (session.rollback() if failed else session.commit())
    if repaired:
        await revalidate_returns(session, repaired)
        await session.commit()


async def _ingest_one_task(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    root: Path,
    entry: ManifestEntry,
    *,
    dry_run: bool,
    provenance: TaskProvenance,
    images: ImageCache | None,
    allow_digest_drift: bool = False,
    verify_digest: bool = True,
    layered: bool = True,
) -> TaskOutcome:
    """Index one task, verifying its digest only when it is in the sample.

    `verify_digest=False` takes `entry.digest` as identity. That is the default
    import path per SPEC 5.3d: the manifest is Harbor's own output, and
    recomputing it means reading the corpus's full logical content to re-derive
    a number we already have.

    An entry with **no** digest is always recomputed regardless -- trusting an
    absent value is not trusting the manifest, it is inventing one.
    """
    outcome = TaskOutcome(name=entry.qualified_name, manifest_digest=entry.digest)
    task_dir = root / entry.dir_name
    if not task_dir.is_dir():
        outcome.status = "missing"
        outcome.detail = f"no directory {task_dir}"
        return outcome

    if verify_digest or entry.digest is None:
        try:
            outcome.computed_digest = harbor_content_digest(task_dir)
        except OSError as exc:
            outcome.status = "failed"
            outcome.detail = f"could not hash bundle: {exc}"
            return outcome
    else:
        outcome.computed_digest = entry.digest
        outcome.digest_trusted = True

    drifted = entry.digest is not None and outcome.computed_digest != entry.digest
    if drifted and not allow_digest_drift:
        # Not ingested: bytes stored under a digest we cannot corroborate would
        # make a wrong answer permanent and indistinguishable from a right one.
        outcome.status = "digest_mismatch"
        outcome.detail = (
            f"manifest says {entry.digest}, we computed {outcome.computed_digest}"
        )
        return outcome

    # The resumability check, and deliberately before anything expensive: an
    # already-indexed task costs one indexed SELECT rather than re-packing two
    # gigabytes.
    existing = await session.scalar(
        sa.select(Task.task_id).where(Task.digest == outcome.computed_digest)
    )
    try:
        if existing is not None:
            # Review (CodeRabbit, PR 1256): repair retains sampled manifest identity
            # (SPEC 5.3d); --verify-all corroborates every source before image repair.
            await _link_images(session, existing, task_dir, images, outcome)
            if images is not None and images.enabled:
                outcome.repaired_task_id = existing
            outcome.status = "already_indexed"
            return outcome

        if dry_run:
            await asyncio.to_thread(_record_declared_images, task_dir, outcome)
            outcome.status = "verified"
            return outcome

        result = await ingest_bundle(
            session, storage, principal, task_dir, layered=layered
        )
    except TaskOrgRefused as exc:
        outcome.status = "identity_conflict"
        outcome.detail = str(exc)
        return outcome
    except TaskIdentityInAuthoring:
        outcome.status = "identity_conflict"
        outcome.detail = "task identity is unavailable for immutable ingest"
        return outcome
    except BundleError as exc:
        outcome.status = "unparseable"
        outcome.detail = str(exc)
        return outcome

    # Set on the row `ingest_bundle` just created rather than passed into it:
    # provenance is a property of *this import*, not of bundle parsing, and
    # threading an import concern through the shared submit path is how that
    # path grows callers-specific parameters.
    result.task.provenance = provenance
    if result.created:
        result.task.state = provenance.imported_state
    await session.flush()

    # Review (Gitar, PR 1256): ingest_bundle already parsed this source, and
    # ingest does not mutate it; a later parse failure breaks that contract.
    # Returning "unparseable" here would conceal the task row already written.
    await _link_images(session, result.task.task_id, task_dir, images, outcome)

    # Indexed under the digest we computed, which is the honest record: a task
    # whose content drifted from the manifest is a *new version* of that task,
    # and the versioning design already says so -- new digest, new row. The
    # manifest value is kept on the outcome so the drift stays visible in the
    # report rather than disappearing into a successful count.
    outcome.status = "ingested_drifted" if drifted else "ingested"
    outcome.size_bytes = result.size_bytes
    return outcome


def detect_harbor_version(root: Path) -> str | None:
    """Which Harbor wrote the digests we are checking against.

    Reported beside the digest match rate because a mismatch has two possible
    causes and only one of them is our bug. `dataset.toml` is local conversion
    output rather than a published artifact, so its digests were produced by
    whatever Harbor ran the conversion on this machine. If those digests
    disagreed with ours, the question "is our packer wrong, or did the
    conversion run under a different Harbor than we pin" would be unanswerable
    without this.

    Harbor does not stamp its version into `dataset.toml`, so the version is
    read from the job lock files it *does* stamp (`lock.json` carries
    `harbor.version`), falling back to the installed CLI. Both are recorded as
    what they are -- evidence about this machine, not a property of the corpus.
    """
    root = Path(root)
    # A job run against this dataset is the closest available witness: same
    # machine, same day, same CLI.
    for candidate in (root, root.parent):
        for lock in sorted(candidate.rglob("lock.json"))[:5]:
            data = _read_json(lock)
            version = ((data or {}).get("harbor") or {}).get("version")
            if isinstance(version, str) and version:
                return version

    import shutil
    import subprocess

    if shutil.which("harbor") is None:
        return None
    try:
        result = subprocess.run(
            ["harbor", "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip().splitlines()[0] if result.stdout.strip() else None


def package_root(root: Path) -> Path | None:
    """The directory holding `environment/`, given a dataset or `tasks/` path.

    Pointing the CLI at `tasks/` is the normal invocation and must not silently
    lose the rest of the package, which sits one level up in the apex layout.
    """
    root = Path(root)
    for candidate in (root, root.parent):
        if (candidate / BUILD_CONTEXT_DIR).is_dir():
            return candidate
    return None


def _root_scripts(package: Path) -> list[Path]:
    """Every regular file directly at the package root.

    Discovered rather than named. In apex these are `build.sh`,
    `unpack-world.sh`, and `serve-source.sh`, but a fourth script must not need
    an edit here to be preserved -- a list of filenames is a list that goes
    stale silently, and the failure mode is a package missing the one step
    nobody wrote down.
    """
    return sorted(p for p in package.iterdir() if p.is_file() and not p.is_symlink())


def _count_files(source: Path) -> int:
    return sum(1 for p in source.rglob("*") if p.is_file() and not p.is_symlink())


async def _store_part(
    storage: ObjectStorage, source: Path, *, layered: bool
) -> tuple[str, int, int]:
    """Store one part, returning `(digest, bytes_stored, file_count)`."""
    stored = (
        await storage.put_dir_layered(source)
        if layered
        else await storage.put_dir(source)
    )
    return stored.digest, stored.size_bytes, _count_files(source)


async def _upsert_part_component(
    session: AsyncSession,
    principal: Principal,
    *,
    qualified: str,
    version: str,
    part: StoredPart,
    description: str,
) -> RegistryComponent:
    """The catalogue row for one stored part, idempotent on its digest."""
    existing = await session.scalar(
        sa.select(RegistryComponent).where(
            RegistryComponent.kind == ComponentKind.ENVIRONMENT_IMAGE,
            RegistryComponent.digest == part.digest,
        )
    )
    if existing is not None:
        part.component_id = existing.component_id
        return existing

    org, _, name = qualified.partition("/")
    component = RegistryComponent(
        kind=ComponentKind.ENVIRONMENT_IMAGE,
        org=org or qualified,
        name=f"{name or qualified}-{part.name}",
        version=version,
        digest=part.digest,
        publisher_id=principal.user_id,
        description=description,
    )
    session.add(component)
    await session.flush()
    part.component_id = component.component_id
    return component


async def _store_build_context(storage: ObjectStorage, root: Path) -> StoredPart | None:
    """Upload the package's `environment/` archive, or return None without a package.
    The store is content-addressed and writes no row, so this runs before any lock."""
    package = package_root(root)
    if package is None:
        return None
    source = package / BUILD_CONTEXT_DIR
    digest, size, files = await _store_part(storage, source, layered=False)
    return StoredPart(
        name=PART_ENVIRONMENT,
        digest=digest,
        bytes_stored=size,
        file_count=files,
        layered=False,
    )


async def _ingest_build_context(
    session: AsyncSession,
    principal: Principal,
    root: Path,
    dataset: dict[str, Any],
    part: StoredPart | None,
    report: DatasetIngestReport,
) -> RegistryComponent | None:
    """Record the uploaded `environment/` archive as a component, or return None if
    nothing was uploaded; every image row links to that component (SPEC 5.3e)."""
    if part is None:
        return None

    qualified = str(dataset.get("name") or Path(root).name)
    component = await _upsert_part_component(
        session,
        principal,
        qualified=qualified,
        version=str(dataset.get("version") or "0"),
        part=part,
        description=(
            f"Environment image build context for {qualified} "
            f"({BUILD_CONTEXT_DIR}/): Dockerfiles, runtime shims, and vendored "
            "MCP servers. The source that produces the images, never the image "
            "bytes."
        ),
    )
    report.parts.append(part)
    report.build_context_digest = part.digest
    report.build_context_bytes = part.bytes_stored
    report.build_context_component_id = part.component_id
    return component


async def _ingest_package_sources(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    root: Path,
    dataset: dict[str, Any],
    report: DatasetIngestReport,
) -> None:
    """Store the rest of the package: `world/` and the root scripts.

    Two parts, because 480 bundles are a catalogue rather than something anyone
    can rebuild:

    * **`world/`** -- the 33 shared world trees and 141 per-task overlays.
      Layered (SPEC 12, D23), which is what makes storing it nearly free: the
      generator hardlinks each task's `environment/` out of a world tree, so
      every one of `world/`'s 5,896 inodes is already inside a bundle. It is
      not a runtime input for these tasks -- each carries its world in its own
      `environment/`, which Harbor uploads and `apex-stage` installs -- but it
      is what regenerates the corpus and what `serve-source.sh` serves to the
      `apex-import` path.
    * **The root scripts** -- `build.sh` and its siblings. Previously only the
      *existence* of `build.sh` was recorded, which is the gap that matters most
      for its size: the two `docker build` invocations, the two image tags, and
      the `.dockerignore` the script writes before building are unrecoverable
      from `environment/` alone.

    Runs **after** the task loop, and that ordering is the measurement. Storing
    the world first would have it pay for every byte the bundles then dedupe
    against -- the same total, but it would report the shared content as a cost
    of `world/` rather than as content the bundles already carry. Stored last,
    `size_bytes` is the honest marginal cost of adding the world to the package,
    which on this corpus is the number the whole design question turned on.

    D15 stands: `world/` gets no table and no entity. It is content addressed by
    a manifest exactly as a bundle is.
    """
    package = package_root(root)
    if package is None:
        return

    qualified = str(dataset.get("name") or Path(root).name)
    version = str(dataset.get("version") or "0")

    world = package / WORLD_DIR
    if world.is_dir():
        digest, size, files = await _store_part(storage, world, layered=True)
        part = StoredPart(
            name=PART_WORLD,
            digest=digest,
            bytes_stored=size,
            file_count=files,
            layered=True,
        )
        await _upsert_part_component(
            session,
            principal,
            qualified=qualified,
            version=version,
            part=part,
            description=(
                f"World source for {qualified} ({WORLD_DIR}/): shared world "
                "trees and per-task overlays. Stored layered, so bytes it "
                "shares with the task bundles are stored once. Regenerates the "
                "corpus and feeds serve-source.sh and apex-import; tasks "
                "themselves carry their world inside the bundle."
            ),
        )
        report.parts.append(part)

    scripts = _root_scripts(package)
    if not scripts:
        return
    # Staged into a temp directory because the port stores trees, not loose
    # files, and one digest per part is what keeps a part addressable.
    # Kilobytes, so the copy costs nothing worth avoiding.
    with TemporaryDirectory() as tmp:
        staged = Path(tmp) / PART_SCRIPTS
        staged.mkdir()
        for script in scripts:
            shutil.copyfile(script, staged / script.name)
        digest, size, files = await _store_part(storage, staged, layered=False)
    part = StoredPart(
        name=PART_SCRIPTS,
        digest=digest,
        bytes_stored=size,
        file_count=files,
        layered=False,
    )
    await _upsert_part_component(
        session,
        principal,
        qualified=qualified,
        version=version,
        part=part,
        description=(
            f"Package scripts for {qualified}: "
            + ", ".join(script.name for script in scripts)
            + ". Archive format v2 normalises mode to 0644, so these "
            "materialise without the executable bit -- chmod +x after "
            "extraction. Permissions must not be able to move a digest."
        ),
    )
    report.parts.append(part)


class ImageCache:
    """Resolves each distinct image reference once per run, then reuses the row.

    All 480 apex tasks name the same `apex-agents-env:0.2.0`. Shelling out to
    `docker image inspect` per task would be 480 subprocesses to learn one fact,
    so resolution is memoized on the reference string and only the link rows
    differ per task.

    Kept as an object rather than a module-level dict because it holds a
    *session*-scoped identity map: the `EnvironmentImage` rows it hands back are
    attached to one session, and caching them across sessions would hand out
    detached instances.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        origin: ImageOrigin,
        build_context_component_id: UUID | None = None,
        enabled: bool = True,
    ) -> None:
        """*origin* is required and has no default, deliberately.

        Every row this cache writes states where its image came from, and the
        only way to guarantee that is to leave no way to not say. Corpus ingest
        passes `imported`; 018's composed-image builder will pass `composed`; a
        platform-image registrar passes `platform`. A new call site that has
        not thought about it does not construct.
        """
        self._session = session
        self._origin = origin
        self._build_context_component_id = build_context_component_id
        self._enabled = enabled
        self._rows: dict[str, EnvironmentImage | None] = {}
        #: Resolution outcomes, for the report. Keyed by reference so the same
        #: missing image is reported once rather than 480 times.
        self.resolutions: dict[str, ResolvedImage] = {}

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def intern(self, reference: str) -> EnvironmentImage | None:
        """The row for *reference*, resolving and inserting it on first sight."""
        if not self._enabled or not reference:
            return None
        if reference in self._rows:
            return self._rows[reference]

        resolved = await resolve_image(reference)
        self.resolutions[reference] = resolved
        if resolved.resolution_error:
            # Recorded, not raised (SPEC 5.3e): a declared image missing from
            # this machine is a fact about the package, not a reason to abandon
            # the other 479 tasks. The row is still written so the reference is
            # queryable and a later run can fill in the digest.
            logger.warning(
                "could not resolve image %s: %s", reference, resolved.resolution_error
            )

        row = await record_image(
            self._session,
            resolved,
            origin=self._origin,
            build_context_component_id=self._build_context_component_id,
        )
        self._rows[reference] = row
        return row

    async def attribute_to_dataset(self, dataset_id: UUID) -> int:
        """Record which corpus manifest brought these images in.

        **A post-pass rather than a constructor argument, because the dataset
        row does not exist yet when images are interned.** `ingest_dataset`
        writes images before the task loop (so every task can link to a row
        that is already there) and upserts the dataset after it (because
        `task_count` and `content_hash` describe what actually landed). Moving
        the upsert earlier would fix the ordering and change a function three
        other tickets are editing; five lines here does not.

        Only `imported` rows are attributed, and an existing attribution is
        never overwritten: this FK records the manifest version that
        *introduced* the image, so a second corpus naming the same image does
        not get to claim it. Returns the number of rows attributed.
        """
        image_ids = [row.image_id for row in self._rows.values() if row is not None]
        if not self._enabled or not image_ids:
            return 0
        result = await self._session.execute(
            sa.update(EnvironmentImage)
            .where(
                EnvironmentImage.image_id.in_(image_ids),
                EnvironmentImage.image_origin == ImageOrigin.IMPORTED,
                EnvironmentImage.imported_from_dataset_id.is_(None),
            )
            .values(imported_from_dataset_id=dataset_id)
        )
        await self._session.flush()
        return cast(CursorResult[Any], result).rowcount or 0


def _declared_images(task_dir: Path) -> list[tuple[str, str]]:
    """Return declared (reference, role) pairs, propagating admission refusals."""
    metadata = parse_bundle(task_dir)
    pairs = []
    if metadata.docker_image:
        pairs.append((metadata.docker_image, "agent"))
    if metadata.verifier_docker_image:
        pairs.append((metadata.verifier_docker_image, "verifier"))
    return pairs


def _record_declared_images(task_dir: Path, outcome: TaskOutcome) -> None:
    """Report what a task declares without touching docker or the database."""
    outcome.images = [reference for reference, _ in _declared_images(task_dir)]


async def _link_images(
    session: AsyncSession,
    task_id: UUID,
    task_dir: Path,
    images: ImageCache | None,
    outcome: TaskOutcome,
) -> None:
    """Record which images this task version needs in order to run.

    The link is what turns "what does this package require" into a query rather
    than an inspection, which is the point of recording images at all.
    """
    declared = await asyncio.to_thread(_declared_images, task_dir)
    outcome.images = [reference for reference, _ in declared]
    if images is None or not images.enabled:
        return

    for reference, role in declared:
        row = await images.intern(reference)
        if row is None:
            continue
        if row.resolved_digest is None:
            outcome.unresolved_images.append(reference)
        exists = await session.scalar(
            sa.select(TaskEnvironmentImage.task_id).where(
                TaskEnvironmentImage.task_id == task_id,
                TaskEnvironmentImage.image_id == row.image_id,
                TaskEnvironmentImage.role == role,
            )
        )
        if exists is None:
            session.add(
                TaskEnvironmentImage(task_id=task_id, image_id=row.image_id, role=role)
            )
    await session.flush()


def _abort_on_systematic_mismatch(report: DatasetIngestReport) -> None:
    """Stop the run if the digests are disagreeing as a rule, not as an accident."""
    mismatches = report.mismatches
    if not mismatches:
        return
    checked = report.digest_checked
    rate = len(mismatches) / checked if checked else 1.0
    systematic = len(mismatches) >= MISMATCH_ABORT_COUNT or (
        checked >= MISMATCH_ABORT_MIN_SAMPLE and rate >= MISMATCH_ABORT_RATE
    )
    if not systematic:
        return
    example = mismatches[0]
    raise DigestMismatchError(
        f"{len(mismatches)} of {checked} digests disagree with the manifest "
        f"({rate:.0%}), so the run stopped rather than index content under "
        f"digests that do not describe it.\n"
        f"  example: {example.name}\n"
        f"    manifest: {example.manifest_digest}\n"
        f"    computed: {example.computed_digest}\n"
        f"  harbor version (this machine): {report.harbor_version or 'unknown'}\n"
        f"\n"
        f"  Three causes, in order of likelihood -- do not assume the third:\n"
        f"    1. the tree changed after dataset.toml was written (regenerate "
        f"the manifest, or re-run with --allow-digest-drift)\n"
        f"    2. the manifest was written by a different Harbor than we "
        f"implement (compare the version above)\n"
        f"    3. our packer diverged from Harbor's (conclude only after 1 and "
        f"2 are ruled out)\n"
        f"  mtimes will not settle 1: a rewrite that preserves them looks "
        f"older than the ingest that read it. Diff a task against the bundle "
        f"already stored under its recorded digest instead."
    )


async def _upsert_dataset(
    session: AsyncSession,
    dataset: dict[str, Any],
    entries: list[ManifestEntry],
    report: DatasetIngestReport,
) -> Dataset:
    """One row per (name, content_hash) -- a suite is a manifest (SPEC 8.3).

    Keyed on the content hash rather than the name so re-importing a changed
    corpus creates a second, distinguishable suite instead of silently
    redefining the one a leaderboard already refers to.
    """
    qualified = str(dataset.get("name") or report.dataset_name)
    org, _, _ = qualified.partition("/")
    content_hash = dataset_content_hash(entries)

    existing = await session.scalar(
        sa.select(Dataset).where(
            Dataset.name == qualified, Dataset.content_hash == content_hash
        )
    )
    if existing is not None:
        return existing

    row = Dataset(
        name=qualified,
        org=org or qualified,
        version=(
            str(dataset["version"]) if isinstance(dataset.get("version"), str) else None
        ),
        description=(
            str(dataset["description"])
            if isinstance(dataset.get("description"), str)
            else None
        ),
        content_hash=content_hash,
        task_count=len(entries),
        harbor_payload=dataset,
    )
    session.add(row)
    await session.flush()
    return row


# ---------------------------------------------------------------------------
# job ingest (SPEC 7.1 category A)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TrialOutcome:
    trial_name: str
    trial_id: UUID | None = None
    #: "ingested" | "already_indexed" | "incomplete" | "unreadable" | "failed"
    status: str = "failed"
    task_digest: str | None = None
    task_resolved: bool = False
    reward_count: int = 0
    detail: str | None = None


@dataclass(slots=True)
class JobIngestReport:
    job_id: UUID | None = None
    harbor_job_id: UUID | None = None
    job_created: bool = False
    trial_dirs: int = 0
    outcomes: list[TrialOutcome] = field(default_factory=list)
    rewards_written: int = 0
    elapsed_seconds: float = 0.0
    dry_run: bool = False

    def _count(self, status: str) -> int:
        return sum(1 for o in self.outcomes if o.status == status)

    @property
    def ingested(self) -> int:
        return self._count("ingested") + self._count("ingested_drifted")

    @property
    def ingested_drifted(self) -> int:
        """Indexed under our computed digest because the manifest was stale."""
        return self._count("ingested_drifted")

    @property
    def already_indexed(self) -> int:
        return self._count("already_indexed")

    @property
    def incomplete(self) -> int:
        return self._count("incomplete")

    @property
    def unreadable(self) -> int:
        """Trials whose `result.json` exists and cannot be parsed.

        Counted apart from `incomplete` because the two need opposite
        responses. An incomplete trial is waiting on Harbor and a re-run picks
        it up for free; an unreadable one will never resolve itself, because
        the bytes on disk are damaged. Folding them together reports a
        permanent data loss as a pending job -- which is what this ticket found
        16 of, all damaged by an upstream redaction pass that replaced numeric
        literals in `result.json` with a marker.
        """
        return self._count("unreadable")

    @property
    def failed(self) -> int:
        return self._count("failed")

    @property
    def tasks_resolved(self) -> int:
        return sum(1 for o in self.outcomes if o.task_resolved)


async def ingest_job(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    job_dir: Path,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    model_catalogs: ModelCatalogService | None = None,
) -> JobIngestReport:
    """Index a Harbor job output directory: the job, then every trial in it.

    **The writing is `services.results`', not ours.** That module already turns
    a `JobResult` and its `TrialResult`s into category A rows -- upserted on
    Harbor's own ids, with token and cost totals transcribed from
    `TrialResult.compute_token_cost_totals()`, multi-step rewards namespaced by
    step, and cost attribution recorded per trial. Rewriting any of that here
    would produce a second answer to questions that must have one, which is the
    exact failure this codebase keeps designing against.

    What is genuinely ours is the part that module cannot do: it takes a
    `job_id` that already exists, because in the normal flow we submitted the
    job and generated that id before Harbor ran anything. A corpus job was run
    *outside* our queue, so the `job_submissions` row it references has to be
    reconstructed from the output directory first (SPEC 8.7 item 1).

    The other half that is ours is honesty about partial output. Harbor
    snapshots the job's `result.json` while trials are still running, so a
    directory legitimately holds trials with no result document -- and, more
    confusingly, trials that finished *grading* after the snapshot and have a
    `verifier/reward.json` but still no `result.json`. `read_trial_results`
    silently skips both, which is right for the worker and wrong for an
    operator running an import: "5 of 8 trials" needs to say which three and
    why. So they are enumerated and reported rather than quietly dropped.

    They are never invented into rows. A trial row is keyed by Harbor's
    `TrialResult.id`, and a trial with no result document has no such id;
    minting one would create a row the real result can never reconcile with,
    turning a re-run from a repair into a duplication. Re-running once Harbor
    finishes picks them up for free.
    """
    job_dir = Path(job_dir)
    started = time.monotonic()
    report = JobIngestReport(dry_run=dry_run)

    job_payload = _read_json(job_dir / RESULT_JSON)
    if job_payload is None:
        raise IngestError(f"no {RESULT_JSON} at {job_dir}; nothing to index")

    report.harbor_job_id = _as_uuid(job_payload.get("id"))

    # A trial directory is one that Harbor started: it always has a lock file,
    # whether or not it ever produced a result.
    trial_dirs = sorted(
        p for p in job_dir.iterdir() if p.is_dir() and (p / LOCK_JSON).is_file()
    )
    report.trial_dirs = len(trial_dirs)

    # The agent lock is read only for a job the source check applies to, as ingest reads
    # it; a submission this import creates names no source agent.
    existing = await _imported_submission(session, job_payload)
    # The shared filesystem reader merges each lock digest while carrying
    # sidecars in private typed candidates, separate from forgeable mappings.
    # An operator's local corpus: its tasks sit under this machine's bundle root.
    batch = _read_trial_results(
        job_dir,
        task_bundle_root=get_settings().bundle_root,
        read_agent_lock=existing is not None
        and await _checks_agent_lock(session, existing.job_id),
    )
    candidates = {}
    payloads: dict[str, dict[str, Any]] = {}
    for candidate in batch.candidates:
        if isinstance(candidate.result, dict):
            name = str(candidate.result.get("trial_name") or "")
            candidates[name] = candidate
            payloads[name] = candidate.result
    selected = trial_dirs[:limit] if limit is not None else trial_dirs

    for trial_dir in selected:
        report.outcomes.append(
            await _classify_trial(session, trial_dir, payloads.get(trial_dir.name))
        )

    if dry_run:
        report.rewards_written = sum(o.reward_count for o in report.outcomes)
        report.elapsed_seconds = time.monotonic() - started
        return report

    submission, created = await _ensure_submission(
        session, principal, job_dir, job_payload
    )
    report.job_id = submission.job_id
    report.job_created = created

    logger.info(
        "ingesting job %s (harbor %s): %d trial dirs, %d with results",
        submission.job_id,
        report.harbor_job_id,
        len(selected),
        sum(1 for o in report.outcomes if o.status not in {"incomplete", "unreadable"}),
    )

    # Typed candidates are selected explicitly so `--limit` applies without
    # serializing sidecars back into forgeable `trial_results` mappings.
    ingestable = [candidates[d.name] for d in selected if d.name in candidates]
    summary = await ingest_job_result(
        session,
        submission.job_id,
        job_payload,
        submitted_by=principal.user_id,
        # Stated rather than inferred (SPEC 5.3c, D14). Harbor's `result.json`
        # does not record which credential paid, and every job directory this
        # imports is a local run from before the concept existed -- so the only
        # true answer is that we do not know, and not knowing is ineligible for
        # delivery. Leaving it to the inference would reach the same value by
        # accident; saying it makes the backfill's claim reviewable.
        credential_source=CredentialSource.UNKNOWN,
        output_dir=job_dir,
        _trial_candidates=ingestable,
        model_catalogs=model_catalogs,
    )
    report.rewards_written = summary.n_rewards
    quarantined = {item.trial_id: item for item in summary.quarantined}
    for outcome in report.outcomes:
        if (
            outcome.status not in {"incomplete", "unreadable"}
            and outcome.trial_id in quarantined
        ):
            outcome.status = "failed"
            outcome.reward_count = 0
            outcome.detail = (
                "trial result quarantined after structural validation "
                f"({quarantined[outcome.trial_id].reason})"
            )

    report.elapsed_seconds = time.monotonic() - started
    logger.info(
        "job %s: %d trials ingested, %d already indexed, %d incomplete, "
        "%d unreadable, %d quarantined, %d rewards, %.0fs",
        submission.job_id,
        report.ingested,
        report.already_indexed,
        report.incomplete,
        report.unreadable,
        summary.n_quarantined,
        report.rewards_written,
        report.elapsed_seconds,
    )
    return report


async def _classify_trial(
    session: AsyncSession,
    trial_dir: Path,
    payload: dict[str, Any] | None,
) -> TrialOutcome:
    """Decide what this trial directory is, before anything is written.

    Done up front because `ingest_job_result` upserts, and an upsert cannot
    tell you afterwards whether a row was new. "3 ingested, 2 already indexed"
    and "5 ingested" are the same database state and different news to whoever
    is watching an import.
    """
    outcome = TrialOutcome(trial_name=trial_dir.name)
    if payload is None:
        # Three different things arrive here and only two of them are the
        # trial's own fault. `read_trial_results` drops a document it cannot
        # parse with a log line, so absence of a payload does not mean absence
        # of a file -- and reporting a damaged result as "did not finish" tells
        # an operator to wait for a run that already ended.
        if (trial_dir / RESULT_JSON).is_file():
            outcome.status = "unreadable"
            outcome.detail = "result.json present but unparseable"
        else:
            outcome.status = "incomplete"
            outcome.detail = (
                "graded but no result.json yet"
                if (trial_dir / VERIFIER_REWARD).is_file()
                else "no result.json (trial did not finish)"
            )
        return outcome

    outcome.trial_id = _as_uuid(payload.get("id"))
    if outcome.trial_id is None:
        outcome.status = "failed"
        outcome.detail = "result.json has no usable trial id"
        return outcome

    # Merged in by `read_trial_results`; the underscore marks it as ours rather
    # than a field of Harbor's `TrialResult`.
    outcome.task_digest = payload.get("_lock_task_digest")
    if outcome.task_digest:
        outcome.task_resolved = (
            await session.scalar(
                sa.select(Task.task_id).where(Task.digest == outcome.task_digest)
            )
        ) is not None

    rewards = (payload.get("verifier_result") or {}).get("rewards") or {}
    outcome.reward_count = len(team_rewards(rewards))
    outcome.status = (
        "already_indexed"
        if await session.get(Trial, outcome.trial_id) is not None
        else "ingested"
    )
    return outcome


async def _imported_submission(
    session: AsyncSession, payload: dict[str, Any]
) -> JobSubmission | None:
    """The submission whose job row carries *payload*'s Harbor id, which an earlier
    ingest of the same job wrote, or None."""
    harbor_job_id = _as_uuid(payload.get("id"))
    if harbor_job_id is None:
        return None
    return await session.scalar(
        sa.select(JobSubmission)
        .join(Job, Job.job_id == JobSubmission.job_id)
        .where(Job.harbor_job_id == harbor_job_id)
    )


async def _ensure_submission(
    session: AsyncSession,
    principal: Principal,
    job_dir: Path,
    payload: dict[str, Any],
) -> tuple[JobSubmission, bool]:
    """Reconstruct the `job_submissions` row a corpus job never had.

    Two records share the word "job" (`db/tables/jobs.py`): `job_submissions` is
    what we promised to run, `jobs` is what came back. In the normal flow the
    first exists before Harbor starts. A job run outside our queue inverts that,
    so the submission is rebuilt from the output directory -- and it must be,
    because `jobs.job_id` is a foreign key to it.

    Idempotent through Harbor's id: re-importing the same directory finds the
    job row we already wrote and reuses its `job_id` rather than creating a
    second submission that would split one job's trials across two records.
    """
    # Review (#2539 asked for one lookup): read again here, because the caller's read
    # precedes classifying every trial, and an import of the same directory running
    # alongside may have written the row since; this read narrows that window (#2601).
    existing = await _imported_submission(session, payload)
    if existing is not None:
        return existing, False

    finished_at = _as_datetime(payload.get("finished_at"))
    submission = JobSubmission(
        kind="harbor_run",
        submitted_by=principal.user_id,
        # A job with no `finished_at` was still running when Harbor wrote this
        # snapshot; recording it as succeeded would make a re-import look
        # unnecessary when it is exactly what is needed.
        status=RunStatus.SUCCEEDED if finished_at else RunStatus.RUNNING,
        orchestration="external",
        environment=_environment_of(job_dir),
        harbor_job_config=_read_json(job_dir / CONFIG_JSON) or {},
        output_dir=str(job_dir),
        started_at=_as_datetime(payload.get("started_at")),
        finished_at=finished_at,
    )
    session.add(submission)
    await session.flush()
    return submission, True


def _environment_of(job_dir: Path) -> str:
    """Harbor's `--env` provider, from the job lock file. Defaults to docker."""
    lock = _read_json(job_dir / LOCK_JSON) or {}
    trials = lock.get("trials") or []
    if trials and isinstance(trials[0], dict):
        env = (trials[0].get("environment") or {}).get("type")
        if isinstance(env, str) and env:
            return env
    return "docker"


def _read_json(path: Path) -> dict[str, Any] | None:
    """Read a JSON document, or `None` if it is absent or unreadable.

    Unreadable counts as absent on purpose: these files are written by a running
    job, so catching a half-written one is expected rather than exceptional, and
    the next run reads it whole.
    """
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        logger.warning("unreadable JSON at %s; treating as absent", path)
        return None
    return data if isinstance(data, dict) else None


def _as_uuid(value: Any) -> UUID | None:
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _as_datetime(value: Any) -> datetime | None:
    """Parse Harbor's timestamps, which are inconsistently zoned.

    A job's `started_at` is naive (`...15:41:38.187844`) while its `updated_at`
    carries a `Z`. Our columns are timezone-aware, so a naive value is read as
    UTC rather than rejected -- Harbor's runner works in UTC, and dropping the
    field would lose a timestamp over a formatting difference.
    """
    if not isinstance(value, str) or not value:
        return None
    from datetime import UTC

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


__all__ = [
    "DATASET_MANIFEST",
    "DatasetIngestReport",
    "DigestMismatchError",
    "IngestError",
    "JobIngestReport",
    "ManifestEntry",
    "TaskOutcome",
    "TrialOutcome",
    "dataset_content_hash",
    "ingest_dataset",
    "ingest_job",
    "parse_bundle",
    "read_dataset_manifest",
]
