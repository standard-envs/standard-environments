"""`ge skills push` (2026-10-08): upload edited skill folders as an overlay a run
injects in place of the task image's own, so prompts run before they are committed."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import httpx
from test_push import KEY, login, mock_platform  # noqa: F401
from typer.testing import CliRunner

from ge_cli.main import app

runner = CliRunner()
OVERLAY = {
    "overlay_id": "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
    "folders": ["review-orchestrator", "review-security"],
    "file_count": 4,
}


def make_skills(root: Path) -> Path:
    """`src/plugin/skills` as the code-review plugin lays it out, with the leftovers
    a local run and an editor leave behind."""
    security = root / "review-security"
    (security / "references").mkdir(parents=True)
    (security / "SKILL.md").write_text("# Security\n")
    (security / "references" / "owasp.md").write_text("# OWASP\n")
    cache = root / "review-orchestrator" / "scripts" / "__pycache__"
    cache.mkdir(parents=True)
    (root / "review-orchestrator" / "SKILL.md").write_text("# Orchestrator\n")
    (cache.parent / "aggregate.py").write_text("print('aggregate')\n")
    (cache / "aggregate.cpython-314.pyc").write_bytes(b"\x00compiled")
    (root / ".DS_Store").write_bytes(b"\x00")
    (root / "README.md").write_text("notes\n")
    return root


def test_skills_push_uploads_only_the_skill_folders(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """Each folder with a SKILL.md travels; compiled Python, hidden files and loose
    top-level files stay behind, and the overlay id is printed for a launch."""
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json=OVERLAY))

    result = runner.invoke(
        app, ["skills", "push", str(make_skills(tmp_path / "skills")), "--label", "v2"]
    )

    assert result.exit_code == 0, result.output
    assert OVERLAY["overlay_id"] in result.output
    (upload,) = seen
    assert upload.url.path.endswith("/skill-overlays")
    assert upload.url.params["label"] == "v2"
    assert upload.headers["content-type"] == "application/gzip"
    assert upload.headers["authorization"] == f"Bearer {KEY}"
    with tarfile.open(fileobj=io.BytesIO(upload.content)) as archive:
        names = sorted(member.name for member in archive if member.isfile())
    assert names == [
        "review-orchestrator/SKILL.md",
        "review-orchestrator/scripts/aggregate.py",
        "review-security/SKILL.md",
        "review-security/references/owasp.md",
    ]


def test_a_folder_holding_a_credential_uploads_nothing(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """The same scan `ge push` runs: a prompt file is never a place for a key."""
    skills = make_skills(tmp_path / "skills")
    (skills / "review-security" / "references" / "notes.md").write_text(
        "token github_pat_" + "A1b2C3d4E5" * 4 + "\n"
    )
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json=OVERLAY))

    result = runner.invoke(app, ["skills", "push", str(skills)])

    assert result.exit_code == 2, result.output
    assert "notes.md" in result.output
    assert seen == []
