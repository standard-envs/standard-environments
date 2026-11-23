"""Importing generated task metadata documents into `task_metadata_documents`."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api import cli
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    DatasetPipelineDefinition,
    Task,
    TaskMetadataDocument,
)
from ge_api.db.tables.task_metadata import SEARCH_TEXT
from ge_api.services import task_metadata_import
from ge_api.services.task_metadata_import import import_task_metadata
from ge_api.testing import write_bundle
from ge_core.models.task import TaskProvenance

GENERATOR = {"plugin": "0.1.6", "model": "claude-haiku-5-5", "prompt_sha256": "ab12"}
MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261106_task_metadata_documents.py"
)


def test_the_migration_follows_its_parent_and_cascades_from_tasks() -> None:
    """The documents migration follows its parent and ties rows to task versions."""
    spec = importlib.util.spec_from_file_location("task_metadata_documents", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = MIGRATION.read_text(encoding="utf-8")

    # Its parent is the durable claim: which revision is the head moves with every
    # migration, and test_exactly_one_alembic_head owns that (test_migrations.py).
    assert module.down_revision == "9f3d7a2c4e61"
    assert '"task_metadata_documents"' in source and 'ondelete="CASCADE"' in source


def test_the_search_text_migration_holds_the_models_expression() -> None:
    """The migration keeps its own copy, which must be what the model says is stored."""
    path = (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions/20261108_task_metadata_search_text.py"
    )
    spec = importlib.util.spec_from_file_location("task_metadata_search_text", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.SEARCH_TEXT == SEARCH_TEXT


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _published_tasks(
    session,
    bundle_storage,
    tmp_path: Path,
    *,
    root: str,
    source_task_ids: tuple[str, ...],
    catalog_name: str | None = None,
    reuse: list[tuple[Task, str]] | None = None,
    retired_root: str | None = None,
) -> list[tuple[Task, str]]:
    """Benchmark tasks in one current publication, as the publisher writes them, each
    with its instruction hash; *reuse* republishes, *retired_root* adds a dead root."""
    marker = uuid4().hex
    dataset = Dataset(
        name=catalog_name or f"example/{root}",
        org="example",
        version=f"1-{marker}",
        content_hash=_digest(f"dataset-{marker}"),
        task_count=len(source_task_ids),
        harbor_payload={},
    )
    made: list[tuple[Task, str]] = list(reuse or [])
    for source_task_id in source_task_ids if reuse is None else ():
        bundle = write_bundle(
            tmp_path / f"{marker}-{source_task_id}",
            name=f"example/{source_task_id}-{marker}",
        )
        # The plugin hashes task-index text, which keeps CRLF, so hash the raw bytes.
        instruction = (bundle / "instruction.md").read_bytes().decode("utf-8")
        stored = await bundle_storage.put_dir_layered(bundle)
        task = Task(
            org="example",
            name=f"{source_task_id}-{marker}",
            version=1,
            digest=_digest(f"task-{source_task_id}-{marker}"),
            archive_digest=stored.digest,
            contributor_id="dev-admin",
            title="Metadata task",
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
        made.append((task, hashlib.sha256(instruction.encode("utf-8")).hexdigest()))
    session.add_all([dataset, *(task for task, _ in made if reuse is None)])
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="opaque",
            source_revision_value=f"source-{marker}",
            manifest_digest=_digest(f"manifest-{marker}"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="test",
            converter_version="1",
            converter_mapping_digest=_digest(f"mapping-{marker}"),
            harbor_version="test",
            source_upstream=f"urn:test:{marker}",
            license_expression="UNKNOWN",
            notices=[],
            created_by="dev-admin",
        )
    )
    await session.flush()
    for ordinal, (source_task_id, (task, _)) in enumerate(
        zip(source_task_ids, made, strict=True)
    ):
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset.dataset_id,
                ordinal=ordinal,
                source_task_id=source_task_id,
                harbor_name=f"example/{source_task_id}",
                bundle_path=f"tasks/{source_task_id}",
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=_digest(f"bundle-{source_task_id}-{marker}"),
                step_count=1,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=0,
                dimensions=[],
                app_identities=[],
            )
        )
    roots = [(root, True), *([(retired_root, False)] if retired_root else [])]
    for folder, active in roots:
        session.add(
            DatasetPipelineDefinition(
                definition_id=uuid4(),
                catalog_dataset_id=dataset.name,
                dataset_root=folder,
                tasks_path=f"{folder}/tasks",
                manifest_path=f"{folder}/tasks/dataset.toml",
                task_index_path=f"{folder}/task-index.json",
                source_id="example/source",
                source_revision="release-1",
                family="example",
                readiness="runnable",
                task_count=len(source_task_ids),
                adapter_name="test",
                adapter_version="1",
                mapping_digest=_digest(f"mapping-{folder}-{marker}"),
                catalog_digest=_digest(f"catalog-{folder}-{marker}"),
                blocked_reasons=[],
                active=active,
            )
        )
    await session.flush()
    return made


async def _published_task(
    session, bundle_storage, tmp_path: Path, *, root: str, source_task_id: str
) -> tuple[Task, str]:
    """A benchmark task alone in a current publication, with its instruction's hash."""
    (made,) = await _published_tasks(
        session, bundle_storage, tmp_path, root=root, source_task_ids=(source_task_id,)
    )
    return made


def _record(root: str, task: str, sha: str, **extra) -> dict:
    """One plugin record for *root*/*task* whose instruction hashes to *sha*."""
    return {
        "schema": 1,
        "extractor": "0.1.0",
        "dataset": root,
        "task": task,
        "instruction_sha256": sha,
        "mcp": {},
        "judgment": {"summary": "Fix the bug.", "keywords": ["python"]},
        "generator": GENERATOR,
        **extra,
    }


def _write(path: Path, *records: dict | str) -> Path:
    """The JSONL file holding *records*, one per line."""
    path.write_text(
        "".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in records)
    )
    return path


async def _run(session, storage, path: Path, **kwargs):
    """One import of *path*, after committing the fixtures as a publisher would."""
    await session.commit()
    return await import_task_metadata(session, storage, path, **kwargs)


async def test_no_transaction_is_held_while_bundles_are_read(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Bundle reads run with no open transaction, and a dry run leaves none behind."""
    ((_, sha),) = await _published_tasks(
        session, bundle_storage, tmp_path, root="bench-t", source_task_ids=("t1",)
    )
    open_during_reads: list[bool] = []
    real = task_metadata_import._instruction_sha256

    async def watched(storage, archive_digest):
        """The real bundle read, noting whether a transaction is open around it."""
        open_during_reads.append(session.in_transaction())
        return await real(storage, archive_digest)

    monkeypatch.setattr(task_metadata_import, "_instruction_sha256", watched)
    path = _write(tmp_path / "m.jsonl", _record("bench-t", "t1", sha))

    report = await _run(session, bundle_storage, path, apply=False)

    assert report.as_json()["written"] == 1
    assert open_during_reads == [False]
    assert not session.in_transaction()


def _plain_scope(session):
    """Like production's `session_scope`: a plain session the import may end."""

    @asynccontextmanager
    async def scope(*_args, **_kwargs):
        """Yield the test session with no savepoint around it."""
        yield session

    return scope


async def _document(session, task: Task) -> TaskMetadataDocument | None:
    """The stored document for *task*, read fresh from the database."""
    task_id = sa.inspect(task).identity[0]  # the import expired the loaded objects
    session.expire_all()
    return await session.get(TaskMetadataDocument, task_id)


async def test_a_record_resolves_through_folder_publication_and_path(
    session, users, bundle_storage, tmp_path
) -> None:
    """The dataset folder reaches its current publication and the task's version."""
    task, sha = await _published_task(
        session, bundle_storage, tmp_path, root="bench-a", source_task_id="t1"
    )
    path = _write(tmp_path / "m.jsonl", _record("bench-a", "t1", sha))
    digest = task.digest

    report = await _run(session, bundle_storage, path, apply=True)

    assert report.as_json()["written"] == 1
    stored = await _document(session, task)
    assert stored is not None
    assert (stored.digest, stored.instruction_sha256) == (digest, sha)
    assert stored.generator == GENERATOR
    assert stored.document["judgment"]["summary"] == "Fix the bug."
    assert "generator" not in stored.document
    summary = await session.scalar(
        sa.select(Task.summary).where(Task.task_id == stored.task_id)
    )
    assert summary is None


async def test_tasks_sharing_a_benchmark_resolve_in_one_batch(
    session, users, bundle_storage, tmp_path
) -> None:
    """Several tasks of one benchmark, beside another's, all resolve in one batch."""
    first = await _published_tasks(
        session,
        bundle_storage,
        tmp_path,
        root="bench-a",
        source_task_ids=("t1", "t2", "t3"),
    )
    (other,) = await _published_tasks(
        session, bundle_storage, tmp_path, root="bench-b", source_task_ids=("t9",)
    )
    records = [_record("bench-a", f"t{i}", sha) for i, (_, sha) in enumerate(first, 1)]
    path = _write(tmp_path / "m.jsonl", *records, _record("bench-b", "t9", other[1]))

    report = await _run(session, bundle_storage, path, apply=True)

    assert report.as_json()["written"] == 4, report.as_json()


async def test_a_folder_task_behind_two_catalog_datasets_reaches_both(
    session, users, bundle_storage, tmp_path
) -> None:
    """One folder can feed several catalog datasets; each task row gets the document."""
    ((main, sha),) = await _published_tasks(
        session, bundle_storage, tmp_path, root="bench-a", source_task_ids=("t1",)
    )
    ((pro, _),) = await _published_tasks(
        session,
        bundle_storage,
        tmp_path,
        root="bench-a",
        source_task_ids=("t1",),
        catalog_name="example/bench-a-pro",
    )
    path = _write(tmp_path / "m.jsonl", _record("bench-a", "t1", sha))
    task_ids = [main.task_id, pro.task_id]

    report = await _run(session, bundle_storage, path, apply=True)

    assert report.as_json()["written"] == 2, report.as_json()
    stored = await session.scalars(
        sa.select(TaskMetadataDocument.task_id).where(
            TaskMetadataDocument.task_id.in_(task_ids)
        )
    )
    assert sorted(stored) == sorted(task_ids)


async def test_one_task_version_in_two_catalog_datasets_is_written_once(
    session, users, bundle_storage, tmp_path
) -> None:
    """The same version reached through two publications is one document, not a dup."""
    first = await _published_tasks(
        session, bundle_storage, tmp_path, root="bench-s", source_task_ids=("t1",)
    )
    await _published_tasks(
        session,
        bundle_storage,
        tmp_path,
        root="bench-s",
        source_task_ids=("t1",),
        catalog_name="example/bench-s-pro",
        reuse=first,
    )
    path = _write(tmp_path / "m.jsonl", _record("bench-s", "t1", first[0][1]))

    report = (await _run(session, bundle_storage, path, apply=True)).as_json()

    assert (report["written"], report["invalid"]) == (1, 0), report


async def test_two_folders_sharing_one_version_write_it_once(
    session, users, bundle_storage, tmp_path
) -> None:
    """Identical tasks in two benchmarks share a row: written once, never 'invalid'."""
    first = await _published_tasks(
        session, bundle_storage, tmp_path, root="bench-p", source_task_ids=("t1",)
    )
    await _published_tasks(
        session,
        bundle_storage,
        tmp_path,
        root="bench-q",
        source_task_ids=("t1",),
        reuse=first,
    )
    sha = first[0][1]
    path = _write(
        tmp_path / "m.jsonl",
        _record("bench-p", "t1", sha),
        _record("bench-q", "t1", sha),
    )

    report = await _run(session, bundle_storage, path, apply=True)

    counts = report.as_json()
    assert (counts["written"], counts["shared"], counts["invalid"]) == (1, 1, 0)
    assert not report.failed


async def test_a_repeated_line_is_invalid_and_a_nul_is_refused_alone(
    session, users, bundle_storage, tmp_path
) -> None:
    """A line twice is invalid; a NUL, which JSONB refuses, fails only its record."""
    first = await _published_tasks(
        session, bundle_storage, tmp_path, root="bench-n", source_task_ids=("t1", "t2")
    )
    nul = _record("bench-n", "t2", first[1][1])
    nul["judgment"] = {"summary": "Fix the \u0000 bug.", "keywords": ["python"]}
    good = _record("bench-n", "t1", first[0][1])
    path = _write(tmp_path / "m.jsonl", good, good, nul)

    counts = (await _run(session, bundle_storage, path, apply=True)).as_json()

    assert (counts["written"], counts["invalid"]) == (1, 2), counts


async def test_jsonb_safety_refuses_nul_and_nan_but_keeps_escape_text(
    session, users, bundle_storage, tmp_path
) -> None:
    """Text quoting a NUL escape is stored; a real NUL or a NaN fails only itself."""
    made = await _published_tasks(
        session,
        bundle_storage,
        tmp_path,
        root="bench-j",
        source_task_ids=("a", "b", "c"),
    )
    quoted = _record("bench-j", "a", made[0][1])
    quoted["judgment"] = {"summary": "Fix the \\u0000 escape.", "keywords": ["json"]}
    nul = _record("bench-j", "b", made[1][1])
    nul["judgment"] = {"summary": "Fix the \u0000 bug.", "keywords": ["json"]}
    nan = json.dumps(_record("bench-j", "c", made[2][1])).replace(
        '"mcp": {}', '"x": NaN'
    )
    path = _write(tmp_path / "m.jsonl", quoted, nul, nan)

    counts = (await _run(session, bundle_storage, path, apply=True)).as_json()

    assert (counts["written"], counts["invalid"]) == (1, 2), counts


async def test_a_stale_first_record_does_not_block_a_shared_version(
    session, users, bundle_storage, tmp_path
) -> None:
    """A version is claimed only by a record that passes its checks."""
    first = await _published_tasks(
        session, bundle_storage, tmp_path, root="bench-v", source_task_ids=("t1",)
    )
    await _published_tasks(
        session,
        bundle_storage,
        tmp_path,
        root="bench-w",
        source_task_ids=("t1",),
        reuse=first,
    )
    stale = _record("bench-v", "t1", "0" * 64)
    good = _record("bench-w", "t1", first[0][1])
    path = _write(tmp_path / "m.jsonl", stale, good)

    counts = (await _run(session, bundle_storage, path, apply=True)).as_json()

    assert (counts["stale_instruction"], counts["written"], counts["shared"]) == (
        1,
        1,
        0,
    )


async def test_a_retired_definition_is_not_an_alias(
    session, users, bundle_storage, tmp_path
) -> None:
    """A folder whose definition was retired resolves to nothing, not the live one."""
    ((task, sha),) = await _published_tasks(
        session,
        bundle_storage,
        tmp_path,
        root="bench-live",
        source_task_ids=("t1",),
        retired_root="bench-old",
    )
    task_id = task.task_id
    path = _write(tmp_path / "m.jsonl", _record("bench-old", "t1", sha))

    counts = (await _run(session, bundle_storage, path, apply=True)).as_json()

    assert (counts["unknown_dataset"], counts["written"]) == (1, 0), counts
    assert await session.get(TaskMetadataDocument, task_id) is None


async def test_unknown_dataset_and_unknown_task_are_reported(
    session, users, bundle_storage, tmp_path
) -> None:
    """A folder with no current publication and a task it lacks are told apart."""
    _, sha = await _published_task(
        session, bundle_storage, tmp_path, root="bench-b", source_task_id="t1"
    )
    path = _write(
        tmp_path / "m.jsonl",
        _record("no-such-folder", "t1", sha),
        _record("bench-b", "no-such-task", sha),
    )

    report = (await _run(session, bundle_storage, path, apply=True)).as_json()

    assert (report["unknown_dataset"], report["unknown_task"], report["written"]) == (
        1,
        1,
        0,
    )
    assert "no-such-folder/t1" in report["samples"]["unknown_dataset"][0]
    assert (
        await session.scalar(sa.select(sa.func.count(TaskMetadataDocument.task_id)))
        == 0
    )


async def test_a_stale_instruction_is_skipped(
    session, users, bundle_storage, tmp_path
) -> None:
    """A record written from different instruction text never lands."""
    task, _ = await _published_task(
        session, bundle_storage, tmp_path, root="bench-c", source_task_id="t1"
    )
    path = _write(tmp_path / "m.jsonl", _record("bench-c", "t1", "0" * 64))

    report = (await _run(session, bundle_storage, path, apply=True)).as_json()

    assert (report["stale_instruction"], report["written"]) == (1, 0)
    assert await _document(session, task) is None


async def test_an_unreadable_bundle_is_not_reported_as_stale(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A storage failure is its own outcome, so it reads as retry, not regenerate."""
    _, sha = await _published_task(
        session, bundle_storage, tmp_path, root="bench-u", source_task_id="t1"
    )

    async def unreachable(_storage, _archive_digest):
        """A bundle read that fails the way an outage does."""
        raise OSError("storage unavailable")

    monkeypatch.setattr(task_metadata_import, "_instruction_sha256", unreachable)
    path = _write(tmp_path / "m.jsonl", _record("bench-u", "t1", sha))

    report = (await _run(session, bundle_storage, path, apply=True)).as_json()

    assert (report["unreadable"], report["stale_instruction"]) == (1, 0), report
    assert "storage unavailable" in report["samples"]["unreadable"][0]


async def test_a_dry_run_writes_nothing(
    session, users, bundle_storage, tmp_path
) -> None:
    """Without apply the records resolve and are counted, and no row appears."""
    task, sha = await _published_task(
        session, bundle_storage, tmp_path, root="bench-d", source_task_id="t1"
    )
    path = _write(tmp_path / "m.jsonl", _record("bench-d", "t1", sha))

    report = (await _run(session, bundle_storage, path, apply=False)).as_json()

    assert report["written"] == 1
    assert await _document(session, task) is None


async def test_a_rerun_is_unchanged_and_a_new_generator_replaces(
    session, users, bundle_storage, tmp_path
) -> None:
    """Identical rows are left alone; a different generator replaces the row."""
    task, sha = await _published_task(
        session, bundle_storage, tmp_path, root="bench-e", source_task_id="t1"
    )
    path = _write(tmp_path / "m.jsonl", _record("bench-e", "t1", sha))
    await _run(session, bundle_storage, path, apply=True)

    again = (await _run(session, bundle_storage, path, apply=True)).as_json()
    assert (again["unchanged"], again["written"], again["replaced"]) == (1, 0, 0)

    newer = {**GENERATOR, "model": "claude-haiku-5-6"}
    path = _write(tmp_path / "n.jsonl", _record("bench-e", "t1", sha, generator=newer))
    changed = (await _run(session, bundle_storage, path, apply=True)).as_json()
    assert (changed["replaced"], changed["unchanged"]) == (1, 0)
    stored = await _document(session, task)
    assert stored is not None and stored.generator == newer


async def test_a_missing_generator_is_invalid_unless_one_is_given(
    session, users, bundle_storage, tmp_path
) -> None:
    """A record without a generator fails alone; the default fills it in."""
    task, sha = await _published_task(
        session, bundle_storage, tmp_path, root="bench-f", source_task_id="t1"
    )
    bare = _record("bench-f", "t1", sha)
    del bare["generator"]
    path = _write(tmp_path / "m.jsonl", bare, "not json", "[1]")

    report = (await _run(session, bundle_storage, path, apply=True)).as_json()
    assert (report["invalid"], report["written"]) == (3, 0)

    filled = await _run(
        session, bundle_storage, path, apply=True, default_generator=GENERATOR
    )
    assert filled.as_json()["written"] == 1
    stored = await _document(session, task)
    assert stored is not None and stored.generator == GENERATOR


async def test_the_command_prints_and_writes_the_report(
    session, users, bundle_storage, tmp_path, monkeypatch, capsys
) -> None:
    """`task-metadata-import` is a dry run unless --apply, and reports as JSON."""
    task, sha = await _published_task(
        session, bundle_storage, tmp_path, root="bench-g", source_task_id="t1"
    )
    path = _write(tmp_path / "m.jsonl", _record("bench-g", "t1", sha))
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: bundle_storage)
    monkeypatch.setattr(cli, "session_scope", _plain_scope(session))
    await session.commit()  # published rows are committed before an import runs
    out = tmp_path / "report.json"

    code = await cli._run_task_metadata_import(
        cli.build_parser().parse_args(
            ["task-metadata-import", "--input", str(path), "--report-json", str(out)]
        )
    )

    assert code == 0
    assert json.loads(out.read_text())["written"] == 1
    assert json.loads(capsys.readouterr().out)["written"] == 1
    assert await _document(session, task) is None


async def test_the_command_exits_nonzero_when_a_record_fails(
    session, users, bundle_storage, tmp_path, monkeypatch, capsys
) -> None:
    """Like the other backfills, a failed record makes the command exit 1."""
    _, sha = await _published_task(
        session, bundle_storage, tmp_path, root="bench-h", source_task_id="t1"
    )
    path = _write(
        tmp_path / "m.jsonl",
        _record("bench-h", "t1", sha),
        _record("bench-h", "t2", sha),
    )
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: bundle_storage)
    monkeypatch.setattr(cli, "session_scope", _plain_scope(session))
    await session.commit()  # published rows are committed before an import runs

    code = await cli._run_task_metadata_import(
        cli.build_parser().parse_args(["task-metadata-import", "--input", str(path)])
    )

    assert code == 1
    assert json.loads(capsys.readouterr().out)["unknown_task"] == 1


async def test_deleting_a_task_removes_its_document(
    session, users, bundle_storage, tmp_path
) -> None:
    """The composite foreign key cascades a task's deletion to its document."""
    task = Task(
        org="example",
        name=f"private-{uuid4().hex[:6]}",
        version=1,
        digest=_digest("cascade"),
        archive_digest=_digest("cascade-archive"),
        contributor_id="dev-admin",
        title="Private",
    )
    session.add(task)
    await session.flush()
    session.add(
        TaskMetadataDocument(
            task_id=task.task_id,
            digest=task.digest,
            instruction_sha256="a" * 64,
            document={},
            generator=GENERATOR,
        )
    )
    await session.flush()

    await session.execute(sa.delete(Task).where(Task.task_id == task.task_id))

    assert (
        await session.scalar(sa.select(sa.func.count(TaskMetadataDocument.task_id)))
        == 0
    )


async def test_a_document_must_name_the_exact_task_digest(session, users) -> None:
    """A digest the task does not have, or a malformed hash, is refused."""
    task = Task(
        org="example",
        name=f"exact-{uuid4().hex[:6]}",
        version=1,
        digest=_digest("exact"),
        archive_digest=_digest("exact-archive"),
        contributor_id="dev-admin",
        title="Exact",
    )
    session.add(task)
    await session.flush()
    for digest, sha in ((_digest("other"), "a" * 64), (task.digest, "A" * 64)):
        with pytest.raises(sa.exc.IntegrityError):
            async with session.begin_nested():
                session.add(
                    TaskMetadataDocument(
                        task_id=task.task_id,
                        digest=digest,
                        instruction_sha256=sha,
                        document={},
                        generator=GENERATOR,
                    )
                )
                await session.flush()
