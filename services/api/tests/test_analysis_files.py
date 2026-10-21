"""Analysis files are database rows: written at filing and upload, paged on read,
and never decoded from a manifest once indexed (principal, 2026-10-21)."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_analyses_api import (  # noqa: F401 (fixture)
    GZIP,
    OWNER,
    STRANGER,
    _job,
    public_metric_reports,
)
from test_dataset_reads_api import two_publications  # noqa: F401 (fixture)
from test_plugin_results import REPORT, _filed
from test_sync_reads import _token, sync_enabled  # noqa: F401 (fixture)

from ge_api.db.tables import AnalysisFile
from ge_api.testing import as_user


async def _rows(session, analysis_id) -> dict[str, bool]:  # noqa: ANN001
    """Each recorded path of the analysis and whether every reader sees it."""
    found = await session.execute(
        sa.select(AnalysisFile.path, AnalysisFile.narrative).where(
            AnalysisFile.analysis_id == analysis_id
        )
    )
    return dict(found.tuples().all())


def _tar(root: Path, executable: str) -> bytes:
    """A tar.gz of *root* with *executable* at 0755 (`archive_dir` writes all 0644)."""
    import gzip
    import io
    import tarfile

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            info = tar.gettarinfo(str(path), arcname=path.relative_to(root).as_posix())
            info.mode = 0o755 if info.name == executable else 0o644
            with path.open("rb") as body:
                tar.addfile(info, body)
    return gzip.compress(raw.getvalue())


async def _upload(  # noqa: ANN001
    client, session, tmp_path: Path, executable: str | None = None
) -> str:
    """An uploaded report holding narrative and evidence files, one of them made
    executable when named; its analysis id."""
    from ge_api.services.bundles import archive_dir

    job_id = (await _job(session, OWNER)).job_id
    root = tmp_path / "r"
    (root / "sections" / "g").mkdir(parents=True)
    (root / "SUMMARY.md").write_text("# Run analysis\n")
    (root / "metrics.json").write_text('{"executions":[]}')
    for name in ("a", "b", "c"):
        (root / "sections" / "g" / f"{name}.md").write_text(f"# {name}\n")
    response = await client.post(
        f"/analyses?job_id={job_id}&producer=p",
        content=archive_dir(root) if executable is None else _tar(root, executable),
        headers={**as_user(OWNER), **GZIP},
    )
    assert response.status_code == 201, response.text
    return response.json()["analysis_id"]


async def test_filing_records_one_row_per_report_file(
    session, users, tmp_path: Path, api_app
) -> None:
    """A filed run's report files become rows, narrative ones marked as public."""
    analysis = await _filed(session, api_app, tmp_path, REPORT)

    assert await _rows(session, analysis.analysis_id) == {
        "SUMMARY.md": True,
        "results.csv": True,
        "sections/coding/tasks/widget.md": True,
    }


async def test_an_upload_records_one_row_per_file_and_no_folders(
    client, session, users, tmp_path: Path
) -> None:
    """An uploaded report's files become rows; folders are not rows."""
    analysis_id = await _upload(client, session, tmp_path)

    assert await _rows(session, analysis_id) == {
        "SUMMARY.md": True,
        "metrics.json": False,
        "sections/g/a.md": True,
        "sections/g/b.md": True,
        "sections/g/c.md": True,
    }


async def test_files_are_read_a_page_at_a_time_by_path(
    client, session, users, tmp_path: Path
) -> None:
    """The files route returns a page sorted by path and where the next one starts."""
    analysis_id = await _upload(client, session, tmp_path)

    first = await client.get(
        f"/analyses/{analysis_id}/files?limit=2", headers=as_user(OWNER)
    )
    assert first.status_code == 200, first.text
    assert [f["path"] for f in first.json()["files"]] == ["SUMMARY.md", "metrics.json"]
    rest = await client.get(
        f"/analyses/{analysis_id}/files?limit=10&after={first.json()['next']}",
        headers=as_user(OWNER),
    )
    assert [f["path"] for f in rest.json()["files"]] == [
        "sections/g/a.md",
        "sections/g/b.md",
        "sections/g/c.md",
    ]
    assert rest.json()["next"] is None


async def test_a_reader_without_evidence_access_pages_only_narrative_files(
    client, session, users, tmp_path: Path, api_app
) -> None:
    """The narrative-only page leaves out evidence such as metrics.json."""
    from ge_api.db.tables import Analysis
    from ge_api.services.analyses import analysis_file_page

    analysis_id = await _upload(client, session, tmp_path)
    analysis = await session.get(Analysis, analysis_id)

    page = await analysis_file_page(
        session,
        api_app.state.services.storage,
        analysis,
        after=None,
        limit=10,
        narrative_only=True,
    )

    assert "metrics.json" not in [row.path for row in page]
    assert len(page) == 4


async def test_reading_an_indexed_analysis_never_decodes_its_manifest(
    client, session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once rows exist, listing and opening files read rows, never the manifest."""
    from ge_api.services import analyses

    analysis_id = await _upload(client, session, tmp_path)

    def refuse(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Fail the test if anything decodes the manifest."""
        raise AssertionError("the manifest was decoded")

    monkeypatch.setattr(analyses, "read_manifest", refuse)
    listed = await client.get(f"/analyses/{analysis_id}/files", headers=as_user(OWNER))
    opened = await client.get(
        f"/analyses/{analysis_id}/files/content?path=sections/g/b.md",
        headers=as_user(OWNER),
    )

    assert listed.status_code == 200, listed.text
    assert opened.status_code == 200, opened.text
    assert opened.json()["content"] == "# b\n"


async def test_an_analysis_without_rows_is_indexed_once_on_first_read(
    client, session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An analysis filed before rows existed is indexed from its manifest the first
    time it is read, and served from rows after that."""
    from ge_api.services import analyses

    analysis_id = await _upload(client, session, tmp_path)
    await session.execute(
        sa.delete(AnalysisFile).where(AnalysisFile.analysis_id == analysis_id)
    )
    await session.commit()
    decoded: list[str] = []
    real = analyses.read_manifest

    async def counting(storage, digest, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Count each manifest decode."""
        decoded.append(digest)
        return await real(storage, digest, **kwargs)

    monkeypatch.setattr(analyses, "read_manifest", counting)
    for _ in range(2):
        listed = await client.get(
            f"/analyses/{analysis_id}/files", headers=as_user(OWNER)
        )
        assert len(listed.json()["files"]) == 5

    assert len(decoded) == 1
    assert len(await _rows(session, analysis_id)) == 5


async def test_authorizing_an_analysis_grants_its_files_and_indexes_it(
    client,
    session,
    users,
    public_metric_reports,  # noqa: F811
    sync_enabled,  # noqa: F811
) -> None:
    """Every reader of a public round report is granted its narrative, only its owner
    its evidence, and an analysis filed before rows existed is indexed then."""
    analysis = public_metric_reports[0]
    request = {
        "resources": [
            {"kind": "analysis", "id": str(analysis.analysis_id)},
            {"kind": "analysis", "id": str(uuid4())},
        ]
    }
    for viewer, kinds in (
        (OWNER, {"analysis", "analysis_evidence"}),
        (STRANGER, {"analysis"}),
    ):
        token = await _token(client, viewer)
        response = await client.post(
            "/sync/authorize",
            headers={"authorization": f"Bearer {token}"},
            json=request,
        )
        assert response.status_code == 200, response.text
        allowed = response.json()["allowed"]
        assert {r["id"] for r in allowed} == {str(analysis.analysis_id)}
        assert {r["kind"] for r in allowed} == kinds

    assert len(await _rows(session, analysis.analysis_id)) == 10


async def test_a_queued_analysis_is_granted_nothing_until_it_is_ready(
    client,
    session,
    users,
    public_metric_reports,  # noqa: F811
    sync_enabled,  # noqa: F811
) -> None:
    """Security review (2026-10-21): staging can make a queued analysis owner-only
    without moving the epoch, so a grant taken while queued would outlive it."""
    from ge_api.analysis_targets import AnalysisStatus
    from ge_api.db.tables import Analysis

    analysis = public_metric_reports[0]
    request = {"resources": [{"kind": "analysis", "id": str(analysis.analysis_id)}]}

    async def granted() -> list[dict[str, str]]:
        """What the owner is granted for the analysis right now."""
        token = await _token(client, OWNER)
        response = await client.post(
            "/sync/authorize",
            headers={"authorization": f"Bearer {token}"},
            json=request,
        )
        assert response.status_code == 200, response.text
        return response.json()["allowed"]

    tree = {
        "manifest_digest": analysis.manifest_digest,
        "file_count": analysis.file_count,
        "unpacked_bytes": analysis.unpacked_bytes,
    }
    untreed = dict.fromkeys(tree)
    for status, columns, expected in (
        (AnalysisStatus.QUEUED, untreed, 0),
        (AnalysisStatus.READY, tree, 2),
    ):
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == analysis.analysis_id)
            .values(status=status, **columns)
        )
        await session.commit()
        assert len(await granted()) == expected


async def test_an_unreadable_legacy_manifest_drops_only_its_own_grant(
    client,
    session,
    users,
    public_metric_reports,  # noqa: F811
    sync_enabled,  # noqa: F811
) -> None:
    """Review (2026-10-21): one older analysis whose manifest is gone from CAS failed
    the whole authorize batch; now REST answers it and the others are granted."""
    from ge_api.db.tables import Analysis

    gone, kept = public_metric_reports[0], public_metric_reports[1]
    await session.execute(
        sa.update(Analysis)
        .where(Analysis.analysis_id == gone.analysis_id)
        .values(manifest_digest="sha256:" + "0" * 64)
    )
    await session.commit()
    token = await _token(client, OWNER)
    response = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={
            "resources": [
                {"kind": "analysis", "id": str(gone.analysis_id)},
                {"kind": "analysis", "id": str(kept.analysis_id)},
            ]
        },
    )

    assert response.status_code == 200, response.text
    assert {r["id"] for r in response.json()["allowed"]} == {str(kept.analysis_id)}


async def test_a_report_of_many_files_records_every_row(
    client, session, users, tmp_path: Path
) -> None:
    """Review (#1141): 6,000 rows of six columns overran Postgres's 32,767 binds."""
    from ge_api.services.analyses import record_analysis_files
    from ge_core.layer_manifest import LayerEntry

    analysis_id = await _upload(client, session, tmp_path)
    many = [
        LayerEntry(f"bulk/{n:05}.md", "sha256:" + "0" * 64, 1) for n in range(6_000)
    ]

    await record_analysis_files(session, analysis_id, many)

    assert len(await _rows(session, analysis_id)) == 5 + 6_000


async def test_a_file_reads_back_with_the_mode_its_manifest_recorded(
    client, session, users, tmp_path: Path
) -> None:
    """Review (#1141): rows dropped the mode, so an executable read back as 0644."""
    analysis_id = await _upload(client, session, tmp_path, executable="SUMMARY.md")
    url = f"/analyses/{analysis_id}/files/content?path="

    run = await client.get(f"{url}SUMMARY.md", headers=as_user(OWNER))
    plain = await client.get(f"{url}sections/g/a.md", headers=as_user(OWNER))

    assert (run.json()["mode"], plain.json()["mode"]) == ("0755", "0644")


@pytest.mark.parametrize(
    "query", ["files/content?path=sections/g/a%00.md", "files?after=sections%00"]
)
async def test_a_path_with_a_nul_is_refused_before_the_database(
    client, session, users, tmp_path: Path, query: str
) -> None:
    """Review (2026-10-21): a NUL path reached Postgres and failed with 500."""
    analysis_id = await _upload(client, session, tmp_path)

    response = await client.get(
        f"/analyses/{analysis_id}/{query}", headers=as_user(OWNER)
    )

    assert response.status_code == 404, response.text


PUBLISHED = {"analysis_id", "path", "digest", "size_bytes", "narrative"}


def _bootstrap():  # noqa: ANN202
    """The Zero bootstrap script, loaded as the release runs it."""
    import importlib.util

    path = Path(__file__).resolve().parents[3] / "infra" / "zero" / "bootstrap.py"
    spec = importlib.util.spec_from_file_location("analysis_files_bootstrap", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_zero_upgrade_publishes_the_file_rows_once(session) -> None:
    """The analysis-files upgrade grants and publishes the rows' columns on an existing
    publication, a second run changes nothing, and a new bootstrap names the same."""
    module = _bootstrap()
    # A predefined non-superuser proves column grants without CREATEROLE.
    runtime_user = "pg_signal_backend"
    sql = module.bootstrap_sql(runtime_user, "unused", upgrade="analysis-files")
    assert "REPLICATION" not in sql and "set_sync_authorization_enabled" not in sql
    await session.execute(
        sa.text("CREATE PUBLICATION ge_zero_display FOR TABLE sync_read_grants")
    )
    raw = await (await session.connection()).get_raw_connection()
    statements = sql.replace("BEGIN;", "").replace("COMMIT;", "")
    await raw.driver_connection.execute(statements)
    await raw.driver_connection.execute(statements)

    columns = await session.scalar(
        sa.text(
            "SELECT attnames FROM pg_publication_tables "
            "WHERE pubname='ge_zero_display' AND tablename='analysis_files'"
        )
    )
    granted = await session.scalars(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='analysis_files' AND has_column_privilege("
            ":role, 'analysis_files', column_name, 'SELECT')"
        ),
        {"role": runtime_user},
    )
    assert set(columns) == PUBLISHED
    assert set(granted) == PUBLISHED
    fresh = module.bootstrap_sql(runtime_user, "unused")
    assert "analysis_files (analysis_id,path,digest,size_bytes,narrative)" in fresh
