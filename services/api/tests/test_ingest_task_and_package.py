"""One task ingest and the package parts the other ingest tests leave closed."""

import ast
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import ingest
from ge_api.services.bundles import BundleError, TaskIdentityInAuthoring, TaskOrgRefused
from ge_api.services.ingest import (
    DatasetIngestReport,
    ManifestEntry,
    StoredPart,
    _ingest_build_context,
    _ingest_one_task,
    _ingest_package_sources,
    _store_build_context,
)
from ge_core.models.task import ReviewState, TaskProvenance
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

DIGEST = "sha256:" + "ab" * 32
OTHER = "sha256:" + "cd" * 32
STORED = "sha256:" + "11" * 32
LAYERED = "sha256:" + "22" * 32
TASK_ID = UUID(int=1)
COMPONENT = UUID(int=2)
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)


def _literal(statement: Any) -> str:
    """The statement with bound values inlined, so the digest predicate is visible."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


class _Stored:
    """The object storage answer: a digest and a size, nothing else."""

    def __init__(self, digest: str, size: int) -> None:
        """Keep the digest and size a put returns."""
        self.digest = digest
        self.size_bytes = size


class _Storage:
    """Records each upload and the names in that directory."""

    def __init__(self) -> None:
        """Start with no recorded uploads."""
        self.calls: list[tuple[str, Path, tuple[str, ...]]] = []

    async def put_dir(self, source: Path) -> _Stored:
        """A flat upload, named by the directory it was given."""
        self.calls.append(("flat", Path(source), _names(source)))
        return _Stored(STORED, 40)

    async def put_dir_layered(self, source: Path) -> _Stored:
        """A layered upload, named by the directory it was given."""
        self.calls.append(("layered", Path(source), _names(source)))
        return _Stored(LAYERED, 7)


class _Session:
    """A scalar lookup. It returns a task id only when the SQL names `match`."""

    def __init__(self, found: UUID | None = None, match: str = DIGEST) -> None:
        """Answer *found* only when the SQL contains *match*."""
        self.found = found
        self.match = match
        self.statements: list[Any] = []
        self.flushes = 0

    async def scalar(self, statement: Any) -> UUID | None:
        """Remember the lookup. Answer only when the bound digest is the one planted."""
        self.statements.append(statement)
        if self.found is not None and self.match in _literal(statement):
            return self.found
        return None

    async def flush(self) -> None:
        """Count a flush. The double writes nothing."""
        self.flushes += 1


class _Task:
    """The row ingest_bundle would have created."""

    def __init__(self) -> None:
        """A new task row with no provenance yet."""
        self.task_id = TASK_ID
        self.provenance: TaskProvenance | None = None
        self.state: ReviewState | None = None


class _Result:
    """ingest_bundle's answer, including whether this import created the row."""

    def __init__(self, *, created: bool) -> None:
        """A bundle result, created or found, at a fixed size."""
        self.task = _Task()
        self.created = created
        self.size_bytes = 12


def _names(source: Path) -> tuple[str, ...]:
    """File names in a directory at the moment storage was asked to store it."""
    return tuple(sorted(path.name for path in Path(source).iterdir() if path.is_file()))


def _entry(digest: str | None, name: str = "org/task") -> ManifestEntry:
    """One manifest row."""
    return ManifestEntry(qualified_name=name, digest=digest)


def _root(tmp: Path) -> Path:
    """A dataset directory whose parent is not itself a package."""
    root = tmp / "dataset"
    root.mkdir()
    return root


def _session(session: _Session) -> AsyncSession:
    """The double, at the session type the service parameter names."""
    return cast(AsyncSession, session)


def _storage(storage: _Storage) -> ObjectStorage:
    """The double, at the storage type the service parameter names."""
    return cast(ObjectStorage, storage)


def _install(monkeypatch: Any, *, created: bool = True) -> dict[str, Any]:
    """Replace the neighbors these tests do not own, and record their arguments."""
    seen: dict[str, Any] = {
        "bundle": [],
        "link": [],
        "component": [],
        "hash": [],
        "rows": [],
    }

    async def bundle(*args: Any, **kwargs: Any) -> _Result:
        """Record the bundle call and return a result of the planted created flag."""
        result = _Result(created=created)
        seen["bundle"].append((args, kwargs))
        seen["rows"].append(result)
        return result

    async def link(*args: Any, **kwargs: Any) -> None:
        """Record the image-link arguments."""
        seen["link"].append(args)

    async def component(*_args: Any, **kwargs: Any) -> Any:
        """Stamp the part with the planted component id and record the call."""
        kwargs["part"].component_id = COMPONENT
        seen["component"].append(kwargs)
        return kwargs["part"]

    def hashed(task_dir: Path) -> str:
        """Record the hashed directory and return the planted digest."""
        seen["hash"].append(task_dir)
        return DIGEST

    monkeypatch.setattr(ingest, "ingest_bundle", bundle)
    monkeypatch.setattr(ingest, "_link_images", link)
    monkeypatch.setattr(ingest, "_upsert_part_component", component)
    monkeypatch.setattr(ingest, "harbor_content_digest", hashed)
    return seen


async def _task(
    tmp: Path,
    monkeypatch: Any,
    *,
    digest: str | None = DIGEST,
    found: UUID | None = None,
    match: str = DIGEST,
    dry_run: bool = False,
    allow_digest_drift: bool = False,
    verify_digest: bool = True,
    layered: bool = True,
    images: Any = None,
    present: bool = True,
    created: bool = True,
    hash_with: Any = None,
    bundle_with: Any = None,
) -> tuple[Any, _Session, dict[str, Any]]:
    """Run one task ingest. The task directory exists only when `present`."""
    root = _root(tmp)
    if present:
        (root / "task").mkdir()
    seen = _install(monkeypatch, created=created)
    if hash_with is not None:
        monkeypatch.setattr(ingest, "harbor_content_digest", hash_with)
    if bundle_with is not None:
        monkeypatch.setattr(ingest, "ingest_bundle", bundle_with)
    session = _Session(found, match)
    outcome = await _ingest_one_task(
        _session(session),
        _storage(_Storage()),
        OWNER,
        root,
        _entry(digest),
        dry_run=dry_run,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        images=images,
        allow_digest_drift=allow_digest_drift,
        verify_digest=verify_digest,
        layered=layered,
    )
    return outcome, session, seen


async def test_a_missing_task_directory_is_not_stored(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A manifest row with no directory is missing, and nothing is hashed or stored."""
    outcome, session, seen = await _task(tmp_path, monkeypatch, present=False)
    assert outcome.status == "missing"
    assert outcome.detail == f"no directory {tmp_path / 'dataset' / 'task'}"
    assert seen["hash"] == []
    assert seen["bundle"] == []
    assert session.statements == []


async def test_a_hash_failure_is_failed_and_not_stored(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """An unreadable tree fails the task and does not look up or store it."""

    def broken(_task_dir: Path) -> str:
        """Fail the hash the way an unreadable tree does."""
        raise OSError("disk")

    outcome, session, seen = await _task(tmp_path, monkeypatch, hash_with=broken)
    assert outcome.status == "failed"
    assert outcome.detail == "could not hash bundle: disk"
    assert session.statements == []
    assert seen["bundle"] == []


async def test_a_trusted_digest_is_not_recomputed(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """verify_digest false copies the manifest digest and does not hash the tree."""
    outcome, session, seen = await _task(
        tmp_path, monkeypatch, verify_digest=False, found=TASK_ID
    )
    assert outcome.digest_trusted is True
    assert outcome.computed_digest == DIGEST
    assert seen["hash"] == []
    assert outcome.status == "already_indexed"
    assert DIGEST in _literal(session.statements[0])


async def test_a_missing_manifest_digest_is_always_recomputed(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """An absent manifest digest is hashed even when verification was turned off."""
    outcome, _session, seen = await _task(
        tmp_path, monkeypatch, digest=None, verify_digest=False
    )
    assert seen["hash"] == [tmp_path / "dataset" / "task"]
    assert outcome.digest_trusted is False
    assert outcome.computed_digest == DIGEST
    assert outcome.status == "ingested"


async def test_a_mismatch_is_not_stored(tmp_path: Path, monkeypatch: Any) -> None:
    """A disagreed digest is refused before the lookup and the store."""

    def other(_task_dir: Path) -> str:
        """Return a digest that is not the manifest's."""
        return OTHER

    outcome, session, seen = await _task(
        tmp_path, monkeypatch, found=TASK_ID, hash_with=other
    )
    assert outcome.status == "digest_mismatch"
    assert outcome.detail == f"manifest says {DIGEST}, we computed {OTHER}"
    assert session.statements == []
    assert seen["bundle"] == []


async def test_an_allowed_mismatch_is_a_new_version(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """With drift allowed, the lookup and the store use the computed digest."""

    def other(_task_dir: Path) -> str:
        """Return a digest that is not the manifest's."""
        return OTHER

    outcome, session, seen = await _task(
        tmp_path, monkeypatch, allow_digest_drift=True, hash_with=other
    )
    assert outcome.status == "ingested_drifted"
    assert outcome.computed_digest == OTHER
    assert outcome.size_bytes == 12
    assert OTHER in _literal(session.statements[0])
    assert seen["bundle"][0][0][3] == tmp_path / "dataset" / "task"
    assert session.flushes == 1


async def test_an_indexed_task_repairs_only_when_images_are_enabled(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """An existing digest links images and is not stored again."""
    images = type("Images", (), {"enabled": True})()
    outcome, session, seen = await _task(
        tmp_path, monkeypatch, found=TASK_ID, images=images
    )
    assert outcome.status == "already_indexed"
    assert outcome.repaired_task_id == TASK_ID
    assert seen["bundle"] == []
    assert seen["link"][0][1] == TASK_ID
    assert seen["link"][0][2] == tmp_path / "dataset" / "task"
    assert session.flushes == 0


async def test_an_indexed_task_without_images_is_not_repaired(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A lookup hit with images disabled records no repaired task."""
    images = type("Images", (), {"enabled": False})()
    outcome, _session, seen = await _task(
        tmp_path, monkeypatch, found=TASK_ID, images=images
    )
    assert outcome.status == "already_indexed"
    assert outcome.repaired_task_id is None
    assert seen["link"][0][3] is images


async def test_a_dry_run_records_images_and_does_not_store(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A dry run verifies the tree and does not call the bundle store."""
    recorded: list[Path] = []

    def declare(task_dir: Path, _outcome: Any) -> None:
        """Record the directory whose declared images were read."""
        recorded.append(task_dir)

    monkeypatch.setattr(ingest, "_record_declared_images", declare)
    outcome, session, seen = await _task(tmp_path, monkeypatch, dry_run=True)
    assert outcome.status == "verified"
    assert recorded == [tmp_path / "dataset" / "task"]
    assert seen["bundle"] == []
    assert session.flushes == 0


async def test_an_org_refusal_is_an_identity_conflict(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """TaskOrgRefused keeps its own message and does not flush a row."""

    async def refused(*_args: Any, **_kwargs: Any) -> _Result:
        """Refuse the bundle with the org guard's message."""
        raise TaskOrgRefused("org refused")

    outcome, session, _seen = await _task(tmp_path, monkeypatch, bundle_with=refused)
    assert outcome.status == "identity_conflict"
    assert outcome.detail == "org refused"
    assert session.flushes == 0


async def test_an_authoring_hold_names_the_fixed_reason(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """An authoring hold uses the immutable-ingest sentence, not the exception text."""

    async def held(*_args: Any, **_kwargs: Any) -> _Result:
        """Refuse the bundle because the identity is in authoring."""
        raise TaskIdentityInAuthoring("busy")

    outcome, _session, _seen = await _task(tmp_path, monkeypatch, bundle_with=held)
    assert outcome.status == "identity_conflict"
    assert outcome.detail == "task identity is unavailable for immutable ingest"


async def test_a_bundle_error_is_unparseable(tmp_path: Path, monkeypatch: Any) -> None:
    """BundleError becomes unparseable and keeps the parser's message."""

    async def bad(*_args: Any, **_kwargs: Any) -> _Result:
        """Refuse the bundle with the parser's message."""
        raise BundleError("bad instruction")

    outcome, _session, seen = await _task(tmp_path, monkeypatch, bundle_with=bad)
    assert outcome.status == "unparseable"
    assert outcome.detail == "bad instruction"
    assert seen["link"] == []


async def test_a_created_import_writes_provenance_and_the_imported_state(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A new row takes this import's provenance and the benchmark review state."""
    outcome, session, seen = await _task(tmp_path, monkeypatch, layered=False)
    row = seen["rows"][0].task
    assert outcome.status == "ingested"
    assert outcome.size_bytes == 12
    assert row.provenance is TaskProvenance.BENCHMARK_REFERENCE
    assert row.state is ReviewState.ACCEPTED
    assert seen["bundle"][0][0][3] == tmp_path / "dataset" / "task"
    assert seen["bundle"][0][1]["layered"] is False
    assert seen["link"][0][1] == TASK_ID
    assert session.flushes == 1


async def test_an_existing_bundle_row_keeps_its_review_state(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A bundle row this import did not create keeps its review state."""
    _outcome, _session, seen = await _task(tmp_path, monkeypatch, created=False)
    row = seen["rows"][0].task
    assert row.provenance is TaskProvenance.BENCHMARK_REFERENCE
    assert row.state is None


async def test_no_package_stores_nothing(tmp_path: Path) -> None:
    """Without environment/, the build-context upload returns None."""
    root = _root(tmp_path)
    stored = await _store_build_context(_storage(_Storage()), root)
    assert stored is None


async def test_the_environment_directory_is_stored_flat(tmp_path: Path) -> None:
    """environment/ is uploaded with put_dir, and the part names that digest."""
    root = _root(tmp_path)
    environment = root / "environment"
    environment.mkdir()
    (environment / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    storage = _Storage()
    stored = await _store_build_context(_storage(storage), root)
    assert stored is not None
    assert stored.name == "environment"
    assert stored.digest == STORED
    assert stored.bytes_stored == 40
    assert stored.file_count == 1
    assert stored.layered is False
    assert storage.calls == [("flat", environment, ("Dockerfile",))]


async def test_a_missing_build_context_records_nothing(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """No uploaded part means no component and no report fields."""
    seen = _install(monkeypatch)
    report = DatasetIngestReport(dataset_name="org/data")
    component = await _ingest_build_context(
        _session(_Session()), OWNER, _root(tmp_path), {"name": "org/data"}, None, report
    )
    assert component is None
    assert report.parts == []
    assert report.build_context_digest is None
    assert report.build_context_component_id is None
    assert seen["component"] == []


async def test_a_stored_build_context_is_recorded_on_the_report(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The component id, digest and size land on the report from the stored part."""
    seen = _install(monkeypatch)
    part = StoredPart("environment", STORED, 40, 1, False)
    report = DatasetIngestReport(dataset_name="org/data")
    component = await _ingest_build_context(
        _session(_Session()),
        OWNER,
        _root(tmp_path),
        {"name": "org/data", "version": "3"},
        part,
        report,
    )
    assert component is part
    assert part.component_id == COMPONENT
    assert report.parts == [part]
    assert report.build_context_digest == STORED
    assert report.build_context_bytes == 40
    assert report.build_context_component_id == COMPONENT
    recorded = seen["component"][0]
    assert recorded["qualified"] == "org/data"
    assert recorded["version"] == "3"
    assert recorded["part"] is part
    assert "org/data" in recorded["description"]


async def test_a_build_context_without_a_name_uses_the_directory(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A dataset block with no name qualifies the component by the directory."""
    seen = _install(monkeypatch)
    root = _root(tmp_path)
    part = StoredPart("environment", STORED, 40, 1, False)
    report = DatasetIngestReport(dataset_name="dataset")
    await _ingest_build_context(_session(_Session()), OWNER, root, {}, part, report)
    assert seen["component"][0]["qualified"] == "dataset"
    assert seen["component"][0]["version"] == "0"


async def test_package_sources_without_a_package_store_nothing(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """No environment/ directory means the world and the scripts are left alone."""
    seen = _install(monkeypatch)
    storage = _Storage()
    report = DatasetIngestReport(dataset_name="org/data")
    await _ingest_package_sources(
        _session(_Session()),
        _storage(storage),
        OWNER,
        _root(tmp_path),
        {"name": "org/data"},
        report,
    )
    assert storage.calls == []
    assert report.parts == []
    assert seen["component"] == []


async def test_the_world_is_stored_layered(tmp_path: Path, monkeypatch: Any) -> None:
    """world/ uses the layered upload. No root scripts means no second part."""
    _install(monkeypatch)
    root = _root(tmp_path)
    (root / "environment").mkdir()
    world = root / "world"
    world.mkdir()
    (world / "tree.txt").write_text("x", encoding="utf-8")
    storage = _Storage()
    report = DatasetIngestReport(dataset_name="org/data")
    await _ingest_package_sources(
        _session(_Session()),
        _storage(storage),
        OWNER,
        root,
        {"name": "org/data", "version": "2"},
        report,
    )
    assert storage.calls == [("layered", world, ("tree.txt",))]
    assert [part.name for part in report.parts] == ["world"]
    assert report.parts[0].digest == LAYERED
    assert report.parts[0].layered is True
    assert report.parts[0].file_count == 1


async def test_root_scripts_are_staged_and_stored_flat(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Regular root files are copied into a scripts tree. A directory is not."""
    seen = _install(monkeypatch)
    root = _root(tmp_path)
    (root / "environment").mkdir()
    (root / "build.sh").write_text("echo hi\n", encoding="utf-8")
    (root / "notes").mkdir()
    storage = _Storage()
    report = DatasetIngestReport(dataset_name="org/data")
    await _ingest_package_sources(
        _session(_Session()),
        _storage(storage),
        OWNER,
        root,
        {"name": "org/data"},
        report,
    )
    assert len(storage.calls) == 1
    kind, source, names = storage.calls[0]
    assert kind == "flat"
    assert names == ("build.sh",)
    assert source.name == "scripts"
    assert [part.name for part in report.parts] == ["scripts"]
    assert report.parts[0].digest == STORED
    assert report.parts[0].layered is False
    assert "build.sh" in seen["component"][0]["description"]
    assert "notes" not in seen["component"][0]["description"]


def test_each_definition_in_this_file_has_a_docstring() -> None:
    """Every function, method and class in this file has a docstring."""
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    missing = [
        f"{node.lineno}:{node.name}"
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and not (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        )
    ]
    assert missing == []
