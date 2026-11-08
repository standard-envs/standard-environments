"""`se skills push` (2026-10-08): upload edited skill folders as an overlay a run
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
        app,
        [
            "skills",
            "push",
            str(make_skills(tmp_path / "skills")),
            "--label",
            "v2",
            "--allow",
            "review-*/fixtures/*",
        ],
    )

    assert result.exit_code == 0, result.output
    assert OVERLAY["overlay_id"] in result.output
    (upload,) = seen
    assert upload.url.path.endswith("/skill-overlays")
    assert upload.url.params["label"] == "v2"
    assert upload.url.params.get_list("allow") == ["review-*/fixtures/*"]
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
    """The same scan `se push` runs: a prompt file is never a place for a key."""
    skills = make_skills(tmp_path / "skills")
    (skills / "review-security" / "references" / "notes.md").write_text(
        "token github_pat_" + "A1b2C3d4E5" * 4 + "\n"
    )
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json=OVERLAY))

    result = runner.invoke(app, ["skills", "push", str(skills)])

    assert result.exit_code == 2, result.output
    assert "notes.md" in result.output
    assert seen == []


def test_a_lone_skill_folder_uploads_under_its_own_name(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """Pointing at one skill folder uploads that folder, named as on disk."""
    skill = tmp_path / "review-security"
    skill.mkdir()
    (skill / "SKILL.md").write_text("# Security\n")
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json=OVERLAY))

    result = runner.invoke(app, ["skills", "push", str(skill)])

    assert result.exit_code == 0, result.output
    with tarfile.open(fileobj=io.BytesIO(seen[0].content)) as archive:
        assert archive.getnames() == ["review-security/SKILL.md"]


def test_what_the_server_would_refuse_fails_before_any_request(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """A folder without SKILL.md, a name the server's rule refuses, and an empty
    folder all exit 2 locally, with the server's own reason."""
    missing = make_skills(tmp_path / "missing")
    (missing / "review-tests").mkdir()
    (missing / "review-tests" / "notes.md").write_text("x\n")
    badly_named = make_skills(tmp_path / "named")
    (badly_named / "a..b").mkdir()
    (badly_named / "a..b" / "SKILL.md").write_text("# x\n")
    empty = tmp_path / "empty"
    empty.mkdir()
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json=OVERLAY))

    results = [
        runner.invoke(app, ["skills", "push", str(path)])
        for path in (missing, badly_named, empty)
    ]

    assert [result.exit_code for result in results] == [2, 2, 2]
    assert "no SKILL.md in: review-tests" in results[0].output
    assert "not a skill folder name" in results[1].output
    assert "holds no folder" in results[2].output
    assert seen == []


def test_an_overlay_over_the_servers_cap_is_refused_before_any_request(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """The server refuses an overlay body past its own cap, smaller than a task's."""
    skills = make_skills(tmp_path / "skills")
    monkeypatch.setattr("ge_cli._push.MAX_SKILL_OVERLAY_BYTES", 64)
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json=OVERLAY))

    result = runner.invoke(app, ["skills", "push", str(skills)])

    assert result.exit_code == 2
    assert "the packed skills is over the upload limit" in result.output
    assert seen == []


def test_compressible_skills_past_the_unpacked_cap_are_refused_locally(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """The server caps an overlay's unpacked bytes too, which zeros pack far under."""
    skills = make_skills(tmp_path / "skills")
    (skills / "review-security" / "fixture.txt").write_bytes(b"\0" * 5_000)
    monkeypatch.setattr("ge_cli._push.MAX_SKILL_OVERLAY_BYTES", 1_000)
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json=OVERLAY))

    result = runner.invoke(app, ["skills", "push", str(skills)])

    assert result.exit_code == 2
    assert "over the upload limit" in result.output
    assert seen == []


def test_a_server_refusal_exits_2_with_the_servers_reason(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """A refused upload is reported with the server's detail, never as a success."""
    skills = make_skills(tmp_path / "skills")
    mock_platform(
        monkeypatch,
        lambda _: httpx.Response(422, json={"detail": "no SKILL.md in: review-tests"}),
    )

    result = runner.invoke(app, ["skills", "push", str(skills)])

    assert result.exit_code == 2
    assert "upload refused: no SKILL.md in: review-tests" in result.output


def test_an_allowed_credential_in_a_skill_uploads_with_a_notice(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """A glob naming the flagged file lets the overlay upload, and says what it let
    through; the server gets the same glob."""
    skills = make_skills(tmp_path / "skills")
    (skills / "review-security" / "references" / "notes.md").write_text(
        "token github_pat_" + "A1b2C3d4E5" * 4 + "\n"
    )
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json=OVERLAY))

    result = runner.invoke(
        app,
        ["skills", "push", str(skills), "--allow", "review-security/references/*"],
    )

    assert result.exit_code == 0, result.output
    assert "allowed: review-security/references/notes.md: looks like a credential" in (
        result.output
    )
    (upload,) = seen
    assert upload.url.params.get_list("allow") == ["review-security/references/*"]


def test_a_skills_refusal_lists_every_flagged_path_for_allow(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """Skills take the same `--allow` as tasks, so every path is named here too."""
    skills = make_skills(tmp_path / "skills")
    for n in range(12):
        (skills / "review-security" / f"k{n}.env").write_text("x\n")
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json=OVERLAY))
    result = runner.invoke(app, ["skills", "push", str(skills)])
    assert result.exit_code == 2 and seen == []
    assert all(f"review-security/k{n}.env" in result.output for n in range(12))
