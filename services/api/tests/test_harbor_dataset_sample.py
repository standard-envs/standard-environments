"""Ticket 116 M4: the frozen 20-item sample, and 116-E2 across two databases.

Five claims, in the order they have to hold.

The sample is **frozen**: twenty `dataset/task` identities chosen from
structural attributes before any task outcome was known, recorded in
`samples/frozen-sample.toml` with the subset each one landed in and why. No
member may be silently replaced, so the first test asserts every one of them is
still on the mount, the second asserts every one is still its descriptor's
first entry -- which is what `--limit 1` relies on to select it -- and the
third asserts that every member the sample calls `expected_refusal` still
refuses with exactly the code recorded against it, and the fourth that every
member it calls `publishable` still converts to exactly one task with no
conversion failure. A member that started publishing, one that stopped, or one
whose refusal changed shape fails here rather than quietly changing what the
sample means.

The fifth is 116-E2 itself. Two independently created, independently migrated
databases take the same envelopes, and the content projection that comes back
out of them is compared byte for byte. Not one database imported twice -- that
would prove replay, which M2 already proves -- because the claim here is that
the projection is a function of the manifest bytes and nothing else.

**Everything here reads `/Volumes/datasets/harbor-datasets`**, so every test
carries `apex` and CI deselects the marker rather than skipping at runtime: a
suite that silently no-ops when the mount is absent is a suite that stops
noticing. `make test-apex` runs it on a machine that has the mount.
"""

from __future__ import annotations

import json
import os
import shutil
import tomllib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import pytest
import sqlalchemy as sa
from harbor_dataset_test_support import (
    admin_principal,
    create_second_database,
    valid_storage,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ge_api.db.tables import User
from ge_api.services.harbor_dataset_curate import (
    MANIFEST_NAME,
    CurationRefused,
    curate_dataset,
    digest_bytes,
)
from ge_api.services.harbor_dataset_import import (
    HarborDatasetImporter,
    ImportLimits,
    ImportReport,
    LocalManifestReader,
    ManifestLocation,
)
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    SessionScope,
)
from ge_core.ports.identity import Role

pytestmark = pytest.mark.apex

#: The read-only export the sample is frozen against. Overridable only so a
#: machine that mounts it somewhere else can still run the suite; nothing here
#: ever writes to it.
HARBOR_DATASETS = Path(
    os.environ.get("P116_HARBOR_DATASETS", "/Volumes/datasets/harbor-datasets")
)

REPO_ROOT = Path(__file__).resolve().parents[3]

#: The frozen sample itself, resolved from this file rather than from the
#: working directory: `read_frozen_sample(Path("samples/frozen-sample.toml"))`
#: is only correct when pytest happens to have been invoked from the repo root,
#: and a sample that silently reads nothing is worse than one that cannot be
#: found at all.
FROZEN_SAMPLE = REPO_ROOT / "samples" / "frozen-sample.toml"

#: Where curated envelopes land. Local disk, always: the mount is read-only and
#: is the input, and after Task 6 nothing may read it at all.
#:
#: Required rather than defaulted -- the fallback used to be one machine's home
#: directory, which put a principal's path in the repository. Unset, the
#: envelope-backed tests skip and name the variable; the `apex` marker is what
#: keeps this suite out of CI, so the skip means "this machine was not told
#: where to cache envelopes" rather than a silent no-op in the gate.
SAMPLE_ENVELOPES = (
    Path(os.environ["P116_SAMPLE_ENVELOPE"])
    if os.environ.get("P116_SAMPLE_ENVELOPE")
    else None
)

#: One committed admin per E2 database. The suite's own `users` fixture writes
#: inside the outer transaction that is always rolled back, so nothing it
#: creates is visible to a publisher committing through its own engine, and
#: `tasks.contributor_id` references this row.
SAMPLE_ADMIN_ID = "dev-sample-admin"

Subset = Literal["publishable", "expected_refusal"]


@dataclass(frozen=True, slots=True)
class FrozenMember:
    """One frozen sample member, and the verdict recorded against it.

    `expected_code` is a `CurationRefused` code. Every refusal the twenty
    members produce today is decided by the curator before an envelope exists,
    so there is nothing to publish and no import diagnostic to read one off.
    `reason` says which recorded fact put the member in its subset.
    """

    key: str
    dataset: str
    task: str
    subset: Subset
    reason: str
    #: What `tasks/dataset.toml` calls this member, when that is not what the
    #: directory is called. Exactly one member needs it: `handbook`'s descriptor
    #: says `finance-meridian-partners-158b9045` and the tree on disk says
    #: `finance_meridian_partners_158b9045`, which is why that member refuses.
    #: Carrying both spellings is what lets the sample assert the directory is
    #: present *and* that the descriptor's first entry is still this member.
    descriptor_task_id: str | None = None
    expected_code: str | None = None
    absent_reason: str | None = None

    @property
    def descriptor_name(self) -> str:
        """The member's id as the descriptor spells it."""
        return self.descriptor_task_id or self.task

    @property
    def source_root(self) -> Path:
        """The dataset tree the curator is pointed at."""
        return HARBOR_DATASETS / self.dataset

    @property
    def task_root(self) -> Path:
        """The member's own strict Harbor task tree."""
        return self.source_root / "tasks" / self.task


@dataclass(frozen=True, slots=True)
class FrozenSample:
    members: tuple[FrozenMember, ...]


def read_frozen_sample(path: Path | str) -> FrozenSample:
    """Parse `samples/frozen-sample.toml` into members.

    Deliberately thin. The file is an index of identities and verdicts, not a
    curation file: since `ebfbf58` the curator derives every manifest record
    from `tasks/dataset.toml` and emits `apps = []`, so there is nothing left
    for a human to declare and nothing here to hand it.
    """
    source = Path(path)
    document = tomllib.loads(source.read_text(encoding="utf-8"))
    return FrozenSample(
        members=tuple(
            FrozenMember(
                key=raw["key"],
                dataset=raw["dataset"],
                task=raw["task"],
                subset=raw["subset"],
                reason=raw["reason"],
                descriptor_task_id=raw.get("descriptor_task_id") or None,
                expected_code=raw.get("expected_code") or None,
                absent_reason=raw.get("absent_reason") or None,
            )
            for raw in document.get("members", ())
        )
    )


def curate_member(member: FrozenMember, out_root: Path) -> Path:
    """Curate exactly this member into `out_root`, and return the envelope.

    `limit=1` is what selects it: every one of the twenty is the first
    `[[tasks]]` entry of its dataset's descriptor, and `--limit` takes the
    first N in descriptor order -- so one member is reproducible from the
    committed sample with no per-task selector anywhere in production code.
    That is a property of the sample, so the test that would notice it
    changing asserts it below.
    """
    shutil.rmtree(out_root, ignore_errors=True)
    curate_dataset(member.source_root, out_root, limit=1)
    return out_root


# ---------------------------------------------------------------------------
# Two databases


def committed_session_scope(engine: AsyncEngine) -> SessionScope:
    """`db.session.session_scope`'s contract, bound to one engine.

    Commit on success, roll back on anything else. The rest of the suite runs
    inside one outer transaction that is always rolled back, which is the right
    isolation for asking what one publisher writes and the wrong one for asking
    whether two databases agree -- a savepoint cannot be compared with another
    database's committed rows.
    """
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    @asynccontextmanager
    async def scope() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise

    return scope


#: What makes each run's pair of E2 databases genuinely new.
#:
#: `create_second_database` creates and never drops, which is right for the
#: suites it was written for -- their rows are the evidence, and every identity
#: they write carries a UUID nothing else will claim. E2 cannot do that: its
#: identities are twenty real corpora, and `canonical_dataset_publications.
#: manifest_digest` is unique, so a second run into the same pair comes back
#: `duplicate` and proves replay -- which M2 already proves -- instead of
#: proving that two first publications agree. The tag moves the whole pair
#: instead.
#:
#: **These are never cleaned up**, two per run, and they are large. They are
#: safe to drop between waves, out of band:
#: `psql -Atc "SELECT datname FROM pg_database WHERE datname LIKE
#: 'ge\\_test\\_%\\_e2left\\_%' OR datname LIKE 'ge\\_test\\_%\\_e2right\\_%'"`.
RUN_TAG = uuid4().hex[:8]


@pytest.fixture(scope="session")
def first_database(migrated_database: str) -> str:
    return create_second_database(
        migrated_database,
        suffix=f"e2left_{RUN_TAG}",
        purpose="116-E2's first database",
    )


@pytest.fixture(scope="session")
def second_database(migrated_database: str) -> str:
    """The second database, created and migrated independently of the first.

    Two siblings of the run's own database rather than the run's own and one
    sibling: E2's claim is about two publications that share nothing but the
    manifest bytes, and one of them landing in the database every other test in
    the monorepo also uses would make the comparison a statement about that
    database's history as much as about the manifest.
    """
    return create_second_database(
        migrated_database,
        suffix=f"e2right_{RUN_TAG}",
        purpose="116-E2's second database",
    )


@asynccontextmanager
async def _prepared(url: str) -> AsyncIterator[SessionScope]:
    """An engine on `url` with the publishing admin committed into it."""
    engine = create_async_engine(url, poolclass=sa.pool.NullPool)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await session.execute(
                pg_insert(User.__table__)
                .values(
                    user_id=SAMPLE_ADMIN_ID,
                    role=Role.ADMIN,
                    display_name="Sample Admin",
                )
                .on_conflict_do_nothing(index_elements=["user_id"])
            )
            await session.commit()
        yield committed_session_scope(engine)
    finally:
        await engine.dispose()


@pytest.fixture
async def first_session_scope(first_database: str) -> AsyncIterator[SessionScope]:
    async with _prepared(first_database) as scope:
        yield scope


@pytest.fixture
async def second_session_scope(second_database: str) -> AsyncIterator[SessionScope]:
    async with _prepared(second_database) as scope:
        yield scope


async def publish(root: Path, digest: str, scope: SessionScope) -> ImportReport:
    """Import one curated envelope through the real production path.

    The importer, the local reader, and `PostgresDatasetPublisher` -- exactly
    what `ge-ingest dataset --expected-digest` constructs. A test-only
    publisher here would make E2 a claim about test code.
    """
    principal = admin_principal(SAMPLE_ADMIN_ID)
    importer = HarborDatasetImporter(
        principal=principal,
        reader=LocalManifestReader(),
        publisher=PostgresDatasetPublisher(
            principal=principal,
            storage=valid_storage(),
            session_scope=scope,
            allow_legacy_unclassified=True,
        ),
        limits=ImportLimits(),
    )
    return await importer.import_harbor_dataset(ManifestLocation(root=root), digest)


def _why(key: str, first: ImportReport, second: ImportReport) -> str:
    """One member's two reports, in the form an operator can act on."""
    return "\n".join(
        [key]
        + [
            f"  {side}: status={report.status} tasks={report.task_total} "
            f"apps={report.app_total} private={report.private_app_total} "
            + ", ".join(f"{d.code}@{d.record_identity}" for d in report.diagnostics)
            for side, report in (("first", first), ("second", second))
        ]
    )


#: What "the projection" means, stated rather than reflected: one SELECT per
#: table, naming the columns whose values are a function of the manifest bytes
#: and ordering by the key the manifest itself fixes.
#:
#: Surrogate keys and clocks are deliberately absent. `dataset_id`, `task_id`
#: and `component_id` are UUIDs each database mints for itself, and `created_at`
#: is a wall clock; including any of them would make the comparison fail on two
#: correct publications and would say nothing about the manifest. The join back
#: to `manifest_digest` is what keeps every child row attributable without them.
_PROJECTION: tuple[tuple[str, str], ...] = (
    (
        "publications",
        """
        SELECT name, version, source_revision_kind, source_revision_value,
               manifest_digest, manifest_format, converter_name,
               converter_version, converter_source_commit,
               converter_mapping_digest, harbor_version, harbor_source_commit,
               source_upstream, source_digest, license_expression,
               license_source, notices, created_by
          FROM canonical_dataset_publications
         ORDER BY manifest_digest
        """,
    ),
    (
        "datasets",
        """
        SELECT d.name, d.org, d.version, d.description, d.content_hash,
               d.task_count
          FROM datasets d
          JOIN canonical_dataset_publications p ON p.dataset_id = d.dataset_id
         ORDER BY p.manifest_digest
        """,
    ),
    (
        "tasks",
        """
        SELECT p.manifest_digest, t.ordinal, t.source_task_id, t.harbor_name,
               t.bundle_path, t.task_digest, t.bundle_manifest_digest,
               t.step_count, t.verifier_environment_mode, t.environment_type,
               t.criterion_count, t.dimensions, t.app_identities
          FROM canonical_dataset_tasks t
          JOIN canonical_dataset_publications p ON p.dataset_id = t.dataset_id
         ORDER BY p.manifest_digest, t.ordinal
        """,
    ),
    (
        "components",
        """
        SELECT p.manifest_digest, c.app_identity, c.app_slug, c.app_version,
               c.component_digest, c.layer_manifest_digest
          FROM canonical_dataset_components c
          JOIN canonical_dataset_publications p ON p.dataset_id = c.dataset_id
         ORDER BY p.manifest_digest, c.app_identity
        """,
    ),
    (
        "private_apps",
        """
        SELECT p.manifest_digest, a.app_identity, a.app_slug, a.app_version,
               a.component_path, a.component_digest, a.layer_manifest_digest,
               a.name, a.description, a.source_repo_url, a.source_commit,
               a.license_expression, a.transport, a.command
          FROM dataset_private_apps a
          JOIN canonical_dataset_publications p ON p.dataset_id = a.dataset_id
         ORDER BY p.manifest_digest, a.app_identity
        """,
    ),
    (
        "private_app_tools",
        """
        SELECT p.manifest_digest, x.app_identity, x.name, x.description,
               x.is_destructive
          FROM dataset_private_app_tools x
          JOIN canonical_dataset_publications p ON p.dataset_id = x.dataset_id
         ORDER BY p.manifest_digest, x.app_identity, x.name
        """,
    ),
    (
        "private_app_credentials",
        """
        SELECT p.manifest_digest, x.app_identity, x.env_var, x.description,
               x.required
          FROM dataset_private_app_credentials x
          JOIN canonical_dataset_publications p ON p.dataset_id = x.dataset_id
         ORDER BY p.manifest_digest, x.app_identity, x.env_var
        """,
    ),
)


async def read_envelope_projection(scope: SessionScope) -> dict[str, list[list[Any]]]:
    """Everything the publication wrote, as plain JSON-able values."""
    projection: dict[str, list[list[Any]]] = {}
    async with scope() as session:
        for name, statement in _PROJECTION:
            rows = (await session.execute(sa.text(statement))).all()
            projection[name] = [[_plain(value) for value in row] for row in rows]
    return projection


def _plain(value: Any) -> Any:
    """Postgres arrays come back as lists; everything else is already JSON-able."""
    return list(value) if isinstance(value, tuple) else value


# ---------------------------------------------------------------------------
# Envelopes


@pytest.fixture(scope="session")
def sample_envelopes() -> dict[str, Path]:
    """One curated envelope per publishable member, keyed by member key.

    Curated on demand and kept: the twenty members are 914 MB of source over
    SMB and re-walking them for every run would make this suite something
    nobody runs. An envelope whose manifest is already on disk is reused, which
    is safe because curation is deterministic -- the same source tree at the
    same `--limit` produces the same manifest digest, which is exactly what
    Task 4 pinned.
    """
    if SAMPLE_ENVELOPES is None:
        pytest.skip(
            "set P116_SAMPLE_ENVELOPE to a writable directory for the cached "
            "per-member envelopes this suite curates"
        )
    envelope_root = SAMPLE_ENVELOPES
    sample = read_frozen_sample(FROZEN_SAMPLE)
    envelopes: dict[str, Path] = {}
    for member in sample.members:
        if member.subset != "publishable":
            continue
        root = envelope_root / member.dataset
        if not (root / MANIFEST_NAME).is_file():
            curate_member(member, root)
        envelopes[member.key] = root
    return envelopes


# ---------------------------------------------------------------------------
# The five claims


def test_every_frozen_member_is_present_on_the_mount_or_recorded_absent() -> None:
    sample = read_frozen_sample(FROZEN_SAMPLE)

    assert len(sample.members) == 20
    for member in sample.members:
        root = HARBOR_DATASETS / member.dataset / "tasks" / member.task
        assert root.is_dir() or member.absent_reason is not None


def test_every_frozen_member_is_the_first_entry_of_its_descriptor() -> None:
    """What makes one member reproducible without a per-task selector.

    `--limit 1` is ordinal, not a name, so the sample is only reproducible
    while every member is its dataset's first `[[tasks]]` entry. It is today,
    for all twenty. If a corpus refresh reorders one, this fails here -- rather
    than the sample quietly curating a different task under the same key.
    """
    sample = read_frozen_sample(FROZEN_SAMPLE)

    for member in sample.members:
        descriptor = tomllib.loads(
            (member.source_root / "tasks" / "dataset.toml").read_text(encoding="utf-8")
        )
        first = descriptor["tasks"][0]["name"]
        assert first.rsplit("/", 1)[-1] == member.descriptor_name


def test_every_expected_refusal_member_returns_its_frozen_code(
    tmp_path: Path,
) -> None:
    """No member is silently replaced, and no refusal is silently accepted.

    One member refuses today, and it is the only one that ever should on this
    corpus: `handbook`'s descriptor and its directory disagree about hyphens.
    The count is asserted alongside the codes so that a twentieth member
    quietly starting to refuse fails here, rather than being absorbed into a
    loop that only checks the ones already listed.
    """
    sample = read_frozen_sample(FROZEN_SAMPLE)
    refusals = [m for m in sample.members if m.subset == "expected_refusal"]

    assert len(refusals) == 1
    assert [m.key for m in refusals] == ["handbook/finance_meridian_partners_158b9045"]

    observed: dict[str, str] = {}
    for member in refusals:
        if member.expected_code is None:
            continue
        with pytest.raises(CurationRefused) as caught:
            curate_member(member, tmp_path / member.dataset)
        observed[member.key] = caught.value.code

    for member in refusals:
        if member.expected_code is not None:
            assert observed[member.key] == member.expected_code


def test_no_publishable_member_refuses(
    sample_envelopes: dict[str, Path],
) -> None:
    """The other half of the same claim, and the one that costs something.

    Asserting only that the refusals refuse would pass a sample in which every
    member refused. This requires each of the nineteen to have converted to
    exactly one task at ordinal 0 with no conversion failure -- the check the
    Task 4 review asked for, because a curation run in which every member fails
    still exits 0, and `task_total` is the only thing that says otherwise.

    Read off `sample_envelopes` rather than re-curated. The fixture curates
    from the mount whenever an envelope is missing, so a cold cache makes this
    a statement about the corpus today; re-walking 914 MB of SMB a second time
    to assert the same three fields would only double the exposure to a
    transient mount error, which surfaces as `path_forbidden` and reads like a
    real refusal.
    """
    sample = read_frozen_sample(FROZEN_SAMPLE)
    publishable = [m for m in sample.members if m.subset == "publishable"]

    assert len(publishable) == 19
    assert set(sample_envelopes) == {m.key for m in publishable}

    for member in publishable:
        envelope = sample_envelopes[member.key]
        manifest = json.loads((envelope / MANIFEST_NAME).read_text(encoding="utf-8"))
        assert len(manifest["tasks"]) == 1, member.key
        assert manifest["conversion_failures"] == [], member.key
        assert manifest["tasks"][0]["ordinal"] == 0, member.key


async def test_the_frozen_sample_publishes_identically_into_two_databases(
    sample_envelopes: dict[str, Path],
    first_session_scope: SessionScope,
    second_session_scope: SessionScope,
) -> None:
    """116-E2, literally.

    Two independently created databases. Not one database imported twice --
    that would prove replay, which M2 already proves. The claim here is that
    the projection is a function of the manifest bytes and nothing else.

    Every publishable member is published into both, rather than one envelope
    into both: the sample spans twenty corpora precisely because breadth is
    what it is for, and comparing the whole projection after all of them makes
    the claim about the set rather than about one manifest.
    """
    assert sample_envelopes

    for key, envelope in sorted(sample_envelopes.items()):
        digest = digest_bytes((envelope / MANIFEST_NAME).read_bytes())

        first = await publish(envelope, digest, first_session_scope)
        second = await publish(envelope, digest, second_session_scope)

        # The diagnostics travel with the failure on purpose: `unsupported`
        # on its own names no field, and the whole point of the sample is to
        # say which member stopped working and why.
        assert first.status == second.status == "accepted", _why(key, first, second)
        assert first.task_total == second.task_total == 1, _why(key, first, second)
        assert first.app_total == second.app_total, _why(key, first, second)
        assert first.private_app_total == second.private_app_total, _why(
            key, first, second
        )

    left = await read_envelope_projection(first_session_scope)
    right = await read_envelope_projection(second_session_scope)

    assert left == right
    assert (
        json.dumps(left, sort_keys=True).encode()
        == json.dumps(right, sort_keys=True).encode()
    )
