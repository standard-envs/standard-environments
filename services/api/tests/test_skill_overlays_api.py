"""Skill overlays (2026-10-08): skill folders uploaded so a run can inject them in
place of a task image's own, testing edited prompts before they are committed."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_api.services.bundles import archive_dir
from ge_api.testing import as_user, recorded_disk_writes

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
ADMIN = "dev-admin"


def _skills(root: Path, **extra: str) -> bytes:
    """Two reviewer skills laid out as the code-review plugin's `src/plugin/skills`
    holds them, plus any *extra* files by path."""
    security = root / "review-security"
    (security / "references").mkdir(parents=True)
    (security / "SKILL.md").write_text("---\nname: review-security\n---\n# Security\n")
    (security / "references" / "owasp-top-10.md").write_text("# OWASP\n")
    orchestrator = root / "review-orchestrator" / "scripts"
    orchestrator.mkdir(parents=True)
    (root / "review-orchestrator" / "SKILL.md").write_text("# Orchestrator\n")
    (orchestrator / "aggregate.py").write_text("print('aggregate')\n")
    for path, text in extra.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return archive_dir(root)


async def _upload(client, body: bytes, user: str = OWNER, label: str = "edited"):
    """POST *body* as *user*."""
    return await client.post(
        f"/skill-overlays?label={label}",
        content=body,
        headers={**as_user(user), "content-type": "application/gzip"},
    )


async def test_an_overlay_is_stored_in_cas_and_read_back_by_its_owner(
    client, session, users, tmp_path: Path
) -> None:
    """The folders land in the object store with nothing written to disk, and only
    the owner or an admin can see the overlay."""
    # The upload rolls back before the body streams, as round analyses do.
    await session.commit()
    body = _skills(tmp_path / "skills")
    with recorded_disk_writes(tmp_path / "blobs") as writes:
        uploaded = await _upload(client, body)

    assert uploaded.status_code == 201, uploaded.text
    assert writes == []
    overlay = uploaded.json()
    assert overlay["folders"] == ["review-orchestrator", "review-security"]
    assert (overlay["file_count"], overlay["label"]) == (4, "edited")
    assert overlay["manifest_digest"].startswith("sha256:")
    url = f"/skill-overlays/{overlay['overlay_id']}"
    assert (await client.get(url, headers=as_user(OWNER))).status_code == 200
    assert (await client.get(url, headers=as_user(ADMIN))).status_code == 200
    assert (await client.get(url, headers=as_user(STRANGER))).status_code == 404
    mine = await client.get("/skill-overlays", headers=as_user(OWNER))
    assert [o["overlay_id"] for o in mine.json()] == [overlay["overlay_id"]]
    theirs = await client.get("/skill-overlays", headers=as_user(STRANGER))
    assert theirs.json() == []


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ({"review-tests/notes.md": "x"}, "no SKILL.md in: review-tests"),
        ({"README.md": "x"}, "README.md sits at the top level"),
        (
            {"review-orchestrator/scripts/__pycache__/aggregate.cpython-314.pyc": "x"},
            "compiled Python",
        ),
        ({".hidden/SKILL.md": "x"}, "not a skill folder name"),
    ],
)
async def test_an_upload_that_is_not_skill_folders_is_refused(
    client, session, users, tmp_path: Path, extra: dict[str, str], reason: str
) -> None:
    """Every top-level entry is a skill folder holding `SKILL.md`, the shape Harbor
    injects, and compiled Python left by a local run is refused."""
    await session.commit()
    refused = await _upload(client, _skills(tmp_path / "skills", **extra))

    assert refused.status_code == 422, refused.text
    assert reason in refused.json()["detail"]


async def test_an_overlay_past_its_folder_cap_or_holding_none_is_refused(
    client, session, users, tmp_path: Path
) -> None:
    """The caps are the only guard on what an upload may hold."""
    await session.commit()
    many = tmp_path / "many"
    for index in range(65):
        (many / f"skill-{index:02d}").mkdir(parents=True)
        (many / f"skill-{index:02d}" / "SKILL.md").write_text("# s\n")
    empty = tmp_path / "empty"
    empty.mkdir()

    too_many = await _upload(client, archive_dir(many))
    nothing = await _upload(client, archive_dir(empty))

    assert too_many.status_code == 422, too_many.text
    assert "at most 64 folders" in too_many.json()["detail"]
    assert nothing.status_code == 422, nothing.text
    assert "no skill folder" in nothing.json()["detail"]


async def test_an_upload_past_the_byte_cap_is_refused_before_it_lands(
    client, session, users, tmp_path: Path, monkeypatch
) -> None:
    """The wire cap stops a body before it ends; nothing is recorded."""
    await session.commit()
    monkeypatch.setattr("ge_api.routers.skill_overlays.MAX_OVERLAY_UNPACKED_BYTES", 64)

    refused = await _upload(client, _skills(tmp_path / "skills"))
    listed = await client.get("/skill-overlays", headers=as_user(OWNER))

    assert refused.status_code == 413, refused.text
    assert listed.json() == []


async def test_overlay_reads_are_never_shared_between_users_by_a_cache(
    client, session, users, tmp_path: Path
) -> None:
    """Each caller reads only their own overlays, so a shared cache must not reuse
    one user's list or overlay for another."""
    await session.commit()
    created = await _upload(client, _skills(tmp_path / "skills"))
    overlay_id = created.json()["overlay_id"]

    listed = await client.get("/skill-overlays", headers=as_user(OWNER))
    one = await client.get(f"/skill-overlays/{overlay_id}", headers=as_user(OWNER))

    for response in (listed, one):
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["vary"].lower() == "x-dev-user"
