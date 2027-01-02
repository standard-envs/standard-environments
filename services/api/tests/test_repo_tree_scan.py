"""Repository scans against in-memory GitHub archives and a mocked session."""

from __future__ import annotations

import asyncio
import io
import tarfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from selected_reads_support import selected_rows
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from ge_api.db.tables import RepoSource
from ge_api.services import repo_tree_scan as scan
from ge_api.services.repo_sources import RepoSourceNotFound, SourceUnavailable
from ge_cli_core import secret_scan
from ge_core import github_app
from ge_core.github_app import GithubApp, GithubAppConfig, GithubFileMissing
from ge_core.ports.identity import Principal, Role

_ROOT = "owner-repo-0123456"
_SHA = "0123456789abcdef" * 2 + "01234567"
_SOURCE_ID = UUID(int=1)
_OWNER = Principal(user_id="alice", role=Role.CONTRIBUTOR)
_TOKEN = "/app/installations/11/access_tokens"
_ACCESS = "/repos/owner/repo/collaborators/alice/permission"
_ARCHIVE = f"/repos/owner/repo/tarball/{_SHA}"


def _archive(
    files: dict[str, bytes], *, entries: tuple[tarfile.TarInfo, ...] = ()
) -> bytes:
    """Build a GitHub-style gzip tar with regular files and optional other entries."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        root = tarfile.TarInfo(_ROOT)
        root.type = tarfile.DIRTYPE
        tar.addfile(root)
        for name, contents in files.items():
            member = tarfile.TarInfo(f"{root.name}/{name}")
            member.size = len(contents)
            tar.addfile(member, io.BytesIO(contents))
        for member in entries:
            tar.addfile(member)
    return buffer.getvalue()


def test_extracts_detector_inputs_without_secret_files() -> None:
    """Keep eligible text and omit credentials, generated dependencies and lockfiles."""
    kept = {
        "docker-compose.yml": "services: {}\n",
        "Dockerfile.api": "FROM python:3.13\n",
        ".github/workflows/build.yml": "on: push\n",
        ".claude-plugin/plugin.json": "{}\n",
        "mcp.json": "{}\n",
        "pyproject.toml": "[project]\n",
        "package.json": "{}\n",
        "se.toml": "schema = 1\n",
        ".env.example": "SERVICE_TOKEN=${SERVICE_TOKEN}\n",
        ".env.sample": "SERVICE_TOKEN=changeme\n",
        ".env.template": "SERVICE_TOKEN=\n",
        "services/api/main.py": "# café\n",
        "node/run.mjs": "// runner\n",
        "schema/init.sql": "SELECT 1;\n",
        "scripts/setup": "#!/bin/sh\n",
    }
    excluded = (
        ".env",
        ".env.production",
        ".env.dist",
        ".admin.env",
        "cert/server.PEM",
        "cert/client.key",
        "cert/client.p12",
        "cert/client.pfx",
        "data.sqlite3-wal",
        "cache.db",
        "CREDENTIALS.JSON",
        "credentials/main.py",
        ".git/main.py",
        "node_modules/p/main.js",
        "pnpm-lock.yaml",
        "scripts/.env.local/entry.py",
        ".github/workflows/nested/build.yml",
        "src/init.sql",
        "tests/sample.py",
    )
    tree = scan.extract_repo_tree(
        _archive(
            {path: content.encode() for path, content in kept.items()}
            | dict.fromkeys(excluded, b"private")
        )
    )
    assert tree.files == kept
    assert tree.warnings == ()
    assert not tree.truncated
    assert "café" not in repr(tree)


def test_scopes_paths_without_exposing_excluded_folders() -> None:
    """Match only the chosen folder segment and remove it from returned names."""
    data = _archive(
        {
            "apps/web/main.py": b"print('web')\n",
            "apps/web/schema/init.sql": b"SELECT 1;\n",
            "apps/web-extra/sibling.py": b"print('sibling')\n",
            "apps/.env.dist/private.py": b"print('private')\n",
            "apps/.admin.env/private.py": b"print('private')\n",
            "cert/server.PEM/private.py": b"print('private')\n",
            "node_modules/demo/index.js": b"export const n = 1;\n",
            "examples/web/sample.py": b"# example\n",
        }
    )
    for folder, files in (
        ("apps/web", {"main.py": "print('web')\n", "schema/init.sql": "SELECT 1;\n"}),
        ("apps/.env.dist", {}),
        ("apps/.admin.env", {}),
        ("cert/server.PEM", {}),
        ("node_modules/demo", {}),
        ("examples/web", {"sample.py": "# example\n"}),
    ):
        assert scan.extract_repo_tree(io.BytesIO(data), folder=folder).files == files


@pytest.mark.parametrize("project", ["", "apps/web/"])
@pytest.mark.parametrize("folder", [".github", ".github/workflows"])
def test_scoped_workflows_keep_the_detector_path(project: str, folder: str) -> None:
    """Keep Actions paths without including siblings outside the selected folder."""
    workflow = ".github/workflows/release.yml"
    data = _archive(
        {
            project + workflow: b"on: workflow_dispatch\n",
            project + ".github/setup.py": b"# setup",
            project + ".github/workflows/nested/ignored.yaml": b"on: push",
            project + ".github/workflows/.env": b"private",
            project + "other.py": b"# sibling",
            "apps/api/" + workflow: b"on: push",
        }
    )
    expected = {workflow: "on: workflow_dispatch\n"}
    if folder == ".github":
        expected[".github/setup.py"] = "# setup"
    assert scan.extract_repo_tree(data, folder=project + folder).files == expected


@pytest.mark.parametrize(
    "name", ["../demo.py", "/demo.py", "C:/demo.py", r"dir\demo.py"]
)
def test_refuses_nonrelative_member_paths(name: str) -> None:
    """Reject a member that cannot be addressed by a canonical relative path."""
    with pytest.raises(ValueError, match="Unsafe path"):
        scan.extract_repo_tree(_archive({}, entries=(tarfile.TarInfo(name),)))


@pytest.mark.parametrize("folder", ["../web", "/apps/web", "apps/./web"])
def test_refuses_invalid_folder(folder: str) -> None:
    """Reject unsafe folder inputs before scanning any archive members."""
    with pytest.raises(ValueError, match="Unsafe path"):
        scan.extract_repo_tree(_archive({"apps/web/main.py": b"# code"}), folder=folder)


def test_refuses_multiple_archive_roots() -> None:
    """Refuse an archive that cannot be mapped to a single repository root."""
    with pytest.raises(ValueError, match="one directory root"):
        scan.extract_repo_tree(
            _archive(
                {"main.py": b"# main"}, entries=(tarfile.TarInfo("another/main.py"),)
            )
        )


@pytest.mark.parametrize(
    "first, second",
    [
        ("guide.py", "guide.py"),
        ("Guide.py", "guide.py"),
        ("API/start.py", "api/end.py"),
        ("café.py", "cafe\u0301.py"),
        ("data", "data/main.py"),
        ("data/main.py", "data"),
    ],
)
def test_refuses_collisions_outside_the_scan_folder(first: str, second: str) -> None:
    """Detect aliases and file/directory conflicts before selecting any folder."""
    with pytest.raises(ValueError, match="paths collide"):
        scan.extract_repo_tree(
            _archive(
                {first: b"# original", "app/main.py": b"# app"},
                entries=(tarfile.TarInfo(f"{_ROOT}/{second}"),),
            ),
            folder="app",
        )


def test_accepts_an_explicit_directory_after_its_children() -> None:
    """Treat an explicit header as confirming the earlier implicit directory."""
    parent = tarfile.TarInfo(f"{_ROOT}/app")
    parent.type = tarfile.DIRTYPE
    tree = scan.extract_repo_tree(
        _archive({"app/main.py": b"pass\n"}, entries=(parent,))
    )
    assert tree.files == {"app/main.py": "pass\n"}
    with pytest.raises(ValueError, match="paths collide"):
        scan.extract_repo_tree(
            _archive({"app/main.py": b"pass\n"}, entries=(parent, parent))
        )


@pytest.mark.parametrize("unselected_path", ["node_modules/pkg/entry.js", "README.txt"])
def test_skips_nonregular_archive_entries(unselected_path: str) -> None:
    """Report links and special files that would otherwise be detector inputs."""
    symlink = tarfile.TarInfo(f"{_ROOT}/copy.py")
    symlink.type, symlink.linkname = tarfile.SYMTYPE, "main.py"
    hardlink = tarfile.TarInfo(f"{_ROOT}/hardcopy.py")
    hardlink.type, hardlink.linkname = tarfile.LNKTYPE, f"{_ROOT}/main.py"
    special = tarfile.TarInfo(f"{_ROOT}/pipe.py")
    special.type = tarfile.FIFOTYPE
    unselected = tarfile.TarInfo(f"{_ROOT}/{unselected_path}")
    unselected.type, unselected.linkname = tarfile.SYMTYPE, "main.py"
    tree = scan.extract_repo_tree(
        _archive(
            {"main.py": b"pass\n"}, entries=(symlink, hardlink, special, unselected)
        )
    )
    assert tree.files == {"main.py": "pass\n"}
    assert tree.warnings == ("Skipped non-regular archive entries (3).",)
    assert not tree.truncated


def test_omits_nontext_and_detected_credentials() -> None:
    """Leave out binary data, credential-shaped code and unsafe env templates."""
    synthetic_token = ("ghp_" + "AbC123" * 6).encode()
    tree = scan.extract_repo_tree(
        _archive(
            {
                "binary.py": b"one\x00two",
                "undecodable.py": b"\xff",
                "settings.py": b"TOKEN = '" + synthetic_token + b"'",
                ".env.example": b"SERVICE_TOKEN=really-secret-value\n",
                "pkg/" + synthetic_token.decode() + ".py": b"pass\n",
                "safe.py": b"pass\n",
            }
        )
    )
    assert tree.files == {"safe.py": "pass\n"}
    assert tree.warnings == (
        "Skipped matching files that are not UTF-8 text (2).",
        "Skipped matching files with detected credentials (3).",
    )
    assert not tree.truncated


def test_streams_selected_text_across_utf8_and_credential_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read in blocks and charge only eligible paths and decoded characters."""
    text = "x" * 65535 + "é\r\n"
    token = "ghp_" + "AbC123" * 6
    data = _archive(
        {
            "app/x.py": text.encode(),
            "app/binary.py": b"x" * 65536 + b"\x00",
            "app/invalid.py": b"x" * 65536 + b"\xc3",
            "app/config.py": ((" " * 65534) + token).encode(),
        }
    )
    read = tarfile.ExFileObject.read

    def bounded(handle: tarfile.ExFileObject, size: int = -1) -> bytes:
        """Reject a whole-member allocation before it reaches the decoder."""
        assert 0 < size < len(text.encode())
        return read(handle, size)

    monkeypatch.setattr(tarfile.ExFileObject, "read", bounded)
    tree = scan.extract_repo_tree(
        data, folder="app", max_files=1, max_chars=len("x.py") + len(text)
    )
    assert tree.files == {"x.py": text}
    assert tree.warnings == (
        "Skipped matching files that are not UTF-8 text (2).",
        "Skipped matching files with detected credentials (1).",
    )


def test_keeps_a_template_placeholder_split_across_scan_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A placeholder crossing a 64 KiB archive read still belongs in the tree."""
    monkeypatch.setattr(secret_scan, "_SCAN_BYTES", 65536)
    prefix = b"#" + b" " * (65536 - 14) + b"\n"
    content = prefix + b"API_KEY=${API_KEY}\n"
    tree = scan.extract_repo_tree(_archive({".env.example": content}))
    assert tree.warnings == ()
    assert tree.files == {".env.example": content.decode()}


@pytest.mark.parametrize("width", [65537, 130000])
def test_long_template_lines_across_archive_reads(
    monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    """Omit the padded literal and keep both the comment and the placeholder."""
    monkeypatch.setattr(secret_scan, "_SCAN_BYTES", 131072)
    prefix = b"#" + b" " * (131072 - width - 2) + b"\n"
    binding = prefix + b"PASSWORD=".ljust(width)
    comment = prefix + b"#PASSWORD=".ljust(width) + b"fixture\r\n"
    placeholder = binding + b"${PASSWORD}"
    tree = scan.extract_repo_tree(
        _archive(
            {
                ".env.example": binding + b"fixture",
                ".env.sample": comment,
                ".env.template": placeholder,
            }
        )
    )
    assert set(tree.files) == {".env.sample", ".env.template"}
    assert tree.files[".env.sample"] == comment.decode()
    assert tree.files[".env.template"] == placeholder.decode()
    assert tree.warnings == ("Skipped matching files with detected credentials (1).",)


def test_keeps_a_large_matching_file() -> None:
    """Pass complete eligible text to detectors within the archive budget."""
    text = "# generated code\n" * 16_000
    tree = scan.extract_repo_tree(_archive({"generated.py": text.encode()}))
    assert tree.files == {"generated.py": text}
    assert tree.warnings == ()
    assert not tree.truncated


def test_keeps_manifest_after_many_code_files() -> None:
    """Preserve eligible files regardless of their order in the archive."""
    files = {f"src/module_{index}.py": "pass\n" for index in range(2500)}
    files["docker-compose.yaml"] = "services: {}\n"
    tree = scan.extract_repo_tree(
        _archive({path: value.encode() for path, value in files.items()})
    )
    assert tree.files == files
    assert tree.warnings == ()
    assert not tree.truncated


@pytest.fixture
def session() -> AsyncSession:
    """Select from one owner row with the production query and no database."""
    row = RepoSource(
        source_id=_SOURCE_ID,
        owner_id=_OWNER.user_id,
        installation_id=11,
        github_repo_id=22,
        github_user_id=33,
        full_name="stored/old-name",
        default_branch="old-branch",
        manifest_path="se.toml",
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )

    async def scalar(statement: Select) -> RepoSource | None:
        """Evaluate the actual ownership predicate against the available row."""
        return next((result[0] for result in selected_rows(statement, [row])), None)

    return AsyncMock(spec=AsyncSession, scalar=scalar)


class _GitHub:
    """The App's mock transport with a stateful installation token and read paths."""

    def __init__(self) -> None:
        """Set up a renamed repository, its default branch and one nested branch."""
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        self.app = GithubApp(GithubAppConfig(1, "test", "", "test", ""), self.client)
        self.routes: dict[str, tuple[int, bytes | dict]] = {
            _TOKEN: (201, {"token": "test-installation-token"}),
            "/repositories/22": (
                200,
                {
                    "id": 22,
                    "full_name": "owner/repo",
                    "default_branch": "main",
                    "private": True,
                },
            ),
            "/user/33": (200, {"login": "alice"}),
            _ACCESS: (200, {"permission": "read"}),
            "/repos/owner/repo/git/ref/heads/main": (200, {"object": {"sha": _SHA}}),
            "/repos/owner/repo/git/ref/heads/topic/ui": (
                200,
                {"object": {"sha": _SHA}},
            ),
            _ARCHIVE: (200, _archive({"app/main.py": b"pass\n"})),
        }
        self.token_active = False
        self.revoked = 0
        self.archives = 0

    def respond(self, request: httpx.Request) -> httpx.Response:
        """Answer only the scoped App requests and revoke the exact minted token."""
        path = request.url.path
        if path == _TOKEN:
            assert request.method == "POST"
            status, _ = self.routes[path]
            self.token_active = status == 201
        else:
            assert self.token_active
            assert request.headers["authorization"] == "Bearer test-installation-token"
            if path == "/installation/token":
                assert request.method == "DELETE"
                self.token_active = False
                self.revoked += 1
                return httpx.Response(204)
            assert request.method == "GET"
            if path.startswith("/repos/owner/repo/tarball/"):
                self.archives += 1
        status, value = self.routes.get(path, (404, {}))
        if isinstance(value, bytes):
            return httpx.Response(status, content=value)
        return httpx.Response(status, json=value)


@pytest.fixture
async def github(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_GitHub]:
    """Run the real App methods against a local HTTP transport."""
    monkeypatch.setattr(github_app, "app_jwt", lambda _config: "test-app-jwt")
    service = _GitHub()
    async with service.client:
        yield service


@pytest.mark.parametrize("folders", [[None, ""], ["app", "app"]])
async def test_duplicate_scopes_fail_before_lookup(
    session: AsyncSession, github: _GitHub, folders: list[str | None]
) -> None:
    """Reject duplicates before loading the source or reading the archive."""
    lookup = AsyncMock(wraps=session.scalar)
    with (
        scan.repo_scans(
            AsyncMock(wraps=session, scalar=lookup), _OWNER, github.app
        ) as scanner,
        pytest.raises(ValueError),
    ):
        await scanner(_SOURCE_ID, selections=[(None, folder) for folder in folders])
    assert github.archives == github.revoked == 0
    lookup.assert_not_awaited()


@pytest.mark.parametrize("ref", [None, "topic/ui"])
async def test_scans_the_authorized_branch_and_revokes_its_token(
    session: AsyncSession, github: _GitHub, ref: str | None
) -> None:
    """Honor the GitHub name and branch, pin the tarball, and release its token."""
    if ref is not None:
        github.routes.pop("/repos/owner/repo/git/ref/heads/main")
    tree = await scan.scan_repo_tree(
        session,
        _OWNER,
        github.app,
        _SOURCE_ID,
        folder="app",
        ref=ref,
        expected_commit=_SHA,
    )
    assert tree == scan.ScannedRepoTree(
        _SOURCE_ID, "owner/repo", _SHA, "app", {"main.py": "pass\n"}, (), False
    )
    assert github.archives == 1
    assert github.revoked == 1
    assert not github.token_active


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
async def test_requires_ownership_even_for_admins(
    session: AsyncSession, github: _GitHub, role: Role
) -> None:
    """Reject another user before the App gets any access."""
    with pytest.raises(RepoSourceNotFound):
        await scan.scan_repo_tree(
            session, Principal(user_id="outside", role=role), github.app, _SOURCE_ID
        )
    assert not github.token_active
    assert github.revoked == github.archives == 0


@pytest.mark.parametrize("uninstalled", [False, True])
async def test_refuses_lost_access_on_github(
    session: AsyncSession, github: _GitHub, uninstalled: bool
) -> None:
    """Refuse revoked permissions and end any token minted before the refusal."""
    if uninstalled:
        github.routes[_TOKEN] = (404, {})
    else:
        github.routes[_ACCESS] = (200, {"permission": "none"})
    with pytest.raises(SourceUnavailable) as error:
        await scan.scan_repo_tree(session, _OWNER, github.app, _SOURCE_ID)
    assert error.value.status == ("disconnected" if uninstalled else "no-access")
    assert github.archives == 0
    assert github.revoked == (0 if uninstalled else 1)
    assert not github.token_active


async def test_rejects_a_moved_branch_before_fetching_the_archive(
    session: AsyncSession, github: _GitHub
) -> None:
    """A stale expected commit gets a conflict and its token is revoked."""
    with pytest.raises(scan.RepoTreeCommitMismatch, match=_SHA):
        await scan.scan_repo_tree(
            session, _OWNER, github.app, _SOURCE_ID, expected_commit="a" * 40
        )
    assert github.archives == 0
    assert github.revoked == 1
    assert not github.token_active


async def test_requires_a_branch_ref_for_a_commit_like_input(
    session: AsyncSession, github: _GitHub
) -> None:
    """A SHA with no matching branch cannot reach the archive endpoint."""
    with pytest.raises(GithubFileMissing):
        await scan.scan_repo_tree(session, _OWNER, github.app, _SOURCE_ID, ref=_SHA)
    assert github.archives == 0
    assert github.revoked == 1


async def test_rejects_an_invalid_branch_commit(
    session: AsyncSession, github: _GitHub
) -> None:
    """Require an exact commit SHA before requesting the archive."""
    github.routes["/repos/owner/repo/git/ref/heads/main"] = (
        200,
        {"object": {"sha": "0123456"}},
    )
    with pytest.raises(ValueError, match="invalid repository branch commit"):
        await scan.scan_repo_tree(session, _OWNER, github.app, _SOURCE_ID)
    assert github.archives == 0
    assert github.revoked == 1


@pytest.mark.parametrize("http_failure", [False, True])
async def test_revokes_token_when_the_archive_cannot_be_read(
    session: AsyncSession, github: _GitHub, http_failure: bool
) -> None:
    """End the scoped token on both transport refusal and invalid gzip data."""
    github.routes[_ARCHIVE] = (503 if http_failure else 200, b"unavailable")
    with pytest.raises(httpx.HTTPStatusError if http_failure else ValueError):
        await scan.scan_repo_tree(session, _OWNER, github.app, _SOURCE_ID)
    assert github.archives == 1
    assert github.revoked == 1
    assert not github.token_active


async def test_revokes_token_when_the_scan_is_cancelled(
    session: AsyncSession, github: _GitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Block overlap until cancellation releases the reader, token and slot."""
    opened, closed, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stalled_archive(
        _app: GithubApp, _token: str, _repo: str, _ref: str
    ) -> AsyncIterator[bytes]:
        """Wait for cancellation after the reader has begun iterating."""
        try:
            opened.set()
            await finish.wait()
            yield b""
        finally:
            closed.set()

    original = GithubApp.archive
    monkeypatch.setattr(GithubApp, "archive", stalled_archive)
    async with asyncio.timeout(0.8):
        task = asyncio.create_task(
            scan.scan_repo_tree(session, _OWNER, github.app, _SOURCE_ID)
        )
        try:
            await opened.wait()
            (overlap,) = await asyncio.gather(
                scan.scan_repo_tree(session, _OWNER, github.app, UUID(int=999)),
                return_exceptions=True,
            )
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            finish.set()
    assert closed.is_set()
    assert isinstance(overlap, scan.RepoScanBusy)
    assert github.revoked == 1
    assert not github.token_active
    monkeypatch.setattr(GithubApp, "archive", original)
    retried = await scan.scan_repo_tree(session, _OWNER, github.app, _SOURCE_ID)
    assert retried.files == {"app/main.py": "pass\n"}


@pytest.mark.parametrize("prefix", [None, "acme-sk-"])
async def test_platform_keys_in_standalone_scans(
    session: AsyncSession, github: _GitHub, prefix: str | None
) -> None:
    """Omit standard and configured keys while keeping an unrelated build label."""
    suffix = "0123456789ab." + "x" * 32
    label = f"build = 'other-{suffix}'"
    files = {
        "main.py": b"pass",
        "version.py": label.encode(),
        "config.py": ("ge-sk-" + suffix).encode(),
    }
    if prefix:
        files["local.py"] = (prefix + suffix).encode()
    data = _archive(files)
    github.routes[_ARCHIVE] = (200, data)
    if prefix is None:
        extracted = scan.extract_repo_tree(data)
        scanned = await scan.scan_repo_tree(session, _OWNER, github.app, _SOURCE_ID)
    else:
        extracted = scan.extract_repo_tree(data, key_prefix=prefix)
        scanned = await scan.scan_repo_tree(
            session, _OWNER, github.app, _SOURCE_ID, key_prefix=prefix
        )
    assert extracted.files == {"main.py": "pass", "version.py": label}
    assert scanned.files == {"main.py": "pass", "version.py": label}
    count = 2 if prefix else 1
    assert (
        extracted.warnings
        == scanned.warnings
        == (f"Skipped matching files with detected credentials ({count}).",)
    )


@pytest.fixture
def public_github(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Serve anonymous GitHub reads at the canonical repository and pinned commit."""
    metadata: dict[str, object] = {
        "id": 42,
        "full_name": "Org/Project",
        "default_branch": "trunk",
        "private": False,
        "visibility": "public",
    }
    content = _archive(
        {
            "app/.env.dev.example": b"SERVICE_TOKEN=changeme\n",
            "app/.env.prod.example": b"SERVICE_TOKEN=really-secret-value\n",
            "app/.env": b"SECRET=hidden",
            "cli/main.py": b"pass",
        }
    )

    async def respond(_transport: object, request: httpx.Request) -> httpx.Response:
        """Keep both GitHub hosts offline and refuse any authenticated request."""
        assert request.method == "GET" and "authorization" not in request.headers
        url = str(request.url)
        if url == "https://api.github.com/repos/org/project":
            return httpx.Response(200, json=metadata)
        for branch in ("topic/ui", "trunk"):
            if (
                url
                == f"https://api.github.com/repos/Org/Project/git/ref/heads/{branch}"
            ):
                return httpx.Response(
                    200,
                    json={
                        "ref": f"refs/heads/{branch}",
                        "object": {"type": "commit", "sha": _SHA},
                    },
                )
        assert url == f"https://codeload.github.com/Org/Project/tar.gz/{_SHA}"
        return httpx.Response(200, content=content)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    return metadata


def test_qualified_env_templates() -> None:
    """Keep one optional qualifier without bypassing secret or folder checks."""
    files = {
        ".env.dev.example": "SERVICE_TOKEN=changeme\n",
        ".env.development.example": "URL=http://localhost\n",
        ".env.qa-2.sample": "PORT=80\n",
        ".env.test_1.template": "SERVICE_TOKEN=\n",
    }
    tree = scan.extract_repo_tree(
        _archive(
            {key: text.encode() for key, text in files.items()}
            | {
                ".env.dev.local.example": b"PORT=80",
                ".env.hidden.example/main.py": b"pass",
                "credentials/.env.qa.example": b"PORT=80",
                ".env.prod.sample": b"SERVICE_TOKEN=really-secret-value\n",
            }
        )
    )
    assert tree.files == files
    assert tree.warnings == ("Skipped matching files with detected credentials (1).",)
