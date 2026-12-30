"""`se auth` and `se push`: stored key, discovery, refusals, upload flow."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import sys
import tarfile
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli.main import app
from ge_cli_core import secret_scan

runner = CliRunner()
URL = "https://ge.test/api/ge"
KEY = "ge-sk-0123456789ab." + "s" * 32


def make_task(root: Path, name: str = "acme/widget") -> Path:
    """A minimal task directory that passes the structure checks."""
    for sub in ("environment", "solution", "tests"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    (root / "task.toml").write_text(
        f'schema_version = "1.4"\n[task]\nname = "{name}"\n'
    )
    (root / "instruction.md").write_text("Do the thing.\n")
    (root / "environment" / "Dockerfile").write_text("FROM python:3.13-slim\n")
    (root / "solution" / "solve.sh").write_text("#!/bin/bash\ntrue\n")
    (root / "tests" / "test.sh").write_text("#!/bin/bash\ntrue\n")
    return root


@pytest.fixture
def login(tmp_path, monkeypatch) -> _push.Login:
    """A stored login in a private config home."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    login = _push.Login(url=URL, key=KEY)
    _push.save_login(login)
    return login


class Seen(list):
    """The requests a test's handler saw, plus each upload session's file list and
    the file PUTs the fake platform took itself."""

    def __init__(self) -> None:
        """Start with nothing seen."""
        super().__init__()
        self.opens: list[dict] = []
        self.sent: list[httpx.Request] = []
        self.cancelled: list[httpx.Request] = []
        self.page_size = 100
        self.target_starts: list[int] = []


def _upload_session(seen: Seen, request: httpx.Request) -> httpx.Response | None:
    """The platform's side of an upload session, or None for any other request;
    finalize is left to the test's handler, as `/bundles` was."""
    path = request.url.path
    if request.method == "POST" and path.endswith("/uploads"):
        seen.opens.append(json.loads(request.read()))
        files = seen.opens[-1]["files"]
        return httpx.Response(
            201,
            json={
                "session_id": "s1",
                "expires_at": "2026-10-12T00:00:00Z",
                "file_count": len(files),
                "needed_count": len(files),
                "needed_bytes": sum(f["size"] for f in files),
            },
        )
    if path.endswith("/uploads/s1/targets"):
        start = int(request.url.params.get("start", 0))
        limit = min(
            int(request.url.params.get("limit", seen.page_size)), seen.page_size
        )
        seen.target_starts.append(start)
        files = list(enumerate(seen.opens[-1]["files"]))[start:]
        items = [
            {
                "ordinal": ordinal,
                "path": file["path"],
                "size": file["size"],
                "protocol": "put",
                "url": f"/uploads/s1/files/{ordinal}",
            }
            for ordinal, file in files[:limit]
        ]
        return httpx.Response(
            200,
            json={
                "items": items,
                "next_start": files[limit][0] if len(files) > limit else None,
            },
        )
    if request.method == "PUT" and "/uploads/s1/files/" in path:
        seen.sent.append(request)
        return httpx.Response(204)
    if request.method == "DELETE" and path.endswith("/uploads/s1"):
        seen.cancelled.append(request)
        return httpx.Response(204)
    return None


def mock_platform(monkeypatch, handler, user="dev-contributor") -> Seen:
    """Route `_push.client()` to *handler*, answering whoami as *user* unless None
    and an upload session up to its finalize; returns the requests *handler* saw."""
    seen = Seen()

    def record(request: httpx.Request) -> httpx.Response:
        """Record *request*, answering whoami itself unless told not to."""
        if user is not None and request.url.path.endswith("/identity/current"):
            return httpx.Response(200, json={"user_id": user})
        if (answer := _upload_session(seen, request)) is not None:
            return answer
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(record))
    )
    return seen


def test_auth_stores_the_key_owner_only(tmp_path, monkeypatch):
    """The key is checked against the platform, then written 0600 and never echoed."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    seen = mock_platform(
        monkeypatch,
        lambda request: httpx.Response(200, json={"user_id": "dev-contributor"}),
        user=None,
    )
    result = runner.invoke(app, ["auth", "--url", URL + "/", "--key-stdin"], input=KEY)
    assert result.exit_code == 0, result.output
    assert KEY not in result.output and "dev-contributor" in result.output
    assert seen[0].url == URL + "/identity/current"
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"
    path = _push.config_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"url": URL, "key": KEY}


def test_auth_refused_key_is_not_saved(tmp_path, monkeypatch):
    """A key the platform refuses leaves no login behind."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    mock_platform(monkeypatch, lambda request: httpx.Response(401), user=None)
    result = runner.invoke(app, ["auth", "--url", URL, "--key-stdin"], input=KEY)
    assert result.exit_code == 1
    assert not _push.config_path().exists()


def test_auth_refuses_a_login_path_that_is_a_symlink(tmp_path, monkeypatch):
    """A symlink at the login path is refused: the file it points at keeps its text
    and mode, and the key never reaches it (STA-85)."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    target = tmp_path / "elsewhere.txt"
    target.write_text("someone else's file\n")
    target.chmod(0o644)
    _push.config_path().parent.mkdir(parents=True)
    _push.config_path().symlink_to(target)
    mock_platform(
        monkeypatch,
        lambda request: httpx.Response(200, json={"user_id": "dev-contributor"}),
        user=None,
    )

    result = runner.invoke(app, ["auth", "--url", URL, "--key-stdin"], input=KEY)

    assert result.exit_code == 1
    assert "symlink" in result.output and KEY not in result.output
    assert target.read_text() == "someone else's file\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert _push.config_path().is_symlink()


def test_auth_reports_a_login_folder_it_cannot_write(tmp_path, monkeypatch):
    """A config home that is a file ends `se auth` with an error line naming the
    problem, not a traceback."""
    home = tmp_path / "config"
    home.write_text("")
    monkeypatch.setenv("SE_CONFIG_HOME", str(home))
    mock_platform(
        monkeypatch,
        lambda request: httpx.Response(200, json={"user_id": "dev-contributor"}),
        user=None,
    )

    result = runner.invoke(app, ["auth", "--url", URL, "--key-stdin"], input=KEY)

    assert result.exit_code == 1
    assert "error:" in result.output and KEY not in result.output
    assert not isinstance(result.exception, OSError)


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A home folder with neither config-home setting, as on a contributor's machine."""
    for name in ("SE_CONFIG_HOME", "GE_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def write_old_login(home: Path, key: str = KEY) -> Path:
    """A login as the older `ge auth` saved it, under `~/.config/ge`."""
    path = home / ".config" / "ge" / "auth.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"url": URL, "key": key}))
    return path


def test_auth_saves_under_the_se_folder(home):
    """`se auth` writes `~/.config/se/auth.json`, never the older folder."""
    path = _push.save_login(_push.Login(url=URL, key=KEY))
    assert path == home / ".config" / "se" / "auth.json"
    assert not (home / ".config" / "ge").exists()


def test_a_ge_era_login_is_read_without_signing_in_again(home):
    """A login only the older `ge auth` saved still signs the CLI in."""
    write_old_login(home)
    assert _push.load_login() == _push.Login(url=URL, key=KEY)


def test_the_se_login_wins_over_a_ge_era_one(home):
    """With a login in both folders, the one `se auth` wrote is read."""
    write_old_login(home, key="ge-sk-old")
    _push.save_login(_push.Login(url=URL, key=KEY))
    assert _push.load_login().key == KEY


def test_se_config_home_wins_over_ge_config_home(home, monkeypatch):
    """`SE_CONFIG_HOME` names the login folder even when `GE_CONFIG_HOME` is set."""
    monkeypatch.setenv("GE_CONFIG_HOME", str(home / "old"))
    monkeypatch.setenv("SE_CONFIG_HOME", str(home / "new"))
    assert _push.save_login(_push.Login(url=URL, key=KEY)) == home / "new" / "auth.json"
    assert _push.load_login().key == KEY


def test_ge_config_home_alone_still_moves_the_login(home, monkeypatch):
    """A job that sets only the older `GE_CONFIG_HOME` keeps its login there."""
    monkeypatch.setenv("GE_CONFIG_HOME", str(home / "old"))
    assert _push.save_login(_push.Login(url=URL, key=KEY)) == home / "old" / "auth.json"
    assert _push.load_login().key == KEY


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>site root</html>"),
        httpx.Response(200, json=["dev-contributor"]),
        httpx.Response(200, json={"display_name": "x"}),
        httpx.Response(200, json={"user_id": ""}),
        httpx.Response(200, json={"user_id": 123}),
    ],
)
def test_auth_refuses_a_malformed_identity_and_saves_nothing(
    tmp_path, monkeypatch, response
):
    """Only an object with a non-empty string user id counts as a sign-in."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    mock_platform(monkeypatch, lambda request: response, user=None)
    result = runner.invoke(app, ["auth", "--url", URL, "--key-stdin"], input=KEY)
    assert result.exit_code == 1
    assert "not an SE identity" in result.output
    assert not _push.config_path().exists()


def test_task_dirs_finds_every_task_once(tmp_path):
    """A parent folder yields its tasks; a task's own subfolders are not tasks."""
    a = make_task(tmp_path / "set" / "a")
    b = make_task(tmp_path / "set" / "nested" / "b")
    make_task(a / "tests" / "fixture")
    assert _push.task_dirs([tmp_path / "set", a]) == [a, b]
    with pytest.raises(_push.PushRefused, match="no task.toml"):
        _push.task_dirs([tmp_path / "set" / "a" / "environment"])


@pytest.mark.parametrize(
    ("plant", "reason"),
    [
        (lambda t: (t / "link").symlink_to("/etc/passwd"), "link: symlink"),
        (lambda t: (t / "environment" / ".env").write_text("A=1\n"), "credential file"),
        (
            lambda t: (t / "tests" / "conf.py").write_text("K = 'sk-ant-" + "a" * 30),
            "looks like a credential",
        ),
    ],
    ids=["symlink", "env-file", "token-text"],
)
def test_unsafe_reasons_refuse_links_and_credentials(tmp_path, plant, reason):
    """Each kind of leak is named by its path."""
    task = make_task(tmp_path / "t")
    assert _push.unsafe_reasons(task) == []
    plant(task)
    assert any(reason in r for r in _push.unsafe_reasons(task))


def test_unsafe_reasons_look_inside_tarballs(tmp_path):
    """A credential file inside a shipped archive is refused by member name."""
    task = make_task(tmp_path / "t")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("repo/.env")
        archive.addfile(info, io.BytesIO(b""))
    (task / "environment" / "repo.tar.gz").write_bytes(buffer.getvalue())
    assert _push.unsafe_reasons(task) == [
        "environment/repo.tar.gz!repo/.env: credential file name"
    ]


def test_a_truncated_tarball_keeps_its_findings_and_is_refused(tmp_path):
    """A read error later in the stream neither erases a found .env nor passes."""
    task = make_task(tmp_path / "t")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.addfile(tarfile.TarInfo("repo/.env"), io.BytesIO(b""))
        body = b"x" * 4096
        info = tarfile.TarInfo("repo/big.bin")
        info.size = len(body)
        archive.addfile(info, io.BytesIO(body))
    (task / "environment" / "repo.tar").write_bytes(buffer.getvalue()[:1024])
    reasons = _push.unsafe_reasons(task)
    assert reasons[0] == "environment/repo.tar!repo/.env: credential file name"
    assert reasons[1].startswith("environment/repo.tar: unreadable archive")


def test_package_configs_pass_unless_they_hold_auth(tmp_path):
    """A settings-only .npmrc ships; one holding auth, loose or archived, does not."""
    task = make_task(tmp_path / "t")
    (task / "environment" / ".npmrc").write_text("engine-strict=true\n")
    (task / "environment" / "credentials").mkdir()
    assert _push.unsafe_reasons(task) == []
    (task / "environment" / ".npmrc").write_text("//registry.npmjs.org/:_authToken=x\n")
    assert _push.unsafe_reasons(task) == ["environment/.npmrc: looks like a credential"]
    (task / "environment" / ".npmrc").unlink()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        body = b"_auth = c2VjcmV0\n"
        info = tarfile.TarInfo("repo/.npmrc")
        info.size = len(body)
        archive.addfile(info, io.BytesIO(body))
    (task / "environment" / "repo.tar.gz").write_bytes(buffer.getvalue())
    assert _push.unsafe_reasons(task) == [
        "environment/repo.tar.gz!repo/.npmrc: looks like a credential"
    ]


def test_a_file_hard_linked_twice_is_packed_and_listed_as_two_files(tmp_path):
    """Two paths to one inode are two files of the task: tar would write the second
    as a link member, which an upload's file list would leave out without a word."""
    task = make_task(tmp_path / "t")
    (task / "environment" / "a.txt").write_text("same bytes\n")
    os.link(task / "environment" / "a.txt", task / "environment" / "b.txt")
    skills = tmp_path / "skills" / "alpha"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("# Alpha\n")
    os.link(skills / "SKILL.md", skills / "COPY.md")

    bundle = _push.pack(task)
    listed = {file["path"]: file for file in _push.bundle_files(bundle)}

    with tarfile.open(fileobj=io.BytesIO(bundle)) as archive:
        assert all(member.isreg() for member in archive)
    twins = [listed["environment/a.txt"], listed["environment/b.txt"]]
    assert [twin["size"] for twin in twins] == [len("same bytes\n")] * 2
    assert twins[0]["digest"] == twins[1]["digest"]
    with tarfile.open(fileobj=io.BytesIO(_push.pack_skills(skills.parent))) as archive:
        members = {member.name: member for member in archive}
        assert all(member.isreg() for member in members.values())
        assert members["alpha/COPY.md"].size == members["alpha/SKILL.md"].size > 0


def test_a_bundle_member_that_is_no_regular_file_is_refused_not_left_out(tmp_path):
    """An upload's list is of every member of the checked pack: one it cannot carry
    (a link, a folder, a device) refuses the push instead of going missing."""
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as archive:
        link = tarfile.TarInfo("environment/link")
        link.type, link.linkname = tarfile.SYMTYPE, "a.txt"
        archive.addfile(link)

    with pytest.raises(_push.PushRefused, match="environment/link is not a regular"):
        _push.bundle_files(packed.getvalue())


def test_pack_is_deterministic(tmp_path):
    """Equal trees pack to equal bytes whatever their timestamps."""
    first = make_task(tmp_path / "a")
    second = make_task(tmp_path / "b")
    os.utime(second / "task.toml", (1, 1))
    assert _push.pack(first) == _push.pack(second)


def test_push_uploads_each_task_and_prints_its_page(tmp_path, monkeypatch, login):
    """Two tasks upload once each; the output names the state and the site link."""
    make_task(tmp_path / "set" / "a", "acme/a")
    make_task(tmp_path / "set" / "b", "acme/b")

    names = iter("ab")

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer this test's platform requests."""
        name = next(names)
        task = {
            "task_id": f"id-{name}",
            "org": "acme",
            "name": name,
            "version": 1,
            "state": "draft",
            "visibility": "private",
            "contributor_id": "dev-contributor",
        }
        return httpx.Response(201, json={"task": task, "created": True})

    seen = mock_platform(monkeypatch, handler)
    result = runner.invoke(app, ["push", str(tmp_path / "set")])
    assert result.exit_code == 0, result.output
    assert [r.url.path for r in seen] == ["/api/ge/uploads/s1/finalize"] * 2
    assert [file["path"] for file in seen.opens[0]["files"]] == [
        "environment/Dockerfile",
        "instruction.md",
        "solution/solve.sh",
        "task.toml",
        "tests/test.sh",
    ]
    assert seen.opens[0]["task"] == "acme/a"
    assert len(seen.sent) == 10
    assert "acme/a v1: uploaded, state draft, visibility private" in result.output
    assert "https://ge.test/tasks/id-b" in result.output


def test_push_follows_the_next_start_cursor_across_target_pages(
    tmp_path, monkeypatch, login
):
    """A task with more files than one target page holds is sent whole: the CLI asks
    for each later page from the cursor, sends every file once, and finalizes."""
    task = make_task(tmp_path / "set" / "a", "acme/a")

    def handler(request: httpx.Request) -> httpx.Response:
        """Accept the finalize."""
        body = {
            "task": {
                "task_id": "id-a",
                "org": "acme",
                "name": "a",
                "version": 1,
                "state": "draft",
                "visibility": "private",
                "contributor_id": "dev-contributor",
            },
            "created": True,
        }
        return httpx.Response(201, json=body)

    seen = mock_platform(monkeypatch, handler)
    seen.page_size = 2
    result = runner.invoke(app, ["push", str(task)])

    assert result.exit_code == 0, result.output
    assert seen.target_starts == [0, 2, 4]
    assert sorted(request.url.path for request in seen.sent) == [
        f"/api/ge/uploads/s1/files/{ordinal}" for ordinal in range(5)
    ]
    assert [r.url.path for r in seen] == ["/api/ge/uploads/s1/finalize"]


def test_a_structure_refusal_names_what_is_missing(tmp_path, monkeypatch, login):
    """`refused: missing` alone leaves an author to read the checker's source."""
    task = make_task(tmp_path / "t", "acme/t")
    shutil.rmtree(task / "solution")
    seen = mock_platform(monkeypatch, lambda request: httpx.Response(500))
    result = runner.invoke(app, ["push", str(task)])
    assert result.exit_code == 1
    assert not seen
    assert "dir solution/: missing" in result.output


def test_push_refuses_a_task_with_a_secret_and_uploads_the_rest(
    tmp_path, monkeypatch, login
):
    """A refused task exits 1 without stopping the others."""
    make_task(tmp_path / "set" / "a", "acme/a")
    bad = make_task(tmp_path / "set" / "b", "acme/b")
    (bad / "environment" / "auth.json").write_text("{}")
    task = {"task_id": "id-a", "org": "acme", "name": "a", "version": 1}
    task |= {
        "state": "draft",
        "visibility": "private",
        "contributor_id": "dev-contributor",
    }
    seen = mock_platform(
        monkeypatch,
        lambda request: httpx.Response(201, json={"task": task, "created": True}),
    )
    result = runner.invoke(app, ["push", str(tmp_path / "set")])
    assert result.exit_code == 1
    assert len(seen) == 1
    assert "auth.json: credential file name" in result.output


def test_push_refuses_a_secret_in_a_package_launcher(tmp_path, monkeypatch, login):
    """The scan reads the launcher a package uploads, not only its Harbor task."""
    import subprocess

    make_task(tmp_path / "cases/example/task")
    made_up = "ghp_" + "a1B2c3D4e5F6g7H8" * 2
    (tmp_path / "cases/example/start.sh").write_text(f"export GH_TOKEN={made_up}\n")
    (tmp_path / "se.toml").write_text(
        'schema=1\n[tasks]\nroot="cases"\nkind="team-package"'
    )
    for args in (
        ["init", "-q"],
        ["add", "."],
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "fixture",
        ],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    seen = mock_platform(monkeypatch, lambda request: httpx.Response(500))
    result = runner.invoke(app, ["push", str(tmp_path)])
    assert result.exit_code == 1
    assert "team/launcher/start.sh: looks like a credential" in result.output
    assert seen.opens == []


def test_a_push_the_platform_refuses_cancels_its_upload_and_a_good_one_does_not(
    tmp_path, monkeypatch, login
):
    """A refused finalize ends with the session cancelled, so it holds no upload slot;
    an accepted push cancels nothing."""
    make_task(tmp_path / "t")
    seen = mock_platform(
        monkeypatch, lambda request: httpx.Response(422, json={"detail": "no"})
    )
    refused = runner.invoke(app, ["push", str(tmp_path / "t")])
    task = {"task_id": "id-a", "org": "acme", "name": "a", "version": 1}
    task |= {
        "state": "draft",
        "visibility": "private",
        "contributor_id": "dev-contributor",
    }
    kept = mock_platform(
        monkeypatch,
        lambda request: httpx.Response(201, json={"task": task, "created": True}),
    )
    accepted = runner.invoke(app, ["push", str(tmp_path / "t")])

    assert refused.exit_code == 1 and "upload refused: no" in refused.output
    assert [request.method for request in seen.cancelled] == ["DELETE"]
    assert seen.cancelled[0].headers["authorization"] == f"Bearer {KEY}"
    assert accepted.exit_code == 0, accepted.output
    assert kept.cancelled == []


def test_push_trust_needs_a_clean_local_gate(tmp_path, monkeypatch, login):
    """--trust uploads nothing when the local oracle does not score 1.0."""
    from ge_cli import _gate
    from ge_cli._gate import RungResult
    from ge_core.models.task import GateRung

    make_task(tmp_path / "t")
    seen = mock_platform(monkeypatch, lambda request: httpx.Response(500))
    monkeypatch.setattr(
        _gate,
        "run_ladder",
        lambda *a, **k: (
            RungResult(rung=GateRung.NOP, reward=0.0, exceptions=0),
            RungResult(rung=GateRung.ORACLE, reward=0.5, exceptions=0),
            None,
        ),
    )
    result = runner.invoke(app, ["push", "--trust", str(tmp_path / "t")])
    assert result.exit_code == 1
    assert seen == []
    assert "local gate did not pass" in result.output


@pytest.mark.parametrize(
    ("package", "name", "qualified"),
    [
        (False, "acme/widget", "acme/widget"),
        (True, "acme/widget", "acme/widget"),
        (False, "widget", "dev-contributor/widget"),
        (True, "widget", "dev-contributor/widget"),
    ],
)
def test_push_trust_sends_the_gate_document(
    tmp_path, monkeypatch, login, package, name, qualified
):
    """A clean gate uploads, then trusts the new version with the gate as evidence."""
    import tomllib
    from datetime import UTC, datetime

    from ge_cli import _gate
    from ge_cli._gate import RungResult
    from ge_core.models.task import GateRung

    target = tmp_path / "t"
    authored = target / "cases/example/task" if package else target
    make_task(authored, name)
    declaration = authored / "task.toml"
    original = declaration.read_bytes()
    if package:
        import subprocess

        (target / "cases/example/start.sh").write_text("start")
        (target / "se.toml").write_text(
            'schema=1\n[tasks]\nroot="cases"\nkind="team-package"'
        )
        for args in (
            ["init", "-q"],
            ["add", "."],
            [
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "fixture",
            ],
        ):
            subprocess.run(["git", *args], cwd=target, check=True)

    def gate(root, **kwargs):
        """Harbor receives the authenticated name without any change to the source."""
        assert (
            tomllib.loads((root / "task.toml").read_text())["task"]["name"] == qualified
        )
        assert declaration.read_bytes() == original
        return (
            RungResult(rung=GateRung.NOP, reward=0.0, exceptions=0),
            RungResult(rung=GateRung.ORACLE, reward=1.0, exceptions=0),
            datetime.now(UTC),
        )

    monkeypatch.setattr(_gate, "run_ladder", gate)
    task = {
        "task_id": "id-t",
        "org": qualified.partition("/")[0],
        "name": "widget",
        "version": 1,
    }
    task |= {
        "state": "draft",
        "visibility": "private",
        "contributor_id": "dev-contributor",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer this test's platform requests."""
        if request.url.path.endswith("/trust"):
            return httpx.Response(
                200, json={"digest": "sha256:" + "a" * 64, "trusted_at": "now"}
            )
        return httpx.Response(201, json={"task": task, "created": True})

    seen = mock_platform(monkeypatch, handler)
    result = runner.invoke(app, ["push", "--trust", str(tmp_path / "t")])
    assert result.exit_code == 0, (result.output, result.exception)
    assert declaration.read_bytes() == original
    assert seen[1].url.path == "/api/ge/tasks/id-t/trust"
    evidence = json.loads(seen[1].read())["evidence"]
    assert (evidence["nop_reward"], evidence["oracle_reward"]) == (0.0, 1.0)
    assert "trusted sha256:" in result.output


def test_an_unreadable_file_refuses_its_task_and_the_push_goes_on(
    tmp_path, monkeypatch, login
):
    """An OSError on one task is a refusal of that task, not a crash of the batch."""
    bad = make_task(tmp_path / "set" / "a", "acme/a")
    make_task(tmp_path / "set" / "b", "acme/b")
    locked = bad / "tests" / "locked.txt"
    locked.write_text("x")
    locked.chmod(0)
    task = {"task_id": "id-b", "org": "acme", "name": "b", "version": 1}
    task |= {
        "state": "draft",
        "visibility": "private",
        "contributor_id": "dev-contributor",
    }
    seen = mock_platform(
        monkeypatch,
        lambda request: httpx.Response(201, json={"task": task, "created": True}),
    )
    try:
        result = runner.invoke(app, ["push", str(tmp_path / "set")])
    finally:
        locked.chmod(0o600)
    assert result.exit_code == 1
    assert len(seen) == 1
    assert "1 of 2 refused" in result.output


def test_a_password_fixture_ships_but_a_pypirc_password_does_not(tmp_path):
    """Config text is task data; only package-manager configs are read for auth."""
    task = make_task(tmp_path / "t")
    (task / "environment" / "app.yaml").write_text("db:\n  password: hunter2\n")
    (task / "environment" / "notes.txt").write_text("the password\n= is below\n")
    assert _push.unsafe_reasons(task) == []
    (task / "environment" / ".pypirc").write_text("[pypi]\npassword = s3cret\n")
    assert _push.unsafe_reasons(task) == [
        "environment/.pypirc: looks like a credential"
    ]


def test_save_login_never_writes_the_key_under_a_wider_mode(tmp_path, monkeypatch):
    """An existing world-readable file is narrowed before the key goes in."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    path = _push.config_path()
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    path.chmod(0o644)
    modes = []
    real_dump = json.dump

    def dump(obj, handle):
        """Record the file's mode at the moment the key is written."""
        modes.append(stat.S_IMODE(os.stat(path).st_mode))
        real_dump(obj, handle)

    monkeypatch.setattr(_push.json, "dump", dump)
    _push.save_login(_push.Login(url=URL, key=KEY))
    assert modes == [0o600]


def test_a_login_file_that_is_not_an_object_asks_for_ge_auth(tmp_path, monkeypatch):
    """Valid JSON of the wrong shape is a missing login, not a traceback."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    path = _push.config_path()
    path.parent.mkdir(parents=True)
    path.write_text("[]")
    with pytest.raises(_push.PushRefused, match="run `se auth`"):
        _push.load_login()


@pytest.mark.parametrize(
    "url",
    ["http://ge.example.org/api/ge", "ftp://ge.test/api/ge", "ge.test/api/ge"],
)
def test_auth_refuses_a_plaintext_or_odd_url_before_sending_the_key(
    tmp_path, monkeypatch, url
):
    """The key only ever goes over HTTPS, or plain HTTP to this machine."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    seen = mock_platform(
        monkeypatch, lambda request: httpx.Response(200, json={}), user=None
    )
    result = runner.invoke(app, ["auth", "--url", url, "--key-stdin"], input=KEY)
    assert result.exit_code == 1
    assert seen == []
    assert not _push.config_path().exists()


@pytest.mark.parametrize(
    "url",
    ["http://localhost:8000", "http://127.0.0.1:8000/api/ge", "http://[::1]:8000"],
)
def test_auth_allows_plain_http_to_loopback(tmp_path, monkeypatch, url):
    """Local development keeps working over HTTP on loopback."""
    monkeypatch.setenv("SE_CONFIG_HOME", str(tmp_path / "config"))
    mock_platform(
        monkeypatch,
        lambda request: httpx.Response(200, json={"user_id": "dev"}),
        user=None,
    )
    result = runner.invoke(app, ["auth", "--url", url, "--key-stdin"], input=KEY)
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    "token",
    [
        "sk-svcacct-" + "A1b2C3d4" * 3,
        "ASIA" + "ABCDEFGHIJKLMNOP",
        "ghp_" + "a1B2c3D4e5F6g7H8",
    ],
)
def test_the_canonical_credential_shapes_are_refused(tmp_path, token):
    """Shapes come from the platform's sensitive-key registry, not a private list."""
    task = make_task(tmp_path / "t")
    (task / "environment" / "notes.txt").write_text(f"key = {token}\n")
    assert _push.unsafe_reasons(task) == [
        "environment/notes.txt: looks like a credential"
    ]


def test_every_archive_member_is_scanned_for_tokens(tmp_path):
    """A token in an ordinary file inside a shipped archive is refused."""
    task = make_task(tmp_path / "t")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        body = b"TOKEN=ghp_" + b"a1B2c3D4e5F6g7H8" * 2 + b"\n"
        info = tarfile.TarInfo("repo/settings.txt")
        info.size = len(body)
        archive.addfile(info, io.BytesIO(body))
    (task / "environment" / "repo.tar.gz").write_bytes(buffer.getvalue())
    assert _push.unsafe_reasons(task) == [
        "environment/repo.tar.gz!repo/settings.txt: looks like a credential"
    ]


def test_pack_ships_only_what_harbor_publishes(tmp_path):
    """No .git, caches or local run output: Harbor's own publishable file set."""
    task = make_task(tmp_path / "t")
    (task / ".git").mkdir()
    (task / ".git" / "config").write_text("[core]\n")
    (task / "runs").mkdir()
    (task / "runs" / "result.json").write_text("{}")
    (task / "tests" / "__pycache__").mkdir()
    (task / "tests" / "__pycache__" / "x.pyc").write_bytes(b"\0")
    with tarfile.open(fileobj=io.BytesIO(_push.pack(task)), mode="r:gz") as archive:
        names = sorted(archive.getnames())
    assert names == [
        "environment/Dockerfile",
        "instruction.md",
        "solution/solve.sh",
        "task.toml",
        "tests/test.sh",
    ]


def test_publishable_files_needs_no_harbor_and_carries_the_gitignore(
    tmp_path, monkeypatch
):
    """With Harbor unimportable, push selects Harbor's files and adds `.gitignore`."""
    monkeypatch.setitem(sys.modules, "harbor", None)
    monkeypatch.setitem(sys.modules, "harbor.publisher.packager", None)
    task = make_task(tmp_path / "t")
    (task / "trajectory.json").write_text("{}")
    (task / "tests" / ".harborignore").write_text("*.log\n")
    (task / "tests" / "run.log").write_text("")
    (task / ".gitignore").write_text("solution/*.bak\n")
    (task / "solution" / "old.bak").write_text("")

    files = _push.publishable_files(task)

    assert [f.relative_to(task.resolve()).as_posix() for f in files] == [
        ".gitignore",
        "environment/Dockerfile",
        "instruction.md",
        "solution/solve.sh",
        "task.toml",
        "tests/test.sh",
        "trajectory.json",
    ]


def test_trust_refuses_when_files_change_during_the_gate(tmp_path, monkeypatch, login):
    """The gate's evidence binds to the uploaded bytes: an edit mid-gate refuses."""
    from datetime import UTC, datetime

    from ge_cli import _gate
    from ge_cli._gate import RungResult
    from ge_core.models.task import GateRung

    task_dir = make_task(tmp_path / "t")

    def ladder(*args, **kwargs):
        """A clean gate during which an editor rewrites the instruction."""
        (task_dir / "instruction.md").write_text("Do another thing.\n")
        return (
            RungResult(rung=GateRung.NOP, reward=0.0, exceptions=0),
            RungResult(rung=GateRung.ORACLE, reward=1.0, exceptions=0),
            datetime.now(UTC),
        )

    monkeypatch.setattr(_gate, "run_ladder", ladder)
    seen = mock_platform(monkeypatch, lambda request: httpx.Response(500))
    result = runner.invoke(app, ["push", "--trust", str(task_dir)])
    assert result.exit_code == 1
    assert "changed while the gate ran" in result.output
    assert seen == []


def test_allow_accepts_checked_fixture_paths_and_says_so(tmp_path, monkeypatch, login):
    """Fake test tokens ship only when the author names them, each shown as a note."""
    task = make_task(tmp_path / "t")
    (task / "environment" / "fixture.py").write_text(
        'KEY = "sk-ant-' + "x1" * 12 + '"\n'
    )
    (task / "environment" / "real.txt").write_text(
        "ghp_" + "a1B2c3D4e5F6g7H8" * 2 + "\n"
    )
    task_body = {"task_id": "id-t", "org": "acme", "name": "widget", "version": 1}
    task_body |= {
        "state": "draft",
        "visibility": "private",
        "contributor_id": "dev-contributor",
    }
    seen = mock_platform(
        monkeypatch,
        lambda request: httpx.Response(201, json={"task": task_body, "created": True}),
    )
    partial = runner.invoke(
        app, ["push", "--allow", "environment/fixture.py", str(task)]
    )
    assert partial.exit_code == 1
    assert "environment/real.txt" in partial.output and seen == []
    both = runner.invoke(
        app,
        [
            "push",
            "--allow",
            "environment/fixture.py",
            "--allow",
            "*/real.txt",
            str(task),
        ],
    )
    assert both.exit_code == 0, both.output
    assert "allowed: environment/fixture.py: looks like a credential" in both.output
    assert len(seen) == 1
    # The server runs the same check, so the globs travel with the upload.
    assert seen.opens[-1]["allow"] == ["environment/fixture.py", "*/real.txt"]


def test_a_digest_owned_by_someone_else_is_refused(tmp_path, monkeypatch, login):
    """Bytes another user already uploaded never count as landing in your My tasks."""
    make_task(tmp_path / "t")
    theirs = {
        "task_id": "eaa8e795-7d16-4670-99c9-a1c378b141aa",
        "org": "acme",
        "name": "widget",
        "version": 1,
    }
    theirs |= {"state": "draft", "visibility": "private", "contributor_id": "someone"}

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer this test's platform requests."""
        return httpx.Response(200, json={"task": theirs, "created": False})

    mock_platform(monkeypatch, handler)
    result = runner.invoke(app, ["push", str(tmp_path / "t")])
    assert result.exit_code == 1
    assert "another user" in result.output
    assert "se task fork eaa8e795-7d16-4670-99c9-a1c378b141aa" in result.output


def test_a_task_packs_past_256_mib(tmp_path, monkeypatch):
    """No limit on the packed size: a task 257 MiB packed goes whole."""
    task = make_task(tmp_path / "t")
    size = 257 * 1024 * 1024
    with (task / "environment" / "history.pack").open("wb") as blob:
        blob.truncate(size)
    # Stored, not compressed, so a file of zeros packs to its full size.
    gzip_file = _push.gzip.GzipFile
    monkeypatch.setattr(
        _push.gzip,
        "GzipFile",
        lambda **options: gzip_file(**{**options, "compresslevel": 0}),
    )
    assert len(_push.pack(task)) > size


def test_pack_is_identical_across_clock_seconds(tmp_path, monkeypatch):
    """No packing time in the gzip header: the same tree packs to the same bytes."""
    import gzip

    task = make_task(tmp_path / "t")
    monkeypatch.setattr(gzip.time, "time", lambda: 1_000_000.0)
    first = _push.pack(task)
    monkeypatch.setattr(gzip.time, "time", lambda: 2_000_000.0)
    assert _push.pack(task) == first


def test_a_truncated_gzip_is_refused_not_raised(tmp_path):
    """A .tar.gz cut before its end marker is an unreadable archive, not a crash."""
    task = make_task(tmp_path / "t")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        body = os.urandom(64 * 1024)
        info = tarfile.TarInfo("repo/data.bin")
        info.size = len(body)
        archive.addfile(info, io.BytesIO(body))
    data = buffer.getvalue()
    (task / "environment" / "repo.tar.gz").write_bytes(data[: len(data) // 2])
    assert _push.unsafe_reasons(task)[0].startswith(
        "environment/repo.tar.gz: unreadable archive"
    )


def test_a_token_past_the_first_megabytes_is_found(tmp_path):
    """The whole file is scanned, loose or archived, not only its first 4 MiB."""
    token = b"\nsk-ant-" + b"x1" * 12 + b"\n"
    task = make_task(tmp_path / "t")
    (task / "environment" / "big.txt").write_bytes(b"a" * (5 * 1024 * 1024) + token)
    body = b"b" * (5 * 1024 * 1024) + token
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("repo/big.txt")
        info.size = len(body)
        archive.addfile(info, io.BytesIO(body))
    (task / "environment" / "repo.tar.gz").write_bytes(buffer.getvalue())
    assert _push.unsafe_reasons(task) == [
        "environment/big.txt: looks like a credential",
        "environment/repo.tar.gz!repo/big.txt: looks like a credential",
    ]


def test_the_scan_reads_the_bundle_that_uploads(tmp_path):
    """Content is checked in the packed bytes; an edit after packing changes nothing."""
    task = make_task(tmp_path / "t")
    bundle = _push.pack(task)
    (task / "environment" / "late.txt").write_text("ghp_" + "a1B2c3D4e5F6g7H8" * 2)
    assert _push.unsafe_reasons(task, bundle) == []
    dirty = make_task(tmp_path / "d")
    (dirty / "environment" / "late.txt").write_text("ghp_" + "a1B2c3D4e5F6g7H8" * 2)
    assert _push.unsafe_reasons(task, _push.pack(dirty)) == [
        "environment/late.txt: looks like a credential"
    ]


def test_the_ignore_policy_ships_with_the_bundle(tmp_path):
    """A task's .gitignore travels with it, so the server selects the same files."""
    task = make_task(tmp_path / "t")
    (task / ".gitignore").write_text("*.log\n")
    with tarfile.open(fileobj=io.BytesIO(_push.pack(task)), mode="r:gz") as archive:
        assert ".gitignore" in archive.getnames()


@pytest.mark.parametrize("name", [".env.local", ".env.production", "app.env"])
def test_dotenv_variants_are_refused(tmp_path, name):
    """Any dotenv file is refused by name, whatever its values look like."""
    task = make_task(tmp_path / "t")
    (task / "environment" / name).write_text("DATABASE_PASSWORD=correct-horse\n")
    assert _push.unsafe_reasons(task) == [f"environment/{name}: credential file name"]


@pytest.mark.parametrize(
    "name", [".env.example", ".env.sample", ".env.template", ".env.local.example"]
)
def test_dotenv_templates_still_ship(tmp_path, name):
    """Committed templates carry placeholders, not credentials."""
    task = make_task(tmp_path / "t")
    (task / "environment" / name).write_text("DATABASE_PASSWORD=\n")
    assert _push.unsafe_reasons(task) == []


def _tar_bytes(members: dict[str, bytes], mode: str = "w:gz") -> bytes:
    """A tar archive holding *members*."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as archive:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    """A deflated zip archive holding *members*."""
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in members.items():
            archive.writestr(name, body)
    return buffer.getvalue()


TOKEN = b"\nsk-ant-" + b"x1" * 12 + b"\n"


def test_nested_archives_are_opened_at_every_level(tmp_path):
    """A credential inside a tar inside a tar, or inside a zip, is refused."""
    task = make_task(tmp_path / "t")
    inner = _tar_bytes({"repo/.env": b"A=1\n", "repo/notes.txt": TOKEN})
    (task / "environment" / "outer.tar").write_bytes(
        _tar_bytes({"inner.tar.gz": inner}, mode="w")
    )
    (task / "environment" / "source.zip").write_bytes(
        _zip_bytes({"repo/.env": b"A=1\n", "repo/key.txt": TOKEN})
    )
    assert _push.unsafe_reasons(task) == [
        "environment/outer.tar!inner.tar.gz!repo/.env: credential file name",
        "environment/outer.tar!inner.tar.gz!repo/notes.txt: looks like a credential",
        "environment/source.zip!repo/.env: credential file name",
        "environment/source.zip!repo/key.txt: looks like a credential",
    ]


def test_archives_nested_past_the_depth_limit_are_refused(tmp_path):
    """An archive too deep to inspect is refused rather than shipped unread."""
    task = make_task(tmp_path / "t")
    body = _tar_bytes({"leaf.txt": b"ok"})
    for level in range(4):
        body = _tar_bytes({f"level{level}.tar.gz": body})
    (task / "environment" / "deep.tar.gz").write_bytes(body)
    reasons = _push.unsafe_reasons(task)
    assert len(reasons) == 1 and "nested too deep" in reasons[0]


def test_the_deployments_own_key_prefix_is_refused(tmp_path):
    """A key under a custom prefix is caught when the scan is told the prefix."""
    task = make_task(tmp_path / "t")
    key = "acme-sk-0123456789ab." + "s" * 32
    (task / "environment" / "notes.txt").write_text(f"\n{key}\n")
    assert _push.unsafe_reasons(task, key_prefix="acme-sk-") == [
        "environment/notes.txt: looks like a credential"
    ]
    assert _push.key_prefix(key) == "acme-sk-"


def test_trust_refuses_when_the_stored_archive_differs(tmp_path, monkeypatch, login):
    """Same content digest, different stored bytes (modes): the gate never saw those."""
    from datetime import UTC, datetime

    from ge_cli import _gate
    from ge_cli._gate import RungResult
    from ge_core.models.task import GateRung

    make_task(tmp_path / "t")
    monkeypatch.setattr(
        _gate,
        "run_ladder",
        lambda *a, **k: (
            RungResult(rung=GateRung.NOP, reward=0.0, exceptions=0),
            RungResult(rung=GateRung.ORACLE, reward=1.0, exceptions=0),
            datetime.now(UTC),
        ),
    )
    task = {"task_id": "id-t", "org": "acme", "name": "widget", "version": 1}
    task |= {"state": "draft", "visibility": "private"}
    task |= {
        "contributor_id": "dev-contributor",
        "archive_digest": "sha256:" + "a" * 64,
    }
    seen = mock_platform(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            json={
                "task": task,
                "created": False,
                "archive_digest": "sha256:" + "b" * 64,
            },
        ),
    )
    result = runner.invoke(app, ["push", "--trust", str(tmp_path / "t")])
    assert result.exit_code == 1
    assert "stored archive differs" in result.output
    assert not any(r.url.path.endswith("/trust") for r in seen)


def test_archive_inspection_has_a_decompressed_budget(tmp_path, monkeypatch):
    """A small archive that expands past the budget is refused, not read to the end."""
    task = make_task(tmp_path / "t")
    (task / "environment" / "bomb.tar.gz").write_bytes(
        _tar_bytes({"zeros.bin": b"\0" * (4 * 1024 * 1024)})
    )
    monkeypatch.setattr(secret_scan, "_MAX_INSPECT_BYTES", 1024 * 1024)
    reasons = _push.unsafe_reasons(task)
    assert reasons == [
        "environment/bomb.tar.gz: archive expands past the inspection limit"
    ]


def test_archive_inspection_has_a_member_budget(tmp_path, monkeypatch):
    """An archive with more members than the budget is refused."""
    task = make_task(tmp_path / "t")
    (task / "environment" / "many.tar.gz").write_bytes(
        _tar_bytes({f"f{i}.txt": b"x" for i in range(20)})
    )
    monkeypatch.setattr(secret_scan, "_MAX_INSPECT_MEMBERS", 10)
    reasons = _push.unsafe_reasons(task)
    assert reasons == [
        "environment/many.tar.gz: archive has too many members to inspect"
    ]


@pytest.mark.parametrize("name", ["source.ZIP", "backup.TAR.GZ", "repo.Tgz"])
def test_archive_suffixes_match_in_any_case(tmp_path, name):
    """An upper-case archive name is opened like any other."""
    task = make_task(tmp_path / "t")
    data = (
        _zip_bytes({"repo/.env": b"A=1\n"})
        if name.lower().endswith(".zip")
        else _tar_bytes({"repo/.env": b"A=1\n"}, mode="w:gz")
    )
    (task / "environment" / name).write_bytes(data)
    assert _push.unsafe_reasons(task) == [
        f"environment/{name}!repo/.env: credential file name"
    ]


def test_an_encrypted_zip_entry_is_an_unreadable_archive(tmp_path, monkeypatch):
    """A zip member that cannot be opened is refused by name, not a traceback."""
    import zipfile

    task = make_task(tmp_path / "t")
    (task / "environment" / "locked.zip").write_bytes(_zip_bytes({"a.txt": b"x"}))

    def locked(self, *args, **kwargs):
        """Raise the way zipfile does for an encrypted entry with no password."""
        raise RuntimeError("File 'a.txt' is encrypted, password required")

    monkeypatch.setattr(zipfile.ZipFile, "open", locked)
    reasons = _push.unsafe_reasons(task)
    assert reasons[0].startswith("environment/locked.zip: unreadable archive")


def test_a_symlink_does_not_skip_the_bundle_scan(tmp_path):
    """Symlinks are reported, and the bundle is still scanned for credentials."""
    task = make_task(tmp_path / "t")
    (task / ".venv").mkdir()
    (task / ".venv" / "python").symlink_to("/usr/bin/python3")
    (task / "environment" / "notes.txt").write_text("\nghp_" + "a1B2c3D4e5F6g7H8" * 2)
    reasons = _push.unsafe_reasons(task, _push.pack(task))
    assert ".venv/python: symlink" in reasons
    assert "environment/notes.txt: looks like a credential" in reasons


def test_task_toml_refuses_literal_values_under_sensitive_keys(tmp_path):
    """task.toml may name a secret by placeholder, never by literal value."""
    task = make_task(tmp_path / "t")
    with (task / "task.toml").open("a") as toml:
        toml.write(
            '[verifier.env]\nOPENAI_API_KEY = "${OPENAI_API_KEY:-}"\n'
            'REWARDKIT_MODEL = "gemini-3.6-flash"\n'
            'UNLISTED_VENDOR_API_KEY = "correct-horse-battery-staple"\n'
        )
    assert _push.unsafe_reasons(task) == [
        "task.toml: verifier.env.UNLISTED_VENDOR_API_KEY holds a literal secret"
    ]


def test_pack_stops_at_the_servers_entry_limit(tmp_path, monkeypatch):
    """Packing refuses past the API's entry limit instead of sending a doomed upload."""
    task = make_task(tmp_path / "t")
    for i in range(12):
        (task / "environment" / f"f{i}.txt").write_text("x")
    monkeypatch.setattr(_push, "MAX_BUNDLE_ENTRIES", 10)
    with pytest.raises(_push.PushRefused, match="more files than the server accepts"):
        _push.pack(task)


def test_pack_stops_at_the_servers_unpacked_limit(tmp_path, monkeypatch):
    """Highly compressible data past the API's unpacked limit refuses while packing."""
    task = make_task(tmp_path / "t")
    (task / "environment" / "zeros.bin").write_bytes(b"\0" * (2 * 1024 * 1024))
    monkeypatch.setattr(_push, "MAX_BUNDLE_DECOMPRESSED_BYTES", 1024 * 1024)
    with pytest.raises(_push.PushRefused, match="unpacks past what the server accepts"):
        _push.pack(task)


def test_a_budget_refusal_keeps_what_the_archive_already_showed(tmp_path, monkeypatch):
    """A credential found before the budget ran out is still reported."""
    task = make_task(tmp_path / "t")
    members = {"repo/.env": b"A=1\n", **{f"f{i}.txt": b"x" for i in range(20)}}
    (task / "environment" / "big.tar.gz").write_bytes(_tar_bytes(members))
    monkeypatch.setattr(secret_scan, "_MAX_INSPECT_MEMBERS", 10)
    assert _push.unsafe_reasons(task) == [
        "environment/big.tar.gz!repo/.env: credential file name",
        "environment/big.tar.gz: archive has too many members to inspect",
    ]


@pytest.mark.parametrize("command", [["push"], ["task", "validate"]])
def test_judge_help_lists_every_registry_judge(command):
    """The help names the judges the selector registry accepts, not a fixed pair."""
    from ge_cli_core.models.job_env import (
        JOB_ENV_SELECTOR_VALUES,
        ROUTED_JUDGE_PREFIXES,
    )

    result = runner.invoke(app, [*command, "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    assert "--judge-effort" in result.output
    for judge in JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"]:
        assert judge in result.output
    for prefix in ROUTED_JUDGE_PREFIXES:
        assert f"{prefix}/..." in result.output
    # A routed judge's tail is its row's own shape, e.g. openrouter/<vendor>/<model>.
    assert "<model>" not in result.output


def test_push_trust_passes_the_judge_effort_to_the_ladder(tmp_path, monkeypatch, login):
    """--judge-effort reaches the local ladder beside the judge and its model."""
    from ge_cli import _gate
    from ge_cli._gate import RungResult
    from ge_core.models.task import GateRung

    make_task(tmp_path / "t")
    mock_platform(monkeypatch, lambda request: httpx.Response(500))
    seen: dict = {}

    def ladder(*args, **kwargs):
        """Record the ladder's options and fail the oracle so nothing uploads."""
        seen.update(kwargs)
        return (
            RungResult(rung=GateRung.NOP, reward=0.0, exceptions=0),
            RungResult(rung=GateRung.ORACLE, reward=0.5, exceptions=0),
            None,
        )

    monkeypatch.setattr(_gate, "run_ladder", ladder)
    runner.invoke(
        app,
        [
            "push",
            "--trust",
            "--judge",
            "agy",
            "--judge-model",
            "gemini-3.6-flash",
            "--judge-effort",
            "low",
            str(tmp_path / "t"),
        ],
    )
    assert (seen["judge"], seen["model"], seen["effort"]) == (
        "agy",
        "gemini-3.6-flash",
        "low",
    )


def test_allow_globs_past_the_servers_limits_are_refused_before_upload(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """The server refuses more than its glob count or length, so the CLI says so
    first and sends nothing."""
    task = make_task(tmp_path / "task")
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json={}))
    globs = [arg for index in range(65) for arg in ("--allow", f"g{index}/*")]

    many = runner.invoke(app, ["push", *globs, str(task)])
    long = runner.invoke(app, ["push", "--allow", "g" * 513, str(task)])

    for result in (many, long):
        assert result.exit_code == 2, result.output
        assert "allow globs" in result.output
    assert seen == []


def test_a_task_toml_past_the_toml_bound_is_refused_whatever_is_allowed(
    tmp_path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """The API refuses a task.toml past 256 KiB outright, so `se push` does too, with
    the same words, before any upload; no `--allow` glob changes that."""
    task = make_task(tmp_path / "task")
    toml = task / "task.toml"
    toml.write_text("#" + "x" * (300 * 1024) + "\n" + toml.read_text())
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json={}))

    result = runner.invoke(
        app, ["push", "--allow", "task.toml", "--allow", "*", str(task)]
    )

    assert result.exit_code == 1, result.output
    assert f"task.toml is past {secret_scan.MAX_TASK_TOML_BYTES} bytes" in result.output
    assert seen == []


def _toml_of_size(task, size: int) -> None:
    """Pad *task*'s task.toml with a leading comment to exactly *size* bytes."""
    toml = task / "task.toml"
    body = toml.read_bytes()
    toml.write_bytes(b"#" + b"x" * (size - len(body) - 2) + b"\n" + body)


def test_a_task_toml_at_the_toml_bound_passes_and_one_byte_more_is_refused(
    tmp_path,
) -> None:
    """The bound is inclusive: exactly `MAX_TASK_TOML_BYTES` is checked as usual."""
    task = make_task(tmp_path / "t")
    bound = secret_scan.MAX_TASK_TOML_BYTES

    _toml_of_size(task, bound)
    assert _push.unsafe_reasons(task) == []
    _toml_of_size(task, bound + 1)
    with pytest.raises(_push.PushRefused, match=f"task.toml is past {bound} bytes"):
        _push.unsafe_reasons(task, allow=["task.toml", "*"])


def test_a_deeply_nested_task_toml_is_refused_whatever_is_allowed(tmp_path) -> None:
    """Nesting tomllib cannot parse in bounded memory is refused as the API does."""
    task = make_task(tmp_path / "t")
    toml = task / "task.toml"
    toml.write_text(toml.read_text() + "a" + ".a" * 100 + ' = "x"\n')

    with pytest.raises(_push.PushRefused, match="task.toml nests past 64 levels"):
        _push.unsafe_reasons(task, allow=["task.toml", "*"])


@pytest.mark.parametrize(
    ("body", "words"),
    [
        (
            b'[task]\nname = "acme/widget"\napi_key = "opaque"\n[broken\n',
            "not valid TOML",
        ),
        (b"[task]\nname = '\xff'\n", "not UTF-8"),
    ],
)
def test_an_unreadable_task_toml_is_refused_before_any_upload(
    tmp_path, monkeypatch, login, body, words
) -> None:
    """A task.toml the scan cannot read is refused locally, with the API's words,
    instead of being uploaded for the server to refuse."""
    task = make_task(tmp_path / "t")
    (task / "task.toml").write_bytes(body)
    seen = mock_platform(monkeypatch, lambda _: httpx.Response(201, json={}))

    result = runner.invoke(app, ["push", "--allow", "*", str(task)])

    assert result.exit_code == 1, result.output
    assert f"task.toml is {words}" in result.output
    assert seen == []


def test_a_pypirc_password_is_found_whatever_its_case(tmp_path) -> None:
    """Twine reads .pypirc option names case-insensitively, so the scan does too."""
    task = make_task(tmp_path / "t")
    (task / "environment" / ".pypirc").write_text(
        "[pypi]\nPassword = vendor-secret-with-no-known-prefix\n"
    )

    assert _push.unsafe_reasons(task) == [
        "environment/.pypirc: looks like a credential"
    ]


def test_push_sends_each_listed_file_as_its_own_bytes(tmp_path, monkeypatch, login):
    """The list carries each file's sha256, size and mode, and each PUT its bytes."""
    import hashlib

    task = make_task(tmp_path / "t")
    (task / "solution" / "solve.sh").chmod(0o755)
    body = {"task_id": "id-t", "org": "acme", "name": "widget", "version": 1}
    body |= {"state": "draft", "visibility": "private"}
    body |= {"contributor_id": "dev-contributor"}
    seen = mock_platform(
        monkeypatch, lambda _: httpx.Response(201, json={"task": body, "created": True})
    )

    result = runner.invoke(app, ["push", str(task)])

    assert result.exit_code == 0, result.output
    listed = {file["path"]: file for file in seen.opens[0]["files"]}
    for path, file in listed.items():
        data = (task / path).read_bytes()
        assert file["digest"] == "sha256:" + hashlib.sha256(data).hexdigest()
        assert file["size"] == len(data)
        assert file["executable"] is (path == "solution/solve.sh")
    assert sorted(request.read() for request in seen.sent) == sorted(
        (task / path).read_bytes() for path in listed
    )
    assert all(r.headers["authorization"] == f"Bearer {KEY}" for r in seen.sent)


def test_a_signed_upload_is_one_put_of_exactly_the_listed_size(tmp_path, monkeypatch):
    """Storage gets the file in one PUT that names its exact size, as the signature
    requires, and never the platform key; a file of another size now is not sent."""
    monkeypatch.setattr(_push, "UPLOAD_CHUNK_BYTES", 4)
    path = tmp_path / "data.bin"
    path.write_bytes(b"abcdefghij")
    calls: list[httpx.Request] = []

    def storage(request: httpx.Request) -> httpx.Response:
        """Take one PUT."""
        request.read()
        calls.append(request)
        return httpx.Response(200)

    login = _push.Login(url=URL, key=KEY)
    target = {"protocol": "signed-put", "url": "https://gcs.test/signed", "size": 10}
    with httpx.Client(transport=httpx.MockTransport(storage)) as client:
        _push._send(login, client, path, target)
        with pytest.raises(_push.PushRefused, match="changed after it was checked"):
            _push._send(login, client, path, {**target, "size": 11})

    (sent,) = calls
    assert (sent.method, sent.content) == ("PUT", b"abcdefghij")
    assert sent.headers["x-goog-content-length-range"] == "10,10"
    assert sent.headers["content-length"] == "10"
    assert (
        "authorization" not in sent.headers and "transfer-encoding" not in sent.headers
    )


@pytest.mark.parametrize(
    "target",
    [
        {"protocol": "put", "url": "https://elsewhere.test/x", "size": 1},
        {"protocol": "signed-put", "url": "http://gcs.test/start", "size": 1},
    ],
)
def test_an_odd_upload_target_is_refused_before_anything_is_sent(tmp_path, target):
    """The key goes only to the platform's own paths, and bytes only over HTTPS."""
    path = tmp_path / "f"
    path.write_bytes(b"x")
    sent = []

    def anything(request: httpx.Request) -> httpx.Response:
        """Record a request that should never be made."""
        sent.append(request)
        return httpx.Response(204)

    login = _push.Login(url=URL, key=KEY)
    with (
        httpx.Client(transport=httpx.MockTransport(anything)) as client,
        pytest.raises(_push.PushRefused),
    ):
        _push._send(login, client, path, target)
    assert sent == []


class _Platform:
    """A fake platform and signed store for `_push.upload`, with a clock tests move."""

    def __init__(
        self, monkeypatch, *, tamper=None, tick: float = 0.0, drops: int = 0, busy=()
    ):
        """One session: *tamper* edits each target, a clock look adds *tick* seconds,
        storage drops *drops* PUTs, then answers one with each status in *busy*."""
        self.now = 0.0
        self.calls: list[tuple[str, str, dict]] = []
        self.files: list[dict] = []
        self.stored: list[bytes] = []
        self._tamper = tamper or (lambda target: target)
        self._tick = tick
        self._drops = drops
        self._busy = list(busy)
        monkeypatch.setattr(_push.time, "monotonic", self._clock)

    def _clock(self) -> float:
        """The time, moved on by one tick."""
        self.now += self._tick
        return self.now

    def handle(self, request: httpx.Request) -> httpx.Response:
        """One request to the platform or to the signed store."""
        path, params = request.url.path, dict(request.url.params)
        if request.url.host == "gcs.test":
            body = request.read()
            self.calls.append((request.method, path, params))
            if self._drops:
                self._drops -= 1
                raise httpx.ReadError("connection reset")
            if self._busy:
                return httpx.Response(self._busy.pop(0))
            self.stored.append(body)
            return httpx.Response(200)
        self.calls.append((request.method, path, params))
        if path.endswith("/uploads"):
            self.files = json.loads(request.read())["files"]
            return httpx.Response(201, json={"session_id": "s1"})
        if path.endswith("/targets"):
            start, limit = int(params["start"]), int(params.get("limit", 100))
            signed = len([c for c in self.calls if c[1].endswith("/targets")])
            items = [
                self._tamper(
                    {
                        "ordinal": ordinal,
                        "path": file["path"],
                        "size": file["size"],
                        "protocol": "signed-put",
                        "url": f"https://gcs.test/signed-{signed}/{ordinal}",
                    }
                )
                for ordinal, file in enumerate(self.files)
            ][start : start + limit]
            return httpx.Response(200, json={"items": items, "next_start": None})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(201, json={"created": True})

    def upload(self, task: Path) -> dict:
        """Run `_push.upload` for *task* against this platform."""
        with httpx.Client(transport=httpx.MockTransport(self.handle)) as client:
            return _push.upload(_push.Login(url=URL, key=KEY), client, task)

    def seen(self, method: str, ending: str) -> list[dict]:
        """The query of each *method* call whose path ends in *ending*, in order."""
        return [q for m, path, q in self.calls if m == method and path.endswith(ending)]

    def puts(self) -> list[str]:
        """The signed paths storage was sent a PUT for, in order."""
        return [path for method, path, _ in self.calls if path.startswith("/signed-")]


@pytest.mark.parametrize(
    "tamper",
    [
        lambda target: {**target, "path": "../../.ssh/id_rsa"},
        lambda target: {**target, "size": target["size"] + 1},
        lambda target: {**target, "ordinal": 999},
    ],
)
def test_a_target_this_push_did_not_list_is_refused_and_nothing_is_sent(
    tmp_path, monkeypatch, tamper
):
    """Which local file goes to a target is this push's own list at that ordinal: a
    platform naming another path or size gets no bytes and the session is cancelled."""
    platform = _Platform(monkeypatch, tamper=tamper)

    with pytest.raises(_push.PushRefused, match="did not list"):
        platform.upload(make_task(tmp_path / "t"))

    assert platform.puts() == []
    assert len(platform.seen("DELETE", "/uploads/s1")) == 1


def test_a_target_signed_long_ago_is_asked_for_again_before_its_file_is_sent(
    tmp_path, monkeypatch
):
    """A signed URL lasts 15 minutes and a page holds a hundred of them, so a file
    reached after ten goes to a target read then, never to the page's old one."""
    monkeypatch.setattr(_push, "_QUIET_SECONDS", 10**9)
    # Every look at the clock is six minutes on, so each later file's target is stale.
    platform = _Platform(monkeypatch, tick=360.0)

    platform.upload(make_task(tmp_path / "t"))

    count = len(platform.files)
    assert count > 1
    # The first file uses the page (the first targets read); each later one its own.
    assert platform.puts() == [f"/signed-{n + 1}/{n}" for n in range(count)]
    assert platform.seen("GET", "/targets")[1:] == [
        {"start": str(n), "limit": "1"} for n in range(1, count)
    ]
    assert sorted(platform.stored) == sorted(
        (tmp_path / "t" / file["path"]).read_bytes() for file in platform.files
    )


def test_a_long_file_keeps_its_session_active_while_it_goes_to_storage(
    tmp_path, monkeypatch
):
    """Bytes sent to a signed URL never reach the platform, which takes ten quiet
    minutes as an abandoned push: between chunks the push reads one target."""
    monkeypatch.setattr(_push, "UPLOAD_CHUNK_BYTES", 4)
    monkeypatch.setattr(_push, "_TARGET_FRESH_SECONDS", 10**9)
    # Five minutes a look at the clock: every chunk follows a quiet spell.
    platform = _Platform(monkeypatch, tick=300.0)

    platform.upload(make_task(tmp_path / "t"))

    alive = [q for q in platform.seen("GET", "/targets") if q.get("limit") == "1"]
    chunks = sum(-(-file["size"] // 4) for file in platform.files)
    assert alive and all(q["start"] == "0" for q in alive)
    assert len(alive) == chunks


def test_a_dropped_upload_is_sent_again_and_four_in_a_row_end_the_push(
    tmp_path, monkeypatch
):
    """A PUT that storage drops is sent again whole, to the same target while it is
    fresh; the fourth failure in a row for one file ends the push, which cancels."""
    task = make_task(tmp_path / "t")
    flaky = _Platform(monkeypatch, drops=2)

    flaky.upload(task)

    assert flaky.puts()[:3] == ["/signed-1/0"] * 3
    assert len(flaky.stored) == len(flaky.files)
    down = _Platform(monkeypatch, drops=_push._UPLOAD_ATTEMPTS)
    with pytest.raises(_push.PushRefused, match="storage kept failing"):
        down.upload(task)
    assert down.puts() == ["/signed-1/0"] * _push._UPLOAD_ATTEMPTS
    assert len(down.seen("DELETE", "/uploads/s1")) == 1


@pytest.mark.parametrize("status", [408, 429, 503])
def test_a_put_storage_asks_to_be_sent_again_is_sent_again(
    tmp_path, monkeypatch, status
):
    """Storage answers a timed-out or rate-limited PUT 408 or 429, which it lists as
    retryable with its 5xx: the file goes again. Any other refusal ends the push."""
    task = make_task(tmp_path / "t")
    busy = _Platform(monkeypatch, busy=[status, status])

    busy.upload(task)

    assert busy.puts()[:3] == ["/signed-1/0"] * 3
    assert len(busy.stored) == len(busy.files)
    denied = _Platform(monkeypatch, busy=[403])
    with pytest.raises(_push.PushRefused, match="storage refused the upload"):
        denied.upload(task)
    assert denied.puts() == ["/signed-1/0"]
    assert len(denied.seen("DELETE", "/uploads/s1")) == 1


def test_a_file_list_too_long_for_the_bridge_goes_as_one_packed_upload(
    tmp_path, monkeypatch, login
):
    """The bridge takes no request over 1 MiB from a key except a packed upload, so
    a task with that many files is pushed the packed way and stays pushable."""
    task = make_task(tmp_path / "t")
    monkeypatch.setattr(_push, "_LIST_BYTES", 64)
    body = {"task_id": "id-t", "org": "acme", "name": "widget", "version": 1}
    body |= {"state": "draft", "visibility": "private"}
    body |= {"contributor_id": "dev-contributor"}
    seen = mock_platform(
        monkeypatch, lambda _: httpx.Response(201, json={"task": body, "created": True})
    )

    result = runner.invoke(app, ["push", str(task)])

    assert result.exit_code == 0, result.output
    assert seen.opens == []
    (packed,) = [r for r in seen if r.url.path.endswith("/bundles")]
    assert b"application/gzip" in packed.read()


@pytest.mark.parametrize("packed_route", [False, True])
def test_the_upload_is_bound_to_the_bundle_that_was_checked(
    tmp_path, monkeypatch, packed_route
):
    """A file edited after the scan and the gate is not what the push names: the list
    holds the checked bytes' digests, and the packed route sends the checked bundle."""
    import hashlib

    task = make_task(tmp_path / "t")
    checked = (task / "instruction.md").read_bytes()
    bundle = _push.pack(task)
    (task / "instruction.md").write_bytes(b"edited after the gate\n")
    if packed_route:
        monkeypatch.setattr(_push, "_LIST_BYTES", 64)
    seen = Seen()

    def platform(request: httpx.Request) -> httpx.Response:
        """An upload session, or the packed route, answering as indexed."""
        if (answer := _upload_session(seen, request)) is not None:
            return answer
        seen.append(request)
        return httpx.Response(201, json={"created": True})

    with httpx.Client(transport=httpx.MockTransport(platform)) as client:
        _push.upload(_push.Login(url=URL, key=KEY), client, task, bundle=bundle)

    if packed_route:
        (packed,) = [r for r in seen if r.url.path.endswith("/bundles")]
        assert bundle in packed.read()
        return
    listed = {file["path"]: file for file in seen.opens[0]["files"]}
    assert listed["instruction.md"]["digest"] == (
        "sha256:" + hashlib.sha256(checked).hexdigest()
    )
    assert listed["instruction.md"]["size"] == len(checked)


def test_a_refusal_lists_every_flagged_path_for_allow(tmp_path, monkeypatch, login):
    """`--allow` asks the author to check each path, so none may hide behind a count."""
    task = make_task(tmp_path / "t")
    for n in range(12):
        (task / "environment" / f"k{n}.env").write_text("x\n")
    seen = mock_platform(monkeypatch, lambda request: httpx.Response(500))
    result = runner.invoke(app, ["push", str(task)])
    assert result.exit_code == 1 and seen == []
    assert all(f"environment/k{n}.env" in result.output for n in range(12))


def test_push_reports_saved_task_when_history_fails(tmp_path, monkeypatch, login):
    """The failed part of a two-stage upload must be clear to the caller."""
    task = make_task(tmp_path / "case")
    trial = task / "jobs" / "job" / "trial"
    trial.mkdir(parents=True)
    (trial / "result.json").write_text("{}")
    replies = iter(
        [
            httpx.Response(
                201,
                json={
                    "task": dict(
                        task_id="id-a",
                        org="acme",
                        name="widget",
                        version=1,
                        state="draft",
                        visibility="private",
                        contributor_id="dev-contributor",
                    ),
                    "created": True,
                },
            ),
            httpx.Response(409, json={"detail": "history conflict"}),
        ]
    )
    mock_platform(monkeypatch, lambda request: next(replies))
    result = runner.invoke(app, ["push", str(task)])
    assert result.exit_code == 1
    assert "Task saved in My Tasks" in result.output
    assert "Retry to finish history" in result.output
    assert "1 of 1 refused" not in result.output


def _routes(monkeypatch, variable: str, no_proxy: str, urls: list[str]) -> list[str]:
    """Say whether `_push.client()` sends each URL direct or through the proxy."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setenv(variable, no_proxy)
    with _push.client() as http:
        # Children inherit the variable as the caller wrote it.
        assert os.environ[variable] == no_proxy
        chosen = [http._transport_for_url(httpx.URL(url)) for url in urls]
        return ["direct" if one is http._transport else "proxy" for one in chosen]


@pytest.mark.parametrize(
    ("variable", "no_proxy", "direct", "proxied"),
    [
        ("NO_PROXY", "localhost,127.0.0.1,[::1]", "http://[::1]/", "http://ge.test/"),
        ("no_proxy", "[::1]", "http://[::1]:8000/", "http://[::2]/"),
        ("NO_PROXY", "[::1]:8000", "http://[::1]:8000/", "http://[::1]:9000/"),
        ("NO_PROXY", "[fe80::1]", "http://[fe80::1]/", "http://[::1]/"),
        ("NO_PROXY", "[::1]/128", "http://[::1]/", "http://ge.test/"),
        ("NO_PROXY", "::1/128", "http://[::1]/", "http://ge.test/"),
        # httpx matches a range as its first address only, for IPv4 and IPv6 alike.
        ("NO_PROXY", "fd00::/8", "http://[fd00::]/", "http://[fd00::1]/"),
    ],
)
def test_client_reads_ipv6_no_proxy(monkeypatch, variable, no_proxy, direct, proxied):
    """A bracketed address or an IPv6 range bypasses the proxy, and others do not."""
    routes = _routes(monkeypatch, variable, no_proxy, [direct, proxied])
    assert routes == ["direct", "proxy"]


@pytest.mark.parametrize(
    ("no_proxy", "direct", "proxied"),
    [
        ("localhost", "http://localhost:8000/", "http://ge.test/"),
        ("::1", "http://[::1]:8000/", "http://[::2]/"),
        ("example.com", "http://api.example.com/", "http://badexample.com/"),
        (".example.com", "http://api.example.com/", "http://example.com/"),
        ("10.0.0.0/8", "http://10.0.0.0/", "http://10.1.2.3/"),
        # Brackets with no IPv6 address inside are not ours to rewrite.
        ("[],localhost", "http://localhost/", "http://ge.test/"),
    ],
)
def test_client_keeps_the_rest_of_no_proxy(monkeypatch, no_proxy, direct, proxied):
    """Names, bare addresses and domains route as they did."""
    routes = _routes(monkeypatch, "NO_PROXY", no_proxy, [direct, proxied])
    assert routes == ["direct", "proxy"]


def test_client_keeps_the_wildcard_no_proxy(monkeypatch):
    """`*` beside a bracketed address still turns every proxy off."""
    urls = ["http://ge.test/", "http://[::2]/"]
    assert _routes(monkeypatch, "NO_PROXY", "[::1],*", urls) == ["direct", "direct"]


def test_refused_field_is_told_in_words() -> None:
    """A refused field reads `<field>: <message>`, not the server's raw list."""
    response = httpx.Response(
        422,
        json={
            "detail": [
                {
                    "type": "value_error",
                    "loc": ["body", "timezone"],
                    "msg": "Value error, use a time zone name such as Europe/London",
                    "input": "nowhere",
                    "ctx": {"error": "use a time zone name"},
                }
            ]
        },
    )
    expected = "timezone: use a time zone name such as Europe/London"
    assert _push._detail(response) == expected
    assert _push.archive_error_detail(response) == expected


def test_refused_fields_join_in_the_order_the_server_lists_them() -> None:
    """Each refused field is one part, joined by `; ` in the server's order."""
    response = httpx.Response(
        422,
        json={
            "detail": [
                {
                    "type": "missing",
                    "loc": ["body", "name"],
                    "msg": "Field required",
                    "input": {},
                },
                {
                    "type": "value_error",
                    "loc": ["body", "timezone"],
                    "msg": "Value error, use a time zone name such as Europe/London",
                    "input": "nowhere",
                },
            ]
        },
    )
    assert _push._detail(response) == (
        "name: Field required; timezone: use a time zone name such as Europe/London"
    )


def test_refusal_never_shows_input_or_context() -> None:
    """A refused field's `input` and `ctx` can hold a key, so neither prints."""
    key = "ge-sk-0123456789ab.LEAKED"
    response = httpx.Response(
        422,
        json={
            "detail": [
                {
                    "type": "value_error",
                    "loc": ["body", "api_key"],
                    "msg": "Value error, use a key from Settings",
                    "input": key,
                    "ctx": {"error": key},
                }
            ]
        },
    )
    text = _push._detail(response)
    assert text == "api_key: use a key from Settings"
    assert key not in text


@pytest.mark.parametrize(
    ("loc", "msg", "expected"),
    [
        (["body"], "Value error, use a time zone name", "use a time zone name"),
        (
            ["body", "tasks", 0, "name"],
            "Field required",
            "tasks.0.name: Field required",
        ),
        (
            ["query", "limit"],
            "Input should be a valid integer",
            "limit: Input should be a valid integer",
        ),
    ],
)
def test_refusal_names_the_field_after_its_source(loc, msg, expected) -> None:
    """`loc` drops its source part; with no field left, the message stands alone."""
    entry = {"type": "value_error", "loc": loc, "msg": msg, "input": "x"}
    response = httpx.Response(422, json={"detail": [entry]})
    assert _push._detail(response) == expected


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(404, json={"detail": "Not Found"}), "Not Found"),
        (httpx.Response(500, text="<html>oops</html>"), "HTTP 500"),
        (httpx.Response(422, json={"detail": []}), "[]"),
        (
            httpx.Response(422, json={"detail": [{"loc": ["body"]}]}),
            "[{'loc': ['body']}]",
        ),
    ],
)
def test_plain_and_bodyless_refusals_are_unchanged(response, expected) -> None:
    """A string detail, no body, and a list without messages read as before."""
    assert _push._detail(response) == expected


def test_push_refuses_unknown_org_before_sending_any_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: _push.Login
) -> None:
    """A 409 from POST /uploads stops `se push` before any target or file upload."""
    task = make_task(tmp_path / "widget", name="ghost-org/widget")
    detail = (
        "Org 'ghost-org' does not exist. Create it under Settings, Task orgs, "
        "or leave the org out to publish under your own."
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record every request; refuse POST /uploads with 409."""
        requests.append(request)
        if request.url.path.endswith("/identity/current"):
            return httpx.Response(200, json={"user_id": "dev-contributor"})
        if request.method == "POST" and request.url.path.endswith("/uploads"):
            payload = json.loads(request.read())
            assert payload["task"] == "ghost-org/widget"
            return httpx.Response(409, json={"detail": detail})
        raise AssertionError(
            f"unexpected request after refusal: {request.method} {request.url}"
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )

    result = runner.invoke(app, ["push", str(task)])

    assert result.exit_code == 1
    assert detail in result.output
    assert [(r.method, r.url.path) for r in requests] == [
        ("GET", "/api/ge/identity/current"),
        ("POST", "/api/ge/uploads"),
    ]
