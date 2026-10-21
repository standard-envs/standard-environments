"""Analysis files are database rows: written at filing and upload, paged on read,
and never decoded from a manifest once indexed (principal, 2026-10-21)."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from test_analyses_api import GZIP, OWNER, _job
from test_plugin_results import REPORT, _filed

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


async def _upload(client, session, tmp_path: Path) -> str:  # noqa: ANN001
    """An uploaded report holding narrative and evidence files; its analysis id."""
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
        content=archive_dir(root),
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
